"""Entra (Easy Auth / Container Apps Authentication) integration.

Container Apps authenticates the user against Entra and forwards the
validated identity in the `X-MS-CLIENT-PRINCIPAL` header — a base64-encoded
JSON object containing the user's claims, including any `roles` claim
populated from the Entra app's role assignments.

We parse that header into `request.state.user` and expose:
    require_role(role)         FastAPI dependency that 401/403's missing roles
    user_practice_filter(req)  helper for queries: returns the practice slug
                               the user is restricted to, or None for full access

In v1 we use three Entra app roles:
    aeuf.admin     — full access, sees /admin.html
    aeuf.bu_owner  — auto-scoped to the practice in their `bu` claim (or
                     a CSV mapping if the claim is absent)
    aeuf.viewer    — read everything; no admin

Force-admin allow-list (AEUF_FORCE_ADMINS env var):
    Comma-separated list of email addresses that ARE ALWAYS treated as
    aeuf.admin regardless of the Entra roles claim. Survives Entra
    misconfigurations and gives a guaranteed bootstrap admin.
    Default: 'ada.lovelace@example.com'.

Local development bypass: set `AEUF_AUTH_BYPASS=1` to short-circuit the
header parse and treat every request as `admin@local`. Useful for `python
-m uvicorn` runs without an auth proxy in front.

CASE-INSENSITIVITY: every email/userid comparison normalises through
`_normalise_email()` (lowercase + strip). All entry points (header parse,
CSV load, force-admin check) go through the same normaliser.
"""
from __future__ import annotations

import base64
import binascii
import csv
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import HTTPException, Request

log = logging.getLogger("aeuf.auth")

ROLE_ADMIN    = "aeuf.admin"
ROLE_BU_OWNER = "aeuf.bu_owner"
ROLE_VIEWER   = "aeuf.viewer"

DEFAULT_FORCE_ADMINS = "ada.lovelace@example.com"

# Set by Azure Container Apps and App Service respectively. If either is set
# we're running in a deployed environment, where AEUF_AUTH_BYPASS must NOT
# silently disable auth — Easy Auth in front of a CA app deliberately enforces
# RBAC and the bypass is a local-dev escape hatch only.
_DEPLOYED_ENV_VARS = ("CONTAINER_APP_NAME", "WEBSITE_SITE_NAME")


def _is_deployed_env() -> bool:
    return any(os.environ.get(v) for v in _DEPLOYED_ENV_VARS)


def _auth_bypass_enabled() -> bool:
    """True only when ALL of the following hold:
       1. AEUF_AUTH_BYPASS=1 (operator opts in)
       2. AEUF_LOCAL_DEV=1   (operator confirms this is a dev host, not prod)
       3. No known deployed-env signal (CONTAINER_APP_NAME, WEBSITE_SITE_NAME)

    The double-positive (1 + 2) is the durable guard: AEUF_AUTH_BYPASS alone
    might leak via a copy-pasted env, and the deployed-env signal (3) only
    catches Container Apps + App Service. Operators on K8s / ECS / docker-run
    are caught by the AEUF_LOCAL_DEV requirement, which has to be set
    deliberately. Refuses loudly so a SIEM search surfaces accidental enables.
    """
    if os.environ.get("AEUF_AUTH_BYPASS") != "1":
        return False
    if os.environ.get("AEUF_LOCAL_DEV") != "1":
        log.error(
            "AEUF_AUTH_BYPASS=1 set without AEUF_LOCAL_DEV=1. "
            "Refusing — set AEUF_LOCAL_DEV=1 only on developer hosts."
        )
        return False
    if _is_deployed_env():
        log.error(
            "AEUF_AUTH_BYPASS=1 + AEUF_LOCAL_DEV=1 set in a deployed environment "
            "(CONTAINER_APP_NAME/WEBSITE_SITE_NAME present). Refusing to bypass auth."
        )
        return False
    return True

BU_ROLE_MAPPING_CSV = Path(os.environ.get(
    "AEUF_BU_ROLE_MAPPING", "data/bu_role_mapping.csv",
))


# ── Single source of truth for email normalisation ──────────────────────────
def _normalise_email(value: str | None) -> str:
    """Lowercase + strip an email (or any identifier we treat as case-insensitive).

    Returns empty string for None/whitespace input. Every comparison in this
    module — Entra claims, CSV rows, force-admin allow-list — goes through
    here. There must be ZERO direct `==` on emails anywhere else.
    """
    return (value or "").strip().lower()


def _force_admin_set() -> set[str]:
    """Return the set of emails (normalised) that always get aeuf.admin."""
    raw = os.environ.get("AEUF_FORCE_ADMINS", DEFAULT_FORCE_ADMINS)
    return {_normalise_email(e) for e in raw.split(",") if _normalise_email(e)}


