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
"""
from __future__ import annotations

import csv
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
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


def _seed_from_csv(conn: duckdb.DuckDBPyConnection, csv_path: Path) -> int:
    if not csv_path.exists():
        return 0
    rows: list[tuple[str, str, str]] = []
    with open(csv_path, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            dept_norm = _normalise_department(row.get("department"))
            slug = (row.get("practice_slug") or "").strip().lower()
            if dept_norm and slug:
                rows.append((dept_norm, row.get("department") or dept_norm, slug))
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO department_to_practice (department_lower, department, practice_slug) "
        "VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
        rows,
    )
    return len(rows)


def ensure_department_to_practice_schema(conn: duckdb.DuckDBPyConnection) -> None:
    """Create the table; one-time seed from CSV when empty.

    Seed source: `AEUF_DEPT_PRACTICE_SEED_CSV` env var (default
    `data/department_to_practice.csv`). Same idempotency contract as
    `bu_role_mapping`: never re-seeds once the table has rows.
    """
    conn.execute(department_to_practice_ddl())
    existing = conn.execute(
        "SELECT COUNT(*) FROM department_to_practice"
    ).fetchone()[0]
    if existing > 0:
        return
    seed_path = Path(
        os.environ.get(
            "AEUF_DEPT_PRACTICE_SEED_CSV",
            "data/department_to_practice.csv",
        )
    )
    _seed_from_csv(conn, seed_path)


# ── In-process cache ─────────────────────────────────────────────────────────
_cache_lock = threading.Lock()
_cache: dict[str, str] | None = None


def invalidate_cache() -> None:
    global _cache
    with _cache_lock:
        _cache = None


def load_mapping(conn: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """Return department_lower → practice_slug, cached per-process.

    Matches the contract `aeuf.core.graph_practices.map_department_to_practice`
    consumes — a flat dict that admin code can pass straight through. The
    cache miss-fill is atomic under the lock so concurrent cold readers
    coalesce into one DB roundtrip.
    """
    global _cache
    with _cache_lock:
        if _cache is not None:
            return _cache
        rows = conn.execute(
            "SELECT department_lower, practice_slug FROM department_to_practice"
        ).fetchall()
        _cache = {r[0]: r[1] for r in rows}
        return _cache


def list_mappings(conn: duckdb.DuckDBPyConnection) -> list[dict]:
    rows = conn.execute(
        "SELECT department, practice_slug, created_at, updated_at "
        "FROM department_to_practice ORDER BY department"
    ).fetchall()
    return [
        {
            "department": r[0],
            "practice_slug": r[1],
            "created_at": r[2],
            "updated_at": r[3],
        }
        for r in rows
    ]


def upsert_mapping(
    conn: duckdb.DuckDBPyConnection, department: str, practice_slug: str
) -> None:
    dept_norm = _normalise_department(department)
    if not dept_norm or not practice_slug.strip():
        raise ValueError("department and practice_slug are required")
    # EXCLUDED.updated_at on the right-hand side, not bare CURRENT_TIMESTAMP —
    # DuckDB's UPDATE SET parser treats unqualified identifiers as column refs.
    conn.execute(
        "INSERT INTO department_to_practice (department_lower, department, practice_slug, updated_at) "
        "VALUES (?, ?, ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT (department_lower) DO UPDATE SET "
        "  department = EXCLUDED.department, "
        "  practice_slug = EXCLUDED.practice_slug, "
        "  updated_at = EXCLUDED.updated_at",
        [dept_norm, department.strip(), practice_slug.strip().lower()],
    )
    invalidate_cache()


def delete_mapping(conn: duckdb.DuckDBPyConnection, department: str) -> int:
    dept_norm = _normalise_department(department)
    if not dept_norm:
        return 0
    before = conn.execute(
        "SELECT COUNT(*) FROM department_to_practice WHERE department_lower = ?",
        [dept_norm],
    ).fetchone()[0]
    conn.execute(
        "DELETE FROM department_to_practice WHERE department_lower = ?",
        [dept_norm],
    )
    invalidate_cache()
    return before
