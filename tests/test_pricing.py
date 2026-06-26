"""Tests for the pricebook."""
from __future__ import annotations

import hashlib
import os
import urllib.request
from pathlib import Path

import pandas as pd
import pytest

from aeuf.adapters.claude_code import ingest as cc_ingest
from aeuf.adapters.copilot import ingest as cp_ingest
from aeuf.core.pricing import (
    LITELLM_PIN_SHA256,
    LITELLM_URL,
    build_pricebook,
    fetch_litellm,
    missing_models,
    pricing_ddl,
    refresh,
    resolve_litellm_key,
)
from aeuf.core.store import connect, ensure_events_schema, insert_events

LITELLM = Path(__file__).parent / "fixtures" / "litellm_subset.json"
COPILOT_CSV = Path(__file__).parent / "fixtures" / "copilot_minimal.csv"
CC_JSON = Path(__file__).parent / "fixtures" / "claude_code_minimal.json"


@pytest.fixture
def litellm_data() -> dict:
    return fetch_litellm(LITELLM)


def test_fetch_strips_sample_spec(litellm_data: dict):
    assert "sample_spec" not in litellm_data
    assert "claude-sonnet-4-20250514" in litellm_data


def test_fetch_unknown_path_raises(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        fetch_litellm(tmp_path / "no-such-file.json")


def test_resolve_exact_match(litellm_data: dict):
    assert resolve_litellm_key(
        "claude-code", "claude-sonnet-4-20250514", litellm_data,
    ) == "claude-sonnet-4-20250514"


def test_resolve_slug_match(litellm_data: dict):
    # 'GPT-4.1' (Copilot) → slug 'gpt-4.1' → matches LiteLLM key directly.
    assert resolve_litellm_key("copilot", "GPT-4.1", litellm_data) == "gpt-4.1"


def test_resolve_prefix_match(litellm_data: dict):
    # 'GPT-5 mini' slug 'gpt-5-mini' resolves via the 'openai/' prefix.
    assert resolve_litellm_key("copilot", "GPT-5 mini", litellm_data) == "openai/gpt-5-mini"


def test_resolve_prefix_match_azure(litellm_data: dict):
    assert resolve_litellm_key("copilot", "GPT-4o mini", litellm_data) == "azure/gpt-4o-mini"


def test_resolve_skips_auto_routed(litellm_data: dict):
    assert resolve_litellm_key("copilot", "Auto: GPT-5.4", litellm_data) is None


def test_resolve_skips_known_unpriceable(litellm_data: dict):
    assert resolve_litellm_key("copilot", "Coding Agent model", litellm_data) is None
    assert resolve_litellm_key("copilot", "Code Review model", litellm_data) is None


def test_resolve_returns_none_for_fictional_model(litellm_data: dict):
    # 'Claude Sonnet 4.6' was invented by the synthetic data generator; no LiteLLM entry.
    assert resolve_litellm_key("copilot", "Claude Sonnet 4.6", litellm_data) is None


def test_build_pricebook_columns(litellm_data: dict):
    pairs = pd.DataFrame({"vendor": ["claude-code"], "model": ["claude-sonnet-4-20250514"]})
    pb = build_pricebook(pairs, litellm_data, source="test")
    assert set(pb.columns) == {
        "vendor", "model",
        "input_cost_per_token", "output_cost_per_token",
        "cache_read_cost_per_token", "cache_creation_cost_per_token",
        "cost_per_request", "matched_litellm_key", "source", "fetched_at",
    }
    row = pb.iloc[0]
    assert row["input_cost_per_token"] == pytest.approx(3e-6)
    assert row["cache_read_cost_per_token"] == pytest.approx(3e-7)
    assert row["matched_litellm_key"] == "claude-sonnet-4-20250514"


def test_build_pricebook_handles_unmatched(litellm_data: dict):
    pairs = pd.DataFrame({"vendor": ["copilot"], "model": ["Coding Agent model"]})
    pb = build_pricebook(pairs, litellm_data, source="test")
    row = pb.iloc[0]
    assert row["matched_litellm_key"] is None
    assert pd.isna(row["input_cost_per_token"])


def test_build_pricebook_deduplicates(litellm_data: dict):
    pairs = pd.DataFrame({
        "vendor": ["claude-code", "claude-code"],
        "model": ["claude-sonnet-4-20250514", "claude-sonnet-4-20250514"],
    })
    pb = build_pricebook(pairs, litellm_data, source="test")
    assert len(pb) == 1


def test_pricing_ddl_has_primary_key():
    ddl = pricing_ddl()
    assert "CREATE TABLE IF NOT EXISTS pricing" in ddl
    assert "PRIMARY KEY (vendor, model)" in ddl


def test_refresh_end_to_end(tmp_path: Path):
    """Ingest both adapters, refresh pricing, verify matched vs unmatched counts."""
    db = tmp_path / "events.duckdb"
    conn = connect(db)
    try:
        ensure_events_schema(conn)
        insert_events(conn, cp_ingest(COPILOT_CSV, source="test-cp"))
        insert_events(conn, cc_ingest(CC_JSON, actor="alice", source="test-cc"))

        pricebook = refresh(conn, litellm_source=LITELLM)
        # All three Claude Code models match LiteLLM exactly.
        cc_rows = pricebook[pricebook["vendor"] == "claude-code"]
        assert len(cc_rows) == 3
        assert cc_rows["matched_litellm_key"].notna().all()

        # Copilot: 'GPT-4.1' matches; Code Review/Coding Agent/Auto:/Claude Sonnet 4.6 do not.
        cp_rows = pricebook[pricebook["vendor"] == "copilot"]
        matched = cp_rows[cp_rows["matched_litellm_key"].notna()]
        assert "GPT-4.1" in matched["model"].tolist()
        unmatched = cp_rows[cp_rows["matched_litellm_key"].isna()]
        unmatched_names = set(unmatched["model"].tolist())
        for m in ("Code Review model", "Coding Agent model", "Auto: GPT-5.4",
                  "Auto: Coding Agent model", "Claude Sonnet 4.6"):
            assert m in unmatched_names, f"{m!r} expected to be unmatched"
    finally:
        conn.close()


def test_refresh_is_idempotent(tmp_path: Path):
    db = tmp_path / "events.duckdb"
    conn = connect(db)
    try:
        ensure_events_schema(conn)
        insert_events(conn, cc_ingest(CC_JSON, actor="alice", source="test"))
        refresh(conn, litellm_source=LITELLM)
        n1 = conn.execute("SELECT COUNT(*) FROM pricing").fetchone()[0]
        refresh(conn, litellm_source=LITELLM)
        n2 = conn.execute("SELECT COUNT(*) FROM pricing").fetchone()[0]
        assert n1 == n2, "second refresh should not add duplicate rows"
    finally:
        conn.close()


def test_missing_models_excludes_matched(tmp_path: Path):
    db = tmp_path / "events.duckdb"
    conn = connect(db)
    try:
        ensure_events_schema(conn)
        insert_events(conn, cp_ingest(COPILOT_CSV, source="test"))
        insert_events(conn, cc_ingest(CC_JSON, actor="alice", source="test"))
        refresh(conn, litellm_source=LITELLM)
        miss = missing_models(conn)
        assert "GPT-4.1" not in miss["model"].tolist()
        assert "claude-sonnet-4-20250514" not in miss["model"].tolist()
        # Unpriceable Copilot meta-models must appear.
        assert "Coding Agent model" in miss["model"].tolist()
        # Result is ordered by cost desc — sanity check the sort.
        assert miss["sum_native_cost_usd"].is_monotonic_decreasing
    finally:
        conn.close()


# ── LiteLLM SHA pin freshness — opt-in via AEUF_E2E=1 ────────────────────────
@pytest.mark.skipif(
    os.environ.get("AEUF_E2E") != "1",
    reason="opt-in: fetches the pinned LiteLLM URL. Run with AEUF_E2E=1 before bumping the pin.",
)
def test_litellm_pin_sha256_matches_remote():
    """When the LiteLLM pin SHA is bumped, the bytes' sha256 must be updated together.

    Run pre-merge whenever `LITELLM_PIN_SHA` changes:
        AEUF_E2E=1 pytest -k pin_sha256
    Without this gate, a contributor bumping the SHA and forgetting the
    sha256 only finds out at runtime when admin clicks "Refresh pricing"
    and the app raises ValueError. This test is the pre-merge tripwire.
    """
    with urllib.request.urlopen(LITELLM_URL, timeout=30) as resp:
        raw = resp.read()
    digest = hashlib.sha256(raw).hexdigest()
    assert digest == LITELLM_PIN_SHA256, (
        f"LiteLLM pinned URL {LITELLM_URL} returned sha256={digest}, "
        f"but pricing.py declares LITELLM_PIN_SHA256={LITELLM_PIN_SHA256}. "
        f"Either GitHub force-pushed the pinned commit (unlikely) or you "
        f"bumped LITELLM_PIN_SHA without updating LITELLM_PIN_SHA256."
    )
