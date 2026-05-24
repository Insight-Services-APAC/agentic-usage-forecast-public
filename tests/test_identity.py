"""Tests for the users-table helpers in aeuf.core.identity."""
import duckdb
import pytest

from aeuf.core.identity import (
    auto_create_users_from_events,
    ensure_identity_schema,
    upsert_user,
)
from aeuf.core.store import ensure_events_schema


@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    return c


def _email(conn, user_key, vendor="claude-code"):
    return conn.execute(
        "SELECT email FROM users WHERE user_key = ? AND vendor = ?", [user_key, vendor]
    ).fetchone()[0]


def test_upsert_user_sets_email(conn):
    upsert_user(
        conn, user_key="ada", display_name="Ada", vendor="claude-code",
        actor_id="claude-code:_:ada", plan_type="max20", practice="cto",
        email="ada.lovelace@example.com",
    )
    assert _email(conn, "ada") == "ada.lovelace@example.com"


def test_upsert_user_email_defaults_to_null(conn):
    """Callers that omit email leave the column NULL — backward compatible."""
    upsert_user(
        conn, user_key="nomail", display_name="No Mail", vendor="claude-code",
        actor_id="claude-code:_:nomail", plan_type="max", practice="cto",
    )
    assert _email(conn, "nomail") is None


def test_upsert_user_replace_overwrites_email(conn):
    """upsert is a clean replace — the latest email wins, still one row."""
    common = dict(
        user_key="ada", display_name="Ada", vendor="claude-code",
        actor_id="claude-code:_:ada", plan_type="max", practice="cto",
    )
    upsert_user(conn, **common, email="old@example.com")
    upsert_user(conn, **common, email="new@example.com")
    assert _email(conn, "ada") == "new@example.com"
    n = conn.execute(
        "SELECT count(*) FROM users WHERE user_key='ada' AND vendor='claude-code'"
    ).fetchone()[0]
    assert n == 1


# ── auto_create_users_from_events — moved out of server.py in PR #10 ───────
def _insert_event(conn, actor_id, vendor, source_row_hash):
    conn.execute(
        "INSERT INTO events (event_date, vendor, product, agent_kind, model, sku, "
        "actor_id, source, native_cost_usd, source_row_hash) "
        "VALUES ('2026-01-01', ?, 'p', 'k', 'm', 's', ?, 'test', 0.0, ?)",
        [vendor, actor_id, source_row_hash],
    )


def test_auto_create_users_creates_one_row_per_actor(conn):
    _insert_event(conn, "copilot:acme:alice", "copilot", "h1")
    _insert_event(conn, "copilot:acme:bob",   "copilot", "h2")
    n = auto_create_users_from_events(conn, vendor="copilot")
    assert n == 2
    rows = conn.execute(
        "SELECT user_key, display_name, plan_type FROM users WHERE vendor = 'copilot' ORDER BY user_key"
    ).fetchall()
    assert rows == [
        ("copilot:acme:alice", "alice (acme)", "enterprise"),
        ("copilot:acme:bob",   "bob (acme)",   "enterprise"),
    ]


def test_auto_create_users_is_idempotent(conn):
    """Re-ingest of the same events does not duplicate user rows."""
    _insert_event(conn, "copilot:acme:alice", "copilot", "h1")
    first  = auto_create_users_from_events(conn, vendor="copilot")
    second = auto_create_users_from_events(conn, vendor="copilot")
    assert first == 1
    assert second == 0
    n = conn.execute("SELECT count(*) FROM users WHERE vendor = 'copilot'").fetchone()[0]
    assert n == 1


def test_auto_create_users_parameterises_vendor_blocks_sqli(conn):
    """Hostile vendor literal must be stored verbatim — not interpolated as SQL.

    The function was an f-string `WHERE e.vendor = '{vendor}'` in server.py
    before PR #10 moved it to identity.py with a bound parameter. A hostile
    vendor string `copilot' OR 1=1; --` would have matched every row under
    the old query; the parameterised version stores it literally and only
    matches its own vendor column.
    """
    hostile = "copilot' OR 1=1; --"
    _insert_event(conn, "copilot:acme:alice", hostile, "h1")  # belongs to hostile-vendor
    _insert_event(conn, "copilot:acme:bob",   "copilot", "h2")  # legitimate vendor
    # Run the function with the hostile string as the vendor parameter.
    n = auto_create_users_from_events(conn, vendor=hostile)
    assert n == 1, "hostile vendor parameter must match ONLY its own vendor column, not all rows"
    row = conn.execute(
        "SELECT user_key, vendor FROM users WHERE user_key = 'copilot:acme:alice'"
    ).fetchone()
    assert row == ("copilot:acme:alice", hostile), "hostile string stored literally as vendor"
    # The legitimate copilot row should NOT have been created by the hostile call.
    bob = conn.execute(
        "SELECT count(*) FROM users WHERE user_key = 'copilot:acme:bob'"
    ).fetchone()[0]
    assert bob == 0, "hostile call must not have touched legitimate-vendor rows"


# ── ensure_identity_schema auto-seeds practices from CSV ────────────────────
def test_ensure_identity_schema_seeds_practices_from_env_pointed_csv(tmp_path, monkeypatch):
    """Fresh DB + env-pointed CSV present → practices table populated on first run."""
    csv_path = tmp_path / "practices.csv"
    csv_path.write_text(
        "name,display_name,colour,owner_name\n"
        "ops,Operations,#94A3B8,\n"
        "cto,CTO,#FF00FF,\n"
    )
    monkeypatch.setenv("AEUF_PRACTICES_SEED_CSV", str(csv_path))
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    rows = c.execute("SELECT name FROM practices ORDER BY name").fetchall()
    assert rows == [("cto",), ("ops",)]


