"""Auth middleware tests — case-insensitivity + force-admin allow-list."""
from __future__ import annotations

import base64
import json
import os
from unittest.mock import patch

import pytest

from design_app.auth import (
    DEFAULT_FORCE_ADMINS,
    ROLE_ADMIN,
    ROLE_BU_OWNER,
    ROLE_VIEWER,
    AeufUser,
    _normalise_email,
    _parse_principal,
)


def _make_principal(email: str, roles: list[str] | None = None) -> str:
    """Encode an X-MS-CLIENT-PRINCIPAL header value matching Container Apps' schema."""
    claims = [{"typ": "preferred_username", "val": email}]
    for r in roles or []:
        claims.append({"typ": "roles", "val": r})
    payload = {"auth_typ": "aad", "name_typ": email, "role_typ": "roles", "claims": claims}
    return base64.b64encode(json.dumps(payload).encode()).decode()


# ── _normalise_email is the single source of truth ──────────────────────────
@pytest.mark.parametrize("raw,expected", [
    ("ADA.LOVELACE@EXAMPLE.COM", "ada.lovelace@example.com"),
    ("  Ada@Example.com  ",          "ada@example.com"),
    ("",                               ""),
    (None,                             ""),
    ("MixedCase@Example.COM",         "mixedcase@example.com"),
])
def test_normalise_email(raw, expected):
    assert _normalise_email(raw) == expected


# ── Force-admin allow-list ──────────────────────────────────────────────────
# The list is empty by default (no baked-in admin); the bootstrap admin is
# supplied at deploy time via AEUF_FORCE_ADMINS. Tests set it explicitly.
FORCE_ADMIN = "ada.lovelace@example.com"


def test_default_force_admins_is_empty():
    assert DEFAULT_FORCE_ADMINS == ""


def test_force_admin_promotes_user_with_no_role():
    """A force-admin logging in WITHOUT any Entra role should still be admin."""
    with patch.dict(os.environ, {"AEUF_FORCE_ADMINS": FORCE_ADMIN}):
        header = _make_principal("ADA.LOVELACE@EXAMPLE.COM", roles=[])
        user = _parse_principal(header)
    assert user is not None
    assert user.email == "ada.lovelace@example.com"
    assert ROLE_ADMIN in user.roles


def test_force_admin_promotes_user_with_only_viewer():
    """A force-admin with only the viewer role should still be promoted."""
    with patch.dict(os.environ, {"AEUF_FORCE_ADMINS": FORCE_ADMIN}):
        header = _make_principal("ada.lovelace@example.com", roles=[ROLE_VIEWER])
        user = _parse_principal(header)
    assert user is not None
    assert ROLE_ADMIN in user.roles


def test_non_force_admin_user_keeps_their_roles():
    """Other users get the roles Entra assigned, no promotion."""
    with patch.dict(os.environ, {"AEUF_FORCE_ADMINS": FORCE_ADMIN}):
        header = _make_principal("alice@example.com", roles=[ROLE_VIEWER])
        user = _parse_principal(header)
    assert user is not None
    assert ROLE_ADMIN not in user.roles
    assert ROLE_VIEWER in user.roles


def test_force_admin_env_override():
    """AEUF_FORCE_ADMINS env var drives the allow-list."""
    with patch.dict(os.environ, {"AEUF_FORCE_ADMINS": "alice@example.com,bob@example.com"}):
        # Not in the list → not auto-admin
        other = _parse_principal(_make_principal("ada.lovelace@example.com", []))
        assert ROLE_ADMIN not in other.roles
        # Alice IS in the list → admin
        alice = _parse_principal(_make_principal("ALICE@example.com", []))
        assert ROLE_ADMIN in alice.roles
        # Bob too, with whitespace tolerated in the env value
        bob = _parse_principal(_make_principal("Bob@Example.com", []))
        assert ROLE_ADMIN in bob.roles


# ── Case-insensitivity end-to-end ───────────────────────────────────────────
@pytest.mark.parametrize("input_email", [
    "Ada.Lovelace@Example.com",
    "ADA.LOVELACE@EXAMPLE.COM",
    "  ada.lovelace@example.com  ",
    "ada.lovelace@example.com",
])
def test_force_admin_case_insensitive(input_email):
    with patch.dict(os.environ, {"AEUF_FORCE_ADMINS": FORCE_ADMIN}):
        user = _parse_principal(_make_principal(input_email, []))
    assert user is not None
    assert user.email == "ada.lovelace@example.com"
    assert ROLE_ADMIN in user.roles


# ── Permission checks ───────────────────────────────────────────────────────
def test_admin_can_see_any_practice():
    u = AeufUser(email="x", name="x", oid=None, roles={ROLE_ADMIN})
    assert u.can_see_practice("data-and-ai")
    assert u.can_see_practice("anything")
    assert u.can_see_practice(None)


def test_viewer_can_see_any_practice():
    u = AeufUser(email="x", name="x", oid=None, roles={ROLE_VIEWER})
    assert u.can_see_practice("data-and-ai")


def test_no_role_defaults_to_viewer_can_see_everything():
    """Users in the tenant without any role assignment fall back to viewer access."""
    u = AeufUser(email="x", name="x", oid=None, roles=set())
    assert u.is_viewer
    assert u.can_see_practice("data-and-ai")


def test_bu_owner_with_no_practice_assigned_DENIED():
    """Default-deny when a bu_owner has no practice in the mapping CSV."""
    u = AeufUser(email="x", name="x", oid=None, roles={ROLE_BU_OWNER}, practice=None)
    assert not u.can_see_practice("data-and-ai")
    assert not u.can_see_practice("anything")


def test_bu_owner_scoped_to_their_practice():
    u = AeufUser(email="x", name="x", oid=None, roles={ROLE_BU_OWNER}, practice="data-and-ai")
    assert u.can_see_practice("data-and-ai")
    assert not u.can_see_practice("sales")


# ── Header parsing edge cases ───────────────────────────────────────────────
def test_no_header_returns_none():
    assert _parse_principal(None) is None
    assert _parse_principal("") is None


def test_garbage_header_returns_none():
    assert _parse_principal("not-base64-at-all") is None
    assert _parse_principal(base64.b64encode(b"not json").decode()) is None


def test_header_picks_up_oid_claim():
    """oid (object identifier) is the canonical Entra user ID — pick it up from either
    the schema URL or the short claim name."""
    payload = {"claims": [
        {"typ": "preferred_username", "val": "test@x.com"},
        {"typ": "http://schemas.microsoft.com/identity/claims/objectidentifier", "val": "abc-123"},
    ]}
    header = base64.b64encode(json.dumps(payload).encode()).decode()
    user = _parse_principal(header)
    assert user.oid == "abc-123"
