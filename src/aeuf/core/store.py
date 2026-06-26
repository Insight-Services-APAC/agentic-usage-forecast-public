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


def _has_meta(conn: duckdb.DuckDBPyConnection) -> bool:
    return conn.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_name = '_aeuf_meta' AND table_schema = current_schema()"
    ).fetchone() is not None


def _global_scheme(conn: duckdb.DuckDBPyConnection) -> int | None:
    row = conn.execute("SELECT value FROM _aeuf_meta WHERE key = 'events_hash_scheme'").fetchone()
    return int(row[0]) if row else None


def _vendor_effective_scheme(conn: duckdb.DuckDBPyConnection, vendor: str) -> int | None:
    """The per-vendor scheme stamp if present, else the global stamp, else None
    (a pre-versioning / legacy-content DB)."""
    row = conn.execute(
        "SELECT value FROM _aeuf_meta WHERE key = ?", [f"events_hash_scheme:{vendor}"]
    ).fetchone()
    return int(row[0]) if row else _global_scheme(conn)


def stamp_vendor_scheme(
    conn: duckdb.DuckDBPyConnection, vendor: str, version: int = EVENTS_HASH_SCHEME_VERSION,
) -> None:
    """Record that `vendor`'s events rows are under hash scheme `version`. Used by a
    fresh-vendor ingest and by the claude_code in-place re-hash migration."""
    conn.execute("CREATE TABLE IF NOT EXISTS _aeuf_meta (key VARCHAR PRIMARY KEY, value VARCHAR)")
    conn.execute(
        "INSERT OR REPLACE INTO _aeuf_meta VALUES (?, ?)",
        [f"events_hash_scheme:{vendor}", str(version)],
    )


def _stale_vendors(conn: duckdb.DuckDBPyConnection) -> list[tuple[str, int | None, int]]:
    """(vendor, effective_scheme, row_count) for every vendor whose rows are NOT at the
    current scheme. Assumes `_aeuf_meta` + `events` exist."""
    out: list[tuple[str, int | None, int]] = []
    for (vendor,) in conn.execute(
        "SELECT DISTINCT vendor FROM events WHERE vendor IS NOT NULL"
    ).fetchall():
        sch = _vendor_effective_scheme(conn, vendor)
        if sch != EVENTS_HASH_SCHEME_VERSION:
            n = conn.execute("SELECT COUNT(*) FROM events WHERE vendor = ?", [vendor]).fetchone()[0]
            out.append((vendor, sch, n))
    return out


def _stale_scheme_message(stale: list[tuple[str, int | None, int]]) -> str:
    parts = "; ".join(
        f"{v} — {n:,} rows under v{s if s is not None else 'legacy(content)'}"
        for v, s, n in stale
    )
    vendors = {v for v, _, _ in stale}
    fixes = []
    if "copilot" in vendors:
        fixes.append(
            "for copilot, delete that vendor's rows (Admin -> Danger zone -> 'copilot only') "
            "and re-ingest the cumulative exports"
        )
    if "claude-code" in vendors:
        fixes.append(
            "for claude-code, run Admin -> 'Re-hash Claude Code to v2' (preserves the data in "
            "place, no re-upload needed)"
        )
    fix_text = ("; ".join(fixes) + ".") if fixes else "rebuild the affected vendor's rows."
    return (
        f"The events store holds rows under an older hash scheme ({parts}); the code is at "
        f"v{EVENTS_HASH_SCHEME_VERSION}. source_row_hash changed meaning, so re-ingesting an "
        f"already-loaded period for these vendors will DUPLICATE rows instead of upserting. Fix: "
        f"{fix_text}"
    )


def check_events_hash_scheme(conn: duckdb.DuckDBPyConnection) -> str | None:
    """Read-only: a human warning if any vendor's `events` rows are under an older hash
    scheme, else None. Safe to call from the UI after `ensure_events_schema`."""
    if not _has_meta(conn):
        return None
    stale = _stale_vendors(conn)
    return _stale_scheme_message(stale) if stale else None


def _guard_hash_scheme(conn: duckdb.DuckDBPyConnection) -> None:
    """Stamp a fresh `events` table with the current global scheme, or warn loudly if a
    populated table has any vendor predating it.

    Re-keying source_row_hash means old- and new-scheme rows for the same bucket no
    longer collide, so re-ingesting an already-present period would DUPLICATE. copilot
    can't be auto-fixed (raw source columns to recompute old hashes aren't retained) —
    delete + re-ingest. claude_code IS re-hashable in place (see the migration). A
    fresh/empty table is stamped; a rebuild self-heals.
    """
    conn.execute("CREATE TABLE IF NOT EXISTS _aeuf_meta (key VARCHAR PRIMARY KEY, value VARCHAR)")
    n_rows = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    if n_rows == 0:
        conn.execute(
            "INSERT OR REPLACE INTO _aeuf_meta VALUES ('events_hash_scheme', ?)",
            [str(EVENTS_HASH_SCHEME_VERSION)],
        )
        return
    msg = check_events_hash_scheme(conn)
    if msg:
        log.warning("%s", msg)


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
        # A vendor with no prior rows is a fresh load (these rows ARE current-scheme),
        # so we can stamp it v2. A vendor that already had rows is left alone — it could
        # be mixed-scheme, which check_events_hash_scheme must keep flagging.
        fresh_vendors: list[str] = []
        if table == "events" and "vendor" in df.columns:
            for v in df["vendor"].dropna().unique().tolist():
                if conn.execute("SELECT COUNT(*) FROM events WHERE vendor = ?", [v]).fetchone()[0] == 0:
                    fresh_vendors.append(str(v))
        conn.execute(_upsert_sql(table, staging))
        n_after = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if table == "events":
            for v in fresh_vendors:
                stamp_vendor_scheme(conn, v)
        return n_after - n_before, n_after
    finally:
        conn.unregister(staging)