def test_ensure_identity_schema_skips_seed_when_already_populated(tmp_path, monkeypatch):
    """Idempotent — re-running ensure_identity_schema doesn't re-import the CSV."""
    csv_path = tmp_path / "practices.csv"
    csv_path.write_text("name,display_name,colour,owner_name\nfresh,Fresh,,\n")
    monkeypatch.setenv("AEUF_PRACTICES_SEED_CSV", str(csv_path))
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    # Mutate the row (admin edit through the UI would look like this)
    c.execute("UPDATE practices SET display_name = 'Renamed By Admin' WHERE name = 'fresh'")
    # New CSV that would seed a different row — must NOT be applied
    csv_path.write_text("name,display_name,colour,owner_name\nINJECTED,Bad,,\n")
    ensure_identity_schema(c)
    rows = c.execute("SELECT name, display_name FROM practices ORDER BY name").fetchall()
    assert rows == [("fresh", "Renamed By Admin")], "re-run must not overwrite admin edits"


def test_ensure_identity_schema_seed_missing_csv_is_noop(tmp_path, monkeypatch):
    """Image without the seed CSV shouldn't crash — admin populates via UI."""
    monkeypatch.setenv("AEUF_PRACTICES_SEED_CSV", str(tmp_path / "absent.csv"))
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    assert c.execute("SELECT COUNT(*) FROM practices").fetchone()[0] == 0


def test_upsert_user_email_enables_cross_vendor_collapse(conn):
    """A Claude Code user and a Copilot user sharing an email collapse to one
    canonical_user_key in unified_user_costs."""
    upsert_user(
        conn, user_key="copilot:_:alovelace", display_name="alovelace",
        vendor="copilot", actor_id="copilot:_:alovelace",
        plan_type="enterprise", practice=None, email="ada@example.com",
    )
    upsert_user(
        conn, user_key="ada", display_name="Ada", vendor="claude-code",
        actor_id="claude-code:_:ada", plan_type="max20", practice="cto",
        email="ada@example.com",
    )
    conn.executemany(
        "INSERT INTO events (event_date, actor_id, vendor, product, agent_kind, model, "
        "native_cost_usd, source, source_row_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("2026-04-01", "copilot:_:alovelace", "copilot", "copilot", "ide", "gpt-5",
             10.0, "test", "h1"),
            ("2026-04-02", "claude-code:_:ada", "claude-code", "claude-code", "cli", "opus",
             90.0, "test", "h2"),
        ],
    )
    rows = conn.execute(
        "SELECT canonical_user_key, COUNT(*), SUM(native_cost_usd) "
        "FROM unified_user_costs GROUP BY 1"
    ).fetchall()
    assert rows == [("ada@example.com", 2, 100.0)]


# ── practices.manager_email schema + migration ──────────────────────────────
def test_practices_table_has_manager_email_column(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(practices)").fetchall()}
    assert "manager_email" in cols


def test_ensure_practices_manager_email_migration_is_idempotent(tmp_path, monkeypatch):
    """Re-running schema-ensure on an old DB that lacks the column adds it,
    and a second run is a clean no-op."""
    monkeypatch.setenv("AEUF_BU_ROLE_MAPPING_SEED_CSV", str(tmp_path / "no-bu.csv"))
    monkeypatch.setenv("AEUF_DEPT_PRACTICE_SEED_CSV",   str(tmp_path / "no-dept.csv"))
    monkeypatch.setenv("AEUF_PRACTICES_SEED_CSV",       str(tmp_path / "no-pr.csv"))
    c = duckdb.connect(":memory:")
    # Create an OLD-schema practices table (no manager_email)
    c.execute(
        "CREATE TABLE practices ("
        "name VARCHAR PRIMARY KEY, display_name VARCHAR, "
        "colour VARCHAR, owner_name VARCHAR"
        ")"
    )
    ensure_events_schema(c)
    ensure_identity_schema(c)  # should ALTER ADD the column
    cols = {r[1] for r in c.execute("PRAGMA table_info(practices)").fetchall()}
    assert "manager_email" in cols
    # Second run: no exception, column still present
    ensure_identity_schema(c)
    cols2 = {r[1] for r in c.execute("PRAGMA table_info(practices)").fetchall()}
    assert "manager_email" in cols2


def test_load_practices_csv_accepts_manager_email_column(tmp_path):
    """A CSV that includes manager_email loads it into the table."""
    from aeuf.core.identity import load_practices_csv
    csv_path = tmp_path / "practices.csv"
    csv_path.write_text(
        "name,display_name,colour,owner_name,manager_email\n"
        "cto,CTO,#FF0000,,john.babbage@example.com\n"
        "pmo,PMO,,,\n"
    )
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    n = load_practices_csv(c, csv_path)
    assert n == 2
    rows = c.execute("SELECT name, manager_email FROM practices ORDER BY name").fetchall()
    assert ("cto", "john.babbage@example.com") in rows
    assert ("pmo", None) in rows, "missing manager_email becomes NULL"


def test_load_practices_csv_back_compat_without_manager_email(tmp_path):
    """An old-shape CSV (no manager_email column) still loads cleanly."""
    from aeuf.core.identity import load_practices_csv
    csv_path = tmp_path / "practices.csv"
    csv_path.write_text("name,display_name,colour,owner_name\ncto,CTO,,Alice\n")
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    n = load_practices_csv(c, csv_path)
    assert n == 1
    assert c.execute("SELECT manager_email FROM practices").fetchone() == (None,)
