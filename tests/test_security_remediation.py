"""Regression tests for the 2026-06-27 security-audit remediation.

Pins the fixes so a future refactor that silently undoes one trips a test:
- WS1 per-individual authorization scoping (idor-001/002/003, auth:0002/0005)
- WS3 confused-deputy sync-target allowlist (token_scope:0001/0002)
- WS4 upload size cap (injection:0002)

Seeds an isolated DuckDB with three named users across two practices and drives
/api/bootstrap as each role, asserting that ONLY the per-individual `users[]`
identity is scoped while aggregates stay org-wide.
"""
from __future__ import annotations

import asyncio
import base64
import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from design_app.auth import ROLE_ADMIN, ROLE_BU_OWNER, ROLE_VIEWER


def _principal_header(email: str, roles: list[str]) -> dict:
    claims = [{"typ": "preferred_username", "val": email}]
    for r in roles:
        claims.append({"typ": "roles", "val": r})
    payload = {"auth_typ": "aad", "name_typ": email, "role_typ": "roles", "claims": claims}
    return {"x-ms-client-principal": base64.b64encode(json.dumps(payload).encode()).decode()}


# named individuals across two practices (claude-code so canonical_user_key == email)
_USERS = [
    ("ada.lovelace@example.com",  "Ada Lovelace",  "data-and-ai"),
    ("bob.builder@example.com",   "Bob Builder",   "data-and-ai"),
    ("carol.platform@example.com", "Carol Platform", "platform"),
]


@pytest.fixture
def seeded_app(tmp_path, monkeypatch):
    db = tmp_path / "events.duckdb"
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    for var in ("AEUF_BU_ROLE_MAPPING_SEED_CSV", "AEUF_DEPT_PRACTICE_SEED_CSV",
                "AEUF_PRACTICES_SEED_CSV"):
        monkeypatch.setenv(var, str(tmp_path / "none.csv"))
    # bu_role_mapping.load_mapping resolves its read conn from AEUF_DB (not
    # server_mod.DB_PATH), so the manager's practice lookup needs this too.
    monkeypatch.setenv("AEUF_DB", str(db))
    from design_app import server as server_mod
    monkeypatch.setattr(server_mod, "DB_PATH", db)
    monkeypatch.setattr(server_mod, "UPLOAD_ROOT", uploads)
    from aeuf.core import bu_role_mapping as _bu
    from aeuf.core import department_to_practice as _dp
    from aeuf.core.bu_role_mapping import upsert_mapping
    from aeuf.core.identity import ensure_identity_schema
    from aeuf.core.store import connect, ensure_events_schema

    conn = connect(db)
    try:
        ensure_events_schema(conn)
        ensure_identity_schema(conn)
        conn.executemany(
            "INSERT INTO practices (name, display_name, colour, owner_name) VALUES (?, ?, ?, ?)",
            [("data-and-ai", "Data & AI", "#3B82F6", None),
             ("platform", "Platform", "#10B981", None)],
        )
        for i, (email, name, practice) in enumerate(_USERS):
            actor = f"claude-code:_:{email}"
            conn.execute(
                "INSERT INTO users (user_key, display_name, vendor, actor_id, plan_type, practice, email) "
                "VALUES (?, ?, 'claude-code', ?, 'max', ?, ?)",
                [email, name, actor, practice, email],
            )
            conn.execute(
                "INSERT INTO events (event_date, actor_id, vendor, product, agent_kind, model, "
                "native_cost_usd, source, source_row_hash) "
                "VALUES ('2026-04-01', ?, 'claude-code', 'claude-code', 'cli', 'opus', ?, 'test', ?)",
                [actor, 100.0 * (i + 1), f"h{i}"],
            )
        # manager mapped to data-and-ai (has no data rows of their own)
        upsert_mapping(conn, "manager@example.com", "data-and-ai")
    finally:
        conn.close()
    _bu.invalidate_cache()
    _dp.invalidate_cache()
    server_mod.limiter.reset()
    return server_mod.app


