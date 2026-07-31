"""FastAPI server that serves the Claude-Design 'cost-forecaster' bundle as the
canonical UI, with real data wired in from the existing aeuf.* Python modules.

The bundle's JS expects a `window.AEUF` global populated with data + helpers.
We inject the data via a `<script>window.AEUF_BOOT = {...}</script>` block
right above the bundle's `<script src="assets/data.js">` tag; the (modified)
data.js consumes AEUF_BOOT instead of generating fake data.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import statistics
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, get_args

import duckdb
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address
from starlette.middleware.base import BaseHTTPMiddleware

from aeuf.adapters.claude_code import CcusageSchemaError, consolidate_ccusage
from aeuf.adapters.claude_code import ingest as cc_ingest
from aeuf.adapters.copilot import ingest as cp_ingest
from aeuf.core import bu_role_mapping as bu_role_mapping_store
from aeuf.core import department_to_practice as dept_practice_store
from aeuf.core.billing import (
    compute_bill,
    ensure_licenses_seed,
    forecast_overage,
    list_periods,
    period_bounds,
)
from aeuf.core.billing import (
    load_config as load_billing_config,
)
from aeuf.core.billing import (
    save_config as save_billing_config,
)
from aeuf.core.billing import (
    to_dict as billing_to_dict,
)
from aeuf.core.capabilities import (
    CapabilityCatalog,
    blended_cost_per_turn_usd,
    find_best_swap,
)
from aeuf.core.forecast import OPTIMISATIONS
from aeuf.core.github_billing import (
    ingest_copilot_billing_day,
    sync_copilot_licence_count,
)
from aeuf.core.github_identity import (
    sync_github_identities,
    sync_identities_from_file,
)
from aeuf.core.graph_practices import sync_practices_from_graph
from aeuf.core.identity import (
    auto_create_users_from_events,
    ensure_identity_schema,
    record_ingest_run,
    upsert_user,
)
from aeuf.core.nightly import (
    gap_days,
    last_expected_day,
    nightly_enabled,
    nightly_hour_utc,
    seconds_until_hour,
)
from aeuf.core.normalise import normalise
from aeuf.core.patterns import Severity, detect_patterns
from aeuf.core.pricing import refresh as pricing_refresh
from aeuf.core.store import (
    check_events_hash_scheme,
    connect,
    ensure_events_schema,
    insert_events,
)
from design_app.auth import (  # noqa: E402
    AeufUser,
    auth_middleware,
    get_user,
    require_admin,
    visibility,
)

STATIC_DIR = Path(__file__).parent / "static"
# AEUF_DB is set to /data/events.duckdb by the bicep — the Azure Files mount.
# Without honouring this env var, the relative path resolves to
# /app/data/events.duckdb from WORKDIR=/app, which is on the container's
# ephemeral filesystem and gets wiped on every revision restart. This was a
# silent data-loss bug from day one of the dev deploy until the empty-practices
# dropdown in PR #11's new admin UI surfaced it. aeuf.core.auth already reads
# the same env var for its bu_role_mapping read-only conn fallback; keep these
# two in sync.
DB_PATH = Path(os.environ.get("AEUF_DB", "data/events.duckdb"))
# Uploads stay ephemeral by design — each ingest writes its CSV/JSON to a
# per-ingest subdir, then never reads it back. Losing them on revision
# restart is fine and avoids filling Azure Files with stale uploads.
UPLOAD_ROOT = Path("data/uploads")

# Map our practice slugs ↔ design's pill IDs so the CSS pill-pr-* classes apply unchanged.
PRACTICE_PILL = {
    "engineering": "pr_aibt",
    "product":     "pr_aibs",
    "data-and-ai": "pr_aiad",
    "platform":    "pr_mpo",
    "operations":  "pr_ops",
    "cto":         "pr_cto",
    "pmo":         "pr_pmo",
    "sales":       "pr_sales",
}

# Explicit short labels for the example practice taxonomy. Slugs not listed
# here fall back to a derived label (see PRACTICE_SHORT.get below), so an
# operator can add practices via Admin → Practices without editing code.
PRACTICE_SHORT = {
    "engineering": "ENG",
    "data-and-ai": "Data & AI",
    "product":     "Product",
    "cto":         "CTO",
    "platform":    "Platform",
    "operations":  "OPS",
    "pmo":         "PMO",
    "sales":       "SALES",
}


def _get_conn() -> duckdb.DuckDBPyConnection:
    """Read-only DuckDB connection for serving."""
    return duckdb.connect(str(DB_PATH), read_only=True)


def _get_rw_conn() -> duckdb.DuckDBPyConnection:
    """Read-write DuckDB connection for ingest."""
    return connect(DB_PATH)


@contextmanager
def _ro_conn():
    """Read-only connection scoped to a ``with`` block. CLOSE-ONLY — opens no
    transaction; callers that need BEGIN/COMMIT/ROLLBACK run it themselves."""
    conn = _get_conn()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _rw_conn():
    """Read-write connection scoped to a ``with`` block. CLOSE-ONLY — opens no
    transaction; callers that need BEGIN/COMMIT/ROLLBACK run it themselves."""
    conn = _get_rw_conn()
    try:
        yield conn
    finally:
        conn.close()


def _stringify_ts(row: dict, *fields: str) -> dict:
    """Copy ``row`` with each named timestamp field stringified (``str()`` when
    truthy, ``None`` otherwise). Matches the per-row shape the admin list
    endpoints ship."""
    d = dict(row)
    for f in fields:
        d[f] = str(d[f]) if d.get(f) else None
    return d


def _sync_response(result: dict, ok: tuple[str, ...] = ("success",)) -> JSONResponse:
    """Map a sync handler's ``result`` dict to a JSONResponse: 200 when
    ``result['status']`` is in ``ok``, else 500. Identical mapping to the
    inline forms it replaces."""
    return JSONResponse(result, status_code=200 if result.get("status") in ok else 500)


def _build_capabilities_section(conn: duckdb.DuckDBPyConnection) -> list[dict]:
    """Build the model-capability list for AEUF_BOOT.

    Loads the YAML capability catalog, joins per-token rates from the
    LiteLLM-derived ``pricing`` table, computes a typical-turn blended
    cost for each entry, and finds a best-swap suggestion for every
    frontier-tier entry whose source + target both have prices AND
    SWE-Verified scores.

    Shipped to the client so the R1 ("Heavy Opus skew") recommendation
    can produce concrete substitution advice with capability and cost
    deltas, rather than the generic "use Sonnet" message.

    Failure mode: an unreadable / missing catalog must NOT 500 the entire
    bootstrap (the whole page goes down). Log and return an empty list;
    R1 falls back to its generic-advice path. This guard caught the
    PR #33 incident where the new YAML was not shipped in the image.
    """
    try:
        catalog = CapabilityCatalog.load_cached()
    except FileNotFoundError:
        log.warning(
            "model_capabilities.yaml not found — R1 will fall back to generic advice. "
            "Check Dockerfile + .dockerignore allow-list the file."
        )
        return []
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("capability catalog failed to load (%s) — R1 falls back", exc)
        return []
    # Build a lower-cased model_name → rates index from the pricing table.
    # The same name can appear under multiple vendors; prefer the first non-null.
    # The table may not exist in fresh / test DBs — degrade gracefully: ship
    # the catalog without blended costs (and therefore without swap advice).
    pricing_index: dict[str, tuple[float | None, float | None, float | None]] = {}
    try:
        rows = conn.execute(
            "SELECT model, input_cost_per_token, "
            "       cache_read_cost_per_token, output_cost_per_token "
            "FROM pricing"
        ).fetchall()
    except duckdb.CatalogException:
        rows = []
    for row in rows:
        model_name, inp, cached, outp = row
        key = (model_name or "").lower()
        existing = pricing_index.get(key)
        if existing is None or existing[0] is None:
            pricing_index[key] = (inp, cached, outp)

    # For each catalog entry, find rates by trying canonical_name + aliases.
    cost_by_key: dict[str, float] = {}
    for m in catalog.all():
        for cand in (m.canonical_name, *m.aliases):
            rates = pricing_index.get(cand.lower())
            if rates and rates[0] is not None and rates[2] is not None:
                cost = blended_cost_per_turn_usd(*rates)
                if cost:
                    cost_by_key[m.key] = cost
                break

    # Build the shipped list. Swap suggestions only on frontier tier.
    out: list[dict] = []
    for m in catalog.all():
        cost = cost_by_key.get(m.key)
        swap = find_best_swap(catalog, m.key, cost_by_key) if m.tier == "frontier" else None
        out.append({
            "key":               m.key,
            "canonical_name":    m.canonical_name,
            "aliases":           list(m.aliases),
            "family":            m.family,
            "tier":              m.tier,
            "swe_verified":      m.swe_verified,
            "swe_pro_public":    m.swe_pro_public,
            "confidence":        m.confidence,
            "blended_cost_per_turn_usd": cost,
            "suggested_swap": ({
                "to_key":               swap.to_key,
                "to_name":              swap.to_name,
                "capability_delta_pp":  swap.capability_delta_pp,
                "cost_ratio":           swap.cost_ratio,
                "rationale":            swap.rationale,
            } if swap else None),
        })
    return out


# ── Per-individual data scoping ─────────────────────────────────────────────
def _anon_key(value: str) -> str:
    """Stable, non-identifying pseudonym for an out-of-scope user key (which is
    the canonical_user_key = the person's email when SSO-synced). blake2s is a
    content hash here, not a security primitive — it only has to be stable +
    collision-free enough that the client's keyed lookups stay unique."""
    return "anon:" + hashlib.blake2s(str(value).encode("utf-8"), digest_size=6).hexdigest()


def _redact_individuals(
    rows: list[dict[str, Any]],
    viewer: AeufUser | None,
    *,
    key_field: str,
    name_fields: tuple[str, ...],
    practice_field: str | None = None,
    drop_fields: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Redact identity on the rows a viewer may NOT see as named individuals.

    Crucially this preserves array length and every NUMERIC field, so all the
    client-side aggregates that are derived from these arrays (plan-mix donut,
    enterprise avg = bill / users.length, per-practice rollup, the forecaster's
    A.USERS[0] bootstrap) keep working. Only identity (name/email/key) and the
    per-individual behavioural detail (model/agent split) are stripped for rows
    outside the caller's scope.

    Scope per `auth.visibility`:  admin -> all visible;  bu_owner -> own practice
    visible;  viewer / unmapped bu_owner -> only their own row visible.
    `viewer=None` (tests / internal JSON callers) -> no redaction.
    """
    if viewer is None:
        return rows
    mode, scope_practice, vemail = visibility(viewer)
    if mode == "all":
        return rows
    out: list[dict[str, Any]] = []
    for r in rows:
        r = dict(r)
        kv = str(r.get(key_field) or "")
        in_scope = bool(vemail) and kv.lower() == vemail
        if (not in_scope) and mode == "practice" and practice_field is not None:
            in_scope = r.get(practice_field) == scope_practice
        if not in_scope:
            for nf in name_fields:
                if nf in r:
                    r[nf] = "(hidden)"
            if r.get(key_field):
                r[key_field] = _anon_key(kv)
            for df in drop_fields:
                r.pop(df, None)
        out.append(r)
    return out


# ── Bootstrap data builder ──────────────────────────────────────────────────
def build_bootstrap_data(
    period: str | None = None,
    today: date | None = None,
    practice: str | None = None,
    *,
    viewer: AeufUser | None = None,
    include_user_daily: bool = False,
) -> dict[str, Any]:
    """Produce the shape that window.AEUF_BOOT needs to satisfy the bundle's JS.

    `period` is a YYYY-MM string (e.g. "2026-04") to scope every aggregate
    to a single billing month, or None / "all" for the full data window.
    `today` overrides the reference date for the `last_complete` period
    anchor — tests use it; production callers pass None and get date.today().
    `practice` is an optional BU slug (e.g. "cto") that narrows the
    GitHub-tool parity aggregates (cumulative_aic, organizations,
    spend_insights) — when set, only events whose user belongs to that
    practice contribute. Other aggregates (billing, users) stay org-wide
    and are filtered client-side by the existing practice-scope mechanism.
    """
    with _ro_conn() as conn:
        # Resolve the period filter once; every query then reuses it. Empty
        # bounds (full window) → SQL predicates fall back to no-op.
        #
        # Default (no param) and explicit "last30" = a ROLLING 30-day window anchored on the
        # latest day WITH data (not calendar today — the nightly sync lags, so "today" is all
        # zeros). "all" → full window. "YYYY-MM" → that calendar month.
        if period in (None, "", "last30"):
            period = "last30"
            _maxd = conn.execute("SELECT MAX(event_date) FROM events").fetchone()[0]
            if _maxd is not None:
                _anchor = _maxd if isinstance(_maxd, date) else date.fromisoformat(str(_maxd)[:10])
                p_start, p_end = _anchor - timedelta(days=29), _anchor
            else:
                p_start, p_end = None, None
        elif period == "all":
            p_start, p_end = None, None
        else:
            p_start, p_end = period_bounds(period)
        period_clause   = "(? IS NULL OR event_date >= ?) AND (? IS NULL OR event_date <= ?)"
        period_params   = [p_start, p_start, p_end, p_end]
        # Resolve practice once. None / "all" / "" all mean org-wide.
        practice_slug = (practice or "").strip() or None
        if practice_slug == "all":
            practice_slug = None
        all_periods     = list_periods(conn)
        # Read the licences/billing config ONCE — compute_bill + forecast_overage
        # are called ~3× below and each would otherwise re-read the YAML. The
        # functions default to load_config() when config is None; passing the
        # same dict is behaviour-identical.
        _bill_config = load_billing_config()
        # Practices (with colours + design pill classes)
        practices = []
        for r in conn.execute(
            "SELECT name, display_name, colour FROM practices ORDER BY display_name"
        ).fetchall():
            slug, display, colour = r[0], r[1], (r[2] or "#94A3B8")
            practices.append({
                "id":         PRACTICE_PILL.get(slug, slug),
                "slug":       slug,
                "name":       display,
                "short":      PRACTICE_SHORT.get(slug, slug.upper().replace("-", "")[:4]),
                "color":      colour,
                "pillClass":  f"pill-{PRACTICE_PILL.get(slug, slug)}",
            })
        slug_to_id = {p["slug"]: p["id"] for p in practices}
        id_to_slug = {p["id"]: p["slug"] for p in practices}
        # Practice arg may arrive as either the DB slug (e.g. "ai-business-
        # transformation") or the UI id (e.g. "aibu" or "aibt"). Normalise
        # to the DB slug for the WHERE clauses below; ignore unknown values.
        practice_db_slug = None
        if practice_slug:
            practice_db_slug = id_to_slug.get(practice_slug, practice_slug)
            if practice_db_slug not in slug_to_id:
                practice_db_slug = None

        # Top totals — scoped to the selected period if one is set.
        totals_row = conn.execute(
            f"""
            SELECT
                COUNT(DISTINCT canonical_user_key)               AS users,
                COALESCE(SUM(native_cost_usd), 0)                AS native_usd,
                COALESCE(SUM(normalised_cost_usd), 0)            AS norm_usd,
                MIN(event_date)                                  AS d0,
                MAX(event_date)                                  AS d1
            FROM unified_user_costs
            WHERE {period_clause}
            """, period_params,
        ).fetchone()
        total_users   = int(totals_row[0] or 0)
        native_total  = float(totals_row[1] or 0)
        norm_total    = float(totals_row[2] or 0)
        d0, d1        = totals_row[3], totals_row[4]

        # Per-vendor totals (scoped)
        vendor_split = []
        for r in conn.execute(
            f"""
            SELECT vendor,
                   COUNT(DISTINCT canonical_user_key) AS users,
                   COUNT(*) AS events,
                   COALESCE(SUM(native_cost_usd), 0) AS spend
            FROM unified_user_costs WHERE {period_clause}
            GROUP BY vendor ORDER BY 4 DESC
            """, period_params,
        ).fetchall():
            vendor_split.append({
                "vendor": r[0], "users": int(r[1] or 0),
                "events": int(r[2] or 0), "spend": float(r[3] or 0),
            })
        copilot_users = next((v["users"] for v in vendor_split if v["vendor"] == "copilot"), 0)
        cc_users      = next((v["users"] for v in vendor_split if v["vendor"] == "claude-code"), 0)
        spend_copilot = next((v["spend"] for v in vendor_split if v["vendor"] == "copilot"), 0.0)
        spend_cc      = next((v["spend"] for v in vendor_split if v["vendor"] == "claude-code"), 0.0)

        # Plan mix (CC only) — scoped
        plan_mix = []
        for r in conn.execute(
            f"""
            SELECT u.plan_type AS plan,
                   COUNT(DISTINCT u.user_key) AS users,
                   COALESCE(SUM(e.native_cost_usd), 0) AS spend
            FROM users u
            LEFT JOIN events e ON e.actor_id = u.actor_id AND e.vendor = u.vendor
                AND {period_clause}
            WHERE u.vendor = 'claude-code' AND u.plan_type IS NOT NULL
            GROUP BY u.plan_type ORDER BY 3 DESC
            """, period_params,
        ).fetchall():
            plan_mix.append({
                "plan": r[0], "users": int(r[1] or 0), "spend": float(r[2] or 0),
            })

        # Models (top by spend across both vendors) — scoped
        models = []
        for r in conn.execute(
            f"""
            SELECT vendor, model, COALESCE(SUM(native_cost_usd),0) AS spend
            FROM unified_user_costs WHERE {period_clause}
            GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 16
            """, period_params,
        ).fetchall():
            models.append({"vendor": r[0], "model": r[1], "spend": float(r[2] or 0)})

        # Weekly trend — honours the period scope. When scoped to a month
        # we show every week in that month; when unscoped we show the last
        # 14 weeks of available data. Crucially, weeks beyond a vendor's
        # last event_date get `null` (not 0) for that vendor — Plotly skips
        # nulls, so each vendor's line stops cleanly at its real last
        # data-point instead of dropping to zero (the "cliff" misread:
        # Copilot CSV ends mid-month and the chart showed it crashing to
        # $0, when in fact the data simply hadn't been exported yet).
        weekly_rows = conn.execute(
            f"""
            SELECT date_trunc('week', event_date)::DATE AS w,
                   vendor,
                   COALESCE(SUM(native_cost_usd),0) AS spend
            FROM unified_user_costs
            WHERE {period_clause}
            GROUP BY 1, 2 ORDER BY 1
            """, period_params,
        ).fetchall()

        by_week: dict[str, dict[str, float | None]] = {}
        for w, v, s in weekly_rows:
            wk = w.isoformat() if hasattr(w, "isoformat") else str(w)
            # Default both vendor cells to None (no data) — only the vendors
            # that actually have a row for this week get a numeric value.
            by_week.setdefault(wk, {"week": wk, "copilot": None, "claude-code": None})
            by_week[wk][v] = float(s or 0)

        all_weekly = list(by_week.values())
        weeks = all_weekly if (period and period != "all") else all_weekly[-14:]

        # Per-practice rollup — scoped
        practice_rollup = []
        rollup_rows = conn.execute(
            f"""
            SELECT practice,
                   vendor,
                   COUNT(DISTINCT canonical_user_key) AS users,
                   COALESCE(SUM(native_cost_usd),0) AS spend
            FROM unified_user_costs
            WHERE practice IS NOT NULL AND {period_clause}
            GROUP BY 1, 2
            """, period_params,
        ).fetchall()
        per_practice: dict[str, dict] = {}
        for prac, vendor, _u, s in rollup_rows:
            d = per_practice.setdefault(prac, {"slug": prac, "users": 0, "spend": 0.0,
                                               "spend_copilot": 0.0, "spend_cc": 0.0,
                                               "user_keys": set()})
            d[f"spend_{'copilot' if vendor=='copilot' else 'cc'}"] += float(s or 0)
            d["spend"] += float(s or 0)
        # distinct user counts per practice (use canonical key from the view
        # so duplicate Copilot+Claude users for the same person count once)
        user_count_rows = conn.execute(
            f"SELECT practice, COUNT(DISTINCT canonical_user_key) FROM unified_user_costs "
            f"WHERE practice IS NOT NULL AND {period_clause} GROUP BY 1",
            period_params,
        ).fetchall()
        for prac, n in user_count_rows:
            if prac in per_practice:
                per_practice[prac]["users"] = int(n or 0)
            else:
                per_practice[prac] = {"slug": prac, "users": int(n or 0), "spend": 0.0,
                                      "spend_copilot": 0.0, "spend_cc": 0.0, "user_keys": set()}
        for slug, d in per_practice.items():
            p_info = next((p for p in practices if p["slug"] == slug), None)
            practice_rollup.append({
                "id":   p_info["id"]   if p_info else slug,
                "slug": slug,
                "name": p_info["name"] if p_info else slug,
                "color":     p_info["color"] if p_info else "#94A3B8",
                "pillClass": p_info["pillClass"] if p_info else "pill-slate",
                "short":     p_info["short"] if p_info else slug.upper()[:4],
                "users": d["users"],
                "spend": d["spend"],
                "spend_copilot": d["spend_copilot"],
                "spend_cc":      d["spend_cc"],
            })

        # Users — every PERSON (collapsed across vendors/orgs by canonical_user_key)
        # with rolled-up totals + token shape, scoped to period. unified_user_costs
        # is an INNER join, so users with no events in the period drop out — which
        # is the desired behaviour for the user list.
        user_rows = conn.execute(
            f"""
            SELECT canonical_user_key                                            AS user_key,
                   -- Prefer the Claude Code display_name (operator-supplied at
                   -- ccusage upload) over the auto-derived Copilot one.
                   COALESCE(
                     MAX(CASE WHEN vendor='claude-code' THEN display_name END),
                     MAX(display_name)
                   )                                                             AS display_name,
                   MAX(practice)                                                 AS practice_slug,
                   STRING_AGG(DISTINCT vendor, ',')                              AS vendors,
                   MAX(CASE WHEN vendor='claude-code' THEN plan_type END)        AS plan_cc,
                   COALESCE(SUM(native_cost_usd), 0)                             AS spend_total,
                   COALESCE(SUM(CASE WHEN vendor='copilot'     THEN native_cost_usd END), 0) AS spend_copilot,
                   COALESCE(SUM(CASE WHEN vendor='claude-code' THEN native_cost_usd END), 0) AS spend_cc,
                   COUNT(source_row_hash)                                        AS events,
                   COALESCE(SUM(input_tokens), 0)                                AS input_tokens,
                   COALESCE(SUM(output_tokens), 0)                               AS output_tokens,
                   COALESCE(SUM(cache_read_tokens), 0)                           AS cache_read,
                   COALESCE(SUM(cache_creation_tokens), 0)                       AS cache_creation
            FROM unified_user_costs
            WHERE {period_clause}
            GROUP BY canonical_user_key
            """, period_params,
        ).fetchall()

        # Per-user model + agent_kind splits from real events. agent_kind for
        # Copilot is the closest signal to "where the request came from" since
        # the CSV doesn't expose IDE/editor source per row — it distinguishes
        # interactive / coding-agent / code-review / auto-routed.
        per_user_model_rows = conn.execute(
            f"""
            SELECT canonical_user_key, vendor, model,
                   COALESCE(SUM(native_cost_usd), 0) AS spend,
                   COUNT(*) AS events
            FROM unified_user_costs
            WHERE {period_clause}
            GROUP BY 1, 2, 3
            """, period_params,
        ).fetchall()
        per_user_models: dict[str, list[dict]] = {}
        for uk, vendor, model, spend, evs in per_user_model_rows:
            per_user_models.setdefault(uk, []).append({
                "model": model, "vendor": vendor,
                "spend": float(spend or 0), "events": int(evs or 0),
            })

        per_user_agent_rows = conn.execute(
            f"""
            SELECT canonical_user_key, vendor, agent_kind,
                   COALESCE(SUM(native_cost_usd), 0) AS spend,
                   COUNT(*) AS events
            FROM unified_user_costs
            WHERE {period_clause}
            GROUP BY 1, 2, 3
            """, period_params,
        ).fetchall()
        per_user_agents: dict[str, list[dict]] = {}
        for uk, vendor, agent, spend, evs in per_user_agent_rows:
            per_user_agents.setdefault(uk, []).append({
                "agent_kind": agent, "vendor": vendor,
                "spend": float(spend or 0), "events": int(evs or 0),
            })
        # opus_share denominator/numerator in ONE pass (was a per-user query —
        # N+1). Same period window + arithmetic as the per-user loop below:
        # numerator = period Opus spend, denominator = period total spend.
        opus_share_rows = conn.execute(
            f"""
            SELECT canonical_user_key,
                   COALESCE(SUM(CASE WHEN lower(model) LIKE '%opus%' THEN native_cost_usd END), 0) AS opus,
                   COALESCE(SUM(native_cost_usd), 0) AS tot
            FROM unified_user_costs
            WHERE {period_clause}
            GROUP BY 1
            """, period_params,
        ).fetchall()
        opus_share_by_uk: dict[str, float] = {
            uk: (float(opus or 0) / float(tot)) if tot and tot > 0 else 0.0
            for uk, opus, tot in opus_share_rows
        }
        users = []
        for r in user_rows:
            (uk, dn, pr_slug, vendors_s, plan_cc, st_total, st_cp, st_cc, evs,
             inp, outp, cr, cc) = r
            vendor_list = [v for v in (vendors_s or "").split(",") if v]
            # opus_share: per-user fraction of TOTAL inference spend on Opus
            # models. Spans all vendors — GitHub Copilot now routes to Claude
            # Opus/Sonnet, so a Copilot-only user can still be Opus-heavy and
            # we want the dashboard + recommendations to surface that.
            # MUST share the outer query's period filter, otherwise the
            # numerator sums all-time Opus against a period-scoped denominator
            # and ratios can exceed 100% for long-tenured users.
            opus_share = opus_share_by_uk.get(uk, 0.0)
            users.append({
                "user_key":      uk,
                "display_name":  dn,
                "practice_id":   slug_to_id.get(pr_slug or "", pr_slug),
                "practice_slug": pr_slug,
                "vendors":       vendor_list,
                "plan_cc":       plan_cc,
                "spend_total":   float(st_total or 0),
                "spend_copilot": float(st_cp or 0),
                "spend_cc":      float(st_cc or 0),
                "events":        int(evs or 0),
                "input_tokens":  int(inp or 0),
                "output_tokens": int(outp or 0),
                "cache_read":    int(cr or 0),
                "cache_creation": int(cc or 0),
                "opus_share":    opus_share,
                # Real per-user breakdowns from events (replaces the hard-coded
                # split that used to live in data.js).
                "model_split":   sorted(per_user_models.get(uk, []), key=lambda m: -m["spend"]),
                "agent_split":   sorted(per_user_agents.get(uk, []), key=lambda a: -a["spend"]),
            })
        # Compute per-user daily CV for the variance signal
        daily_rows = conn.execute(
            """
            SELECT canonical_user_key, event_date, SUM(native_cost_usd) AS daily
            FROM unified_user_costs
            GROUP BY 1, 2
            """
        ).fetchall()
        per_user_daily: dict[str, list[float]] = {}
        for uk, _d, daily in daily_rows:
            per_user_daily.setdefault(uk, []).append(float(daily or 0))
        for u in users:
            arr = per_user_daily.get(u["user_key"], [])
            if len(arr) >= 2 and statistics.mean(arr) > 0:
                u["variance_cv"] = statistics.stdev(arr) / statistics.mean(arr)
            else:
                u["variance_cv"] = 0.0

        # Real per-user daily spend for the users-page area chart. This replaces
        # data.js's `makeDaily`, which spread a user's 60-day total across 60 days
        # with Math.random(). That was indistinguishable from real data and drew an
        # unbroken series straight through an 11-day ingest outage in Jul 2026.
        #
        # DENSE and zero-filled on purpose: a stacked area chart joins consecutive
        # points, so emitting only days that have events would interpolate across a
        # gap and hide it, which is the same failure the synthetic version had. A day
        # with no ingested events must plot as zero.
        #
        # Built ONLY for the page that renders it. `_render_page` injects this whole
        # payload into every page, and a 60-point array per user is ~3 KB each: at
        # ~130 users that is ~400 KB of inline JSON on the Forecaster, Admin, Upload
        # and every other page that never reads it.
        daily_window: dict[str, str] | None = None
        if include_user_daily:
            # Follow the page's period filter. Every other number on the users page
            # is period-scoped, so a fixed trailing window would put two different
            # clocks in one view (April headline figures over a July chart).
            # Anchor to the selected period's data window; otherwise to today, so the
            # default view still shows a stalled ingest as trailing zeros rather than
            # quietly ending the chart at the last day that happened to have data.
            # Capped at 60 days either way: `d0`/`d1` span ALL data when no period is
            # selected, which would be years of points per user.
            # Use the RESOLVED period bounds (p_start/p_end), not the observed data
            # range (d0/d1): anchoring to the data would silently shrink the window to
            # whatever happens to have rows and hide a stalled ingest as a shorter
            # chart. Capped at 60 days so "all" cannot emit years of points per user.
            if p_start and p_end:
                chart_end = p_end
                chart_start = max(p_start, p_end - timedelta(days=59))
            else:
                chart_end = datetime.now(UTC).date()
                chart_start = chart_end - timedelta(days=59)
            span = (chart_end - chart_start).days + 1
            daily_series_rows = conn.execute(
                """
                SELECT canonical_user_key, event_date, vendor,
                       COALESCE(SUM(native_cost_usd), 0) AS spend
                FROM unified_user_costs
                WHERE event_date >= ? AND event_date <= ?
                GROUP BY 1, 2, 3
                """, [chart_start, chart_end],
            ).fetchall()
            by_user_day: dict[str, dict[str, dict[str, float]]] = {}
            for uk, ed, vendor, spend in daily_series_rows:
                key = ed.isoformat() if hasattr(ed, "isoformat") else str(ed)
                slot = by_user_day.setdefault(uk, {}).setdefault(key, {"copilot": 0.0, "cc": 0.0})
                slot["cc" if vendor == "claude-code" else "copilot"] += float(spend or 0)
            window = [(chart_start + timedelta(days=i)).isoformat() for i in range(span)]
            for u in users:
                seen = by_user_day.get(u["user_key"], {})
                u["daily"] = [{
                    "date": d,
                    "copilot": round(seen.get(d, {}).get("copilot", 0.0), 4),
                    "cc":      round(seen.get(d, {}).get("cc", 0.0), 4),
                } for d in window]
            daily_window = {
                "start": chart_start.isoformat(), "end": chart_end.isoformat(),
                "days": span,
            }

        users.sort(key=lambda u: -u["spend_total"])

        # Recent uploads (real ingest history if any)
        uploads = []
        for r in conn.execute(
            """
            SELECT started_at, file_name, vendor, rows_ingested, status, error_msg
            FROM ingest_runs
            ORDER BY started_at DESC LIMIT 12
            """
        ).fetchall():
            uploads.append({
                "ts":     r[0].strftime("%Y-%m-%d %H:%M") if r[0] else "",
                "file":   r[1],
                "vendor": r[2],
                "rows":   int(r[3] or 0),
                "status": r[4],
                "note":   r[5] or "",
            })

        # Billing breakdown (current model + usage-based model) — the headline
        # cost numbers. native/normalised stay available as diagnostics. The
        # bill is computed for the selected period so per-period overrides
        # (e.g. consumed_aics_override) apply.
        # The bill tracks the MONTHLY pool, not the rolling usage window. A specific month uses
        # that month; last30/all use the current (in-flight) month anchored on the latest data —
        # so pool/overage stay monthly even when the usage charts show a 30-day window.
        if period not in ("last30", "all"):
            bill_start, bill_end = p_start, p_end
        else:
            _ba = p_end or (today or date.today())
            bill_start, bill_end = period_bounds(_ba.strftime("%Y-%m"))
        billing = billing_to_dict(compute_bill(conn, period_start=bill_start, period_end=bill_end, config=_bill_config))

        # Overage forecast — run-rate projection of billable ai-credit
        # consumption vs the pooled allowance. Always the LATEST (in-progress)
        # month, independent of the page period filter: "are we heading into
        # overage THIS month?" is the question, not "did a closed month breach".
        # The org/pool-level signal + per-user drivers; no-pool vendors excluded.
        from dataclasses import asdict as _asdict
        _ov = forecast_overage(conn, period=None, config=_bill_config)
        # Overage is always a calendar month (the pool month). When there's no forecast to take
        # the month from, fall back to the current month — NOT the page period, which may be the
        # rolling "last30"/"all" and would leak into the UI.
        _ov_period = _ov[0].period if _ov else (p_end or (today or date.today())).strftime("%Y-%m")
        _drivers = []
        _cp_fc = next((f for f in _ov if f.vendor == "copilot"), None)
        if _cp_fc is not None:
            _os, _oe = period_bounds(_ov_period)
            _factor = _cp_fc.days_in_month / _cp_fc.days_elapsed if _cp_fc.days_elapsed else 1.0
            _per_seat = _cp_fc.per_seat_aics or 0.0
            for r in conn.execute(
                """
                SELECT COALESCE(u.display_name, e.actor_id) AS who, e.org,
                       SUM(CASE WHEN e.unit_type = 'ai-credits' THEN e.quantity_requests ELSE 0 END) AS credits,
                       COALESCE(LOWER(u.email), u.user_key, e.actor_id) AS canon,
                       u.practice AS practice
                FROM events e
                LEFT JOIN users u ON u.actor_id = e.actor_id AND u.vendor = e.vendor
                WHERE e.vendor = 'copilot' AND e.event_date BETWEEN ? AND ?
                GROUP BY 1, 2, 4, 5 HAVING credits > 0
                ORDER BY credits DESC LIMIT 25
                """,
                [_os, _oe],
            ).fetchall():
                _credits = float(r[2] or 0.0)
                _proj = _credits * _factor
                _drivers.append({
                    "who": r[0], "org": r[1], "credits": _credits, "projected": _proj,
                    "pct_of_seat": (_proj / _per_seat * 100.0) if _per_seat else None,
                    # private scope fields (stripped before return) — drive per-role redaction
                    "_canon": r[3], "_practice": r[4],
                })
        overage = {
            "period": _ov_period,
            "forecasts": [_asdict(f) for f in _ov],
            "drivers": _drivers,
        }

        # Per-vendor data freshness — max event_date per vendor. Surfaces in
        # the UI as a "Copilot @ date · Claude @ date" provenance row so the
        # admin can see which vendor is behind. Copilot CSV typically lags
        # by ~a week post-month-close; Claude (ccusage) is whatever the user
        # last uploaded — often same-day.
        freshness = {}
        for row in conn.execute(
            "SELECT vendor, MAX(event_date) FROM events GROUP BY vendor"
        ).fetchall():
            freshness[row[0]] = str(row[1]) if row[1] else None

        # Last fully-completed calendar month with data — used as the default
        # period anchor. "Completed" = NOT the current calendar month (today's
        # month is by definition still accumulating). The period selector
        # defaults to this so the headline numbers reflect a closed billing
        # window instead of mid-month flux. Falls back to None when only the
        # current month has data.
        ref_today = today if today is not None else date.today()
        current_yyyymm = ref_today.strftime("%Y-%m")
        last_complete_period = None
        for p in all_periods:  # all_periods is sorted; latest first
            # Skip the in-flight current month AND any future-dated months
            # (test fixtures, clock skew, malformed imports — anchoring the
            # dashboard to a fabricated future month would be worse than the
            # bug we're fixing). ISO YYYY-MM strings sort lexicographically.
            if p["period"] >= current_yyyymm:
                continue
            last_complete_period = p["period"]
            break

        # ───────────────────────────────────────────────────────────────────
        # Forecaster anchor — the LAST COMPLETE calendar month's real usage + bill, so the
        # forecaster projects forward from a closed month (not mid-month flux or a window-
        # mismatched run-rate that inflated seats). Reuses the reconciled compute_bill so the
        # baseline bill == the real invoice. Carries per-user spend (tool-by-tool ULB caps) and
        # the observed Claude mix (observation-based optimisation savings).
        # ───────────────────────────────────────────────────────────────────
        _fc_period = last_complete_period or (all_periods[0]["period"] if all_periods else None)
        forecast_baseline = None
        if _fc_period:
            _fb_start, _fb_end = period_bounds(_fc_period)
            _fb_bill = billing_to_dict(compute_bill(conn, period_start=_fb_start, period_end=_fb_end, config=_bill_config))
            _fb_users = [
                {"user_key": r[0], "name": r[1], "copilot": float(r[2] or 0), "claude": float(r[3] or 0),
                 "_practice": r[4]}  # private scope field, stripped before return
                for r in conn.execute(
                    "SELECT canonical_user_key, MAX(display_name) AS nm, "
                    "SUM(CASE WHEN vendor='copilot' THEN native_cost_usd ELSE 0 END) AS cp, "
                    "SUM(CASE WHEN vendor='claude-code' THEN native_cost_usd ELSE 0 END) AS cc, "
                    "MAX(practice) AS practice "
                    "FROM unified_user_costs WHERE event_date BETWEEN ? AND ? "
                    "GROUP BY canonical_user_key HAVING (cp + cc) > 0 ORDER BY (cp + cc) DESC",
                    [_fb_start, _fb_end],
                ).fetchall()
            ]
            _op = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN lower(model) LIKE '%opus%' THEN native_cost_usd ELSE 0 END),0), "
                "COALESCE(SUM(native_cost_usd),0), COALESCE(SUM(output_tokens),0), "
                "COALESCE(SUM(input_tokens),0)+COALESCE(SUM(output_tokens),0)"
                "+COALESCE(SUM(cache_read_tokens),0)+COALESCE(SUM(cache_creation_tokens),0), "
                "COALESCE(SUM(cache_read_tokens),0), COALESCE(SUM(cache_creation_tokens),0) "
                "FROM events WHERE vendor='claude-code' AND event_date BETWEEN ? AND ?",
                [_fb_start, _fb_end],
            ).fetchone()
            _cc_spend, _tok = float(_op[1] or 0), float(_op[3] or 0)
            _out, _cr, _cc_tok = float(_op[2] or 0), float(_op[4] or 0), float(_op[5] or 0)
            _inp = max(0.0, _tok - _out - _cr - _cc_tok)
            forecast_baseline = {
                "period": _fc_period,
                "billing": _fb_bill,
                "users": _fb_users,
                "claude_mix": {
                    "opus_spend":     float(_op[0] or 0),
                    "total_spend":    _cc_spend,
                    "opus_share":     (float(_op[0] or 0) / _cc_spend) if _cc_spend else 0.0,
                    "output_share":   (_out / _tok) if _tok else 0.0,
                    "cache_hit":      (_cr / (_inp + _cr)) if (_inp + _cr) else 0.0,
                    "cache_rw_ratio": (_cc_tok / _cr) if _cr else 0.0,
                },
            }

        # ───────────────────────────────────────────────────────────────────
        # GitHub-tool parity aggregates. Match the views in GitHub's premium-
        # request billing preview so admins can see the same numbers without
        # bouncing tabs. See research note + the screenshots in the PR body.
        # ───────────────────────────────────────────────────────────────────

        # 1. Cumulative AIC chart data — per-day cumulative AICs (Copilot
        # only; this is the Copilot pool view that GitHub shows). Each day
        # carries the running total in $; the UI then splits the line at the
        # pool threshold (green within, red above).
        #
        # When `practice` is set, only events whose user belongs to that BU
        # contribute (joined via unified_user_costs), AND the pool threshold
        # scales down proportionally:
        #     scoped_pool = org_pool × (users_in_BU / org_licence_count)
        # This makes the chart answer "is THIS BU using more than its
        # proportional share of the pool?" instead of "is the WHOLE org over
        # pool?" (the latter is the All-practices view).
        cumulative_aic = []
        org_pool_usd = sum(
            (v.get("pool_total_org_usd") or 0.0)
            for v in billing.get("vendors", {}).values()
            if v.get("vendor") == "copilot"
        )
        copilot_v = billing.get("vendors", {}).get("copilot", {})
        org_licence_count = int(copilot_v.get("licence_count") or 0)
        if practice_db_slug and org_licence_count > 0:
            practice_user_count = conn.execute(
                "SELECT COUNT(DISTINCT actor_id) FROM users "
                "WHERE vendor = 'copilot' AND practice = ?",
                [practice_db_slug],
            ).fetchone()[0] or 0
            pool_threshold_usd = round(
                org_pool_usd * practice_user_count / org_licence_count, 2
            )
        else:
            pool_threshold_usd = org_pool_usd
        if practice_db_slug:
            cum_query = f"""
                SELECT event_date::DATE AS d,
                       COALESCE(SUM(native_cost_usd), 0) AS daily_usd
                FROM unified_user_costs
                WHERE vendor = 'copilot' AND practice = ? AND {period_clause}
                GROUP BY 1 ORDER BY 1
            """
            cum_params = [practice_db_slug, *period_params]
        else:
            cum_query = f"""
                SELECT event_date::DATE AS d,
                       COALESCE(SUM(native_cost_usd), 0) AS daily_usd
                FROM events
                WHERE vendor = 'copilot' AND {period_clause}
                GROUP BY 1 ORDER BY 1
            """
            cum_params = period_params
        running = 0.0
        for row in conn.execute(cum_query, cum_params).fetchall():
            d, daily_usd = row
            running += float(daily_usd or 0)
            cumulative_aic.append({
                "date":           d.isoformat() if hasattr(d, "isoformat") else str(d),
                "daily_usd":      float(daily_usd or 0),
                "cumulative_usd": round(running, 2),
                "within_pool":    running <= pool_threshold_usd,
            })

        # 2. Spend Insights — concentration + percentile segments across
        # BOTH vendors (Copilot + Claude). Cross-vendor matches the user's
        # spec that Cost Analysis sections should be cross-vendor where
        # possible; previously this was Copilot-only.
        si_practice_clause = "AND practice = ?" if practice_db_slug else ""
        # Params order must match the clause order: period_params first, then
        # the practice slug last (because si_practice_clause is appended).
        si_params = [*period_params, practice_db_slug] if practice_db_slug else period_params
        user_aic_rows = conn.execute(
            f"""
            SELECT canonical_user_key,
                   MAX(display_name),
                   COALESCE(SUM(native_cost_usd), 0) AS aic_gross_usd
            FROM unified_user_costs
            WHERE {period_clause} {si_practice_clause}
            GROUP BY 1
            HAVING aic_gross_usd > 0
            ORDER BY aic_gross_usd DESC
            """, si_params,
        ).fetchall()
        spend_insights: dict[str, Any] = {
            "concentration":   [],
            "top_drivers":     [],
            "segments":        [],
            "total_aic_gross": 0.0,
            "active_users":    0,
        }
        if user_aic_rows:
            total_gross = sum(float(r[2]) for r in user_aic_rows)
            n_users     = len(user_aic_rows)
            spend_insights["total_aic_gross"] = round(total_gross, 2)
            spend_insights["active_users"]    = n_users

            # Concentration: top-1, top-5, top-10%.
            def _share(rows):
                s = sum(float(r[2]) for r in rows)
                return {"users": len(rows), "aic_gross": round(s, 2),
                        "share_pct": round(100 * s / total_gross, 1) if total_gross else 0}
            top1  = user_aic_rows[:1]
            top5  = user_aic_rows[:5]
            top10pct_n = max(1, int(round(n_users * 0.10)))
            top10 = user_aic_rows[:top10pct_n]
            spend_insights["concentration"] = [
                {"label": "Top user",            **_share(top1)},
                {"label": "Top 5 users",         **_share(top5)},
                {"label": f"Top 10% ({top10pct_n} users)", **_share(top10)},
            ]

            # Top spend drivers (table).
            spend_insights["top_drivers"] = [
                {
                    "rank":      i + 1,
                    "user_key":  r[0],
                    "display":   r[1] or r[0],
                    "aic_gross": round(float(r[2]), 2),
                    "share_pct": round(100 * float(r[2]) / total_gross, 1) if total_gross else 0,
                }
                for i, r in enumerate(user_aic_rows[:10])
            ]

            # Percentile segments — same boundaries as GitHub's tool (top 5%,
            # next 15%, middle 55%, lowest 25%, zero).
            def _segment(rows, label, desc):
                if not rows:
                    return {"label": label, "desc": desc, "users": 0, "aic_gross": 0,
                            "share_pct": 0, "avg": 0, "median": 0}
                vals  = [float(r[2]) for r in rows]
                total = sum(vals)
                vals_sorted = sorted(vals)
                med = vals_sorted[len(vals_sorted) // 2] if vals_sorted else 0
                return {
                    "label":     label,
                    "desc":      desc,
                    "users":     len(rows),
                    "aic_gross": round(total, 2),
                    "share_pct": round(100 * total / total_gross, 1) if total_gross else 0,
                    "avg":       round(total / len(rows), 2),
                    "median":    round(med, 2),
                }
            n_power   = max(1, int(round(n_users * 0.05)))
            n_heavy   = max(1, int(round(n_users * 0.15)))
            n_light   = max(1, int(round(n_users * 0.25)))
            # Top 5% (power), next 15% (heavy), middle 55% (typical),
            # bottom 25% (light). Indices walk from the top of the
            # sorted-DESC user_aic_rows list.
            power_seg   = user_aic_rows[:n_power]
            heavy_seg   = user_aic_rows[n_power:n_power + n_heavy]
            typical_end = n_users - n_light
            typical_seg = user_aic_rows[n_power + n_heavy:typical_end]
            light_seg   = user_aic_rows[typical_end:]
            spend_insights["segments"] = [
                _segment(power_seg,   "Power users",   "Top 5% of active users by AIC gross cost."),
                _segment(heavy_seg,   "Heavy users",   "Next 15% of active users by AIC gross cost."),
                _segment(typical_seg, "Typical users", "Middle 55% of active users by AIC gross cost."),
                _segment(light_seg,   "Light users",   "Lowest 25% of active users with AIC gross cost."),
            ]

        # 3. Per-organization breakdown — multi-org Copilot deployments need
        # to see each org's PRU + AIC numbers independently (the demo data
        # has 3 orgs; each is billed separately by GitHub). When practice
        # is scoped, narrow to events whose user belongs to that BU; an org
        # with no users in the scope drops out of the list.
        organizations = []
        if practice_db_slug:
            org_query = f"""
                SELECT COALESCE(NULLIF(e.org, ''), '(no org)') AS org_name,
                       COUNT(DISTINCT e.actor_id)              AS users,
                       COALESCE(SUM(e.quantity_requests), 0)   AS prus,
                       COALESCE(SUM(e.native_cost_usd), 0)     AS aic_gross_usd
                FROM events e
                JOIN users u ON e.actor_id = u.actor_id AND e.vendor = u.vendor
                WHERE e.vendor = 'copilot' AND u.practice = ? AND {period_clause.replace('event_date', 'e.event_date')}
                GROUP BY 1
                ORDER BY 4 DESC
            """
            org_params = [practice_db_slug, *period_params]
        else:
            org_query = f"""
                SELECT COALESCE(NULLIF(org, ''), '(no org)') AS org_name,
                       COUNT(DISTINCT actor_id)              AS users,
                       COALESCE(SUM(quantity_requests), 0)   AS prus,
                       COALESCE(SUM(native_cost_usd), 0)     AS aic_gross_usd
                FROM events
                WHERE vendor = 'copilot' AND {period_clause}
                GROUP BY 1
                ORDER BY 4 DESC
            """
            org_params = period_params
        for r in conn.execute(org_query, org_params).fetchall():
            organizations.append({
                "org":           r[0],
                "users":         int(r[1] or 0),
                "prus":          float(r[2] or 0),
                "aic_gross_usd": round(float(r[3] or 0), 2),
            })

        # 4. Per-product split (Copilot vs Copilot Cloud Agent vs others).
        # GitHub's tool shows this — useful for catching service-account
        # spend (Cloud Agent uses AICs but isn't a billed seat).
        products = []
        for r in conn.execute(
            f"""
            SELECT COALESCE(NULLIF(product, ''), '(unknown)') AS p,
                   COUNT(*)                                   AS rows,
                   COALESCE(SUM(quantity_requests), 0)        AS prus,
                   COALESCE(SUM(native_cost_usd), 0)          AS aic_gross_usd
            FROM events
            WHERE vendor = 'copilot' AND {period_clause}
            GROUP BY 1
            ORDER BY 4 DESC
            """, period_params,
        ).fetchall():
            products.append({
                "product":       r[0],
                "rows":          int(r[1] or 0),
                "prus":          float(r[2] or 0),
                "aic_gross_usd": round(float(r[3] or 0), 2),
            })

        # ── Per-individual scoping (idor-001/002/003, auth:0003) ─────────────
        # Redact identity on the per-named-individual arrays for callers who may
        # not see them. Aggregates (totals, billing, forecast, per-practice
        # rollup, plan-mix, vendor split, concentration/segments) are NOT touched
        # — every authenticated role sees them. viewer=None (tests/JSON internal)
        # is a no-op. Array lengths are preserved so client-side aggregates
        # derived from these arrays keep working.
        users = _redact_individuals(
            users, viewer, key_field="user_key", name_fields=("display_name",),
            practice_field="practice_slug",
            # `daily` is a per-individual behavioural time series (when this person
            # works, and how hard), so it belongs with model/agent split on the
            # drop list, not with the numeric aggregates that are kept.
            drop_fields=("model_split", "agent_split", "daily"),
        )
        # Org-wide top-spender leaderboard names: a bu_owner must not see the
        # cross-practice leaderboard by name, so no practice_field here (only the
        # caller's own row survives for non-admins).
        spend_insights["top_drivers"] = _redact_individuals(
            spend_insights.get("top_drivers", []), viewer,
            key_field="user_key", name_fields=("display",),
        )
        overage["drivers"] = _redact_individuals(
            overage.get("drivers", []), viewer, key_field="_canon",
            name_fields=("who",), practice_field="_practice",
        )
        for _d in overage["drivers"]:
            _d.pop("_canon", None)
            _d.pop("_practice", None)
        if forecast_baseline is not None:
            forecast_baseline["users"] = _redact_individuals(
                forecast_baseline.get("users", []), viewer, key_field="user_key",
                name_fields=("name",), practice_field="_practice",
            )
            for _u in forecast_baseline["users"]:
                _u.pop("_practice", None)

        return {
            "practices": practices,
            "totals": {
                "users":          total_users,
                "native_usd":     native_total,
                "normalised_usd": norm_total,
                "avg_per_user":   (native_total / total_users) if total_users else 0,
                "period":         f"{d0} → {d1}" if d0 else "",
                "spend_copilot":  spend_copilot,
                "spend_cc":       spend_cc,
                "copilot_users":  copilot_users,
                "cc_users":       cc_users,
            },
            "billing":          billing,
            "forecast_baseline": forecast_baseline,
            "overage":          overage,
            # Re-homed from the retired Streamlit upload page: warn (in the UI)
            # when the events store predates the current identity hash scheme.
            "hash_scheme_warning": check_events_hash_scheme(conn),
            # None on pages that do not render the per-user daily chart.
            "daily_window":     daily_window,
            "vendor_split":     vendor_split,
            "plan_mix":         plan_mix,
            "models":           models,
            "weeks":            weeks,
            "practice_rollup":  practice_rollup,
            "users":            users,
            "uploads":          uploads,
            "period":           {
                "current":         period or "all",
                "default":         "last30",
                "options":         all_periods,
                "last_complete":   last_complete_period,
            },
            "data_freshness":   freshness,
            # GitHub-tool parity fields (see screenshots in PR #24).
            # `practice_scope` echoes the active filter (None = org-wide).
            "cumulative_aic":   cumulative_aic,
            "pool_threshold_usd": round(pool_threshold_usd, 2),
            "spend_insights":   spend_insights,
            "organizations":    organizations,
            "products":         products,
            "practice_scope":   practice_db_slug,
            "optimisations":    [
                {"code": o.code, "label": o.label, "short": o.short,
                 "default": o.default_savings, "applies": o.applies_to,
                 "practice_group": o.practice_group}
                for o in OPTIMISATIONS
            ],
            # Capabilities are a static catalog snapshot — they don't
            # respond to the period filter. Detections DO honour the
            # period filter (they're data-derived). The asymmetry is
            # deliberate: the catalog is "what models are available";
            # the detections are "what's happening in the data window".
            "capabilities":     _build_capabilities_section(conn),
            "detections":       detect_patterns(
                conn, period_clause=period_clause, period_params=period_params,
            ),
            # Severities the client may receive on a detection. Derived
            # from the ``Severity`` Literal in ``aeuf.core.patterns`` so
            # the JS whitelist + class-name CSS guards never drift from
            # what the server can actually emit. The Forecaster's
            # ``ALLOWED_SEVERITIES`` set is built from this list.
            "severities":       list(get_args(Severity)),
        }


# ── HTML page serving ───────────────────────────────────────────────────────
_DATA_SCRIPT_RE   = re.compile(r'<script\s+src="assets/data\.js"[^>]*></script>', re.IGNORECASE)
# Match every locally-served assets/<name>.js so we can append a cache-busting
# query param. Without this, browsers happily hold the previous build's JS
# after a server restart, which manifests as render() throwing when it tries
# to call a function the old bundle never exported (e.g. F.billingForecast).
_ASSET_SCRIPT_RE  = re.compile(r'<script\s+src="(assets/[^"?]+\.js)"\s*></script>', re.IGNORECASE)


def _asset_version() -> str:
    """Cache-bust key — newest mtime across the assets dir. Changes on every
    deploy, but stays stable within a build so browsers can revalidate cleanly."""
    try:
        mt = max(p.stat().st_mtime for p in (STATIC_DIR / "assets").iterdir() if p.is_file())
        return str(int(mt))
    except (OSError, ValueError):
        return str(int(time.time()))


def _render_page(filename: str, period: str | None = None,
                 practice: str | None = None,
                 request: Request | None = None) -> str:
    """Read a bundle HTML page, inject a bootstrap <script> block before data.js,
    and append a cache-busting `?v=<asset-mtime>` to every local script tag.
    `period` (YYYY-MM) scopes every bootstrap aggregate to a single month.
    `practice` (BU slug or id) narrows the GitHub-parity aggregates to one BU.
    `request` is the FastAPI Request, threaded through so we can resolve the
    active user's identity + admin flag and ship them in AEUF_BOOT — the nav
    in shell.js hides the Admin link when is_admin is false."""
    html_path = STATIC_DIR / filename
    if not html_path.exists():
        raise HTTPException(404, f"page {filename} not found")
    html = html_path.read_text(encoding="utf-8")
    # Authenticate the caller BEFORE building/serving any data. In production
    # Easy Auth guarantees a principal; if the app is somehow reached without
    # one (mis-deploy, direct container hit), get_user raises 401 and we do NOT
    # fall through to render org data. The 401 propagates to FastAPI verbatim.
    # (request is None only for unit tests calling _render_page directly.)
    user = get_user(request) if request is not None else None
    # The per-user daily series is ~3 KB per user, so it is built only for the page
    # that charts it rather than inlined into every page's bootstrap payload.
    boot = build_bootstrap_data(
        period=period, practice=practice, viewer=user,
        include_user_daily=(filename == "users.html"),
    )
    # User identity for client-side role-aware UI (e.g. hide the Admin link from
    # non-admins). Server-side enforcement still lives on the endpoints; this is
    # only so the nav doesn't dangle a link to a 403-laden admin page.
    boot["user"] = (
        {"email": user.email, "is_admin": user.is_admin}
        if user is not None else {"email": None, "is_admin": False}
    )
    # Payload trim: the per-user `model_split` / `agent_split` arrays are only
    # read by users.html (via A.userModelSplit / A.userAgentSplit / the full
    # A.diagnose advice path). Every other page that includes data.js calls at
    # most A.recommendedCodes, whose output is independent of these arrays
    # (it discards the swap-advice text that dominantSwappableFrontier feeds).
    # So strip them on every page but users.html — identical rendering, smaller
    # inline bootstrap. The JSON feed (/api/bootstrap) is left full and untouched.
    if filename != "users.html":
        for u in boot["users"]:
            u.pop("model_split", None)
            u.pop("agent_split", None)
    version = _asset_version()
    # Per-response CSP nonce: stamped onto every inline <script> so the strict
    # CSP (script-src 'self' 'nonce-…' — no 'unsafe-inline', see
    # SecurityHeadersMiddleware) lets OUR inline scripts run while blocking any
    # injected ones. Stash it on request.state for the middleware to read.
    nonce = uuid.uuid4().hex if request is not None else ""
    if request is not None:
        request.state.csp_nonce = nonce
    nonce_attr = f' nonce="{nonce}"' if nonce else ""
    # Stamp the page's own inline <script> blocks (bare `<script>` — external
    # `<script src=…>` tags are untouched by this exact-match and run under
    # script-src 'self').
    html = html.replace("<script>", f"<script{nonce_attr}>")
    # XSS defence: json.dumps does not escape `/`, so a DB-stored string
    # containing `</script>` would break out of this inline script tag.
    # Replace the close-tag sequence with the JS-equivalent before injection.
    boot_json = json.dumps(boot, default=str).replace("</", "<\\/")
    boot_js = (
        f'<script{nonce_attr}>'
        f'window.AEUF_BOOT = {boot_json};'
        '</script>\n  '
    )
    replacement = boot_js + f'<script src="assets/data.js?v={version}"></script>'
    html, n = _DATA_SCRIPT_RE.subn(lambda _m: replacement, html)
    # Stamp every other locally-loaded JS (charts, forecast, shell) with the
    # same version so they all invalidate together.
    html = _ASSET_SCRIPT_RE.sub(rf'<script src="\1?v={version}"></script>', html)
    return html


log = logging.getLogger("aeuf.server")

# Route the app's own loggers (aeuf.*) to stdout at INFO so operational events are visible in
# `az containerapp logs` — notably the nightly Copilot sync's "scheduler started" / catch-up /
# "synced N rows". Without this, the logger has no handler and inherits root's WARNING, so a
# routine nightly success was invisible (only a crash, via the done-callback ERROR, surfaced).
# Level overridable via AEUF_LOG_LEVEL. Propagation is left on (root has no handler under
# uvicorn, so no double-logging) so pytest caplog and any aggregator still see the records.
_aeuf_logger = logging.getLogger("aeuf")
if not any(isinstance(h, logging.StreamHandler) for h in _aeuf_logger.handlers):
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    _aeuf_logger.addHandler(_handler)
_aeuf_logger.setLevel(getattr(logging, os.environ.get("AEUF_LOG_LEVEL", "INFO").upper(), logging.INFO))


def _rate_limit_key(request: Request) -> str:
    """Key rate limits by authenticated email when available, IP otherwise.

    Per-user keying matters because every browser inside the corp NAT comes
    from the same egress IP; without it, one heavy user would lock everyone
    out. Falls back to remote address for the (rare) unauth paths like /health.
    """
    user = getattr(request.state, "user", None)
    if user is not None and getattr(user, "email", None):
        return user.email
    return get_remote_address(request)


# Global default per identity: enough headroom for the dashboard's burst of
# 5-8 concurrent AJAX calls on page load plus rapid navigation across pages,
# while still catching deliberate abuse. The two limits compose: a single
# burst can be up to 30 within a second, but sustained ≥300/min still trips.
# Mutating routes (ingest, pricing refresh, sync) get tighter per-route caps
# via @limiter.limit("…") decorators on the handlers themselves.
limiter = Limiter(key_func=_rate_limit_key, default_limits=["300/minute", "30/second"])


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach baseline security headers to every response.

    CSP script-src is nonce-based: it DROPS 'unsafe-inline' (each inline
    bootstrap script carries the per-response nonce stamped by _render_page)
    and keeps 'unsafe-eval' for Plotly's bundle, which uses Function()/eval
    internally. style-src still allows 'unsafe-inline' — the UI relies on many
    inline style="" attributes and style injection is not script execution.
    """
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=63072000; includeSubDomains; preload",
        )
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        # script-src is nonce-based: _render_page stamps the per-response nonce
        # on every inline <script>, so we DROP 'unsafe-inline' (which would have
        # neutralised the XSS defence — config-001). 'unsafe-eval' is retained:
        # Plotly's bundle uses Function()/eval internally. style-src keeps
        # 'unsafe-inline' (the UI relies on many inline style="" attributes;
        # style injection is not script execution).
        nonce = getattr(request.state, "csp_nonce", None)
        nonce_src = f"'nonce-{nonce}' " if nonce else ""
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            f"script-src 'self' {nonce_src}'unsafe-eval' https://cdn.plot.ly; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'",
        )
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        return response


