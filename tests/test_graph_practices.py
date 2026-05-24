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


# ── fetch_user_manager + resolve_practice_via_manager_chain ─────────────────
def test_fetch_user_manager_returns_lowercased_email():
    from aeuf.core.graph_practices import fetch_user_manager
    tx = make_transport([{"mail": "BOSS@x.com", "userPrincipalName": "boss@x.com"}])
    assert fetch_user_manager("alice@x.com", "tok", transport=tx) == "boss@x.com"


def test_fetch_user_manager_404_returns_none():
    from aeuf.core.graph_practices import fetch_user_manager
    tx = make_transport([GraphAPIError(404, "{}")])
    assert fetch_user_manager("ceo@x.com", "tok", transport=tx) is None


def test_fetch_user_manager_other_error_propagates():
    from aeuf.core.graph_practices import fetch_user_manager
    tx = make_transport([GraphAPIError(403, "Forbidden")])
    with pytest.raises(GraphAPIError) as exc:
        fetch_user_manager("x@x.com", "tok", transport=tx)
    assert exc.value.code == 403


def test_resolve_chain_direct_match_uses_zero_graph_calls():
    """If the user themselves IS a known practice leader, no /manager call."""
    from aeuf.core.graph_practices import resolve_practice_via_manager_chain
    tx = make_transport([])  # no responses queued — any call would IndexError
    leaders = {"alice@x.com": "data-and-ai"}
    assert resolve_practice_via_manager_chain(
        "ALICE@X.COM", "tok", leaders, transport=tx,
    ) == "data-and-ai"
    assert len(tx.calls) == 0


def test_resolve_chain_one_hop_match():
    from aeuf.core.graph_practices import resolve_practice_via_manager_chain
    # bob's manager is alice (the leader). 1 /manager call.
    tx = make_transport([{"mail": "alice@x.com"}])
    leaders = {"alice@x.com": "data-and-ai"}
    assert resolve_practice_via_manager_chain(
        "bob@x.com", "tok", leaders, transport=tx,
    ) == "data-and-ai"
    assert len(tx.calls) == 1


def test_resolve_chain_three_hops():
    from aeuf.core.graph_practices import resolve_practice_via_manager_chain
    # ahmed -> graham -> sarah -> babbage (leader). 3 /manager calls.
    tx = make_transport([
        {"mail": "graham@x.com"},
        {"mail": "sarah@x.com"},
        {"mail": "babbage@x.com"},
    ])
    leaders = {"babbage@x.com": "data-and-ai"}
    assert resolve_practice_via_manager_chain(
        "ahmed@x.com", "tok", leaders, transport=tx,
    ) == "data-and-ai"
    assert len(tx.calls) == 3


def test_resolve_chain_returns_none_when_no_manager():
    """Top of org chart — None manager terminates the walk cleanly."""
    from aeuf.core.graph_practices import resolve_practice_via_manager_chain
    tx = make_transport([GraphAPIError(404, "{}")])
    leaders = {"babbage@x.com": "data-and-ai"}
    assert resolve_practice_via_manager_chain(
        "ceo@x.com", "tok", leaders, transport=tx,
    ) is None


def test_resolve_chain_max_hops_caps_walk():
    """Default max_hops=5; chain longer than 5 returns None."""
    from aeuf.core.graph_practices import resolve_practice_via_manager_chain
    # 6-deep chain with leader at step 6 — should NOT be reached at max_hops=5
    tx = make_transport([
        {"mail": "m1@x.com"},
        {"mail": "m2@x.com"},
        {"mail": "m3@x.com"},
        {"mail": "m4@x.com"},
        {"mail": "m5@x.com"},
        {"mail": "leader@x.com"},
    ])
    leaders = {"leader@x.com": "data-and-ai"}
    assert resolve_practice_via_manager_chain(
        "user@x.com", "tok", leaders, transport=tx, max_hops=5,
    ) is None
    # With max_hops=6 the same chain matches
    tx2 = make_transport([
        {"mail": "m1@x.com"}, {"mail": "m2@x.com"}, {"mail": "m3@x.com"},
        {"mail": "m4@x.com"}, {"mail": "m5@x.com"}, {"mail": "leader@x.com"},
    ])
    assert resolve_practice_via_manager_chain(
        "user@x.com", "tok", leaders, transport=tx2, max_hops=6,
    ) == "data-and-ai"


