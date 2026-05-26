"""Tests for the optimisation-pattern detectors.

Detectors are SQL queries against the canonical ``events`` table that
emit Finding records — evidence the Forecaster can render beside the
R1–R6 simulator toggles. These tests cover:

- Practice-group taxonomy on Optimisation (the labels we adopted from
  Microsoft's AI Engineering Coach).
- Trigger / no-trigger boundary for each detector.
- Defensive behaviour: missing events table must return [], never raise.
- Runner shape: detect_patterns returns JSON-shaped dicts.
"""
from __future__ import annotations

from pathlib import Path
from typing import get_args

import duckdb
import pandas as pd
import pytest

from aeuf.core.patterns import (
    CACHE_HIT_MIN_PROMPT_TOKENS,
    Finding,
    detect_cache_hit_starvation,
    detect_frontier_overreliance,
    detect_model_concentration,
    detect_patterns,
)
from aeuf.core.schema import column_names
from aeuf.core.store import connect, ensure_events_schema, insert_events
from aeuf.dashboard.lib.forecast import OPTIMISATIONS, PracticeGroup

# Derived from the Literal type — single source of truth. If PracticeGroup
# narrows or expands, this and every assertion using it follow automatically.
ALLOWED_GROUPS = set(get_args(PracticeGroup))


# ─── Practice-group taxonomy ──────────────────────────────────────────

def test_every_optimisation_has_valid_practice_group() -> None:
    for o in OPTIMISATIONS:
        assert o.practice_group in ALLOWED_GROUPS, (
            f"{o.code} has practice_group {o.practice_group!r} not in {ALLOWED_GROUPS}"
        )


def test_practice_groups_cover_every_reachable_bucket() -> None:
    # We deliberately narrowed PracticeGroup to the buckets R1–R6 actually
    # land in. Every advertised group must therefore appear, or the type
    # is over-broad and the UI will render an empty filter.
    groups = {o.practice_group for o in OPTIMISATIONS}
    assert groups == ALLOWED_GROUPS, (
        f"advertised {ALLOWED_GROUPS}, populated {groups} — narrow the "
        "PracticeGroup literal or add an R-toggle for the missing bucket"
    )


# ─── Fixtures ─────────────────────────────────────────────────────────

def _empty_db(tmp_path: Path) -> duckdb.DuckDBPyConnection:
    conn = connect(tmp_path / "events.duckdb")
    ensure_events_schema(conn)
    return conn


def _row(
    *, model: str, input_tokens: int = 0, cache_read_tokens: int = 0,
    native_cost_usd: float = 0.0, vendor: str = "claude-code",
    actor: str = "alice", date: str = "2026-04-01",
) -> dict:
    """One synthetic canonical-events row. Missing nullables default to None."""
    return {
        "event_date":            pd.Timestamp(date).date(),
        "actor_id":              f"{vendor}:_:{actor}",
        "org":                   None,
        "cost_center":           None,
        "vendor":                vendor,
        "product":               vendor,
        "agent_kind":            "interactive",
        "model":                 model,
        "sku":                   None,
        "quantity_requests":     None,
        "input_tokens":          input_tokens,
        "output_tokens":         0,
        "cache_read_tokens":     cache_read_tokens,
        "cache_creation_tokens": 0,
        "native_cost_usd":       native_cost_usd,
        "normalised_cost_usd":   None,
        "quota_tier":            None,
        "exceeds_quota":         None,
        "source":                "test",
        "source_row_hash":       f"h-{model}-{actor}-{date}-{input_tokens}-{native_cost_usd}",
    }


def _insert(conn: duckdb.DuckDBPyConnection, rows: list[dict]) -> None:
    df = pd.DataFrame(rows, columns=list(column_names()))
    insert_events(conn, df)


# ─── cache-hit-starvation ─────────────────────────────────────────────