app = FastAPI(title="AEUF Cost Forecaster")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, lambda req, exc: JSONResponse(
    {"detail": f"rate limit exceeded: {exc.detail}"}, status_code=429,
))
# Middleware stack (Starlette is LIFO — last added runs OUTERMOST for the
# request, INNERMOST for the response):
#   auth_middleware     ← outermost: sets request.state.user before anything
#   SecurityHeadersMW   ← adds response headers on the way out
#   SlowAPIMiddleware   ← evaluates the rate-limit key, which reads
#                          request.state.user; MUST stay below auth_middleware
#                          in this file so it runs AFTER auth on the request.
# Do not reorder without re-validating the rate-limit-key path; the existing
# tests pin this order via the 429 test in tests/test_server.py.
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.middleware("http")(auth_middleware)


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all so unhandled exceptions never leak a stack trace to the client.

    HTTPException is handled by FastAPI's default handler and bypasses this one,
    so the typed 4xx messages we raise on purpose still reach the user verbatim.
    """
    error_id = uuid.uuid4().hex[:12]
    log.error(
        "unhandled exception error_id=%s path=%s",
        error_id, request.url.path, exc_info=exc,
    )
    return JSONResponse(
        {"detail": "internal error", "error_id": error_id},
        status_code=500,
    )


app.mount("/assets", StaticFiles(directory=str(STATIC_DIR / "assets")), name="assets")


@app.get("/health")
def health() -> dict:
    """Container Apps readiness probe. Returns 200 once the events table is initialised."""
    try:
        with _ro_conn() as conn:
            conn.execute("SELECT 1 FROM events LIMIT 1")
        return {"status": "ok"}
    except Exception as e:
        # /health is the one unauthenticated endpoint — do NOT echo the
        # exception text (it leaked DuckDB internals / paths; config-002).
        # Log it server-side for operators instead.
        log.warning("health check failing: %s", e)
        return {"status": "starting"}


@app.on_event("startup")
def _ensure_schema_on_startup() -> None:
    """Make sure events + identity + pricing tables exist before any request.

    Also: copy the image-baked licences seed to the persistent /data mount on
    first start (idempotent — no-ops if /data/licenses.yaml already exists).
    """
    ensure_licenses_seed()
    with _rw_conn() as conn:
        ensure_events_schema(conn)
        ensure_identity_schema(conn)


@app.get("/", response_class=HTMLResponse)
def root(request: Request, period: str | None = None, practice: str | None = None) -> str:
    return _render_page("enterprise.html", period=period, practice=practice, request=request)


@app.get("/{page_name}.html", response_class=HTMLResponse)
def page(request: Request, page_name: str, period: str | None = None,
         practice: str | None = None) -> str:
    return _render_page(f"{page_name}.html", period=period, practice=practice, request=request)


# ── Ingest endpoints (real backend) ─────────────────────────────────────────
def _new_ingest_id() -> str:
    return f"ts-{int(time.time())}-{uuid.uuid4().hex[:6]}"


# Vendor + model name pattern for `model:path` admin routes. Permissive enough
# to cover real model strings ("anthropic/claude-sonnet-4-5", "gpt-4o-2024-08-06",
# "openai/o3-mini") and the colon-prefixed bedrock variants
# ("anthropic.claude-3-5-sonnet-20240620-v1:0") but tight enough that a hostile
# admin can't smuggle path segments or SQL meta-chars through the URL. Length
# cap keeps the attack surface bounded.
_MODEL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._:/+-]{1,120}$")
_VENDOR_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def _validate_pricing_route(vendor: str, model: str) -> None:
    """Reject malformed vendor/model path segments before they hit the DB."""
    if not _VENDOR_PATTERN.match(vendor):
        raise HTTPException(400, "invalid vendor")
    if not _MODEL_NAME_PATTERN.match(model):
        raise HTTPException(400, "invalid model name")


def _upload_cap_bytes(env_var: str, default_mb: int) -> int:
    """Resolve an upload size cap (in bytes) from an env var, with a default."""
    try:
        mb = int(os.environ.get(env_var, default_mb))
    except (TypeError, ValueError):
        mb = default_mb
    return max(1, mb) << 20  # MiB → bytes


async def _save_upload_capped(file: UploadFile, target: Path, max_bytes: int) -> int:
    """Stream an upload to disk WITHOUT buffering the whole body in memory, and
    enforce a hard byte cap (413 over limit). Byte-counts the actual stream — it
    never trusts a (spoofable) Content-Length. Returns the bytes written.

    This bounds the unbounded-`file.read()` OOM vector (injection:0002): a
    multi-GB body no longer lands in RAM before anything checks its size. The
    cap is intentionally role-tuned by the caller — small for self-service
    ccusage uploads, larger for the admin-only Copilot enterprise CSV."""
    total = 0
    with target.open("wb") as out:
        while True:
            chunk = await file.read(1 << 20)  # 1 MiB chunks
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                out.close()
                target.unlink(missing_ok=True)
                raise HTTPException(413, f"upload exceeds the {max_bytes >> 20} MB limit")
            out.write(chunk)
    return total


async def _read_upload_capped(file: UploadFile, max_bytes: int) -> bytes:
    """Read an upload into memory but enforce a hard byte cap (413 over limit)
    by counting bytes as they stream — never trusts Content-Length. Used where
    the payload must be parsed in-memory (ccusage JSON)."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1 << 20)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(413, f"upload exceeds the {max_bytes >> 20} MB limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _safe_upload_target(upload_dir: Path, raw_filename: str | None) -> Path:
    """Resolve `upload_dir / raw_filename` safely against path traversal.

    Strips any path components from the client-supplied filename, then
    verifies the resolved target stays under `upload_dir`. Defends against
    `file.filename = "../../app/data/events.duckdb"` style attacks.
    """
    safe_name = Path(raw_filename or "upload.bin").name or "upload.bin"
    target = (upload_dir / safe_name).resolve()
    if not target.is_relative_to(upload_dir.resolve()):
        raise HTTPException(400, "invalid filename")
    return target


