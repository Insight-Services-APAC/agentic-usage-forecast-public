"""Tests for the enterprise billing model.

Two billing models per vendor, both important:
- current (subscription/seat)  — valid pre-June-2026
- usage   (licence + AIC overage above pool) — post June 1, 2026

A worked example exercises the overage path: a seat licence fee (seats × $39)
plus AIC overage above the pooled allowance.
"""
from datetime import date

import duckdb
import pytest

from aeuf.core.billing import (
    POOL_TIER_CUTOFF,
    compute_bill,
    forecast_overage,
    included_aics_for_period,
    months_between,
    to_dict,
)


@pytest.fixture
def fake_config():
    return {
        "billing_transition_date": "2026-06-01",
        "vendors": {
            "copilot": {
                "plan_label": "GitHub Copilot Enterprise",
                "monthly_fee_per_seat_usd": 39.00,
                "licence_count": 78,
                "usage_model": {
                    "cost_per_aic_overage_usd": 0.01,
                    "pool_per_seat": {
                        "promo_through_2026_09_01": 7000,
                        "standard_after_2026_09_01": 3900,
                    },
                },
            },
            "claude-code": {
                "plan_label": "Claude Enterprise",
                "monthly_fee_per_seat_usd": 60.00,
                "licence_count": 12,
                "usage_model": {
                    "cost_per_aic_overage_usd": 0.01,
                    "pool_per_seat": {
                        "promo_through_2026_09_01": 5000,
                        "standard_after_2026_09_01": 3000,
                    },
                },
            },
        },
    }


def _seed(conn, vendor: str, day: date, count: int, inference_per_row: float,
          *, unit_type: str | None = None, quantity_per_row: float | None = None):
    """Insert `count` synthetic events for a vendor on a given date.

    `unit_type`/`quantity_per_row` populate the canonical billable-credit columns
    (default NULL → the bill falls back to the native_cost basis, as pre-Jun rows
    and Claude Code do)."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS events (
            event_date DATE, vendor VARCHAR, actor_id VARCHAR,
            native_cost_usd DOUBLE, quantity_requests DOUBLE, unit_type VARCHAR,
            source_row_hash VARCHAR
        )
    """)
    rows = [(day, vendor, f"{vendor}::user{i}", inference_per_row,
             quantity_per_row, unit_type, f"hash-{vendor}-{day}-{i}")
            for i in range(count)]
    conn.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)", rows,
    )


# ── Helpers ─────────────────────────────────────────────────────────────────
def test_months_between_full_month():
    assert months_between(date(2026, 4, 1), date(2026, 4, 30)) == pytest.approx(1.0)


def test_months_between_half_month():
    assert months_between(date(2026, 4, 1), date(2026, 4, 15)) == pytest.approx(0.5)


def test_months_between_invalid_returns_zero():
    assert months_between(None, date(2026, 4, 1)) == 0.0
    assert months_between(date(2026, 4, 30), date(2026, 4, 1)) == 0.0


def test_included_aics_promo_period():
    # April 2026 = fully in promo (before Sep 1) → 78 × 7000 × 1.0
    pool = included_aics_for_period(
        licence_count=78,
        period_start=date(2026, 4, 1),
        period_end=date(2026, 4, 30),
        pool_promo=7000, pool_standard=3900,
    )
    assert pool == pytest.approx(78 * 7000)


def test_included_aics_straddles_tier_change():
    # Aug 15 → Sep 14: half-promo, half-standard
    pool = included_aics_for_period(
        licence_count=10,
        period_start=date(2026, 8, 15),
        period_end=date(2026, 9, 14),
        pool_promo=7000, pool_standard=3900,
    )
    # 17 days promo (Aug 15–31), 14 days standard (Sep 1–14)
    expected = 10 * (7000 * 17/30 + 3900 * 14/30)
    assert pool == pytest.approx(expected)


def test_included_aics_zero_when_no_licences():
    assert included_aics_for_period(0, date(2026, 4, 1), date(2026, 4, 30), 7000, 3900) == 0.0


