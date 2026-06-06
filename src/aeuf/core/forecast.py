"""Forecaster — projects forward cost under tool-mix + optimisation scenarios.

Two cost views per scenario:
  - API-equivalent (USD) = total per-token cost as if everyone paid pure API rates
  - Actual paid (USD)    = subscription fees + overage (for plans) + API spend (for api-tier)

Forecast model (intentionally simple for v1):
  - Baseline 30-day spend per vendor is the reference run-rate.
  - The tool-mix slider re-allocates the COMBINED total between vendors at dollar parity
    (i.e. assumes the same total workload, just executed via different tools).
  - Each optimisation toggle reduces that vendor's spend by its applied savings %.
  - Compounding is MULTIPLICATIVE: combined savings = 1 - Π(1 - s_i).

The user-facing copy on the Forecaster page explains these assumptions so they're not
hidden in code comments.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# Practice-group taxonomy borrowed from Microsoft's AI Engineering Coach
# (MIT, github.com/microsoft/AI-Engineering-Coach). Coach's full taxonomy
# has five buckets: prompt-quality, session-hygiene, code-review,
# tool-mastery, context-management. AEUF's R1–R6 only currently land in
# three of those (tool-mastery, context-management, session-hygiene) —
# the other two (prompt-quality, code-review) need per-request text /
# review-pass signals that AEUF's daily-aggregate canonical row doesn't
# carry. The narrow type below reflects what is REACHABLE today rather
# than what Coach defines, so the UI never has to render an empty bucket.
# Expand back to the full five once a per-request event tier lands and
# new R-toggles can be authored against it. See
# vendor/AI-Engineering-Coach/README.md for the lineage.
PracticeGroup = Literal[
    "session-hygiene",
    "tool-mastery",
    "context-management",
]


@dataclass(frozen=True)
class Optimisation:
    code: str
    label: str
    short: str               # one-line description shown in the toggle
    default_savings: float   # 0.0–1.0
    applies_to: Literal["copilot", "claude-code", "all"]
    practice_group: PracticeGroup


# Defaults derived from the research note (midpoints of the documented ranges).
OPTIMISATIONS: tuple[Optimisation, ...] = (
    Optimisation("R1", "Model routing Opus → Sonnet/Haiku",
                 "Default to Sonnet; reserve Opus for hard reasoning. Largest single lever.",
                 0.30, "claude-code", "tool-mastery"),
    Optimisation("R2", "Context discipline + /compact",
                 "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=70; deny-list build dirs; explicit /compact.",
                 0.15, "claude-code", "context-management"),
    Optimisation("R3", "5-min TTL awareness",
                 "Tighten session cadence to keep cache warm during bursty work.",
                 0.10, "claude-code", "context-management"),
    Optimisation("R4", "Output filtering",
                 "BASH_MAX_OUTPUT_LENGTH, MAX_MCP_OUTPUT_TOKENS, pre-grep logs.",
                 0.07, "claude-code", "tool-mastery"),
    Optimisation("R5", "Effort + thinking discipline",
                 "/effort low|medium for routine work; disable thinking for non-reasoning.",
                 0.07, "claude-code", "tool-mastery"),
    Optimisation("R6", "/clear between unrelated tasks",
                 "Stop carrying irrelevant context across task switches.",
                 0.05, "claude-code", "session-hygiene"),
)

# Subscription fee per user per month (USD).
PLAN_PRICE_PER_MONTH: dict[str, float | None] = {
    "pro":        20.0,
    "max":        100.0,
    "max20":      200.0,
    "api":        None,        # pure usage-based; falls back to API-equivalent
    "enterprise": 39.0,         # GitHub Copilot Enterprise default seat price
}

# Copilot overage estimate as a fraction of API-equivalent. Synthetic data showed
# net_amount = ~3% of gross_amount; we use 5% as a conservative planning default.
COPILOT_OVERAGE_FRACTION_DEFAULT = 0.05


def compound_savings(savings_list: list[float]) -> float:
    """Multiplicative compounding: returns the combined savings fraction (0.0–1.0)."""
    multiplier = 1.0
    for s in savings_list:
        s = max(0.0, min(s, 1.0))
        multiplier *= 1 - s
    return 1 - multiplier


def _actual_paid(
    copilot_30d: float,
    cc_30d: float,
    cc_plan_counts: dict[str, int],
    copilot_user_count: int,
    horizon_months: float,
    copilot_overage_fraction: float,
) -> float:
    # Claude Code: subscription fees per plan, plus API-equivalent for the api-tier users
    cc_total_users = max(sum(cc_plan_counts.values()), 1)
    cc_subscription_per_month = sum(
        (PLAN_PRICE_PER_MONTH[plan] or 0.0) * count
        for plan, count in cc_plan_counts.items()
        if plan in PLAN_PRICE_PER_MONTH and PLAN_PRICE_PER_MONTH[plan] is not None
    )
    api_users = cc_plan_counts.get("api", 0)
    api_share = api_users / cc_total_users
    cc_api_part = cc_30d * api_share * horizon_months
    cc_actual = cc_subscription_per_month * horizon_months + cc_api_part

    # Copilot: per-seat fee + overage estimate
    copilot_seat = copilot_user_count * (PLAN_PRICE_PER_MONTH["enterprise"] or 0.0) * horizon_months
    copilot_overage = copilot_30d * copilot_overage_fraction * horizon_months
    copilot_actual = copilot_seat + copilot_overage

    return cc_actual + copilot_actual


def forecast(
    *,
    baseline_copilot_30d: float,
    baseline_cc_30d: float,
    cc_user_count: int,
    cc_plan_counts: dict[str, int],
    copilot_user_count: int,
    horizon_days: int,
    copilot_share: float,
    selected_savings: list[tuple[Optimisation, float]],
    copilot_overage_fraction: float = COPILOT_OVERAGE_FRACTION_DEFAULT,
) -> dict:
    """Run one forecast.

    Returns dict with baseline/scenario cost views and the underlying factors.
    """
    horizon_months = horizon_days / 30.0
    baseline_total_30d = baseline_copilot_30d + baseline_cc_30d

    # Baseline (no mix shift, no optimisations)
    baseline_api_equiv = baseline_total_30d * horizon_months
    baseline_actual = _actual_paid(
        baseline_copilot_30d, baseline_cc_30d, cc_plan_counts,
        copilot_user_count, horizon_months, copilot_overage_fraction,
    )

    # Scenario: re-allocate by mix
    sc_copilot_30d = baseline_total_30d * copilot_share
    sc_cc_30d      = baseline_total_30d * (1 - copilot_share)

    # Compound optimisations per vendor
    cp_opts = [s for o, s in selected_savings if o.applies_to in ("copilot", "all")]
    cc_opts = [s for o, s in selected_savings if o.applies_to in ("claude-code", "all")]
    cp_savings = compound_savings(cp_opts)
    cc_savings = compound_savings(cc_opts)

    sc_copilot_30d *= 1 - cp_savings
    sc_cc_30d      *= 1 - cc_savings

    scenario_api_equiv = (sc_copilot_30d + sc_cc_30d) * horizon_months
    scenario_actual = _actual_paid(
        sc_copilot_30d, sc_cc_30d, cc_plan_counts,
        copilot_user_count, horizon_months, copilot_overage_fraction,
    )

    return {
        "horizon_days":           horizon_days,
        "horizon_months":         horizon_months,
        "baseline_copilot_30d":   baseline_copilot_30d,
        "baseline_cc_30d":        baseline_cc_30d,
        "scenario_copilot_30d":   sc_copilot_30d,
        "scenario_cc_30d":        sc_cc_30d,
        "baseline_api_equiv":     baseline_api_equiv,
        "baseline_actual":        baseline_actual,
        "scenario_api_equiv":     scenario_api_equiv,
        "scenario_actual":        scenario_actual,
        "copilot_savings":        cp_savings,
        "cc_savings":             cc_savings,
        "copilot_share":          copilot_share,
        "cc_user_count":          cc_user_count,
        "copilot_user_count":     copilot_user_count,
    }
