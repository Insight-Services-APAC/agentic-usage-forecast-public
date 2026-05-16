"""Synthesise plausible ccusage `daily --json` exports for demo users.

Profiles vary along four axes:
  - monthly target spend
  - model mix (Opus / Sonnet / Haiku share)
  - cache hit ratio target
  - daily burstiness (CV)

Token volumes are back-computed from cost using LiteLLM rates so that re-ingestion
through the regular Claude Code adapter + pricing + normalise pipeline yields totals
matching the JSON's reported `totalCost`. This means the dashboard sees coherent
numbers regardless of which path produced them.
"""
from __future__ import annotations

import argparse
import json
import random
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Final

# LiteLLM rates (May 2026, from live fetch). Per token.
RATES: Final[dict[str, dict[str, float]]] = {
    "claude-opus-4-7": {
        "input": 5e-6, "output": 2.5e-5,
        "cache_read": 5e-7, "cache_creation": 6.25e-6,
    },
    "claude-opus-4-6": {
        "input": 5e-6, "output": 2.5e-5,
        "cache_read": 5e-7, "cache_creation": 6.25e-6,
    },
    "claude-sonnet-4-6": {
        "input": 3e-6, "output": 1.5e-5,
        "cache_read": 3e-7, "cache_creation": 3.75e-6,
    },
    "claude-haiku-4-5-20251001": {
        "input": 1e-6, "output": 5e-6,
        "cache_read": 1e-7, "cache_creation": 1.25e-6,
    },
}


@dataclass
class Profile:
    actor: str
    display_name: str
    practice: str
    plan_type: str            # 'pro' | 'max' | 'max20' | 'api'
    monthly_target_usd: float
    model_mix: dict[str, float]   # model → share (sums to 1.0)
    cache_hit_target: float       # 0.0–1.0
    burstiness: float             # 0.0 smooth → 1.5 spiky
    seed: int
    # Optional Copilot mapping for cross-vendor users
    copilot_username: str | None = None


# 10 synthetic profiles + a slot for Ada (whose real data is already on disk).
SYNTH_PROFILES: Final[list[Profile]] = [
    Profile("synth_alex",   "Alex Hartmann",     "engineering", "max20",
            monthly_target_usd=2800, model_mix={"claude-opus-4-7": 0.85, "claude-sonnet-4-6": 0.10, "claude-haiku-4-5-20251001": 0.05},
            cache_hit_target=0.96, burstiness=0.6, seed=1, copilot_username="synth_user_00005"),
    Profile("synth_morgan", "Morgan Sato",       "engineering", "max20",
            monthly_target_usd=1700, model_mix={"claude-opus-4-7": 0.40, "claude-sonnet-4-6": 0.50, "claude-haiku-4-5-20251001": 0.10},
            cache_hit_target=0.94, burstiness=0.4, seed=2, copilot_username="synth_user_00012"),
    Profile("synth_kai",    "Kai Bergström",     "data-and-ai",             "max",
            monthly_target_usd=650, model_mix={"claude-opus-4-7": 0.30, "claude-sonnet-4-6": 0.60, "claude-haiku-4-5-20251001": 0.10},
            cache_hit_target=0.80, burstiness=0.5, seed=3, copilot_username="synth_user_00077"),
    Profile("synth_priya",  "Priya Anand",       "data-and-ai",             "max",
            monthly_target_usd=520, model_mix={"claude-opus-4-7": 0.10, "claude-sonnet-4-6": 0.85, "claude-haiku-4-5-20251001": 0.05},
            cache_hit_target=0.82, burstiness=0.3, seed=4),
    Profile("synth_noor",   "Noor Tahir",        "product",             "max",
            monthly_target_usd=380, model_mix={"claude-opus-4-7": 0.20, "claude-sonnet-4-6": 0.70, "claude-haiku-4-5-20251001": 0.10},
            cache_hit_target=0.75, burstiness=0.5, seed=5, copilot_username="synth_user_00231"),
    Profile("synth_jules",  "Jules Quintero",    "platform",          "max",
            monthly_target_usd=1100, model_mix={"claude-opus-4-7": 0.55, "claude-sonnet-4-6": 0.40, "claude-haiku-4-5-20251001": 0.05},
            cache_hit_target=0.88, burstiness=1.2, seed=6),
    Profile("synth_diego",  "Diego Soto",        "platform",          "pro",
            monthly_target_usd=180, model_mix={"claude-opus-4-7": 0.05, "claude-sonnet-4-6": 0.35, "claude-haiku-4-5-20251001": 0.60},
            cache_hit_target=0.55, burstiness=0.6, seed=7),
    Profile("synth_emi",    "Emi Larsen",        "pmo",      "pro",
            monthly_target_usd=95, model_mix={"claude-opus-4-7": 0.0, "claude-sonnet-4-6": 0.20, "claude-haiku-4-5-20251001": 0.80},
            cache_hit_target=0.62, burstiness=0.4, seed=8, copilot_username="synth_user_00499"),
    # Pathological cache-bug victim — high spend, poor cache amortisation
    Profile("synth_chen",   "Chen Zhao",         "engineering", "api",
            monthly_target_usd=2200, model_mix={"claude-opus-4-7": 0.60, "claude-sonnet-4-6": 0.35, "claude-haiku-4-5-20251001": 0.05},
            cache_hit_target=0.40, burstiness=0.7, seed=9),
    # Light explorer / early adopter
    Profile("synth_ravi",   "Ravi Krishnan",     "pmo",      "pro",
            monthly_target_usd=220, model_mix={"claude-opus-4-7": 0.45, "claude-sonnet-4-6": 0.30, "claude-haiku-4-5-20251001": 0.25},
            cache_hit_target=0.50, burstiness=0.9, seed=10),
]


