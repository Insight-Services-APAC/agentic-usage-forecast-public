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
"""
from __future__ import annotations

import csv
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from aeuf.core.identity import normalise_email as _normalise_email

if TYPE_CHECKING:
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


def _seed_from_csv(conn: duckdb.DuckDBPyConnection, csv_path: Path) -> int:
    """Read a `email,practice` CSV and insert rows into bu_role_mapping.

    Only called when the table is freshly created (no existing rows). Returns
    the number of rows inserted. Empty CSV / missing CSV → 0 rows.
    """
    if not csv_path.exists():
        return 0
    rows: list[tuple[str, str, str]] = []
    with open(csv_path, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            email = _normalise_email(row.get("email"))
            practice = (row.get("practice") or "").strip().lower()
            if email and practice:
                rows.append((email, row.get("email") or email, practice))
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO bu_role_mapping (email_lower, email, practice) VALUES (?, ?, ?) "
        "ON CONFLICT DO NOTHING",
        rows,
    )
    return len(rows)


def ensure_bu_role_mapping_schema(conn: duckdb.DuckDBPyConnection) -> None:
    """Create the table if missing; one-time seed from the env-pointed CSV.

    Seed source: `AEUF_BU_ROLE_MAPPING_SEED_CSV` env var (default
    `data/bu_role_mapping.csv`). Idempotent — if the table already has any
    rows the seed step is a no-op. After the first deploy the env var can
    be removed; the CSV can be deleted from the image.
    """
    conn.execute(bu_role_mapping_ddl())
    existing = conn.execute("SELECT COUNT(*) FROM bu_role_mapping").fetchone()[0]
    if existing > 0:
        return
    seed_path = Path(os.environ.get("AEUF_BU_ROLE_MAPPING_SEED_CSV", "data/bu_role_mapping.csv"))
    _seed_from_csv(conn, seed_path)


# ── In-process cache ─────────────────────────────────────────────────────────
_cache_lock = threading.Lock()
_cache: dict[str, str] | None = None


def invalidate_cache() -> None:
    """Drop the cached mapping so the next read pulls fresh from the DB.

    Called by every mutating admin endpoint (create / update / delete) right
    after the DB write commits. Safe to call from any thread; idempotent.
    """
    global _cache
    with _cache_lock:
        _cache = None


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
    coalesces into one DB roundtrip rather than N. Lock is held for the
    duration of the read (~5ms typical), acceptable on a single-replica
    deployment topology (see module docstring).
    """
    global _cache
    with _cache_lock:
        if _cache is not None:
            return _cache
        own_conn = False
        if conn is None:
            db_path = Path(os.environ.get("AEUF_DB", "data/events.duckdb"))
            if not db_path.exists():
                return {}
            import duckdb as _duckdb
            conn = _duckdb.connect(str(db_path), read_only=True)
            own_conn = True
        try:
            rows = conn.execute(
                "SELECT email_lower, practice FROM bu_role_mapping"
            ).fetchall()
        finally:
            if own_conn:
                conn.close()
        _cache = {r[0]: r[1] for r in rows}
        return _cache


def list_mappings(conn: duckdb.DuckDBPyConnection) -> list[dict]:
    """Admin-UI shape: full rows with original-case email + timestamps."""
    rows = conn.execute(
        "SELECT email, practice, created_at, updated_at "
        "FROM bu_role_mapping ORDER BY email"
    ).fetchall()
    return [
        {"email": r[0], "practice": r[1], "created_at": r[2], "updated_at": r[3]}
        for r in rows
    ]


def upsert_mapping(
    conn: duckdb.DuckDBPyConnection, email: str, practice: str
) -> None:
    """Insert or overwrite one row. Normalises the email on the PK while
    preserving the supplied casing for display."""
    email_lower = _normalise_email(email)
    if not email_lower or not practice.strip():
        raise ValueError("email and practice are required")
    # EXCLUDED.updated_at references the timestamp we just put in the INSERT
    # VALUES, so the same wall-clock value covers both insert-new and update.
    # DuckDB's parser reads bare `CURRENT_TIMESTAMP` in DO UPDATE SET as a
    # column reference (not the function), hence the EXCLUDED.* round-trip.
    conn.execute(
        "INSERT INTO bu_role_mapping (email_lower, email, practice, updated_at) "
        "VALUES (?, ?, ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT (email_lower) DO UPDATE SET "
        "  email = EXCLUDED.email, practice = EXCLUDED.practice, "
        "  updated_at = EXCLUDED.updated_at",
        [email_lower, email.strip(), practice.strip().lower()],
    )
    invalidate_cache()


def delete_mapping(conn: duckdb.DuckDBPyConnection, email: str) -> int:
    """Delete by email (case-insensitive). Returns the number of rows removed
    (0 or 1)."""
    email_lower = _normalise_email(email)
    if not email_lower:
        return 0
    before = conn.execute(
        "SELECT COUNT(*) FROM bu_role_mapping WHERE email_lower = ?",
        [email_lower],
    ).fetchone()[0]
    conn.execute(
        "DELETE FROM bu_role_mapping WHERE email_lower = ?",
        [email_lower],
    )
    invalidate_cache()
    return before
