"""Tests for the Claude Code (ccusage --json) adapter."""
from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from aeuf.adapters.claude_code import (
    CcusageSchemaError,
    ingest,
    transform,
)
from aeuf.adapters.copilot import ingest as copilot_ingest
from aeuf.core.schema import column_names, duckdb_ddl

FIXTURE = Path(__file__).parent / "fixtures" / "claude_code_minimal.json"
COPILOT_FIXTURE = Path(__file__).parent / "fixtures" / "copilot_minimal.csv"


def test_round_trip_shape():
    events = ingest(FIXTURE, actor="alice", source="test")
    assert list(events.columns) == list(column_names())
    # 2 modelBreakdowns on 2026-05-01 + 1 on 2026-05-02 = 3 rows
    assert len(events) == 3


def test_copilot_only_columns_are_null():
    """repository and unit_type are Copilot dimensions; null (as string dtype)
    for token-native Claude Code rows."""
    events = ingest(FIXTURE, actor="alice", source="test")
    for col in ("repository", "unit_type"):
        assert events[col].dtype.name == "string", col
        assert events[col].isna().all(), col


def test_actor_id_format_without_org():
    events = ingest(FIXTURE, actor="alice", source="test")
    assert (events["actor_id"] == "claude-code:_:alice").all()
    assert events["org"].isna().all()


def test_actor_id_format_with_org():
    events = ingest(FIXTURE, actor="alice", org="synth-org-alpha", source="test")
    assert (events["actor_id"] == "claude-code:synth-org-alpha:alice").all()
    assert (events["org"] == "synth-org-alpha").all()


def test_token_columns_match_modelbreakdowns():
    events = ingest(FIXTURE, actor="alice", source="test")
    sonnet = events[events["model"] == "claude-sonnet-4-20250514"].iloc[0]
    assert sonnet["input_tokens"] == 100000
    assert sonnet["output_tokens"] == 20000
    assert sonnet["cache_creation_tokens"] == 25000
    assert sonnet["cache_read_tokens"] == 400000
    assert float(sonnet["native_cost_usd"]) == pytest.approx(2.8456)


def test_quantity_requests_null_for_claude_code():
    events = ingest(FIXTURE, actor="alice", source="test")
    assert events["quantity_requests"].isna().all()


def test_sku_null_for_claude_code():
    events = ingest(FIXTURE, actor="alice", source="test")
    assert events["sku"].isna().all()


def test_quota_columns_null_for_claude_code():
    events = ingest(FIXTURE, actor="alice", source="test")
    assert events["quota_tier"].isna().all()
    assert events["exceeds_quota"].isna().all()


def test_agent_kind_is_interactive():
    events = ingest(FIXTURE, actor="alice", source="test")
    assert (events["agent_kind"] == "interactive").all()


def test_product_and_vendor_constants():
    events = ingest(FIXTURE, actor="alice", source="test")
    assert (events["vendor"] == "claude-code").all()
    assert (events["product"] == "claude-code").all()


def test_native_cost_sum_matches_totals():
    raw = json.loads(FIXTURE.read_text())
    events = ingest(FIXTURE, actor="alice", source="test")
    expected = raw["totals"]["totalCost"]
    assert float(events["native_cost_usd"].sum()) == pytest.approx(expected, abs=1e-4)


def test_source_hash_stable_across_runs():
    a = ingest(FIXTURE, actor="alice", source="run-a")
    b = ingest(FIXTURE, actor="alice", source="run-b")
    pd.testing.assert_series_equal(
        a["source_row_hash"].reset_index(drop=True),
        b["source_row_hash"].reset_index(drop=True),
        check_names=False,
    )


def test_source_hash_unique_per_row():
    events = ingest(FIXTURE, actor="alice", source="test")
    assert events["source_row_hash"].nunique() == len(events)


