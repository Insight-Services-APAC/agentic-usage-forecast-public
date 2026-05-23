"""Microsoft Graph practice/department sync.

Reads each emailed user's `department` field from Microsoft Graph and stamps
the matched practice slug onto `users.practice`. Closes the loop after the
GitHub SAML / member-CSV identity sync — that one writes WHO each user is
(`users.email`); this one writes WHICH business unit they're in.

The department-to-practice mapping is admin-editable data, kept in
`data/department_to_practice.csv` (same convention as `bu_role_mapping.csv`
and `practices.csv`). No code change is required to extend it.

Auth: client_credentials flow against the AEUF app registration. Requires
`User.Read.All` (Application) with tenant admin consent.

Transport is injectable so tests can run without network access.
"""
from __future__ import annotations

import csv
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from aeuf.core.github_identity import record_sync_run

if TYPE_CHECKING:
    import duckdb


GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
LOGIN_BASE_URL = "https://login.microsoftonline.com"


@dataclass(frozen=True)
class PracticeMapping:
    email: str
    department: str | None
    practice: str | None
    display_name: str | None = None


class GraphAPIError(RuntimeError):
    """HTTP error from a Graph or Entra-OAuth call. Carries the status code."""

    def __init__(self, code: int, body: str):
        super().__init__(f"Graph HTTP {code}: {body[:400]}")
        self.code = code
        self.body = body


# (url, payload-or-None, headers, method, token) -> JSON response dict.
# payload as dict + content-type form-urlencoded → form encoding; else JSON.
HttpTransport = Callable[[str, "dict | None", dict, str, "str | None"], dict]