@dataclass
class AeufUser:
    email:    str    # always lowercase via _normalise_email
    name:     str
    oid:      str | None
    roles:    set[str] = field(default_factory=set)
    practice: str | None = None  # set for bu_owner role from CSV / claim

    @property
    def is_admin(self) -> bool:    return ROLE_ADMIN in self.roles
    @property
    def is_bu_owner(self) -> bool: return ROLE_BU_OWNER in self.roles
    @property
    def is_viewer(self) -> bool:   return ROLE_VIEWER in self.roles or not self.roles

    def can_see_practice(self, practice_slug: str | None) -> bool:
        """Admin/viewer see everything. BU owner only their assigned practice."""
        if self.is_admin or (self.is_viewer and not self.is_bu_owner):
            return True
        if self.is_bu_owner:
            # Default-deny when bu_owner has no mapping (was a privilege-escalation
            # bug — empty mapping previously let bu_owners see everything).
            if self.practice is None:
                return False
            return practice_slug == self.practice
        return False


def _load_bu_mapping() -> dict[str, str]:
    """email (normalised) -> practice slug, from a small CSV the admin maintains."""
    if not BU_ROLE_MAPPING_CSV.exists():
        return {}
    out = {}
    with open(BU_ROLE_MAPPING_CSV, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            email = _normalise_email(row.get("email"))
            practice = (row.get("practice") or "").strip().lower()
            if email and practice:
                out[email] = practice
    return out


def _parse_principal(header_value: str | None) -> AeufUser | None:
    """Decode Container Apps' X-MS-CLIENT-PRINCIPAL header into an AeufUser."""
    if not header_value:
        return None
    try:
        raw = base64.b64decode(header_value).decode("utf-8")
        principal = json.loads(raw)
    except (binascii.Error, ValueError, json.JSONDecodeError) as e:
        log.warning("X-MS-CLIENT-PRINCIPAL parse failed: %s", e)
        return None

    # Container Apps schema: { auth_typ, claims: [{typ, val}], name_typ, role_typ }
    claims = {}
    for c in principal.get("claims", []):
        typ, val = c.get("typ"), c.get("val")
        if not typ:
            continue
        # roles: 'roles' claim repeats; collect into a set
        if typ in ("roles", "http://schemas.microsoft.com/ws/2008/06/identity/claims/role"):
            claims.setdefault("roles", set()).add(val)
        else:
            claims[typ] = val

    raw_email = (
        claims.get("preferred_username")
        or claims.get("email")
        or claims.get("upn")
        or claims.get("http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress")
        or principal.get("name_typ", "anonymous")
    )
    email = _normalise_email(raw_email)
    name = claims.get("name") or claims.get("given_name") or email
    oid  = claims.get("http://schemas.microsoft.com/identity/claims/objectidentifier") or claims.get("oid")
    roles = set(claims.get("roles") or set())

    # Force-admin allow-list: PROMOTE matching emails to aeuf.admin regardless
    # of what Entra says. The bootstrap admin pattern.
    if email in _force_admin_set():
        roles.add(ROLE_ADMIN)
        # WARN level (not INFO) so SIEM / log searches surface it. The allow-list
        # is the bootstrap escape hatch; every promotion is worth being able to
        # find in a log search later.
        log.warning("force-admin promotion via AEUF_FORCE_ADMINS allowlist: email=%s", email)

    user = AeufUser(email=email, name=name, oid=oid, roles=roles)
    if user.is_bu_owner:
        # Resolve the bu_owner's assigned practice from the CSV mapping.
        user.practice = _load_bu_mapping().get(email)
    return user


def get_user(request: Request) -> AeufUser:
    """Pluck the user already attached by middleware, or short-circuit in dev."""
    if _auth_bypass_enabled():
        return AeufUser(
            email="admin@local", name="Local Dev",
            oid=None, roles={ROLE_ADMIN},
        )
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(401, "Not authenticated")
    return user


def require_role(role: str):
    """FastAPI dependency factory: 403 if the user lacks the named role."""
    def _dep(request: Request) -> AeufUser:
        user = get_user(request)
        if user.is_admin:   # admin overrides everything
            return user
        if role not in user.roles:
            raise HTTPException(403, f"Role '{role}' required")
        return user
    return _dep


require_admin = require_role(ROLE_ADMIN)


async def auth_middleware(request: Request, call_next):
    """Starlette middleware: attach user to request.state for every request."""
    request.state.user = _parse_principal(
        request.headers.get("x-ms-client-principal")
    )
    if request.state.user is None and _auth_bypass_enabled():
        request.state.user = AeufUser(
            email="admin@local", name="Local Dev", oid=None, roles={ROLE_ADMIN},
        )
    return await call_next(request)