def test_source_hash_changes_when_actor_changes():
    a = ingest(FIXTURE, actor="alice", source="test")
    b = ingest(FIXTURE, actor="bob", source="test")
    # No row hash should collide across actors (actor_id is in the hash input).
    assert set(a["source_row_hash"]).isdisjoint(set(b["source_row_hash"]))


def test_project_field_disambiguates_same_date_model():
    payload = {
        "daily": [
            {
                "date": "2026-05-01",
                "project": "proj-a",
                "modelBreakdowns": [
                    {"modelName": "claude-sonnet-4-20250514",
                     "inputTokens": 100, "outputTokens": 50,
                     "cacheCreationTokens": 0, "cacheReadTokens": 0,
                     "cost": 0.123}
                ],
            },
            {
                "date": "2026-05-01",
                "project": "proj-b",
                "modelBreakdowns": [
                    {"modelName": "claude-sonnet-4-20250514",
                     "inputTokens": 100, "outputTokens": 50,
                     "cacheCreationTokens": 0, "cacheReadTokens": 0,
                     "cost": 0.123}
                ],
            },
        ]
    }
    events = transform(payload, actor="alice", source="test")
    assert len(events) == 2
    # Identical tokens/cost/date/model but different project → distinct hashes.
    assert events["source_row_hash"].nunique() == 2


def test_empty_daily_yields_empty_dataframe():
    events = transform({"daily": []}, actor="alice", source="test")
    assert len(events) == 0
    assert list(events.columns) == list(column_names())


def test_daily_entry_without_breakdowns_is_skipped():
    payload = {"daily": [{"date": "2026-05-01", "modelsUsed": []}]}
    events = transform(payload, actor="alice", source="test")
    assert len(events) == 0


def test_missing_daily_raises():
    with pytest.raises(CcusageSchemaError, match="'daily'"):
        transform({"totals": {}}, actor="alice", source="test")


def test_top_level_not_dict_raises():
    with pytest.raises(CcusageSchemaError, match="expected dict"):
        transform([], actor="alice", source="test")  # type: ignore[arg-type]


def test_missing_modelname_raises():
    payload = {
        "daily": [
            {
                "date": "2026-05-01",
                "modelBreakdowns": [
                    {"inputTokens": 1, "outputTokens": 1, "cost": 0.01}
                ],
            }
        ]
    }
    with pytest.raises(CcusageSchemaError, match="modelName"):
        transform(payload, actor="alice", source="test")


def test_default_source_includes_filename_and_mtime():
    events = ingest(FIXTURE, actor="alice")
    src = events["source"].iloc[0]
    assert src.startswith("claude-code:claude_code_minimal.json:")
    assert src.split(":")[-1].isdigit()


def test_both_adapters_load_into_one_duckdb(tmp_path: Path):
    """Cross-vendor invariant: Copilot and Claude Code events coexist in one table."""
    db_path = tmp_path / "events.duckdb"
    cc = ingest(FIXTURE, actor="alice", source="test-cc")
    cp = copilot_ingest(COPILOT_FIXTURE, source="test-cp")

    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(duckdb_ddl())
        for name, df in (("staging_cc", cc), ("staging_cp", cp)):
            conn.register(name, df)
            conn.execute(
                f"INSERT OR IGNORE INTO events "
                f"SELECT * REPLACE (CAST(event_date AS DATE) AS event_date) FROM {name}"
            )
        total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        assert total == len(cc) + len(cp)

        vendors = {r[0] for r in conn.execute("SELECT DISTINCT vendor FROM events").fetchall()}
        assert vendors == {"copilot", "claude-code"}

        # Cross-vendor query: total cost per vendor sums cleanly.
        rows = conn.execute(
            "SELECT vendor, SUM(native_cost_usd) FROM events GROUP BY vendor ORDER BY vendor"
        ).fetchall()
        by_vendor = dict(rows)
        assert by_vendor["claude-code"] == pytest.approx(float(cc["native_cost_usd"].sum()))
        assert by_vendor["copilot"] == pytest.approx(float(cp["native_cost_usd"].sum()))
    finally:
        conn.close()
