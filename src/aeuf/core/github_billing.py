"""GitHub Copilot billing-API ingestion — nightly replacement for the manual CSV.

Fetches per-user AI-credit usage from the GitHub **enterprise** billing API and feeds
it through the existing Copilot adapter (`copilot.transform`) so API-sourced rows map to
the canonical schema and dedupe identically to CSV-sourced rows (same `source_row_hash`).

See `docs/specs/copilot-billing-api-ingestion.md` and the validated API facts in the
`copilot-billing-api` memory note. The enterprise endpoint is classic-PAT-only
(`manage_billing:enterprise`); it reads every org regardless of token-owner membership.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import date, datetime
from typing import TYPE_CHECKING

import pandas as pd

from aeuf.adapters import copilot
from aeuf.core import billing
from aeuf.core.store import ensure_events_schema, insert_events

if TYPE_CHECKING:
    import duckdb

log = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
API_VERSION = "2026-03-10"

# (url, token) -> parsed JSON dict. Tests inject a stub.
GetTransport = Callable[[str, str], dict]

# API sku label -> canonical CSV sku, so `_derive_agent_kind` and the identity hash
# match CSV-sourced rows exactly (the API uses display labels, the CSV uses snake_case).
_SKU_MAP: dict[str, str] = {
    "Copilot AI Credits": "copilot_ai_credit",
    "Copilot Cloud Agent": "coding_agent_ai_credit",
}


def _default_get(url: str, token: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "aeuf-billing-sync",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub HTTP {e.code} for {url}: {body[:300]}") from e


def _build_url(path: str, params: dict) -> str:
    q = {k: v for k, v in params.items() if v is not None}
    return f"{GITHUB_API}{path}?{urllib.parse.urlencode(q)}" if q else f"{GITHUB_API}{path}"


# ── Fetchers ────────────────────────────────────────────────────────────────
def fetch_ai_credit_usage(
    token: str,
    *,
    enterprise: str,
    year: int,
    month: int,
    day: int | None = None,
    organization: str | None = None,
    user: str | None = None,
    transport: GetTransport | None = None,
) -> list[dict]:
    """Return `usageItems` for the enterprise AI-credit usage report.

    Filter by `organization` OR `user` — NOT both: GitHub rejects the combination with
    HTTP 400 ("Cannot filter by both user and organization"). Per-user ingestion uses
    `user=` alone (enterprise-wide for that user) and attributes the org from the seat
    list. Raises ValueError on the forbidden combination, RuntimeError on a GitHub error.
    """
    if organization and user:
        raise ValueError(
            "ai_credit/usage rejects filtering by both organization and user (HTTP 400); "
            "pass only one"
        )
    tx = transport or _default_get
    url = _build_url(
        f"/enterprises/{enterprise}/settings/billing/ai_credit/usage",
        {"year": year, "month": month, "day": day, "organization": organization, "user": user},
    )
    resp = tx(url, token)
    return list((resp or {}).get("usageItems") or [])


def fetch_copilot_seats(
    token: str, *, enterprise: str, transport: GetTransport | None = None, max_pages: int = 50,
) -> list[tuple[str, str | None]]:
    """Enumerate assigned Copilot seats as `(login, org)` for the enterprise.

    `GET /enterprises/{ent}/copilot/billing/seats` (paginated). Defensive about the
    seat shape: `login` from `assignee.login`; `org` from a seat-level organization
    field when present, else None. Returns [] on error (caller falls back to events).
    """
    tx = transport or _default_get
    out: list[tuple[str, str | None]] = []
    try:
        for page in range(1, max_pages + 1):
            url = _build_url(
                f"/enterprises/{enterprise}/copilot/billing/seats",
                {"per_page": 100, "page": page},
            )
            resp = tx(url, token)
            seats = (resp or {}).get("seats") or []
            if not seats:
                break
            for s in seats:
                login = ((s.get("assignee") or {}).get("login") or "").strip()
                org_obj = s.get("organization") or {}
                org = (org_obj.get("login") if isinstance(org_obj, dict) else org_obj) or None
                if login:
                    out.append((login, org))
            if len(seats) < 100:
                break
    except Exception as e:  # noqa: BLE001 — fall back to the DB-known users
        log.warning("copilot seat enumeration failed (%s); will fall back to known users", e)
        return []
    return out


def _seats_from_events(conn: duckdb.DuckDBPyConnection) -> list[tuple[str, str | None]]:
    """Fallback seat list: distinct (login, org) already in events from prior ingests."""
    rows = conn.execute(
        "SELECT DISTINCT actor_id, org FROM events WHERE vendor = 'copilot' AND actor_id IS NOT NULL"
    ).fetchall()
    out: list[tuple[str, str | None]] = []
    for actor_id, org in rows:
        # actor_id = 'copilot:<org-or-_>:<login>'
        login = actor_id.split(":")[-1]
        if login:
            out.append((login, org))
    return out


def _merge_seats(
    api_seats: list[tuple[str, str | None]], db_seats: list[tuple[str, str | None]],
) -> list[tuple[str, str | None]]:
    """Union by login; prefer an entry that carries an org."""
    by_login: dict[str, str | None] = {}
    for login, org in db_seats + api_seats:  # api wins on conflict; org-bearing wins below
        if login not in by_login or (org and not by_login[login]):
            by_login[login] = org
    return sorted(by_login.items())


# ── Mapping (API item -> CSV-shaped row, then reuse copilot.transform) ───────
def _items_to_raw_df(items: list[dict], *, day: str, login: str, org: str | None) -> pd.DataFrame:
    """Build a CSV-shaped DataFrame the existing Copilot adapter understands."""
    rows = [
        {
            "date": day,
            "username": login,
            "product": it.get("product"),
            "sku": _SKU_MAP.get(it.get("sku"), it.get("sku")),
            "model": it.get("model"),
            "quantity": float(it.get("grossQuantity") or 0.0),
            "unit_type": it.get("unitType") or "ai-credits",
            "organization": org,
            "cost_center_name": None,
            # native_cost_usd <- aic_gross_amount = the billable $ for the UBB era.
            "aic_quantity": float(it.get("grossQuantity") or 0.0),
            "aic_gross_amount": float(it.get("grossAmount") or 0.0),
        }
        for it in items
    ]
    return pd.DataFrame(rows)


# ── Audit log ────────────────────────────────────────────────────────────────
def ensure_billing_sync_log(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS billing_sync_log ("
        "  synced_at TIMESTAMP, kind VARCHAR, enterprise VARCHAR, period VARCHAR,"
        "  users INTEGER, rows INTEGER, new_rows INTEGER, status VARCHAR, error VARCHAR"
        ")"
    )


# ── Orchestration ────────────────────────────────────────────────────────────
def ingest_copilot_billing_day(
    conn: duckdb.DuckDBPyConnection,
    token: str,
    *,
    enterprise: str,
    day: date,
    transport: GetTransport | None = None,
    pace_seconds: float = 0.0,
) -> dict:
    """Fetch one day of per-user AI-credit usage for the whole enterprise and upsert it.

    Never raises — returns a status dict (so the cron Job / admin endpoint can surface it).

    `pace_seconds` sleeps between per-user calls. One night is ~45 sequential requests,
    which GitHub tolerates; a multi-week backfill is that many times the number of days,
    and bursts of authenticated requests are what trip the secondary rate limit. Defaults
    to 0 so the nightly is unchanged; the range backfill passes a small value.
    """
    ensure_billing_sync_log(conn)
    ensure_events_schema(conn)
    started = datetime.now()
    day_str = day.isoformat()
    status, error = "success", None
    n_users = n_rows = new_rows = users_failed = 0
    try:
        seats = _merge_seats(
            fetch_copilot_seats(token, enterprise=enterprise, transport=transport),
            _seats_from_events(conn),
        )
        if not seats:
            raise RuntimeError("no Copilot seats found (API + events both empty)")
        org_less = [login for login, org in seats if not org]
        if org_less:
            log.warning(
                "copilot billing ingest %s: %d seat(s) have no org → attributed to '_' "
                "(new users not yet in events): %s",
                day_str, len(org_less), ", ".join(org_less[:10]),
            )
        frames: list[pd.DataFrame] = []
        per_user_errors: list[str] = []
        for i, (login, org) in enumerate(seats):
            if pace_seconds > 0 and i:
                time.sleep(pace_seconds)
            try:
                # GitHub forbids organization+user together (HTTP 400), so fetch by user
                # only (enterprise-wide for that user) and attribute `org` from the seat
                # mapping below. A user spanning multiple orgs is attributed to their
                # mapped org (rare; per-user attribution does not split across orgs).
                items = fetch_ai_credit_usage(
                    token, enterprise=enterprise, year=day.year, month=day.month, day=day.day,
                    user=login, transport=transport,
                )
            except Exception as e:  # noqa: BLE001 — one user failing must not abort the night
                per_user_errors.append(f"{login}: {e}")
                continue
            if items:
                frames.append(_items_to_raw_df(items, day=day_str, login=login, org=org))
                n_users += 1
        if frames:
            raw = pd.concat(frames, ignore_index=True)
            events = copilot.transform(raw, source=f"copilot-api:{enterprise}:{day_str}")
            n_rows = len(events)
            new_rows, _ = insert_events(conn, events, staging=f"api_{day_str.replace('-', '_')}")
        users_failed = len(per_user_errors)
        if per_user_errors:
            error = f"{users_failed} per-user errors; first: {per_user_errors[0]}"
            log.warning("copilot billing ingest %s: %s", day_str, error)
        # Outcome honesty: never report success when nothing landed. `error` if
        # every user failed; `partial` if some succeeded and some failed.
        if users_failed and not frames:
            status = "error"
        elif users_failed:
            status = "partial"
    except Exception as e:  # noqa: BLE001
        status, error = "error", str(e)
        log.warning("copilot billing ingest failed for %s: %s", day_str, error)

    conn.execute(
        "INSERT INTO billing_sync_log VALUES (?, 'ai_credit_day', ?, ?, ?, ?, ?, ?, ?)",
        [started, enterprise, day_str, n_users, n_rows, new_rows, status, error],
    )
    return {
        "status": status, "day": day_str, "users": n_users, "users_failed": users_failed,
        "rows": n_rows, "new_rows": new_rows, "error": error,
    }


def sync_copilot_licence_count(
    conn: duckdb.DuckDBPyConnection,
    token: str,
    *,
    enterprise: str,
    vendor: str = "copilot",
    transport: GetTransport | None = None,
) -> dict:
    """Set `licence_count` in licenses.yaml to the live assigned-seat count (for the
    per-seat fee). Best-effort; returns a status dict.

    NOTE: writes via `billing.save_config` (yaml.dump), which does NOT preserve
    comments in `licenses.yaml`. Opt-in only (callers default it off) so the nightly
    run does not silently strip the config's documentation. A comment-preserving
    in-place edit is the better long-term fix (tracked)."""
    try:
        seats = fetch_copilot_seats(token, enterprise=enterprise, transport=transport)
        count = len({login for login, _ in seats})
        if count == 0:
            return {"status": "error", "error": "no seats returned", "new_count": 0}
        cfg = billing.load_config()
        vcfg = cfg.setdefault("vendors", {}).setdefault(vendor, {})
        previous = vcfg.get("licence_count")
        vcfg["licence_count"] = count
        billing.save_config(cfg)
        return {"status": "success", "previous_count": previous, "new_count": count}
    except Exception as e:  # noqa: BLE001
        log.warning("licence_count sync failed: %s", e)
        return {"status": "error", "error": str(e), "new_count": 0}
