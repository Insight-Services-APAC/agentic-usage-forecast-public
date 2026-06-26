"""Tests for the bu_role_mapping DB-backed store + the one-time CSV seed."""
from __future__ import annotations

import duckdb
import pytest

from aeuf.core import bu_role_mapping as store
from aeuf.core.identity import ensure_identity_schema
from aeuf.core.store import ensure_events_schema


@pytest.fixture
def conn(tmp_path, monkeypatch):
    """In-memory DB with the seed CSV pointed at a non-existent path so the
    schema-ensure migration sees an empty table AND no seed source — same
    effective state as a fresh deploy that hasn't been bulk-set-up yet."""
    monkeypatch.setenv("AEUF_BU_ROLE_MAPPING_SEED_CSV", str(tmp_path / "no-seed.csv"))
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    return c


@pytest.fixture(autouse=True)
def _clear_cache():
    """The store keeps an in-process cache; each test starts cold."""
    store.invalidate_cache()
    yield
    store.invalidate_cache()


# ── Schema + seed migration ─────────────────────────────────────────────────
def test_schema_creates_table(conn):
    rows = conn.execute(
        "SELECT table_name FROM duckdb_tables() WHERE schema_name='main'"
    ).fetchall()
    assert any(r[0] == "bu_role_mapping" for r in rows)


def test_seed_migration_imports_csv(tmp_path, monkeypatch):
    csv = tmp_path / "bu_role_mapping.csv"
    csv.write_text("email,practice\nALICE@x.com,cto\n  bob@x.com  , ops\n")
    monkeypatch.setenv("AEUF_BU_ROLE_MAPPING_SEED_CSV", str(csv))
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    rows = c.execute(
        "SELECT email_lower, practice FROM bu_role_mapping ORDER BY email_lower"
    ).fetchall()
    assert rows == [("alice@x.com", "cto"), ("bob@x.com", "ops")]


def test_seed_migration_skips_when_table_has_rows(tmp_path, monkeypatch, conn):
    """Once the table has any row, a re-run must NOT overwrite from CSV."""
    store.upsert_mapping(conn, "ada@x.com", "cto")
    # New CSV with totally different content
    csv = tmp_path / "bu_role_mapping.csv"
    csv.write_text("email,practice\nattacker@evil.com,admin\n")
    monkeypatch.setenv("AEUF_BU_ROLE_MAPPING_SEED_CSV", str(csv))
    # Re-run schema-ensure on the same conn (with rows already in the table)
    store.ensure_bu_role_mapping_schema(conn)
    rows = conn.execute("SELECT email_lower FROM bu_role_mapping").fetchall()
    assert rows == [("ada@x.com",)], "seed must not re-import after first run"


def test_seed_migration_missing_csv_is_noop(tmp_path, monkeypatch):
    monkeypatch.setenv("AEUF_BU_ROLE_MAPPING_SEED_CSV", str(tmp_path / "absent.csv"))
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    rows = c.execute("SELECT COUNT(*) FROM bu_role_mapping").fetchone()
    assert rows[0] == 0


# ── CRUD ─────────────────────────────────────────────────────────────────────
def test_upsert_and_load_round_trip(conn):
    store.upsert_mapping(conn, "Ada@Example.com", "CTO")
    mapping = store.load_mapping(conn)
    assert mapping == {"ada@example.com": "cto"}, "email/practice both normalised"


def test_upsert_idempotent(conn):
    store.upsert_mapping(conn, "alice@x.com", "ops")
    store.upsert_mapping(conn, "alice@x.com", "cto")
    rows = conn.execute(
        "SELECT email, practice FROM bu_role_mapping"
    ).fetchall()
    assert rows == [("alice@x.com", "cto")], "second upsert overwrites, no duplicate"


def test_delete_returns_count(conn):
    store.upsert_mapping(conn, "alice@x.com", "cto")
    assert store.delete_mapping(conn, "ALICE@x.com") == 1
    assert store.delete_mapping(conn, "alice@x.com") == 0
    assert store.load_mapping(conn) == {}


def test_upsert_rejects_empty(conn):
    with pytest.raises(ValueError):
        store.upsert_mapping(conn, "", "cto")
    with pytest.raises(ValueError):
        store.upsert_mapping(conn, "alice@x.com", "  ")


# ── Cache behaviour ──────────────────────────────────────────────────────────
def test_load_mapping_caches_within_process(conn):
    store.upsert_mapping(conn, "alice@x.com", "ops")
    first = store.load_mapping(conn)
    # Reach behind the cache: insert without going through upsert (no invalidate)
    conn.execute(
        "INSERT INTO bu_role_mapping (email_lower, email, practice) VALUES (?, ?, ?)",
        ["bob@x.com", "bob@x.com", "cto"],
    )
    cached = store.load_mapping(conn)
    assert cached == first, "cache should still return the stale snapshot"
    assert "bob@x.com" not in cached
    # After invalidate, the new row appears
    store.invalidate_cache()
    fresh = store.load_mapping(conn)
    assert "bob@x.com" in fresh


def test_upsert_invalidates_cache(conn):
    store.upsert_mapping(conn, "alice@x.com", "ops")
    _ = store.load_mapping(conn)            # warm cache
    store.upsert_mapping(conn, "bob@x.com", "cto")  # must invalidate
    fresh = store.load_mapping(conn)
    assert fresh == {"alice@x.com": "ops", "bob@x.com": "cto"}


def test_delete_invalidates_cache(conn):
    store.upsert_mapping(conn, "alice@x.com", "ops")
    _ = store.load_mapping(conn)            # warm cache
    store.delete_mapping(conn, "alice@x.com")
    fresh = store.load_mapping(conn)
    assert fresh == {}


def test_load_mapping_opens_own_conn_when_none(tmp_path, monkeypatch):
    """auth.py's hot path calls load_mapping(None); must work without a passed conn."""
    monkeypatch.setenv("AEUF_BU_ROLE_MAPPING_SEED_CSV", str(tmp_path / "no-seed.csv"))
    db = tmp_path / "events.duckdb"
    c = duckdb.connect(str(db))
    ensure_events_schema(c)
    ensure_identity_schema(c)
    store.upsert_mapping(c, "alice@x.com", "ops")
    c.close()
    store.invalidate_cache()
    monkeypatch.setenv("AEUF_DB", str(db))
    out = store.load_mapping(None)
    assert out == {"alice@x.com": "ops"}


def test_list_mappings_includes_timestamps(conn):
    store.upsert_mapping(conn, "alice@x.com", "ops")
    rows = store.list_mappings(conn)
    assert len(rows) == 1
    assert rows[0]["email"] == "alice@x.com"
    assert rows[0]["practice"] == "ops"
    assert rows[0]["created_at"] is not None
