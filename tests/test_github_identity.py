"""Tests for GitHub SAML identity sync.

Uses an injected transport stub so no network access is needed.
"""
from datetime import datetime

import duckdb
import pytest

from aeuf.core.github_identity import (
    GITHUB_GRAPHQL_URL,
    IdentityMapping,
    apply_mappings_to_copilot_users,
    fetch_identities,
    parse_identity_csv,
    record_sync_run,
    sync_github_identities,
    sync_identities_from_file,
)
from aeuf.core.identity import ensure_identity_schema
from aeuf.core.store import ensure_events_schema


# ── Fixtures ────────────────────────────────────────────────────────────────
@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    # Seed a few copilot users so apply_mappings has targets to update.
    rows = [
        ("copilot:_:alovelace",                 "Alovelace",                 "copilot",
         "copilot:_:alovelace",                 "enterprise", None, None),
        ("copilot:acme-apac:alovelace", "alovelace (acme-apac)", "copilot",
         "copilot:acme-apac:alovelace", "enterprise", None, None),
        ("copilot:acme-apac:AaronBell",   "Aaron Bell",                  "copilot",
         "copilot:acme-apac:AaronBell",   "enterprise", None, None),
        ("claude-code:_:vmv",                    "Ada (Claude)",              "claude-code",
         "claude-code:_:vmv",                    "max", None, "ada.lovelace@example.com"),
    ]
    c.executemany(
        "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice, email) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)", rows,
    )
    return c


def make_transport(responses: list[dict]):
    """A transport stub returning a queued sequence of JSON responses."""
    calls = []
    def _tx(url, payload, token):
        calls.append({"url": url, "payload": payload, "token": token})
        return responses.pop(0)
    _tx.calls = calls
    return _tx


# ── fetch_identities ─────────────────────────────────────────────────────────
def test_fetch_identities_org_single_page():
    resp = {
        "data": {
            "organization": {
                "samlIdentityProvider": {
                    "externalIdentities": {
                        "pageInfo": {"endCursor": "cur1", "hasNextPage": False},
                        "edges": [
                            {"node": {"samlIdentity": {"nameId": "Ada.Lovelace@EXAMPLE.com"},
                                      "user": {"login": "alovelace", "name": "Ada Lovelace"}}},
                            {"node": {"samlIdentity": {"nameId": "aaron.bell@example.com"},
                                      "user": {"login": "AaronBell", "name": "Aaron Bell"}}},
                        ],
                    }
                }
            }
        }
    }
    tx = make_transport([resp])
    out = fetch_identities("org", "acme-apac", "tok", transport=tx)
    # emails lowercased, logins preserved
    assert IdentityMapping("alovelace", "ada.lovelace@example.com", "Ada Lovelace") in out
    assert IdentityMapping("AaronBell",   "aaron.bell@example.com",         "Aaron Bell") in out
    # only one HTTP request
    assert len(tx.calls) == 1
    assert tx.calls[0]["url"] == GITHUB_GRAPHQL_URL
    assert tx.calls[0]["token"] == "tok"


def test_fetch_identities_pagination():
    page1 = {"data": {"organization": {"samlIdentityProvider": {"externalIdentities": {
        "pageInfo": {"endCursor": "cursor-2", "hasNextPage": True},
        "edges": [{"node": {"samlIdentity": {"nameId": "a@x.com"}, "user": {"login": "a", "name": "A"}}}],
    }}}}}
    page2 = {"data": {"organization": {"samlIdentityProvider": {"externalIdentities": {
        "pageInfo": {"endCursor": "cursor-3", "hasNextPage": False},
        "edges": [{"node": {"samlIdentity": {"nameId": "b@x.com"}, "user": {"login": "b", "name": "B"}}}],
    }}}}}
    tx = make_transport([page1, page2])
    out = fetch_identities("org", "any", "tok", transport=tx)
    assert [m.login for m in out] == ["a", "b"]
    # Second call passed the page-1 cursor
    assert tx.calls[1]["payload"]["variables"]["cursor"] == "cursor-2"


def test_fetch_identities_enterprise_uses_different_path():
    resp = {"data": {"enterprise": {"ownerInfo": {"samlIdentityProvider": {"externalIdentities": {
        "pageInfo": {"endCursor": None, "hasNextPage": False},
        "edges": [{"node": {"samlIdentity": {"nameId": "x@y.com"}, "user": {"login": "x", "name": None}}}],
    }}}}}}
    tx = make_transport([resp])
    out = fetch_identities("enterprise", "acme-enterprise", "t", transport=tx)
    assert out == [IdentityMapping(login="x", email="x@y.com", display_name=None)]
    assert "enterprise(" in tx.calls[0]["payload"]["query"]