@app.post("/api/ingest/copilot", dependencies=[Depends(require_admin)])
@limiter.limit("5/minute")
async def ingest_copilot(request: Request, file: UploadFile = File(...)) -> dict:
    """Ingest a Copilot CSV via the existing adapter."""
    ingest_id = _new_ingest_id()
    upload_dir = UPLOAD_ROOT / ingest_id
    upload_dir.mkdir(parents=True, exist_ok=True)
    target = _safe_upload_target(upload_dir, file.filename)
    # Admin-only enterprise CSV — generous default cap (real exports are large);
    # streamed to disk so it never buffers the whole body in RAM (injection:0002).
    await _save_upload_capped(file, target, _upload_cap_bytes("AEUF_MAX_UPLOAD_MB", 2048))
    started = datetime.now()
    with _rw_conn() as conn:
        ensure_events_schema(conn)
        ensure_identity_schema(conn)
        df = cp_ingest(target, source=f"copilot:{file.filename}:{ingest_id}")
        new_rows, _ = insert_events(conn, df, staging=f"staging_{ingest_id.replace('-', '_')}")
        cost = float(df["native_cost_usd"].sum())
        # Auto-create users for any new actor_ids — Copilot CSVs carry many
        # users per file, so the endpoint reconciles the users table to events.
        new_users = auto_create_users_from_events(conn, vendor="copilot")
        record_ingest_run(
            conn, ingest_id=ingest_id, file_index=0,
            started_at=started, completed_at=datetime.now(),
            vendor="copilot", file_name=file.filename, file_path=str(target),
            user_key=None, display_name=None, plan_type=None, practice=None,
            rows_ingested=len(df), new_rows=new_rows,
            native_cost_usd=cost, status="success", error_msg=None,
        )
        # Refresh + normalise
        pricing_refresh(conn)
        normalise(conn)
    return {"ingest_id": ingest_id, "rows": len(df), "new_rows": new_rows,
            "cost": cost, "new_users": new_users}


