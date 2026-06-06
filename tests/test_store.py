"""Tests for the DuckDB store: additive schema migration + name-based insert."""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

from aeuf.adapters import claude_code
from aeuf.adapters.claude_code import ingest as cc_ingest
from aeuf.adapters.copilot import ingest as cp_ingest
from aeuf.adapters.copilot import load_csv as cp_load
from aeuf.adapters.copilot import transform as cp_transform
from aeuf.core.schema import CANONICAL_EVENT_COLUMNS
from aeuf.core.store import (
    EVENTS_HASH_SCHEME_VERSION,
    SchemaMigrationError,
    _stale_vendors,
    check_events_hash_scheme,
    connect,
    ensure_events_schema,
    insert_events,
    stamp_vendor_scheme,
)

FIXTURE = Path(__file__).parent / "fixtures" / "copilot_minimal.csv"
AIUSAGE_FIXTURE = Path(__file__).parent / "fixtures" / "copilot_aiusage_minimal.csv"
CC_FIXTURE = Path(__file__).parent / "fixtures" / "claude_code_minimal.json"


def _columns(conn, table: str = "events") -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ?",
            [table],
        ).fetchall()
    }


def _create_legacy_events(conn, *, omit: str) -> None:
    """Create an events table as it existed before a given canonical column."""
    lines = []
    for c in CANONICAL_EVENT_COLUMNS:
        if c.name == omit:
            continue
        nullable = "" if c.nullable else " NOT NULL"
        lines.append(f"    {c.name} {c.duckdb_type}{nullable}")
    cols = ",\n".join(lines)
    conn.execute(f"CREATE TABLE events (\n{cols},\n    PRIMARY KEY (source_row_hash)\n);")


@pytest.mark.parametrize("omit", ["repository", "unit_type"])
def test_ensure_schema_is_additive_for_legacy_db(tmp_path: Path, omit: str):
    """A DB created before a (nullable) column existed gains it without a rebuild."""
    conn = connect(tmp_path / "legacy.duckdb")
    _create_legacy_events(conn, omit=omit)
    assert omit not in _columns(conn)
    # ensure_events_schema must add it additively (not error on the existing table).
    ensure_events_schema(conn)
    assert omit in _columns(conn)
    conn.close()


def test_migration_refuses_notnull_column(tmp_path: Path):
    """A NOT NULL canonical column missing from a populated table can't be
    back-filled — refuse loudly rather than create a split-brain schema."""
    conn = connect(tmp_path / "legacy.duckdb")
    _create_legacy_events(conn, omit="vendor")  # vendor is NOT NULL
    with pytest.raises(SchemaMigrationError, match="NOT NULL"):
        ensure_events_schema(conn)
    conn.close()


def test_hash_scheme_stamps_fresh_db(tmp_path: Path):
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    v = conn.execute(
        "SELECT value FROM _aeuf_meta WHERE key = 'events_hash_scheme'"
    ).fetchone()
    assert v is not None and int(v[0]) == EVENTS_HASH_SCHEME_VERSION
    conn.close()


def test_hash_scheme_warns_on_legacy_rows(tmp_path: Path, caplog):
    """Rows present with no (or older) scheme stamp must warn about duplication."""
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    insert_events(conn, cp_ingest(FIXTURE, source="x"))
    conn.execute("DELETE FROM _aeuf_meta")  # simulate a pre-versioning DB (no scheme stamps)  # pre-versioning DB
    with caplog.at_level(logging.WARNING, logger="aeuf.core.store"):
        ensure_events_schema(conn)
    assert any("hash scheme" in r.message.lower() for r in caplog.records)
    conn.close()


def test_check_events_hash_scheme_clean_returns_none(tmp_path: Path):
    """A fresh (stamped) DB is not stale → UI shows nothing."""
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    insert_events(conn, cp_ingest(FIXTURE, source="x"))
    assert check_events_hash_scheme(conn) is None
    conn.close()


def test_check_events_hash_scheme_stale_returns_message(tmp_path: Path):
    """A populated pre-version DB yields a UI-surfaceable warning string."""
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    insert_events(conn, cp_ingest(FIXTURE, source="x"))
    conn.execute("DELETE FROM _aeuf_meta")  # simulate a pre-versioning DB (no scheme stamps)
    msg = check_events_hash_scheme(conn)
    assert msg is not None and "duplicate" in msg.lower()
    conn.close()


def test_hash_scheme_self_heals_after_rebuild(tmp_path: Path):
    """Clearing events (the documented rebuild) re-stamps a clean scheme version."""
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    insert_events(conn, cp_ingest(FIXTURE, source="x"))
    conn.execute("DELETE FROM _aeuf_meta")  # simulate a pre-versioning DB (no scheme stamps)
    conn.execute("DELETE FROM events")  # operator rebuild step
    ensure_events_schema(conn)
    v = conn.execute(
        "SELECT value FROM _aeuf_meta WHERE key = 'events_hash_scheme'"
    ).fetchone()
    assert v is not None and int(v[0]) == EVENTS_HASH_SCHEME_VERSION
    conn.close()