def _typical_turn_tokens(model: str, cache_hit: float, rng: random.Random) -> dict[str, int]:
    """Return a typical per-turn token shape.

    cache_hit drives the input/cache_read split:
      cache_hit=1.0 → ~all reads, tiny input
      cache_hit=0.4 → roughly half each (the pathological pattern)
    Output and cache_creation are more model-dependent than cache_hit-dependent.
    """
    base = {
        "claude-opus-4-7": dict(out_low=1200, out_high=4500, cache_high=800_000, cache_low=80_000),
        "claude-opus-4-6": dict(out_low=1000, out_high=3500, cache_high=600_000, cache_low=60_000),
        "claude-sonnet-4-6": dict(out_low=500,  out_high=2200, cache_high=200_000, cache_low=20_000),
        "claude-haiku-4-5-20251001": dict(out_low=80, out_high=600, cache_high=15_000, cache_low=2_000),
    }[model]

    output = rng.randint(base["out_low"], base["out_high"])
    cache_read = int(rng.uniform(base["cache_low"], base["cache_high"]) * cache_hit)
    # When cache_hit is high, input is tiny; when low, input replaces cache_read
    input_share = (1.0 - cache_hit) * rng.uniform(0.4, 0.7)
    input_ = int(cache_read * input_share / max(cache_hit, 1e-3)) if cache_hit > 0.05 else int(rng.uniform(base["cache_low"], base["cache_high"]) * 0.6)
    # Cache creation: more when cache_hit is moderate (new context added often), less when very high.
    cache_creation = int(rng.uniform(0.005, 0.02) * (cache_read + input_) * (1.5 - cache_hit))
    return {
        "input": max(input_, 5),
        "output": max(output, 50),
        "cache_creation": max(cache_creation, 50),
        "cache_read": max(cache_read, 0),
    }


def _turn_cost(model: str, tokens: dict[str, int]) -> float:
    r = RATES[model]
    return (
        tokens["input"] * r["input"]
        + tokens["output"] * r["output"]
        + tokens["cache_read"] * r["cache_read"]
        + tokens["cache_creation"] * r["cache_creation"]
    )


def _daily_pattern(days: int, total: float, burstiness: float, rng: random.Random) -> list[float]:
    """Return a length-`days` list of daily costs summing to `total`.

    burstiness=0 → smooth (uniform). burstiness=1.5 → very spiky (many zero days,
    a few big days). Implemented as a Gamma-distributed share with active-day filtering.
    """
    if days <= 0:
        return []
    # Higher burstiness → lower active-day probability, higher variance among active days
    p_active = max(0.25, 1.0 - 0.6 * burstiness)
    shape = max(0.4, 2.0 - burstiness)  # gamma shape parameter
    raw = []
    for _ in range(days):
        if rng.random() < p_active:
            raw.append(rng.gammavariate(shape, 1.0))
        else:
            raw.append(0.0)
    s = sum(raw)
    if s == 0:
        # Fallback: at least one active day
        raw[rng.randrange(days)] = 1.0
        s = 1.0
    return [r / s * total for r in raw]


