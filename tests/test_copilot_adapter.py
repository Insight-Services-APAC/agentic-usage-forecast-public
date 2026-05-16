"""Tests for the GitHub Copilot adapter."""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from aeuf.adapters.copilot import (
    CopilotSchemaError,
    _derive_agent_kind,
    ingest,
    transform,
)
from aeuf.core.schema import column_names

FIXTURE = Path(__file__).parent / "fixtures" / "copilot_minimal.csv"


def test_fixture_round_trip_shape():
    events = ingest(FIXTURE, source="test")
    assert list(events.columns) == list(column_names())
    assert len(events) == 7


def test_actor_id_disambiguates_orgs():
    events = ingest(FIXTURE, source="test")
    # alice appears under synth-org-alpha and synth-org-beta in the fixture.
    by_actor = events.groupby("actor_id")["org"].nunique(dropna=True)
    # nunique returns 0 for actors whose every row has a null org (charlie); else ≤ 1.
    assert (by_actor <= 1).all(), "actor_id must not span multiple non-null orgs"
    alice_actors = events.loc[events["model"].isin(["GPT-4.1", "Claude Sonnet 4.6"]), "actor_id"]
    assert alice_actors.nunique() == 2, "the two alices in different orgs must be distinct actors"


def test_actor_id_handles_missing_org():
    events = ingest(FIXTURE, source="test")
    charlie = events[events["model"].eq("Auto: GPT-5.4")].iloc[0]
    assert charlie["actor_id"] == "copilot:_:charlie"
    assert pd.isna(charlie["org"])


def test_agent_kind_mapping_rules():
    sku = pd.Series([
        "copilot_premium_request",            # → interactive
        "coding_agent_premium_request",        # → coding-agent (SKU wins)
        "coding_agent_ai_credit",              # → coding-agent
        "copilot_premium_request",             # → code-review (by model)
        "copilot_premium_request",             # → auto-routed (by model)
        "coding_agent_premium_request",        # → coding-agent (SKU wins over Auto: prefix)
        "copilot_premium_request",             # → coding-agent (model name)
    ], dtype="string")
    model = pd.Series([
        "GPT-4.1",
        "Coding Agent model",
        "Coding Agent model",
        "Code Review model",
        "Auto: GPT-5.4",
        "Auto: Coding Agent model",
        "Coding Agent model",
    ], dtype="string")
    kind = _derive_agent_kind(sku, model)
    assert list(kind) == [
        "interactive",
        "coding-agent",
        "coding-agent",
        "code-review",
        "auto-routed",
        "coding-agent",
        "coding-agent",
    ]


def test_native_cost_equals_aic_gross_amount():
    raw = pd.read_csv(FIXTURE)
    events = ingest(FIXTURE, source="test")
    expected = raw["aic_gross_amount"].round(6).tolist()
    got = events["native_cost_usd"].astype(float).round(6).tolist()
    assert got == expected


def test_token_columns_all_null_for_copilot():
    events = ingest(FIXTURE, source="test")
    for c in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"):
        assert events[c].isna().all(), f"{c} should be null for Copilot rows"


def test_normalised_cost_is_null_after_adapter():
    events = ingest(FIXTURE, source="test")
    assert events["normalised_cost_usd"].isna().all()


def test_source_hash_is_stable_across_runs():
    a = ingest(FIXTURE, source="test")
    b = ingest(FIXTURE, source="other")
    # Source identifier does NOT affect the row hash (it depends on row content only).
    pd.testing.assert_series_equal(
        a["source_row_hash"].reset_index(drop=True),
        b["source_row_hash"].reset_index(drop=True),
        check_names=False,
    )


def test_source_hash_is_unique_per_row_in_fixture():
    events = ingest(FIXTURE, source="test")
    assert events["source_row_hash"].nunique() == len(events)


def test_exceeds_quota_decoded_to_bool():
    events = ingest(FIXTURE, source="test")
    assert events["exceeds_quota"].dtype.name == "boolean"
    # The fixture has one True (charlie's overage row) and six False rows.
    assert events["exceeds_quota"].sum() == 1


def test_quota_tier_is_int():
    events = ingest(FIXTURE, source="test")
    assert events["quota_tier"].dtype.name == "Int32"
    assert set(events["quota_tier"].dropna().unique().tolist()) == {0, 300, 1000}


def test_event_date_parses_to_datetime():
    events = ingest(FIXTURE, source="test")
    assert pd.api.types.is_datetime64_any_dtype(events["event_date"])
    assert events["event_date"].min().date().isoformat() == "2026-04-01"


def test_missing_source_columns_raises():
    df = pd.DataFrame({"date": ["2026-04-01"]})
    with pytest.raises(CopilotSchemaError, match="missing"):
        transform(df, source="test")


def test_default_source_includes_filename_and_mtime():
    events = ingest(FIXTURE)
    src = events["source"].iloc[0]
    assert src.startswith("copilot:copilot_minimal.csv:")
    assert src.split(":")[-1].isdigit()
