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
import os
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


def fetch_user_manager(
    email: str, token: str, *, transport: HttpTransport | None = None
) -> str | None:
    """GET /users/{email}/manager. Returns the manager's lowercased email or
    None when the user has no manager (top of org chart) or doesn't exist.

    404s are common at the root of the org chart and at user-not-found; both
    collapse to None so the caller can terminate the walk cleanly. Other HTTP
    errors propagate so they're caught by the sync wrapper's logging.
    """
    tx = transport or _default_transport
    encoded = urllib.parse.quote(email)
    url = f"{GRAPH_BASE_URL}/users/{encoded}/manager?$select=mail,userPrincipalName"
    try:
        resp = tx(url, None, {}, "GET", token)
    except GraphAPIError as e:
        if e.code == 404:
            return None
        raise
    raw = resp.get("mail") or resp.get("userPrincipalName")
    return raw.strip().lower() if raw else None


def resolve_practice_via_manager_chain(
    email: str,
    token: str,
    leader_email_to_practice: dict[str, str],
    *,
    transport: HttpTransport | None = None,
    manager_cache: dict[str, str | None] | None = None,
    practice_cache: dict[str, str | None] | None = None,
    max_hops: int = 5,
) -> str | None:
    """Walk `email` upward via /manager until we hit a known practice manager.

    The user themselves IS allowed to be a practice manager (a practice
    manager's own practice is themselves). Otherwise we hop up the chain at
    most `max_hops` times. Two caches are threaded through:

    - ``manager_cache``: ``email → manager_email or None``. Avoids re-fetching
      the same person's manager across multiple users sharing the same chain.
    - ``practice_cache``: ``email → practice_slug or None``. Memoises the
      final answer per visited node.

    Both caches are mutated in-place. Pass them in from the sync loop so
    they persist across all users in one run.

    Cycle defence: a node already on the current walk's path terminates with
    None rather than recursing forever.
    """
    if manager_cache is None:
        manager_cache = {}
    if practice_cache is None:
        practice_cache = {}
    # Ordered list (not set) so we can propagate the result back through every
    # ancestor when the walk terminates — both for success (cache the practice
    # slug on each intermediary so sibling reports short-circuit) and for
    # failure (cache None to avoid re-walking dead-end chains).
    path: list[str] = []
    current = (email or "").strip().lower()
    hops = 0
    result: str | None = None
    while current and hops <= max_hops:
        # Memoised result from a previous walk
        if current in practice_cache:
            result = practice_cache[current]
            break
        # Direct match: is THIS person a known practice leader?
        if current in leader_email_to_practice:
            result = leader_email_to_practice[current]
            practice_cache[current] = result
            break
        # Cycle defence
        if current in path:
            result = None
            break
        path.append(current)
        # Climb one step
        if current not in manager_cache:
            manager_cache[current] = fetch_user_manager(
                current, token, transport=transport,
            )
        manager = manager_cache[current]
        if manager is None:
            # Top of chart, no match
            result = None
            break
        current = manager
        hops += 1
    # Hit hop cap without a match → result stays None
    # Propagate result back through every visited intermediary so subsequent
    # walks sharing this chain short-circuit on the first cache hit.
    for p in path:
        practice_cache[p] = result
    return result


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
    """UPDATE users.display_name (always, when Entra gave us one) and
    users.practice (only when previously NULL) for every emailed user
    Graph returned a profile for.

    Email match is case-insensitive (LOWER both sides). Returns
    (matched_users, updated_rows): the practice-attribution counters
    only — `matched_users` is distinct emails whose practice transitioned
    from NULL to a concrete slug; `updated_rows` is total rows modified
    by THAT specific practice update (one person across N Copilot orgs
    counts as 1 matched user but N updated rows).

    Why display_name is always overwritten (when Entra has a value):
    the auto-create path that runs after Copilot CSV ingest stamps
    display_name from the GitHub username (e.g., "alovelace (acme-apac)"),
    which is rarely the person's real name. Entra is HR-curated and is
    the source of truth for the human-readable name. Admin who wants a
    different display name can edit it AFTER each Graph sync; the next
    sync would overwrite, so for a stable custom name, the admin should
    avoid re-running Graph sync (or we add a `display_name_locked`
    column in a future PR if that becomes a pain point).

    Why practice is NOT overwritten when set:
    a manual practice assignment in Admin → Users is a deliberate
    admin call (often correcting a Graph misattribution). Respecting it
    prevents sync from undoing admin work.
    """
    mappings = list(mappings)
    if not mappings:
        return 0, 0
    matched_users = 0
    updated_rows = 0
    for m in mappings:
        if not m.email:
            continue
        # Always-update display_name from Entra (when provided + non-empty)
        if m.display_name and m.display_name.strip():
            conn.execute(
                "UPDATE users SET display_name = ? WHERE LOWER(email) = LOWER(?)",
                [m.display_name.strip(), m.email],
            )
        # Practice: NULL-only update so admin overrides are preserved
        if m.practice:
            n = conn.execute(
                "SELECT COUNT(*) FROM users WHERE LOWER(email) = LOWER(?) "
                "AND practice IS NULL",
                [m.email],
            ).fetchone()[0]
            if n > 0:
                conn.execute(
                    "UPDATE users SET practice = ? "
                    "WHERE LOWER(email) = LOWER(?) AND practice IS NULL",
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


def _load_practice_leader_map(conn: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """Return ``leader_email → practice_slug`` from the practice_managers
    join table. N managers per practice produce N entries that all point at
    the same slug — the chain walker stops at the first match either way.

    Lower-cased + trimmed defensively in case any old rows pre-date the
    write-side normalisation (which already lowercases on insert).
    """
    rows = conn.execute(
        "SELECT LOWER(TRIM(manager_email)), practice_slug "
        "FROM practice_managers "
        "WHERE manager_email IS NOT NULL AND TRIM(manager_email) <> ''"
    ).fetchall()
    return {r[0]: r[1] for r in rows if r[0]}


def sync_practices_from_graph(
    conn: duckdb.DuckDBPyConnection,
    *,
    tenant_id: str,
    client_id: str,
    client_secret: str,
    mapping: dict[str, str],
    transport: HttpTransport | None = None,
    apply: bool = True,
    max_hops: int | None = None,
) -> dict:
    """Resolve each emailed-but-practiceless user to a practice via a layered
    strategy and stamp `users.practice`. Always writes an identity_sync_log
    row in `apply` mode.

    Resolution order, first-match-wins:

      1. Direct department lookup via the supplied ``mapping`` (typically the
         ``department_to_practice`` table). Catches users whose Entra
         ``department`` field already names a known practice — primarily the
         practice managers themselves and anyone whose team has a literal
         department row.
      2. Manager-chain walk via :func:`resolve_practice_via_manager_chain`.
         The practices table's ``manager_email`` column declares each
         practice's leader; the walk hops the user's manager chain upward
         (at most ``max_hops``, default from ``AEUF_GRAPH_MAX_MANAGER_HOPS``
         env var or 5) until it hits a known leader. Per-run caches for both
         the ``email → manager_email`` lookups and the ``email → practice``
         resolutions are threaded across all users in one run.
      3. Unmapped — surfaced in the result for admin follow-up.

    ``apply=False`` is dry-run mode: resolve + report but skip the UPDATE
    and skip the audit log row.
    """
    if max_hops is None:
        try:
            max_hops = int(os.environ.get("AEUF_GRAPH_MAX_MANAGER_HOPS", "5"))
        except (TypeError, ValueError):
            max_hops = 5
    sync_id = f"graph-{int(datetime.now().timestamp())}-{uuid.uuid4().hex[:6]}"
    started = datetime.now()
    try:
        token = get_graph_token(
            tenant_id, client_id, client_secret, transport=transport
        )
        emails = _emails_needing_practice(conn)
        leader_map = _load_practice_leader_map(conn)
        manager_cache: dict[str, str | None] = {}
        practice_cache: dict[str, str | None] = {}
        mappings: list[PracticeMapping] = []
        for email in emails:
            user = fetch_user_department(email, token, transport=transport)
            if user is None:
                continue
            # Layer 1: direct department mapping
            dept = user.get("department")
            practice = map_department_to_practice(dept, mapping)
            # Layer 2: manager-chain walk (only when layer 1 missed AND
            # there's at least one practice with a manager_email set)
            if practice is None and leader_map:
                practice = resolve_practice_via_manager_chain(
                    email, token, leader_map,
                    transport=transport,
                    manager_cache=manager_cache,
                    practice_cache=practice_cache,
                    max_hops=max_hops,
                )
            mappings.append(
                PracticeMapping(
                    email=email,
                    department=dept,
                    practice=practice,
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