# ── Overage forecast (run-rate projection) ──────────────────────────────────
def test_forecast_overage_projects_into_overage(fake_config):
    """3 days of June consumption run-rated to month-end exceeds the pool."""
    conn = duckdb.connect(":memory:")
    for d in (1, 2, 3):  # 3 days × 20,000 credits = 60,000 MTD
        _seed(conn, "copilot", date(2026, 6, d), count=10, inference_per_row=999.0,
              unit_type="ai-credits", quantity_per_row=2_000.0)
    [cp] = [f for f in forecast_overage(conn, "2026-06", as_of=date(2026, 6, 3),
                                        config=fake_config) if f.vendor == "copilot"]
    assert cp.mtd_aics == pytest.approx(60_000)
    assert cp.days_elapsed == 3 and cp.days_in_month == 30
    assert cp.projected_aics == pytest.approx(600_000)   # 60,000 × 30/3
    assert cp.pool_aics == pytest.approx(546_000)        # 78 × 7,000 promo
    assert cp.will_overage is True
    assert cp.projected_overage_aics == pytest.approx(54_000)
    assert cp.projected_overage_usd == pytest.approx(540.0)  # × $0.01


def test_compute_bill_mixed_window_counts_both_eras(fake_config):
    """A window spanning premium-request (Apr) AND ai-credit (Jun) rows must
    count BOTH eras, not drop the premium-request side (the either/or bug)."""
    conn = duckdb.connect(":memory:")
    # April premium-request: $100 native → 10,000 aics (native / $0.01); unit NULL.
    _seed(conn, "copilot", date(2026, 4, 15), count=1, inference_per_row=100.0)
    # June ai-credits: 5,000 billable credits.
    _seed(conn, "copilot", date(2026, 6, 15), count=1, inference_per_row=999.0,
          unit_type="ai-credits", quantity_per_row=5_000.0)
    b = compute_bill(conn, date(2026, 4, 1), date(2026, 6, 30), config=fake_config)
    cp = b.vendors["copilot"]
    assert cp.aics_consumed_raw == pytest.approx(15_000)  # 10,000 + 5,000, not 5,000


def test_forecast_overage_skips_no_pool_vendors(fake_config):
    """A vendor with pool_per_seat=0 (all-credit UBB) has no pool to breach and
    is excluded from the overage forecast — no inf utilisation, no false overage."""
    cfg = {**fake_config, "vendors": {**fake_config["vendors"]}}
    cfg["vendors"]["copilot"] = {
        **fake_config["vendors"]["copilot"],
        "usage_model": {
            **fake_config["vendors"]["copilot"]["usage_model"],
            "pool_per_seat": {"promo_through_2026_09_01": 0, "standard_after_2026_09_01": 0},
        },
    }
    conn = duckdb.connect(":memory:")
    _seed(conn, "copilot", date(2026, 6, 1), count=5, inference_per_row=999.0,
          unit_type="ai-credits", quantity_per_row=1_000.0)
    out = forecast_overage(conn, "2026-06", as_of=date(2026, 6, 1), config=cfg)
    assert all(f.vendor != "copilot" for f in out)


def test_forecast_overage_within_budget(fake_config):
    """Light consumption run-rates to under the pool: no projected overage."""
    conn = duckdb.connect(":memory:")
    _seed(conn, "copilot", date(2026, 6, 1), count=10, inference_per_row=999.0,
          unit_type="ai-credits", quantity_per_row=100.0)  # 1,000 MTD on day 1
    [cp] = [f for f in forecast_overage(conn, "2026-06", as_of=date(2026, 6, 1),
                                        config=fake_config) if f.vendor == "copilot"]
    assert cp.projected_aics == pytest.approx(30_000)    # 1,000 × 30
    assert cp.will_overage is False
    assert cp.projected_overage_usd == 0.0


# ── End-to-end bill computation ─────────────────────────────────────────────
def test_compute_bill_uses_billable_quantity_for_ai_credit_rows(fake_config):
    """Post-Jun UBB: GitHub bills the `quantity` (ai-credits) column, not the
    higher aic-based native_cost. The bill must consume the billable quantity."""
    conn = duckdb.connect(":memory:")
    # native_cost implies 200,000 aic credits (10 × $200 / $0.01); but the
    # billable quantity is only 120,000 ai-credits (10 × 12,000). GitHub bills
    # the latter.
    _seed(conn, "copilot", date(2026, 6, 3), count=10, inference_per_row=200.0,
          unit_type="ai-credits", quantity_per_row=12_000.0)
    b = compute_bill(conn, period_start=date(2026, 6, 1),
                     period_end=date(2026, 6, 30), config=fake_config)
    cp = b.vendors["copilot"]
    assert cp.aics_consumed_raw == pytest.approx(120_000)        # billable quantity
    assert cp.aics_consumed_raw != pytest.approx(200_000)        # NOT the aic number
    assert cp.inference_cost_usd == pytest.approx(2_000.0)       # native_cost still surfaced
    # Pool = 78 × 7,000 promo = 546,000 → 120,000 well within → no overage.
    assert cp.overage_aics == 0