def synthesise_user(profile: Profile, *, start_date: date, days: int = 30) -> dict:
    rng = random.Random(profile.seed)
    # Daily total cost pattern
    daily_totals = _daily_pattern(days, profile.monthly_target_usd, profile.burstiness, rng)

    daily_entries = []
    for day_idx, day_total in enumerate(daily_totals):
        if day_total < 0.005:
            continue
        d = start_date + timedelta(days=day_idx)
        model_breakdowns = []
        for model, share in profile.model_mix.items():
            target_cost = day_total * share
            if target_cost < 0.001:
                continue
            # Accumulate turns until we approximate target_cost
            agg = {"input": 0, "output": 0, "cache_creation": 0, "cache_read": 0}
            accumulated = 0.0
            turns_added = 0
            max_turns = 5000  # safety
            while accumulated < target_cost and turns_added < max_turns:
                tk = _typical_turn_tokens(model, profile.cache_hit_target, rng)
                turn_cost = _turn_cost(model, tk)
                if turn_cost <= 0:
                    break
                # Scale the LAST turn so accumulated matches target_cost closely
                if accumulated + turn_cost > target_cost:
                    scale = max(0.05, (target_cost - accumulated) / turn_cost)
                    for k in tk:
                        tk[k] = int(tk[k] * scale)
                    turn_cost = _turn_cost(model, tk)
                for k in agg:
                    agg[k] += tk[k]
                accumulated += turn_cost
                turns_added += 1
            actual_cost = _turn_cost(model, agg)
            if actual_cost <= 0:
                continue
            model_breakdowns.append({
                "modelName": model,
                "inputTokens": int(agg["input"]),
                "outputTokens": int(agg["output"]),
                "cacheCreationTokens": int(agg["cache_creation"]),
                "cacheReadTokens": int(agg["cache_read"]),
                "cost": round(actual_cost, 6),
            })
        if not model_breakdowns:
            continue
        day_input  = sum(b["inputTokens"]         for b in model_breakdowns)
        day_output = sum(b["outputTokens"]        for b in model_breakdowns)
        day_cc     = sum(b["cacheCreationTokens"] for b in model_breakdowns)
        day_cr     = sum(b["cacheReadTokens"]     for b in model_breakdowns)
        day_cost   = sum(b["cost"]                for b in model_breakdowns)
        daily_entries.append({
            "date": d.isoformat(),
            "inputTokens": day_input,
            "outputTokens": day_output,
            "cacheCreationTokens": day_cc,
            "cacheReadTokens": day_cr,
            "totalCost": round(day_cost, 6),
            "totalTokens": day_input + day_output + day_cc + day_cr,
            "modelsUsed": [b["modelName"] for b in model_breakdowns],
            "modelBreakdowns": model_breakdowns,
        })

    totals = {
        "inputTokens": sum(e["inputTokens"] for e in daily_entries),
        "outputTokens": sum(e["outputTokens"] for e in daily_entries),
        "cacheCreationTokens": sum(e["cacheCreationTokens"] for e in daily_entries),
        "cacheReadTokens": sum(e["cacheReadTokens"] for e in daily_entries),
        "totalCost": round(sum(e["totalCost"] for e in daily_entries), 6),
        "totalTokens": sum(e["totalTokens"] for e in daily_entries),
    }
    return {"daily": daily_entries, "totals": totals}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate synthetic ccusage daily JSON files.")
    parser.add_argument("--out-dir", type=Path, default=Path("data/claude_code"))
    parser.add_argument("--start-date", type=str, default="2026-04-15")
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args(argv)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    start = date.fromisoformat(args.start_date)
    written = []
    for profile in SYNTH_PROFILES:
        payload = synthesise_user(profile, start_date=start, days=args.days)
        path = args.out_dir / f"{profile.actor}.json"
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        written.append((profile.actor, profile.monthly_target_usd, payload["totals"]["totalCost"]))
    print(f"wrote {len(written)} synthetic ccusage exports to {args.out_dir}")
    print(f"{'actor':18s}  {'target_usd':>12s}  {'actual_usd':>12s}  {'delta_pct':>10s}")
    for actor, target, actual in written:
        delta = 100 * (actual - target) / target if target else 0
        print(f"{actor:18s}  ${target:>11.2f}  ${actual:>11.2f}  {delta:>+9.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
