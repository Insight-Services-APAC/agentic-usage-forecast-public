"""BU-role (email → practice) mapping store.

This table replaces the runtime-read `data/bu_role_mapping.csv` that previously
shipped baked into the container image. The CSV was load-bearing — every
request involving an `aeuf.bu_owner` user called `_load_bu_mapping()` which
re-parsed the file from disk — and image-baked, which meant any change required
a rebuild + redeploy. Moving it to the DB means an admin can edit mappings
through the dashboard, and the mapping survives container restarts without
relying on the Azure Files mount having the latest CSV.

On first-run, the schema-ensure step seeds the table from a small Python
literal if (a) the table is empty AND (b) `AEUF_BU_ROLE_MAPPING_SEED_CSV`
points at a CSV that exists. Once the table has rows the seed is never
re-applied — the DB is canonical.

Reads are cached per-process via a module-level dict; mutating endpoints
must call `invalidate_cache()` to keep replicas consistent within the
single-replica deployment topology. The cache is intentionally simple — we
don't try to cross-replica invalidate because the Container App is
configured with `minReplicas=1, maxReplicas=1` (DuckDB single-writer).

The store is a thin wrapper over `aeuf.core._editable_mapping.MappingTable`
(shared with `department_to_practice`); this module keeps the historical
module-level function names as shims because admin endpoints + tests import
them by name. `load_mapping` here has the read-only `AEUF_DB` fallback
(`readonly_fallback=True`) for the conn-free request hot path.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from aeuf.core._editable_mapping import MappingTable
from aeuf.core.identity import normalise_email as _normalise_email

if TYPE_CHECKING:
    from pathlib import Path

    import duckdb


def bu_role_mapping_ddl(table: str = "bu_role_mapping") -> str:
    """DDL for the bu_role_mapping table.

    The PK is the lower-cased email. We store email as-supplied for display
    but always match on the normalised form (see `_normalise_email`).
    """
    return (
        f"CREATE TABLE IF NOT EXISTS {table} (\n"
        "    email_lower    VARCHAR NOT NULL PRIMARY KEY,\n"
        "    email          VARCHAR NOT NULL,\n"
        "    practice       VARCHAR NOT NULL,\n"
        "    created_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,\n"
        "    updated_at     TIMESTAMP\n"
        ");"
    )


_table = MappingTable(
    table="bu_role_mapping",
    key_column="email_lower",
    display_column="email",
    value_column="practice",
    normalise_key=_normalise_email,
    seed_env_var="AEUF_BU_ROLE_MAPPING_SEED_CSV",
    seed_default_path="data/bu_role_mapping.csv",
    readonly_fallback=True,
)


def _seed_from_csv(conn: duckdb.DuckDBPyConnection, csv_path: Path) -> int:
    """Read a `email,practice` CSV and insert rows into bu_role_mapping.

    Only called when the table is freshly created (no existing rows). Returns
    the number of rows inserted. Empty CSV / missing CSV → 0 rows.
    """
    return _table.seed_from_csv(conn, csv_path)


def ensure_bu_role_mapping_schema(conn: duckdb.DuckDBPyConnection) -> None:
    """Create the table if missing; one-time seed from the env-pointed CSV.

    Seed source: `AEUF_BU_ROLE_MAPPING_SEED_CSV` env var (default
    `data/bu_role_mapping.csv`). Idempotent — if the table already has any
    rows the seed step is a no-op. After the first deploy the env var can
    be removed; the CSV can be deleted from the image.
    """
    _table.ensure_schema(conn)


def invalidate_cache() -> None:
    """Drop the cached mapping so the next read pulls fresh from the DB.

    Called by every mutating admin endpoint (create / update / delete) right
    after the DB write commits. Safe to call from any thread; idempotent.
    """
    _table.invalidate_cache()


def load_mapping(
    conn: duckdb.DuckDBPyConnection | None = None,
) -> dict[str, str]:
    """Read the full email-lower → practice mapping, cached per-process.

    Cache-hit path is conn-free: callers in the request hot path (e.g.,
    `design_app.auth._load_bu_mapping`) pass `None` and skip the DB
    roundtrip on every request after the first. Cache lives until
    `invalidate_cache()` is called by a mutating endpoint.

    Cache-miss path: if a conn is supplied use it; else open a short-lived
    read-only conn from `AEUF_DB`. The read-only conn is the safe default;
    this function only ever reads.

    The whole miss-fill happens under the lock so a burst of cold readers
    coalesces into one DB roundtrip rather than N.
    """
    return _table.load_mapping(conn)


def list_mappings(conn: duckdb.DuckDBPyConnection) -> list[dict]:
    """Admin-UI shape: full rows with original-case email + timestamps."""
    return _table.list_mappings(conn)


def upsert_mapping(
    conn: duckdb.DuckDBPyConnection, email: str, practice: str
) -> None:
    """Insert or overwrite one row. Normalises the email on the PK while
    preserving the supplied casing for display."""
    _table.upsert_mapping(conn, email, practice)


def delete_mapping(conn: duckdb.DuckDBPyConnection, email: str) -> int:
    """Delete by email (case-insensitive). Returns the number of rows removed
    (0 or 1)."""
    return _table.delete_mapping(conn, email)
