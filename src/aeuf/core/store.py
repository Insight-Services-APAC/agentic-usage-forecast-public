"""DuckDB store helpers shared by every adapter and the normalise step."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import duckdb
    import pandas as pd

from aeuf.core.schema import duckdb_ddl

# Insert SQL is parameterised on the staging view name so callers can supply
# either a registered DataFrame view or any other DuckDB-visible relation.
_IDEMPOTENT_INSERT = (
    "INSERT OR IGNORE INTO {table} "
    "SELECT * REPLACE (CAST(event_date AS DATE) AS event_date) FROM {staging}"
)


def connect(path: str | Path) -> duckdb.DuckDBPyConnection:
    """Open (or create) a DuckDB database at `path`."""
    import duckdb
    return duckdb.connect(str(path))


def ensure_events_schema(conn: duckdb.DuckDBPyConnection) -> None:
    """Create the canonical events table if it does not exist."""
    conn.execute(duckdb_ddl())


def insert_events(
    conn: duckdb.DuckDBPyConnection,
    df: pd.DataFrame,
    *,
    table: str = "events",
    staging: str = "staging",
) -> tuple[int, int]:
    """Insert canonical events idempotently. Returns (new_rows, total_after)."""
    conn.register(staging, df)
    try:
        n_before = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        conn.execute(_IDEMPOTENT_INSERT.format(table=table, staging=staging))
        n_after = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        return n_after - n_before, n_after
    finally:
        conn.unregister(staging)
