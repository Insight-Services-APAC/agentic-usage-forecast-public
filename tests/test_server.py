"""Integration tests for the security-audit-fixes regression surface.

Pins the behaviours fixed in PR #10 so a future refactor that silently
undoes one of them trips a test rather than rolling back into prod.

Covers:
- `require_admin` gating on the two ingest endpoints (auth:0001 + 0002)
- `_safe_upload_target` path-traversal sanitiser (injection:0001)
- Inline-JSON `</script>` escape in `_render_page` (the XSS lift from R1
  of the adversarial review)
- Slowapi 429 path + middleware order — guards the rate-limit chain so a
  future contributor reordering `add_middleware` calls breaks a test, not
  prod rate limiting
"""
from __future__ import annotations

import base64
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from design_app.auth import ROLE_ADMIN, ROLE_VIEWER


def _principal_header(email: str, roles: list[str]) -> dict:
    """Encode an X-MS-CLIENT-PRINCIPAL header for Container Apps Easy Auth."""
    claims = [{"typ": "preferred_username", "val": email}]
    for r in roles:
        claims.append({"typ": "roles", "val": r})
    payload = {"auth_typ": "aad", "name_typ": email, "role_typ": "roles", "claims": claims}
    encoded = base64.b64encode(json.dumps(payload).encode()).decode()
    return {"x-ms-client-principal": encoded}


@pytest.fixture
def app_with_isolated_db(tmp_path, monkeypatch):
    """Build the FastAPI app against a temporary DuckDB so tests don't touch the real one.

    The app reads DB_PATH at module import time, so we patch it AFTER the
    module loads to redirect every request. Also resets the global slowapi
    limiter counters between tests so 429 tests don't leak state.
    """
    db = tmp_path / "events.duckdb"
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    # Point both seed env vars at non-existent paths so the migration starts
    # from an empty table; otherwise the production CSVs in data/ would seed
    # test fixtures with unexpected rows.
    monkeypatch.setenv("AEUF_BU_ROLE_MAPPING_SEED_CSV", str(tmp_path / "no-bu-seed.csv"))
    monkeypatch.setenv("AEUF_DEPT_PRACTICE_SEED_CSV",   str(tmp_path / "no-dept-seed.csv"))
    monkeypatch.setenv("AEUF_PRACTICES_SEED_CSV",       str(tmp_path / "no-practices-seed.csv"))
    from design_app import server as server_mod
    monkeypatch.setattr(server_mod, "DB_PATH", db)
    monkeypatch.setattr(server_mod, "UPLOAD_ROOT", uploads)
    # Bootstrap the schema so startup_event-free TestClient calls work.
    from aeuf.core import bu_role_mapping as _bu
    from aeuf.core import department_to_practice as _dp
    from aeuf.core.identity import ensure_identity_schema
    from aeuf.core.store import connect, ensure_events_schema
    conn = connect(db)
    try:
        ensure_events_schema(conn)
        ensure_identity_schema(conn)
    finally:
        conn.close()
    # Reset module-level caches so prior tests' data doesn't leak in, plus
    # the slowapi limiter (its counters survive within the test process).
    _bu.invalidate_cache()
    _dp.invalidate_cache()
    server_mod.limiter.reset()
    return server_mod.app


