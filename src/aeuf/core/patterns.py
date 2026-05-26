"""Optimisation-pattern detectors.

Sibling to ``capabilities.py`` (model swap engine) and ``forecast.py``
(simulator levers). Detectors answer "what are we doing right now that
the R1–R6 simulator could help with?" — they emit findings against
the canonical events table that the Forecaster page can render as
evidence beside each R-toggle.

Each finding is tagged with one of the practice groups defined in
``forecast.PracticeGroup`` (taxonomy adopted from Microsoft's AI
Engineering Coach, MIT — see ``vendor/AI-Engineering-Coach/README.md``).
We only ship detectors that compute cleanly off the canonical
daily-aggregate schema; anything needing per-request text, tool
lists, or reasoning-effort labels is deferred until AEUF carries a
per-request event tier.

Detectors:
    - ``cache-hit-starvation``    (context-management) — evidence for R2/R3
    - ``frontier-overreliance``   (tool-mastery)       — evidence for R1
    - ``model-concentration``     (tool-mastery)       — evidence for R1

Scope: detectors aggregate across every row visible to the period
filter — no per-actor or per-practice breakdown. They are NOT
strictly "org-wide" when a practice filter is active upstream; they
follow whatever the caller's ``period_clause`` + ``period_params``
admit. See ``server.build_bootstrap_data`` for the caller side.

Failure mode: a missing ``events`` table (fresh / test DB) yields an
empty findings list. Never raise from a detector — the bootstrap path
must stay 200-OK even with no ingested data.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

import duckdb
import yaml

from aeuf.dashboard.lib.forecast import PracticeGroup

log = logging.getLogger("aeuf.patterns")

# Narrowed to the severities our detectors actually emit. Coach has a
# wider spectrum but AEUF's three detectors are all advisory (medium) or
# informational (low). Add new severities here only when a detector
# needs to escalate, and update the JS whitelist (``ALLOWED_SEVERITIES``
# in ``design_app/static/forecaster.html``) plus the ``.obs-item.sev-*``
# CSS rules in lockstep. The two surfaces are hand-mirrored today; the
# R2 follow-up is to make them derived from a single server-emitted
# array. See ``docs/captures/project/*-r2.md`` finding M4.
Severity = Literal["low", "medium"]


@dataclass(frozen=True)
class Finding:
    """One detector triggering — emitted to the client as a dict."""

    id: str                  # stable slug, e.g. "cache-hit-starvation"
    name: str                # human-readable
    group: PracticeGroup
    severity: Severity
    related_codes: tuple[str, ...]  # R-codes this is evidence for
    headline: str            # short trigger sentence with the key numbers
    evidence: dict           # structured numbers for the UI

    def to_dict(self) -> dict:
        return {
            "id":            self.id,
            "name":          self.name,
            "group":         self.group,
            "severity":      self.severity,
            "related_codes": list(self.related_codes),
            "headline":      self.headline,
            "evidence":      self.evidence,
        }


# ─── Thresholds ────────────────────────────────────────────────────────
# Sourced from the AI Engineering Coach defaults where applicable; tuned
# down where AEUF's daily-aggregate schema lacks the per-request signal
# (e.g. min-input-tokens applies to a daily row, not a single request).

# cache-hit-starvation: org-wide cache read ratio below this triggers.
# Coach's per-request rule uses 0.10; we keep the same floor.
#
# IMPORTANT semantic difference vs Coach: in Coach, ``promptTokens`` is the
# TOTAL input context size INCLUDING the cached portion, so hit-rate is
# ``cacheReadTokens / promptTokens``. In AEUF (and ccusage, and Anthropic's
# API), ``input_tokens`` is the FRESH input only — ``cache_read_tokens`` is
# disjoint. Hit-rate must therefore be computed against the SUM. See vault
# lesson ``2026-05-26_aeuf-input-cache-tokens-disjoint``.
CACHE_HIT_MIN_RATIO = 0.10
# Minimum total prompt-volume to avoid triggering on tiny accounts. Applies
# to ``input_tokens + cache_read_tokens`` (the actual prompt size the model
# saw), not raw ``input_tokens`` (which can be a tiny fraction once cache
# is warm).
CACHE_HIT_MIN_PROMPT_TOKENS = 5_000_000

# frontier-overreliance: share of Claude-Code spend on frontier-tier
# models. Coach's model-overreliance uses 0.8 top-model share; the
# capability-aware variant (which we use) is more honest for R1 advice.
#
# Spend floor calibrated to the AEUF synthetic dataset (~$11K classified
# Claude-Code spend over the 1-month window). $1,000 is roughly an order
# of magnitude below "real signal" and an order of magnitude above the
# noise floor a single-day-of-Opus would produce. Adjust upward once real
# customer data lands and a meaningful-sample threshold emerges.
FRONTIER_MIN_SHARE = 0.80
FRONTIER_MIN_SPEND_USD = 1_000.0
# classified-majority guard — when most spend is on models the capability
# catalog can't classify, the "frontier-share" headline is misleading.
# Suppress the finding until the catalog covers the dominant models.
FRONTIER_MIN_CLASSIFIED_RATIO = 0.50

# model-concentration: classic Coach model-overreliance for any vendor.
# Triggers when top model > 80% AND < 3 distinct models seen. Spend floor
# matches frontier-overreliance for consistency — see comment above.
TOP_MODEL_MAX_SHARE = 0.80
TOP_MODEL_MIN_DISTINCT = 3
MODEL_CONCENTRATION_MIN_SPEND_USD = 1_000.0


def _period_predicate(period_clause: str | None, period_params: list | None) -> tuple[str, list]:
    """Default to no-op when the caller didn't supply a period filter."""
    if period_clause and period_params:
        return f" AND {period_clause}", list(period_params)
    return "", []


