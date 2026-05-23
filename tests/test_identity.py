"""Tests for the users-table helpers in aeuf.core.identity."""
import duckdb
import pytest

from aeuf.core.identity import ensure_identity_schema, upsert_user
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
