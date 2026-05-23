"""Tests for the department_to_practice DB-backed store + CSV seed migration."""
from __future__ import annotations

import duckdb
import pytest

from aeuf.core import department_to_practice as store
from aeuf.core.identity import ensure_identity_schema
from aeuf.core.store import ensure_events_schema


@pytest.fixture
def conn(tmp_path, monkeypatch):
    """Empty-seed fixture — see comment in test_bu_role_mapping for the why."""
    monkeypatch.setenv("AEUF_DEPT_PRACTICE_SEED_CSV", str(tmp_path / "no-seed.csv"))
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    return c


@pytest.fixture(autouse=True)
def _clear_cache():
    store.invalidate_cache()
    yield
    store.invalidate_cache()


def test_schema_creates_table(conn):
    rows = conn.execute(
        "SELECT table_name FROM duckdb_tables() WHERE schema_name='main'"
    ).fetchall()
    assert any(r[0] == "department_to_practice" for r in rows)


def test_seed_migration_imports_csv(tmp_path, monkeypatch):
    csv = tmp_path / "dept.csv"
    csv.write_text(
        "department,practice_slug\n"
        "AI Apps & Data,data-and-ai\n"
        "  PMO  , pmo\n"
    )
    monkeypatch.setenv("AEUF_DEPT_PRACTICE_SEED_CSV", str(csv))
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    rows = c.execute(
        "SELECT department_lower, practice_slug FROM department_to_practice ORDER BY department_lower"
    ).fetchall()
    assert rows == [
        ("ai apps & data", "data-and-ai"),
        ("pmo", "pmo"),
    ]


def test_seed_skips_when_already_populated(conn, tmp_path, monkeypatch):
    store.upsert_mapping(conn, "Operations", "operations")
    csv = tmp_path / "dept.csv"
    csv.write_text("department,practice_slug\nattacker,admin\n")
    monkeypatch.setenv("AEUF_DEPT_PRACTICE_SEED_CSV", str(csv))
    store.ensure_department_to_practice_schema(conn)
    rows = conn.execute(
        "SELECT department_lower FROM department_to_practice"
    ).fetchall()
    assert rows == [("operations",)]


def test_upsert_and_load(conn):
    store.upsert_mapping(conn, "CTO", "cto")
    assert store.load_mapping(conn) == {"cto": "cto"}


def test_upsert_overwrites(conn):
    store.upsert_mapping(conn, "Operations", "ops")
    store.upsert_mapping(conn, "operations", "operations")
    assert store.load_mapping(conn) == {"operations": "operations"}


def test_delete(conn):
    store.upsert_mapping(conn, "PMO", "pmo")
    assert store.delete_mapping(conn, "pmo") == 1
    assert store.delete_mapping(conn, "PMO") == 0
    assert store.load_mapping(conn) == {}


def test_upsert_rejects_empty(conn):
    with pytest.raises(ValueError):
        store.upsert_mapping(conn, "", "pmo")
    with pytest.raises(ValueError):
        store.upsert_mapping(conn, "PMO", "")


def test_load_mapping_drives_graph_practices_map(conn):
    """The Graph sync calls map_department_to_practice(department, mapping).
    Make sure the dict shape we return is what that function consumes."""
    from aeuf.core.graph_practices import map_department_to_practice
    store.upsert_mapping(conn, "AI Apps & Data", "data-and-ai")
    store.upsert_mapping(conn, "PMO", "pmo")
    mapping = store.load_mapping(conn)
    assert map_department_to_practice("AI Apps & Data", mapping) == "data-and-ai"
    assert map_department_to_practice("pmo", mapping) == "pmo"
    assert map_department_to_practice("Unknown", mapping) is None