def test_fetch_identities_skips_rows_without_email_or_login():
    resp = {"data": {"organization": {"samlIdentityProvider": {"externalIdentities": {
        "pageInfo": {"endCursor": None, "hasNextPage": False},
        "edges": [
            {"node": {"samlIdentity": {"nameId": ""}, "user": {"login": "noemail"}}},
            {"node": {"samlIdentity": {"nameId": "no-login@x.com"}, "user": {"login": ""}}},
            {"node": {"samlIdentity": {"nameId": "not-an-email"}, "user": {"login": "weird"}}},
            {"node": {"samlIdentity": {"nameId": "ok@x.com"}, "user": {"login": "ok"}}},
        ],
    }}}}}
    tx = make_transport([resp])
    out = fetch_identities("org", "any", "t", transport=tx)
    assert [m.login for m in out] == ["ok"]


def test_fetch_identities_no_saml_returns_empty():
    """Org/enterprise without SAML provider → empty list, not error."""
    resp = {"data": {"organization": {"samlIdentityProvider": None}}}
    tx = make_transport([resp])
    assert fetch_identities("org", "any", "t", transport=tx) == []


def test_fetch_identities_graphql_error_raises():
    resp = {"errors": [{"message": "bad token"}]}
    tx = make_transport([resp])
    with pytest.raises(RuntimeError, match="GraphQL error"):
        fetch_identities("org", "any", "t", transport=tx)


def test_fetch_identities_rejects_bad_scope():
    with pytest.raises(ValueError, match="scope"):
        fetch_identities("user", "x", "t", transport=lambda *a, **k: {})


# ── apply_mappings_to_copilot_users ─────────────────────────────────────────
def test_apply_mappings_updates_matching_users(conn):
    mappings = [
        IdentityMapping(login="alovelace", email="ada.lovelace@example.com"),
        IdentityMapping(login="AaronBell",   email="aaron.bell@example.com"),
    ]
    matched, updated = apply_mappings_to_copilot_users(conn, mappings)
    assert matched == 2          # both logins hit
    assert updated == 3          # alovelace appears in 2 orgs → 2 rows
    rows = conn.execute(
        "SELECT user_key, email FROM users WHERE vendor='copilot' "
        "ORDER BY user_key"
    ).fetchall()
    assert ("copilot:_:alovelace", "ada.lovelace@example.com") in rows
    assert ("copilot:acme-apac:alovelace", "ada.lovelace@example.com") in rows
    assert ("copilot:acme-apac:AaronBell", "aaron.bell@example.com") in rows


def test_apply_mappings_is_case_insensitive_on_login(conn):
    """GitHub login matching ignores case — SAML and CSV may differ."""
    mappings = [IdentityMapping(login="AARONBELL", email="aaron.bell@example.com")]
    matched, updated = apply_mappings_to_copilot_users(conn, mappings)
    assert matched == 1
    assert updated == 1


def test_apply_mappings_no_match_returns_zero(conn):
    matched, updated = apply_mappings_to_copilot_users(
        conn, [IdentityMapping(login="ghost", email="ghost@x.com")]
    )
    assert (matched, updated) == (0, 0)


def test_apply_mappings_empty_input_returns_zero(conn):
    assert apply_mappings_to_copilot_users(conn, []) == (0, 0)


# ── End-to-end orchestrator + log ───────────────────────────────────────────
def test_sync_github_identities_happy_path(conn):
    resp = {"data": {"organization": {"samlIdentityProvider": {"externalIdentities": {
        "pageInfo": {"endCursor": None, "hasNextPage": False},
        "edges": [
            {"node": {"samlIdentity": {"nameId": "ada.lovelace@example.com"},
                      "user": {"login": "alovelace", "name": "Ada"}}},
        ],
    }}}}}
    tx = make_transport([resp])
    result = sync_github_identities(
        conn, scope="org", slug="acme-apac", token="t", transport=tx,
    )
    assert result["status"] == "success"
    assert result["fetched"] == 1
    assert result["matched_logins"] == 1
    assert result["updated_rows"] == 2     # alovelace in 2 orgs
    log = conn.execute(
        "SELECT scope, target_slug, fetched, matched, updated, status FROM identity_sync_log"
    ).fetchone()
    assert log == ("org", "acme-apac", 1, 1, 2, "success")


def test_sync_github_identities_records_failure(conn):
    def boom(*a, **k):
        raise RuntimeError("simulated GitHub outage")
    result = sync_github_identities(conn, scope="org", slug="x", token="t", transport=boom)
    assert result["status"] == "error"
    assert "simulated" in result["error"]
    log = conn.execute(
        "SELECT status, error_msg FROM identity_sync_log"
    ).fetchone()
    assert log[0] == "error"
    assert "simulated" in log[1]


