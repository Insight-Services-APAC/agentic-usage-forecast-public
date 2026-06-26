"""Enterprise billing model.

Computes the *actual bill* the enterprise pays — not the inference cost.
This is the headline number the dashboard shows.

Two billing models, both relevant. See
docs/research/copilot-enterprise-post-june-2026-billing.md for the
authoritative source on the post-June model.

  current  — subscription / seat licences. The bill today. Valid until
             2026-06-01 (see billing_transition_date in data/licenses.yaml).
             Total = licence_count × monthly_fee × months_in_period.

  usage    — usage-based. The bill from 2026-06-01 onwards. Copilot moves
             from per-user 1000-PRU quotas to token-metered "GitHub AI
             Credits" (1 credit = $0.01). The seat fee of $39/user/month is
             unchanged but it now INCLUDES a credit allotment that is
             POOLED at the org level:

                 total_org_pool_usd = num_users × monthly_allotment_usd
                 # = num_users × $70 during the June-Aug 2026 promo
                 # = num_users × $39 from 2026-09-01 onwards
                 overage_usd = max(0, sum(aic_quantity)×$0.01 - total_org_pool_usd)
                 bill = licence_count × $39 × months + overage_usd

             Per-user allotment is a NOMINAL slice of the org pool, NOT an
             individual cap — a single heavy user doesn't trigger anything
             until the WHOLE org pool empties. The "pool_per_seat" config
             keys are sized as USD-per-user × 100 (credits-per-USD), so
             pool_promo: 7000 = $70/user, pool_standard: 3900 = $39/user.
             Multiplying by licence_count gives the correct org pool size.

             Per-model multipliers (e.g. Sonnet 4.6 ≈ 26×, GPT-4.1 ≈ 6×)
             are NOT applied separately — they are already baked into the
             `aic_quantity` column emitted by GitHub. The engine consumes
             `aic_quantity` directly as the credit count.

For periods that straddle the transition date or pool tier change, we
compute the per-day prorated bill (small change for clean months, accurate
for arbitrary ranges).

The per-row inference cost in `events.native_cost_usd` (= aic_gross_amount
for Copilot, or computed ccusage value for Claude Code) stays available as
a diagnostic / tooltip — it's what Microsoft or Anthropic pays the model
providers, not what we pay them.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import yaml

# CONFIG_PATH defaults to the Azure Files mount at /data/licenses.yaml in the
# deployed container, falling back to the repo-relative `data/licenses.yaml`
# for local development. Override via AEUF_LICENSES_PATH if needed.
#
# Old behaviour (image-baked at /app/data/licenses.yaml) is preserved by the
# `ensure_licenses_seed()` helper, which copies the image-baked seed file to
# the mount on first container start if the mount is empty. After that, the
# admin Licences UI writes to the mount path and the image-baked copy is
# never read again.
CONFIG_PATH = Path(os.environ.get(
    "AEUF_LICENSES_PATH",
    "/data/licenses.yaml" if Path("/data").is_dir() else "data/licenses.yaml",
))
TRANSITION_DEFAULT = date(2026, 6, 1)
POOL_TIER_CUTOFF   = date(2026, 9, 1)


def ensure_licenses_seed(
    target: Path = CONFIG_PATH,
    seed_source: Path = Path("data/licenses.yaml"),
) -> bool:
    """Copy the image-baked seed YAML to `target` if `target` doesn't yet exist.

    Idempotent: returns True if a copy happened, False if target was already
    present. Designed to be called from the FastAPI startup event so a fresh
    Azure Files mount gets the default licences config without manual seeding.
    Once the file exists at the mount, the admin Licences editor owns it.
    """
    if target.exists():
        return False
    if not seed_source.exists() or target == seed_source:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(seed_source, target)
    return True


@dataclass
class VendorBill:
    vendor: str
    plan_label: str
    licence_count: int
    months: float
    licence_fee_usd: float
    aics_consumed: float           # the number used for the bill (may be overridden)
    aics_consumed_raw: float       # billable ai-credits (quantity on ai-credit rows;
                                   # native_cost/cost_per_aic for non-credit rows)
    aics_included: float
    overage_aics: float
    overage_cost_usd: float
    current_total_usd: float       # subscription model: just licence_fee
    usage_total_usd:   float       # usage-based: licence_fee + overage_cost
    inference_cost_usd: float      # what the inference physically cost (diagnostic only)
    notes: str = ""
    auto_detected_count: bool = False
    aics_override_active: bool = False  # true when consumed_aics_override is set


@dataclass
class BillingBreakdown:
    period_start: date | None
    period_end:   date | None
    transition_date: date
    months: float
    vendors: dict[str, VendorBill] = field(default_factory=dict)

    @property
    def current_total_usd(self) -> float:
        return sum(v.current_total_usd for v in self.vendors.values())

    @property
    def usage_total_usd(self) -> float:
        return sum(v.usage_total_usd for v in self.vendors.values())

    @property
    def inference_total_usd(self) -> float:
        return sum(v.inference_cost_usd for v in self.vendors.values())


@dataclass(frozen=True)
class OverageForecast:
    """Run-rate projection of pooled-credit consumption vs the included pool for
    an in-progress month. 'Overage' is the org/pool-level signal (projected
    consumption > pool), not a per-user flag."""
    vendor: str
    plan_label: str
    period: str               # YYYY-MM
    licence_count: int
    days_elapsed: int
    days_in_month: int
    mtd_aics: float           # billable credits consumed so far
    projected_aics: float     # run-rate projection to month-end
    pool_aics: float          # included credits for the full month
    per_seat_aics: float      # pool / licence_count
    projected_overage_aics: float
    projected_overage_usd: float
    cost_per_aic_usd: float
    pool_utilisation_pct: float   # projected / pool × 100 (pool>0 guaranteed; no-pool vendors are excluded)
    will_overage: bool


# ── Config loading ──────────────────────────────────────────────────────────
def load_config(path: Path = CONFIG_PATH) -> dict:
    if not path.exists():
        return {"billing_transition_date": "2026-06-01", "vendors": {}}
    with path.open() as f:
        return yaml.safe_load(f) or {}


def save_config(cfg: dict, path: Path = CONFIG_PATH) -> None:
    """Persist a config dict back to disk (used by the admin licences editor)."""
    with path.open("w") as f:
        yaml.safe_dump(cfg, f, sort_keys=False, default_flow_style=False)


def resolve_vendor_config(vendor_cfg: dict, period_key: str | None) -> dict:
    """Overlay any per-period values on top of the vendor defaults.

    Returns a fresh dict shaped like a flat vendor config — caller doesn't
    need to know about the periods substructure. The period dict can specify
    just the keys it wants to override (e.g. consumed_aics_override only).
    Nested usage_model values are shallow-merged.
    """
    if not vendor_cfg:
        return {}
    base = {k: v for k, v in vendor_cfg.items() if k != "periods"}
    if not period_key:
        return base
    overrides = (vendor_cfg.get("periods") or {}).get(period_key)
    if not overrides:
        return base
    merged = dict(base)
    for k, v in overrides.items():
        if k == "usage_model" and isinstance(v, dict) and isinstance(merged.get("usage_model"), dict):
            # Shallow merge so the period can override just `consumed_aics_override`
            # without restating cost_per_aic_overage_usd or pool_per_seat.
            um = dict(merged["usage_model"])
            um.update(v)
            merged["usage_model"] = um
        else:
            merged[k] = v
    # Hoist a period-level consumed_aics_override into usage_model if the
    # admin put it at the top level for convenience.
    if "consumed_aics_override" in (overrides or {}) and "usage_model" in merged:
        um = dict(merged["usage_model"])
        um["consumed_aics_override"] = overrides["consumed_aics_override"]
        merged["usage_model"] = um
    return merged


def period_key_for(date_value: date | None) -> str | None:
    """Map a date to a YYYY-MM bucket used as the periods-config key."""
    return date_value.strftime("%Y-%m") if date_value else None


# ── Period helpers ──────────────────────────────────────────────────────────
def months_between(d0: date, d1: date) -> float:
    """Fractional months between two dates (inclusive on both ends).

    A 30-day window returns 1.0, a 15-day window 0.5. Good enough for billing
    estimates; matches how vendors prorate.
    """
    if not d0 or not d1 or d1 < d0:
        return 0.0
    days = (d1 - d0).days + 1
    return days / 30.0


def included_aics_for_period(
    licence_count: int, period_start: date, period_end: date,
    pool_promo: int, pool_standard: int,
) -> float:
    """Compute the pooled AIC entitlement for the period, accounting for the
    Sep 1 2026 tier change (promo → standard)."""
    if not period_start or not period_end or licence_count <= 0:
        return 0.0
    promo_end = POOL_TIER_CUTOFF
    days_promo    = 0
    days_standard = 0
    d = period_start
    while d <= period_end:
        if d < promo_end:
            days_promo += 1
        else:
            days_standard += 1
        d += timedelta(days=1)
    months_promo    = days_promo    / 30.0
    months_standard = days_standard / 30.0
    return licence_count * (pool_promo * months_promo + pool_standard * months_standard)


# ── The actual bill computation ─────────────────────────────────────────────
def compute_bill(
    conn,
    period_start: date | None = None,
    period_end:   date | None = None,
    config: dict | None = None,
) -> BillingBreakdown:
    """Compute the bill (both models) for every vendor that has events in the
    period. Defaults to the full data window if period bounds are not given.
    """
    cfg = config or load_config()
    transition = _parse_date(cfg.get("billing_transition_date"), TRANSITION_DEFAULT)
    vendors_cfg: dict = cfg.get("vendors", {})

    # Pull the period bounds from data if not specified.
    if period_start is None or period_end is None:
        row = conn.execute(
            "SELECT MIN(event_date), MAX(event_date) FROM events"
        ).fetchone()
        period_start = period_start or row[0]
        period_end   = period_end   or row[1]

    months = months_between(period_start, period_end) if period_start and period_end else 0.0

    breakdown = BillingBreakdown(
        period_start=period_start, period_end=period_end,
        transition_date=transition, months=months,
    )

    # Per-vendor aggregates straight from events (in-period filter).
    # `credit_quantity` is the billable ai-credit consumption GitHub counts
    # against the pool (the `quantity` column on unit_type='ai-credits' rows).
    # Guarded so older/minimal event tables without the canonical columns fall
    # back to the native_cost basis.
    event_cols = {
        r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'events' AND table_schema = current_schema()"
        ).fetchall()
    }
    # Split consumption into billable ai-credits (post-Jun rows) and the
    # native-cost basis (pre-Jun premium-request rows, token-native Claude Code).
    # They are ADDED, not either/or: a window spanning both must count both, or a
    # multi-month bill silently drops the premium-request side.
    if {"unit_type", "quantity_requests"} <= event_cols:
        credit_expr = "COALESCE(SUM(CASE WHEN unit_type = 'ai-credits' THEN quantity_requests END), 0)"
        noncredit_expr = "COALESCE(SUM(CASE WHEN unit_type IS DISTINCT FROM 'ai-credits' THEN native_cost_usd END), 0)"
    else:
        credit_expr = "0"
        noncredit_expr = "COALESCE(SUM(native_cost_usd), 0)"
    per_vendor_rows = conn.execute(
        f"""
        SELECT vendor,
               COUNT(DISTINCT actor_id)            AS actors,
               COALESCE(SUM(native_cost_usd), 0)   AS inference_usd,
               {credit_expr}                       AS credit_quantity,
               {noncredit_expr}                    AS noncredit_inference_usd
        FROM events
        WHERE (? IS NULL OR event_date >= ?)
          AND (? IS NULL OR event_date <= ?)
        GROUP BY 1
        """,
        [period_start, period_start, period_end, period_end],
    ).fetchall()

    # Period key drives per-month overrides. Whole-month period_start
    # determines the key; for arbitrary windows fall back to the start month.
    period_key = period_key_for(period_start)

    for vendor, actors, inference_usd, credit_quantity, noncredit_inference_usd in per_vendor_rows:
        raw_v_cfg = vendors_cfg.get(vendor, {}) or {}
        v_cfg = resolve_vendor_config(raw_v_cfg, period_key)
        plan_label = v_cfg.get("plan_label", vendor.title())

        licence_count = v_cfg.get("licence_count")
        auto_detected = False
        if licence_count is None:
            licence_count = int(actors or 0)   # fallback: distinct actors seen
            auto_detected = True

        monthly_fee = float(v_cfg.get("monthly_fee_per_seat_usd") or 0.0)
        licence_fee = float(licence_count) * monthly_fee * months

        # Usage-based math
        um = v_cfg.get("usage_model", {}) or {}
        cost_per_aic = float(um.get("cost_per_aic_overage_usd") or 0.0)
        pools = um.get("pool_per_seat", {}) or {}
        pool_promo    = int(pools.get("promo_through_2026_09_01")  or 0)
        pool_standard = int(pools.get("standard_after_2026_09_01") or 0)

        # AICs consumed in period = billable ai-credits + native-cost-basis aics,
        # ADDED (not either/or) so a window covering both eras counts both.
        # Post-Jun-2026 UBB: GitHub bills the `quantity` (ai-credits) column,
        # verified to 0.06% against GitHub's billing UI; `native_cost_usd`
        # (= aic_gross_amount) is ~22% higher (the inference/compute view).
        # Pre-Jun premium-request rows and token-native Claude Code have no
        # ai-credit quantity, so they contribute via native_cost / cost_per_aic.
        noncredit_aics = float(noncredit_inference_usd) / cost_per_aic if cost_per_aic else 0.0
        aics_consumed_raw = float(credit_quantity) + noncredit_aics

        # Allow admin to override the consumed AICs used for the bill. Vendor
        # billing engines apply filters (suspended seats, internal SKUs,
        # licence transfers) that we can't always replicate from the CSV.
        # Letting the admin paste the number GitHub's own calculator shows
        # makes the dashboard reconcile with the invoice exactly.
        override = um.get("consumed_aics_override")
        aics_override_active = override is not None
        aics_consumed = float(override) if aics_override_active else aics_consumed_raw

        included = included_aics_for_period(
            licence_count, period_start, period_end, pool_promo, pool_standard,
        )
        overage_aics = max(0.0, aics_consumed - included)
        overage_cost = overage_aics * cost_per_aic

        breakdown.vendors[vendor] = VendorBill(
            vendor=vendor,
            plan_label=plan_label,
            licence_count=int(licence_count),
            months=months,
            licence_fee_usd=licence_fee,
            aics_consumed=aics_consumed,
            aics_consumed_raw=aics_consumed_raw,
            aics_included=included,
            overage_aics=overage_aics,
            overage_cost_usd=overage_cost,
            current_total_usd=licence_fee,
            usage_total_usd=licence_fee + overage_cost,
            inference_cost_usd=float(inference_usd or 0.0),
            notes=str(v_cfg.get("notes") or "").strip(),
            auto_detected_count=auto_detected,
            aics_override_active=aics_override_active,
        )

    return breakdown


def list_periods(conn) -> list[dict]:
    """Discover all (YYYY-MM) periods present in events. Returns most-recent
    first with row counts so the UI can populate the period picker."""
    rows = conn.execute(
        """
        SELECT strftime(event_date, '%Y-%m')        AS ym,
               MIN(event_date)                       AS d0,
               MAX(event_date)                       AS d1,
               COUNT(*)                              AS row_count
        FROM events
        GROUP BY 1 ORDER BY 1 DESC
        """
    ).fetchall()
    return [
        {"period": r[0], "start": r[1].isoformat() if r[1] else None,
         "end": r[2].isoformat() if r[2] else None, "events": int(r[3] or 0)}
        for r in rows
    ]


def period_bounds(period: str | None) -> tuple[date | None, date | None]:
    """Convert a YYYY-MM string to (first_of_month, last_of_month). Returns
    (None, None) for 'all' or unparseable input — caller treats this as the
    full data window."""
    if not period or period == "all":
        return None, None
    try:
        y, m = period.split("-")
        first = date(int(y), int(m), 1)
        nxt   = date(int(y) + (1 if m == "12" else 0),
                     1 if m == "12" else int(m) + 1, 1)
        return first, date.fromordinal(nxt.toordinal() - 1)
    except (ValueError, AttributeError):
        return None, None


def _parse_date(value, default: date) -> date:
    if not value:
        return default
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return default


def forecast_overage(
    conn,
    period: str | None = None,
    *,
    as_of: date | None = None,
    config: dict | None = None,
) -> list[OverageForecast]:
    """Project month-end pooled-credit consumption vs the included pool, per vendor.

    Run-rate projection: month-to-date billable consumption scaled by
    days_in_month / days_elapsed. Pool and consumption both come from
    `compute_bill` (so this agrees with the bill cards). Defaults to the most
    recent month present in events; `as_of` defaults to the last event date in
    that month (the MTD cut).
    """
    cfg = config or load_config()
    if period is None:
        periods = list_periods(conn)
        period = periods[0]["period"] if periods else None
    if period is None:
        return []
    start, end_full = period_bounds(period)
    if start is None or end_full is None:
        return []
    if as_of is None:
        row = conn.execute(
            "SELECT MAX(event_date) FROM events WHERE event_date BETWEEN ? AND ?",
            [start, end_full],
        ).fetchone()
        as_of = row[0] if row else None
    if as_of is None:
        return []

    days_in_month = (end_full - start).days + 1
    days_elapsed = max(1, (as_of - start).days + 1)
    factor = days_in_month / days_elapsed

    bill = compute_bill(conn, start, end_full, config=cfg)
    period_key = period_key_for(start)
    vendors_cfg = cfg.get("vendors", {})

    forecasts: list[OverageForecast] = []
    for vendor, vb in bill.vendors.items():
        pool = float(vb.aics_included)
        if pool <= 0:
            # No pooled allowance (e.g. an all-credit UBB vendor with
            # pool_per_seat=0): every credit is billable, so "overage vs pool"
            # is not a meaningful signal. Skip rather than report a 0-pool
            # vendor as perpetually in overage (and avoid an inf utilisation).
            continue
        v_cfg = resolve_vendor_config(vendors_cfg.get(vendor, {}) or {}, period_key)
        cost_per_aic = float((v_cfg.get("usage_model") or {}).get("cost_per_aic_overage_usd") or 0.0)

        mtd = float(vb.aics_consumed_raw)
        projected = mtd * factor
        per_seat = pool / vb.licence_count if vb.licence_count else 0.0
        over_aics = max(0.0, projected - pool)
        forecasts.append(OverageForecast(
            vendor=vendor,
            plan_label=vb.plan_label,
            period=period,
            licence_count=vb.licence_count,
            days_elapsed=days_elapsed,
            days_in_month=days_in_month,
            mtd_aics=mtd,
            projected_aics=projected,
            pool_aics=pool,
            per_seat_aics=per_seat,
            projected_overage_aics=over_aics,
            projected_overage_usd=over_aics * cost_per_aic,
            cost_per_aic_usd=cost_per_aic,
            pool_utilisation_pct=projected / pool * 100.0,
            will_overage=projected > pool,
        ))
    return forecasts


# ── Serialisation for the bootstrap payload ─────────────────────────────────
def to_dict(b: BillingBreakdown) -> dict:
    return {
        "period_start":    b.period_start.isoformat() if b.period_start else None,
        "period_end":      b.period_end.isoformat() if b.period_end else None,
        "transition_date": b.transition_date.isoformat(),
        "months":          round(b.months, 3),
        "current_total_usd":   b.current_total_usd,
        "usage_total_usd":     b.usage_total_usd,
        "inference_total_usd": b.inference_total_usd,
        "vendors": {
            v: {
                "vendor":            vb.vendor,
                "plan_label":        vb.plan_label,
                "licence_count":     vb.licence_count,
                "auto_detected":     vb.auto_detected_count,
                "months":            round(vb.months, 3),
                "licence_fee_usd":   vb.licence_fee_usd,
                "aics_consumed":     vb.aics_consumed,
                "aics_consumed_raw": vb.aics_consumed_raw,
                "aics_override_active": vb.aics_override_active,
                "aics_included":     vb.aics_included,
                # Convenience for UI: org-pool allotment in USD (= aics_included × $0.01).
                # Makes the "$X/user × N users = $Y pooled" framing one read instead
                # of one multiplication. Computed here so every consumer sees the same
                # rounding.
                "pool_total_org_usd": round(vb.aics_included * 0.01, 2),
                "overage_aics":      vb.overage_aics,
                "overage_cost_usd":  vb.overage_cost_usd,
                "current_total_usd": vb.current_total_usd,
                "usage_total_usd":   vb.usage_total_usd,
                "inference_cost_usd": vb.inference_cost_usd,
                "notes":             vb.notes,
            }
            for v, vb in b.vendors.items()
        },
    }
