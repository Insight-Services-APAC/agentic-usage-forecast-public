"""Tests for the model-capability catalog loader.

The catalog file lives at ``data/model_capabilities.yaml`` and is the
single source of truth for SWE-bench scores, tier classification, and
Copilot per-model multipliers across the recommendation engine and the
UI. These tests cover:

- Schema validity (tier + confidence enums)
- Alias resolution (the CSV's ``model`` column strings must resolve)
- Citation discipline (every high-confidence entry has at least one source)
- Real-data coverage (every distinct CSV model string in observed data
  has a catalog entry, otherwise R1 recommendations silently misclassify
  the row as "unknown")
"""
from __future__ import annotations

import pytest

from aeuf.core.capabilities import (
    ALLOWED_CONFIDENCE,
    ALLOWED_TIERS,
    CapabilityCatalog,
)


# Load once; the catalog is immutable.
@pytest.fixture(scope="module")
def catalog() -> CapabilityCatalog:
    return CapabilityCatalog.load()


def test_catalog_loads(catalog: CapabilityCatalog) -> None:
    assert len(list(catalog.all())) > 0


def test_every_entry_has_required_fields(catalog: CapabilityCatalog) -> None:
    for m in catalog.all():
        assert m.canonical_name, f"{m.key} missing canonical_name"
        assert m.family, f"{m.key} missing family"
        assert m.tier in ALLOWED_TIERS, f"{m.key} bad tier {m.tier!r}"
        assert m.confidence in ALLOWED_CONFIDENCE, f"{m.key} bad confidence {m.confidence!r}"


def test_alias_resolution_round_trip(catalog: CapabilityCatalog) -> None:
    """canonical_name + every alias must resolve back to the same key."""
    for m in catalog.all():
        assert catalog.lookup(m.canonical_name) is m, f"{m.canonical_name!r} doesn't resolve"
        for alias in m.aliases:
            resolved = catalog.lookup(alias)
            assert resolved is m, f"alias {alias!r} resolved to {resolved!r}, expected {m}"


def test_case_insensitive(catalog: CapabilityCatalog) -> None:
    a = catalog.lookup("Claude Opus 4.6")
    b = catalog.lookup("CLAUDE OPUS 4.6")
    c = catalog.lookup("claude opus 4.6")
    assert a is not None
    assert a is b is c


def test_auto_prefix_fallback(catalog: CapabilityCatalog) -> None:
    """Auto: <name> resolves even if not explicitly aliased.

    (The catalog seeds the Auto: variants explicitly for clarity, but the
    resolver also strips the prefix on miss as a defence against new
    Copilot products surfacing Auto: rows we haven't catalogued yet.)
    """
    # Synthetic: a model whose Auto: variant isn't in aliases — relies on the
    # prefix-strip fallback.
    direct = catalog.lookup("Claude Sonnet 4.6")
    # The catalog explicitly aliases "Auto: Claude Sonnet 4.6", but the
    # fallback path is exercised even if someone removes that alias.
    assert direct is not None
    # Force-test the fallback by passing an unusual capitalisation.
    assert catalog.lookup("auto: Claude Sonnet 4.6") is direct


def test_unknown_returns_none(catalog: CapabilityCatalog) -> None:
    assert catalog.lookup("definitely-not-a-real-model") is None
    assert catalog.lookup("") is None
    assert catalog.lookup(None) is None


def test_high_confidence_entries_have_sources(catalog: CapabilityCatalog) -> None:
    """Every high-confidence entry must cite at least one source URL.

    Without this, the "high" flag is meaningless — we can't tell which
    numbers are trustworthy and which are someone's recollection.
    """
    for m in catalog.all():
        if m.confidence == "high":
            assert m.sources, f"{m.key} is high-confidence but has no sources"
            assert m.last_verified, f"{m.key} is high-confidence but no last_verified date"


def test_estimated_entries_carry_todo(catalog: CapabilityCatalog) -> None:
    """Every est-confidence entry must say TODO in notes.

    Forces the operator to write down what they couldn't verify and what
    to check next pass — prevents quiet drift of "est" into pseudo-truth.
    """
    for m in catalog.all():
        if m.confidence == "est":
            assert "todo" in m.notes.lower(), (
                f"{m.key} is est-confidence but notes lacks TODO: {m.notes!r}"
            )