# ── auth:0001 + 0002 — ingest endpoints require admin ───────────────────────
def test_ingest_copilot_requires_admin_viewer_gets_403(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    resp = client.post(
        "/api/ingest/copilot",
        headers=_principal_header("viewer@example.com", [ROLE_VIEWER]),
        files={"file": ("test.csv", b"user,model\nalice,gpt-4o\n", "text/csv")},
    )
    assert resp.status_code == 403, f"viewer should be 403, got {resp.status_code}: {resp.text}"


_CCUSAGE_MINIMAL = (Path(__file__).parent / "fixtures" / "claude_code_minimal.json").read_bytes()


def test_ingest_ccusage_self_service_viewer_attribution_forced_from_auth(app_with_isolated_db):
    """Non-admin uploaders get attribution FORCED from their auth principal.
    They cannot impersonate someone else even if they send form fields."""
    client = TestClient(app_with_isolated_db, raise_server_exceptions=False)
    # Viewer attempts to upload a ccusage file but sends Alice's identity in
    # the form. The server must IGNORE the form fields and use the viewer's
    # own email + display name from the X-MS-CLIENT-PRINCIPAL header.
    resp = client.post(
        "/api/ingest/ccusage",
        headers=_principal_header("viewer@example.com", [ROLE_VIEWER]),
        data={"user_key": "alice", "display_name": "Alice", "practice": "ops"},
        files={"file": ("ccusage.json", _CCUSAGE_MINIMAL, "application/json")},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["self_service"] is True
    assert body["attributed_to"] == "viewer@example.com", \
        "non-admin form-field impersonation must be ignored"


def test_ingest_ccusage_admin_requires_form_fields(app_with_isolated_db):
    """Admin uploads on behalf of teammates — must provide attribution explicitly."""
    client = TestClient(app_with_isolated_db, raise_server_exceptions=False)
    admin_h = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    # Missing user_key → 400 with explanation
    resp = client.post(
        "/api/ingest/ccusage", headers=admin_h,
        files={"file": ("ccusage.json", _CCUSAGE_MINIMAL, "application/json")},
    )
    assert resp.status_code == 400
    assert "user_key" in resp.json()["detail"]


def test_ingest_ccusage_admin_full_attribution_path(app_with_isolated_db):
    """Admin path: full form override works, self_service flag is False."""
    client = TestClient(app_with_isolated_db, raise_server_exceptions=False)
    admin_h = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    resp = client.post(
        "/api/ingest/ccusage", headers=admin_h,
        data={"user_key": "alice", "display_name": "Alice", "practice": "ops",
              "email": "alice@x.com"},
        files={"file": ("ccusage.json", _CCUSAGE_MINIMAL, "application/json")},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["self_service"] is False
    assert body["attributed_to"] == "alice"


def test_ingest_unauthenticated_gets_401(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    resp = client.post(
        "/api/ingest/copilot",
        files={"file": ("test.csv", b"a,b\n", "text/csv")},
    )
    # No principal at all -> middleware sets request.state.user = None ->
    # require_admin -> get_user raises 401 (not 403; 403 would mean we got
    # past auth and failed RBAC).
    assert resp.status_code == 401


# ── injection:0001 — _safe_upload_target sanitises path traversal ───────────
@pytest.mark.parametrize("evil_filename,expected_basename", [
    ("../../etc/passwd",             "passwd"),
    ("../../../data/events.duckdb",  "events.duckdb"),
    ("/absolute/path/secret.txt",    "secret.txt"),
    ("normal.csv",                   "normal.csv"),
    ("",                             "upload.bin"),
])
def test_safe_upload_target_strips_traversal(evil_filename, expected_basename):
    """Every evil filename must land inside upload_dir as the basename only."""
    from design_app.server import _safe_upload_target
    with tempfile.TemporaryDirectory() as td:
        upload_dir = Path(td) / "uploads" / "abc123"
        upload_dir.mkdir(parents=True)
        target = _safe_upload_target(upload_dir, evil_filename)
        # Two invariants: under upload_dir, basename matches.
        assert target.is_relative_to(upload_dir.resolve())
        assert target.name == expected_basename


def test_safe_upload_target_bare_dotdot_rejected():
    """`..` as the whole filename → after .name = '..', resolve goes UP → reject."""
    from fastapi import HTTPException

    from design_app.server import _safe_upload_target
    with tempfile.TemporaryDirectory() as td:
        upload_dir = Path(td) / "uploads" / "abc123"
        upload_dir.mkdir(parents=True)
        with pytest.raises(HTTPException) as exc:
            _safe_upload_target(upload_dir, "..")
        assert exc.value.status_code == 400


# ── XSS escape on inline JSON (lifted from R1 finding F3) ───────────────────
def test_render_page_escapes_close_script_in_bootstrap_json():
    """A DB string containing `</script>` must NOT close the inline script tag."""
    from design_app import server as server_mod
    # Patch build_bootstrap_data to inject hostile data without DB plumbing.
    hostile = {"users": [{"display_name": "alice</script><script>alert(1)</script>"}]}
    with patch.object(server_mod, "build_bootstrap_data", return_value=hostile):
        client = TestClient(server_mod.app)
        resp = client.get(
            "/",
            headers=_principal_header("ada.lovelace@example.com", []),
        )
        # The page renders (200 even if the dashboard JS chokes on the shape).
        assert resp.status_code == 200
        body = resp.text
        # The raw closing tag must not appear inside the bootstrap script block.
        # `</script>` only legitimately appears as the closing tag of our own
        # <script>…</script> wrapper; the injected data must be escaped.
        assert "alice</script>" not in body
        # The escaped form must appear instead.
        assert "alice<\\/script>" in body


# ── Rate limiting — pins middleware order + 429 behaviour ───────────────────
def test_rate_limit_returns_429_on_burst(app_with_isolated_db):
    """copilot ingest is decorated @limiter.limit('5/minute'); 6th call → 429.

    Uses `raise_server_exceptions=False` so the handler's CSV parse errors
    (the test sends a deliberately invalid CSV) surface as 500 responses
    instead of crashing the TestClient. slowapi's decorator counts the call
    regardless of handler outcome.
    """
    client = TestClient(app_with_isolated_db, raise_server_exceptions=False)
    admin_headers = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    statuses = []
    for _ in range(6):
        r = client.post(
            "/api/ingest/copilot",
            headers=admin_headers,
            files={"file": ("t.csv", b"a,b\n", "text/csv")},
        )
        statuses.append(r.status_code)
    assert statuses[-1] == 429, f"6th call should be rate-limited; got sequence {statuses}"


def test_rate_limit_key_uses_authenticated_email():
    """Different users get separate rate-limit budgets (per-identity, not per-IP)."""
    from design_app.auth import AeufUser
    from design_app.server import _rate_limit_key

    class _StubReq:
        def __init__(self, user):
            self.state = type("S", (), {"user": user})()
            self.client = type("C", (), {"host": "127.0.0.1"})()

    alice = AeufUser(email="alice@x.com", name="A", oid=None, roles=set())
    bob   = AeufUser(email="bob@x.com",   name="B", oid=None, roles=set())
    assert _rate_limit_key(_StubReq(alice)) == "alice@x.com"
    assert _rate_limit_key(_StubReq(bob)) == "bob@x.com"
    assert _rate_limit_key(_StubReq(None)) != _rate_limit_key(_StubReq(alice))


# ── Security headers middleware adds the baseline header set ────────────────
def test_security_headers_attached(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    resp = client.get(
        "/health",
        headers=_principal_header("ada.lovelace@example.com", []),
    )
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert "default-src 'self'" in resp.headers.get("Content-Security-Policy", "")
    assert "max-age=" in resp.headers.get("Strict-Transport-Security", "")


# ── New admin endpoints (PR #11): mappings + sync triggers ──────────────────
def test_bu_roles_crud_via_api(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])

    # List starts empty (fresh DB)
    r = client.get("/api/admin/bu-roles", headers=admin)
    assert r.status_code == 200
    assert r.json()["mappings"] == []

    # Upsert
    r = client.post("/api/admin/bu-roles", headers=admin,
                    json={"email": "Alice@x.com", "practice": "ops"})
    assert r.status_code == 200
    assert r.json()["upserted"] == "alice@x.com"

    # List shows the row (email preserves case for display)
    r = client.get("/api/admin/bu-roles", headers=admin)
    rows = r.json()["mappings"]
    assert len(rows) == 1
    assert rows[0]["email"] == "Alice@x.com"
    assert rows[0]["practice"] == "ops"

    # Delete
    r = client.delete("/api/admin/bu-roles/ALICE@x.com", headers=admin)
    assert r.status_code == 200
    r = client.get("/api/admin/bu-roles", headers=admin)
    assert r.json()["mappings"] == []


def test_bu_roles_crud_requires_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    viewer = _principal_header("viewer@x.com", [ROLE_VIEWER])
    assert client.get("/api/admin/bu-roles", headers=viewer).status_code == 403
    assert client.post("/api/admin/bu-roles", headers=viewer,
                       json={"email": "x@x.com", "practice": "ops"}).status_code == 403
    assert client.delete("/api/admin/bu-roles/x@x.com", headers=viewer).status_code == 403


def test_bu_roles_delete_404_when_missing(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.delete("/api/admin/bu-roles/nobody@x.com", headers=admin)
    assert r.status_code == 404


def test_department_mappings_crud_via_api(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])

    r = client.get("/api/admin/department-mappings", headers=admin)
    assert r.status_code == 200
    assert r.json()["mappings"] == []

    r = client.post("/api/admin/department-mappings", headers=admin,
                    json={"department": "AI Apps & Data", "practice_slug": "data-and-ai"})
    assert r.status_code == 200
    assert r.json()["upserted"] == "ai apps & data"

    # DELETE uses ?department=... query param (slash-safe — see admin.html)
    r = client.delete("/api/admin/department-mappings", params={"department": "AI Apps & Data"}, headers=admin)
    assert r.status_code == 200


def test_dept_mappings_require_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    viewer = _principal_header("viewer@x.com", [ROLE_VIEWER])
    assert client.get("/api/admin/department-mappings", headers=viewer).status_code == 403
    assert client.post("/api/admin/department-mappings", headers=viewer,
                       json={"department": "x", "practice_slug": "y"}).status_code == 403


def test_graph_sync_400_when_creds_missing(app_with_isolated_db, monkeypatch):
    """Sync endpoint refuses with itemised missing-creds message, not stack trace."""
    for v in ("AEUF_ENTRA_TENANT_ID", "AEUF_ENTRA_CLIENT_ID", "AEUF_ENTRA_CLIENT_SECRET"):
        monkeypatch.delenv(v, raising=False)
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post("/api/admin/sync/graph-practices", headers=admin, json={"dry_run": True})
    assert r.status_code == 400
    body = r.json()
    # Itemised — the operator must see which one is missing
    assert "AEUF_ENTRA_TENANT_ID" in body["error"]
    assert "AEUF_ENTRA_CLIENT_ID" in body["error"]
    assert "AEUF_ENTRA_CLIENT_SECRET" in body["error"]


def test_graph_sync_requires_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    viewer = _principal_header("viewer@x.com", [ROLE_VIEWER])
    r = client.post("/api/admin/sync/graph-practices", headers=viewer, json={"dry_run": True})
    assert r.status_code == 403


def test_member_csv_import_requires_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    viewer = _principal_header("viewer@x.com", [ROLE_VIEWER])
    r = client.post(
        "/api/admin/import/identity-csv",
        headers=viewer,
        files={"file": ("members.csv", b"login,email\nalice,alice@x.com\n", "text/csv")},
    )
    assert r.status_code == 403


def test_member_csv_import_runs_sync(app_with_isolated_db):
    """Happy path: a valid login,email CSV reaches sync_identities_from_file."""
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post(
        "/api/admin/import/identity-csv",
        headers=admin,
        files={"file": ("members.csv", b"login,email\nalice,alice@x.com\n", "text/csv")},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "success"
    assert body["fetched"] == 1


# ── F7 (R1) — practice validation on the new mapping endpoints ──────────────
def _seed_practice(app, slug):
    """Insert a row into the practices table the fixture's DB exposes."""
    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        conn.execute(
            "INSERT INTO practices (name, display_name, colour, owner_name) "
            "VALUES (?, ?, NULL, NULL) ON CONFLICT DO NOTHING",
            [slug, slug.upper()],
        )
    finally:
        conn.close()


def test_bu_roles_rejects_unknown_practice_when_practices_seeded(app_with_isolated_db):
    """Once the practices table has rows, validation rejects typos."""
    _seed_practice(app_with_isolated_db, "ops")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post("/api/admin/bu-roles", headers=admin,
                    json={"email": "x@x.com", "practice": "tpyo"})
    assert r.status_code == 400
    assert "unknown practice" in r.json()["detail"].lower()
    assert "ops" in r.json()["detail"]


def test_bu_roles_accepts_known_practice(app_with_isolated_db):
    _seed_practice(app_with_isolated_db, "ops")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post("/api/admin/bu-roles", headers=admin,
                    json={"email": "x@x.com", "practice": "ops"})
    assert r.status_code == 200, r.text


def test_bu_roles_skips_validation_on_empty_practices(app_with_isolated_db):
    """Bootstrap path: empty practices table → any practice slug accepted.
    Lets a fresh-deploy admin populate mappings before running bulk_setup."""
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post("/api/admin/bu-roles", headers=admin,
                    json={"email": "x@x.com", "practice": "anything"})
    assert r.status_code == 200, r.text


def test_dept_mappings_rejects_unknown_practice_when_seeded(app_with_isolated_db):
    _seed_practice(app_with_isolated_db, "data-and-ai")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post("/api/admin/department-mappings", headers=admin,
                    json={"department": "AI Apps", "practice_slug": "made-up-slug"})
    assert r.status_code == 400
    assert "unknown practice_slug" in r.json()["detail"].lower()


def test_dept_mappings_accepts_known_practice(app_with_isolated_db):
    _seed_practice(app_with_isolated_db, "data-and-ai")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post("/api/admin/department-mappings", headers=admin,
                    json={"department": "AI Apps", "practice_slug": "data-and-ai"})
    assert r.status_code == 200, r.text


# ── /api/admin/practices CRUD ──────────────────────────────────────────────
def test_practices_list_returns_seeded_practices(app_with_isolated_db):
    """The endpoint returns the practices the schema-ensure auto-seeded
    (but NOT in this fixture — we point AEUF_PRACTICES_SEED_CSV at no-such-file
    in the fixture, so the table starts empty)."""
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.get("/api/admin/practices", headers=admin)
    assert r.status_code == 200
    assert r.json() == {"practices": []}


def test_practices_put_managers_replaces_list_atomically(app_with_isolated_db):
    """PUT replaces the full list. Second save reflects the LAST input."""
    _seed_practice(app_with_isolated_db, "ops")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])

    r = client.put("/api/admin/practices/ops/managers", headers=admin,
                   json={"emails": ["ALICE@x.com", "Bob@x.com"]})
    assert r.status_code == 200
    body = r.json()
    assert body["slug"] == "ops"
    assert sorted(body["managers"]) == ["alice@x.com", "bob@x.com"]

    r = client.get("/api/admin/practices", headers=admin)
    row = next(p for p in r.json()["practices"] if p["slug"] == "ops")
    assert sorted(row["managers"]) == ["alice@x.com", "bob@x.com"]

    # Second save with a different list — REPLACES, doesn't append
    r = client.put("/api/admin/practices/ops/managers", headers=admin,
                   json={"emails": ["charlie@x.com"]})
    assert r.status_code == 200
    assert r.json()["managers"] == ["charlie@x.com"]
    r = client.get("/api/admin/practices", headers=admin)
    row = next(p for p in r.json()["practices"] if p["slug"] == "ops")
    assert row["managers"] == ["charlie@x.com"]


def test_practices_put_managers_empty_list_clears_all(app_with_isolated_db):
    """PUT with [] removes every manager for that practice."""
    _seed_practice(app_with_isolated_db, "ops")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    client.put("/api/admin/practices/ops/managers", headers=admin,
               json={"emails": ["alice@x.com"]})
    r = client.put("/api/admin/practices/ops/managers", headers=admin,
                   json={"emails": []})
    assert r.status_code == 200
    assert r.json()["managers"] == []


def test_practices_put_managers_dedup_and_normalise(app_with_isolated_db):
    """Whitespace, case-variants, and dupes collapse to a single normalised entry."""
    _seed_practice(app_with_isolated_db, "ops")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.put("/api/admin/practices/ops/managers", headers=admin,
                   json={"emails": ["  ALICE@x.com ", "alice@x.com", "ALICE@X.COM", ""]})
    assert r.status_code == 200
    assert r.json()["managers"] == ["alice@x.com"]


def test_practices_put_managers_404_unknown_slug(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.put("/api/admin/practices/does-not-exist/managers", headers=admin,
                   json={"emails": ["x@x.com"]})
    assert r.status_code == 404


def test_practices_endpoints_require_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    viewer = _principal_header("viewer@x.com", [ROLE_VIEWER])
    assert client.get("/api/admin/practices", headers=viewer).status_code == 403
    assert client.put("/api/admin/practices/ops/managers", headers=viewer,
                      json={"emails": ["x@x.com"]}).status_code == 403


# ── Danger reset — admin gate + typed-confirm + scope behaviour ─────────────
def test_danger_reset_requires_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    viewer = _principal_header("viewer@x.com", [ROLE_VIEWER])
    r = client.post("/api/admin/danger/reset", headers=viewer,
                    json={"confirm": "WIPE_ALL_DATA", "scope": "events"})
    assert r.status_code == 403


def test_danger_reset_requires_typed_confirm(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post("/api/admin/danger/reset", headers=admin,
                    json={"confirm": "wipe_all_data", "scope": "events"})  # wrong case
    assert r.status_code == 400
    assert "WIPE_ALL_DATA" in r.json()["detail"]


def test_danger_reset_rejects_invalid_scope(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post("/api/admin/danger/reset", headers=admin,
                    json={"confirm": "WIPE_ALL_DATA", "scope": "everything"})
    assert r.status_code == 400


def test_danger_reset_events_scope_wipes_events_only(app_with_isolated_db):
    """scope=events deletes events but preserves users + ingest_runs."""
    from design_app import server as server_mod
    # Seed: 1 user, 1 event, 1 ingest_run
    conn = server_mod._get_rw_conn()
    try:
        conn.execute(
            "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice, email) "
            "VALUES ('u1', 'U1', 'copilot', 'copilot:_:u1', 'enterprise', 'cto', NULL)"
        )
        conn.execute(
            "INSERT INTO events (event_date, vendor, product, agent_kind, model, sku, "
            "actor_id, source, native_cost_usd, source_row_hash) "
            "VALUES ('2026-01-01', 'copilot', 'p', 'k', 'm', 's', 'copilot:_:u1', 'test', 1.0, 'h1')"
        )
        conn.execute(
            "INSERT INTO ingest_runs (ingest_id, file_index, started_at, vendor, file_name, "
            "file_path, status) VALUES ('ing1', 0, CURRENT_TIMESTAMP, 'copilot', 'x.csv', '/tmp/x.csv', 'success')"
        )
    finally:
        conn.close()

    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post("/api/admin/danger/reset", headers=admin,
                    json={"confirm": "WIPE_ALL_DATA", "scope": "events"})
    assert r.status_code == 200, r.text
    deleted = r.json()["deleted"]
    assert deleted == {"events": 1}

    conn = server_mod._get_conn()
    try:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1  # preserved
        assert conn.execute("SELECT COUNT(*) FROM ingest_runs").fetchone()[0] == 1
    finally:
        conn.close()


def test_danger_reset_users_scope_wipes_users_and_events(app_with_isolated_db):
    """scope=users deletes users AND events (events join on user actor_id)."""
    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        conn.execute(
            "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice, email) "
            "VALUES ('u1', 'U1', 'copilot', 'copilot:_:u1', 'enterprise', 'cto', NULL)"
        )
        conn.execute(
            "INSERT INTO events (event_date, vendor, product, agent_kind, model, sku, "
            "actor_id, source, native_cost_usd, source_row_hash) "
            "VALUES ('2026-01-01', 'copilot', 'p', 'k', 'm', 's', 'copilot:_:u1', 'test', 1.0, 'h1')"
        )
    finally:
        conn.close()

    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post("/api/admin/danger/reset", headers=admin,
                    json={"confirm": "WIPE_ALL_DATA", "scope": "users"})
    assert r.status_code == 200
    deleted = r.json()["deleted"]
    assert deleted == {"events": 1, "users": 1}


def test_danger_reset_never_touches_config_tables(app_with_isolated_db):
    """Practices, bu_role_mapping, department_to_practice, pricing — UNTOUCHED."""
    from design_app import server as server_mod
    _seed_practice(app_with_isolated_db, "ops")
    conn = server_mod._get_rw_conn()
    try:
        conn.execute(
            "INSERT INTO bu_role_mapping (email_lower, email, practice) "
            "VALUES ('alice@x.com', 'alice@x.com', 'ops')"
        )
        conn.execute(
            "INSERT INTO department_to_practice (department_lower, department, practice_slug) "
            "VALUES ('ai apps', 'AI Apps', 'ops')"
        )
    finally:
        conn.close()

    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.post("/api/admin/danger/reset", headers=admin,
                    json={"confirm": "WIPE_ALL_DATA", "scope": "all"})
    assert r.status_code == 200

    conn = server_mod._get_conn()
    try:
        assert conn.execute("SELECT COUNT(*) FROM practices").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM bu_role_mapping").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM department_to_practice").fetchone()[0] == 1
    finally:
        conn.close()


# ── /api/admin/users — display_name + email now editable ────────────────────
def _seed_user(app, user_key, display_name, vendor, email=None):
    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        conn.execute(
            "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice, email) "
            "VALUES (?, ?, ?, ?, 'enterprise', NULL, ?)",
            [user_key, display_name, vendor, f"{vendor}:_:{user_key}", email],
        )
    finally:
        conn.close()


def test_admin_patch_user_can_update_display_name(app_with_isolated_db):
    _seed_user(app_with_isolated_db, "alice", "alice (acme-apac)", "copilot")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.patch("/api/admin/users/alice", headers=admin,
                     json={"display_name": "Alice Andersson"})
    assert r.status_code == 200
    r = client.get("/api/admin/users", headers=admin)
    row = next(u for u in r.json()["users"] if u["user_key"] == "alice")
    assert row["display_name"] == "Alice Andersson"


def test_admin_patch_user_can_update_email(app_with_isolated_db):
    _seed_user(app_with_isolated_db, "alice", "Alice", "copilot")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.patch("/api/admin/users/alice", headers=admin,
                     json={"email": "ALICE@example.com"})
    assert r.status_code == 200
    r = client.get("/api/admin/users", headers=admin)
    row = next(u for u in r.json()["users"] if u["user_key"] == "alice")
    assert row["email"] == "alice@example.com"  # lowercased


def test_admin_patch_user_empty_email_clears_to_null(app_with_isolated_db):
    _seed_user(app_with_isolated_db, "alice", "Alice", "copilot", email="alice@x.com")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.patch("/api/admin/users/alice", headers=admin, json={"email": ""})
    assert r.status_code == 200
    r = client.get("/api/admin/users", headers=admin)
    row = next(u for u in r.json()["users"] if u["user_key"] == "alice")
    assert row["email"] is None


def test_admin_list_users_returns_email_field(app_with_isolated_db):
    _seed_user(app_with_isolated_db, "alice", "Alice", "copilot", email="alice@x.com")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.get("/api/admin/users", headers=admin)
    row = next(u for u in r.json()["users"] if u["user_key"] == "alice")
    assert "email" in row
    assert row["email"] == "alice@x.com"


# ── PR #19: canonical user grouping by email + propagating PATCH/DELETE ─────
def _seed_user_with_email(app, user_key, display_name, vendor, email, actor_id=None):
    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        conn.execute(
            "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice, email) "
            "VALUES (?, ?, ?, ?, 'enterprise', NULL, ?)",
            [user_key, display_name, vendor, actor_id or f"{vendor}:_:{user_key}", email],
        )
    finally:
        conn.close()


def _seed_event(app, actor_id, vendor, cost=1.0, source_row_hash=None):
    import hashlib

    from design_app import server as server_mod
    if source_row_hash is None:
        source_row_hash = hashlib.blake2s(
            f"{actor_id}|{cost}".encode(), digest_size=16
        ).hexdigest()
    conn = server_mod._get_rw_conn()
    try:
        conn.execute(
            "INSERT INTO events (event_date, vendor, product, agent_kind, model, sku, "
            "actor_id, source, native_cost_usd, source_row_hash) "
            "VALUES ('2026-01-01', ?, 'p', 'k', 'm', 's', ?, 'test', ?, ?)",
            [vendor, actor_id, cost, source_row_hash],
        )
    finally:
        conn.close()


def test_admin_list_users_groups_by_email(app_with_isolated_db):
    """Two user_keys sharing an email collapse to ONE canonical row."""
    # Noah under blank org AND under acme-apac → 2 user_keys, same email
    _seed_user_with_email(app_with_isolated_db, "copilot:_:noah",
                          "Noah Patel", "copilot",
                          "noah@example.com", "copilot:_:noah")
    _seed_user_with_email(app_with_isolated_db, "copilot:acme-apac:noah",
                          "Noah Patel", "copilot",
                          "noah@example.com", "copilot:acme-apac:noah")
    _seed_event(app_with_isolated_db, "copilot:_:noah", "copilot", cost=45.0)
    _seed_event(app_with_isolated_db, "copilot:acme-apac:noah", "copilot", cost=40.0)

    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.get("/api/admin/users", headers=admin)
    noah_rows = [u for u in r.json()["users"] if u.get("email") == "noah@example.com"]
    assert len(noah_rows) == 1, "two user_keys with same email must collapse to one canonical row"
    row = noah_rows[0]
    # Spend is the SUM across both underlying rows
    assert row["spend_total"] == 85.0
    assert row["events"] == 2
    # underlying_keys lists both user_keys
    assert sorted(row["underlying_keys"]) == [
        "copilot:_:noah",
        "copilot:acme-apac:noah",
    ]


def test_admin_list_users_no_email_keeps_separate_rows(app_with_isolated_db):
    """Users without an email fall back to user_key grouping — no false-positive merge."""
    _seed_user_with_email(app_with_isolated_db, "ghost-a", "Ghost A", "copilot", None)
    _seed_user_with_email(app_with_isolated_db, "ghost-b", "Ghost B", "copilot", None)
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.get("/api/admin/users", headers=admin)
    ghosts = [u for u in r.json()["users"] if (u.get("display_name") or "").startswith("Ghost")]
    assert len(ghosts) == 2, "two emailless users must NOT collapse to one row"


def test_patch_by_email_propagates_to_all_underlying_rows(app_with_isolated_db):
    """A canonical PATCH updates every user row sharing the email."""
    _seed_user_with_email(app_with_isolated_db, "copilot:_:noah",
                          "Noah (old name)", "copilot",
                          "noah@example.com", "copilot:_:noah")
    _seed_user_with_email(app_with_isolated_db, "copilot:acme-apac:noah",
                          "Noah (old name)", "copilot",
                          "noah@example.com", "copilot:acme-apac:noah")
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.patch(
        "/api/admin/users/by-email/noah@example.com",
        headers=admin,
        json={"display_name": "Noah Patel", "practice": "ops"},
    )
    assert r.status_code == 200
    assert r.json()["updated_rows"] == 2

    from design_app import server as server_mod
    conn = server_mod._get_conn()
    try:
        rows = conn.execute(
            "SELECT display_name, practice FROM users WHERE LOWER(email) = ?"
            " ORDER BY user_key",
            ["noah@example.com"],
        ).fetchall()
    finally:
        conn.close()
    assert rows == [
        ("Noah Patel", "ops"),
        ("Noah Patel", "ops"),
    ]


def test_patch_by_email_404_when_no_match(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.patch(
        "/api/admin/users/by-email/nobody@x.com", headers=admin,
        json={"display_name": "Ghost"},
    )
    assert r.status_code == 404


def test_delete_by_email_drops_all_users_and_their_events(app_with_isolated_db):
    """Delete-by-email wipes EVERY underlying row + all their events."""
    _seed_user_with_email(app_with_isolated_db, "copilot:_:noah",
                          "Noah", "copilot",
                          "noah@example.com", "copilot:_:noah")
    _seed_user_with_email(app_with_isolated_db, "copilot:acme-apac:noah",
                          "Noah", "copilot",
                          "noah@example.com", "copilot:acme-apac:noah")
    _seed_event(app_with_isolated_db, "copilot:_:noah", "copilot",
                cost=10.0, source_row_hash="evt-a")
    _seed_event(app_with_isolated_db, "copilot:acme-apac:noah", "copilot",
                cost=20.0, source_row_hash="evt-b")
    _seed_event(app_with_isolated_db, "copilot:acme-apac:noah", "copilot",
                cost=30.0, source_row_hash="evt-c")

    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.delete("/api/admin/users/by-email/noah@example.com", headers=admin)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deleted_users"] == 2
    assert sorted(body["deleted_keys"]) == [
        "copilot:_:noah",
        "copilot:acme-apac:noah",
    ]
    assert body["events_dropped"] == 3

    from design_app import server as server_mod
    conn = server_mod._get_conn()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM users WHERE LOWER(email) = 'noah@example.com'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM events WHERE actor_id LIKE 'copilot:%:noah'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_canonical_endpoints_require_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    viewer = _principal_header("viewer@x.com", [ROLE_VIEWER])
    assert client.patch(
        "/api/admin/users/by-email/x@x.com", headers=viewer,
        json={"display_name": "X"},
    ).status_code == 403
    assert client.delete(
        "/api/admin/users/by-email/x@x.com", headers=viewer,
    ).status_code == 403


# ── bootstrap freshness + last_complete period anchor ───────────────────────
def _insert_event(conn, ymd, vendor):
    """Minimal event + user row helper for bootstrap shape tests. The unified
    view INNER JOINs users on (actor_id, vendor), so a bare event row with no
    matching user is invisible to bootstrap aggregates."""
    actor = f"{vendor}:_:u"
    conn.execute(
        "INSERT OR IGNORE INTO users (user_key, display_name, vendor, actor_id, "
        "plan_type, practice, email) "
        "VALUES (?, 'U', ?, ?, 'enterprise', 'cto', NULL)",
        ["u", vendor, actor],
    )
    conn.execute(
        "INSERT INTO events (event_date, vendor, product, agent_kind, model, sku, "
        "actor_id, source, native_cost_usd, source_row_hash) "
        "VALUES (?, ?, 'p', 'k', 'm', 's', ?, 'test', 1.0, ?)",
        [ymd, vendor, actor, f"{vendor}-{ymd}-{actor}"],
    )


def test_bootstrap_exposes_data_freshness_per_vendor(app_with_isolated_db):
    """Bootstrap.data_freshness must return the max event_date per vendor as
    an ISO string. Without this the UI cannot render the freshness row."""
    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        _insert_event(conn, "2026-03-15", "copilot")
        _insert_event(conn, "2026-04-30", "copilot")  # max copilot
        _insert_event(conn, "2026-05-20", "claude-code")  # max claude
    finally:
        conn.close()
    boot = server_mod.build_bootstrap_data()
    assert boot["data_freshness"] == {
        "copilot":     "2026-04-30",
        "claude-code": "2026-05-20",
    }


def test_bootstrap_last_complete_period_excludes_current_calendar_month(
    app_with_isolated_db,
):
    """`last_complete` must be the most-recent period that is NOT the current
    calendar month. Copilot exports omit the in-flight month, so anchoring the
    dashboard to it would always show partial numbers."""
    from datetime import date

    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        _insert_event(conn, "2026-03-15", "copilot")
        _insert_event(conn, "2026-04-30", "copilot")
        _insert_event(conn, "2026-05-10", "copilot")  # current month
    finally:
        conn.close()
    boot = server_mod.build_bootstrap_data(today=date(2026, 5, 24))
    # 2026-05 is the current month → must be skipped; April is the answer.
    assert boot["period"]["last_complete"] == "2026-04"
    # The options list still includes every period (including current) so the
    # user can opt in to mid-month flux when they want it.
    periods = [p["period"] for p in boot["period"]["options"]]
    assert "2026-05" in periods and "2026-04" in periods


def test_bootstrap_last_complete_none_when_only_current_month(
    app_with_isolated_db,
):
    """If the DB only has the current calendar month, last_complete is None —
    the client falls back to 'all periods' rather than redirecting to nothing."""
    from datetime import date

    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        _insert_event(conn, "2026-05-10", "copilot")
    finally:
        conn.close()
    boot = server_mod.build_bootstrap_data(today=date(2026, 5, 24))
    assert boot["period"]["last_complete"] is None


def test_bootstrap_weekly_trend_honours_period_scope(app_with_isolated_db):
    """Weekly trend must filter by the period_clause. Previously the SQL
    omitted the WHERE so a scoped view still pulled every week ever, and
    the chart drew a 14-week rolling window regardless of the period
    dropdown — at odds with the rest of the dashboard."""
    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        _insert_event(conn, "2026-03-15", "copilot")
        _insert_event(conn, "2026-04-10", "copilot")
        _insert_event(conn, "2026-04-25", "copilot")
        _insert_event(conn, "2026-05-05", "copilot")
    finally:
        conn.close()

    boot = server_mod.build_bootstrap_data(period="2026-04")
    weeks_in_april = [w["week"] for w in boot["weeks"]]
    # Every week bucket must overlap April (date_trunc('week') can return the
    # last Monday of March for a record dated April 1-7 — that's expected).
    assert weeks_in_april, "April scope must produce at least one week"
    assert not any(w.startswith("2026-05") for w in weeks_in_april), \
        f"May weeks must not appear when scoped to April: {weeks_in_april}"


def test_bootstrap_weekly_trend_null_for_vendor_without_data(app_with_isolated_db):
    """Per-vendor cell must be null (not 0) for weeks where that vendor had
    no events — Plotly skips nulls and draws a gap, instead of showing the
    misleading drop-to-zero cliff."""
    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        # Week A: both vendors had data. Week B: only Claude.
        _insert_event(conn, "2026-04-07", "copilot")
        _insert_event(conn, "2026-04-07", "claude-code")
        _insert_event(conn, "2026-04-14", "claude-code")
    finally:
        conn.close()

    boot = server_mod.build_bootstrap_data(period="2026-04")
    # Week starting 2026-04-13 (Monday for 2026-04-14) has only Claude data.
    claude_only_week = next(w for w in boot["weeks"]
                            if w["claude-code"] is not None and w["copilot"] is None)
    assert claude_only_week is not None, \
        f"expected a week with copilot=None, claude-code numeric; got {boot['weeks']}"


def test_bootstrap_cumulative_aic_and_pool_threshold(app_with_isolated_db):
    """Cumulative AIC payload must have one entry per day with a running total,
    a within_pool flag, and the threshold itself surfaced at top-level. GitHub-
    tool parity feature; the chart depends on this exact shape."""
    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        # Three Copilot events on different days. native_cost_usd is the AIC
        # gross dollar; cumulative crosses are easy to verify by hand.
        for ymd, cost in [("2026-04-01", 100.0), ("2026-04-02", 200.0), ("2026-04-03", 50.0)]:
            conn.execute(
                "INSERT OR IGNORE INTO users (user_key, display_name, vendor, actor_id, "
                "plan_type, practice, email) VALUES ('cu', 'CU', 'copilot', 'copilot:_:cu', "
                "'enterprise', 'cto', NULL)"
            )
            conn.execute(
                "INSERT INTO events (event_date, vendor, product, agent_kind, model, sku, "
                "actor_id, source, native_cost_usd, source_row_hash) "
                "VALUES (?, 'copilot', 'p', 'k', 'm', 's', 'copilot:_:cu', 'test', ?, ?)",
                [ymd, cost, f"cum-{ymd}"],
            )
    finally:
        conn.close()

    boot = server_mod.build_bootstrap_data(period="2026-04")
    cum = boot["cumulative_aic"]
    assert len(cum) == 3, f"expected one row per active day, got {len(cum)}"
    assert cum[0]["cumulative_usd"] == 100.0
    assert cum[1]["cumulative_usd"] == 300.0
    assert cum[2]["cumulative_usd"] == 350.0
    # pool_threshold_usd surfaces — derived from billing engine's pool_total_org_usd.
    assert "pool_threshold_usd" in boot
    assert isinstance(boot["pool_threshold_usd"], (int, float))


def test_bootstrap_spend_insights_segments_partition_users(app_with_isolated_db):
    """Spend Insights segments (Power/Heavy/Typical/Light) must together
    account for every active user without overlap. The percentile boundaries
    mirror GitHub's tool, so they should remain stable."""
    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        # 20 users with descending Copilot AIC spend.
        for i in range(20):
            conn.execute(
                "INSERT OR IGNORE INTO users (user_key, display_name, vendor, actor_id, "
                "plan_type, practice, email) VALUES (?, ?, 'copilot', ?, 'enterprise', 'cto', ?)",
                [f"u{i}", f"U{i}", f"copilot:_:u{i}", f"u{i}@x.com"],
            )
            conn.execute(
                "INSERT INTO events (event_date, vendor, product, agent_kind, model, sku, "
                "actor_id, source, native_cost_usd, source_row_hash) "
                "VALUES ('2026-04-15', 'copilot', 'p', 'k', 'm', 's', ?, 'test', ?, ?)",
                [f"copilot:_:u{i}", 100.0 * (20 - i), f"si-{i}"],
            )
    finally:
        conn.close()

    boot = server_mod.build_bootstrap_data(period="2026-04")
    si = boot["spend_insights"]
    assert si["active_users"] == 20
    total_seg_users = sum(s["users"] for s in si["segments"])
    assert total_seg_users == 20, f"segments must partition every user: {si['segments']}"
    # Concentration metrics produced
    labels = [c["label"] for c in si["concentration"]]
    assert any(label == "Top user" for label in labels)
    assert any(label == "Top 5 users" for label in labels)
    assert any(label.startswith("Top 10%") for label in labels)


def test_bootstrap_organizations_groups_by_org_column(app_with_isolated_db):
    """Per-organization rollup groups events by their `org` column, with
    empty/null org bucketed as '(no org)'. Multi-org enterprises rely on
    this for the per-org breakdown view."""
    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        for org, cost in [("orgA", 100.0), ("orgB", 50.0), (None, 25.0)]:
            actor = f"copilot:_:u_{org or 'none'}"
            conn.execute(
                "INSERT OR IGNORE INTO users (user_key, display_name, vendor, actor_id, "
                "plan_type, practice, email) VALUES (?, ?, 'copilot', ?, 'enterprise', 'cto', NULL)",
                [f"u_{org or 'none'}", "U", actor],
            )
            conn.execute(
                "INSERT INTO events (event_date, vendor, product, agent_kind, model, sku, "
                "actor_id, source, native_cost_usd, source_row_hash, org) "
                "VALUES ('2026-04-15', 'copilot', 'p', 'k', 'm', 's', ?, 'test', ?, ?, ?)",
                [actor, cost, f"org-{org}", org],
            )
    finally:
        conn.close()
    boot = server_mod.build_bootstrap_data(period="2026-04")
    orgs = boot["organizations"]
    # Sorted DESC by AIC gross
    assert orgs[0]["org"] == "orgA" and orgs[0]["aic_gross_usd"] == 100.0
    assert any(o["org"] == "(no org)" for o in orgs), \
        "NULL/empty org must bucket under '(no org)'"


def test_bootstrap_last_complete_skips_future_dated_periods(
    app_with_isolated_db,
):
    """Future-dated events (test fixtures, clock skew, malformed imports) must
    NOT become the anchor — anchoring the dashboard to a fabricated future
    month is worse than the bug we fixed. Guards against a regression of the
    `>=` comparison flipping back to `!=` or `>`."""
    from datetime import date

    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        _insert_event(conn, "2026-04-30", "copilot")       # legit past month
        _insert_event(conn, "2027-01-15", "copilot")       # stray future event
    finally:
        conn.close()
    boot = server_mod.build_bootstrap_data(today=date(2026, 5, 24))
    assert boot["period"]["last_complete"] == "2026-04", \
        "future-dated 2027-01 must be skipped, not picked as the anchor"


# ── Practice-group taxonomy + detections JSON contract ──────────────────────
def test_bootstrap_optimisations_carry_practice_group(app_with_isolated_db):
    """The JS layer reads optimisations[i].practice_group to group R-cards by
    practice. Dropping the field server-side silently breaks the UI without
    failing test_patterns.py (which tests the Optimisation dataclass, not the
    JSON shape)."""
    from design_app import server as server_mod
    boot = server_mod.build_bootstrap_data()
    opts = boot.get("optimisations", [])
    assert opts, "bootstrap must always emit the R1–R6 optimisations list"
    allowed = {"session-hygiene", "tool-mastery", "context-management"}
    for o in opts:
        assert o.get("practice_group") in allowed, (
            f"{o.get('code')!r} missing or invalid practice_group: {o!r}"
        )


def test_bootstrap_emits_detections_list(app_with_isolated_db):
    """Bootstrap must always include a `detections` key, even when empty —
    the JS layer assumes `boot.detections || []`. A missing key would not
    break with the `|| []` fallback today but would mask a server-side
    regression where the runner stopped being called at all."""
    from design_app import server as server_mod
    boot = server_mod.build_bootstrap_data()
    assert "detections" in boot, "detections key must be present"
    assert isinstance(boot["detections"], list), "detections must be a list"
    # Empty DB → no triggers (each detector requires non-trivial data volumes).
    assert boot["detections"] == []


def test_bootstrap_emits_severities_matches_python_literal(app_with_isolated_db):
    """The JS `ALLOWED_SEVERITIES` whitelist is built from `boot.severities` so
    that the JS guard cannot drift from what the server can emit. Verify the
    server's emitted list matches `typing.get_args(Severity)` exactly — if a
    future contributor narrows or widens the Literal, this test catches a
    forgotten server-side update."""
    from typing import get_args

    from aeuf.core.patterns import Severity
    from design_app import server as server_mod
    boot = server_mod.build_bootstrap_data()
    assert boot.get("severities") == list(get_args(Severity)), (
        "boot.severities must mirror the Severity Literal exactly; "
        f"got {boot.get('severities')!r}, expected {list(get_args(Severity))!r}"
    )


# ── Copilot billing-API sync endpoints ──────────────────────────────────────
def test_admin_copilot_billing_requires_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    resp = client.post("/api/admin/sync/copilot-billing", json={},
                       headers=_principal_header("viewer@example.com", [ROLE_VIEWER]))
    assert resp.status_code == 403


def test_admin_copilot_billing_400_without_enterprise(app_with_isolated_db, monkeypatch):
    monkeypatch.delenv("AEUF_GITHUB_ENTERPRISE_SLUG", raising=False)
    monkeypatch.setenv("AEUF_GITHUB_ADMIN_TOKEN", "tok")
    client = TestClient(app_with_isolated_db)
    resp = client.post("/api/admin/sync/copilot-billing", json={},
                       headers=_principal_header("admin@example.com", [ROLE_ADMIN]))
    assert resp.status_code == 400
    assert "enterprise" in resp.json().get("error", "")


# ── Vendor-scoped wipe + claude-code re-hash migration ──────────────────────
def test_danger_reset_accepts_vendor_scope(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    r = client.post(
        "/api/admin/danger/reset",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
        json={"confirm": "WIPE_ALL_DATA", "scope": "copilot"},
    )
    assert r.status_code == 200
    assert "events:copilot" in r.json().get("deleted", {})


def test_danger_reset_rejects_unknown_scope(app_with_isolated_db):
    client = TestClient(app_with_isolated_db, raise_server_exceptions=False)
    r = client.post(
        "/api/admin/danger/reset",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
        json={"confirm": "WIPE_ALL_DATA", "scope": "bogus"},
    )
    assert r.status_code == 400


def test_rehash_claude_requires_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    r = client.post(
        "/api/admin/migrate/rehash-claude",
        headers=_principal_header("viewer@example.com", [ROLE_VIEWER]),
    )
    assert r.status_code == 403


def test_rehash_claude_empty_ok(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    r = client.post(
        "/api/admin/migrate/rehash-claude",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
    )
    assert r.status_code == 200 and r.json()["rehashed"] == 0


_CC_ONE = (b'{"daily":[{"date":"2026-05-01","modelBreakdowns":[{"modelName":"m",'
           b'"inputTokens":10,"outputTokens":10,"cacheCreationTokens":10,'
           b'"cacheReadTokens":10,"cost":5.0}]}]}')


# ── Consolidated ccusage upload (role-aware: self-service + admin) ───────────
def test_consolidated_self_service_forces_own_email_ignores_absorb(app_with_isolated_db):
    """A non-admin's upload is attributed to THEIR own email; the body email + absorb are
    ignored (a user cannot attribute to, or delete, anyone else)."""
    from aeuf.adapters import claude_code
    from aeuf.core.store import connect, ensure_events_schema, insert_events
    from design_app import server as server_mod
    conn = connect(server_mod.DB_PATH)
    ensure_events_schema(conn)
    insert_events(conn, claude_code.transform(
        {"daily": [{"date": "2026-05-01", "modelBreakdowns": [
            {"modelName": "m", "inputTokens": 1, "outputTokens": 1,
             "cacheCreationTokens": 1, "cacheReadTokens": 1, "cost": 1.0}]}]},
        actor="victim", source="seed"))
    conn.close()

    client = TestClient(app_with_isolated_db)
    r = client.post(
        "/api/ingest/ccusage-consolidated",
        headers=_principal_header("viewer@example.com", [ROLE_VIEWER]),
        data={"email": "someone@else.com", "absorb": "claude-code:_:victim"},
        files=[("files", ("v.json", _CC_ONE, "application/json"))],
    )
    assert r.status_code == 200, r.text
    assert r.json()["attributed_to"] == "viewer@example.com"  # NOT someone@else.com
    conn = connect(server_mod.DB_PATH)
    actors = {a for (a,) in conn.execute(
        "SELECT DISTINCT actor_id FROM events WHERE vendor='claude-code'").fetchall()}
    conn.close()
    assert "claude-code:_:victim" in actors          # absorb ignored for non-admin
    assert "claude-code:_:viewer@example.com" in actors


def test_consolidated_admin_absorbs_and_replaces(app_with_isolated_db):
    """Admin: absorbs an old mislabelled actor, attributes to email, REPLACES stale in range."""
    from aeuf.adapters import claude_code
    from aeuf.core.store import connect, ensure_events_schema, insert_events
    from design_app import server as server_mod
    p_old = {"daily": [{"date": "2026-05-01", "modelBreakdowns": [
        {"modelName": "m", "inputTokens": 1, "outputTokens": 1,
         "cacheCreationTokens": 1, "cacheReadTokens": 1, "cost": 99.0}]}]}
    conn = connect(server_mod.DB_PATH)
    ensure_events_schema(conn)
    insert_events(conn, claude_code.transform(p_old, actor="alovelace", source="old"))
    insert_events(conn, claude_code.transform(p_old, actor="x@y.com", source="stale"))
    conn.close()

    client = TestClient(app_with_isolated_db)
    r = client.post(
        "/api/ingest/ccusage-consolidated",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
        data={"email": "x@y.com", "absorb": "claude-code:_:alovelace"},
        files=[("files", ("ada.json", _CC_ONE, "application/json"))],
    )
    assert r.status_code == 200, r.text
    assert r.json()["attributed_to"] == "x@y.com"
    conn = connect(server_mod.DB_PATH)
    actors = {a for (a,) in conn.execute(
        "SELECT DISTINCT actor_id FROM events WHERE vendor='claude-code'").fetchall()}
    cost = conn.execute(
        "SELECT ROUND(SUM(native_cost_usd),2) FROM events WHERE vendor='claude-code'").fetchone()[0]
    conn.close()
    assert actors == {"claude-code:_:x@y.com"}        # alovelace absorbed
    assert cost == 5.0                                 # stale $99 replaced (not 104)


def test_consolidated_rejects_group_by_project(app_with_isolated_db):
    grouped = (b'{"daily":[{"date":"2026-05-01","project":"proj-a","modelBreakdowns":'
               b'[{"modelName":"m","inputTokens":1,"outputTokens":1,'
               b'"cacheCreationTokens":1,"cacheReadTokens":1,"cost":1.0}]}]}')
    client = TestClient(app_with_isolated_db, raise_server_exceptions=False)
    r = client.post(
        "/api/ingest/ccusage-consolidated",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
        data={"email": "x@y.com"},
        files=[("files", ("g.json", grouped, "application/json"))],
    )
    assert r.status_code == 400
    assert "group-by-project" in r.json().get("detail", "")


def test_consolidated_reupload_corrects_not_accumulates(app_with_isolated_db):
    """Re-uploading replaces the range (cost = latest), never accumulates."""
    client = TestClient(app_with_isolated_db)
    hdr = _principal_header("admin@example.com", [ROLE_ADMIN])

    def upload(cost):
        body = ('{"daily":[{"date":"2026-05-01","modelBreakdowns":[{"modelName":"m",'
                '"inputTokens":1,"outputTokens":1,"cacheCreationTokens":1,'
                f'"cacheReadTokens":1,"cost":{cost}}}]}}]}}').encode()
        return client.post(
            "/api/ingest/ccusage-consolidated", headers=hdr,
            data={"email": "z@y.com"},
            files=[("files", ("z.json", body, "application/json"))],
        )

    assert upload(10.0).status_code == 200
    assert upload(3.0).status_code == 200
    from aeuf.core.store import connect
    from design_app import server as server_mod
    conn = connect(server_mod.DB_PATH)
    cost = conn.execute(
        "SELECT ROUND(SUM(native_cost_usd),2) FROM events WHERE actor_id='claude-code:_:z@y.com'"
    ).fetchone()[0]
    conn.close()
    assert cost == 3.0  # replaced, not 13.0


def test_claude_labels_list_and_delete_is_vendor_scoped(app_with_isolated_db):
    """The cleanup tool lists Claude labels and deletes one WITHOUT touching Copilot."""
    from aeuf.adapters import claude_code
    from aeuf.adapters.copilot import ingest as cp_ingest
    from aeuf.core.store import connect, ensure_events_schema, insert_events
    from design_app import server as server_mod
    cc = {"daily": [{"date": "2026-05-01", "modelBreakdowns": [
        {"modelName": "m", "inputTokens": 1, "outputTokens": 1,
         "cacheCreationTokens": 1, "cacheReadTokens": 1, "cost": 2.0}]}]}
    cp_fixture = Path(__file__).parent / "fixtures" / "copilot_minimal.csv"
    conn = connect(server_mod.DB_PATH)
    ensure_events_schema(conn)
    insert_events(conn, claude_code.transform(cc, actor="alovelace", source="cc"))
    insert_events(conn, cp_ingest(cp_fixture, source="cp"))  # copilot rows
    conn.close()

    client = TestClient(app_with_isolated_db)
    hdr = _principal_header("admin@example.com", [ROLE_ADMIN])
    labels = client.get("/api/admin/claude-labels", headers=hdr).json()["labels"]
    assert any(x["actor_id"] == "claude-code:_:alovelace" for x in labels)
    assert all(x["actor_id"].startswith("claude-code:") for x in labels)  # never copilot

    r = client.post("/api/admin/claude-labels/delete", headers=hdr,
                    json={"actor_id": "claude-code:_:alovelace"})
    assert r.status_code == 200 and r.json()["events_deleted"] >= 1
    conn = connect(server_mod.DB_PATH)
    cc_left = conn.execute("SELECT COUNT(*) FROM events WHERE vendor='claude-code'").fetchone()[0]
    cp_left = conn.execute("SELECT COUNT(*) FROM events WHERE vendor='copilot'").fetchone()[0]
    conn.close()
    assert cc_left == 0 and cp_left > 0  # claude label gone, copilot untouched


def test_claude_labels_requires_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    r = client.get("/api/admin/claude-labels", headers=_principal_header("v@x.com", [ROLE_VIEWER]))
    assert r.status_code == 403


def test_consolidated_reupload_preserves_practice_and_plan(app_with_isolated_db):
    """A self-service re-upload must NOT wipe the user's BU/practice or plan (upsert_user is
    DELETE+INSERT — the endpoint preserves prior values when the upload doesn't supply them)."""
    from aeuf.core.identity import ensure_identity_schema, upsert_user
    from aeuf.core.store import connect, ensure_events_schema
    from design_app import server as server_mod
    conn = connect(server_mod.DB_PATH)
    ensure_events_schema(conn)
    ensure_identity_schema(conn)
    upsert_user(conn, user_key="viewer@example.com", display_name="Vee", vendor="claude-code",
                actor_id="claude-code:_:viewer@example.com", plan_type="max20",
                practice="ops", email="viewer@example.com")
    conn.close()

    client = TestClient(app_with_isolated_db)
    r = client.post(
        "/api/ingest/ccusage-consolidated",
        headers=_principal_header("viewer@example.com", [ROLE_VIEWER]),
        files=[("files", ("v.json", _CC_ONE, "application/json"))],
    )
    assert r.status_code == 200, r.text
    conn = connect(server_mod.DB_PATH)
    row = conn.execute(
        "SELECT practice, plan_type FROM users WHERE user_key='viewer@example.com' AND vendor='claude-code'"
    ).fetchone()
    conn.close()
    assert row == ("ops", "max20")  # both preserved, not wiped


def test_consolidated_inherits_bu_from_sso_email(app_with_isolated_db):
    """A brand-new Claude key inherits the person's BU + name from an existing same-email
    user_key (e.g. their Copilot identity), so their Claude spend lands in the right business
    unit without anyone re-setting it. (Attribution keys off the SSO email.)"""
    from aeuf.core.identity import ensure_identity_schema, upsert_user
    from aeuf.core.store import connect, ensure_events_schema
    from design_app import server as server_mod
    conn = connect(server_mod.DB_PATH)
    ensure_events_schema(conn)
    ensure_identity_schema(conn)
    upsert_user(conn, user_key="copilot:_:vv", display_name="Ada", vendor="copilot",
                actor_id="copilot:_:vv", plan_type="enterprise", practice="cto", email="vv@x.com")
    conn.close()

    client = TestClient(app_with_isolated_db)
    r = client.post(
        "/api/ingest/ccusage-consolidated",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
        data={"email": "vv@x.com"},
        files=[("files", ("v.json", _CC_ONE, "application/json"))],
    )
    assert r.status_code == 200, r.text
    conn = connect(server_mod.DB_PATH)
    row = conn.execute(
        "SELECT practice, display_name FROM users WHERE user_key='vv@x.com' AND vendor='claude-code'"
    ).fetchone()
    conn.close()
    assert row[0] == "cto"  # BU inherited from the Copilot key via SSO email — not left NULL


def test_default_period_is_last30_window(app_with_isolated_db):
    """No period param → the boot defaults to a rolling 30-day window anchored on the latest
    day WITH data (not 'previous full month'), and exposes default=last30 so the client never
    redirects. Data outside the window (older months) is excluded."""
    from aeuf.adapters import claude_code
    from aeuf.core.identity import ensure_identity_schema, upsert_user
    from aeuf.core.store import connect, ensure_events_schema, insert_events
    from design_app import server as server_mod
    conn = connect(server_mod.DB_PATH)
    ensure_events_schema(conn)
    ensure_identity_schema(conn)
    for d, c in [("2026-04-10", 50.0), ("2026-05-10", 70.0), ("2026-06-06", 40.0)]:
        pl = {"daily": [{"date": d, "modelBreakdowns": [
            {"modelName": "m", "inputTokens": 1, "outputTokens": 1,
             "cacheCreationTokens": 1, "cacheReadTokens": 1, "cost": c}]}]}
        insert_events(conn, claude_code.transform(pl, actor="vv", source="s"))
    upsert_user(conn, user_key="claude-code:_:vv", display_name="VV", vendor="claude-code",
                actor_id="claude-code:_:vv", plan_type="max", practice=None, email="vv@x.com")
    conn.close()

    boot = server_mod.build_bootstrap_data(period=None)
    assert boot["period"]["current"] == "last30"   # default is the rolling window, not a month
    assert boot["period"]["default"] == "last30"
    # The window actually filters: last30 (anchored Jun 6 → May 8..Jun 6) excludes the Apr 10
    # event, so its cost total is less than the all-time total.
    last30_cost = float(boot["totals"]["native_usd"])
    all_cost = float(server_mod.build_bootstrap_data(period="all")["totals"]["native_usd"])
    assert round(all_cost, 2) == 160.0      # 50 + 70 + 40, full window
    assert round(last30_cost, 2) == 110.0   # 70 + 40 — April 10 dropped out of the rolling window
    # explicit month + all are preserved end-to-end (plumbing intact)
    assert server_mod.build_bootstrap_data(period="2026-05")["period"]["current"] == "2026-05"


# ── forecast_baseline — anchors on the last COMPLETE calendar month ──────────
def _seed_fc_event(conn, *, date_, actor, vendor, cost, model="gpt-4o", qty=0.0,
                   unit="requests", inp=0, out=0, cr=0, cc=0):
    # Unique row hash from the row's identity so dedup doesn't drop distinct seeds.
    rh = f"h{date_}-{actor}-{vendor}-{model}-{cost}"
    conn.execute(
        "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [date_, actor, "org", None, None, vendor, "prod", "agent", model, "sku",
         qty, unit, inp, out, cr, cc, cost, cost, None, False, "test", rh],
    )


def test_forecast_baseline_anchors_on_last_complete_month(app_with_isolated_db, monkeypatch):
    """The forecaster baseline must use the last COMPLETE month (May here), skip the
    in-flight current month (June), carry the reconciled bill, per-user spend, and observed mix."""
    from datetime import date

    from aeuf.core.store import connect
    from design_app import server as server_mod

    monkeypatch.setenv("AEUF_LICENSES_PATH", "data/licenses.yaml")
    from aeuf.core.identity import upsert_user
    conn = connect(server_mod.DB_PATH)
    try:
        upsert_user(conn, user_key="alice", display_name="Alice", vendor="copilot",
                    actor_id="alice", plan_type="enterprise", practice="cto")
        upsert_user(conn, user_key="bob", display_name="Bob", vendor="claude-code",
                    actor_id="bob", plan_type="max20", practice="cto")
        # May (complete): Copilot well under pool + Claude all-Opus.
        _seed_fc_event(conn, date_=date(2026, 5, 10), actor="alice", vendor="copilot",
                    cost=300.0, qty=30000.0, unit="requests")
        _seed_fc_event(conn, date_=date(2026, 5, 12), actor="bob", vendor="claude-code",
                    cost=500.0, model="claude-opus-4", out=1000, cr=900000, inp=1000)
        # June (in-flight current month) — must be ignored for the anchor.
        _seed_fc_event(conn, date_=date(2026, 6, 3), actor="alice", vendor="copilot",
                    cost=40.0, qty=4000.0, unit="ai-credits")
    finally:
        conn.close()

    boot = server_mod.build_bootstrap_data(period=None, today=date(2026, 6, 7))
    fb = boot["forecast_baseline"]
    assert fb is not None
    assert fb["period"] == "2026-05"                      # skipped in-flight June
    # Reconciled bill present, per vendor.
    vendors = fb["billing"]["vendors"]
    assert "copilot" in vendors and "claude-code" in vendors
    # Copilot under pool → no overage; seat fee is fixed (not usage-scaled).
    assert vendors["copilot"]["overage_cost_usd"] == 0
    assert vendors["copilot"]["licence_fee_usd"] > 0
    # Claude = all-token (bill == inference).
    assert vendors["claude-code"]["usage_total_usd"] == pytest.approx(500.0, rel=0.05)
    # Per-user rows for ULB; observed mix for optimisations (Opus-heavy here).
    assert any(u["claude"] > 0 for u in fb["users"])
    assert fb["claude_mix"]["opus_share"] > 0.9


def test_aeuf_loggers_emit_info_to_stdout():
    """Regression guard: aeuf.* loggers must be enabled at INFO with a stdout StreamHandler so
    the nightly Copilot sync's progress (scheduler started / catch-up / synced N rows) shows in
    `az containerapp logs`. Before the fix the logger inherited root's WARNING and routine
    nightly success was invisible — only a crash (via the done-callback ERROR) surfaced."""
    import logging

    import design_app.server  # noqa: F401 — import installs the logging config
    aeuf = logging.getLogger("aeuf")
    assert aeuf.isEnabledFor(logging.INFO)
    assert any(isinstance(h, logging.StreamHandler) for h in aeuf.handlers)
    assert logging.getLogger("aeuf.server").isEnabledFor(logging.INFO)


# ── Business-unit (practice) create / edit / delete CRUD ────────────────────
def _assign_user_to_practice(app, slug, user_key="u_guard"):
    """Insert a users row referencing the given practice slug (for delete-guard)."""
    from design_app import server as server_mod
    conn = server_mod._get_rw_conn()
    try:
        conn.execute(
            "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice, email) "
            "VALUES (?, ?, 'copilot', ?, 'enterprise', ?, NULL)",
            [user_key, user_key.upper(), f"copilot:_:{user_key}", slug],
        )
    finally:
        conn.close()


def test_practices_create_appears_in_list(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])

    # Fresh DB → empty catalogue (seed env points at a missing file).
    assert client.get("/api/admin/practices", headers=admin).json()["practices"] == []

    r = client.post("/api/admin/practices", headers=admin,
                    json={"slug": "data-and-ai", "display_name": "Data & AI", "colour": "#6366f1"})
    assert r.status_code == 200
    assert r.json() == {"created": "data-and-ai"}

    rows = client.get("/api/admin/practices", headers=admin).json()["practices"]
    assert len(rows) == 1
    assert rows[0]["slug"] == "data-and-ai"
    assert rows[0]["display_name"] == "Data & AI"
    assert rows[0]["colour"] == "#6366f1"
    assert rows[0]["managers"] == []


def test_practices_create_rejects_bad_slug(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    # Upper-case + spaces + leading hyphen are all invalid.
    for bad in ("Data AI", "-leading-hyphen", "has space", "WAYTOOLONG" * 6):
        r = client.post("/api/admin/practices", headers=admin,
                        json={"slug": bad, "display_name": "X"})
        assert r.status_code == 400, bad
    # And nothing got created.
    assert client.get("/api/admin/practices", headers=admin).json()["practices"] == []


def test_practices_create_rejects_duplicate(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    client.post("/api/admin/practices", headers=admin,
                json={"slug": "ops", "display_name": "Ops"})
    r = client.post("/api/admin/practices", headers=admin,
                    json={"slug": "ops", "display_name": "Ops Again"})
    assert r.status_code == 409


def test_practices_edit_display_name_and_colour(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    client.post("/api/admin/practices", headers=admin,
                json={"slug": "ops", "display_name": "Ops", "colour": "#111111"})

    r = client.patch("/api/admin/practices/ops", headers=admin,
                     json={"display_name": "Operations", "colour": "#22aa44"})
    assert r.status_code == 200
    body = r.json()
    assert body["display_name"] == "Operations"
    assert body["colour"] == "#22aa44"
    # Persisted: a fresh list reflects the edit; slug is unchanged.
    rows = client.get("/api/admin/practices", headers=admin).json()["practices"]
    assert rows[0]["slug"] == "ops"
    assert rows[0]["display_name"] == "Operations"
    assert rows[0]["colour"] == "#22aa44"


def test_practices_edit_404_when_missing(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    r = client.patch("/api/admin/practices/nope", headers=admin,
                     json={"display_name": "X"})
    assert r.status_code == 404


def test_practices_delete_empty_bu(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    client.post("/api/admin/practices", headers=admin,
                json={"slug": "ops", "display_name": "Ops"})
    r = client.delete("/api/admin/practices/ops", headers=admin)
    assert r.status_code == 200
    assert r.json() == {"deleted": "ops"}
    assert client.get("/api/admin/practices", headers=admin).json()["practices"] == []


def test_practices_delete_guard_blocks_when_user_assigned(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    admin = _principal_header("ada.lovelace@example.com", [ROLE_ADMIN])
    client.post("/api/admin/practices", headers=admin,
                json={"slug": "ops", "display_name": "Ops"})
    _assign_user_to_practice(app_with_isolated_db, "ops")

    r = client.delete("/api/admin/practices/ops", headers=admin)
    assert r.status_code == 409
    body = r.json()
    assert body["error"] == "in_use"
    assert body["users"] == 1
    assert "reassign" in body["message"].lower()
    # Guard held: the BU is still present.
    rows = client.get("/api/admin/practices", headers=admin).json()["practices"]
    assert any(p["slug"] == "ops" for p in rows)


def test_practices_crud_requires_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    viewer = _principal_header("viewer@x.com", [ROLE_VIEWER])
    assert client.post("/api/admin/practices", headers=viewer,
                       json={"slug": "ops", "display_name": "Ops"}).status_code == 403
    assert client.patch("/api/admin/practices/ops", headers=viewer,
                        json={"display_name": "X"}).status_code == 403
    assert client.delete("/api/admin/practices/ops", headers=viewer).status_code == 403


# ── billing_sync_log visibility ─────────────────────────────────────────────
# The Copilot billing ingest recorded per-day status + error since day one, but
# nothing surfaced it, so a failed or partial night was invisible — and
# gap detection is a set difference over the trailing window, so a failed day is
# retried until it lands or exhausts its attempt budget. These pin the read path that makes the hole visible.
def _seed_billing_log(rows: list[tuple]) -> None:
    from aeuf.core.github_billing import ensure_billing_sync_log
    from aeuf.core.store import connect
    from design_app import server as server_mod

    conn = connect(server_mod.DB_PATH)
    try:
        ensure_billing_sync_log(conn)
        for r in rows:
            conn.execute(
                "INSERT INTO billing_sync_log VALUES (?, 'ai_credit_day', ?, ?, ?, ?, ?, ?, ?)", r
            )
    finally:
        conn.close()


def test_billing_sync_log_requires_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    resp = client.get(
        "/api/admin/sync/copilot-billing/log",
        headers=_principal_header("viewer@example.com", [ROLE_VIEWER]),
    )
    assert resp.status_code == 403, f"viewer should be 403, got {resp.status_code}"


def test_billing_sync_log_survives_absent_table(app_with_isolated_db):
    """A DB that never synced has no billing_sync_log table. The endpoint reads
    through a read-only connection, so it cannot CREATE IF NOT EXISTS its way out.
    Every day must read `out-of-range`, NOT `missing`: nothing was ever expected, and
    a wall of red on a fresh deploy is the fastest way to train an operator to ignore
    this view."""
    client = TestClient(app_with_isolated_db)
    resp = client.get(
        "/api/admin/sync/copilot-billing/log?days=5",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["runs"] == []
    assert [c["status"] for c in body["coverage"]] == ["out-of-range"] * 5
    assert body["summary"]["needs_attention"] == 0


def test_billing_sync_log_coverage_takes_best_status_per_day(app_with_isolated_db):
    """A day synced twice (failed nightly, then a manual re-run) is as good as its
    best attempt — otherwise a repaired day would still read as broken."""
    from datetime import UTC, datetime, timedelta

    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    d1 = yesterday.isoformat()                              # error then success
    d2 = (yesterday - timedelta(days=1)).isoformat()        # partial only
    d3 = (yesterday - timedelta(days=2)).isoformat()        # due, never attempted
    d4 = (yesterday - timedelta(days=3)).isoformat()        # oldest row: sets the range floor
    base = datetime(2026, 7, 22, 17, 0, 0)
    _seed_billing_log([
        (base, "ent", d4, 44, 85, 85, "success", None),
        (base, "ent", d1, 0, 0, 0, "error", "GitHub HTTP 502"),
        (base + timedelta(hours=1), "ent", d1, 44, 85, 85, "success", None),
        (base, "ent", d2, 40, 70, 70, "partial", "4 per-user errors; first: bob: HTTP 403"),
    ])
    client = TestClient(app_with_isolated_db)
    resp = client.get(
        "/api/admin/sync/copilot-billing/log?days=4",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    by_day = {c["day"]: c["status"] for c in body["coverage"]}
    assert by_day[d1] == "success", "a repaired day must not read as failed"
    assert by_day[d2] == "partial", "partial must stay visible — its spend is under-reported"
    assert by_day[d3] == "missing", "a due day with no row at all is a real gap"
    counts = body["summary"]["by_status"]
    assert counts["partial"] == 1 and counts["missing"] == 1
    assert body["summary"]["needs_attention"] == 2
    # The error text is the whole point: it is the only record of WHY a day failed.
    assert "403" in next(c["error"] for c in body["coverage"] if c["day"] == d2)
    assert len(body["runs"]) == 4


def test_billing_sync_log_limit_is_clamped(app_with_isolated_db):
    """Mirrors the identity sync-log clamp: ?limit=999999 must not render the
    entire audit log, and ?days must not build an unbounded coverage array."""
    client = TestClient(app_with_isolated_db)
    resp = client.get(
        "/api/admin/sync/copilot-billing/log?limit=999999&days=99999",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
    )
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["coverage"]) == 365


def test_billing_sync_log_zero_row_success_is_empty_not_green(app_with_isolated_db):
    """A run that raised nothing but wrote no rows is logged `success`
    (github_billing.py:248-262). Rendering that green would hide the exact outage
    this view exists to catch: a token that silently loses enterprise scope gets
    empty arrays back, not a 403."""
    from datetime import UTC, datetime, timedelta

    day = (datetime.now(UTC).date() - timedelta(days=2)).isoformat()
    _seed_billing_log([(datetime(2026, 7, 22, 17, 0, 0), "ent", day, 0, 0, 0, "success", None)])
    client = TestClient(app_with_isolated_db)
    body = client.get(
        "/api/admin/sync/copilot-billing/log?days=3",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
    ).json()
    assert next(c["status"] for c in body["coverage"] if c["day"] == day) == "empty"
    assert body["summary"]["needs_attention"] >= 1
    assert body["runs"][0]["status"] == "empty", "the runs table must agree with the strip"


def test_billing_sync_log_unknown_status_is_labelled_not_blank(app_with_isolated_db):
    """An unrecognised status must not fall through as a raw string: it lands in a CSS
    class with no matching rule and renders as an invisible cell, which reads as
    'nothing here' rather than 'I do not understand this'."""
    from datetime import UTC, datetime, timedelta

    day = (datetime.now(UTC).date() - timedelta(days=2)).isoformat()
    _seed_billing_log([(datetime(2026, 7, 22, 17, 0, 0), "ent", day, 1, 1, 1, "running", None)])
    client = TestClient(app_with_isolated_db)
    body = client.get(
        "/api/admin/sync/copilot-billing/log?days=3",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
    ).json()
    assert next(c["status"] for c in body["coverage"] if c["day"] == day) == "unknown"


def test_billing_sync_log_orders_same_timestamp_rows_by_day(app_with_isolated_db):
    """A range backfill writes many rows within the same second. Without the period
    tiebreak the runs table lists them in arbitrary order, which is how the first
    browser smoke of this view showed 29 Jul above 5 Jul."""
    from datetime import datetime

    same = datetime(2026, 7, 22, 17, 0, 0)
    _seed_billing_log([
        (same, "ent", "2026-07-05", 44, 85, 85, "success", None),
        (same, "ent", "2026-07-29", 44, 85, 85, "success", None),
        (same, "ent", "2026-07-14", 44, 85, 85, "success", None),
    ])
    client = TestClient(app_with_isolated_db)
    body = client.get(
        "/api/admin/sync/copilot-billing/log",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
    ).json()
    assert [r["day"] for r in body["runs"]] == ["2026-07-29", "2026-07-14", "2026-07-05"]


# ── Range backfill ──────────────────────────────────────────────────────────
# The nightly catch-up cannot close a hole below its high-water mark, so a sweep is
# the only repair path. These pin the guards, not the GitHub calls.
def test_backfill_range_requires_admin(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    resp = client.post(
        "/api/admin/sync/copilot-billing/range",
        headers=_principal_header("viewer@example.com", [ROLE_VIEWER]),
        json={"start": "2026-07-01", "end": "2026-07-05"},
    )
    assert resp.status_code == 403


def test_backfill_range_rejects_bad_input(app_with_isolated_db, monkeypatch):
    monkeypatch.setenv("AEUF_GITHUB_ENTERPRISE_SLUG", "acme")
    monkeypatch.setenv("AEUF_GITHUB_ADMIN_TOKEN", "t0ken")
    from design_app import server as server_mod

    client = TestClient(app_with_isolated_db)
    admin = _principal_header("admin@example.com", [ROLE_ADMIN])

    def post(body):
        # The endpoint is rate-limited to 2/minute, which trips partway through
        # this table of cases; reset between calls so we assert validation, not
        # the limiter (that has its own test).
        server_mod.limiter.reset()
        return client.post("/api/admin/sync/copilot-billing/range", headers=admin, json=body)

    assert post({"start": "not-a-date", "end": "2026-07-05"}).status_code == 400
    assert post({"start": "2026-07-05", "end": "2026-07-01"}).status_code == 400
    # An unbounded sweep would hammer GitHub for hours; the cap is the guard.
    too_long = post({"start": "2020-01-01", "end": "2026-07-01"})
    assert too_long.status_code == 400
    assert "max" in too_long.json()["error"]


def test_backfill_range_refuses_concurrent_runs(app_with_isolated_db, monkeypatch):
    """Two sweeps at once would double-fetch and interleave writes. The guard is a
    flag set before the first await, which on one event loop is atomic."""
    from design_app import server as server_mod

    monkeypatch.setenv("AEUF_GITHUB_ENTERPRISE_SLUG", "acme")
    monkeypatch.setenv("AEUF_GITHUB_ADMIN_TOKEN", "t0ken")
    monkeypatch.setitem(server_mod._backfill, "running", True)
    client = TestClient(app_with_isolated_db)
    resp = client.post(
        "/api/admin/sync/copilot-billing/range",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
        json={"start": "2026-07-01", "end": "2026-07-05"},
    )
    assert resp.status_code == 409
    assert "already running" in resp.json()["error"]


def test_backfill_skips_only_real_successes(app_with_isolated_db):
    """`partial` and zero-row `success` must NOT be skipped: both look done and are
    under-reported, and skipping them leaves exactly the hole the sweep is for."""
    from datetime import date, datetime

    from aeuf.core.store import connect
    from design_app import server as server_mod

    base = datetime(2026, 7, 22, 17, 0, 0)
    _seed_billing_log([
        (base, "ent", "2026-07-01", 44, 85, 85, "success", None),   # genuinely done
        (base, "ent", "2026-07-02", 40, 70, 70, "partial", "4 errors"),
        (base, "ent", "2026-07-03", 0, 0, 0, "success", None),      # ran, no rows
        (base, "ent", "2026-07-04", 0, 0, 0, "error", "HTTP 502"),
    ])
    conn = connect(server_mod.DB_PATH)
    try:
        good = server_mod._billing_days_already_good(conn, date(2026, 7, 1), date(2026, 7, 5))
    finally:
        conn.close()
    assert good == {"2026-07-01"}


def test_backfill_status_endpoint_is_admin_only(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    assert client.get(
        "/api/admin/sync/copilot-billing/range",
        headers=_principal_header("viewer@example.com", [ROLE_VIEWER]),
    ).status_code == 403
    assert client.get(
        "/api/admin/sync/copilot-billing/range",
        headers=_principal_header("admin@example.com", [ROLE_ADMIN]),
    ).status_code == 200


# ── Real per-user daily series (replaces the synthetic chart) ───────────────
def test_user_daily_series_is_dense_and_real(app_with_isolated_db):
    """The series must cover every day in the window, zero-filled. A sparse series
    would let the stacked area chart interpolate across an ingest gap, which is how
    the Jul 2026 outage stayed invisible on the users page for 11 days."""
    from datetime import UTC, date, datetime, timedelta

    from design_app import server as server_mod

    today = datetime.now(UTC).date()
    conn = server_mod._get_rw_conn()
    try:
        _insert_event(conn, (today - timedelta(days=3)).isoformat(), "copilot")
        _insert_event(conn, (today - timedelta(days=3)).isoformat(), "claude-code")
    finally:
        conn.close()
    boot = server_mod.build_bootstrap_data(include_user_daily=True)
    users, win = boot["users"], boot["daily_window"]
    assert users, "fixture must materialise a user or this test guards nothing"
    daily = users[0]["daily"]
    # Dense across the WHOLE declared window: every day present exactly once, so the
    # area chart cannot interpolate over a gap.
    assert len(daily) == win["days"], "window must be dense, not just days with events"
    expected = {
        (date.fromisoformat(win["start"]) + timedelta(days=i)).isoformat()
        for i in range(win["days"])
    }
    assert {d["date"] for d in daily} == expected
    assert all(set(d) == {"date", "copilot", "cc"} for d in daily)
    # Real spend lands on the real day, and only there.
    spent = [d for d in daily if d["copilot"] or d["cc"]]
    assert [d["date"] for d in spent] == [(today - timedelta(days=3)).isoformat()]
    # Both vendors are bucketed separately: `claude-code` must not fall into copilot.
    assert spent[0]["cc"] > 0 and spent[0]["copilot"] > 0
    # No randomness: the same call twice must produce identical numbers.
    assert server_mod.build_bootstrap_data(
        include_user_daily=True)["users"][0]["daily"] == daily


def test_user_daily_series_is_redacted_for_out_of_scope_viewers(app_with_isolated_db):
    """Drive the PRODUCTION call site, not the helper. The previous version of this
    test passed drop_fields itself, so deleting "daily" from build_bootstrap_data
    would have left it green while the per-individual series leaked."""
    from datetime import UTC, datetime, timedelta

    from design_app import server as server_mod

    today = datetime.now(UTC).date()
    conn = server_mod._get_rw_conn()
    try:
        _insert_event(conn, (today - timedelta(days=3)).isoformat(), "copilot")
    finally:
        conn.close()

    outsider = server_mod.AeufUser(
        email="nobody@example.com", name="Nobody", oid=None, roles={ROLE_VIEWER},
    )
    scoped = server_mod.build_bootstrap_data(viewer=outsider, include_user_daily=True)
    assert scoped["users"], "redaction must preserve array length"
    assert not [u for u in scoped["users"] if "daily" in u], \
        "per-individual daily series leaked to an out-of-scope viewer"
    # The numeric aggregates the client derives its rollups from must survive.
    assert "spend_total" in scoped["users"][0]

    # An admin still gets it, or the chart is empty for everyone.
    admin = server_mod.AeufUser(
        email="admin@example.com", name="Admin", oid=None, roles={ROLE_ADMIN},
    )
    full = server_mod.build_bootstrap_data(viewer=admin, include_user_daily=True)
    assert full["users"][0]["daily"], "admin must still receive the series"


def test_user_daily_series_absent_on_pages_that_do_not_chart_it(app_with_isolated_db):
    """~3 KB per user goes into EVERY page's bootstrap payload via _render_page, so the
    series must be built only for the page that renders it."""
    from datetime import UTC, datetime, timedelta

    from design_app import server as server_mod

    today = datetime.now(UTC).date()
    conn = server_mod._get_rw_conn()
    try:
        _insert_event(conn, (today - timedelta(days=3)).isoformat(), "copilot")
    finally:
        conn.close()
    default = server_mod.build_bootstrap_data()
    assert default["users"], "fixture must materialise a user"
    assert "daily" not in default["users"][0], "daily must be opt-in per page"
    assert default["daily_window"] is None
    opted_in = server_mod.build_bootstrap_data(include_user_daily=True)
    assert opted_in["users"][0]["daily"]
    # Default view is the rolling last30 window, so the chart matches the page.
    assert opted_in["daily_window"]["days"] == 30


def test_backfill_loop_skips_good_days_and_always_clears_running(app_with_isolated_db, monkeypatch):
    """The sweep must (a) skip days already truly ingested, (b) still run partial and
    zero-row days, and (c) clear `running` even when a day blows up, or the endpoint
    is wedged at 409 until the process restarts."""
    import asyncio
    from datetime import date, datetime

    from design_app import server as server_mod

    base = datetime(2026, 7, 22, 17, 0, 0)
    _seed_billing_log([
        (base, "ent", "2026-07-01", 44, 85, 85, "success", None),        # skip
        (base, "ent", "2026-07-02", 40, 70, 70, "partial", "4 errors"),  # re-run
        (base, "ent", "2026-07-03", 0, 0, 0, "success", None),           # re-run (empty)
    ])
    monkeypatch.setattr(server_mod, "_BACKFILL_DAY_PACE_S", 0)
    ran: list[str] = []

    def fake_day(*, token, enterprise, day, pace_seconds=0.0, sync_licence_count=False,
                 skip_normalise=False):
        # The sweep MUST defer normalisation: doing it per day rewrites the whole
        # events table once per day for no benefit.
        assert skip_normalise is True, "sweep must not normalise per day"
        ran.append(day.isoformat())
        if day == date(2026, 7, 4):
            raise RuntimeError("boom")
        return {"status": "success", "users": 44, "new_rows": 85, "error": None}

    normalised: list[int] = []
    monkeypatch.setattr(server_mod, "_run_copilot_billing_sync", fake_day)
    monkeypatch.setattr(server_mod, "_normalise_after_backfill",
                        lambda: normalised.append(1))
    server_mod._backfill.update(running=True, total=0, done=0, skipped=0, results=[], error=None)
    asyncio.run(server_mod._run_backfill_range(
        token="t", enterprise="ent",
        start=date(2026, 7, 1), end=date(2026, 7, 4), force=False,
    ))

    assert "2026-07-01" not in ran, "a genuinely ingested day should not be re-fetched"
    assert ran == ["2026-07-02", "2026-07-03", "2026-07-04"]
    assert server_mod._backfill["skipped"] == 1
    assert server_mod._backfill["running"] is False, "a crash must not wedge the flag"
    assert "boom" in (server_mod._backfill["error"] or "")
    # The crash aborted the sweep before the final pass; nothing half-normalised.
    assert normalised == []


def test_backfill_loop_force_reruns_everything(app_with_isolated_db, monkeypatch):
    import asyncio
    from datetime import date, datetime

    from design_app import server as server_mod

    _seed_billing_log([
        (datetime(2026, 7, 22, 17, 0, 0), "ent", "2026-07-01", 44, 85, 85, "success", None),
    ])
    monkeypatch.setattr(server_mod, "_BACKFILL_DAY_PACE_S", 0)
    ran: list[str] = []
    normalised: list[int] = []
    monkeypatch.setattr(server_mod, "_run_copilot_billing_sync",
                        lambda *, token, enterprise, day, pace_seconds=0.0,
                        sync_licence_count=False, skip_normalise=False: (
                            ran.append(day.isoformat()),
                            {"status": "success", "users": 1, "new_rows": 7, "error": None})[1])
    monkeypatch.setattr(server_mod, "_normalise_after_backfill",
                        lambda: normalised.append(1))
    server_mod._backfill.update(running=True, total=0, done=0, skipped=0, results=[], error=None)
    asyncio.run(server_mod._run_backfill_range(
        token="t", enterprise="ent",
        start=date(2026, 7, 1), end=date(2026, 7, 2), force=True,
    ))
    assert ran == ["2026-07-01", "2026-07-02"]
    assert server_mod._backfill["skipped"] == 0
    assert server_mod._backfill["done"] == 2
    # Exactly one normalise pass for the whole sweep, not one per day.
    assert normalised == [1]


# ── Gap-aware nightly catch-up ──────────────────────────────────────────────
def test_catch_up_repairs_holes_below_a_later_success(app_with_isolated_db, monkeypatch):
    """The core regression: a day that failed keeps getting retried even when a LATER
    day succeeded. The old high-water-mark walk could not reach it."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from design_app import server as server_mod

    last_expected = server_mod.last_expected_day(datetime.now(UTC), 17)
    hole = last_expected - timedelta(days=3)
    newer = last_expected - timedelta(days=1)
    base = datetime(2026, 7, 22, 17, 0, 0)
    _seed_billing_log([
        (base, "ent", hole.isoformat(), 0, 0, 0, "error", "GitHub HTTP 502"),
        (base, "ent", newer.isoformat(), 44, 85, 85, "success", None),
    ])

    ran: list[str] = []
    def _stub(day, skip_normalise=False, pace_seconds=0.0):
        assert skip_normalise is True, "sweep must defer normalise to a single pass"
        assert pace_seconds > 0, "sweep must pace calls; bursts trip the rate limit"
        ran.append(day.isoformat())
        return {"status": "success", "new_rows": 5}

    monkeypatch.setattr(server_mod, "_nightly_sync_one", _stub)
    monkeypatch.setattr(server_mod, "_BACKFILL_DAY_PACE_S", 0)
    monkeypatch.setattr(server_mod, "_normalise_after_backfill", lambda: None)
    asyncio.run(server_mod._catch_up_gaps("test"))

    assert hole.isoformat() in ran, "a hole below a later success must be repaired"
    assert newer.isoformat() not in ran, "an already-ingested day must not be re-fetched"


def test_catch_up_retries_partial_and_empty_days(app_with_isolated_db, monkeypatch):
    """`partial` and zero-row `success` both look done and under-report spend, so the
    sweep must treat them as gaps."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from design_app import server as server_mod

    last_expected = server_mod.last_expected_day(datetime.now(UTC), 17)
    part = last_expected - timedelta(days=2)
    empty = last_expected - timedelta(days=1)
    base = datetime(2026, 7, 22, 17, 0, 0)
    _seed_billing_log([
        (base, "ent", part.isoformat(), 40, 70, 70, "partial", "4 per-user errors"),
        (base, "ent", empty.isoformat(), 0, 0, 0, "success", None),
    ])
    ran: list[str] = []
    monkeypatch.setattr(server_mod, "_nightly_sync_one",
                        lambda day, skip_normalise=False, pace_seconds=0.0: (
                            ran.append(day.isoformat()),
                            {"status": "success", "new_rows": 1})[1])
    monkeypatch.setattr(server_mod, "_BACKFILL_DAY_PACE_S", 0)
    monkeypatch.setattr(server_mod, "_normalise_after_backfill", lambda: None)
    asyncio.run(server_mod._catch_up_gaps("test"))
    assert part.isoformat() in ran and empty.isoformat() in ran


def test_catch_up_abandons_a_day_after_repeated_failures(app_with_isolated_db, monkeypatch):
    """A day failing for a permanent reason must not re-fetch every seat every night
    forever. It stays visible on the coverage board for a manual, forced backfill."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from design_app import server as server_mod

    last_expected = server_mod.last_expected_day(datetime.now(UTC), 17)
    doomed = last_expected - timedelta(days=2)
    base = datetime(2026, 7, 22, 17, 0, 0)
    _seed_billing_log([
        (base + timedelta(days=i), "ent", doomed.isoformat(), 0, 0, 0, "error", "HTTP 403")
        for i in range(server_mod._CATCHUP_MAX_ATTEMPTS)
    ])
    ran: list[str] = []
    monkeypatch.setattr(server_mod, "_nightly_sync_one",
                        lambda day, skip_normalise=False, pace_seconds=0.0: (
                            ran.append(day.isoformat()),
                            {"status": "error", "new_rows": 0})[1])
    monkeypatch.setattr(server_mod, "_BACKFILL_DAY_PACE_S", 0)
    monkeypatch.setattr(server_mod, "_normalise_after_backfill", lambda: None)
    asyncio.run(server_mod._catch_up_gaps("test"))
    assert doomed.isoformat() not in ran, "attempt budget must be respected"


def test_catch_up_defers_to_a_running_manual_backfill(app_with_isolated_db, monkeypatch):
    """Both write the same DuckDB and fetch the same days. Overlapping them would
    double-fetch and interleave writes."""
    import asyncio

    from design_app import server as server_mod

    ran: list[str] = []
    monkeypatch.setattr(server_mod, "_nightly_sync_one",
                        lambda day, skip_normalise=False, pace_seconds=0.0: (
                            ran.append(day.isoformat()), {})[1])
    monkeypatch.setitem(server_mod._backfill, "running", True)
    asyncio.run(server_mod._catch_up_gaps("test"))
    assert ran == []


def test_catch_up_normalises_once_for_the_whole_sweep(app_with_isolated_db, monkeypatch):
    """normalise rewrites the whole events table; per day it would run N times."""
    import asyncio

    from design_app import server as server_mod

    passes: list[int] = []
    monkeypatch.setattr(server_mod, "_nightly_sync_one",
                        lambda day, skip_normalise=False, pace_seconds=0.0: {
                            "status": "success", "new_rows": 3})
    monkeypatch.setattr(server_mod, "_BACKFILL_DAY_PACE_S", 0)
    monkeypatch.setattr(server_mod, "_normalise_after_backfill",
                        lambda: passes.append(1))
    asyncio.run(server_mod._catch_up_gaps("test"))
    assert passes == [1], "exactly one normalise pass for a multi-day sweep"


def test_catch_up_budget_counts_attempt_days_not_raw_attempts(app_with_isolated_db, monkeypatch):
    """Several restarts inside one deploy window each trigger a startup sweep. Counting
    raw rows would burn the whole budget for a transient failure in minutes, so the
    budget counts distinct calendar days on which an attempt was made."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from design_app import server as server_mod

    last_expected = server_mod.last_expected_day(datetime.now(UTC), 17)
    day = last_expected - timedelta(days=2)
    same_day = datetime(2026, 7, 22, 9, 0, 0)
    # Well past the raw-attempt cap, but all on ONE calendar day.
    _seed_billing_log([
        (same_day + timedelta(minutes=7 * i), "ent", day.isoformat(), 0, 0, 0,
         "error", "HTTP 502")
        for i in range(server_mod._CATCHUP_MAX_ATTEMPTS + 4)
    ])
    ran: list[str] = []
    monkeypatch.setattr(server_mod, "_BACKFILL_DAY_PACE_S", 0)
    monkeypatch.setattr(server_mod, "_nightly_sync_one",
                        lambda d, skip_normalise=False, pace_seconds=0.0: (
                            ran.append(d.isoformat()),
                            {"status": "success", "new_rows": 2})[1])
    monkeypatch.setattr(server_mod, "_normalise_after_backfill", lambda: None)
    asyncio.run(server_mod._catch_up_gaps("test"))
    assert day.isoformat() in ran, "one bad day of restarts must not abandon the day"


def test_catch_up_claims_the_shared_busy_flag(app_with_isolated_db, monkeypatch):
    """The exclusion must be symmetric. The manual backfill endpoint checks this same
    flag, so a sweep in flight has to set it or a POST can start on top of it."""
    import asyncio

    from design_app import server as server_mod

    seen: list[bool] = []
    monkeypatch.setattr(server_mod, "_BACKFILL_DAY_PACE_S", 0)
    monkeypatch.setattr(server_mod, "_normalise_after_backfill", lambda: None)
    monkeypatch.setattr(server_mod, "_nightly_sync_one",
                        lambda d, skip_normalise=False, pace_seconds=0.0: (
                            seen.append(server_mod._backfill["running"]),
                            {"status": "success", "new_rows": 1})[1])
    server_mod._backfill["running"] = False
    asyncio.run(server_mod._catch_up_gaps("test"))
    assert seen and all(seen), "the flag must be held for the duration of the sweep"
    assert server_mod._backfill["running"] is False, "and released afterwards"


def test_catch_up_releases_the_busy_flag_on_error(app_with_isolated_db, monkeypatch):
    """A crash mid-sweep must not wedge the flag, or every later sweep AND every
    manual backfill is blocked until the process restarts."""
    import asyncio

    from design_app import server as server_mod

    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(server_mod, "_BACKFILL_DAY_PACE_S", 0)
    monkeypatch.setattr(server_mod, "_nightly_sync_one", _boom)
    server_mod._backfill["running"] = False
    asyncio.run(server_mod._catch_up_gaps("test"))
    assert server_mod._backfill["running"] is False
