"""Per-user spend diagnostic — implements the 6-signal framework from
docs/research/claude-code-spend-detection-patterns.md.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Literal

import pandas as pd

Level = Literal["ok", "info", "warn", "alert"]


@dataclass
class Signal:
    name: str
    level: Level
    headline: str
    verdict: str
    metric: str = ""


def _cache_hit_ratio(t: dict) -> float | None:
    denom = t["input"] + t["cache_read"]
    return None if denom == 0 else t["cache_read"] / denom


def _cache_create_to_read(t: dict) -> float | None:
    if t["cache_read"] == 0:
        return None
    return t["cache_creation"] / t["cache_read"]


def _token_class_share(t: dict, rates: dict[str, float]) -> dict[str, float] | None:
    """rates: {'input', 'output', 'cache_read', 'cache_creation'} → USD/token (averaged across the user's models).

    Returns share of cost per class. None if total is zero.
    """
    costs = {k: t[k] * rates.get(k, 0) for k in ("input", "output", "cache_read", "cache_creation")}
    total = sum(costs.values())
    if total <= 0:
        return None
    return {k: c / total for k, c in costs.items()}


def _model_share(by_model: pd.DataFrame) -> dict[str, float]:
    """Per family ('opus'/'sonnet'/'haiku'/'other') share of TOTAL spend.

    Spans all vendors — GitHub Copilot routes to Claude Opus/Sonnet, so a
    Copilot-only user can still be Opus-heavy and we want the recommendation
    engine to surface that.
    """
    df = by_model.copy()
    if df.empty:
        return {}
    total = df["native_usd"].sum()
    if total <= 0:
        return {}

    def family(m: str) -> str:
        ml = (m or "").lower()
        if "opus" in ml:
            return "opus"
        if "sonnet" in ml:
            return "sonnet"
        if "haiku" in ml:
            return "haiku"
        return "other"

    df["family"] = df["model"].map(family)
    return df.groupby("family")["native_usd"].sum().div(total).to_dict()


def _daily_cv(daily_df: pd.DataFrame) -> float | None:
    """Coefficient of variation of daily spend (Claude Code only — Copilot rows roll up differently)."""
    if daily_df.empty:
        return None
    s = daily_df.groupby("event_date")["native_usd"].sum().tolist()
    if len(s) < 2:
        return None
    m = statistics.mean(s)
    if m <= 0:
        return None
    return statistics.stdev(s) / m


# Average per-token rates across the heavy Claude models, used as a quick estimate
# for token-class cost share when no precise per-model breakdown is needed.
AVG_RATES = {
    "input":          3.0e-6,
    "output":         1.5e-5,
    "cache_read":     3.0e-7,
    "cache_creation": 3.75e-6,
}


def signal_cache_hit(t: dict) -> Signal | None:
    r = _cache_hit_ratio(t)
    if r is None:
        return None
    pct = r * 100
    metric = f"{pct:.1f}%"
    if r >= 0.95:
        return Signal("Cache hit ratio", "ok", "Excellent",
                      f"Cache reuse is at the top of the spectrum ({metric}). This is the signature "
                      "of long-session Claude Code use — not pathology. No action needed here; "
                      "look at model mix and context size for savings.",
                      metric)
    if r >= 0.74:
        return Signal("Cache hit ratio", "ok", "Well tuned",
                      f"Cache hit ratio ({metric}) is in the well-tuned band (74–84%). Caching is "
                      "amortising properly.",
                      metric)
    if r >= 0.60:
        return Signal("Cache hit ratio", "info", "Typical",
                      f"Cache hit ratio ({metric}) is in the typical production band. Cache-prefix "
                      "stability improvements could push this higher.",
                      metric)
    if r >= 0.50:
        return Signal("Cache hit ratio", "warn", "Borderline",
                      f"Cache hit ratio ({metric}) is below the well-tuned threshold. The 1.25x cache-write "
                      "premium may be eating most of the savings. Investigate prompt-prefix stability.",
                      metric)
    return Signal("Cache hit ratio", "alert", "Caching not paying off",
                  f"Cache hit ratio is {metric}, below the ~60% break-even threshold. Either disable "
                  "caching for this workload or stabilise the prompt prefix.",
                  metric)


def signal_cache_create_read(t: dict) -> Signal | None:
    r = _cache_create_to_read(t)
    if r is None:
        return None
    metric = f"{r:.3f}"
    if r < 0.05:
        return Signal("Cache write/read balance", "ok", "Healthy long-session reuse",
                      f"Cache writes ({metric}× of reads) are amortising well across many turns.",
                      metric)
    if r < 0.20:
        return Signal("Cache write/read balance", "ok", "Normal",
                      f"Some natural cache churn ({metric}× write/read). Within normal range.",
                      metric)
    if r < 0.50:
        return Signal("Cache write/read balance", "warn", "Cache writes barely amortising",
                      f"Write/read ratio is {metric}. Sessions may be too short for the 5-min TTL, "
                      "or the prompt prefix is unstable. Consider longer-running sessions and "
                      "fewer cold-starts.",
                      metric)
    return Signal("Cache write/read balance", "alert", "Cache may be broken",
                  f"Write/read ratio is {metric} — pathological. Possible cache bug (e.g. Claude Code "
                  "v2.1.76-style attestation drift). Check `claude --version`; try pinning to a "
                  "known-good version.",
                  metric)


def signal_token_class_share(t: dict) -> Signal | None:
    share = _token_class_share(t, AVG_RATES)
    if share is None:
        return None
    cr = share["cache_read"]
    inp = share["input"]
    cc = share["cache_creation"]
    metric = (
        f"in {inp*100:.1f}% · out {share['output']*100:.1f}% · "
        f"cacheR {cr*100:.1f}% · cacheC {cc*100:.1f}%"
    )
    if cr >= 0.60 and inp < 0.01:
        return Signal("Token-class cost share", "ok", "Heavy-cached healthy profile",
                      f"{metric}. Cache reads dominate (expected for long-session use); fresh-input "
                      "share is negligible — caching is doing its job.",
                      metric)
    if cr >= 0.30:
        return Signal("Token-class cost share", "info", "Mixed profile",
                      f"{metric}. Cache reads are present but not dominant — typical of mixed-session use.",
                      metric)
    if inp > 0.30:
        return Signal("Token-class cost share", "warn", "Input-dominated",
                      f"{metric}. Input tokens are >30% of cost — short sessions or cache disabled. "
                      "Aggressive prompt caching could cut bills 60–80%.",
                      metric)
    return Signal("Token-class cost share", "info", "Light-cached profile",
                  f"{metric}.",
                  metric)


def signal_model_mix(
    by_model: pd.DataFrame,
    swap_rationale: str | None = None,
) -> Signal | None:
    """R1 — model-mix signal.

    When ``swap_rationale`` is provided (caller looked it up against the
    capability catalog), it replaces the generic "use Sonnet" advice with
    a concrete substitution proposal. Kept in parallel with the JS
    diagnose() in design_app/static/assets/data.js — drift between the
    two means two different recommendations for the same user.
    """
    share = _model_share(by_model)
    if not share:
        return None
    opus = share.get("opus", 0)
    sonnet = share.get("sonnet", 0)
    haiku = share.get("haiku", 0)
    metric = f"Opus {opus*100:.0f}% · Sonnet {sonnet*100:.0f}% · Haiku {haiku*100:.0f}%"
    generic_heavy = (
        f"{metric}. Opus dominates spend with negligible Sonnet/Haiku. Routing 40–60% "
        "of routine work to Sonnet typically cuts blended spend 25–35%. Biggest single "
        "lever available."
    )
    generic_leaning = (
        f"{metric}. Some routing opportunity — try defaulting to Sonnet for non-architectural work."
    )
    if opus > 0.70 and sonnet < 0.10 and haiku < 0.05:
        return Signal("Model mix", "alert", "Heavy Opus skew",
                      swap_rationale or generic_heavy,
                      metric)
    if opus > 0.50:
        return Signal("Model mix", "warn", "Opus-leaning",
                      swap_rationale or generic_leaning,
                      metric)
    if opus < 0.30 and sonnet > 0.50:
        return Signal("Model mix", "ok", "Mature routing",
                      f"{metric}. Routing is in good shape — look at context discipline for further savings.",
                      metric)
    return Signal("Model mix", "info", "Balanced",
                  f"{metric}.",
                  metric)


def signal_daily_variance(daily: pd.DataFrame) -> Signal | None:
    if daily.empty:
        return None
    cc_daily = daily[daily["vendor"] == "claude-code"] if "vendor" in daily.columns else daily
    cv = _daily_cv(cc_daily)
    if cv is None:
        return None
    metric = f"CV = {cv:.2f}"
    if cv < 0.5:
        return Signal("Daily spend variance", "ok", "Smooth workflow",
                      f"{metric}. Sessions stay warm; 5-min TTL change has minimal impact.",
                      metric)
    if cv < 1.0:
        return Signal("Daily spend variance", "info", "Moderate burstiness",
                      f"{metric}. Some cold-starts; modest cache_creation overhead.",
                      metric)
    return Signal("Daily spend variance", "warn", "Bursty pattern",
                  f"{metric}. Spike days surrounded by zero days. The 5-min cache TTL erases context "
                  "during gaps, forcing rewrites — potentially 30–60% extra spend on burst days. "
                  "Tightening session cadence (or accepting it) is the trade-off.",
                  metric)


def diagnose(detail: dict) -> list[Signal]:
    """Run all signals and return the populated list."""
    out: list[Signal] = []
    tokens = detail.get("tokens") or {}
    if any(tokens.get(k, 0) > 0 for k in ("input", "output", "cache_read", "cache_creation")):
        for fn in (signal_cache_hit, signal_cache_create_read, signal_token_class_share):
            s = fn(tokens)
            if s:
                out.append(s)
        s = signal_daily_variance(detail.get("daily", pd.DataFrame()))
        if s:
            out.append(s)
    s = signal_model_mix(detail.get("by_model", pd.DataFrame()))
    if s:
        out.append(s)
    return out


def recommended_for(detail: dict) -> set[str]:
    """Map a user's diagnostic signals to the set of optimisation codes that
    would meaningfully reduce their spend. Used by the Forecaster to pre-check
    "what your diagnostic suggests" so per-user scenarios are one click away.

    Always conservative: only escalates a code if the corresponding signal is
    'warn' or 'alert'. A perfectly-tuned user gets an empty set back.
    """
    codes: set[str] = set()
    sigs = {s.name: s for s in diagnose(detail)}

    mm = sigs.get("Model mix")
    if mm and mm.level in ("alert", "warn"):
        codes.add("R1")            # routing Opus → Sonnet/Haiku

    tc = sigs.get("Token-class cost share")
    if tc and tc.level == "warn":
        codes.add("R2")            # context discipline
        codes.add("R4")            # output filtering

    ch = sigs.get("Cache hit ratio")
    if ch and ch.level in ("warn", "alert"):
        codes.add("R2")
        codes.add("R3")            # TTL awareness

    cb = sigs.get("Cache write/read balance")
    if cb and cb.level in ("warn", "alert"):
        codes.add("R3")

    dv = sigs.get("Daily spend variance")
    if dv and dv.level == "warn":
        codes.add("R3")

    return codes