def test_cache_hit_starvation_triggers_on_low_ratio(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    try:
        # input_tokens (fresh) and cache_read_tokens are DISJOINT in AEUF's
        # schema. Total prompt volume = 50M; only 1M came from cache → 2%
        # hit rate, well under the 10% floor.
        _insert(conn, [_row(model="Claude Sonnet 4.6",
                            input_tokens=49_000_000, cache_read_tokens=1_000_000)])
        finding = detect_cache_hit_starvation(conn)
        assert finding is not None
        assert finding.id == "cache-hit-starvation"
        assert finding.group == "context-management"
        assert "R2" in finding.related_codes and "R3" in finding.related_codes
        assert finding.evidence["cache_hit_ratio"] == pytest.approx(0.02)
        assert finding.evidence["prompt_total_tokens"] == 50_000_000
    finally:
        conn.close()


def test_cache_hit_starvation_clean_when_ratio_healthy(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    try:
        # 20M fresh + 30M cached → 60% hit rate.
        _insert(conn, [_row(model="Claude Sonnet 4.6",
                            input_tokens=20_000_000, cache_read_tokens=30_000_000)])
        assert detect_cache_hit_starvation(conn) is None
    finally:
        conn.close()


def test_cache_hit_starvation_clean_at_real_world_cache_dominance(tmp_path: Path) -> None:
    """Real AEUF data shows cache_read >> input once cache is warm — a healthy
    pattern that must NOT trigger. Regression test for the sign-inversion bug
    where the first cut compared cache/input instead of cache/(input+cache)."""
    conn = _empty_db(tmp_path)
    try:
        # ~99.996% hit rate — what real ccusage exports look like.
        _insert(conn, [_row(model="Claude Sonnet 4.6",
                            input_tokens=816_682, cache_read_tokens=18_517_803_946)])
        assert detect_cache_hit_starvation(conn) is None
    finally:
        conn.close()


def test_cache_hit_starvation_skips_low_volume(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    try:
        # Below the min-prompt-volume floor — too small to trust.
        small = CACHE_HIT_MIN_PROMPT_TOKENS - 1
        _insert(conn, [_row(model="Claude Sonnet 4.6",
                            input_tokens=small, cache_read_tokens=0)])
        assert detect_cache_hit_starvation(conn) is None
    finally:
        conn.close()


def test_cache_hit_starvation_ignores_other_vendors(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    try:
        # Copilot rows must NOT contribute (vendor's premium-request opacity
        # means cache_read_tokens is meaningless for that source).
        _insert(conn, [_row(model="claude-sonnet-3.7", vendor="copilot",
                            input_tokens=50_000_000, cache_read_tokens=0)])
        assert detect_cache_hit_starvation(conn) is None
    finally:
        conn.close()


# ─── frontier-overreliance ────────────────────────────────────────────

def test_frontier_overreliance_triggers_when_opus_dominant(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    try:
        # 90% of classified spend on Opus (frontier), 10% on Sonnet (workhorse).
        _insert(conn, [
            _row(model="Claude Opus 4.6", native_cost_usd=9_000.0),
            _row(model="Claude Sonnet 4.6", native_cost_usd=1_000.0, date="2026-04-02"),
        ])
        finding = detect_frontier_overreliance(conn)
        assert finding is not None
        assert finding.id == "frontier-overreliance"
        assert finding.related_codes == ("R1",)
        assert finding.evidence["frontier_share"] == pytest.approx(0.9)
        assert finding.evidence["unclassified_spend_usd"] == 0.0
    finally:
        conn.close()


def test_frontier_overreliance_clean_when_balanced(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    try:
        # 50/50 split: under the 80% share threshold.
        _insert(conn, [
            _row(model="Claude Opus 4.6", native_cost_usd=5_000.0),
            _row(model="Claude Sonnet 4.6", native_cost_usd=5_000.0, date="2026-04-02"),
        ])
        assert detect_frontier_overreliance(conn) is None
    finally:
        conn.close()


def test_frontier_overreliance_suppresses_when_unclassified_majority(
    tmp_path: Path,
) -> None:
    """Classified-majority guard: when most spend is on models the catalog
    can't classify, "X% of *classified* spend is frontier" is misleading."""
    conn = _empty_db(tmp_path)
    try:
        # $2K classified frontier vs $10K unclassified → only 17% classified.
        # Headline would falsely scream "frontier overreliance".
        _insert(conn, [
            _row(model="Claude Opus 4.6", native_cost_usd=2_000.0),
            _row(model="some-unknown-model", native_cost_usd=10_000.0, date="2026-04-02"),
        ])
        assert detect_frontier_overreliance(conn) is None
    finally:
        conn.close()


def test_frontier_overreliance_below_spend_floor_does_not_trigger(
    tmp_path: Path,
) -> None:
    """The $1,000 floor protects against single-day, single-user noise."""
    conn = _empty_db(tmp_path)
    try:
        _insert(conn, [_row(model="Claude Opus 4.6", native_cost_usd=500.0)])
        assert detect_frontier_overreliance(conn) is None
    finally:
        conn.close()


# ─── model-concentration ──────────────────────────────────────────────

def test_model_concentration_triggers_on_single_model(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    try:
        # One model carries 100% of spend, 1 distinct model → triggers.
        _insert(conn, [_row(model="Claude Sonnet 4.6", native_cost_usd=5_000.0)])
        finding = detect_model_concentration(conn)
        assert finding is not None
        assert finding.id == "model-concentration"
        assert finding.evidence["distinct_models"] == 1
        assert finding.evidence["top_share"] == pytest.approx(1.0)
    finally:
        conn.close()


def test_model_concentration_clean_when_diverse(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    try:
        # 4 distinct models, none dominant → no trigger (distinct >= 3).
        _insert(conn, [
            _row(model="Claude Opus 4.6", native_cost_usd=4_000.0),
            _row(model="Claude Sonnet 4.6", native_cost_usd=3_000.0, date="2026-04-02"),
            _row(model="Claude Haiku 4.5", native_cost_usd=2_000.0, date="2026-04-03"),
            _row(model="GPT-5.4",          native_cost_usd=1_000.0, date="2026-04-04"),
        ])
        assert detect_model_concentration(conn) is None
    finally:
        conn.close()


def test_model_concentration_below_spend_floor_does_not_trigger(
    tmp_path: Path,
) -> None:
    """$1,000 floor — one user with $500 of Sonnet over a day must not trip."""
    conn = _empty_db(tmp_path)
    try:
        _insert(conn, [_row(model="Claude Sonnet 4.6", native_cost_usd=500.0)])
        assert detect_model_concentration(conn) is None
    finally:
        conn.close()


# ─── Runner + defensive paths ─────────────────────────────────────────

def test_detect_patterns_returns_dict_shape(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    try:
        # Fixture deliberately trips THREE detectors at once:
        #   cache-hit-starvation — 50M fresh vs 10K cached → 0.02% hit rate
        #   frontier-overreliance — 100% Opus spend ($5K above the floor)
        #   model-concentration   — one model, 100% share, 1 distinct
        _insert(conn, [_row(model="Claude Opus 4.6",
                            input_tokens=50_000_000, cache_read_tokens=10_000,
                            native_cost_usd=5_000.0)])
        out = detect_patterns(conn)
        assert isinstance(out, list)
        ids = {f["id"] for f in out}
        expected = {"cache-hit-starvation", "frontier-overreliance",
                    "model-concentration"}
        assert ids == expected, (
            f"expected all three detectors to fire on this fixture, got {ids}"
        )
        for finding in out:
            assert {"id", "name", "group", "severity",
                    "related_codes", "headline", "evidence"} <= set(finding.keys())
            assert finding["group"] in ALLOWED_GROUPS
            assert isinstance(finding["related_codes"], list)
    finally:
        conn.close()


def test_detect_patterns_empty_when_no_events_table() -> None:
    # In-memory connection with no schema applied — every detector must
    # swallow the CatalogException and the runner must return [].
    conn = duckdb.connect(":memory:")
    try:
        assert detect_patterns(conn) == []
    finally:
        conn.close()


def test_finding_to_dict_round_trip() -> None:
    f = Finding(
        id="x", name="X", group="tool-mastery", severity="low",
        related_codes=("R1",), headline="hi", evidence={"a": 1},
    )
    d = f.to_dict()
    assert d["related_codes"] == ["R1"]
    assert d["evidence"] == {"a": 1}
