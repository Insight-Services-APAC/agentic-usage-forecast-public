"""User identity + practice allocation.

Maps vendor-native `actor_id` values (Copilot 'copilot:org:username', Claude Code
'claude-code:_:actor') to a canonical `user_key`. A single user appears as one row
PER VENDOR they use, with practice and plan_type attached.

Design choice: plan_type lives here (per user × vendor), not on events. Plans rarely
change per-event; if a user upgrades Pro → Max, only this table updates. The
`unified_user_costs` view joins on (actor_id, vendor) to produce per-user totals.
"""
from __future__ import annotations

import csv
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import duckdb


def normalise_email(value: str | None) -> str:
    """Single source of truth for email case-insensitivity across modules.

    Every comparison or PK derivation involving an email — Entra principals,
    CSV imports, bu_role_mapping rows, force-admin allowlist — MUST go
    through this. Returns "" for None / whitespace so caller-side
    `if not normalised` checks are uniform.
    """
    return (value or "").strip().lower()


def users_ddl(table: str = "users") -> str:
    return (
        f"CREATE TABLE IF NOT EXISTS {table} (\n"
        "    user_key      VARCHAR NOT NULL,\n"
        "    display_name  VARCHAR NOT NULL,\n"
        "    vendor        VARCHAR NOT NULL,\n"
        "    actor_id      VARCHAR NOT NULL,\n"
        "    plan_type     VARCHAR,\n"
        "    practice      VARCHAR,\n"
        # SSO email — single source of truth for cross-vendor identity. Filled
        # by GitHub SAML sync for Copilot users; supplied at upload time for
        # Claude Code users. Always lowercased.
        "    email         VARCHAR,\n"
        "    PRIMARY KEY (user_key, vendor)\n"
        ");"
    )


def ensure_users_email_column(conn: duckdb.DuckDBPyConnection) -> None:
    """Idempotent migration: add `email` column to an existing users table."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
    if "email" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN email VARCHAR")


def identity_sync_log_ddl(table: str = "identity_sync_log") -> str:
    """Audit trail for cross-vendor identity sync runs."""
    return (
        f"CREATE TABLE IF NOT EXISTS {table} (\n"
        "    sync_id       VARCHAR NOT NULL PRIMARY KEY,\n"
        "    started_at    TIMESTAMP NOT NULL,\n"
        "    completed_at  TIMESTAMP,\n"
        "    source        VARCHAR NOT NULL,\n"
        "    scope         VARCHAR NOT NULL,\n"
        "    target_slug   VARCHAR NOT NULL,\n"
        "    fetched       INTEGER,\n"
        "    matched       INTEGER,\n"
        "    updated       INTEGER,\n"
        "    status        VARCHAR NOT NULL,\n"
        "    error_msg     VARCHAR\n"
        ");"
    )


def practices_ddl(table: str = "practices") -> str:
    return (
        f"CREATE TABLE IF NOT EXISTS {table} (\n"
        "    name           VARCHAR NOT NULL PRIMARY KEY,\n"
        "    display_name   VARCHAR NOT NULL,\n"
        "    colour         VARCHAR,\n"
        "    owner_name     VARCHAR\n"
        ");"
    )


def practice_managers_ddl(table: str = "practice_managers") -> str:
    """N managers per practice (e.g., Sandra + Lesley both run Sales).
    Drives the Graph practices sync's manager-chain walk — every email in
    this table is a known leader; the walker matches any user whose chain
    reaches one of them.

    PK is (practice_slug, manager_email) so the same email could in theory
    appear under multiple practices (e.g., a leader who runs two teams);
    that's permitted by the schema but the walker stops at the first hit
    so practical resolution is first-match-wins. Admin avoids this case
    by curating the table.
    """
    return (
        f"CREATE TABLE IF NOT EXISTS {table} (\n"
        "    practice_slug   VARCHAR NOT NULL,\n"
        "    manager_email   VARCHAR NOT NULL,\n"
        "    created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,\n"
        "    PRIMARY KEY (practice_slug, manager_email)\n"
        ");"
    )


def ensure_practice_managers_migration(conn: duckdb.DuckDBPyConnection) -> None:
    """One-time migration: copy any practices.manager_email rows into
    practice_managers, then drop the old column. Idempotent (re-runs are
    no-ops once practices.manager_email is gone).

    Without this, a deploy of PR #17 onto a DB that has PR #15's schema
    would lose Ada's manually-set per-practice leaders. With the
    migration, the existing 7 single-manager rows seed practice_managers,
    then the old column goes.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(practices)").fetchall()}
    if "manager_email" not in cols:
        return  # already migrated (or fresh DB that never had the column)
    # Copy non-NULL/non-blank manager_emails into the join table, lowercased.
    conn.execute(
        "INSERT INTO practice_managers (practice_slug, manager_email) "
        "SELECT name, LOWER(TRIM(manager_email)) "
        "FROM practices "
        "WHERE manager_email IS NOT NULL AND TRIM(manager_email) <> '' "
        "ON CONFLICT DO NOTHING"
    )
    # DuckDB supports DROP COLUMN since 0.10 — safe in our pinned version.
    conn.execute("ALTER TABLE practices DROP COLUMN manager_email")


