"""Department → practice mapping store.

Replaces the image-baked `data/department_to_practice.csv`. The mapping
maps an Entra `department` field (free-text — set by HR per employee) to
one of the project's practice slugs. Used by the Graph sync (see
`aeuf.core.graph_practices`) to stamp `users.practice` from the
authoritative Entra department.

Schema mirrors `bu_role_mapping`:
- DB-backed admin-editable table
- one-time seed migration from CSV on empty table
- per-process cache with invalidate-on-mutate

Two layers of matching live in `graph_practices.map_department_to_practice`:
(a) case-insensitive lookup against the rows in this table, and (b) a
slugified fallback against the set of distinct practice slugs already
present in the mapping. The (b) layer means a new department string close
to one we've seen can sometimes auto-match; admin extends the table to
make matches explicit.

The store is a thin wrapper over `aeuf.core._editable_mapping.MappingTable`
(shared with `bu_role_mapping`); this module keeps the historical
module-level function names as shims because admin endpoints + tests import
them by name. Unlike `bu_role_mapping`, `load_mapping` here always receives
a conn (`readonly_fallback=False`).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from aeuf.core._editable_mapping import MappingTable

if TYPE_CHECKING:
    from pathlib import Path

    import duckdb


def department_to_practice_ddl(table: str = "department_to_practice") -> str:
    """PK is the lower-cased department string so lookup is case-insensitive."""
    return (
        f"CREATE TABLE IF NOT EXISTS {table} (\n"
        "    department_lower  VARCHAR NOT NULL PRIMARY KEY,\n"
        "    department        VARCHAR NOT NULL,\n"
        "    practice_slug     VARCHAR NOT NULL,\n"
        "    created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,\n"
        "    updated_at        TIMESTAMP\n"
        ");"
    )


def _normalise_department(value: str | None) -> str:
    return (value or "").strip().lower()


_table = MappingTable(
    table="department_to_practice",
    key_column="department_lower",
    display_column="department",
    value_column="practice_slug",
    normalise_key=_normalise_department,
    seed_env_var="AEUF_DEPT_PRACTICE_SEED_CSV",
    seed_default_path="data/department_to_practice.csv",
    readonly_fallback=False,
)


def _seed_from_csv(conn: duckdb.DuckDBPyConnection, csv_path: Path) -> int:
    return _table.seed_from_csv(conn, csv_path)


def ensure_department_to_practice_schema(conn: duckdb.DuckDBPyConnection) -> None:
    """Create the table; one-time seed from CSV when empty.

    Seed source: `AEUF_DEPT_PRACTICE_SEED_CSV` env var (default
    `data/department_to_practice.csv`). Same idempotency contract as
    `bu_role_mapping`: never re-seeds once the table has rows.
    """
    _table.ensure_schema(conn)


def invalidate_cache() -> None:
    _table.invalidate_cache()


def load_mapping(conn: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """Return department_lower → practice_slug, cached per-process.

    Matches the contract `aeuf.core.graph_practices.map_department_to_practice`
    consumes — a flat dict that admin code can pass straight through. The
    cache miss-fill is atomic under the lock so concurrent cold readers
    coalesce into one DB roundtrip.
    """
    return _table.load_mapping(conn)


def list_mappings(conn: duckdb.DuckDBPyConnection) -> list[dict]:
    return _table.list_mappings(conn)


def upsert_mapping(
    conn: duckdb.DuckDBPyConnection, department: str, practice_slug: str
) -> None:
    _table.upsert_mapping(conn, department, practice_slug)


def delete_mapping(conn: duckdb.DuckDBPyConnection, department: str) -> int:
    return _table.delete_mapping(conn, department)
