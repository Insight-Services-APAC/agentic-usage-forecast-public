"""GitHub SAML/SSO identity sync.

Pulls (login → SSO email) mappings from GitHub's GraphQL API via
`samlIdentityProvider.externalIdentities` so we can link Copilot CSV rows
(keyed by GitHub login) to a person's enterprise email — and from there
to their Claude Code identity.

Works at either ENTERPRISE or ORG scope. PREFER ENTERPRISE scope — it is
read-only and least-privilege:
  - enterprise: needs a PAT with `read:enterprise` (READ-ONLY — recommended).
  - org:        GitHub gates org `samlIdentityProvider.externalIdentities`
                behind `admin:org`; that scope is GitHub's requirement for the
                read, not an over-ask by this code, but it carries org
                write/destroy power. If you must use org scope, use a
                FINE-GRAINED, EXPIRING token scoped to the single org and
                rotate it. Otherwise use enterprise scope.

The sync writes (login → email) into `users.email`. Downstream the
`unified_user_costs` view collapses rows sharing an email into one
person, so a single user appearing under multiple orgs OR across
Copilot + Claude becomes a single row.

We expose a transport-injectable HTTP function so tests can run without
network access.
"""
from __future__ import annotations

import csv
import json
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import duckdb


GITHUB_GRAPHQL_URL = "https://api.github.com/graphql"
PAGE_SIZE = 100   # GraphQL max for externalIdentities


# ── GraphQL queries ─────────────────────────────────────────────────────────
ENTERPRISE_QUERY = """
query($slug: String!, $cursor: String) {
  enterprise(slug: $slug) {
    ownerInfo {
      samlIdentityProvider {
        externalIdentities(first: 100, after: $cursor) {
          pageInfo { endCursor hasNextPage }
          edges { node {
            samlIdentity { nameId }
            user { login name }
          } }
        }
      }
    }
  }
}
""".strip()

ORG_QUERY = """
query($slug: String!, $cursor: String) {
  organization(login: $slug) {
    samlIdentityProvider {
      externalIdentities(first: 100, after: $cursor) {
        pageInfo { endCursor hasNextPage }
        edges { node {
          samlIdentity { nameId }
          user { login name }
        } }
      }
    }
  }
}
""".strip()


@dataclass(frozen=True)
class IdentityMapping:
    login: str
    email: str
    display_name: str | None = None


# ── Transport (test-injectable) ─────────────────────────────────────────────
Transport = Callable[[str, dict, str], dict]
"""(url, payload, token) -> JSON response dict. Tests pass a stub here."""


def _default_transport(url: str, payload: dict, token: str) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/vnd.github+json",
            "User-Agent": "aeuf-identity-sync",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        # Surface body so the admin sees what's wrong (bad scope, slug etc.)
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub HTTP {e.code}: {body[:400]}") from e


# ── The fetcher ─────────────────────────────────────────────────────────────
def fetch_identities(
    scope: str, slug: str, token: str,
    *, transport: Transport | None = None,
) -> list[IdentityMapping]:
    """Fetch (login → SSO email) pairs for an org or enterprise.

    Raises ValueError on bad scope. Raises RuntimeError on GitHub error.
    Returns an empty list if the org/enterprise has no SAML configured.
    """
    if scope not in ("org", "enterprise"):
        raise ValueError(f"scope must be 'org' or 'enterprise', got {scope!r}")
    tx = transport or _default_transport
    query = ORG_QUERY if scope == "org" else ENTERPRISE_QUERY

    mappings: list[IdentityMapping] = []
    cursor: str | None = None
    while True:
        payload = {"query": query, "variables": {"slug": slug, "cursor": cursor}}
        resp = tx(GITHUB_GRAPHQL_URL, payload, token)

        if resp.get("errors"):
            raise RuntimeError(f"GitHub GraphQL error: {resp['errors']}")
        data = resp.get("data") or {}
        node = (
            (data.get("enterprise") or {}).get("ownerInfo", {}).get("samlIdentityProvider")
            if scope == "enterprise"
            else (data.get("organization") or {}).get("samlIdentityProvider")
        )
        if not node:
            # No SAML provider configured, or slug not found.
            return mappings

        ext = node.get("externalIdentities") or {}
        for edge in (ext.get("edges") or []):
            n = edge.get("node") or {}
            saml = n.get("samlIdentity") or {}
            user = n.get("user") or {}
            login = (user.get("login") or "").strip()
            email = (saml.get("nameId") or "").strip().lower()
            if not login or not email or "@" not in email:
                continue
            mappings.append(IdentityMapping(
                login=login, email=email,
                display_name=(user.get("name") or None),
            ))

        page_info = ext.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    return mappings


# ── CSV import (no-API path) ────────────────────────────────────────────────
def parse_identity_csv(path: Path | str) -> list[IdentityMapping]:
    """Parse a GitHub org member CSV export into (login -> SSO email) mappings.

    GitHub's People > Export CSV carries the SSO email under `saml_name_id`;
    a plain `email` column is also accepted. Header matching is case-insensitive.
    Rows without a usable email are skipped — the same filter the API path applies.

    Identity matching downstream is by login alone, so an export taken from ANY
    org the same people belong to works — it need not be the org the Copilot
    usage came from.
    """
    out: list[IdentityMapping] = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            cols = {(k or "").strip().lower(): (v or "") for k, v in row.items()}
            login = cols.get("login", "").strip()
            email = (cols.get("saml_name_id") or cols.get("email") or "").strip().lower()
            name = cols.get("name", "").strip() or None
            if not login or not email or "@" not in email:
                continue
            out.append(IdentityMapping(login=login, email=email, display_name=name))
    return out