def test_compute_bill_overage_above_pool(fake_config):
    """Usage-based bill when consumption exceeds the pooled allowance:
    licence fee (seats × $39) + (consumed_AICs − pooled_allowance) × $0.01."""
    conn = duckdb.connect(":memory:")
    # Seed events worth $7,800 of inference cost across April
    _seed(conn, "copilot", date(2026, 4, 15), count=78, inference_per_row=100.0)

    b = compute_bill(conn, period_start=date(2026, 4, 1),
                     period_end=date(2026, 4, 30), config=fake_config)
    cp = b.vendors["copilot"]
    assert cp.current_total_usd == pytest.approx(3042.0)
    assert cp.aics_included == pytest.approx(546_000)
    # 78 × 100.0 = $7,800 inference; AICs = 780,000; overage = 234,000
    expected_overage_cost = (780_000 - 546_000) * 0.01
    assert cp.overage_cost_usd == pytest.approx(expected_overage_cost, rel=1e-4)
    assert cp.usage_total_usd == pytest.approx(3042.0 + expected_overage_cost, rel=1e-4)


def test_compute_bill_no_overage_when_under_pool(fake_config):
    """Usage well below pool: usage-based bill = licence fee only (no overage)."""
    conn = duckdb.connect(":memory:")
    # Tiny usage: 10 events × $1 each = $10 inference = 1,000 AICs, well under 546K pool
    _seed(conn, "copilot", date(2026, 4, 15), count=10, inference_per_row=1.0)
    b = compute_bill(conn, period_start=date(2026, 4, 1),
                     period_end=date(2026, 4, 30), config=fake_config)
    cp = b.vendors["copilot"]
    assert cp.overage_aics == 0
    assert cp.overage_cost_usd == 0
    assert cp.current_total_usd == cp.usage_total_usd == pytest.approx(3042.0)


def test_to_dict_surfaces_org_pool_total_usd(fake_config):
    """The serialised vendor payload must include pool_total_org_usd so the
    UI can show "$X pooled across N seats" without re-computing the cents
    conversion (1 AIC = $0.01). Locks in the post-research convenience
    field — drift here breaks the dashboard's framing of the org pool."""
    conn = duckdb.connect(":memory:")
    _seed(conn, "copilot", date(2026, 4, 15), count=10, inference_per_row=1.0)
    b = compute_bill(conn, period_start=date(2026, 4, 1),
                     period_end=date(2026, 4, 30), config=fake_config)
    payload = to_dict(b)
    cp = payload["vendors"]["copilot"]
    # April fully in promo window: 78 seats × 7000 credits × $0.01.
    assert cp["pool_total_org_usd"] == pytest.approx(78 * 7000 * 0.01)
    # And the bare AIC count is still there — UI may show either.
    assert cp["aics_included"] == pytest.approx(78 * 7000)


def test_included_aics_standard_only_post_september(fake_config):
    """A period entirely after 2026-09-01 uses standard rate only — no promo
    leakage. This locks in the tier-cutoff date so a future refactor that
    accidentally extends the promo window breaks loudly."""
    pool = included_aics_for_period(
        licence_count=78,
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        pool_promo=7000, pool_standard=3900,
    )
    # 78 × 3900 × ~1 month, no promo days
    assert pool == pytest.approx(78 * 3900 * 31/30)


def test_pool_tier_cutoff_is_documented_constant():
    """Lock the cutoff date — research note pins this to 2026-09-01 (end of
    the June-Aug 2026 promo). A change here without a docs update is a bug."""
    assert POOL_TIER_CUTOFF == date(2026, 9, 1)