@app.post("/api/ingest/ccusage")
@limiter.limit("10/minute")
async def ingest_ccusage(
    request: Request,
    file: UploadFile = File(...),
    user_key: str | None = Form(None),
    display_name: str | None = Form(None),
    plan_type: str = Form("max"),
    practice: str | None = Form(None),
    email: str | None = Form(None),
) -> dict:
    """Ingest a ccusage JSON. Two paths based on the caller's role:

    - **Admin**: full form-field override. user_key / display_name / practice
      / email all come from the form. Used for bulk-uploading colleagues'
      JSON files from one admin session.
    - **Non-admin (any authenticated user)**: attribution is FORCED from the
      caller's Entra principal regardless of what the form fields say.
      user_key + display_name + email all come from the auth identity. The
      practice field is honoured if supplied (the user may know their own
      practice slug); admin override remains for cases where a user joins a
      new practice and the admin reassigns.

    Non-admin path is the self-service flow surfaced in the upload page's
    "Upload your own Claude Code usage" card; admin path is "Bulk upload
    on behalf of a teammate".

    Plan tier defaults to `max` either way; admin or user can pick another
    via the form (api / pro / max20 / max).
    """
    auth_user = get_user(request)
    is_admin = auth_user.is_admin

    if is_admin:
        # Admin path requires the form fields (used to ingest a colleague's
        # file with explicit attribution).
        if not user_key or not display_name or not practice:
            raise HTTPException(
                400,
                "admin upload requires user_key, display_name, and practice form fields",
            )
        # Normalise email — admin can clear by sending blank.
        norm_email = (email or "").strip().lower() or None
    else:
        # Non-admin path: ignore form fields that would let a user impersonate.
        # user_key comes from email (lowered local-part-only is too lossy; use
        # the email itself so it's stable across renames and unambiguous).
        if not auth_user.email:
            raise HTTPException(401, "authenticated principal has no email")
        user_key = auth_user.email
        display_name = auth_user.name or auth_user.email
        norm_email = auth_user.email.strip().lower()
        # The user may know their practice — accept it. If they don't supply
        # one, leave practice as-is (don't wipe a previously-assigned one).

    ingest_id = _new_ingest_id()
    upload_dir = UPLOAD_ROOT / ingest_id
    upload_dir.mkdir(parents=True, exist_ok=True)
    target = _safe_upload_target(upload_dir, file.filename)
    # Self-service path (any authenticated user) — tight cap: a personal ccusage
    # export is small, so this closes the non-admin upload-DoS (injection:0002).
    await _save_upload_capped(file, target, _upload_cap_bytes("AEUF_MAX_CCUSAGE_MB", 50))
    started = datetime.now()
    with _rw_conn() as conn:
        ensure_events_schema(conn)
        ensure_identity_schema(conn)
        df = cc_ingest(target, actor=user_key, source=f"claude-code:{file.filename}:{ingest_id}")
        new_rows, _ = insert_events(conn, df, staging=f"staging_{ingest_id.replace('-', '_')}")
        cost = float(df["native_cost_usd"].sum())
        # Preserve previously-set email if the upload omitted it (e.g., a
        # non-admin re-upload where get_user.email is still None for a corp
        # principal without a verified mail claim — defensive).
        if norm_email is None:
            prev = conn.execute(
                "SELECT email FROM users WHERE user_key = ? AND vendor = 'claude-code'",
                [user_key],
            ).fetchone()
            norm_email = prev[0] if prev else None
        # Preserve previously-set practice if non-admin upload didn't supply one.
        effective_practice = practice
        if not is_admin and not effective_practice:
            prev = conn.execute(
                "SELECT practice FROM users WHERE user_key = ? AND vendor = 'claude-code'",
                [user_key],
            ).fetchone()
            effective_practice = prev[0] if prev else None
        upsert_user(
            conn,
            user_key=user_key, display_name=display_name,
            vendor="claude-code", actor_id=f"claude-code:_:{user_key}",
            plan_type=plan_type, practice=effective_practice, email=norm_email,
        )
        record_ingest_run(
            conn, ingest_id=ingest_id, file_index=0,
            started_at=started, completed_at=datetime.now(),
            vendor="claude-code", file_name=file.filename, file_path=str(target),
            user_key=user_key, display_name=display_name,
            plan_type=plan_type, practice=effective_practice,
            rows_ingested=len(df), new_rows=new_rows,
            native_cost_usd=cost, status="success", error_msg=None,
        )
        pricing_refresh(conn)
        normalise(conn)
    return {
        "ingest_id": ingest_id, "rows": len(df), "new_rows": new_rows,
        "cost": cost, "self_service": not is_admin,
        "attributed_to": user_key,
    }