def _default_transport(
    url: str,
    payload: dict | None,
    headers: dict,
    method: str,
    token: str | None,
) -> dict:
    """Single small urllib wrapper used by token + Graph calls."""
    hs = dict(headers)
    data: bytes | None = None
    if payload is not None and method == "POST":
        if hs.get("Content-Type") == "application/x-www-form-urlencoded":
            data = urllib.parse.urlencode(payload).encode("utf-8")
        else:
            data = json.dumps(payload).encode("utf-8")
            hs["Content-Type"] = "application/json"
    if token:
        hs["Authorization"] = f"Bearer {token}"
    hs.setdefault("Accept", "application/json")
    hs.setdefault("User-Agent", "aeuf-graph-practices")
    req = urllib.request.Request(url, data=data, headers=hs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise GraphAPIError(e.code, body) from e


def load_department_mapping(path: Path | str) -> dict[str, str]:
    """Read `data/department_to_practice.csv` (or any path) into a dict.

    CSV columns: `department,practice_slug`. Keys are normalised to lowercased
    stripped form so subsequent lookup is case-insensitive without further work.
    Returns an empty dict if the file is missing — same graceful-degradation
    contract as `_load_bu_mapping` in `auth.py`. Callers can use that to detect
    discovery-mode runs (everything ends up unmapped, admin populates the CSV).
    """
    p = Path(path)
    if not p.exists():
        return {}
    out: dict[str, str] = {}
    with open(p, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            dept = (row.get("department") or "").strip().lower()
            slug = (row.get("practice_slug") or "").strip().lower()
            if dept and slug:
                out[dept] = slug
    return out


def get_graph_token(
    tenant_id: str,
    client_id: str,
    client_secret: str,
    *,
    transport: HttpTransport | None = None,
) -> str:
    """Acquire a Microsoft Graph access token via client_credentials."""
    tx = transport or _default_transport
    url = f"{LOGIN_BASE_URL}/{tenant_id}/oauth2/v2.0/token"
    payload = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": "https://graph.microsoft.com/.default",
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    resp = tx(url, payload, headers, "POST", None)
    token = resp.get("access_token")
    if not token:
        raise RuntimeError(f"Graph token response missing access_token: {resp}")
    return token


def fetch_user_department(
    email: str, token: str, *, transport: HttpTransport | None = None
) -> dict | None:
    """GET /users/{email}. Returns subset dict or None on 404."""
    tx = transport or _default_transport
    encoded = urllib.parse.quote(email)
    url = f"{GRAPH_BASE_URL}/users/{encoded}?$select=mail,displayName,department,jobTitle"
    try:
        resp = tx(url, None, {}, "GET", token)
    except GraphAPIError as e:
        if e.code == 404:
            return None
        raise
    return {
        "mail": (resp.get("mail") or email).lower(),
        "displayName": resp.get("displayName"),
        "department": resp.get("department"),
        "jobTitle": resp.get("jobTitle"),
    }


def map_department_to_practice(
    department: str | None, mapping: dict[str, str]
) -> str | None:
    """Map an Entra department string to a project practice slug.

    Two layers: case-insensitive explicit lookup in the provided mapping
    (loaded from `data/department_to_practice.csv` by `load_department_mapping`),
    then a slugified fallback (`& -> and`, `/` -> `-`, spaces -> `-`) matched
    against the set of slugs in the mapping's values. Returns None for empty
    or unmappable — admin assigns manually via Admin → Users in that case.
    """
    if not department:
        return None
    norm = department.strip().lower()
    if not norm:
        return None
    if norm in mapping:
        return mapping[norm]
    # Slugified fallback against the set of known practice slugs.
    slug = norm.replace("&", "and").replace("/", "-")
    slug = "-".join(slug.split())
    while "--" in slug:
        slug = slug.replace("--", "-")
    if slug in set(mapping.values()):
        return slug
    return None


def apply_practices_to_users(
    conn: duckdb.DuckDBPyConnection, mappings: Iterable[PracticeMapping]
) -> tuple[int, int]:
    """UPDATE users.practice for every emailed user that has a mapping.

    Only touches rows where practice IS NULL — never overwrites a
    manually-assigned practice. Email match is case-insensitive. Returns
    (matched_users, updated_rows): matched_users counts distinct emails
    that hit ≥1 previously-unassigned row; updated_rows is the total
    rows modified (a single user across multiple Copilot orgs counts as
    one matched user but multiple updated rows).
    """
    mappings = list(mappings)
    if not mappings:
        return 0, 0
    matched_users = 0
    updated_rows = 0
    for m in mappings:
        if not m.email or not m.practice:
            continue
        n = conn.execute(
            "SELECT COUNT(*) FROM users WHERE LOWER(email) = LOWER(?) AND practice IS NULL",
            [m.email],
        ).fetchone()[0]
        if n == 0:
            continue
        conn.execute(
            "UPDATE users SET practice = ? WHERE LOWER(email) = LOWER(?) AND practice IS NULL",
            [m.practice, m.email],
        )
        matched_users += 1
        updated_rows += int(n)
    return matched_users, updated_rows


def _emails_needing_practice(conn: duckdb.DuckDBPyConnection) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT LOWER(email) FROM users "
        "WHERE email IS NOT NULL AND practice IS NULL "
        "ORDER BY 1"
    ).fetchall()
    return [r[0] for r in rows if r[0]]


def sync_practices_from_graph(
    conn: duckdb.DuckDBPyConnection,
    *,
    tenant_id: str,
    client_id: str,
    client_secret: str,
    mapping: dict[str, str],
    transport: HttpTransport | None = None,
    apply: bool = True,
) -> dict:
    """Fetch department for every emailed-but-practiceless user → map → apply
    → record sync log. Always writes an identity_sync_log row, success or
    fail. `apply=False` is dry-run mode: fetch + map but skip the UPDATE and
    skip the audit row (the run was a preview, not a real sync).
    """
    sync_id = f"graph-{int(datetime.now().timestamp())}-{uuid.uuid4().hex[:6]}"
    started = datetime.now()
    try:
        token = get_graph_token(
            tenant_id, client_id, client_secret, transport=transport
        )
        emails = _emails_needing_practice(conn)
        mappings: list[PracticeMapping] = []
        for email in emails:
            user = fetch_user_department(email, token, transport=transport)
            if user is None:
                continue
            mappings.append(
                PracticeMapping(
                    email=email,
                    department=user.get("department"),
                    practice=map_department_to_practice(user.get("department"), mapping),
                    display_name=user.get("displayName"),
                )
            )
        if apply:
            matched, updated = apply_practices_to_users(conn, mappings)
            record_sync_run(
                conn,
                sync_id=sync_id,
                started_at=started,
                completed_at=datetime.now(),
                source="graph-department-sync",
                scope="tenant",
                target_slug=tenant_id,
                fetched=len(mappings),
                matched=matched,
                updated=updated,
                status="success",
                error_msg=None,
            )
        else:
            # Dry run: same matching simulation but no UPDATE and no log row.
            matched = sum(
                1
                for m in mappings
                if m.email
                and m.practice
                and conn.execute(
                    "SELECT COUNT(*) FROM users WHERE LOWER(email) = LOWER(?) "
                    "AND practice IS NULL",
                    [m.email],
                ).fetchone()[0]
                > 0
            )
            updated = 0
        return {
            "sync_id": sync_id,
            "status": "success",
            "fetched": len(mappings),
            "matched_users": matched,
            "updated_rows": updated,
            "dry_run": not apply,
            "unmapped": [
                {"email": m.email, "department": m.department}
                for m in mappings
                if m.practice is None
            ],
        }
    except Exception as e:  # noqa: BLE001 — surface to caller
        # Sanitise BOTH the immediate response AND the persisted log row so
        # that a later admin viewing the Identity-sync log doesn't see the
        # raw Graph body (which may echo request URL fragments containing
        # the tenant / client_id). Full body goes to the Python logger →
        # app-insights for debug-on-demand.
        import logging as _logging
        if isinstance(e, GraphAPIError):
            safe_msg = f"Graph HTTP {e.code}"
            _logging.getLogger("aeuf.graph").exception(
                "Graph sync failed (sync_id=%s, code=%d, body suppressed): %s",
                sync_id, e.code, e.body[:1000],
            )
        else:
            safe_msg = str(e)[:200]
            _logging.getLogger("aeuf.graph").exception(
                "Graph sync failed (sync_id=%s): %s", sync_id, e,
            )
        if apply:
            record_sync_run(
                conn,
                sync_id=sync_id,
                started_at=started,
                completed_at=datetime.now(),
                source="graph-department-sync",
                scope="tenant",
                target_slug=tenant_id,
                fetched=0,
                matched=0,
                updated=0,
                status="error",
                error_msg=safe_msg,
            )
        return {
            "sync_id": sync_id,
            "status": "error",
            "error": safe_msg,
            "dry_run": not apply,
        }