def ingest_runs_ddl(table: str = "ingest_runs") -> str:
    """One row per file processed through the Upload page."""
    return (
        f"CREATE TABLE IF NOT EXISTS {table} (\n"
        "    ingest_id      VARCHAR NOT NULL,\n"
        "    file_index     INTEGER NOT NULL,\n"
        "    started_at     TIMESTAMP NOT NULL,\n"
        "    completed_at   TIMESTAMP,\n"
        "    vendor         VARCHAR NOT NULL,\n"
        "    file_name      VARCHAR NOT NULL,\n"
        "    file_path      VARCHAR NOT NULL,\n"
        "    user_key       VARCHAR,\n"
        "    display_name   VARCHAR,\n"
        "    plan_type      VARCHAR,\n"
        "    practice       VARCHAR,\n"
        "    rows_ingested  INTEGER,\n"
        "    new_rows       INTEGER,\n"
        "    native_cost_usd DOUBLE,\n"
        "    status         VARCHAR NOT NULL,\n"
        "    error_msg      VARCHAR,\n"
        "    PRIMARY KEY (ingest_id, file_index)\n"
        ");"
    )


UNIFIED_VIEW_SQL = """
CREATE OR REPLACE VIEW unified_user_costs AS
SELECT
    -- canonical_user_key collapses cross-vendor rows: any users sharing an
    -- email are treated as the same person; otherwise fall back to user_key.
    COALESCE(LOWER(u.email), u.user_key) AS canonical_user_key,
    u.user_key,
    u.display_name,
    u.practice,
    u.plan_type,
    u.email,
    e.event_date,
    e.vendor,
    e.product,
    e.agent_kind,
    e.model,
    e.sku,
    e.quantity_requests,
    e.input_tokens,
    e.output_tokens,
    e.cache_read_tokens,
    e.cache_creation_tokens,
    e.native_cost_usd,
    e.normalised_cost_usd,
    e.source_row_hash
FROM events e
JOIN users u ON e.actor_id = u.actor_id AND e.vendor = u.vendor;
"""


def ensure_identity_schema(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute(users_ddl())
    ensure_users_email_column(conn)
    conn.execute(practices_ddl())
    # practice_managers (N managers per practice) — created BEFORE the
    # migration step so that step can INSERT into it.
    conn.execute(practice_managers_ddl())
    ensure_practice_managers_migration(conn)
    conn.execute(ingest_runs_ddl())
    conn.execute(identity_sync_log_ddl())
    conn.execute(UNIFIED_VIEW_SQL)
    # One-time seed-from-CSV for the practices catalogue. Mirrors the
    # admin-editable bu_role_mapping / department_to_practice migrations: only
    # seeds when the table is empty, so re-deploys / re-starts are no-ops and
    # admin edits made via the dashboard are never overwritten. Without this,
    # a fresh DB ships an empty practices catalogue (every dropdown that
    # consumes window.AEUF.PRACTICES — BU role mapping, Department mapping,
    # Users → practice picker — renders zero options). bulk_setup used to be
    # the only path that populated this table; it stays available for the
    # full local-dev seed but is no longer required for first-run dashboards.
    existing = conn.execute("SELECT COUNT(*) FROM practices").fetchone()[0]
    if existing == 0:
        seed_path = Path(os.environ.get("AEUF_PRACTICES_SEED_CSV", "data/practices.csv"))
        if seed_path.exists():
            load_practices_csv(conn, seed_path)
    # Admin-editable runtime tables that used to live as image-baked CSVs.
    # Each module owns its own DDL + one-time seed-from-CSV migration.
    from aeuf.core.bu_role_mapping import ensure_bu_role_mapping_schema
    from aeuf.core.department_to_practice import (
        ensure_department_to_practice_schema,
    )
    ensure_bu_role_mapping_schema(conn)
    ensure_department_to_practice_schema(conn)


def upsert_user(
    conn: duckdb.DuckDBPyConnection,
    *,
    user_key: str,
    display_name: str,
    vendor: str,
    actor_id: str,
    plan_type: str | None,
    practice: str | None,
    email: str | None = None,
) -> None:
    """Insert or update one row in users. Idempotent on (user_key, vendor).

    `email` is the SSO email used by `unified_user_costs` to collapse a person
    across vendors — pass it so a Claude Code user lines up with their Copilot
    identity. Callers that omit it leave the column NULL.
    """
    conn.execute(
        "DELETE FROM users WHERE user_key = ? AND vendor = ?",
        [user_key, vendor],
    )
    conn.execute(
        "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice, email) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [user_key, display_name, vendor, actor_id, plan_type, practice, email],
    )


def auto_create_users_from_events(
    conn: duckdb.DuckDBPyConnection, vendor: str
) -> int:
    """For any actor_id in events that doesn't have a matching users row, create one.

    Default attribution:
        user_key     = the full actor_id  (each org-instance is its own user, so
                       the same username under multiple orgs creates distinct
                       rows — no data loss in the unified_user_costs JOIN)
        display_name = username (with " (<org>)" suffix when org != '_')
        plan_type    = 'enterprise' for copilot / 'max' for claude-code
        practice     = NULL — admin assigns via Admin > Users

    Returns the number of users created. Uses ON CONFLICT DO NOTHING for
    re-ingest idempotency. `vendor` is passed as a query parameter (never
    interpolated into the SQL string) so it cannot induce injection even
    when a hostile adapter supplies a crafted vendor value.
    """
    new_users = conn.execute(
        "SELECT DISTINCT e.actor_id, "
        "       regexp_extract(e.actor_id, ':([^:]+)$', 1)     AS username, "
        "       regexp_extract(e.actor_id, '^[^:]+:([^:]+):', 1) AS org "
        "FROM events e "
        "LEFT JOIN users u ON u.actor_id = e.actor_id AND u.vendor = e.vendor "
        "WHERE e.vendor = ? AND u.user_key IS NULL",
        [vendor],
    ).fetchall()
    if not new_users:
        return 0
    plan_default = "enterprise" if vendor == "copilot" else "max"
    rows = []
    for actor_id, username, org in new_users:
        if not username:
            continue
        if org and org != "_":
            display = f"{username} ({org})"
        else:
            display = username.replace("_", " ").title()
        rows.append((actor_id, display, vendor, actor_id, plan_default, None))
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
        rows,
    )
    return len(rows)