# ─── Detectors ─────────────────────────────────────────────────────────

def detect_cache_hit_starvation(
    conn: duckdb.DuckDBPyConnection,
    *,
    period_clause: str | None = None,
    period_params: list | None = None,
) -> Finding | None:
    """Trigger when Claude-Code prompt cache hit rate is starved.

    Aggregates across the rows the caller's period filter admits —
    no per-actor / per-practice breakdown. Hit-rate is
    ``cache_read / (fresh_input + cache_read)``, the share of total
    prompt volume served from cache. ``input_tokens`` in AEUF's
    schema is the FRESH portion only (ccusage / Anthropic API
    convention); cache reads are disjoint, not a subset. Low hit-rate
    means every long prompt is paying full price for context the model
    has already seen — exactly what R2 (compaction discipline) and R3
    (cache TTL awareness) address.
    """
    extra, extra_params = _period_predicate(period_clause, period_params)
    sql = f"""
        SELECT
            COALESCE(SUM(input_tokens), 0)      AS fresh_total,
            COALESCE(SUM(cache_read_tokens), 0) AS cache_total
        FROM events
        WHERE vendor = 'claude-code'{extra}
    """
    try:
        row = conn.execute(sql, extra_params).fetchone()
    except duckdb.CatalogException:
        return None
    if not row:
        return None
    fresh_total = int(row[0] or 0)
    cache_total = int(row[1] or 0)
    prompt_total = fresh_total + cache_total
    if prompt_total < CACHE_HIT_MIN_PROMPT_TOKENS:
        return None
    ratio = cache_total / prompt_total if prompt_total else 0.0
    if ratio >= CACHE_HIT_MIN_RATIO:
        return None
    return Finding(
        id="cache-hit-starvation",
        name="Prompt cache starvation",
        group="context-management",
        severity="medium",
        related_codes=("R2", "R3"),
        headline=(
            f"Only {ratio:.0%} of Claude-Code prompt volume came from cache "
            f"(threshold {CACHE_HIT_MIN_RATIO:.0%}). Long prompts are paying "
            f"full price for context the model has already seen."
        ),
        evidence={
            "fresh_input_tokens": fresh_total,
            "cache_read_tokens":  cache_total,
            "prompt_total_tokens": prompt_total,
            "cache_hit_ratio":    round(ratio, 4),
            "threshold":          CACHE_HIT_MIN_RATIO,
        },
    )