def _bootstrap_users(client, header):
    r = client.get("/api/bootstrap", headers=header)
    assert r.status_code == 200, r.text
    body = r.json()
    names = {u["display_name"] for u in body["users"]}
    return body, names


def test_bootstrap_requires_authentication(seeded_app):
    """auth:0002 — no principal => 401, never anonymous org data."""
    client = TestClient(seeded_app, raise_server_exceptions=False)
    assert client.get("/api/bootstrap").status_code == 401
    assert client.get("/api/periods").status_code == 401
    assert client.get("/api/comparison").status_code == 401


def test_admin_sees_every_individual(seeded_app):
    client = TestClient(seeded_app)
    body, names = _bootstrap_users(client, _principal_header("admin@example.com", [ROLE_ADMIN]))
    assert {"Ada Lovelace", "Bob Builder", "Carol Platform"} <= names
    assert "(hidden)" not in names
    # aggregates intact: 3 users, full spend
    assert body["totals"]["users"] == 3


def test_viewer_sees_only_self_individual(seeded_app):
    """idor-002 — a viewer gets aggregates org-wide but only THEIR own named row."""
    client = TestClient(seeded_app)
    body, names = _bootstrap_users(
        client, _principal_header("carol.platform@example.com", [ROLE_VIEWER]))
    assert "Carol Platform" in names           # own row visible
    assert "Ada Lovelace" not in names         # others redacted
    assert "Bob Builder" not in names
    # array length preserved (aggregates still computable client-side)
    assert len(body["users"]) == 3
    assert sum(1 for u in body["users"] if u["display_name"] == "(hidden)") == 2
    # other rows are pseudonymised, not just blanked
    hidden = [u for u in body["users"] if u["display_name"] == "(hidden)"]
    assert all(u["user_key"].startswith("anon:") for u in hidden)
    assert all("email" not in u for u in hidden)
    # org-wide aggregate untouched
    assert body["totals"]["users"] == 3


def test_manager_sees_only_their_practice_individuals(seeded_app):
    """idor-001 — a bu_owner sees named individuals ONLY for their mapped practice."""
    client = TestClient(seeded_app)
    body, names = _bootstrap_users(
        client, _principal_header("manager@example.com", [ROLE_BU_OWNER]))
    assert {"Ada Lovelace", "Bob Builder"} <= names   # data-and-ai practice
    assert "Carol Platform" not in names              # other practice redacted
    assert sum(1 for u in body["users"] if u["display_name"] == "(hidden)") == 1


def test_confused_deputy_env_token_rejects_unallowlisted_target(seeded_app, monkeypatch):
    """token_scope:0002 — with the SERVER's env PAT, a body-supplied enterprise
    that isn't allowlisted must 403 (before any GitHub call)."""
    monkeypatch.setenv("AEUF_GITHUB_ADMIN_TOKEN", "server-pat")
    monkeypatch.setenv("AEUF_GITHUB_ENTERPRISE_SLUG", "acme-corp")
    monkeypatch.delenv("AEUF_GITHUB_ALLOWED_SLUGS", raising=False)
    client = TestClient(seeded_app)
    r = client.post("/api/admin/sync/copilot-billing", json={"enterprise": "victim-org"},
                    headers=_principal_header("admin@example.com", [ROLE_ADMIN]))
    assert r.status_code == 403
    r2 = client.post("/api/admin/sync/github-identities",
                     json={"scope": "enterprise", "slug": "victim-org"},
                     headers=_principal_header("admin@example.com", [ROLE_ADMIN]))
    assert r2.status_code == 403


def test_sync_slug_path_injection_rejected(seeded_app, monkeypatch):
    """token_scope:0002 — a slug with path/query metacharacters is 400 (the slug
    is interpolated into the api.github.com URL path)."""
    monkeypatch.setenv("AEUF_GITHUB_ADMIN_TOKEN", "server-pat")
    monkeypatch.setenv("AEUF_GITHUB_ENTERPRISE_SLUG", "acme-corp")
    client = TestClient(seeded_app)
    r = client.post("/api/admin/sync/copilot-billing",
                    json={"enterprise": "acme/settings/billing?user=victim"},
                    headers=_principal_header("admin@example.com", [ROLE_ADMIN]))
    assert r.status_code == 400