def test_resolve_chain_cycle_terminates():
    """If A's manager is B and B's manager is A (corrupt data), walk terminates."""
    from aeuf.core.graph_practices import resolve_practice_via_manager_chain
    tx = make_transport([
        {"mail": "b@x.com"},        # a -> b
        {"mail": "a@x.com"},        # b -> a (cycle)
    ])
    leaders = {"leader@x.com": "p"}
    assert resolve_practice_via_manager_chain(
        "a@x.com", "tok", leaders, transport=tx, max_hops=10,
    ) is None


def test_resolve_chain_practice_cache_short_circuits_second_walk():
    """Two users sharing a manager chain — second walk hits the cache."""
    from aeuf.core.graph_practices import resolve_practice_via_manager_chain
    leaders = {"leader@x.com": "data-and-ai"}
    manager_cache, practice_cache = {}, {}
    # User A: alice -> bob -> leader. 2 /manager calls.
    txA = make_transport([{"mail": "bob@x.com"}, {"mail": "leader@x.com"}])
    assert resolve_practice_via_manager_chain(
        "alice@x.com", "tok", leaders, transport=txA,
        manager_cache=manager_cache, practice_cache=practice_cache,
    ) == "data-and-ai"
    assert len(txA.calls) == 2
    assert "alice@x.com" in practice_cache and practice_cache["alice@x.com"] == "data-and-ai"

    # User B: charlie -> bob (already cached). ONE manager call.
    txB = make_transport([{"mail": "bob@x.com"}])
    assert resolve_practice_via_manager_chain(
        "charlie@x.com", "tok", leaders, transport=txB,
        manager_cache=manager_cache, practice_cache=practice_cache,
    ) == "data-and-ai"
    assert len(txB.calls) == 1, "second walk should hit practice cache on bob"


def test_sync_uses_manager_chain_when_dept_lookup_misses(conn, mapping):
    """End-to-end: dept='Services' (not in mapping) → falls through to manager chain."""
    # Seed a practice with manager_email
    conn.execute(
        "INSERT INTO practice_managers (practice_slug, manager_email) VALUES (?, ?)",
        ["data-and-ai", "babbage@x.com"],
    )
    # Fixture has 2 distinct emails needing practice:
    #   ada@example.com (across 2 Copilot orgs, 2 rows)
    #   aaron.bell@example.com (1 row)
    # Each user: dept lookup returns "Services" (NOT in dept mapping), then
    # the chain walk fires until it hits babbage (the practice leader).
    # Order matters: _emails_needing_practice returns sorted DISTINCT emails,
    # so aaron.p@... is processed BEFORE ada@... Queue responses accordingly.
    tx = make_transport([
        # Token
        {"access_token": "tok"},
        # AARON first: dept = 'Services' (not in mapping → fall through to chain)
        {"mail": "aaron.bell@example.com", "displayName": "Aaron", "department": "Services"},
        # walk: aaron -> babbage directly (LEADER, match)
        {"mail": "babbage@x.com"},
        # ADA second: dept = 'Services'
        {"mail": "ada@example.com", "displayName": "Ada", "department": "Services"},
        # walk: ada -> graham
        {"mail": "graham@x.com"},
        # walk: graham -> babbage (LEADER, match)
        {"mail": "babbage@x.com"},
    ])
    result = sync_practices_from_graph(
        conn,
        tenant_id="t", client_id="c", client_secret="s",
        mapping=mapping, transport=tx, apply=True,
    )
    assert result["status"] == "success"
    # Both ada (across 2 Copilot orgs) AND aaron should be matched.
    # matched_users counts DISTINCT emails: 2.
    assert result["matched_users"] == 2
    # updated_rows = 3 (2 copilot rows for ada + 1 copilot row for aaron).
    assert result["updated_rows"] == 3
    # Confirm the DB state
    rows = conn.execute(
        "SELECT user_key, practice FROM users WHERE practice = 'data-and-ai' ORDER BY user_key"
    ).fetchall()
    # 3 rows now have data-and-ai: the 2 copilot alovelace rows + 1 copilot aaron row.
    # The claude-code 'ada' row is excluded (it was pre-assigned cto).
    assert len(rows) == 3