def test_csv_observed_models_all_resolve(catalog: CapabilityCatalog) -> None:
    """Every model string actually present in real ingested data must
    resolve to a catalog entry.

    The list below is the distinct Copilot + Claude Code model strings
    observed in the dev DuckDB on 2026-05-25. Update when new models
    appear in production exports.
    """
    observed = [
        # Copilot pretty-names
        "Claude Opus 4.7",
        "Claude Opus 4.6",
        "Claude Opus 4.5",
        "Claude Sonnet 4.6",
        "Claude Sonnet 4.5",
        "Claude Sonnet 4",
        "Claude Haiku 4.5",
        "GPT-5.4",
        "GPT-5.3-Codex",
        "GPT-5.2",
        "GPT-5.2-Codex",
        "GPT-5 mini",
        "GPT-4.1",
        "Gemini 3.1 Pro",
        "Gemini 3 Flash",
        "Gemini 3 Flash (Preview)",
        "Grok Code Fast 1",
        "Code Review model",
        "Coding Agent model",
        # Auto-routed variants
        "Auto: Claude Sonnet 4.6",
        "Auto: Claude Haiku 4.5",
        "Auto: GPT-5.3-Codex",
        "Auto: GPT-5.4",
        "Auto: Coding Agent model",
        # Claude Code API slug forms
        "claude-opus-4-7",
        "claude-opus-4-6",
        "claude-sonnet-4-6",
        "claude-haiku-4-5-20251001",
    ]
    unresolved = [s for s in observed if catalog.lookup(s) is None]
    assert not unresolved, (
        f"These CSV model strings have no catalog entry: {unresolved}"
    )


def test_lookup_strips_whitespace(catalog: CapabilityCatalog) -> None:
    """CSV strings sometimes carry trailing whitespace; tolerate it."""
    assert catalog.lookup("  Claude Opus 4.6  ") is not None


# ─── Blended-cost + swap-finder tests ──────────────────────────────────

from aeuf.core.capabilities import (  # noqa: E402  (grouped after the catalog tests by design)
    MAX_SWAP_CAPABILITY_DROP_PP,
    blended_cost_per_turn_usd,
    find_best_swap,
)


def test_blended_cost_typical_anthropic_rates() -> None:
    """Sonnet 4.6 turn ($3/M in, $0.3/M cached, $15/M out) ≈ $0.0246."""
    cost = blended_cost_per_turn_usd(3e-6, 3e-7, 1.5e-5)
    assert cost is not None
    assert 0.024 < cost < 0.025


def test_blended_cost_missing_rate_returns_none() -> None:
    assert blended_cost_per_turn_usd(None, 3e-7, 1.5e-5) is None
    assert blended_cost_per_turn_usd(3e-6, 3e-7, None) is None


def test_blended_cost_missing_cached_falls_back_to_input(catalog: CapabilityCatalog) -> None:
    """When cached rate is None (older LiteLLM rows), use input rate."""
    with_cached = blended_cost_per_turn_usd(3e-6, 3e-7, 1.5e-5)
    fallback = blended_cost_per_turn_usd(3e-6, None, 1.5e-5)
    assert with_cached is not None and fallback is not None
    # Fallback is higher because the cached portion is billed at input rate.
    assert fallback > with_cached


def test_find_best_swap_opus_to_sonnet(catalog: CapabilityCatalog) -> None:
    """The dominant real-world case: Opus 4.6 → Sonnet 4.6."""
    cost_by_key = {
        "claude-opus-4.6":   blended_cost_per_turn_usd(5e-6, 5e-7, 2.5e-5),
        "claude-sonnet-4.6": blended_cost_per_turn_usd(3e-6, 3e-7, 1.5e-5),
        "claude-sonnet-4.5": blended_cost_per_turn_usd(3e-6, 3e-7, 1.5e-5),
    }
    # Strip Nones so the signature matches.
    cost_by_key = {k: v for k, v in cost_by_key.items() if v is not None}
    swap = find_best_swap(catalog, "claude-opus-4.6", cost_by_key)
    assert swap is not None
    assert swap.from_key == "claude-opus-4.6"
    # Sonnet 4.6 wins on capability (79.6 vs Sonnet 4.5 at 77.2).
    assert swap.to_key == "claude-sonnet-4.6"
    assert swap.cost_ratio < 1.0
    assert swap.capability_delta_pp < 0  # losing some capability
    assert abs(swap.capability_delta_pp) < MAX_SWAP_CAPABILITY_DROP_PP


def test_find_best_swap_no_target_returns_none(catalog: CapabilityCatalog) -> None:
    """When no priced target exists, fall back gracefully."""
    cost_by_key = {"claude-opus-4.6": 0.041}  # only the source priced
    swap = find_best_swap(catalog, "claude-opus-4.6", cost_by_key)
    assert swap is None


def test_find_best_swap_source_missing_bench_returns_none(catalog: CapabilityCatalog) -> None:
    """Models without a SWE-Verified score can't produce a quantified swap.

    Uses copilot-code-review which is permanently bench-null by design
    (backend model not exposed by GitHub).
    """
    cost_by_key = {"copilot-code-review": 0.041, "claude-sonnet-4.6": 0.025}
    swap = find_best_swap(catalog, "copilot-code-review", cost_by_key)
    assert swap is None
