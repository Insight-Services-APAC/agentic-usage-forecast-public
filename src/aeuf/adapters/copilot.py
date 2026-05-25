"""GitHub Copilot enterprise billing CSV → canonical events.

Source shape and column semantics documented in /workspace/AGENTS.md §Data sources.
"""
from __future__ import annotations

import argparse
import hashlib
import logging
from pathlib import Path
from typing import Final

import pandas as pd

from aeuf.core.schema import column_names, validate_dataframe

log = logging.getLogger(__name__)

VENDOR: Final[str] = "copilot"

EXPECTED_SOURCE_COLUMNS: Final[frozenset[str]] = frozenset({
    "date", "username", "product", "sku", "model", "quantity", "unit_type",
    "applied_cost_per_quantity", "gross_amount", "discount_amount", "net_amount",
    "exceeds_quota", "total_monthly_quota", "organization", "cost_center_name",
    "aic_quantity", "aic_gross_amount",
})

# Columns hashed to form the per-row idempotency key. Order is part of the contract —
# changing it invalidates every previously-ingested hash.
HASH_COLUMNS: Final[tuple[str, ...]] = (
    "date", "username", "organization", "cost_center_name",
    "product", "sku", "model", "quantity", "aic_quantity",
)


class CopilotSchemaError(ValueError):
    """The supplied DataFrame does not look like a Copilot enterprise export."""


def _derive_agent_kind(sku: pd.Series, model: pd.Series) -> pd.Series:
    """Map (sku, model) → agent_kind.

    Honest about what the data supports: Copilot's premium-request CSV cannot
    distinguish inline-completion from chat from ask-mode, so all three collapse
    into 'interactive'. Order of rules: SKU is more authoritative than model for
    the activity dimension, so SKU-driven rules are applied last (they win on
    rows like coding_agent_premium_request + 'Auto: Coding Agent model').
    """
    kind = pd.Series("interactive", index=sku.index, dtype="string")
    kind = kind.mask(model.eq("Code Review model"), "code-review")
    kind = kind.mask(model.str.startswith("Auto:", na=False), "auto-routed")
    kind = kind.mask(model.eq("Coding Agent model"), "coding-agent")
    kind = kind.mask(sku.str.startswith("coding_agent_", na=False), "coding-agent")
    return kind


def _to_nullable_bool(s: pd.Series) -> pd.Series:
    """Coerce a column that may contain bools or 'True'/'False' strings to nullable boolean."""
    if pd.api.types.is_bool_dtype(s):
        return s.astype("boolean")
    return s.astype("string").str.strip().str.lower().eq("true").astype("boolean")


def _row_hash(df: pd.DataFrame) -> pd.Series:
    """Stable blake2s-128 hex digest of HASH_COLUMNS, joined by ASCII unit separator."""
    parts = [df[c].astype("string").fillna("") for c in HASH_COLUMNS]
    joined = parts[0].copy()
    for p in parts[1:]:
        joined = joined.str.cat(p, sep="\x1f")

    def _h(s: str) -> str:
        return hashlib.blake2s(s.encode("utf-8"), digest_size=16).hexdigest()

    return joined.map(_h).astype("string")


def _drop_sidecar_rows(df: pd.DataFrame) -> pd.DataFrame:
    """Drop GitHub's quota=0 sidecar duplicate rows.

    Behaviour adopted from the MIT-licensed UBB-Business-Value-Analyser
    (vendor/UBB-BVA/, file `docs/js/parser.js`): during certain backfill
    windows (notably Apr 24-30 2026) GitHub's internal sidecar service
    emits parallel CSV rows for each genuine premium-request usage
    record. The sidecar row uses `total_monthly_quota = 0` while the
    canonical row carries the user's real quota (300 / 1000 / INT_MAX).
    Including both inflates PRU, gross, and overage totals — observed
    ~24% inflation on the April 2026 export.

    Our existing hash-based row dedup did NOT catch these because the
    sidecar rows carry slightly different `quantity` / `aic_quantity`
    values than their canonical siblings, so the hashes differ.

    **Sibling-aware rule (refinement of UBB-BVA's blanket drop):** drop a
    quota=0 row ONLY when the same (username, date) appears elsewhere in
    the export with a non-zero quota. This preserves legitimate quota=0
    rows in datasets that don't follow GitHub's sidecar pattern (e.g.,
    our own synthetic test data, where 80% of rows are quota=0 by design)
    while still cutting GitHub's real sidecar duplicates.
    """
    if "total_monthly_quota" not in df.columns:
        return df.reset_index(drop=True)
    quota = df["total_monthly_quota"].fillna(-1).astype("Int64")
    is_zero = quota == 0
    if not is_zero.any():
        return df.reset_index(drop=True)
    # Build the set of (username, date) keys that have a NON-zero sibling.
    non_zero = df.loc[~is_zero, ["username", "date"]]
    has_sibling = pd.MultiIndex.from_arrays(
        [non_zero["username"].astype(str), non_zero["date"].astype(str)]
    ).unique()
    zero_keys = pd.MultiIndex.from_arrays([
        df.loc[is_zero, "username"].astype(str),
        df.loc[is_zero, "date"].astype(str),
    ])
    drop_mask = pd.Series(False, index=df.index)
    drop_mask.loc[is_zero] = zero_keys.isin(has_sibling)
    n_drop = int(drop_mask.sum())
    if n_drop > 0:
        log.info(
            "copilot adapter: dropped %d quota=0 sidecar duplicates of "
            "non-zero-quota siblings (~%.1f%% of %d). Numeric totals now "
            "align with GitHub's billing preview tool.",
            n_drop, 100.0 * n_drop / len(df), len(df),
        )
    return df.loc[~drop_mask].reset_index(drop=True)