def record_ingest_run(
    conn: duckdb.DuckDBPyConnection,
    *,
    ingest_id: str,
    file_index: int,
    started_at,
    completed_at,
    vendor: str,
    file_name: str,
    file_path: str,
    user_key: str | None,
    display_name: str | None,
    plan_type: str | None,
    practice: str | None,
    rows_ingested: int,
    new_rows: int,
    native_cost_usd: float,
    status: str,
    error_msg: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO ingest_runs ("
        "ingest_id, file_index, started_at, completed_at, vendor, file_name, file_path, "
        "user_key, display_name, plan_type, practice, "
        "rows_ingested, new_rows, native_cost_usd, status, error_msg"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ingest_id, file_index, started_at, completed_at, vendor, file_name, file_path,
            user_key, display_name, plan_type, practice,
            rows_ingested, new_rows, native_cost_usd, status, error_msg,
        ],
    )


def load_practices_csv(conn: duckdb.DuckDBPyConnection, path: Path | str) -> int:
    """Load practices.csv into the practices table (truncate-and-replace).

    Optional columns: `colour` (hex string for charts), `owner_name`, and
    `manager_emails` (semicolon-separated list of SSO emails — practice
    managers used by the Graph practices sync's chain walk). Back-compat:
    the singular `manager_email` column is also accepted and treated as a
    single-element list. All columns beyond name + display_name are
    optional. The managers list is loaded into `practice_managers`, NOT
    a column on `practices`.
    """
    conn.execute("DELETE FROM practices")
    with open(path, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO practices (name, display_name, colour, owner_name) "
        "VALUES (?, ?, ?, ?)",
        [
            (
                r["name"],
                r["display_name"],
                (r.get("colour") or "").strip() or None,
                r.get("owner_name") or None,
            )
            for r in rows
        ],
    )
    # Refresh managers from the CSV. Truncate-and-replace for practices
    # named in this CSV so re-loading from CSV gives deterministic state.
    conn.execute("DELETE FROM practice_managers")
    mgr_rows: list[tuple[str, str]] = []
    for r in rows:
        raw = r.get("manager_emails") or r.get("manager_email") or ""
        for chunk in raw.replace(",", ";").split(";"):
            email = chunk.strip().lower()
            if email:
                mgr_rows.append((r["name"], email))
    if mgr_rows:
        conn.executemany(
            "INSERT INTO practice_managers (practice_slug, manager_email) "
            "VALUES (?, ?) ON CONFLICT DO NOTHING",
            mgr_rows,
        )
    return len(rows)


def load_users_csv(conn: duckdb.DuckDBPyConnection, path: Path | str) -> int:
    """Load users.csv into the users table (truncate-and-replace).

    users.csv columns:
      user_key, display_name, vendor, actor_id, plan_type, practice
    """
    conn.execute("DELETE FROM users")
    with open(path, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                r["user_key"], r["display_name"], r["vendor"], r["actor_id"],
                r.get("plan_type") or None, r.get("practice") or None,
            )
            for r in rows
        ],
    )
    return len(rows)
