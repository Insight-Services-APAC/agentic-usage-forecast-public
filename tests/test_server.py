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
    from design_app import server as server_mod
    monkeypatch.setattr(server_mod, "DB_PATH", db)
    monkeypatch.setattr(server_mod, "UPLOAD_ROOT", uploads)
    # Bootstrap the schema so startup_event-free TestClient calls work.
    from aeuf.core.identity import ensure_identity_schema
    from aeuf.core.store import connect, ensure_events_schema
    conn = connect(db)
    try:
        ensure_events_schema(conn)
        ensure_identity_schema(conn)
    finally:
        conn.close()
    # Reset the limiter — slowapi's in-memory storage persists across the
    # TestClient lifecycle within a single test process.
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


def test_ingest_ccusage_requires_admin_viewer_gets_403(app_with_isolated_db):
    client = TestClient(app_with_isolated_db)
    resp = client.post(
        "/api/ingest/ccusage",
        headers=_principal_header("viewer@example.com", [ROLE_VIEWER]),
        data={"user_key": "alice", "display_name": "Alice", "practice": "ops"},
        files={"file": ("ccusage.json", b"[]", "application/json")},
    )
    assert resp.status_code == 403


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