def test_sync_layer_order_dept_mapping_wins_over_chain(conn, mapping):
    """If user's dept IS in the mapping, manager-chain is NOT walked (efficiency)."""
    conn.execute(
        "INSERT INTO practice_managers (practice_slug, manager_email) VALUES (?, ?)",
        ["data-and-ai", "babbage@x.com"],
    )
    # Distinct emails in fixture: ada@example.com, aaron.bell@example.com
    # Both have direct dept match — no /manager calls should fire.
    # Order matters: _emails_needing_practice returns DISTINCT emails sorted,
    # so aaron.p@... is processed BEFORE ada@... Queue responses to match.
    tx = make_transport([
        {"access_token": "tok"},
        # aaron first: dept = 'CTO' (in mapping)
        {"mail": "aaron.bell@example.com", "displayName": "S", "department": "CTO"},
        # ada second: dept = 'PMO' (in mapping)
        {"mail": "ada@example.com", "displayName": "V", "department": "PMO"},
        # NO manager calls — if any happen, IndexError.
    ])
    result = sync_practices_from_graph(
        conn,
        tenant_id="t", client_id="c", client_secret="s",
        mapping=mapping, transport=tx, apply=True,
    )
    assert result["status"] == "success"
    assert result["matched_users"] == 2
    # The 2 Copilot rows for ada (across 2 orgs) — newly stamped 'pmo' from dept lookup.
    # We scope to vendor=copilot to avoid the pre-seeded claude-code row that had practice='cto'.
    copilot_ada = conn.execute(
        "SELECT DISTINCT practice FROM users "
        "WHERE LOWER(email) = 'ada@example.com' AND vendor = 'copilot'"
    ).fetchall()
    assert copilot_ada == [("pmo",)]
    # Aaron's Copilot row stamped 'cto' from dept lookup.
    aaron = conn.execute(
        "SELECT practice FROM users WHERE LOWER(email) = 'aaron.bell@example.com'"
    ).fetchone()
    assert aaron[0] == "cto"


# ── apply_practices_to_users ALSO updates display_name from Entra ───────────
def test_apply_overwrites_autoderived_display_name_from_entra(conn):
    """The auto-create flow stamps display_name from the GitHub username (e.g.
    'alovelace (acme-apac)'). Entra's displayName is the canonical human
    name. Graph sync should overwrite the auto-derived value."""
    # Fixture conn has a Copilot user 'copilot:acme-apac:alovelace' whose
    # display_name is 'alovelace (acme-apac)' and email is 'ada@example.com'.
    mappings = [PracticeMapping(
        email="ada@example.com",
        department="AI Apps & Data",
        practice="data-and-ai",
        display_name="Ada Lovelace",  # what Entra returned
    )]
    apply_practices_to_users(conn, mappings)
    # All Copilot rows for that email should now show the Entra name
    names = conn.execute(
        "SELECT DISTINCT display_name FROM users "
        "WHERE LOWER(email) = 'ada@example.com' AND vendor = 'copilot'"
    ).fetchall()
    assert names == [("Ada Lovelace",)]


def test_apply_does_not_overwrite_display_name_when_entra_returned_empty(conn):
    """If Entra's displayName is blank/None, don't blank out our existing name."""
    # Capture the pre-existing display_name for the alovelace row
    before = conn.execute(
        "SELECT DISTINCT display_name FROM users "
        "WHERE user_key = 'copilot:_:alovelace'"
    ).fetchone()[0]
    mappings = [PracticeMapping(
        email="ada@example.com",
        department=None,
        practice="data-and-ai",
        display_name=None,  # Entra had no name
    )]
    apply_practices_to_users(conn, mappings)
    after = conn.execute(
        "SELECT DISTINCT display_name FROM users "
        "WHERE user_key = 'copilot:_:alovelace'"
    ).fetchone()[0]
    assert before == after, "must not clobber existing name with empty Entra response"


def test_apply_does_not_overwrite_set_practice(conn):
    """The 'cto' practice on the pre-seeded claude-code user must survive a
    sync that would have matched them to a different practice."""
    mappings = [PracticeMapping(
        email="ada@example.com",
        department="Sales",
        practice="sales",
        display_name="Ada",
    )]
    apply_practices_to_users(conn, mappings)
    # The claude-code row's practice was pre-set to 'cto' in the fixture
    cc_practice = conn.execute(
        "SELECT practice FROM users WHERE user_key = 'ada' AND vendor = 'claude-code'"
    ).fetchone()[0]
    assert cc_practice == "cto", "pre-set practice must be preserved"