# ── DB writers ──────────────────────────────────────────────────────────────
def apply_mappings_to_copilot_users(
    conn: duckdb.DuckDBPyConnection, mappings: Iterable[IdentityMapping],
) -> tuple[int, int]:
    """Update users.email for any copilot row whose actor_id ends in `:login`.

    Returns (matched_logins, updated_rows). matched_logins is the count of
    distinct GitHub logins that hit at least one users row; updated_rows is
    the total row count modified (a login under multiple orgs updates
    multiple rows).
    """
    mappings = list(mappings)
    if not mappings:
        return 0, 0

    matched_logins = 0
    updated_rows = 0
    for m in mappings:
        # Match on actor_id pattern copilot:<org>:<login>. Use lower-match on
        # the login portion to handle case mismatches between SAML and CSV.
        conn.execute(
            """
            UPDATE users
               SET email = ?
             WHERE vendor = 'copilot'
               AND LOWER(SPLIT_PART(actor_id, ':', 3)) = LOWER(?)
            """,
            [m.email, m.login],
        )
        # DuckDB's UPDATE returns rowcount via .fetchone() on some versions;
        # be defensive — re-count to be sure.
        n = conn.execute(
            """
            SELECT COUNT(*) FROM users
             WHERE vendor = 'copilot'
               AND LOWER(SPLIT_PART(actor_id, ':', 3)) = LOWER(?)
               AND email = ?
            """,
            [m.login, m.email],
        ).fetchone()[0]
        if n > 0:
            matched_logins += 1
            updated_rows += int(n)
    return matched_logins, updated_rows


def record_sync_run(
    conn: duckdb.DuckDBPyConnection, *,
    sync_id: str, started_at: datetime, completed_at: datetime,
    source: str, scope: str, target_slug: str,
    fetched: int, matched: int, updated: int,
    status: str, error_msg: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO identity_sync_log
          (sync_id, started_at, completed_at, source, scope, target_slug,
           fetched, matched, updated, status, error_msg)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [sync_id, started_at, completed_at, source, scope, target_slug,
         fetched, matched, updated, status, error_msg],
    )


# ── Orchestrator (called by the admin endpoint) ─────────────────────────────
def sync_github_identities(
    conn: duckdb.DuckDBPyConnection, *,
    scope: str, slug: str, token: str,
    transport: Transport | None = None,
) -> dict:
    """High-level: fetch from GitHub → apply to users → record sync log.

    Always writes an identity_sync_log row, including on failure. Returns a
    summary the admin endpoint serialises straight to the client.
    """
    sync_id = f"gh-{int(datetime.now().timestamp())}-{uuid.uuid4().hex[:6]}"
    started = datetime.now()
    try:
        mappings = fetch_identities(scope, slug, token, transport=transport)
        matched, updated = apply_mappings_to_copilot_users(conn, mappings)
        completed = datetime.now()
        record_sync_run(
            conn, sync_id=sync_id, started_at=started, completed_at=completed,
            source="github-saml", scope=scope, target_slug=slug,
            fetched=len(mappings), matched=matched, updated=updated,
            status="success", error_msg=None,
        )
        return {
            "sync_id": sync_id, "status": "success",
            "fetched": len(mappings), "matched_logins": matched,
            "updated_rows": updated,
        }
    except Exception as e:  # noqa: BLE001 — surface to admin UI
        record_sync_run(
            conn, sync_id=sync_id, started_at=started,
            completed_at=datetime.now(), source="github-saml",
            scope=scope, target_slug=slug,
            fetched=0, matched=0, updated=0,
            status="error", error_msg=str(e)[:400],
        )
        return {"sync_id": sync_id, "status": "error", "error": str(e)[:400]}


def sync_identities_from_file(
    conn: duckdb.DuckDBPyConnection, *, path: Path | str, slug: str | None = None,
) -> dict:
    """Import (login -> SSO email) pairs from a GitHub member CSV export.

    Same effect as sync_github_identities — writes users.email and records an
    identity_sync_log row — but sourced from a file, so it needs no admin:org
    PAT. Always writes a log row, including on failure.
    """
    sync_id = f"file-{int(datetime.now().timestamp())}-{uuid.uuid4().hex[:6]}"
    started = datetime.now()
    target = slug or Path(path).name
    try:
        mappings = parse_identity_csv(path)
        matched, updated = apply_mappings_to_copilot_users(conn, mappings)
        record_sync_run(
            conn, sync_id=sync_id, started_at=started, completed_at=datetime.now(),
            source="github-csv-export", scope="file", target_slug=target,
            fetched=len(mappings), matched=matched, updated=updated,
            status="success", error_msg=None,
        )
        return {
            "sync_id": sync_id, "status": "success",
            "fetched": len(mappings), "matched_logins": matched,
            "updated_rows": updated,
        }
    except Exception as e:  # noqa: BLE001 — surface to caller
        record_sync_run(
            conn, sync_id=sync_id, started_at=started,
            completed_at=datetime.now(), source="github-csv-export",
            scope="file", target_slug=target,
            fetched=0, matched=0, updated=0,
            status="error", error_msg=str(e)[:400],
        )
        return {"sync_id": sync_id, "status": "error", "error": str(e)[:400]}