def test_per_vendor_scheme_heals_independently(tmp_path: Path):
    """copilot heals via delete+reingest; claude-code via in-place re-hash — each on its own."""
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    insert_events(conn, cp_ingest(FIXTURE, source="cp"))
    insert_events(conn, cc_ingest(CC_FIXTURE, actor="alice", source="cc"))
    # Simulate a pre-version DB: drop every scheme stamp → both vendors read as legacy.
    conn.execute("DELETE FROM _aeuf_meta")
    assert {v for v, _, _ in _stale_vendors(conn)} == {"copilot", "claude-code"}

    # copilot: delete its rows + re-ingest → copilot heals to v2, claude-code still stale.
    conn.execute("DELETE FROM events WHERE vendor = 'copilot'")
    insert_events(conn, cp_ingest(FIXTURE, source="cp2"))
    assert {v for v, _, _ in _stale_vendors(conn)} == {"claude-code"}

    # claude-code: in-place re-hash + stamp → all clear, banner gone.
    claude_code.rehash_canonical_rows(conn)
    stamp_vendor_scheme(conn, "claude-code")
    assert _stale_vendors(conn) == []
    assert check_events_hash_scheme(conn) is None
    conn.close()


def test_insert_does_not_stamp_vendor_with_preexisting_rows(tmp_path: Path):
    """Mixed-scheme protection: re-ingesting a vendor that already has rows must NOT
    self-stamp v2 — those prior rows could be legacy-hashed, so the banner must persist."""
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    insert_events(conn, cp_ingest(FIXTURE, source="cp"))
    conn.execute("DELETE FROM _aeuf_meta")  # simulate pre-version (legacy) rows present
    # Re-ingest the same vendor WITHOUT clearing its rows → rows pre-exist → no v2 stamp.
    insert_events(conn, cp_ingest(FIXTURE, source="cp2"))
    assert "copilot" in {v for v, _, _ in _stale_vendors(conn)}
    conn.close()


def test_rehash_claude_is_exact_and_idempotent(tmp_path: Path):
    """The in-place re-hash reproduces the EXACT v2 hashes a fresh ingest would write,
    so preserved claude-code rows upsert (not duplicate) against future re-uploads."""
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    insert_events(conn, cc_ingest(CC_FIXTURE, actor="alice", source="x"))
    before = {r[0] for r in conn.execute(
        "SELECT source_row_hash FROM events WHERE vendor = 'claude-code'"
    ).fetchall()}
    assert before  # the fixture produced rows

    # Already v2 → idempotent no-op.
    assert claude_code.rehash_canonical_rows(conn) == 0

    # Corrupt the hashes (simulate a legacy scheme), then re-hash → exact restoration.
    conn.execute(
        "UPDATE events SET source_row_hash = 'legacy_' || source_row_hash "
        "WHERE vendor = 'claude-code'"
    )
    assert claude_code.rehash_canonical_rows(conn) == len(before)
    after = {r[0] for r in conn.execute(
        "SELECT source_row_hash FROM events WHERE vendor = 'claude-code'"
    ).fetchall()}
    assert after == before  # byte-exact match to a fresh ingest
    conn.close()


def test_ensure_schema_is_idempotent(tmp_path: Path):
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    before = _columns(conn)
    ensure_events_schema(conn)
    ensure_events_schema(conn)
    assert _columns(conn) == before
    conn.close()


def test_insert_is_idempotent(tmp_path: Path):
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)
    ev = cp_ingest(FIXTURE, source="test")
    new1, total1 = insert_events(conn, ev)
    assert new1 == len(ev)
    new2, total2 = insert_events(conn, ev)
    assert new2 == 0, "re-inserting identical rows must add nothing"
    assert total2 == total1
    conn.close()


def test_reupload_with_grown_measure_upserts_not_duplicates(tmp_path: Path):
    """The partial-month workflow: re-uploading the same month with a still-open
    day's numbers grown must UPDATE the row in place, not add a twin."""
    conn = connect(tmp_path / "e.duckdb")
    ensure_events_schema(conn)

    day1 = cp_ingest(AIUSAGE_FIXTURE, source="day1")
    n1, tot1 = insert_events(conn, day1)
    assert n1 == len(day1)

    # Day-2 re-upload: same month, row 0's measures grew.
    raw = cp_load(AIUSAGE_FIXTURE)
    raw.loc[0, "quantity"] = raw.loc[0, "quantity"] + 10.0
    raw.loc[0, "aic_gross_amount"] = raw.loc[0, "aic_gross_amount"] + 1.0  # 0.08 -> 1.08
    day2 = cp_transform(raw, source="day2")
    n2, tot2 = insert_events(conn, day2)

    assert tot2 == tot1, "re-upload must not change the row count"
    assert n2 == 0, "no net-new identities on a pure revision"
    # The grown row's cost was overwritten with the new value.
    cost = conn.execute(
        "SELECT native_cost_usd FROM events "
        "WHERE actor_id = 'copilot:synth-org-alpha:alice' AND model = 'GPT-4.1'"
    ).fetchone()[0]
    assert round(cost, 4) == 1.08
    conn.close()


def test_insert_tolerates_migrated_column_order(tmp_path: Path):
    """After migration, `repository` sits at the end of the physical table while
    the staging frame keeps it mid-order. Name-based insert must still align it."""
    conn = connect(tmp_path / "e.duckdb")
    _create_legacy_events(conn, omit="repository")
    ensure_events_schema(conn)  # adds repository at the END of the table
    ev = cp_ingest(AIUSAGE_FIXTURE, source="test")  # repo values mid-frame
    insert_events(conn, ev)
    repos = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT repository FROM events WHERE repository IS NOT NULL"
        ).fetchall()
    }
    # Values must land in the repository column, not be misaligned into another.
    assert "synth-org-alpha/web" in repos
    assert "synth-org-beta/api" in repos
    conn.close()
