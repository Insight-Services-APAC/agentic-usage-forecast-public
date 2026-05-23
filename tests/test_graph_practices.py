"""Tests for Microsoft Graph practice/department sync.

Uses an injected transport stub so no network access is needed. The
department→practice mapping is constructed in fixtures so tests don't
depend on the contents of data/department_to_practice.csv.
"""
import duckdb
import pytest

from aeuf.core.graph_practices import (
    GraphAPIError,
    PracticeMapping,
    apply_practices_to_users,
    fetch_user_department,
    get_graph_token,
    load_department_mapping,
    map_department_to_practice,
    sync_practices_from_graph,
)
from aeuf.core.identity import ensure_identity_schema
from aeuf.core.store import ensure_events_schema


# ── Fixtures ────────────────────────────────────────────────────────────────
@pytest.fixture
def mapping():
    """Small but representative department→practice mapping for tests."""
    return {
        "ai apps & data": "data-and-ai",
        "ai apps and data": "data-and-ai",
        "ai business solutions": "product",
        "ai & business transformation": "engineering",
        "modern platforms & ops": "platform",
        "modern platforms and ops": "platform",
        "sales": "sales",
        "pmo": "pmo",
        "cto": "cto",
        "operations": "operations",
    }


@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    # Seed users: emailed-but-practiceless (sync targets), emailed-with-practice
    # (must not be touched), and no-email (must not be queried).
    rows = [
        ("copilot:_:alovelace", "Alovelace", "copilot",
         "copilot:_:alovelace", "enterprise", None, "ada@example.com"),
        ("copilot:acme-apac:alovelace", "alovelace (acme-apac)", "copilot",
         "copilot:acme-apac:alovelace", "enterprise", None, "ada@example.com"),
        ("copilot:acme-apac:aaronbell", "Aaron", "copilot",
         "copilot:acme-apac:aaronbell", "enterprise", None, "aaron.bell@example.com"),
        ("ada", "Ada (Claude)", "claude-code",
         "claude-code:_:ada", "max20", "cto", "ada@example.com"),
        ("copilot:_:ghost", "Ghost", "copilot",
         "copilot:_:ghost", "enterprise", None, None),
    ]
    c.executemany(
        "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice, email) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    return c


def make_transport(responses):
    """Stub that returns queued responses in order; records every call."""
    calls = []

    def _tx(url, payload, headers, method, token):
        calls.append({"url": url, "payload": payload, "method": method, "token": token})
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    _tx.calls = calls
    return _tx


# ── load_department_mapping ──────────────────────────────────────────────────
def test_load_department_mapping_reads_csv(tmp_path):
    p = tmp_path / "m.csv"
    p.write_text(
        "department,practice_slug\n"
        "AI Apps & Data,data-and-ai\n"
        "Sales,sales\n"
        ",ignored-blank-dept\n"
        "blank-slug,\n",
        encoding="utf-8",
    )
    out = load_department_mapping(p)
    # keys lowercased + stripped; empty rows skipped
    assert out == {"ai apps & data": "data-and-ai", "sales": "sales"}


def test_load_department_mapping_missing_file_returns_empty(tmp_path):
    """Same graceful-degradation contract as _load_bu_mapping in auth.py."""
    assert load_department_mapping(tmp_path / "nonexistent.csv") == {}


# ── map_department_to_practice ───────────────────────────────────────────────
def test_map_department_exact_lookup(mapping):
    assert map_department_to_practice("AI Apps & Data", mapping) == "data-and-ai"
    assert map_department_to_practice("ai apps and data", mapping) == "data-and-ai"
    assert map_department_to_practice("CTO", mapping) == "cto"


def test_map_department_is_case_insensitive(mapping):
    assert map_department_to_practice("Sales", mapping) == "sales"
    assert map_department_to_practice("SALES", mapping) == "sales"


def test_map_department_slugified_fallback_collapses_whitespace(mapping):
    """Slug fallback handles minor formatting variations (extra spaces) not
    in the explicit table by slugifying to a known practice slug."""
    # "Modern  Platforms   and   Ops" → slugifies to "platform"
    # which IS in mapping.values() → slug fallback returns it.
    assert (
        map_department_to_practice("Modern  Platforms   and   Ops", mapping)
        == "platform"
    )


def test_map_department_slugified_fallback_returns_none_for_unknown_slug(mapping):
    """Slug fallback returns None when the slugified form isn't a known practice."""
    # "Modern Platforms / Ops" → slug "modern-platforms-ops" (`/` → `-`,
    # no `and` insertion) — NOT in mapping.values() → returns None.
    assert map_department_to_practice("Modern Platforms / Ops", mapping) is None


def test_map_department_unknown_returns_none(mapping):
    assert map_department_to_practice("Some Random Department", mapping) is None
    assert map_department_to_practice("", mapping) is None
    assert map_department_to_practice(None, mapping) is None
    assert map_department_to_practice("   ", mapping) is None


def test_map_department_with_empty_mapping_returns_none():
    """Discovery mode: empty mapping → everything unmappable."""
    assert map_department_to_practice("AI Apps & Data", {}) is None


# ── get_graph_token ──────────────────────────────────────────────────────────
def test_get_graph_token_happy_path():
    tx = make_transport([{"access_token": "fake-token-abc", "expires_in": 3600}])
    token = get_graph_token("tenant-id", "client-id", "client-secret", transport=tx)
    assert token == "fake-token-abc"
    assert tx.calls[0]["url"].endswith("/tenant-id/oauth2/v2.0/token")
    assert tx.calls[0]["method"] == "POST"
    assert tx.calls[0]["payload"]["grant_type"] == "client_credentials"
    assert tx.calls[0]["payload"]["scope"] == "https://graph.microsoft.com/.default"


def test_get_graph_token_missing_field_raises():
    tx = make_transport([{"error": "invalid_client"}])
    with pytest.raises(RuntimeError, match="access_token"):
        get_graph_token("t", "c", "s", transport=tx)


# ── fetch_user_department ────────────────────────────────────────────────────
def test_fetch_user_department_happy_path():
    tx = make_transport([{
        "mail": "ada@example.com",
        "displayName": "Ada Lovelace",
        "department": "AI Apps & Data",
        "jobTitle": "CTO",
    }])
    out = fetch_user_department("ada@example.com", "tok", transport=tx)
    assert out == {
        "mail": "ada@example.com",
        "displayName": "Ada Lovelace",
        "department": "AI Apps & Data",
        "jobTitle": "CTO",
    }
    assert tx.calls[0]["token"] == "tok"


def test_fetch_user_department_404_returns_none():
    tx = make_transport([GraphAPIError(404, '{"error":"Not Found"}')])
    assert fetch_user_department("ghost@x.com", "tok", transport=tx) is None


def test_fetch_user_department_other_error_raises():
    tx = make_transport([GraphAPIError(403, '{"error":"Forbidden"}')])
    with pytest.raises(GraphAPIError, match="403"):
        fetch_user_department("x@y.com", "tok", transport=tx)


# ── apply_practices_to_users ────────────────────────────────────────────────
def test_apply_practices_updates_matching_unassigned_users(conn):
    mappings = [
        PracticeMapping(email="ada@example.com", department="CTO", practice="cto"),
        PracticeMapping(email="aaron.bell@example.com", department="Sales", practice="sales"),
    ]
    matched, updated = apply_practices_to_users(conn, mappings)
    assert matched == 2
    assert updated == 3
    # claude-code 'ada' row UNCHANGED (already had practice='cto')
    cc_practice = conn.execute(
        "SELECT practice FROM users WHERE user_key='ada' AND vendor='claude-code'"
    ).fetchone()[0]
    assert cc_practice == "cto"
    # alovelace copilot rows now stamped 'cto'
    cp_practices = conn.execute(
        "SELECT DISTINCT practice FROM users WHERE LOWER(email)='ada@example.com' AND vendor='copilot'"
    ).fetchall()
    assert cp_practices == [("cto",)]


def test_apply_practices_skips_users_without_mapping(conn):
    mappings = [PracticeMapping(email="ada@example.com", department="???", practice=None)]
    assert apply_practices_to_users(conn, mappings) == (0, 0)


def test_apply_practices_skips_unknown_email(conn):
    mappings = [PracticeMapping(email="ghost@nowhere.com", department="CTO", practice="cto")]
    assert apply_practices_to_users(conn, mappings) == (0, 0)


def test_apply_practices_empty_input_returns_zero(conn):
    assert apply_practices_to_users(conn, []) == (0, 0)


# ── sync_practices_from_graph orchestrator ──────────────────────────────────
def test_sync_practices_happy_path(conn, mapping):
    tx = make_transport([
        {"access_token": "tok"},
        # Emails returned ordered alphabetically: aaron.p, then ada.
        {"mail": "aaron.bell@example.com", "department": "Sales", "displayName": "Aaron"},
        {"mail": "ada@example.com", "department": "AI Apps & Data", "displayName": "Ada"},
    ])
    result = sync_practices_from_graph(
        conn,
        tenant_id="tenant", client_id="cid", client_secret="sec",
        mapping=mapping, transport=tx,
    )
    assert result["status"] == "success"
    assert result["fetched"] == 2
    assert result["matched_users"] == 2
    assert result["updated_rows"] == 3
    assert result["unmapped"] == []
    assert result["dry_run"] is False
    log = conn.execute(
        "SELECT source, scope, target_slug, fetched, matched, updated, status "
        "FROM identity_sync_log"
    ).fetchone()
    assert log == ("graph-department-sync", "tenant", "tenant", 2, 2, 3, "success")


def test_sync_practices_unmapped_includes_department_string(conn, mapping):
    """An admin can act on unmapped users — they see the actual dept string
    that came back from Graph, so they know what to add to the CSV."""
    tx = make_transport([
        {"access_token": "tok"},
        {"mail": "aaron.bell@example.com", "department": "Some Made-Up Team"},
        {"mail": "ada@example.com", "department": "AI Apps & Data"},
    ])
    result = sync_practices_from_graph(
        conn,
        tenant_id="t", client_id="c", client_secret="s",
        mapping=mapping, transport=tx,
    )
    assert result["status"] == "success"
    assert result["matched_users"] == 1     # only ada mapped
    assert result["updated_rows"] == 2      # alovelace copilot ×2
    assert result["unmapped"] == [
        {"email": "aaron.bell@example.com", "department": "Some Made-Up Team"},
    ]


def test_sync_practices_dry_run_writes_no_rows_no_log(conn, mapping):
    tx = make_transport([
        {"access_token": "tok"},
        {"mail": "aaron.bell@example.com", "department": "Sales"},
        {"mail": "ada@example.com", "department": "AI Apps & Data"},
    ])
    result = sync_practices_from_graph(
        conn,
        tenant_id="t", client_id="c", client_secret="s",
        mapping=mapping, transport=tx, apply=False,
    )
    assert result["status"] == "success"
    assert result["dry_run"] is True
    assert result["fetched"] == 2
    assert result["matched_users"] == 2   # both would match
    assert result["updated_rows"] == 0    # but nothing was actually updated
    # No DB writes
    n_assigned = conn.execute(
        "SELECT COUNT(*) FROM users "
        "WHERE vendor='copilot' AND practice IS NOT NULL"
    ).fetchone()[0]
    assert n_assigned == 0
    # No audit log row
    n_log = conn.execute(
        "SELECT COUNT(*) FROM identity_sync_log "
        "WHERE source='graph-department-sync'"
    ).fetchone()[0]
    assert n_log == 0


def test_sync_practices_skips_404_user(conn, mapping):
    tx = make_transport([
        {"access_token": "tok"},
        GraphAPIError(404, "Not Found"),
        {"mail": "ada@example.com", "department": "CTO"},
    ])
    result = sync_practices_from_graph(
        conn,
        tenant_id="t", client_id="c", client_secret="s",
        mapping=mapping, transport=tx,
    )
    assert result["status"] == "success"
    assert result["fetched"] == 1
    assert result["matched_users"] == 1


def test_sync_practices_records_failure(conn, mapping):
    def boom(*a, **k):
        raise RuntimeError("simulated Graph outage")
    result = sync_practices_from_graph(
        conn,
        tenant_id="t", client_id="c", client_secret="s",
        mapping=mapping, transport=boom,
    )
    assert result["status"] == "error"
    assert "simulated" in result["error"]
    log = conn.execute(
        "SELECT status, error_msg FROM identity_sync_log WHERE source='graph-department-sync'"
    ).fetchone()
    assert log[0] == "error"
    assert "simulated" in log[1]


def test_sync_practices_dry_run_failure_writes_no_log(conn, mapping):
    """Dry-run errors don't pollute identity_sync_log either."""
    def boom(*a, **k):
        raise RuntimeError("transient")
    result = sync_practices_from_graph(
        conn,
        tenant_id="t", client_id="c", client_secret="s",
        mapping=mapping, transport=boom, apply=False,
    )
    assert result["status"] == "error"
    assert result["dry_run"] is True
    n_log = conn.execute(
        "SELECT COUNT(*) FROM identity_sync_log WHERE source='graph-department-sync'"
    ).fetchone()[0]
    assert n_log == 0


def test_sync_practices_with_no_eligible_users(mapping):
    c = duckdb.connect(":memory:")
    ensure_events_schema(c)
    ensure_identity_schema(c)
    c.executemany(
        "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice, email) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("u1", "U1", "copilot", "copilot:_:u1", "enterprise", "sales", "u1@x.com"),
            ("u2", "U2", "copilot", "copilot:_:u2", "enterprise", None, None),
        ],
    )
    tx = make_transport([{"access_token": "tok"}])
    result = sync_practices_from_graph(
        c,
        tenant_id="t", client_id="c", client_secret="s",
        mapping=mapping, transport=tx,
    )
    assert result["status"] == "success"
    assert result["fetched"] == 0
    assert result["matched_users"] == 0
