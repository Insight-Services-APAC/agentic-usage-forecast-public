"""Tests for the normalise step."""
from __future__ import annotations

from pathlib import Path

import pytest

from aeuf.adapters.claude_code import ingest as cc_ingest
from aeuf.adapters.copilot import ingest as cp_ingest
from aeuf.core.normalise import normalise
from aeuf.core.pricing import refresh
from aeuf.core.store import connect, ensure_events_schema, insert_events

LITELLM = Path(__file__).parent / "fixtures" / "litellm_subset.json"
COPILOT_CSV = Path(__file__).parent / "fixtures" / "copilot_minimal.csv"
CC_JSON = Path(__file__).parent / "fixtures" / "claude_code_minimal.json"


def _setup(tmp_path: Path, *, with_pricing: bool = True):
    db = tmp_path / "events.duckdb"
    conn = connect(db)
    ensure_events_schema(conn)
    insert_events(conn, cp_ingest(COPILOT_CSV, source="test-cp"))
    insert_events(conn, cc_ingest(CC_JSON, actor="alice", source="test-cc"))
    if with_pricing:
        refresh(conn, litellm_source=LITELLM)
    return conn


def test_normalise_requires_pricing_table(tmp_path: Path):
    conn = _setup(tmp_path, with_pricing=False)
    try:
        with pytest.raises(RuntimeError, match="pricing"):
            normalise(conn)
    finally:
        conn.close()


def test_claude_code_rows_recomputed_from_tokens(tmp_path: Path):
    conn = _setup(tmp_path)
    try:
        normalise(conn)
        # Expected: for the Sonnet row in the fixture:
        #   input=100000 × 3e-6   = 0.30
        #   output=20000  × 1.5e-5= 0.30
        #   cache_creation=25000 × 3.75e-6 = 0.09375
        #   cache_read=400000 × 3e-7      = 0.12
        # Total = 0.81375
        row = conn.execute(
            "SELECT normalised_cost_usd FROM events "
            "WHERE vendor='claude-code' AND model='claude-sonnet-4-20250514'"
        ).fetchone()
        assert row[0] == pytest.approx(0.81375, abs=1e-9)
    finally:
        conn.close()


def test_copilot_matched_rows_passthrough(tmp_path: Path):
    conn = _setup(tmp_path)
    try:
        normalise(conn)
        # GPT-4.1 has LiteLLM rates but Copilot rows have no token counts;
        # the passthrough rule still fires because quantity_requests IS NOT NULL.
        for native, norm in conn.execute(
            "SELECT native_cost_usd, normalised_cost_usd FROM events "
            "WHERE vendor='copilot' AND model='GPT-4.1'"
        ).fetchall():
            assert norm == pytest.approx(native)
    finally:
        conn.close()


def test_copilot_unmatched_rows_also_passthrough(tmp_path: Path):
    conn = _setup(tmp_path)
    try:
        normalise(conn)
        # Coding Agent model has no LiteLLM rates — but Copilot passthrough
        # doesn't require pricing, so normalised should still equal native.
        for native, norm in conn.execute(
            "SELECT native_cost_usd, normalised_cost_usd FROM events "
            "WHERE vendor='copilot' AND model='Coding Agent model'"
        ).fetchall():
            assert norm == pytest.approx(native)
    finally:
        conn.close()


def test_normalise_is_idempotent(tmp_path: Path):
    conn = _setup(tmp_path)
    try:
        normalise(conn)
        snapshot1 = conn.execute(
            "SELECT source_row_hash, normalised_cost_usd FROM events ORDER BY source_row_hash"
        ).fetchall()
        normalise(conn)
        snapshot2 = conn.execute(
            "SELECT source_row_hash, normalised_cost_usd FROM events ORDER BY source_row_hash"
        ).fetchall()
        assert snapshot1 == snapshot2
    finally:
        conn.close()


def test_normalise_clears_stale_values(tmp_path: Path):
    """If a previously-priced model loses pricing, its normalised value must be cleared."""
    conn = _setup(tmp_path)
    try:
        normalise(conn)
        # Sanity: Sonnet rows have non-null normalised cost.
        rows_before = conn.execute(
            "SELECT COUNT(*) FROM events "
            "WHERE vendor='claude-code' AND model='claude-sonnet-4-20250514' "
            "AND normalised_cost_usd IS NOT NULL"
        ).fetchone()[0]
        assert rows_before > 0
        # Forcibly remove pricing for Sonnet, then re-normalise.
        conn.execute(
            "DELETE FROM pricing WHERE vendor='claude-code' AND model='claude-sonnet-4-20250514'"
        )
        normalise(conn)
        rows_after = conn.execute(
            "SELECT COUNT(*) FROM events "
            "WHERE vendor='claude-code' AND model='claude-sonnet-4-20250514' "
            "AND normalised_cost_usd IS NOT NULL"
        ).fetchone()[0]
        assert rows_after == 0, "stale normalised values must be cleared when pricing is removed"
    finally:
        conn.close()


def test_returned_counts_match_table(tmp_path: Path):
    conn = _setup(tmp_path)
    try:
        with_value, null_rows = normalise(conn)
        total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        assert with_value + null_rows == total
        assert with_value > 0
    finally:
        conn.close()


def test_cross_vendor_total_normalised_cost_makes_sense(tmp_path: Path):
    """End-to-end sanity: normalised totals are positive and within an order of magnitude
    of native totals (passthrough on Copilot, recompute on Claude Code)."""
    conn = _setup(tmp_path)
    try:
        normalise(conn)
        rows = conn.execute(
            "SELECT vendor, "
            "  SUM(native_cost_usd) AS native, "
            "  SUM(normalised_cost_usd) AS norm "
            "FROM events GROUP BY vendor"
        ).fetchall()
        by_vendor = {v: (n, m) for v, n, m in rows}
        # Copilot: passthrough → equal totals
        cp_native, cp_norm = by_vendor["copilot"]
        assert cp_norm == pytest.approx(cp_native)
        # Claude Code: recomputed; sign of life only (rates are synthetic, so exact
        # match against native is not expected).
        cc_native, cc_norm = by_vendor["claude-code"]
        assert cc_norm > 0
        assert 0.1 * cc_native < cc_norm < 10 * cc_native
    finally:
        conn.close()
