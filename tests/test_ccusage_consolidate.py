"""Tests for the multi-file, email-attributed ccusage consolidation."""
from __future__ import annotations

import pytest

from aeuf.adapters.claude_code import (
    CcusageSchemaError,
    consolidate_ccusage,
    transform,
)


def _payload(daily, *, project_on=False):
    """daily = [(date, [(model, in, out, cacheCreate, cacheRead, cost), ...]), ...]"""
    out = []
    for d, mbs in daily:
        entry = {"date": d, "modelBreakdowns": [
            {"modelName": m, "inputTokens": i, "outputTokens": o,
             "cacheCreationTokens": cc, "cacheReadTokens": cr, "cost": cost}
            for (m, i, o, cc, cr, cost) in mbs
        ]}
        if project_on:
            entry["project"] = "my-project"
        out.append(entry)
    return {"daily": out}


def test_consolidate_attributes_everything_to_email():
    p = _payload([("2026-05-01", [("sonnet-4-6", 10, 20, 30, 40, 1.5)])])
    df = consolidate_ccusage([p], email="x@y.com", source="t")
    assert set(df["actor_id"]) == {"claude-code:_:x@y.com"}
    assert set(df["vendor"]) == {"claude-code"}


def test_consolidate_different_machines_sum():
    """merge='sum' (different machines): same (date, model) with different tokens → summed."""
    a = _payload([("2026-05-01", [("sonnet-4-6", 10, 20, 30, 40, 1.0)])])
    b = _payload([("2026-05-01", [("sonnet-4-6", 1, 2, 3, 4, 0.25)])])
    df = consolidate_ccusage([a, b], email="x@y.com", source="t", merge="sum")
    assert len(df) == 1
    row = df.iloc[0]
    assert int(row["input_tokens"]) == 11 and int(row["output_tokens"]) == 22
    assert int(row["cache_creation_tokens"]) == 33 and int(row["cache_read_tokens"]) == 44
    assert round(float(row["native_cost_usd"]), 4) == 1.25


def test_consolidate_dedupes_identical_overlap_same_machine():
    """Same machine (merge='max', default): identical overlapping rows counted ONCE, not doubled."""
    a = _payload([
        ("2026-04-30", [("sonnet", 100, 50, 10, 5, 2.0)]),
        ("2026-05-01", [("sonnet", 200, 80, 20, 8, 6.0)]),   # overlap day
    ])
    b = _payload([
        ("2026-05-01", [("sonnet", 200, 80, 20, 8, 6.0)]),   # identical overlap → kept once
        ("2026-06-01", [("sonnet", 300, 90, 30, 9, 3.0)]),
    ])
    df = consolidate_ccusage([a, b], email="x@y.com", source="t")
    assert len(df) == 3                                        # Apr, May, Jun — May not duplicated
    assert round(float(df["native_cost_usd"].sum()), 4) == 11.0  # 2 + 6 + 3, NOT 17


def test_consolidate_same_machine_takes_most_complete_day():
    """merge='max' (default): when a day differs across same-machine exports (ccusage pruned the
    older logs, or an export's capture-day was partial), keep the MOST-COMPLETE copy, never sum."""
    may24_export = _payload([
        ("2026-05-05", [("opus", 9000, 1800000, 8000000, 411000000, 60.0)]),  # full: logs intact
        ("2026-05-24", [("opus", 21000, 400000, 1600000, 101000000, 10.0)]),  # partial capture-day
    ])
    jun06_export = _payload([
        ("2026-05-05", [("opus", 467, 107123, 487422, 17392864, 4.0)]),       # pruned: fewer tokens
        ("2026-05-24", [("opus", 25000, 2200000, 9500000, 1288000000, 25.0)]),  # now complete
    ])
    df = consolidate_ccusage([may24_export, jun06_export], email="x@y.com", source="t")
    assert len(df) == 2
    # May 5 → the fuller May-24 export ($60, not $4 and not summed $64); May 24 → the complete
    # June export ($25, not the partial $10). Total = 60 + 25 = 85.
    assert round(float(df["native_cost_usd"].sum()), 4) == 85.0


def test_consolidate_distinct_days_kept_separate():
    a = _payload([("2026-05-01", [("m", 1, 1, 1, 1, 0.1)])])
    b = _payload([("2026-05-02", [("m", 2, 2, 2, 2, 0.2)])])
    df = consolidate_ccusage([a, b], email="x@y.com", source="t")
    assert len(df) == 2
    assert round(float(df["native_cost_usd"].sum()), 4) == 0.3


def test_consolidate_rejects_group_by_project():
    p = _payload([("2026-05-01", [("m", 1, 1, 1, 1, 0.1)])], project_on=True)
    with pytest.raises(CcusageSchemaError, match="group-by-project"):
        consolidate_ccusage([p], email="x@y.com", source="t")


def test_consolidate_single_file_matches_plain_transform_hashes():
    """A single-file consolidation must produce the SAME identity hashes as a plain
    transform (so re-uploading via either path upserts, never duplicates)."""
    p = _payload([
        ("2026-05-01", [("sonnet-4-6", 10, 20, 30, 40, 1.5)]),
        ("2026-05-02", [("haiku-4-5", 5, 6, 7, 8, 0.2)]),
    ])
    via_cons = consolidate_ccusage([p], email="x@y.com", source="t")
    via_transform = transform(p, actor="x@y.com", source="t")
    assert set(via_cons["source_row_hash"]) == set(via_transform["source_row_hash"])


def test_consolidate_empty_payload():
    df = consolidate_ccusage([{"daily": []}], email="x@y.com", source="t")
    assert len(df) == 0


def test_consolidate_rejects_non_daily():
    with pytest.raises(CcusageSchemaError, match="daily"):
        consolidate_ccusage([{"sessions": []}], email="x@y.com", source="t")