def transform(raw: pd.DataFrame, *, source: str) -> pd.DataFrame:
    """Project a Copilot DataFrame onto the canonical schema."""
    missing = EXPECTED_SOURCE_COLUMNS - set(raw.columns)
    if missing:
        raise CopilotSchemaError(f"Copilot export missing columns: {sorted(missing)}")

    df = _drop_sidecar_rows(raw)
    for c in ("username", "product", "sku", "model", "organization", "cost_center_name"):
        df[c] = df[c].astype("string")

    out = pd.DataFrame(index=df.index)
    out["event_date"] = pd.to_datetime(df["date"])
    org_for_id = df["organization"].fillna("_")
    out["actor_id"] = (VENDOR + ":" + org_for_id + ":" + df["username"]).astype("string")
    out["org"] = df["organization"]
    out["cost_center"] = df["cost_center_name"]
    out["vendor"] = pd.Series(VENDOR, index=df.index, dtype="string")
    out["product"] = df["product"]
    out["agent_kind"] = _derive_agent_kind(df["sku"], df["model"])
    out["model"] = df["model"]
    out["sku"] = df["sku"]
    out["quantity_requests"] = df["quantity"].astype("Float64")
    out["input_tokens"] = pd.Series(pd.NA, index=df.index, dtype="Int64")
    out["output_tokens"] = pd.Series(pd.NA, index=df.index, dtype="Int64")
    out["cache_read_tokens"] = pd.Series(pd.NA, index=df.index, dtype="Int64")
    out["cache_creation_tokens"] = pd.Series(pd.NA, index=df.index, dtype="Int64")
    # Chosen over gross_amount: aic_gross_amount is the inference-cost view, which
    # is the apples-to-apples number for cross-vendor forecasting. Retail/net/discount
    # detail is intentionally not on the canonical row — recover from raw if needed.
    out["native_cost_usd"] = df["aic_gross_amount"].astype("Float64")
    out["normalised_cost_usd"] = pd.Series(pd.NA, index=df.index, dtype="Float64")
    out["quota_tier"] = df["total_monthly_quota"].astype("Int32")
    out["exceeds_quota"] = _to_nullable_bool(df["exceeds_quota"])
    out["source"] = pd.Series(source, index=df.index, dtype="string")
    out["source_row_hash"] = _row_hash(df)

    out = out[list(column_names())]
    validate_dataframe(out)
    return out


def load_csv(path: Path | str) -> pd.DataFrame:
    """Read a Copilot CSV with stable types up front (no late pandas inference)."""
    return pd.read_csv(
        path,
        dtype={
            "username": "string",
            "product": "string",
            "sku": "string",
            "model": "string",
            "unit_type": "string",
            "organization": "string",
            "cost_center_name": "string",
        },
        parse_dates=["date"],
    )


def ingest(path: Path | str, *, source: str | None = None) -> pd.DataFrame:
    """End-to-end: CSV path → canonical events DataFrame."""
    p = Path(path)
    if source is None:
        source = f"{VENDOR}:{p.name}:{int(p.stat().st_mtime)}"
    return transform(load_csv(p), source=source)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest a GitHub Copilot enterprise CSV.")
    parser.add_argument("csv", type=Path, help="Path to the Copilot CSV.")
    parser.add_argument("--source", default=None, help="Override source identifier.")
    parser.add_argument(
        "--db", type=Path, default=None,
        help="DuckDB file to load events into. If omitted, only summarises.",
    )
    args = parser.parse_args(argv)
    events = ingest(args.csv, source=args.source)

    print(f"rows: {len(events):,}")
    print(f"unique actors: {events['actor_id'].nunique():,}")
    d0, d1 = events["event_date"].min().date(), events["event_date"].max().date()
    print(f"date range: {d0} -> {d1}")
    print(f"agent_kind: {events['agent_kind'].value_counts().to_dict()}")
    print(f"native_cost_usd sum: ${float(events['native_cost_usd'].sum()):,.2f}")
    print(f"hash uniqueness: {events['source_row_hash'].nunique():,} / {len(events):,}")

    if args.db is not None:
        from aeuf.core.store import connect, ensure_events_schema, insert_events
        conn = connect(args.db)
        try:
            ensure_events_schema(conn)
            new_rows, total = insert_events(conn, events)
            print(f"loaded {new_rows:,} new rows into {args.db} (total now {total:,})")
        finally:
            conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