@app.post("/api/ingest/ccusage-consolidated")
@limiter.limit("10/minute")
async def ingest_ccusage_consolidated(
    request: Request,
    files: list[UploadFile] = File(...),
    email: str | None = Form(None),
    absorb: str = Form(""),
    plan_type: str | None = Form(None),  # None → preserve existing (or default 'max' for new)
    practice: str | None = Form(None),
    same_machine: bool = Form(True),  # True → most-complete merge; False → sum (diff machines)
) -> JSONResponse:
    """Consolidate a person's Claude usage from one-or-more `ccusage daily --json` files into
    a single email-attributed identity (`claude-code:_:<email>`), summing across files (one
    export per machine) and REPLACING that identity's data in the covered date range — so
    re-uploads never accumulate and mistakes are recoverable. Rejects `--group-by-project`.

    Self-service (any authenticated user): attribution is FORCED to the caller's own email;
    the `email`/`absorb` fields are ignored (a user cannot attribute to, or delete, anyone
    else). Admins may set `email` (upload on a teammate's behalf) and `absorb` (comma-separated
    old actor_ids to delete as part of a cleanup)."""
    auth_user = get_user(request)
    if auth_user.is_admin:
        email = (email or auth_user.email or "").strip().lower()
        absorb_actors = [a.strip() for a in (absorb or "").split(",") if a.strip()]
    else:
        if not auth_user.email:
            raise HTTPException(401, "your sign-in has no email; cannot attribute your usage")
        email = auth_user.email.strip().lower()
        absorb_actors = []  # never honour for non-admins
    if not email or "@" not in email:
        raise HTTPException(400, "a valid email is required (the identity to attribute to)")
    actor_id = f"claude-code:_:{email}"

    payloads, names = [], []
    _cc_cap = _upload_cap_bytes("AEUF_MAX_CCUSAGE_MB", 50)
    _agg_cap = _upload_cap_bytes("AEUF_MAX_CCUSAGE_TOTAL_MB", 200)  # across all files in one request
    if len(files) > 200:
        raise HTTPException(413, "too many files in one request (max 200)")
    _agg_total = 0
    for f in files:
        raw = await _read_upload_capped(f, _cc_cap)  # 413 over the per-file cap
        _agg_total += len(raw)
        if _agg_total > _agg_cap:
            raise HTTPException(413, f"combined upload exceeds the {_agg_cap >> 20} MB limit")
        try:
            payloads.append(json.loads(raw))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise HTTPException(400, f"{f.filename}: not valid JSON ({e})") from e
        names.append(f.filename)
    try:
        df = consolidate_ccusage(
            payloads, email=email, source=f"claude-code-consolidated:{email}",
            merge="max" if same_machine else "sum",
        )
    except CcusageSchemaError as e:
        raise HTTPException(400, f"consolidation rejected: {e}") from e

    rows_in = len(df)
    lo = df["event_date"].min().date().isoformat() if rows_in else None
    hi = df["event_date"].max().date().isoformat() if rows_in else None

    started = datetime.now()
    ingest_id = _new_ingest_id()
    conn = _get_rw_conn()
    deleted: dict[str, int] = {}
    warnings: list[str] = []
    new_rows = 0
    cost = 0.0
    try:
        ensure_events_schema(conn)
        ensure_identity_schema(conn)
        # Atomic: the absorb-delete + range-delete + insert must all-or-nothing, else an
        # insert failure after the deletes would lose data (DuckDB autocommits per statement).
        conn.execute("BEGIN TRANSACTION")
        try:
            # Absorb (delete) old mislabelled actors. Warn if any had data OUTSIDE the upload's
            # range — that history is removed and NOT refilled (the lose-Mar-Apr trap).
            for a in absorb_actors:
                if a == actor_id:
                    continue  # never delete the very identity we're writing
                n = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE vendor='claude-code' AND actor_id=?", [a]
                ).fetchone()[0]
                if not n:
                    warnings.append(f"absorb actor {a!r} had no rows (typo?)")
                    continue
                if lo is not None:
                    outside = conn.execute(
                        "SELECT COUNT(*) FROM events WHERE vendor='claude-code' AND actor_id=? AND "
                        "(CAST(event_date AS DATE) < CAST(? AS DATE) OR CAST(event_date AS DATE) > CAST(? AS DATE))",
                        [a, lo, hi],
                    ).fetchone()[0]
                    if outside:
                        warnings.append(
                            f"absorbed {a}: {outside} of {n} rows were OUTSIDE your upload range "
                            f"{lo}..{hi} and are now gone — ensure your files cover them"
                        )
                conn.execute("DELETE FROM events WHERE vendor='claude-code' AND actor_id=?", [a])
                deleted[a] = int(n)
            # Replace this identity's data within the covered range (idempotent re-upload).
            if rows_in:
                nrep = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE vendor='claude-code' AND actor_id=? "
                    "AND CAST(event_date AS DATE) BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)",
                    [actor_id, lo, hi],
                ).fetchone()[0]
                conn.execute(
                    "DELETE FROM events WHERE vendor='claude-code' AND actor_id=? "
                    "AND CAST(event_date AS DATE) BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)",
                    [actor_id, lo, hi],
                )
                if nrep:
                    deleted[f"{actor_id} (replaced {lo}..{hi})"] = int(nrep)
                new_rows, _ = insert_events(conn, df, staging=f"cons_{ingest_id.replace('-', '_')}")
                cost = float(df["native_cost_usd"].sum())
            # upsert_user is DELETE+INSERT (overwrites). PRESERVE the user's existing name /
            # practice / plan so a re-upload never silently wipes their BU or display name.
            prev = conn.execute(
                "SELECT display_name, practice, plan_type FROM users "
                "WHERE user_key = ? AND vendor = 'claude-code'", [email],
            ).fetchone()
            prev_name, prev_practice, prev_plan = prev if prev else (None, None, None)
            # Inherit the person's BU + name from ANY existing user_key sharing this SSO email
            # (e.g. their Copilot identity). Without this, a brand-new Claude key lands with no
            # practice and the person's Claude spend drops out of their business unit.
            kin = conn.execute(
                "SELECT MAX(practice), MAX(display_name) FROM users "
                "WHERE LOWER(email) = LOWER(?) AND vendor <> 'claude-code'", [email],
            ).fetchone()
            kin_practice, kin_name = (kin or (None, None))
            own_name = auth_user.name if (auth_user.email and email == auth_user.email.strip().lower()) else None
            eff_name = own_name or prev_name or kin_name or email
            eff_practice = practice or prev_practice or kin_practice
            eff_plan = plan_type or prev_plan or "max"
            upsert_user(
                conn, user_key=email, display_name=eff_name, vendor="claude-code",
                actor_id=actor_id, plan_type=eff_plan, practice=eff_practice, email=email,
            )
            record_ingest_run(
                conn, ingest_id=ingest_id, file_index=0,
                started_at=started, completed_at=datetime.now(),
                vendor="claude-code", file_name=", ".join(names) or "(none)",
                file_path=f"(consolidated: {len(names)} file(s))",
                user_key=email, display_name=eff_name, plan_type=eff_plan, practice=eff_practice,
                rows_ingested=rows_in, new_rows=new_rows, native_cost_usd=cost,
                status="success", error_msg="; ".join(warnings) or None,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        pricing_refresh(conn)
        normalise(conn)
    finally:
        conn.close()
    log.warning("CONSOLIDATED ccusage by admin=%s -> %s: %d rows from %s; deleted=%s; warnings=%s",
                get_user(request).email, email, rows_in, names, deleted, warnings)
    return JSONResponse({
        "status": "success", "attributed_to": email, "files": names,
        "rows": rows_in, "new_rows": new_rows, "cost": round(cost, 2),
        "deleted": deleted, "warnings": warnings,
    })


@app.get("/api/bootstrap")
def api_bootstrap(request: Request, period: str | None = None,
                  practice: str | None = None) -> JSONResponse:
    """JSON-only data feed (alternative to the in-HTML inline). Requires an
    authenticated principal; per-individual data is scoped to the caller's role
    (admin: all; bu_owner: own practice; viewer: self) — aggregates are org-wide."""
    user = get_user(request)  # 401 if no principal — never serve org data anonymously
    return JSONResponse(build_bootstrap_data(period=period, practice=practice, viewer=user))


@app.get("/api/periods")
def api_periods(request: Request) -> JSONResponse:
    """List every billing period (YYYY-MM) with data in the events table.
    Used by the period picker in the global nav."""
    get_user(request)  # require authentication
    with _ro_conn() as conn:
        return JSONResponse({"periods": list_periods(conn)})


@app.get("/api/comparison")
def api_comparison(request: Request) -> JSONResponse:
    """Per-period bill breakdown for the comparison view: every YYYY-MM in
    the data + a totals row. Reuses compute_bill so per-period overrides
    (consumed_aics_override, etc.) apply. Org-wide billing aggregate — visible
    to every authenticated role; requires authentication."""
    get_user(request)  # require authentication (aggregate data → no per-role scoping)
    with _ro_conn() as conn:
        periods = list_periods(conn)
        rows = []
        for p in periods:
            p_start, p_end = period_bounds(p["period"])
            b = billing_to_dict(compute_bill(conn, period_start=p_start, period_end=p_end))
            rows.append({"period": p["period"], **b, "events": p["events"]})
        # Roll-up across all periods (uses full window, no period filter).
        all_b = billing_to_dict(compute_bill(conn))
        return JSONResponse({"periods": rows, "all": all_b})


# ═════════════════════════════════════════════════════════════════════════════
# Admin API — users / files / pricing
# ═════════════════════════════════════════════════════════════════════════════
from pydantic import BaseModel, SecretStr  # noqa: E402

from aeuf.core.normalise import normalise as _normalise_events  # noqa: E402
from aeuf.core.pricing import ensure_pricing_schema_migration  # noqa: E402


@app.get("/api/admin/claude-labels", dependencies=[Depends(require_admin)])
def admin_claude_labels() -> JSONResponse:
    """List each Claude-Code label (actor) with a friendly name, events, spend, and date span —
    powers the 'tidy duplicate Claude labels' cleanup. Deleting one removes ONLY that label's
    Claude rows; Copilot is never touched (the delete is vendor-scoped)."""
    with _ro_conn() as conn:
        rows = conn.execute(
            "SELECT e.actor_id, COALESCE(MAX(u.display_name), e.actor_id) AS name, "
            "       COUNT(*) AS events, ROUND(SUM(e.native_cost_usd), 2) AS spend, "
            "       MIN(e.event_date) AS first_day, MAX(e.event_date) AS last_day, MAX(u.email) AS email "
            "FROM events e LEFT JOIN users u ON u.actor_id = e.actor_id "
            "WHERE e.vendor = 'claude-code' GROUP BY e.actor_id ORDER BY spend DESC NULLS LAST"
        ).fetchall()
        return JSONResponse({"labels": [
            {"actor_id": r[0], "name": r[1], "events": int(r[2]),
             "spend": float(r[3] or 0), "first_day": str(r[4]), "last_day": str(r[5]), "email": r[6]}
            for r in rows
        ]})


class ClaudeLabelDelete(BaseModel):
    actor_id: str


@app.post("/api/admin/claude-labels/delete", dependencies=[Depends(require_admin)])
@limiter.limit("10/minute")
def admin_delete_claude_label(request: Request, req: ClaudeLabelDelete) -> JSONResponse:
    """Delete ONE Claude-Code label's rows. Vendor-scoped: it can only ever touch
    `vendor='claude-code'`, so Copilot data is physically unaffected."""
    actor_id = (req.actor_id or "").strip()
    if not actor_id:
        raise HTTPException(400, "actor_id is required")
    conn = _get_rw_conn()
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM events WHERE vendor='claude-code' AND actor_id=?", [actor_id]
        ).fetchone()[0]
        conn.execute("DELETE FROM events WHERE vendor='claude-code' AND actor_id=?", [actor_id])
        # No pricing_refresh / normalise: a delete creates no rows that need pricing, and the
        # surviving rows keep their normalised cost (the dashboard re-aggregates from `events`
        # each load). The existing per-user delete omits them too — and pricing_refresh does a
        # LiteLLM *network* fetch that can blip and 500 a delete that should never need the net.
    except Exception as e:  # surface the real cause instead of a bare "internal error"
        log.exception("claude-label delete failed for %s", actor_id)
        raise HTTPException(500, f"delete failed: {e}") from e
    finally:
        conn.close()
    log.warning("CLAUDE LABEL DELETE by admin=%s: %s (%d events)",
                get_user(request).email, actor_id, n)
    return JSONResponse({"status": "success", "actor_id": actor_id, "events_deleted": int(n)})


class UserPatch(BaseModel):
    display_name: str | None = None
    plan_type:    str | None = None
    practice:     str | None = None
    email:        str | None = None  # empty string clears; null leaves unchanged
    # Optional vendor scope: when set (e.g. "claude-code"), the PATCH only
    # updates rows for that vendor. Used by the Admin → Users tab's Claude
    # plan editor — setting plan_type=max20 should only touch the Claude
    # row, never the Copilot row (which is always 'enterprise').
    vendor:       str | None = None


class PricingPatch(BaseModel):
    input_cost_per_token:          float | None = None
    output_cost_per_token:         float | None = None
    cache_read_cost_per_token:     float | None = None
    cache_creation_cost_per_token: float | None = None


class DiscountPatch(BaseModel):
    discount_pct: float    # e.g. 22.0 means 22% off the LiteLLM rate