def test_byo_token_may_target_anything_and_token_is_masked():
    """token_scope:0001/0006 — a request supplying its OWN token is not bound by
    the allowlist (admin's own creds); the token field is a masked SecretStr."""
    from design_app.server import IdentitySyncRequest, _authorize_sync_target
    # BYO token => no allowlist restriction
    _authorize_sync_target("any-org", using_env_token=False)  # must not raise
    # SecretStr masks the value in repr/str (no plaintext capture in logs)
    req = IdentitySyncRequest(slug="acme", token="ghp_supersecret")
    assert "ghp_supersecret" not in repr(req)
    assert "ghp_supersecret" not in str(req.token)
    assert req.token.get_secret_value() == "ghp_supersecret"


class _UploadStub:
    """Minimal UploadFile stand-in: chunked async .read()."""
    def __init__(self, data: bytes, chunk: int = 16):
        self._chunks = [data[i:i + chunk] for i in range(0, len(data), chunk)]
        self._i = 0

    async def read(self, _n: int = -1) -> bytes:
        if self._i >= len(self._chunks):
            return b""
        c = self._chunks[self._i]
        self._i += 1
        return c


def test_upload_cap_enforced_by_byte_count(tmp_path):
    """injection:0002 — the cap counts actual streamed bytes (not Content-Length)
    and 413s over the limit, for both the in-memory and stream-to-disk readers."""
    from design_app.server import _read_upload_capped, _save_upload_capped
    # in-memory reader: over cap -> 413
    with pytest.raises(HTTPException) as e:
        asyncio.run(_read_upload_capped(_UploadStub(b"x" * 100), 50))
    assert e.value.status_code == 413
    # under cap -> returns the bytes
    assert asyncio.run(_read_upload_capped(_UploadStub(b"x" * 30), 50)) == b"x" * 30
    # stream-to-disk reader: over cap -> 413 and the partial file is removed
    target = tmp_path / "u.bin"
    with pytest.raises(HTTPException) as e2:
        asyncio.run(_save_upload_capped(_UploadStub(b"y" * 100), target, 50))
    assert e2.value.status_code == 413
    assert not target.exists()


def test_health_does_not_leak_exception_text(seeded_app, monkeypatch):
    """config-002 — the unauthenticated /health probe must not echo DB internals."""
    from design_app import server as sm

    def _boom():
        raise RuntimeError("connection to /data/secret/events.duckdb failed: table xyz")
    monkeypatch.setattr(sm, "_get_conn", _boom)
    client = TestClient(seeded_app)
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body.get("status") == "starting"
    assert "detail" not in body
    assert "secret" not in r.text and "duckdb" not in r.text.lower()


def test_csp_is_nonce_based_no_unsafe_inline_scripts(seeded_app):
    """config-001 — script-src must be nonce-based, not 'unsafe-inline', and the
    rendered inline scripts must carry that nonce so the page still works."""
    import re
    client = TestClient(seeded_app)
    r = client.get("/", headers=_principal_header("ada@example.com", [ROLE_ADMIN]))
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    script_src = csp.split("style-src")[0]
    assert "'unsafe-inline'" not in script_src      # the fix
    m = re.search(r"'nonce-([0-9a-f]+)'", script_src)
    assert m, f"no nonce in script-src: {script_src}"
    nonce = m.group(1)
    assert f'<script nonce="{nonce}">window.AEUF_BOOT' in r.text   # boot stamped
    assert "<script>" not in r.text                 # no un-nonced inline script


def test_unmapped_bu_owner_defaults_to_self_only(seeded_app):
    """default-deny — a bu_owner with no practice mapping sees no other individuals."""
    client = TestClient(seeded_app)
    body, names = _bootstrap_users(
        client, _principal_header("ada.lovelace@example.com", [ROLE_BU_OWNER]))
    # ada has data + is the caller -> own row visible; the other two redacted
    assert "Ada Lovelace" in names
    assert sum(1 for u in body["users"] if u["display_name"] == "(hidden)") == 2
