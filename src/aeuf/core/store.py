"""DuckDB store helpers shared by every adapter and the normalise step."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import duckdb
    import pandas as pd

from aeuf.core.schema import CANONICAL_EVENT_COLUMNS, column_names, duckdb_ddl

log = logging.getLogger(__name__)


def _upsert_sql(table: str, staging: str) -> str:
    """Name-based idempotent UPSERT keyed on the identity PRIMARY KEY.

    `INSERT OR REPLACE` (not OR IGNORE): re-ingesting a row whose IDENTITY
    (`source_row_hash`) already exists overwrites its measures. This is what makes
    partial-month re-uploads correct — a still-open day whose numbers grew between
    exports replaces its prior row instead of inserting a duplicate. Identical
    re-uploads are a no-op (same values replace themselves).

    Columns are matched by NAME (not position), so the staging DataFrame and the
    target table may carry the canonical columns in any order — which keeps inserts
    correct after an additive ALTER TABLE migration, where a newly-added column
    lands at the end of the physical table rather than its canonical position.
    """
    cols = column_names()
    targets = ", ".join(cols)
    selects = ", ".join(
        "CAST(event_date AS DATE) AS event_date" if c == "event_date" else c
        for c in cols
    )
    return f"INSERT OR REPLACE INTO {table} ({targets}) SELECT {selects} FROM {staging}"


# Identity of the `events` row-hash contract. Bump when the meaning of
# source_row_hash changes (a stale DB then needs a rebuild, not a re-ingest).
#   1 = content hash (incl. quantity/aic_quantity) — pre-Jun 2026.
#   2 = identity hash (date/actor/product/sku/model/repository).
EVENTS_HASH_SCHEME_VERSION: int = 2


class SchemaMigrationError(RuntimeError):
    """An additive migration cannot be performed safely."""


def connect(path: str | Path) -> duckdb.DuckDBPyConnection:
    """Open (or create) a DuckDB database at `path`."""
    import duckdb
    return duckdb.connect(str(path))


def _read_scheme(conn: duckdb.DuckDBPyConnection) -> tuple[int | None, int]:
    """(stored hash-scheme version or None, current event row count). Assumes
    `_aeuf_meta` and `events` exist."""
    row = conn.execute("SELECT value FROM _aeuf_meta WHERE key = 'events_hash_scheme'").fetchone()
    stored = int(row[0]) if row else None
    n_rows = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    return stored, n_rows


def _stale_scheme_message(stored: int | None, n_rows: int) -> str:
    return (
        f"The events store holds {n_rows:,} rows under hash scheme "
        f"v{stored if stored is not None else 'legacy(content)'}, but the code is at "
        f"v{EVENTS_HASH_SCHEME_VERSION}. source_row_hash changed meaning, so re-ingesting an "
        "already-loaded period will DUPLICATE rows instead of upserting. Rebuild: clear the "
        "events table and re-ingest the cumulative exports."
    )


def check_events_hash_scheme(conn: duckdb.DuckDBPyConnection) -> str | None:
    """Read-only: return a human warning if `events` holds rows under an older
    hash scheme, else None. Safe to call from the UI after `ensure_events_schema`.
    """
    has_meta = conn.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_name = '_aeuf_meta' AND table_schema = current_schema()"
    ).fetchone()
    if not has_meta:
        return None
    stored, n_rows = _read_scheme(conn)
    if stored == EVENTS_HASH_SCHEME_VERSION or n_rows == 0:
        return None
    return _stale_scheme_message(stored, n_rows)


def _guard_hash_scheme(conn: duckdb.DuckDBPyConnection) -> None:
    """Stamp a fresh `events` table with the current hash scheme, or warn loudly
    if a populated table predates it.

    Re-keying source_row_hash means old-scheme rows and new-scheme rows for the
    same logical bucket no longer collide, so re-ingesting an already-present
    period would DUPLICATE rather than upsert. We cannot auto-fix (the raw source
    columns needed to recompute old hashes are not retained), so we surface it in
    logs AND (via `check_events_hash_scheme`) in the Upload UI. A fresh/empty
    table is stamped; a rebuild (clear + re-ingest) self-heals back to a clean stamp.
    """
    conn.execute("CREATE TABLE IF NOT EXISTS _aeuf_meta (key VARCHAR PRIMARY KEY, value VARCHAR)")
    stored, n_rows = _read_scheme(conn)
    if stored == EVENTS_HASH_SCHEME_VERSION:
        return
    if n_rows == 0:
        conn.execute(
            "INSERT OR REPLACE INTO _aeuf_meta VALUES ('events_hash_scheme', ?)",
            [str(EVENTS_HASH_SCHEME_VERSION)],
        )
        return
    log.warning("%s", _stale_scheme_message(stored, n_rows))


def ensure_events_schema(conn: duckdb.DuckDBPyConnection, table: str = "events") -> None:
    """Create the canonical events table, additively migrating an existing one.

    A database created before a canonical column was added keeps working: any
    nullable canonical column missing from the live table is appended via ALTER
    TABLE ADD COLUMN. Migrations are additive only; columns are never dropped or
    retyped here, and a NOT NULL canonical column cannot be back-filled onto
    populated rows (raises) — ship such columns as nullable.
    """
    conn.execute(duckdb_ddl(table))
    existing = {
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = ? AND table_schema = current_schema()",
            [table],
        ).fetchall()
    }
    for c in CANONICAL_EVENT_COLUMNS:
        if c.name not in existing:
            if not c.nullable:
                raise SchemaMigrationError(
                    f"cannot add NOT NULL column {c.name!r} to existing table {table!r}: "
                    "populated rows have no value to back-fill. Ship additive columns as "
                    "nullable, or perform an explicit data migration."
                )
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {c.name} {c.duckdb_type}")
    if table == "events":
        _guard_hash_scheme(conn)


def insert_events(
    conn: duckdb.DuckDBPyConnection,
    df: pd.DataFrame,
    *,
    table: str = "events",
    staging: str = "staging",
) -> tuple[int, int]:
    """Upsert canonical events on the identity key. Returns (net_new_rows, total_after).

    `net_new_rows` counts rows whose identity did not previously exist. A re-upload
    that only revises existing rows' measures returns 0 — the values are updated in
    place (see `_upsert_sql`), so the count is unchanged.
    """
    conn.register(staging, df)
    try:
        n_before = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        conn.execute(_upsert_sql(table, staging))
        n_after = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        return n_after - n_before, n_after
    finally:
        conn.unregister(staging)
