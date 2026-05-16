"""Recompute `normalised_cost_usd` on events from the canonical pricebook.

For Claude Code rows (token-native): normalised cost = sum over the four token
classes of (tokens × per-token rate from pricing).

For Copilot rows (request-native): normalised cost = native_cost_usd passthrough.
The honest alternative is null, since we lack token counts on Copilot rows and
cannot apply per-token rates. Passthrough preserves cross-vendor totals at the
cost of conflating the two cost views — flagged here so it's discoverable.

Rows whose model has no resolved pricing get normalised_cost_usd = NULL. They
appear in `pricing.missing_models()`.
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import duckdb

# DuckDB UPDATE that:
#   - resets normalised_cost_usd to NULL first (so models that lose pricing on
#     a subsequent refresh don't keep stale values)
#   - sets Claude-Code-style cost from tokens × rates when input_tokens IS NOT NULL
#     AND a pricing row exists
#   - sets Copilot-style passthrough cost when quantity_requests IS NOT NULL
#     (regardless of pricing match — passthrough doesn't require pricing)
_NORMALISE_SQL = """
UPDATE {events} SET normalised_cost_usd = NULL;

UPDATE {events} AS e SET normalised_cost_usd = (
    COALESCE(e.input_tokens, 0)          * COALESCE(p.input_cost_per_token, 0)
  + COALESCE(e.output_tokens, 0)         * COALESCE(p.output_cost_per_token, 0)
  + COALESCE(e.cache_read_tokens, 0)     * COALESCE(p.cache_read_cost_per_token, 0)
  + COALESCE(e.cache_creation_tokens, 0) * COALESCE(p.cache_creation_cost_per_token, 0)
)
FROM {pricing} AS p
WHERE e.vendor = p.vendor
  AND e.model = p.model
  AND e.input_tokens IS NOT NULL
  AND p.matched_litellm_key IS NOT NULL;

UPDATE {events} SET normalised_cost_usd = native_cost_usd
WHERE quantity_requests IS NOT NULL AND normalised_cost_usd IS NULL;
"""


def normalise(
    conn: duckdb.DuckDBPyConnection,
    *,
    events_table: str = "events",
    pricing_table: str = "pricing",
) -> tuple[int, int]:
    """Recompute normalised_cost_usd. Returns (rows_with_value, rows_null)."""
    # Make sure the pricing table exists — clearer error than a SQL bind failure.
    n_pricing = conn.execute(
        "SELECT COUNT(*) FROM information_schema.tables "
        "WHERE table_name = ?", [pricing_table],
    ).fetchone()[0]
    if not n_pricing:
        raise RuntimeError(
            f"pricing table {pricing_table!r} does not exist — "
            f"run `python -m aeuf.core.pricing refresh --db <db>` first"
        )

    for stmt in _NORMALISE_SQL.format(events=events_table, pricing=pricing_table).split(";"):
        s = stmt.strip()
        if s:
            conn.execute(s)
    with_value, null_rows = conn.execute(
        f"SELECT "
        f"  SUM(CASE WHEN normalised_cost_usd IS NOT NULL THEN 1 ELSE 0 END), "
        f"  SUM(CASE WHEN normalised_cost_usd IS NULL THEN 1 ELSE 0 END) "
        f"FROM {events_table}"
    ).fetchone()
    return int(with_value or 0), int(null_rows or 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Recompute normalised_cost_usd on events from the pricebook.",
    )
    parser.add_argument("--db", type=Path, required=True, help="DuckDB file.")
    args = parser.parse_args(argv)
    from aeuf.core.store import connect
    conn = connect(args.db)
    try:
        with_value, null_rows = normalise(conn)
        total = with_value + null_rows
        coverage = (with_value / total * 100) if total else 0.0
        print(
            f"normalised: {with_value:,}/{total:,} rows ({coverage:.1f}%); "
            f"{null_rows:,} rows null (unpriced model or null cost)"
        )
        # Side-by-side native vs normalised totals for quick reconciliation.
        rows = conn.execute(
            "SELECT vendor, "
            "  ROUND(SUM(native_cost_usd), 2) AS native_usd, "
            "  ROUND(SUM(normalised_cost_usd), 2) AS normalised_usd "
            "FROM events GROUP BY vendor ORDER BY vendor"
        ).fetchall()
        print("vendor totals:")
        for vendor, native_usd, norm_usd in rows:
            norm_str = f"${norm_usd:,.2f}" if norm_usd is not None else "(null)"
            print(f"  {vendor:14s}  native ${native_usd:,.2f}  normalised {norm_str}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
