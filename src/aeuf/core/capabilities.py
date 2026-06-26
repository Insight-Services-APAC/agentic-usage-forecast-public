"""Model capability + benchmark catalog.

Sibling to ``pricing.py`` (which handles per-token rates from LiteLLM).
This module covers SWE-bench scores, operational tier classification,
and Copilot per-model multipliers. Used by the recommendation engine to
produce capability-aware substitution advice rather than generic "use
Sonnet" suggestions.

The catalog file is ``data/model_capabilities.yaml``. See that file's
header for citation discipline and the alias rule.

Lookup is alias-resolving and case-insensitive: the CSV's
"Auto: Claude Opus 4.6" string resolves to the ``claude-opus-4.6`` entry
the same as "Claude Opus 4.6" or "claude-opus-4-6".

Example:
    cat = CapabilityCatalog.load()
    m = cat.lookup("Auto: Claude Opus 4.6")
    if m and m.swe_verified is not None:
        # produce concrete advice
        ...
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import yaml

DEFAULT_CATALOG_PATH: Final[Path] = Path("data/model_capabilities.yaml")

# Confidence values allowed in the catalog. Tests enforce this.
ALLOWED_CONFIDENCE: Final[frozenset[str]] = frozenset({"high", "med", "est"})

# Tier classification — drives recommendation logic (e.g. "swap frontier->workhorse").
ALLOWED_TIERS: Final[frozenset[str]] = frozenset(
    {"frontier", "workhorse", "lightweight", "router", "specialised"}
)


@dataclass(frozen=True)
class ModelCapability:
    """One row in the capability catalog."""

    key: str
    canonical_name: str
    aliases: tuple[str, ...]
    family: str
    tier: str
    swe_verified: float | None
    swe_pro_public: float | None
    copilot_multiplier_pre_jun_2026: float | None
    confidence: str
    sources: tuple[str, ...]
    notes: str
    last_verified: str | None

    @property
    def has_bench(self) -> bool:
        """True if at least one benchmark score is present."""
        return self.swe_verified is not None or self.swe_pro_public is not None


@dataclass
class CapabilityCatalog:
    """In-memory view of the capability YAML, with alias index."""

    by_key: dict[str, ModelCapability] = field(default_factory=dict)
    _alias_to_key: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | str | None = None) -> CapabilityCatalog:
        """Load and index the catalog from disk."""
        p = Path(path) if path else DEFAULT_CATALOG_PATH
        with p.open() as f:
            doc = yaml.safe_load(f) or {}

        by_key: dict[str, ModelCapability] = {}
        for key, raw in (doc.get("models") or {}).items():
            tier = raw["tier"]
            if tier not in ALLOWED_TIERS:
                raise ValueError(f"{key}: tier {tier!r} not in {ALLOWED_TIERS}")
            confidence = raw.get("confidence", "est")
            if confidence not in ALLOWED_CONFIDENCE:
                raise ValueError(f"{key}: confidence {confidence!r} not in {ALLOWED_CONFIDENCE}")
            by_key[key] = ModelCapability(
                key=key,
                canonical_name=raw["canonical_name"],
                aliases=tuple(raw.get("aliases") or []),
                family=raw["family"],
                tier=tier,
                swe_verified=_as_float_or_none(raw.get("swe_verified")),
                swe_pro_public=_as_float_or_none(raw.get("swe_pro_public")),
                copilot_multiplier_pre_jun_2026=_as_float_or_none(
                    raw.get("copilot_multiplier_pre_jun_2026")
                ),
                confidence=confidence,
                sources=tuple(raw.get("sources") or []),
                notes=raw.get("notes", "") or "",
                last_verified=raw.get("last_verified"),
            )

        catalog = cls(by_key=by_key)
        catalog._build_alias_index()
        return catalog

    @classmethod
    def load_cached(cls, path: Path | str | None = None) -> CapabilityCatalog:
        """Return a memoised catalog for the default path.

        Same return as :meth:`load`, but the default-path load is memoised
        so hot callers (e.g. ``patterns.detect_frontier_overreliance`` on
        every bootstrap request) don't reread the YAML. Cache survives for
        the lifetime of the importing process; pytest fixtures must call
        :meth:`clear_cache` between tests if they monkey-patch the YAML
        or want fresh disk reads (see ``tests/conftest.py``). Non-default
        paths bypass the cache because tests want fresh loads.
        """
        if path is not None:
            return cls.load(path)
        cached = _DEFAULT_CATALOG_CACHE.get("default")
        if cached is None:
            cached = cls.load()
            _DEFAULT_CATALOG_CACHE["default"] = cached
        return cached

    @classmethod
    def clear_cache(cls) -> None:
        """Drop the :meth:`load_cached` memoised entry. Test isolation only."""
        _DEFAULT_CATALOG_CACHE.clear()

    def _build_alias_index(self) -> None:
        idx: dict[str, str] = {}
        for key, m in self.by_key.items():
            idx[key.lower()] = key
            idx[m.canonical_name.lower()] = key
            for alias in m.aliases:
                idx[alias.lower()] = key
        self._alias_to_key = idx

    def lookup(self, model_str: str | None) -> ModelCapability | None:
        """Resolve a CSV model string (or alias) to a catalog entry.

        Returns None when no match found. Case-insensitive. Strips a single
        leading ``Auto: `` prefix on miss to match Copilot auto-router rows
        whose underlying model wasn't enumerated as an alias.
        """
        if not model_str:
            return None
        s = model_str.strip().lower()
        k = self._alias_to_key.get(s)
        if k is not None:
            return self.by_key[k]
        # Fallback: strip Copilot's "Auto: " prefix once and retry.
        prefix = "auto: "
        if s.startswith(prefix):
            return self.lookup(model_str.strip()[len("Auto: ") :])
        return None

    def all(self) -> Iterable[ModelCapability]:
        return self.by_key.values()


_DEFAULT_CATALOG_CACHE: dict[str, CapabilityCatalog] = {}


def _as_float_or_none(v: object) -> float | None:
    if v is None:
        return None
    return float(v)  # type: ignore[arg-type]


# ─── Swap suggestion ────────────────────────────────────────────────────

# Typical-turn token mix used to convert per-token rates into a single
# "$ per chat turn" comparable across models. Sourced from the AEUF
# research note (5k input, 1k output, 40% cached fraction). Tune from
# real export distribution analysis when available.
TYPICAL_TURN_INPUT_TOKENS: Final[int] = 5000
TYPICAL_TURN_OUTPUT_TOKENS: Final[int] = 1000
TYPICAL_TURN_CACHED_FRACTION: Final[float] = 0.4

# Max acceptable capability drop (in SWE-Verified percentage points) when
# proposing a swap. Beyond this, R1 falls back to generic advice rather
# than risk recommending a meaningful capability regression.
MAX_SWAP_CAPABILITY_DROP_PP: Final[float] = 5.0


def blended_cost_per_turn_usd(
    input_per_token: float | None,
    cached_per_token: float | None,
    output_per_token: float | None,
) -> float | None:
    """Compute a typical-turn $ cost for one model from its per-token rates.

    Uses ``TYPICAL_TURN_*`` constants for the token mix. Returns None when
    input or output rates are missing — the resulting number wouldn't be
    comparable across models. Cached rate defaults to input rate when
    None (older LiteLLM rows pre-cache-pricing).
    """
    if input_per_token is None or output_per_token is None:
        return None
    cached = cached_per_token if cached_per_token is not None else input_per_token
    input_billable = TYPICAL_TURN_INPUT_TOKENS * (1 - TYPICAL_TURN_CACHED_FRACTION)
    input_cached = TYPICAL_TURN_INPUT_TOKENS * TYPICAL_TURN_CACHED_FRACTION
    return (
        input_billable * input_per_token
        + input_cached * cached
        + TYPICAL_TURN_OUTPUT_TOKENS * output_per_token
    )


@dataclass(frozen=True)
class SwapSuggestion:
    """A concrete model-swap recommendation."""

    from_key: str
    to_key: str
    from_name: str
    to_name: str
    capability_delta_pp: float       # negative = lose capability
    cost_ratio: float                # 0.6 = 40% cheaper; 1.0 = same; >1 = more expensive
    rationale: str                   # human-readable one-liner


def find_best_swap(
    catalog: CapabilityCatalog,
    from_key: str,
    cost_by_key: dict[str, float],
) -> SwapSuggestion | None:
    """For ``from_key`` (typically a frontier model), find the cheapest
    workhorse-tier same-family target whose capability is within
    ``MAX_SWAP_CAPABILITY_DROP_PP`` of the source.

    ``cost_by_key`` maps catalog key → blended $/turn. Models missing
    from this map are not considered as targets (can't quote a saving).

    Returns None when no acceptable swap exists. The caller falls back
    to generic R1 advice.
    """
    src = catalog.by_key.get(from_key)
    if src is None or src.swe_verified is None:
        return None
    src_cost = cost_by_key.get(from_key)
    if src_cost is None or src_cost <= 0:
        return None

    candidates: list[tuple[float, ModelCapability, float]] = []
    for cand in catalog.all():
        if cand.key == from_key:
            continue
        if cand.family != src.family:
            continue
        if cand.tier not in {"workhorse", "lightweight"}:
            continue
        if cand.swe_verified is None:
            continue
        if (src.swe_verified - cand.swe_verified) > MAX_SWAP_CAPABILITY_DROP_PP:
            continue
        cand_cost = cost_by_key.get(cand.key)
        if cand_cost is None or cand_cost >= src_cost:
            continue
        candidates.append((cand_cost, cand, cand_cost / src_cost))

    if not candidates:
        return None
    # Cheapest acceptable target wins. Tie-break on higher capability.
    candidates.sort(key=lambda c: (c[0], -(c[1].swe_verified or 0)))
    cost, target, ratio = candidates[0]
    cap_delta = (target.swe_verified or 0.0) - (src.swe_verified or 0.0)
    pct_saved = (1 - ratio) * 100
    rationale = (
        f"Swap {src.canonical_name} → {target.canonical_name}: "
        f"{cap_delta:+.1f}pp SWE-Verified "
        f"({src.swe_verified:.1f} → {target.swe_verified:.1f}), "
        f"{pct_saved:.0f}% lower token cost per turn."
    )
    return SwapSuggestion(
        from_key=from_key,
        to_key=target.key,
        from_name=src.canonical_name,
        to_name=target.canonical_name,
        capability_delta_pp=round(cap_delta, 2),
        cost_ratio=round(ratio, 3),
        rationale=rationale,
    )