def test_compute_bill_auto_detects_licence_count_when_unset(fake_config):
    """licence_count: null → fallback to distinct actor count."""
    fake_config["vendors"]["copilot"]["licence_count"] = None
    conn = duckdb.connect(":memory:")
    _seed(conn, "copilot", date(2026, 4, 15), count=42, inference_per_row=1.0)
    b = compute_bill(conn, period_start=date(2026, 4, 1),
                     period_end=date(2026, 4, 30), config=fake_config)
    cp = b.vendors["copilot"]
    assert cp.licence_count == 42
    assert cp.auto_detected_count is True
    assert cp.current_total_usd == pytest.approx(42 * 39.0)


def test_compute_bill_multi_vendor(fake_config):
    """Both vendors present → both billed in the breakdown, totals sum correctly."""
    conn = duckdb.connect(":memory:")
    _seed(conn, "copilot",     date(2026, 4, 10), count=78, inference_per_row=10.0)
    _seed(conn, "claude-code", date(2026, 4, 10), count=12, inference_per_row=20.0)
    b = compute_bill(conn, period_start=date(2026, 4, 1),
                     period_end=date(2026, 4, 30), config=fake_config)
    assert set(b.vendors.keys()) == {"copilot", "claude-code"}
    assert b.current_total_usd == pytest.approx(78 * 39 + 12 * 60)
    # Inference total = sum of native_cost_usd
    assert b.inference_total_usd == pytest.approx(78 * 10 + 12 * 20)


def test_to_dict_shape_is_json_serialisable(fake_config):
    """Serialisation matches the shape the JS front-end expects."""
    conn = duckdb.connect(":memory:")
    _seed(conn, "copilot", date(2026, 4, 15), count=5, inference_per_row=1.0)
    b = compute_bill(conn, period_start=date(2026, 4, 1),
                     period_end=date(2026, 4, 30), config=fake_config)
    d = to_dict(b)
    assert d["period_start"] == "2026-04-01"
    assert d["transition_date"] == "2026-06-01"
    assert "current_total_usd" in d and "usage_total_usd" in d
    assert d["vendors"]["copilot"]["plan_label"] == "GitHub Copilot Enterprise"
    assert d["vendors"]["copilot"]["licence_count"] == 78


def test_pool_tier_cutoff_constant_is_sep_1():
    assert POOL_TIER_CUTOFF == date(2026, 9, 1)


def test_consumed_aics_override_replaces_csv_total(fake_config):
    """Admin override lets the bill match the vendor's billing engine when its
    AIC filters differ from the raw CSV total (a gap is common in practice)."""
    fake_config["vendors"]["copilot"]["usage_model"]["consumed_aics_override"] = 700_000
    conn = duckdb.connect(":memory:")
    # Seed CSV-side AICs = 780,000 (78 seats × 100.0 inference/row ÷ $0.01)
    _seed(conn, "copilot", date(2026, 4, 15), count=78, inference_per_row=100.0)
    b = compute_bill(conn, period_start=date(2026, 4, 1),
                     period_end=date(2026, 4, 30), config=fake_config)
    cp = b.vendors["copilot"]
    assert cp.aics_override_active is True
    assert cp.aics_consumed == pytest.approx(700_000)
    assert cp.aics_consumed_raw == pytest.approx(780_000, rel=1e-4)
    # Bill = $3,042 licence (78 × $39) + (700,000 - 546,000) × $0.01 = $4,582
    expected_overage = (700_000 - 546_000) * 0.01
    assert cp.usage_total_usd == pytest.approx(3042.0 + expected_overage, rel=1e-4)


def test_consumed_aics_override_serialised(fake_config):
    fake_config["vendors"]["copilot"]["usage_model"]["consumed_aics_override"] = 500_000
    conn = duckdb.connect(":memory:")
    _seed(conn, "copilot", date(2026, 4, 15), count=10, inference_per_row=10.0)
    b = compute_bill(conn, period_start=date(2026, 4, 1),
                     period_end=date(2026, 4, 30), config=fake_config)
    d = to_dict(b)
    assert d["vendors"]["copilot"]["aics_override_active"] is True
    assert d["vendors"]["copilot"]["aics_consumed"] == 500_000
    assert "aics_consumed_raw" in d["vendors"]["copilot"]