def detect_frontier_overreliance(
    conn: duckdb.DuckDBPyConnection,
    *,
    period_clause: str | None = None,
    period_params: list | None = None,
) -> Finding | None:
    """Trigger when frontier-tier models carry > 80% of Claude-Code spend.

    Uses the capability catalog's tier classification. Models the catalog
    can't classify are tracked separately: if the unclassified share is
    too large (< 50% classified), the "frontier-share" headline would be
    misleading and we suppress instead of cite. Aggregates across whatever
    the caller's period filter admits — no per-actor breakdown.
    """
    try:
        from aeuf.core.capabilities import CapabilityCatalog
        catalog = CapabilityCatalog.load_cached()
    except (FileNotFoundError, yaml.YAMLError, ValueError) as exc:
        log.warning("frontier-overreliance: catalog load failed (%s)", exc)
        return None

    # Build a model-string → tier map by reading distinct models off events,
    # then resolving each through the catalog's alias index. Track classified
    # vs unclassified separately so the classified-majority guard can fire.
    extra, extra_params = _period_predicate(period_clause, period_params)
    try:
        rows = conn.execute(
            f"""
            SELECT model, COALESCE(SUM(native_cost_usd), 0) AS spend
            FROM events
            WHERE vendor = 'claude-code'{extra}
            GROUP BY model
            """,
            extra_params,
        ).fetchall()
    except duckdb.CatalogException:
        return None

    classified = 0.0
    frontier = 0.0
    unclassified = 0.0
    for model_name, spend in rows:
        s = float(spend or 0.0)
        m = catalog.lookup(model_name)
        if m is None:
            unclassified += s
            continue
        classified += s
        if m.tier == "frontier":
            frontier += s

    grand_total = classified + unclassified
    if classified < FRONTIER_MIN_SPEND_USD:
        return None
    # Classified-majority guard — when most spend is on models the catalog
    # can't classify, "X% of *classified* spend is frontier" is misleading.
    classified_ratio = classified / grand_total if grand_total else 0.0
    if classified_ratio < FRONTIER_MIN_CLASSIFIED_RATIO:
        return None
    share = frontier / classified if classified else 0.0
    if share < FRONTIER_MIN_SHARE:
        return None
    return Finding(
        id="frontier-overreliance",
        name="Frontier-tier overreliance",
        group="tool-mastery",
        severity="medium",
        related_codes=("R1",),
        headline=(
            f"{share:.0%} of classified Claude-Code spend uses frontier-tier "
            f"models. Most tasks would tolerate a workhorse-tier swap — see "
            f"the R1 capability panel for per-model suggestions."
        ),
        evidence={
            "frontier_spend_usd":     round(frontier, 2),
            "classified_spend_usd":   round(classified, 2),
            "unclassified_spend_usd": round(unclassified, 2),
            "frontier_share":         round(share, 4),
            "classified_ratio":       round(classified_ratio, 4),
            "threshold":              FRONTIER_MIN_SHARE,
        },
    )


def detect_model_concentration(
    conn: duckdb.DuckDBPyConnection,
    *,
    period_clause: str | None = None,
    period_params: list | None = None,
) -> Finding | None:
    """Coach's ``model-overreliance``: one model dominates the mix.

    Top model > 80% of Claude-Code spend AND fewer than 3 distinct
    models seen across the period filter. Differs from
    frontier-overreliance: this catches the "we only ever pick one
    model" pattern even when that model is the right tier. Evidence
    that R1's routing advice has room to land.
    """
    extra, extra_params = _period_predicate(period_clause, period_params)
    try:
        rows = conn.execute(
            f"""
            SELECT model, COALESCE(SUM(native_cost_usd), 0) AS spend
            FROM events
            WHERE vendor = 'claude-code'{extra}
            GROUP BY model
            ORDER BY spend DESC
            """,
            extra_params,
        ).fetchall()
    except duckdb.CatalogException:
        return None
    if not rows:
        return None
    total = sum(float(r[1] or 0.0) for r in rows)
    if total < MODEL_CONCENTRATION_MIN_SPEND_USD:
        return None
    top_model, top_spend = rows[0][0], float(rows[0][1] or 0.0)
    top_share = top_spend / total if total else 0.0
    distinct = len(rows)
    if top_share < TOP_MODEL_MAX_SHARE or distinct >= TOP_MODEL_MIN_DISTINCT:
        return None
    return Finding(
        id="model-concentration",
        name="Single-model concentration",
        group="tool-mastery",
        severity="low",
        related_codes=("R1",),
        headline=(
            f"{top_share:.0%} of Claude-Code spend goes to one model "
            f"({top_model!r}) across only {distinct} distinct model(s). "
            f"Different tasks benefit from different models."
        ),
        evidence={
            "top_model":     top_model,
            "top_share":     round(top_share, 4),
            "distinct_models": distinct,
            "total_spend_usd": round(total, 2),
            "max_share_threshold":   TOP_MODEL_MAX_SHARE,
            "min_distinct_threshold": TOP_MODEL_MIN_DISTINCT,
        },
    )


# ─── Runner ────────────────────────────────────────────────────────────

# Registered in order so the UI can render findings deterministically.
DETECTORS = (
    detect_cache_hit_starvation,
    detect_frontier_overreliance,
    detect_model_concentration,
)


def detect_patterns(
    conn: duckdb.DuckDBPyConnection,
    *,
    period_clause: str | None = None,
    period_params: list | None = None,
) -> list[dict]:
    """Run every detector and return the triggered findings as JSON dicts.

    Detectors that don't trigger return None and are filtered out — the
    client only ever sees positive evidence. Detectors that raise log
    a warning and are skipped; never propagate up to the bootstrap path.
    """
    out: list[dict] = []
    for fn in DETECTORS:
        try:
            finding = fn(conn, period_clause=period_clause, period_params=period_params)
        except Exception as exc:  # pragma: no cover — defensive
            log.warning("detector %s raised (%s) — skipping", fn.__name__, exc)
            continue
        if finding is not None:
            out.append(finding.to_dict())
    return out