@app.get("/api/admin/practice-coverage", dependencies=[Depends(require_admin)])
def admin_practice_coverage() -> JSONResponse:
    """Per-vendor breakdown of users with a business unit assigned vs none.

    Surfaces a stat the Cost Analysis page silently depends on: when
    most users have practice=NULL, the BU filter returns "No data"
    everywhere even though the events exist. The Admin → Users tab
    uses this to render a banner pointing the admin at People Sync.
    Returned shape: {vendor: {with_practice: int, no_practice: int,
    coverage_pct: float}}.
    """
    with _ro_conn() as conn:
        rows = conn.execute(
            """
            SELECT vendor,
                   SUM(CASE WHEN practice IS NOT NULL AND practice <> '' THEN 1 ELSE 0 END) AS with_practice,
                   SUM(CASE WHEN practice IS NULL OR practice = '' THEN 1 ELSE 0 END)       AS no_practice
            FROM users
            GROUP BY vendor
            """
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            vendor, withp, nop = r[0], int(r[1] or 0), int(r[2] or 0)
            total = withp + nop
            out[vendor] = {
                "with_practice": withp,
                "no_practice":   nop,
                "total":         total,
                "coverage_pct":  round(100 * withp / total, 1) if total else 0,
            }
        return JSONResponse({"vendors": out})


@app.get("/api/admin/users", dependencies=[Depends(require_admin)])
def admin_list_users(q: str = "", practice: str = "", limit: int = 1000) -> JSONResponse:
    """Canonical-user list — one row per actual person, NOT per user_key.

    Why: the Copilot CSV's actor_id is `copilot:<org>:<username>`, so the
    same human reporting under multiple orgs (or one with a blank org →
    `_` placeholder) produces multiple user_key rows pointing at the same
    person. The dashboard's unified_user_costs view already collapses them
    by email; this endpoint mirrors that grouping so the Admin → Users tab
    and the dashboard cards always show the same person count and spend.

    Grouping key: COALESCE(LOWER(email), user_key) — same canonical_user_key
    expression used by unified_user_costs. Users without an email collapse
    on their own user_key (no false-positive merges).

    Each canonical row carries an `underlying_keys` array listing every
    user_key that rolled up into it, so admin save/delete actions can
    propagate cleanly and the UI can show "appears under N rows" detail.
    """
    with _ro_conn() as conn:
        where = []
        params: list = []
        if q:
            where.append("(LOWER(u.display_name) LIKE ? OR LOWER(u.user_key) LIKE ?)")
            params += [f"%{q.lower()}%", f"%{q.lower()}%"]
        if practice:
            where.append("u.practice = ?")
            params.append(practice)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        rows = conn.execute(
            f"""
            SELECT
                -- canonical key: lowercased email if set, else user_key
                COALESCE(LOWER(u.email), u.user_key)             AS canonical_key,
                MAX(u.display_name)                              AS display_name,
                STRING_AGG(DISTINCT u.user_key, ',')             AS underlying_keys,
                STRING_AGG(DISTINCT u.vendor, ',')               AS vendors,
                STRING_AGG(DISTINCT u.plan_type || ' (' || u.vendor || ')', ', ') AS plans_full,
                MAX(u.practice)                                  AS practice,
                MAX(u.email)                                     AS email,
                -- Claude-vendor plan specifically (Pro/Max/Max20/API) — the
                -- only vendor whose plan is admin-editable today; Copilot is
                -- always 'enterprise'. NULL when the user has no Claude row.
                MAX(CASE WHEN u.vendor = 'claude-code' THEN u.plan_type END) AS plan_type_cc,
                COALESCE(SUM(e.native_cost_usd), 0)              AS spend_total,
                COUNT(e.source_row_hash)                         AS events,
                MIN(e.event_date)                                AS first_seen,
                MAX(e.event_date)                                AS last_seen
            FROM users u
            LEFT JOIN events e ON e.actor_id = u.actor_id AND e.vendor = u.vendor
            {clause}
            GROUP BY canonical_key
            ORDER BY spend_total DESC
            LIMIT {int(limit)}
            """,
            params,
        ).fetchall()
        out = [{
            "canonical_key":   r[0],
            "display_name":    r[1],
            "underlying_keys": (r[2] or "").split(",") if r[2] else [],
            "user_key":        (r[2] or "").split(",")[0] if r[2] else r[0],
            "vendors":         (r[3] or "").split(",") if r[3] else [],
            "plans":           r[4],
            "practice":        r[5],
            "email":           r[6],
            "plan_type_cc":    r[7],                # null if no Claude row
            "spend_total":     float(r[8] or 0),
            "events":          int(r[9] or 0),
            "first_seen":      str(r[10]) if r[10] else None,
            "last_seen":       str(r[11]) if r[11] else None,
        } for r in rows]
        return JSONResponse({"users": out})


@app.patch("/api/admin/users/{user_key}", dependencies=[Depends(require_admin)])
def admin_patch_user(user_key: str, patch: UserPatch) -> JSONResponse:
    with _rw_conn() as conn:
        # Update each vendor-row's editable fields.
        updates, params = [], []
        if patch.display_name is not None:
            updates.append("display_name = ?")
            params.append(patch.display_name)
        if patch.plan_type is not None:
            updates.append("plan_type = ?")
            params.append(patch.plan_type)
        if patch.practice is not None:
            updates.append("practice = ?")
            params.append(patch.practice)
        if patch.email is not None:
            # Empty string clears (NULL); otherwise lowercased + stripped to
            # keep cross-vendor collapse case-insensitive.
            normalised = patch.email.strip().lower() or None
            updates.append("email = ?")
            params.append(normalised)
        if not updates:
            return JSONResponse({"updated": 0})
        # Vendor scope (optional) — restrict the UPDATE to one vendor's rows.
        # Used by the Claude plan editor; plan_type=max20 must not bleed into
        # the Copilot row (which is always 'enterprise').
        vendor_clause = ""
        params.append(user_key)
        if patch.vendor:
            vendor_clause = " AND vendor = ?"
            params.append(patch.vendor)
        conn.execute(
            f"UPDATE users SET {', '.join(updates)} WHERE user_key = ?{vendor_clause}",
            params,
        )
        return JSONResponse({"updated": "ok"})


@app.delete("/api/admin/users/{user_key}", dependencies=[Depends(require_admin)])
def admin_delete_user(user_key: str, drop_events: bool = True) -> JSONResponse:
    with _rw_conn() as conn:
        if drop_events:
            conn.execute(
                "DELETE FROM events WHERE actor_id IN "
                "(SELECT actor_id FROM users WHERE user_key = ?)",
                [user_key],
            )
        conn.execute("DELETE FROM users WHERE user_key = ?", [user_key])
        return JSONResponse({"deleted": user_key, "events_dropped": bool(drop_events)})


# ── Canonical-user endpoints (PATCH + DELETE propagate to every underlying
#    user_key sharing the same email). Used by the grouped Admin → Users UI.
@app.patch("/api/admin/users/by-email/{email}", dependencies=[Depends(require_admin)])
def admin_patch_user_by_email(email: str, patch: UserPatch) -> JSONResponse:
    """Apply the patch to every users row whose email matches (case-insensitive).
    For grouped UI rows: when the admin edits the canonical Ada row, the
    patch propagates to all N underlying user_keys (one per Copilot org).
    """
    norm_email = (email or "").strip().lower()
    if not norm_email:
        raise HTTPException(400, "email path param is required")
    with _rw_conn() as conn:
        updates, params = [], []
        if patch.display_name is not None:
            updates.append("display_name = ?")
            params.append(patch.display_name)
        if patch.plan_type is not None:
            updates.append("plan_type = ?")
            params.append(patch.plan_type)
        if patch.practice is not None:
            updates.append("practice = ?")
            params.append(patch.practice)
        if patch.email is not None:
            normalised = patch.email.strip().lower() or None
            updates.append("email = ?")
            params.append(normalised)
        if not updates:
            return JSONResponse({"updated_rows": 0})
        # Vendor scope (optional) — see admin_patch_user; same semantics.
        vendor_clause = ""
        vendor_count_clause = ""
        count_params = [norm_email]
        params.append(norm_email)
        if patch.vendor:
            vendor_clause = " AND vendor = ?"
            vendor_count_clause = " AND vendor = ?"
            params.append(patch.vendor)
            count_params.append(patch.vendor)
        n_before = conn.execute(
            f"SELECT COUNT(*) FROM users WHERE LOWER(email) = ?{vendor_count_clause}",
            count_params,
        ).fetchone()[0]
        if n_before == 0:
            raise HTTPException(404, f"no users with email {norm_email!r}"
                                     f"{f' for vendor {patch.vendor!r}' if patch.vendor else ''}")
        conn.execute(
            f"UPDATE users SET {', '.join(updates)} WHERE LOWER(email) = ?{vendor_clause}",
            params,
        )
        return JSONResponse({"updated_rows": int(n_before)})


@app.delete("/api/admin/users/by-email/{email}", dependencies=[Depends(require_admin)])
def admin_delete_user_by_email(email: str, drop_events: bool = True) -> JSONResponse:
    """Delete every user row + its events for the given email. Propagates
    across all underlying user_keys, mirroring the grouped UI's intent that
    'delete Ada' wipes all her rows, not just one of N."""
    norm_email = (email or "").strip().lower()
    if not norm_email:
        raise HTTPException(400, "email path param is required")
    with _rw_conn() as conn:
        # Snapshot affected rows for the response + events drop
        user_rows = conn.execute(
            "SELECT user_key, actor_id FROM users WHERE LOWER(email) = ?",
            [norm_email],
        ).fetchall()
        if not user_rows:
            raise HTTPException(404, f"no users with email {norm_email!r}")
        events_dropped = 0
        if drop_events:
            actor_ids = [r[1] for r in user_rows]
            placeholders = ",".join(["?"] * len(actor_ids))
            n = conn.execute(
                f"SELECT COUNT(*) FROM events WHERE actor_id IN ({placeholders})",
                actor_ids,
            ).fetchone()[0]
            conn.execute(
                f"DELETE FROM events WHERE actor_id IN ({placeholders})",
                actor_ids,
            )
            events_dropped = int(n)
        conn.execute(
            "DELETE FROM users WHERE LOWER(email) = ?", [norm_email],
        )
        return JSONResponse({
            "deleted_users":   len(user_rows),
            "deleted_keys":    [r[0] for r in user_rows],
            "events_dropped":  events_dropped,
        })


@app.get("/api/admin/ingests", dependencies=[Depends(require_admin)])
def admin_list_ingests(limit: int = 200) -> JSONResponse:
    with _ro_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT ingest_id, file_index, started_at, completed_at,
                   vendor, file_name, file_path, user_key, display_name, plan_type, practice,
                   rows_ingested, new_rows, native_cost_usd, status, error_msg
            FROM ingest_runs
            ORDER BY started_at DESC
            LIMIT {int(limit)}
            """
        ).fetchall()
        out = [{
            "ingest_id": r[0], "file_index": r[1],
            "started_at": str(r[2]) if r[2] else None,
            "completed_at": str(r[3]) if r[3] else None,
            "vendor": r[4], "file_name": r[5], "file_path": r[6],
            "user_key": r[7], "display_name": r[8], "plan_type": r[9], "practice": r[10],
            "rows_ingested": int(r[11] or 0), "new_rows": int(r[12] or 0),
            "native_cost_usd": float(r[13] or 0),
            "status": r[14], "error_msg": r[15],
        } for r in rows]
        return JSONResponse({"ingests": out})


@app.delete("/api/admin/ingests/{ingest_id}", dependencies=[Depends(require_admin)])
def admin_delete_ingest(ingest_id: str) -> JSONResponse:
    """Delete every event whose source mentions this ingest_id, plus the ingest record."""
    with _rw_conn() as conn:
        events_deleted = conn.execute(
            "DELETE FROM events WHERE source LIKE ?", [f"%{ingest_id}%"]
        ).fetchall()
        conn.execute("DELETE FROM ingest_runs WHERE ingest_id = ?", [ingest_id])
        return JSONResponse({"deleted_ingest": ingest_id})


@app.get("/api/admin/pricing", dependencies=[Depends(require_admin)])
def admin_list_pricing() -> JSONResponse:
    with _ro_conn() as conn:
        rows = conn.execute(
            """
            SELECT vendor, model,
                   input_cost_per_token, output_cost_per_token,
                   cache_read_cost_per_token, cache_creation_cost_per_token,
                   original_input_cost_per_token, original_output_cost_per_token,
                   original_cache_read_cost_per_token, original_cache_creation_cost_per_token,
                   source_kind, discount_pct,
                   matched_litellm_key, source, updated_at
            FROM pricing
            ORDER BY vendor, model
            """
        ).fetchall()
        out = []
        for r in rows:
            out.append({
                "vendor": r[0], "model": r[1],
                "input_cost_per_token":          r[2],
                "output_cost_per_token":         r[3],
                "cache_read_cost_per_token":     r[4],
                "cache_creation_cost_per_token": r[5],
                "original_input_cost_per_token":          r[6],
                "original_output_cost_per_token":         r[7],
                "original_cache_read_cost_per_token":     r[8],
                "original_cache_creation_cost_per_token": r[9],
                "source_kind":         r[10] or "litellm",
                "discount_pct":        float(r[11] or 0),
                "matched_litellm_key": r[12],
                "source":              r[13],
                "updated_at":          str(r[14]) if r[14] else None,
            })
        return JSONResponse({"pricing": out})


@app.patch("/api/admin/pricing/{vendor}/{model:path}", dependencies=[Depends(require_admin)])
def admin_patch_pricing(vendor: str, model: str, patch: PricingPatch) -> JSONResponse:
    _validate_pricing_route(vendor, model)
    with _rw_conn() as conn:
        ensure_pricing_schema_migration(conn)
        updates, params = [], []
        for col in ("input_cost_per_token", "output_cost_per_token",
                    "cache_read_cost_per_token", "cache_creation_cost_per_token"):
            v = getattr(patch, col)
            if v is not None:
                updates.append(f"{col} = ?")
                params.append(float(v))
        if not updates:
            return JSONResponse({"updated": 0})
        updates += ["source_kind = ?", "discount_pct = ?", "updated_at = ?"]
        params  += ["manual", 0.0, datetime.now()]
        params  += [vendor, model]
        conn.execute(
            f"UPDATE pricing SET {', '.join(updates)} WHERE vendor = ? AND model = ?", params
        ).fetchall()
        # Auto-renormalise so events reflect the new rate immediately.
        _normalise_events(conn)
        return JSONResponse({"updated": "ok", "vendor": vendor, "model": model})


@app.post("/api/admin/pricing/{vendor}/{model:path}/reset", dependencies=[Depends(require_admin)])
def admin_pricing_reset(vendor: str, model: str) -> JSONResponse:
    """Reset a row back to the LiteLLM-fetched original rates."""
    _validate_pricing_route(vendor, model)
    with _rw_conn() as conn:
        conn.execute(
            """
            UPDATE pricing SET
                input_cost_per_token          = original_input_cost_per_token,
                output_cost_per_token         = original_output_cost_per_token,
                cache_read_cost_per_token     = original_cache_read_cost_per_token,
                cache_creation_cost_per_token = original_cache_creation_cost_per_token,
                source_kind = 'litellm',
                discount_pct = 0.0,
                updated_at  = ?
            WHERE vendor = ? AND model = ?
            """, [datetime.now(), vendor, model],
        )
        _normalise_events(conn)
        return JSONResponse({"reset": "ok"})


@app.post("/api/admin/pricing/refresh", dependencies=[Depends(require_admin)])
@limiter.limit("3/minute")
def admin_pricing_refresh(request: Request) -> JSONResponse:
    with _rw_conn() as conn:
        pricing_refresh(conn)
        _normalise_events(conn)
        return JSONResponse({"refreshed": "ok"})


@app.post("/api/admin/pricing/discount/{vendor}", dependencies=[Depends(require_admin)])
def admin_pricing_vendor_discount(vendor: str, patch: DiscountPatch) -> JSONResponse:
    """Apply an enterprise discount % to every LiteLLM-sourced row for `vendor`.
    Manual overrides are left untouched."""
    with _rw_conn() as conn:
        ensure_pricing_schema_migration(conn)
        disc = max(0.0, min(float(patch.discount_pct), 100.0))
        factor = 1.0 - disc / 100.0
        conn.execute(
            """
            UPDATE pricing SET
                input_cost_per_token          = COALESCE(original_input_cost_per_token, input_cost_per_token) * ?,
                output_cost_per_token         = COALESCE(original_output_cost_per_token, output_cost_per_token) * ?,
                cache_read_cost_per_token     = COALESCE(original_cache_read_cost_per_token, cache_read_cost_per_token) * ?,
                cache_creation_cost_per_token = COALESCE(original_cache_creation_cost_per_token, cache_creation_cost_per_token) * ?,
                source_kind  = 'discount',
                discount_pct = ?,
                updated_at   = ?
            WHERE vendor = ? AND source_kind != 'manual'
            """,
            [factor, factor, factor, factor, disc, datetime.now(), vendor],
        )
        _normalise_events(conn)
        return JSONResponse({"vendor": vendor, "discount_pct": disc})


# ── Licences config (admin editor) ──────────────────────────────────────────
class VendorLicenceUpdate(BaseModel):
    plan_label:                 str | None   = None
    monthly_fee_per_seat_usd:   float | None = None
    licence_count:              int   | None = None
    cost_per_aic_overage_usd:   float | None = None
    pool_promo:                 int   | None = None
    pool_standard:              int   | None = None
    consumed_aics_override:     float | None = None
    notes:                      str   | None = None


class PeriodOverrideUpdate(BaseModel):
    licence_count:              int   | None = None
    consumed_aics_override:     float | None = None


@app.get("/api/admin/licences", dependencies=[Depends(require_admin)])
def admin_get_licences() -> JSONResponse:
    """Return the full licences config (defaults + per-period overrides)."""
    return JSONResponse(load_billing_config())


@app.patch("/api/admin/licences/{vendor}", dependencies=[Depends(require_admin)])
def admin_patch_licence_defaults(vendor: str, patch: VendorLicenceUpdate) -> JSONResponse:
    """Update a vendor's *default* config. Per-period overrides go via the
    sibling endpoint."""
    cfg = load_billing_config()
    vendors = cfg.setdefault("vendors", {})
    v = vendors.setdefault(vendor, {"usage_model": {"pool_per_seat": {}}})
    if patch.plan_label is not None:
        v["plan_label"] = patch.plan_label
    if patch.monthly_fee_per_seat_usd is not None:
        v["monthly_fee_per_seat_usd"] = patch.monthly_fee_per_seat_usd
    if patch.licence_count is not None:
        v["licence_count"] = patch.licence_count
    if patch.notes is not None:
        v["notes"] = patch.notes
    um = v.setdefault("usage_model", {})
    if patch.cost_per_aic_overage_usd is not None:
        um["cost_per_aic_overage_usd"] = patch.cost_per_aic_overage_usd
    pool = um.setdefault("pool_per_seat", {})
    if patch.pool_promo is not None:
        pool["promo_through_2026_09_01"] = patch.pool_promo
    if patch.pool_standard is not None:
        pool["standard_after_2026_09_01"] = patch.pool_standard
    if patch.consumed_aics_override is not None:
        um["consumed_aics_override"] = patch.consumed_aics_override
    save_billing_config(cfg)
    return JSONResponse({"updated": vendor, "config": cfg})


@app.patch("/api/admin/licences/{vendor}/periods/{period}", dependencies=[Depends(require_admin)])
def admin_patch_licence_period(vendor: str, period: str, patch: PeriodOverrideUpdate) -> JSONResponse:
    """Set per-period overrides for a vendor. `period` is a YYYY-MM key."""
    cfg = load_billing_config()
    v = cfg.setdefault("vendors", {}).setdefault(vendor, {})
    periods = v.setdefault("periods", {})
    p = periods.setdefault(period, {})
    if patch.licence_count is not None:
        p["licence_count"] = patch.licence_count
    if patch.consumed_aics_override is not None:
        p["consumed_aics_override"] = patch.consumed_aics_override
    save_billing_config(cfg)
    return JSONResponse({"updated": f"{vendor}/{period}", "config": cfg})


@app.delete("/api/admin/licences/{vendor}/periods/{period}", dependencies=[Depends(require_admin)])
def admin_delete_licence_period(vendor: str, period: str) -> JSONResponse:
    """Remove a per-period override so the vendor defaults apply again."""
    cfg = load_billing_config()
    periods = ((cfg.get("vendors") or {}).get(vendor) or {}).get("periods") or {}
    periods.pop(period, None)
    save_billing_config(cfg)
    return JSONResponse({"deleted": f"{vendor}/{period}"})


# ── GitHub SAML identity sync ───────────────────────────────────────────────
# ── Sync-target authorization (confused-deputy guard, CWE-441) ──────────────
_SYNC_SLUG_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")  # \Z (not $) rejects trailing newline


def _validate_sync_slug(slug: str | None) -> str:
    """Constrain an org/enterprise slug to a safe charset. The slug is
    interpolated into the GitHub API URL PATH (the host is a fixed constant),
    so reject anything that could inject path/query segments (`/ ? # %` etc.)."""
    s = (slug or "").strip()
    if not _SYNC_SLUG_RE.match(s):
        raise HTTPException(400, "invalid org/enterprise slug — expected [A-Za-z0-9._-]")
    return s


def _sync_target_allowlist() -> set[str]:
    raw = os.environ.get("AEUF_GITHUB_ALLOWED_SLUGS", "")
    allowed = {s.strip().lower() for s in raw.split(",") if s.strip()}
    ent = (os.environ.get("AEUF_GITHUB_ENTERPRISE_SLUG") or "").strip().lower()
    if ent:
        allowed.add(ent)
    return allowed


def _authorize_sync_target(target: str, *, using_env_token: bool) -> None:
    """Bound the PRIVILEGED env/Key-Vault PAT to configured orgs/enterprises.

    Confused-deputy fix: when the request falls back to the server's own
    high-privilege credential (no token in the body), the org/enterprise it is
    aimed at MUST be allowlisted (AEUF_GITHUB_ALLOWED_SLUGS ∪
    AEUF_GITHUB_ENTERPRISE_SLUG) — otherwise an admin could point the server's
    PAT at an arbitrary org/enterprise it has no business reading. A request
    that supplies its OWN token may target anything that token authorizes
    (the admin's own credential — no privilege escalation through the server).
    """
    if not using_env_token:
        return
    if target.lower() not in _sync_target_allowlist():
        raise HTTPException(
            403,
            "sync target is not allowlisted for the server credential. Add it to "
            "AEUF_GITHUB_ALLOWED_SLUGS (or AEUF_GITHUB_ENTERPRISE_SLUG), or supply "
            "your own token in the request body.",
        )


class IdentitySyncRequest(BaseModel):
    scope:       str = "org"             # "org" or "enterprise"
    slug:        str                     # e.g. "acme-apac"
    token:       SecretStr | None = None  # if omitted, falls back to env var (masked in logs)


@app.post("/api/admin/sync/github-identities", dependencies=[Depends(require_admin)])
@limiter.limit("3/minute")
def admin_sync_github_identities(request: Request, req: IdentitySyncRequest) -> JSONResponse:
    """Pull (login → SSO email) mappings from GitHub SAML and stamp them on
    the users table. Once synced, the unified_user_costs view treats users
    sharing an email as one person across Copilot + Claude Code."""
    if req.scope not in ("org", "enterprise"):
        return JSONResponse({"error": "scope must be 'org' or 'enterprise'"}, status_code=400)
    slug = _validate_sync_slug(req.slug)
    body_token = req.token.get_secret_value() if req.token else None
    token = body_token or os.environ.get("AEUF_GITHUB_ADMIN_TOKEN")
    if not token:
        return JSONResponse(
            {"error": "no token: supply one in the request body or set "
                      "AEUF_GITHUB_ADMIN_TOKEN in the Container App env"},
            status_code=400,
        )
    _authorize_sync_target(slug, using_env_token=body_token is None)
    with _rw_conn() as conn:
        result = sync_github_identities(conn, scope=req.scope, slug=slug, token=token)
    return _sync_response(result)


class CopilotBillingSyncRequest(BaseModel):
    enterprise: str | None = None          # falls back to AEUF_GITHUB_ENTERPRISE_SLUG
    day:        str | None = None          # 'YYYY-MM-DD'; default = yesterday
    token:      SecretStr | None = None    # admin endpoint only; falls back to env (masked in logs)
    sync_licence_count: bool = False        # opt-in: rewrites licenses.yaml (drops comments)


def _resolve_sync_day(day_str: str | None) -> date:
    """'YYYY-MM-DD' or None (= yesterday). Raises ValueError on a bad string."""
    return date.fromisoformat(day_str) if day_str else (date.today() - timedelta(days=1))


def _run_copilot_billing_sync(
    *, token: str, enterprise: str, day: date, sync_licence_count: bool = False,
    pace_seconds: float = 0.0, skip_normalise: bool = False,
) -> dict:
    """Shared by the admin + cron endpoints: ingest a day of Copilot AI-credit usage
    via the API, optionally refresh the seat count, then pricing + normalise.

    The APP is the sole DuckDB writer: the store is on an SMB-mounted Azure File, so
    a separate job process must NEVER open it for writing (advisory locks aren't
    reliable over SMB). Both triggers therefore run this in-process."""
    with _rw_conn() as conn:
        result = ingest_copilot_billing_day(
            conn, token, enterprise=enterprise, day=day, pace_seconds=pace_seconds,
        )
        ok = result.get("status") in ("success", "partial")
        if sync_licence_count and ok:
            result["licence_count"] = sync_copilot_licence_count(conn, token, enterprise=enterprise)
        # `normalise` recomputes normalised_cost_usd across the WHOLE events table, so
        # doing it per day inside a range backfill rewrites every row once per day for
        # no benefit. The sweep passes skip_normalise and runs it once at the end.
        if ok and result.get("new_rows", 0) > 0 and not skip_normalise:
            try:
                pricing_refresh(conn)
                normalise(conn)
            except Exception as e:  # noqa: BLE001 — rows already committed
                result["normalise_warning"] = str(e)
    return result


@app.post("/api/admin/sync/copilot-billing", dependencies=[Depends(require_admin)])
@limiter.limit("3/minute")
def admin_sync_copilot_billing(request: Request, req: CopilotBillingSyncRequest) -> JSONResponse:
    """On-demand (admin UI): pull a day of per-user Copilot AI-credit usage from the
    GitHub enterprise billing API and upsert it. Token reads from
    AEUF_GITHUB_ADMIN_TOKEN (Key-Vault-backed) unless supplied in the body."""
    enterprise = req.enterprise or os.environ.get("AEUF_GITHUB_ENTERPRISE_SLUG")
    body_token = req.token.get_secret_value() if req.token else None
    token = body_token or os.environ.get("AEUF_GITHUB_ADMIN_TOKEN")
    if not enterprise:
        return JSONResponse({"error": "no enterprise: supply 'enterprise' or set AEUF_GITHUB_ENTERPRISE_SLUG"}, status_code=400)
    if not token:
        return JSONResponse({"error": "no token: supply 'token' or set AEUF_GITHUB_ADMIN_TOKEN"}, status_code=400)
    enterprise = _validate_sync_slug(enterprise)
    _authorize_sync_target(enterprise, using_env_token=body_token is None)
    try:
        day = _resolve_sync_day(req.day)
    except ValueError:
        return JSONResponse({"error": f"bad day {req.day!r}; expected YYYY-MM-DD"}, status_code=400)
    result = _run_copilot_billing_sync(
        token=token, enterprise=enterprise, day=day, sync_licence_count=req.sync_licence_count,
    )
    return _sync_response(result, ok=("success", "partial"))


# ── Range backfill ──────────────────────────────────────────────────────────
# Repairing a multi-week hole one click at a time is impractical, and the nightly
# catch-up repairs the trailing week unattended, but anything older, or a day that
# has exhausted its retry budget, needs an explicit sweep.
#
# It runs as a background task rather than inside the request: ~45 API calls per day
# times a month of days is minutes of work, far past the ingress timeout.
#
# ⚠️ The single-run guard below is process-local state. It is only sufficient because
# the app runs ONE uvicorn worker (Dockerfile has no --workers) inside ONE replica
# (infra/main.bicep `scale: { minReplicas: 1, maxReplicas: 1 }`). Add a worker or a
# replica and two sweeps can run at once, double-fetching from GitHub and interleaving
# writes into the same DuckDB. That constraint is currently documented in the bicep for
# an unrelated reason (the bu_role_mapping cache), so it must not be relaxed without
# moving this flag into the database. Given one event loop, `running` is set before the
# first await, which makes check-and-set atomic against a concurrent POST.
_BACKFILL_MAX_DAYS = 120
_BACKFILL_DAY_PACE_S = 1.0     # between days
_BACKFILL_USER_PACE_S = 0.15   # between per-user calls, inside a day

_backfill: dict[str, Any] = {
    "running": False, "started": None, "finished": None, "error": None,
    "start": None, "end": None, "total": 0, "done": 0, "skipped": 0, "results": [],
}


def _billing_days_already_good(conn, start: date, end: date) -> set[str]:
    """Days in [start, end] whose best attempt is a real `success` (rows landed).

    Deliberately excludes `partial` and zero-row `success`: both look done but are
    under-reported, and skipping them would leave the hole this sweep exists to fix.
    """
    try:
        rows = conn.execute(
            'SELECT period, status, "rows" FROM billing_sync_log '
            "WHERE kind = 'ai_credit_day' AND period >= ? AND period <= ?",
            [start.isoformat(), end.isoformat()],
        ).fetchall()
    except duckdb.CatalogException:
        # Table absent: nothing has ever synced, so nothing is already done. Any
        # OTHER error must propagate — silently returning an empty set would make
        # the sweep re-fetch every day, which is wasteful but safe; silently
        # returning a FULL set would skip everything, which is not.
        return set()
    good: set[str] = set()
    for period, status, rows_n in rows:
        if _billing_attempt_status(status, int(rows_n or 0)) == "success":
            good.add(period)
    return good


def _normalise_after_backfill() -> None:
    """Single pricing + normalise pass once the sweep's rows are all in."""
    with _rw_conn() as conn:
        pricing_refresh(conn)
        normalise(conn)


async def _run_backfill_range(
    *, token: str, enterprise: str, start: date, end: date, force: bool,
) -> None:
    try:
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        if not force:
            with _ro_conn() as conn:
                good = _billing_days_already_good(conn, start, end)
            before = len(days)
            days = [d for d in days if d.isoformat() not in good]
            _backfill["skipped"] = before - len(days)
        _backfill["total"] = len(days)
        landed = 0
        for d in days:
            result = await asyncio.to_thread(
                _run_copilot_billing_sync, token=token, enterprise=enterprise, day=d,
                pace_seconds=_BACKFILL_USER_PACE_S, skip_normalise=True,
            )
            _backfill["results"].append({
                "day": d.isoformat(), "status": result.get("status"),
                "users": result.get("users", 0), "new_rows": result.get("new_rows", 0),
                "error": result.get("error"),
            })
            landed += int(result.get("new_rows", 0) or 0)
            _backfill["done"] += 1
            await asyncio.sleep(_BACKFILL_DAY_PACE_S)
        # One pass for the whole sweep instead of one per day.
        if landed:
            await asyncio.to_thread(_normalise_after_backfill)
    except Exception as e:  # noqa: BLE001 — a crash must not wedge `running` forever
        log.warning("copilot billing backfill failed: %s", e)
        _backfill["error"] = str(e)
    finally:
        _backfill["running"] = False
        _backfill["finished"] = datetime.now(UTC).isoformat()


class CopilotBillingRangeRequest(BaseModel):
    enterprise: str | None = None
    start: str                             # 'YYYY-MM-DD', inclusive
    end:   str                             # 'YYYY-MM-DD', inclusive
    force: bool = False                    # also re-run days already recorded success
    token: SecretStr | None = None


@app.post("/api/admin/sync/copilot-billing/range", dependencies=[Depends(require_admin)])
@limiter.limit("2/minute")
async def admin_sync_copilot_billing_range(
    request: Request, req: CopilotBillingRangeRequest,
) -> JSONResponse:
    """Start a background sweep over [start, end], skipping days already ingested."""
    if _backfill["running"]:
        return JSONResponse(
            {"error": "a backfill is already running", "progress": _backfill}, status_code=409
        )
    enterprise = req.enterprise or os.environ.get("AEUF_GITHUB_ENTERPRISE_SLUG")
    body_token = req.token.get_secret_value() if req.token else None
    token = body_token or os.environ.get("AEUF_GITHUB_ADMIN_TOKEN")
    if not enterprise:
        return JSONResponse({"error": "no enterprise: supply 'enterprise' or set "
                                      "AEUF_GITHUB_ENTERPRISE_SLUG"}, status_code=400)
    if not token:
        return JSONResponse({"error": "no token: supply 'token' or set "
                                      "AEUF_GITHUB_ADMIN_TOKEN"}, status_code=400)
    enterprise = _validate_sync_slug(enterprise)
    _authorize_sync_target(enterprise, using_env_token=body_token is None)
    try:
        start, end = date.fromisoformat(req.start), date.fromisoformat(req.end)
    except ValueError:
        return JSONResponse({"error": "bad start/end; expected YYYY-MM-DD"}, status_code=400)
    if end < start:
        return JSONResponse({"error": "end is before start"}, status_code=400)
    span = (end - start).days + 1
    if span > _BACKFILL_MAX_DAYS:
        return JSONResponse(
            {"error": f"range is {span} days; max {_BACKFILL_MAX_DAYS}"}, status_code=400
        )

    _backfill.update(
        running=True, started=datetime.now(UTC).isoformat(), finished=None, error=None,
        start=start.isoformat(), end=end.isoformat(), total=0, done=0, skipped=0, results=[],
    )
    task = asyncio.create_task(_run_backfill_range(
        token=token, enterprise=enterprise, start=start, end=end, force=req.force,
    ))
    app.state.backfill_task = task
    return JSONResponse({"status": "started", "progress": _backfill}, status_code=202)


@app.get("/api/admin/sync/copilot-billing/range", dependencies=[Depends(require_admin)])
def admin_sync_copilot_billing_range_status() -> JSONResponse:
    """Progress of the current or most recent backfill (the POST returns immediately)."""
    return JSONResponse(_backfill)


# ── In-process nightly Copilot billing sync ─────────────────────────────────
# No external trigger, no cron secret, no Easy-Auth exclusion: the app is always-on
# (minReplicas=1), the sole DuckDB writer, and reads the token from Key Vault, so it
# schedules itself. Gated by AEUF_NIGHTLY_SYNC_ENABLED.
# NOTE: the old `_last_synced_day` high-water-mark helper is deliberately gone.
# Selecting max(period) WHERE status IN ('success','partial') is what made a failed
# day unrecoverable: the catch-up started after the newest success, so a hole below
# it was never revisited, and 'partial' counted as done while under-reporting spend.
# Gap detection is now a set difference; see `_billing_day_state` + `gap_days`.


def _nightly_sync_one(
    day: date, skip_normalise: bool = False, pace_seconds: float = 0.0,
) -> dict:
    """Run one day's sync in-process (the app is the sole writer)."""
    enterprise = os.environ.get("AEUF_GITHUB_ENTERPRISE_SLUG")
    token = os.environ.get("AEUF_GITHUB_ADMIN_TOKEN")
    if not enterprise or not token:
        return {"status": "error", "day": day.isoformat(),
                "error": "AEUF_GITHUB_ENTERPRISE_SLUG / AEUF_GITHUB_ADMIN_TOKEN not set"}
    return _run_copilot_billing_sync(
        token=token, enterprise=enterprise, day=day, skip_normalise=skip_normalise,
        pace_seconds=pace_seconds,
    )


# Trailing window the nightly repairs unattended. Deliberately much shorter than the
# manual sweep's _BACKFILL_MAX_DAYS (120): this runs every night without supervision,
# so it stays cheap, and anything older is an explicit human decision.
_CATCHUP_MAX_BACK = 7
_CATCHUP_MAX_ATTEMPTS = 3  # attempt-DAYS, not raw attempts; see _billing_day_state


def _billing_day_state(conn, start: date, end: date) -> tuple[set[date], dict[str, int]]:
    """(days that genuinely ingested, attempt-days per day) over [start, end].

    The budget counts DISTINCT CALENDAR DAYS on which an attempt was made, not raw
    attempts. Counting rows would let a handful of replica restarts inside one deploy
    window burn the whole budget for a merely transient failure within minutes, and
    would let an operator re-running a day by hand silently exhaust the nightly's
    budget as a side effect. Distinct days means "we have tried on N separate days",
    which is what the budget is actually trying to express.
    """
    try:
        rows = conn.execute(
            'SELECT period, status, "rows", synced_at FROM billing_sync_log '
            "WHERE kind = 'ai_credit_day' AND period >= ? AND period <= ?",
            [start.isoformat(), end.isoformat()],
        ).fetchall()
    except duckdb.CatalogException:
        return set(), {}
    good: set[date] = set()
    tried_on: dict[str, set[date]] = {}
    for period, status, n_rows, synced_at in rows:
        if synced_at is not None:
            when = synced_at.date() if hasattr(synced_at, "date") else None
            if when is not None:
                tried_on.setdefault(period, set()).add(when)
        if _billing_attempt_status(status, int(n_rows or 0)) == "success":
            good.add(date.fromisoformat(period))
    return good, {p: len(days) for p, days in tried_on.items()}


async def _catch_up_gaps(reason: str) -> None:
    """Re-run every un-ingested day in the trailing window.

    Runs at startup AND after each nightly tick, because a hole on a stable
    deployment would otherwise wait for the next restart, which can be weeks.

    Days that keep failing are abandoned after `_CATCHUP_MAX_ATTEMPTS`: a day failing
    for a permanent reason (a 403 on one seat, say) would otherwise re-fetch every
    seat every night forever. Abandoned days stay visible on the coverage board and
    are repairable with the range backfill, which ignores this cap because a human
    asked for it explicitly.
    """
    # Claim the same flag the manual backfill uses, so exclusion is symmetric: the
    # POST at /api/admin/sync/copilot-billing/range checks this too and will 409
    # rather than fetch the same days and interleave writes on top of a live sweep.
    if _backfill["running"]:
        log.info("%s: skipped, another sync is running", reason)
        return
    _backfill["running"] = True
    try:
        last_expected = last_expected_day(datetime.now(UTC), nightly_hour_utc())
        start = last_expected - timedelta(days=_CATCHUP_MAX_BACK - 1)
        with _ro_conn() as conn:
            ingested, tried_on = _billing_day_state(conn, start, last_expected)
        candidates = gap_days(ingested, last_expected=last_expected,
                              max_back=_CATCHUP_MAX_BACK)
        days, abandoned = [], []
        for d in candidates:
            (abandoned if tried_on.get(d.isoformat(), 0) >= _CATCHUP_MAX_ATTEMPTS
             else days).append(d)
        if abandoned:
            # Loud, because the board cannot yet distinguish "still being retried"
            # from "automation gave up"; these need a forced range backfill.
            log.warning(
                "%s: giving up on %d day(s) after %d attempt-days, manual backfill "
                "required: %s", reason, len(abandoned), _CATCHUP_MAX_ATTEMPTS,
                ", ".join(d.isoformat() for d in abandoned),
            )
        if not days:
            log.info("%s: no repairable gaps in the last %d days", reason, _CATCHUP_MAX_BACK)
            return
        log.info("%s: repairing %d day(s): %s", reason, len(days),
                 ", ".join(d.isoformat() for d in days))
        landed = 0
        for d in days:
            # Paced like the manual backfill. Bursts of authenticated requests are
            # what trip GitHub's secondary rate limit, and an unpaced sweep is ~45
            # calls per day across the window: the repair would risk causing the
            # very failure it exists to fix.
            result = await asyncio.to_thread(
                _nightly_sync_one, d, True, _BACKFILL_USER_PACE_S,
            )
            landed += int(result.get("new_rows", 0) or 0)
            log.info("%s %s: %s", reason, d, result)
            await asyncio.sleep(_BACKFILL_DAY_PACE_S)
        # One pass for the sweep rather than one per day: normalise rewrites the
        # whole events table.
        if landed:
            await asyncio.to_thread(_normalise_after_backfill)
        log.info("%s: done, %d day(s) run, %d new row(s)", reason, len(days), landed)
    except Exception as e:  # noqa: BLE001 — a bad sweep must never kill the loop
        log.warning("%s failed: %s", reason, e)
    finally:
        _backfill["running"] = False


async def _nightly_scheduler_loop() -> None:
    """Daily at AEUF_NIGHTLY_SYNC_HOUR_UTC, repair every un-ingested day in the
    trailing window. Yesterday is simply the newest such day, so the routine sync and
    the gap repair are one code path. Blocking ingestion runs in a thread so the event
    loop stays free."""
    hour = nightly_hour_utc()
    log.info("nightly copilot sync scheduler started (fires %02d:00 UTC)", hour)
    await _catch_up_gaps("startup catch-up")
    while True:
        await asyncio.sleep(seconds_until_hour(hour, datetime.now(UTC)))
        await _catch_up_gaps("nightly sync")


def _log_scheduler_exit(task: asyncio.Task) -> None:
    """Surface a silent scheduler death: a create_task'd loop that raises otherwise only
    logs on GC, and the nightly would stop with no signal."""
    if task.cancelled():
        return  # expected on shutdown
    exc = task.exception()
    if exc is not None:
        log.error("nightly scheduler task crashed: %r", exc)
    else:
        log.warning("nightly scheduler task exited unexpectedly (the loop should run forever)")


@app.on_event("startup")
async def _start_nightly_scheduler() -> None:
    if not nightly_enabled():
        log.info("nightly copilot sync disabled (set AEUF_NIGHTLY_SYNC_ENABLED=true to enable)")
        return
    task = asyncio.create_task(_nightly_scheduler_loop())
    task.add_done_callback(_log_scheduler_exit)
    app.state.nightly_task = task


@app.on_event("shutdown")
async def _stop_nightly_scheduler() -> None:
    task = getattr(app.state, "nightly_task", None)
    if task:
        task.cancel()


@app.get("/api/admin/sync/github-identities/log", dependencies=[Depends(require_admin)])
def admin_sync_log(limit: int = 25) -> JSONResponse:
    """Most-recent identity sync runs (audit trail).

    `limit` is clamped to [1, 200]; defends against `?limit=999999` rendering
    the entire audit log into JSON for a malicious-admin (or just a typo).
    """
    safe_limit = max(1, min(int(limit), 200))
    with _ro_conn() as conn:
        rows = conn.execute(
            "SELECT sync_id, started_at, completed_at, source, scope, target_slug, "
            "       fetched, matched, updated, status, error_msg "
            "FROM identity_sync_log "
            "ORDER BY started_at DESC LIMIT ?",
            [safe_limit],
        ).fetchall()
        return JSONResponse({"runs": [{
            "sync_id":      r[0],
            "started_at":   str(r[1]) if r[1] else None,
            "completed_at": str(r[2]) if r[2] else None,
            "source":       r[3], "scope": r[4], "target_slug": r[5],
            "fetched": int(r[6] or 0), "matched": int(r[7] or 0),
            "updated": int(r[8] or 0), "status": r[9], "error_msg": r[10],
        } for r in rows]})


# Best-outcome precedence when a day was synced more than once (a failed nightly
# followed by a manual re-run): the day is as good as its best attempt. `empty`
# outranks `error` (the call worked) but loses to `partial` (which has real rows).
_BILLING_STATUS_RANK = {"error": 1, "empty": 2, "partial": 3, "success": 4}
# States that mean "this day's spend is wrong or absent". `pending` and
# `out-of-range` are deliberately excluded: neither is a defect, and counting them
# would keep the banner permanently red and train the operator to ignore it.
_BILLING_BAD_STATES = ("missing", "error", "partial", "empty", "unknown")


def _billing_attempt_status(status: str, rows: int) -> str:
    """Effective per-attempt state.

    A run that raised nothing but wrote no rows is recorded `success` by
    `ingest_copilot_billing_day` (github_billing.py:248-262) even though the day has no
    data. Reporting that as green would hide exactly the outage this view exists to
    catch: a token that silently lost enterprise scope returns empty arrays, not a 403.
    """
    if status not in _BILLING_STATUS_RANK and status != "success":
        return "unknown"
    if status == "success" and rows <= 0:
        return "empty"
    return status


@app.get("/api/admin/sync/copilot-billing/log", dependencies=[Depends(require_admin)])
def admin_billing_sync_log(limit: int = 50, days: int = 60) -> JSONResponse:
    """Copilot billing sync runs + per-day coverage.

    `billing_sync_log` is the only record of which days actually ingested and why one
    failed, and nothing surfaced it before. The nightly now repairs gaps in the trailing
    week automatically, but a day that keeps failing is abandoned after a few attempts
    and anything older is never revisited, so this stays the way to spot both.

    Coverage distinguishes four non-defect states from real gaps so the view stays
    trustworthy: `pending` (not due yet), `out-of-range` (before the first ever sync),
    against `missing` (due, never ingested) and `empty` (ran, returned nothing).
    """
    safe_limit = max(1, min(int(limit), 200))
    safe_days = max(1, min(int(days), 365))
    now = datetime.now(UTC)
    window_end = now.date() - timedelta(days=1)
    window_start = window_end - timedelta(days=safe_days - 1)
    last_expected = last_expected_day(now, nightly_hour_utc())

    with _ro_conn() as conn:
        try:
            runs = conn.execute(
                'SELECT synced_at, enterprise, period, "users", "rows", new_rows, status, error '
                "FROM billing_sync_log WHERE kind = 'ai_credit_day' "
                # period tiebreaks: a range backfill writes many rows in the same
                # second, which would otherwise list in arbitrary order.
                "ORDER BY synced_at DESC, period DESC LIMIT ?",
                [safe_limit],
            ).fetchall()
            # Bounded to the window: the table grows a row per day per run forever,
            # each carrying an error blob, and we only ever render `safe_days` cells.
            attempts = conn.execute(
                'SELECT period, status, error, "rows" FROM billing_sync_log '
                "WHERE kind = 'ai_credit_day' AND period >= ? ORDER BY synced_at",
                [window_start.isoformat()],
            ).fetchall()
            # Cheap aggregate (no blobs) so a day before the first ever sync can be
            # told apart from a day that should have ingested and did not.
            first_ever = conn.execute(
                "SELECT min(period) FROM billing_sync_log WHERE kind = 'ai_credit_day'"
            ).fetchone()[0]
        except duckdb.CatalogException:
            # Table absent: nothing has ever synced on this DB. Not an error.
            runs, attempts, first_ever = [], [], None
        except Exception as e:  # noqa: BLE001 — a broken DB must not read as "no data"
            log.warning("billing sync log read failed: %s", e)
            return JSONResponse(
                {"error": f"could not read billing_sync_log: {e}"}, status_code=503
            )

    best: dict[str, tuple[int, str, str | None]] = {}
    for period, status, error, rows in attempts:
        eff = _billing_attempt_status(status, int(rows or 0))
        rank = _BILLING_STATUS_RANK.get(eff, 0)
        if period not in best or rank > best[period][0]:
            best[period] = (rank, eff, error)

    coverage = []
    for i in range(safe_days - 1, -1, -1):
        d = window_end - timedelta(days=i)
        key = d.isoformat()
        if key in best:
            _, status, error = best[key]
        elif first_ever is None or key < first_ever:
            status, error = "out-of-range", None   # predates any ingest
        elif d > last_expected:
            status, error = "pending", None        # nightly not due yet
        else:
            status, error = "missing", None
        coverage.append({"day": key, "status": status, "error": error})

    counts: dict[str, int] = {}
    for c in coverage:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    return JSONResponse({
        "runs": [{
            "synced_at": str(r[0]) if r[0] else None,
            "enterprise": r[1], "day": r[2],
            "users": int(r[3] or 0), "rows": int(r[4] or 0), "new_rows": int(r[5] or 0),
            "status": _billing_attempt_status(r[6], int(r[4] or 0)), "error": r[7],
        } for r in runs],
        "coverage": coverage,
        "summary": {
            "days": safe_days,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "last_expected": last_expected.isoformat(),
            # Nested so DB-derived status names can never shadow a window field.
            "by_status": counts,
            "needs_attention": sum(counts.get(s, 0) for s in _BILLING_BAD_STATES),
        },
    })


# ── Member-CSV identity import (no GitHub PAT path) ─────────────────────────
@app.post("/api/admin/import/identity-csv", dependencies=[Depends(require_admin)])
@limiter.limit("10/minute")
async def admin_import_identity_csv(
    request: Request,
    file: UploadFile = File(...),
) -> JSONResponse:
    """Upload an exported GitHub member CSV (login,email rows) and stamp
    matching Copilot users' email column. Same end result as the SAML sync,
    no PAT required — the CSV is the export GitHub offers from Enterprise
    Settings → Members.
    """
    ingest_id = f"members-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    upload_dir = UPLOAD_ROOT / ingest_id
    upload_dir.mkdir(parents=True, exist_ok=True)
    target = _safe_upload_target(upload_dir, file.filename)
    # Admin-only member CSV (login,email rows) — generous cap, streamed to disk.
    await _save_upload_capped(file, target, _upload_cap_bytes("AEUF_MAX_UPLOAD_MB", 2048))
    with _rw_conn() as conn:
        result = sync_identities_from_file(conn, path=target, slug=file.filename or "member-csv-upload")
    return _sync_response(result)


# ── Graph email → department → practice sync (no PAT path) ──────────────────
class GraphPracticeSyncRequest(BaseModel):
    dry_run: bool = False


@app.post("/api/admin/sync/graph-practices", dependencies=[Depends(require_admin)])
@limiter.limit("3/minute")
def admin_sync_graph_practices(
    request: Request, req: GraphPracticeSyncRequest
) -> JSONResponse:
    """Fetch each emailed user's Entra `department` via Microsoft Graph, map
    to a practice via the `department_to_practice` table, stamp `users.practice`
    where it's NULL. Manual assignments are never overwritten.

    Credentials come from the Container App env (AEUF_ENTRA_CLIENT_ID,
    AEUF_ENTRA_TENANT_ID, AEUF_ENTRA_CLIENT_SECRET). Refuses with 400 if any
    are missing — surfaces which one rather than failing cryptically inside
    the Graph token call.
    """
    tenant = os.environ.get("AEUF_ENTRA_TENANT_ID")
    client_id = os.environ.get("AEUF_ENTRA_CLIENT_ID")
    client_secret = os.environ.get("AEUF_ENTRA_CLIENT_SECRET")
    missing = [
        name for name, v in (
            ("AEUF_ENTRA_TENANT_ID", tenant),
            ("AEUF_ENTRA_CLIENT_ID", client_id),
            ("AEUF_ENTRA_CLIENT_SECRET", client_secret),
        ) if not v
    ]
    if missing:
        return JSONResponse(
            {"error": f"missing credential(s) in Container App env: {', '.join(missing)}"},
            status_code=400,
        )
    with _rw_conn() as conn:
        mapping = dept_practice_store.load_mapping(conn)
        result = sync_practices_from_graph(
            conn,
            tenant_id=tenant,
            client_id=client_id,
            client_secret=client_secret,
            mapping=mapping,
            apply=not req.dry_run,
        )
    return _sync_response(result)


# ── BU role mapping (email → practice) CRUD ─────────────────────────────────
class BuRoleMappingPatch(BaseModel):
    email:    str
    practice: str


def _known_practice_slugs(conn) -> set[str]:
    """All practice slugs currently in the practices table. Used to reject
    upserts pointing at a non-existent practice — a typo'd practice slug
    silently default-denies the bu_owner, which is hard to debug."""
    return {r[0] for r in conn.execute("SELECT name FROM practices").fetchall()}


@app.get("/api/admin/bu-roles", dependencies=[Depends(require_admin)])
def admin_bu_roles_list() -> JSONResponse:
    with _ro_conn() as conn:
        rows = bu_role_mapping_store.list_mappings(conn)
        return JSONResponse({"mappings": [
            _stringify_ts(r, "created_at", "updated_at") for r in rows
        ]})


@app.post("/api/admin/bu-roles", dependencies=[Depends(require_admin)])
def admin_bu_roles_upsert(patch: BuRoleMappingPatch) -> JSONResponse:
    with _rw_conn() as conn:
        known = _known_practice_slugs(conn)
        if known and patch.practice.strip().lower() not in known:
            raise HTTPException(
                400,
                f"unknown practice {patch.practice!r}; valid: {sorted(known)}",
            )
        try:
            bu_role_mapping_store.upsert_mapping(conn, patch.email, patch.practice)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return JSONResponse({"upserted": patch.email.strip().lower()})


@app.delete("/api/admin/bu-roles/{email}", dependencies=[Depends(require_admin)])
def admin_bu_roles_delete(email: str) -> JSONResponse:
    with _rw_conn() as conn:
        removed = bu_role_mapping_store.delete_mapping(conn, email)
        if removed == 0:
            raise HTTPException(404, f"no mapping for {email!r}")
        return JSONResponse({"deleted": email.strip().lower()})


# ── Department → practice mapping CRUD ──────────────────────────────────────
class DepartmentMappingPatch(BaseModel):
    department:    str
    practice_slug: str


@app.get("/api/admin/department-mappings", dependencies=[Depends(require_admin)])
def admin_dept_mappings_list() -> JSONResponse:
    with _ro_conn() as conn:
        rows = dept_practice_store.list_mappings(conn)
        return JSONResponse({"mappings": [
            _stringify_ts(r, "created_at", "updated_at") for r in rows
        ]})


@app.post("/api/admin/department-mappings", dependencies=[Depends(require_admin)])
def admin_dept_mappings_upsert(patch: DepartmentMappingPatch) -> JSONResponse:
    with _rw_conn() as conn:
        known = _known_practice_slugs(conn)
        if known and patch.practice_slug.strip().lower() not in known:
            raise HTTPException(
                400,
                f"unknown practice_slug {patch.practice_slug!r}; valid: {sorted(known)}",
            )
        try:
            dept_practice_store.upsert_mapping(
                conn, patch.department, patch.practice_slug,
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return JSONResponse({"upserted": patch.department.strip().lower()})


@app.delete("/api/admin/department-mappings", dependencies=[Depends(require_admin)])
def admin_dept_mappings_delete(department: str) -> JSONResponse:
    """Delete by `?department=...` query param, not a path segment.

    Path-param delete (the obvious shape) doesn't work for department names
    containing `/` because Starlette doesn't URL-decode `%2F` in path
    segments — `Engineering/IT` would never match the route. Query-param
    delete sidesteps the encoding rule entirely.
    """
    with _rw_conn() as conn:
        removed = dept_practice_store.delete_mapping(conn, department)
        if removed == 0:
            raise HTTPException(404, f"no mapping for department {department!r}")
        return JSONResponse({"deleted": department.strip().lower()})


# ── Practices CRUD — N managers per practice via practice_managers table ────
class PracticeManagersPatch(BaseModel):
    emails: list[str]  # atomic replace of the full list; empty list clears


# Slug shape: lower-case alphanumerics + hyphens, must start alphanumeric,
# 1–50 chars. Mirrors the URL-safe slugs already in data/practices.csv. The
# slug is immutable once created (it is the FK that users.practice points at).
_PRACTICE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,49}$")


class PracticeCreate(BaseModel):
    slug:         str
    display_name: str
    colour:       str | None = None


class PracticePatch(BaseModel):
    # Both optional; only provided non-null fields are updated. The slug
    # itself is NEVER patchable — renaming would orphan every users.practice
    # row that points at the old slug.
    display_name: str | None = None
    colour:       str | None = None


@app.get("/api/admin/practices", dependencies=[Depends(require_admin)])
def admin_practices_list() -> JSONResponse:
    """List every practice with its current managers list (zero-or-more emails)
    + other admin-relevant fields. Drives the Practices admin tab. Practices
    themselves are seeded from data/practices.csv via ensure_identity_schema's
    one-time migration; this endpoint is read + edit only (no create/delete
    yet — practice slugs are referenced from too many places to safely delete
    from the UI). Managers are loaded from the practice_managers join table.
    """
    with _ro_conn() as conn:
        # Single query: LEFT JOIN to pick up zero-manager practices too.
        rows = conn.execute(
            "SELECT p.name, p.display_name, p.colour, p.owner_name, "
            "       pm.manager_email "
            "FROM practices p "
            "LEFT JOIN practice_managers pm ON pm.practice_slug = p.name "
            "ORDER BY p.display_name, pm.manager_email"
        ).fetchall()
        # Fold the join back into one-row-per-practice with a managers list.
        out: dict[str, dict] = {}
        for slug, display, colour, owner, mgr in rows:
            if slug not in out:
                out[slug] = {
                    "slug": slug, "display_name": display, "colour": colour,
                    "owner_name": owner, "managers": [],
                }
            if mgr:
                out[slug]["managers"].append(mgr)
        return JSONResponse({"practices": list(out.values())})


# ── DANGER zone: typed-confirm full-data wipe ───────────────────────────────
_DANGER_RESET_PHRASE = "WIPE_ALL_DATA"  # client must echo this literally


class DangerResetRequest(BaseModel):
    confirm: str   # must equal _DANGER_RESET_PHRASE
    scope:   str   # "events" | "users" | "ingest_log" | "all"


@app.post("/api/admin/danger/reset", dependencies=[Depends(require_admin)])
@limiter.limit("3/minute")
def admin_danger_reset(request: Request, req: DangerResetRequest) -> JSONResponse:
    """Wipe selected tables. Admin-only, rate-limited, typed-confirm.

    Scopes:
      events      — DELETE FROM events (rows preserved in users, mappings, etc.)
      copilot     — DELETE only copilot rows (keep claude-code data + config)
      claude-code — DELETE only claude-code rows (keep copilot data + config)
      users       — DELETE FROM users AND events (events join on user actor_id)
      ingest_log  — DELETE FROM ingest_runs + identity_sync_log
      all         — events + users + ingest_log + uploads dir contents

    The vendor-scoped deletes exist so a hash-scheme rebuild can re-ingest the
    org-wide copilot data WITHOUT touching the per-user (often unrecoverable)
    claude-code data — re-hash that in place via /api/admin/migrate/rehash-claude.

    The typed `confirm` field defends against accidental fat-finger calls
    (the client MUST send the literal string \"WIPE_ALL_DATA\"). Practices,
    bu_role_mapping, department_to_practice, pricing are NEVER touched —
    those are admin-curated config, not ingested data.
    """
    if req.confirm != _DANGER_RESET_PHRASE:
        raise HTTPException(
            400,
            f"confirm field must equal {_DANGER_RESET_PHRASE!r} — refusing destructive op",
        )
    scope = req.scope.strip().lower()
    # Vendor-scoped deletes use the canonical vendor strings; 'claude_code' aliases the hyphen form.
    vendor_scopes = {"copilot": "copilot", "claude-code": "claude-code", "claude_code": "claude-code"}
    valid_scopes = ("events", "users", "ingest_log", "all", *vendor_scopes)
    if scope not in valid_scopes:
        raise HTTPException(400, f"invalid scope {scope!r}; must be one of {', '.join(valid_scopes)}")

    conn = _get_rw_conn()
    counts: dict[str, int] = {}
    try:
        if scope in vendor_scopes:
            vendor = vendor_scopes[scope]
            n = conn.execute("SELECT COUNT(*) FROM events WHERE vendor = ?", [vendor]).fetchone()[0]
            conn.execute("DELETE FROM events WHERE vendor = ?", [vendor])
            counts[f"events:{vendor}"] = int(n)
        if scope in ("events", "users", "all"):
            n = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            conn.execute("DELETE FROM events")
            counts["events"] = int(n)
        if scope in ("users", "all"):
            n = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            conn.execute("DELETE FROM users")
            counts["users"] = int(n)
        if scope in ("ingest_log", "all"):
            n = conn.execute("SELECT COUNT(*) FROM ingest_runs").fetchone()[0]
            conn.execute("DELETE FROM ingest_runs")
            counts["ingest_runs"] = int(n)
            n = conn.execute("SELECT COUNT(*) FROM identity_sync_log").fetchone()[0]
            conn.execute("DELETE FROM identity_sync_log")
            counts["identity_sync_log"] = int(n)
        if scope == "all":
            # Best-effort wipe of the uploads scratch dir; missing dir is fine.
            try:
                import shutil
                if UPLOAD_ROOT.exists():
                    shutil.rmtree(UPLOAD_ROOT)
                    UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
                    counts["uploads_dir"] = 1
            except OSError as e:
                log.warning("danger reset: uploads dir cleanup failed: %s", e)
    finally:
        conn.close()
    log.warning(
        "DANGER RESET executed: scope=%s by admin=%s counts=%s",
        scope, get_user(request).email, counts,
    )
    return JSONResponse({"scope": scope, "deleted": counts})


@app.post("/api/admin/migrate/rehash-claude", dependencies=[Depends(require_admin)])
@limiter.limit("3/minute")
def admin_rehash_claude(request: Request) -> JSONResponse:
    """Re-hash existing claude-code events to the current (v2) scheme IN PLACE, preserving
    the per-user data (no re-upload needed). Deterministic + idempotent. Stamps claude-code
    as v2 so the hash-scheme banner clears for that vendor. Use this instead of wiping when
    the ccusage data can't be re-collected; copilot uses delete + re-ingest instead."""
    from aeuf.adapters import claude_code
    from aeuf.core.store import stamp_vendor_scheme
    with _rw_conn() as conn:
        updated = claude_code.rehash_canonical_rows(conn)
        stamp_vendor_scheme(conn, claude_code.VENDOR)
        remaining = check_events_hash_scheme(conn)
    log.warning(
        "REHASH claude-code executed by admin=%s: %d rows re-hashed to v2 (project='' assumed)",
        get_user(request).email, updated,
    )
    return JSONResponse({
        "status": "success",
        "rehashed": updated,
        "hash_scheme_warning": remaining,
        "note": "re-hashed assuming project='' (standard ccusage --json; NOT --group-by-project)",
    })


@app.put("/api/admin/practices/{slug}/managers", dependencies=[Depends(require_admin)])
def admin_practices_replace_managers(slug: str, patch: PracticeManagersPatch) -> JSONResponse:
    """Atomic replace of the full manager list for one practice.

    Body: `{"emails": ["sandra@example.com", "lesley@example.com"]}`.
    Empty list clears all managers (practice still exists; just has zero
    leaders for the chain walk — same effect as never setting one).

    Atomicity matters because the UI shows the list as chips and the user
    expects a save to reflect EXACTLY what they typed, not a diff against
    server state. Truncate + insert keeps the contract simple.
    """
    # Normalise: lowercase, strip, deduplicate, drop blanks
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in patch.emails:
        email = (raw or "").strip().lower()
        if email and email not in seen:
            seen.add(email)
            cleaned.append(email)
    with _rw_conn() as conn:
        existing = conn.execute(
            "SELECT 1 FROM practices WHERE name = ?", [slug],
        ).fetchone()
        if not existing:
            raise HTTPException(404, f"no practice with slug {slug!r}")
        conn.execute(
            "DELETE FROM practice_managers WHERE practice_slug = ?", [slug],
        )
        if cleaned:
            conn.executemany(
                "INSERT INTO practice_managers (practice_slug, manager_email) "
                "VALUES (?, ?)",
                [(slug, e) for e in cleaned],
            )
        return JSONResponse({"slug": slug, "managers": cleaned})


@app.post("/api/admin/practices", dependencies=[Depends(require_admin)])
def admin_practices_create(body: PracticeCreate) -> JSONResponse:
    """Create a new business unit (practice). Net-new-org onboarding path.

    The slug becomes the PK (`practices.name`) and is what `users.practice`
    references, so it is validated tightly and is immutable thereafter.
    409 if a practice with that slug already exists. `owner_name` is left
    NULL — managers are set separately via the /managers endpoint.

    No cache invalidation needed: the bootstrap reads `practices` fresh on
    every page render, and the department_to_practice / bu_role_mapping
    caches key on department/email (not on practice rows), so adding a
    practice row never staleness those caches.
    """
    slug = body.slug.strip().lower()
    if not _PRACTICE_SLUG_RE.match(slug):
        raise HTTPException(
            400,
            f"invalid slug {body.slug!r}; must match {_PRACTICE_SLUG_RE.pattern} "
            "(lower-case letters, digits, hyphens; 1–50 chars; no leading hyphen)",
        )
    display_name = body.display_name.strip()
    if not display_name:
        raise HTTPException(400, "display_name must not be empty")
    colour = (body.colour or "").strip() or None
    with _rw_conn() as conn:
        existing = conn.execute(
            "SELECT 1 FROM practices WHERE name = ?", [slug],
        ).fetchone()
        if existing:
            raise HTTPException(409, f"a business unit with slug {slug!r} already exists")
        conn.execute(
            "INSERT INTO practices (name, display_name, colour, owner_name) "
            "VALUES (?, ?, ?, NULL)",
            [slug, display_name, colour],
        )
        return JSONResponse({"created": slug})


@app.patch("/api/admin/practices/{slug}", dependencies=[Depends(require_admin)])
def admin_practices_update(slug: str, body: PracticePatch) -> JSONResponse:
    """Edit a business unit's display_name and/or colour. 404 if absent.

    The slug (`practices.name`) is deliberately NOT updatable here — it is
    the FK target for `users.practice`, so renaming it would orphan users.
    Only the non-null provided fields are changed. Returns the updated row.
    """
    sets: list[str] = []
    params: list[object] = []
    if body.display_name is not None:
        display_name = body.display_name.strip()
        if not display_name:
            raise HTTPException(400, "display_name must not be empty")
        sets.append("display_name = ?")
        params.append(display_name)
    if body.colour is not None:
        sets.append("colour = ?")
        params.append(body.colour.strip() or None)
    with _rw_conn() as conn:
        existing = conn.execute(
            "SELECT 1 FROM practices WHERE name = ?", [slug],
        ).fetchone()
        if not existing:
            raise HTTPException(404, f"no business unit with slug {slug!r}")
        if sets:
            conn.execute(
                f"UPDATE practices SET {', '.join(sets)} WHERE name = ?",
                [*params, slug],
            )
        row = conn.execute(
            "SELECT name, display_name, colour, owner_name "
            "FROM practices WHERE name = ?",
            [slug],
        ).fetchone()
        return JSONResponse({
            "slug": row[0], "display_name": row[1],
            "colour": row[2], "owner_name": row[3],
        })


@app.delete("/api/admin/practices/{slug}", dependencies=[Depends(require_admin)])
def admin_practices_delete(slug: str) -> JSONResponse:
    """Delete a business unit — GUARDED against orphaning users.

    `users.practice` references the slug. If any user is still assigned to
    this practice, refuse with 409 and an actionable message (do NOT delete);
    the admin must reassign those users first. When zero users reference it,
    delete its practice_managers rows then the practices row.
    """
    with _rw_conn() as conn:
        existing = conn.execute(
            "SELECT 1 FROM practices WHERE name = ?", [slug],
        ).fetchone()
        if not existing:
            raise HTTPException(404, f"no business unit with slug {slug!r}")
        in_use = conn.execute(
            "SELECT COUNT(*) FROM users WHERE practice = ?", [slug],
        ).fetchone()[0]
        if in_use > 0:
            # 409 with a structured body the UI surfaces verbatim. Returned
            # as a JSONResponse (not HTTPException) so the body shape is
            # exactly {error, users, message}, not FastAPI's {detail}.
            return JSONResponse(
                status_code=409,
                content={
                    "error": "in_use",
                    "users": int(in_use),
                    "message": (
                        f"{int(in_use)} user(s) are assigned to this business unit "
                        "— reassign them first."
                    ),
                },
            )
        conn.execute(
            "DELETE FROM practice_managers WHERE practice_slug = ?", [slug],
        )
        conn.execute("DELETE FROM practices WHERE name = ?", [slug])
        return JSONResponse({"deleted": slug})
