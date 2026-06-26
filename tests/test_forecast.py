"""Forecast model invariants — the headline feature's math must stay correct.

These lock in the properties verified during the OSS-readiness review:
- multiplicative optimisation compounding,
- dollar-parity conservation (mix re-allocation never changes API-equivalent),
- the identity property (mix == observed split + no optimisations → scenario == baseline),
- the per-plan / per-seat "actual paid" decomposition.

The static UI mirror (design_app/static/assets/forecast.js) implements the same
math; keep the two in sync (AGENTS.md §Forecast model).
"""
import pytest

from aeuf.core.forecast import Optimisation, compound_savings, forecast

CC = Optimisation("R1", "l", "s", 0.30, "claude-code", "tool-mastery")
CC2 = Optimisation("R2", "l", "s", 0.15, "claude-code", "context-management")
CP = Optimisation("X", "l", "s", 0.20, "copilot", "tool-mastery")

BASE = dict(
    baseline_copilot_30d=1000.0, baseline_cc_30d=4000.0, cc_user_count=10,
    cc_plan_counts={"max": 5, "max20": 3, "api": 2}, copilot_user_count=20,
    horizon_days=90, copilot_share=0.5, selected_savings=[],
)


def test_compound_savings_multiplicative():
    assert compound_savings([]) == 0.0
    assert compound_savings([0.30, 0.15]) == pytest.approx(0.405)        # 1-(0.7*0.85)
    assert compound_savings([0.5, 0.5, 0.5]) == pytest.approx(0.875)     # 1-0.125
    # clamps each fraction to [0, 1]
    assert compound_savings([1.5, -0.2]) == pytest.approx(1.0)


def test_baseline_views():
    r = forecast(**BASE)
    assert r["baseline_api_equiv"] == pytest.approx(5000 * 3)             # total30d * months
    # ccSub = 5*100 + 3*200 = 1100 ; apiShare = 2/10 ; ccApi = 4000*0.2*3 = 2400
    # cpSeat = 20*39*3 = 2340 ; cpOver = 1000*0.05*3 = 150
    assert r["baseline_actual"] == pytest.approx(1100 * 3 + 2400 + 2340 + 150)


@pytest.mark.parametrize("share", [0.0, 0.25, 0.5, 0.75, 1.0])
def test_mix_conserves_api_equivalent_without_optimisations(share):
    """Dollar parity: re-allocating the mix never changes API-equivalent spend."""
    r = forecast(**{**BASE, "copilot_share": share})
    assert r["scenario_api_equiv"] == pytest.approx(r["baseline_api_equiv"])


def test_mix_changes_actual_paid():
    """Actual-paid DOES move with the mix (different per-vendor cost structures)."""
    lo = forecast(**{**BASE, "copilot_share": 0.0})["scenario_actual"]
    hi = forecast(**{**BASE, "copilot_share": 1.0})["scenario_actual"]
    assert lo != pytest.approx(hi)


def test_optimisations_compound_and_are_claude_only():
    r = forecast(**{**BASE, "copilot_share": 0.5, "selected_savings": [(CC, 0.30), (CC2, 0.15)]})
    assert r["cc_savings"] == pytest.approx(0.405)
    assert r["copilot_savings"] == pytest.approx(0.0)                    # no copilot opts selected
    assert r["scenario_cc_30d"] == pytest.approx(2500 * 0.595)
    assert r["scenario_api_equiv"] < r["baseline_api_equiv"]             # savings reduce spend


def test_copilot_optimisation_routes_to_copilot_vendor():
    r = forecast(**{**BASE, "selected_savings": [(CP, 0.20)]})
    assert r["copilot_savings"] == pytest.approx(0.20)
    assert r["cc_savings"] == pytest.approx(0.0)


def test_identity_property():
    """Mix == observed split, no optimisations → scenario totals == baseline totals."""
    cp, cc = 1200.0, 3600.0
    r = forecast(
        baseline_copilot_30d=cp, baseline_cc_30d=cc, cc_user_count=8,
        cc_plan_counts={"max": 8}, copilot_user_count=12, horizon_days=30,
        copilot_share=cp / (cp + cc), selected_savings=[],
    )
    assert r["scenario_api_equiv"] == pytest.approx(r["baseline_api_equiv"])
    assert r["scenario_copilot_30d"] == pytest.approx(cp)
    assert r["scenario_cc_30d"] == pytest.approx(cc)


def test_horizon_scales_linearly():
    a = forecast(**{**BASE, "horizon_days": 30})["baseline_api_equiv"]
    b = forecast(**{**BASE, "horizon_days": 90})["baseline_api_equiv"]
    assert b == pytest.approx(a * 3)
