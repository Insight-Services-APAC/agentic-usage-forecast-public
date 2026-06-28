"""Shared base for the admin-editable, DB-backed mapping stores.

`bu_role_mapping` and `department_to_practice` were ~90% identical: a
two-column lookup table (a normalised key → a value), an idempotent
one-time CSV seed on an empty table, a per-process read cache guarded by a
lock with invalidate-on-mutate, and the same CRUD surface. This module
factors that out into `MappingTable`; each store instantiates one and
re-exports its methods as module-level shims so the public surface (the
names admin endpoints + tests import) is preserved byte-for-byte.

The one genuine divergence is `bu_role_mapping.load_mapping`, which the
request hot path (`design_app.auth._load_bu_mapping`) calls with no conn:
it opens a short-lived read-only conn from `AEUF_DB` (and returns `{}` if
that DB file does not exist yet). `department_to_practice.load_mapping`
always receives a conn. The `readonly_fallback` flag selects between the
two behaviours.

Cache topology, idempotency and the single-replica (`minReplicas=1,
maxReplicas=1`, DuckDB single-writer) assumptions are unchanged from the
original modules — see their docstrings.
"""
from __future__ import annotations

import csv
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import duckdb


class MappingTable:
    """A DB-backed, admin-editable, cached two-column mapping table.

    Parameterised by the table/column names, the key-normalise function, the
    seed env-var + default path, and `readonly_fallback` (whether
    `load_mapping` may open its own read-only conn from `AEUF_DB` when called
    with no conn).
    """

    def __init__(
        self,
        *,
        table: str,
        key_column: str,
        display_column: str,
        value_column: str,
        normalise_key: Callable[[str | None], str],
        seed_env_var: str,
        seed_default_path: str,
        readonly_fallback: bool,
    ) -> None:
        self.table = table
        self.key_column = key_column
        self.display_column = display_column
        self.value_column = value_column
        self.normalise_key = normalise_key
        self.seed_env_var = seed_env_var
        self.seed_default_path = seed_default_path
        self.readonly_fallback = readonly_fallback
        # Per-instance cache + lock — each mapping table caches independently.
        self._cache_lock = threading.Lock()
        self._cache: dict[str, str] | None = None

    # ── Schema ───────────────────────────────────────────────────────────────
    def ddl(self) -> str:
        """DDL for the mapping table. PK is the normalised key column."""
        return (
            f"CREATE TABLE IF NOT EXISTS {self.table} (\n"
            f"    {self.key_column}     VARCHAR NOT NULL PRIMARY KEY,\n"
            f"    {self.display_column} VARCHAR NOT NULL,\n"
            f"    {self.value_column}   VARCHAR NOT NULL,\n"
            "    created_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,\n"
            "    updated_at     TIMESTAMP\n"
            ");"
        )

    def seed_from_csv(self, conn: duckdb.DuckDBPyConnection, csv_path: Path) -> int:
        """Read a `<display>,<value>` CSV and insert rows.

        Only called when the table is freshly created (no existing rows).
        Returns the number of rows inserted. Empty / missing CSV → 0 rows.
        """
        if not csv_path.exists():
            return 0
        rows: list[tuple[str, str, str]] = []
        with open(csv_path, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                key_norm = self.normalise_key(row.get(self.display_column))
                value = (row.get(self.value_column) or "").strip().lower()
                if key_norm and value:
                    rows.append((key_norm, row.get(self.display_column) or key_norm, value))
        if not rows:
            return 0
        conn.executemany(
            f"INSERT INTO {self.table} "
            f"({self.key_column}, {self.display_column}, {self.value_column}) "
            "VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            rows,
        )
        return len(rows)

    def ensure_schema(self, conn: duckdb.DuckDBPyConnection) -> None:
        """Create the table if missing; one-time seed from the env-pointed CSV.

        Idempotent — if the table already has any rows the seed step is a
        no-op. After the first deploy the env var can be removed; the CSV can
        be deleted from the image.
        """
        conn.execute(self.ddl())
        existing = conn.execute(f"SELECT COUNT(*) FROM {self.table}").fetchone()[0]
        if existing > 0:
            return
        seed_path = Path(os.environ.get(self.seed_env_var, self.seed_default_path))
        self.seed_from_csv(conn, seed_path)

    # ── Cache ────────────────────────────────────────────────────────────────
    def invalidate_cache(self) -> None:
        """Drop the cached mapping so the next read pulls fresh from the DB.

        Called by every mutating method (upsert / delete) right after the DB
        write commits. Safe to call from any thread; idempotent.
        """
        with self._cache_lock:
            self._cache = None

    def load_mapping(
        self, conn: duckdb.DuckDBPyConnection | None = None
    ) -> dict[str, str]:
        """Read the full normalised-key → value mapping, cached per-process.

        Cache miss-fill happens under the lock so a burst of cold readers
        coalesces into one DB roundtrip.

        With `readonly_fallback`, the cache-miss path accepts `conn=None` from
        the request hot path: it opens a short-lived read-only conn from
        `AEUF_DB` (returning `{}` if that DB file does not exist yet). Without
        it, a conn is required.
        """
        with self._cache_lock:
            if self._cache is not None:
                return self._cache
            own_conn = False
            if conn is None and self.readonly_fallback:
                db_path = Path(os.environ.get("AEUF_DB", "data/events.duckdb"))
                if not db_path.exists():
                    return {}
                import duckdb as _duckdb
                conn = _duckdb.connect(str(db_path), read_only=True)
                own_conn = True
            try:
                rows = conn.execute(
                    f"SELECT {self.key_column}, {self.value_column} FROM {self.table}"
                ).fetchall()
            finally:
                if own_conn:
                    conn.close()
            self._cache = {r[0]: r[1] for r in rows}
            return self._cache

    def list_mappings(self, conn: duckdb.DuckDBPyConnection) -> list[dict]:
        """Admin-UI shape: full rows with original-case display + timestamps."""
        rows = conn.execute(
            f"SELECT {self.display_column}, {self.value_column}, created_at, updated_at "
            f"FROM {self.table} ORDER BY {self.display_column}"
        ).fetchall()
        return [
            {
                self.display_column: r[0],
                self.value_column: r[1],
                "created_at": r[2],
                "updated_at": r[3],
            }
            for r in rows
        ]

    def upsert_mapping(
        self, conn: duckdb.DuckDBPyConnection, display: str, value: str
    ) -> None:
        """Insert or overwrite one row. Normalises the key on the PK while
        preserving the supplied casing for display."""
        key_norm = self.normalise_key(display)
        if not key_norm or not value.strip():
            raise ValueError(f"{self.display_column} and {self.value_column} are required")
        # EXCLUDED.updated_at references the timestamp we just put in the INSERT
        # VALUES, so the same wall-clock value covers both insert-new and update.
        # DuckDB's parser reads bare `CURRENT_TIMESTAMP` in DO UPDATE SET as a
        # column reference (not the function), hence the EXCLUDED.* round-trip.
        conn.execute(
            f"INSERT INTO {self.table} "
            f"({self.key_column}, {self.display_column}, {self.value_column}, updated_at) "
            "VALUES (?, ?, ?, CURRENT_TIMESTAMP) "
            f"ON CONFLICT ({self.key_column}) DO UPDATE SET "
            f"  {self.display_column} = EXCLUDED.{self.display_column}, "
            f"  {self.value_column} = EXCLUDED.{self.value_column}, "
            "  updated_at = EXCLUDED.updated_at",
            [key_norm, display.strip(), value.strip().lower()],
        )
        self.invalidate_cache()

    def delete_mapping(self, conn: duckdb.DuckDBPyConnection, display: str) -> int:
        """Delete by key (case-insensitive). Returns the number of rows removed
        (0 or 1)."""
        key_norm = self.normalise_key(display)
        if not key_norm:
            return 0
        before = conn.execute(
            f"SELECT COUNT(*) FROM {self.table} WHERE {self.key_column} = ?",
            [key_norm],
        ).fetchone()[0]
        conn.execute(
            f"DELETE FROM {self.table} WHERE {self.key_column} = ?",
            [key_norm],
        )
        self.invalidate_cache()
        return before