# ── Cross-vendor canonical user collapse ────────────────────────────────────
def test_unified_view_collapses_users_sharing_email(conn):
    """The whole point: after sync, a Copilot login + a Claude user with the
    same email present as one canonical user in unified_user_costs."""
    # Stamp the same email on the Copilot row
    conn.execute(
        "UPDATE users SET email = 'ada.lovelace@example.com' "
        "WHERE vendor='copilot' AND user_key='copilot:_:alovelace'"
    )
    # Add an event for each so the JOIN materialises a row (events table
    # already exists from the fixture's ensure_events_schema call).
    conn.executemany(
        "INSERT INTO events (event_date, actor_id, vendor, product, agent_kind, model, "
        "native_cost_usd, source, source_row_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("2026-04-01", "copilot:_:alovelace", "copilot", "premium_request", "ide", "gpt-4.1",
             188.0, "test", "h1"),
            ("2026-04-02", "claude-code:_:vmv",    "claude-code", "claude-code", "cli", "opus",
              50.0, "test", "h2"),
        ],
    )
    rows = conn.execute(
        "SELECT canonical_user_key, COUNT(*), SUM(native_cost_usd) "
        "FROM unified_user_costs GROUP BY 1 ORDER BY 1"
    ).fetchall()
    # Both events roll up under one canonical key = the shared email
    assert ("ada.lovelace@example.com", 2, 238.0) in rows


def test_record_sync_run_writes_audit_log(conn):
    record_sync_run(
        conn, sync_id="x", started_at=datetime(2026, 5, 16, 10, 0),
        completed_at=datetime(2026, 5, 16, 10, 0, 5),
        source="github-saml", scope="org", target_slug="acme-apac",
        fetched=12, matched=10, updated=11,
        status="success", error_msg=None,
    )
    row = conn.execute(
        "SELECT sync_id, source, fetched, matched, updated, status FROM identity_sync_log"
    ).fetchone()
    assert row == ("x", "github-saml", 12, 10, 11, "success")


# ── CSV identity import (no-API path) ───────────────────────────────────────
def test_parse_identity_csv_basic(tmp_path):
    csv_path = tmp_path / "export.csv"
    csv_path.write_text(
        "login,name,role,saml_name_id\n"
        "alovelace,Ada Lovelace,Member,Ada.Lovelace@EXAMPLE.com\n"
        "AaronBell,,Member,aaron.bell@example.com\n",
        encoding="utf-8",
    )
    out = parse_identity_csv(csv_path)
    # email lowercased, login preserved, blank name → None
    assert IdentityMapping("alovelace", "ada.lovelace@example.com", "Ada Lovelace") in out
    assert IdentityMapping("AaronBell", "aaron.bell@example.com", None) in out


def test_parse_identity_csv_skips_rows_without_usable_email(tmp_path):
    csv_path = tmp_path / "export.csv"
    csv_path.write_text(
        "login,saml_name_id\n"
        "noemail,\n"
        "weird,not-an-email\n"
        ",no-login@x.com\n"
        "ok,ok@x.com\n",
        encoding="utf-8",
    )
    assert [m.login for m in parse_identity_csv(csv_path)] == ["ok"]


def test_parse_identity_csv_accepts_email_column(tmp_path):
    """Falls back to a plain `email` column when `saml_name_id` is absent."""
    csv_path = tmp_path / "export.csv"
    csv_path.write_text("login,email\nok,ok@x.com\n", encoding="utf-8")
    assert parse_identity_csv(csv_path) == [IdentityMapping("ok", "ok@x.com", None)]


def test_sync_identities_from_file_happy_path(conn, tmp_path):
    csv_path = tmp_path / "export.csv"
    csv_path.write_text(
        "login,name,saml_name_id\n"
        "alovelace,Ada,ada.lovelace@example.com\n"
        "AaronBell,Aaron Bell,aaron.bell@example.com\n",
        encoding="utf-8",
    )
    result = sync_identities_from_file(conn, path=csv_path)
    assert result["status"] == "success"
    assert result["fetched"] == 2
    assert result["matched_logins"] == 2
    assert result["updated_rows"] == 3       # alovelace appears in 2 orgs → 2 rows
    log = conn.execute(
        "SELECT scope, source, fetched, matched, updated, status FROM identity_sync_log"
    ).fetchone()
    assert log == ("file", "github-csv-export", 2, 2, 3, "success")


def test_sync_identities_from_file_records_failure(conn, tmp_path):
    result = sync_identities_from_file(conn, path=tmp_path / "does-not-exist.csv")
    assert result["status"] == "error"
    assert conn.execute("SELECT status FROM identity_sync_log").fetchone()[0] == "error"
