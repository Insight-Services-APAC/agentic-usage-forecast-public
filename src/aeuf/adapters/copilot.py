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

# Columns the canonical projection actually consumes. Their absence means the
# file is not a usable Copilot export, so we hard-fail. Kept deliberately tight
# so the adapter rides out GitHub's format drift (it has dropped and added
# columns more than once — see _detect_format).
REQUIRED_SOURCE_COLUMNS: Final[frozenset[str]] = frozenset({
    "date", "username", "product", "sku", "model", "quantity",
    "organization", "cost_center_name", "aic_quantity", "aic_gross_amount",
})

# Columns GitHub has carried at various times but which the canonical row can
# survive without. Tolerated whether present or absent. Known drift:
#   - premiumRequestUsageReport (≤ Apr 2026): had `exceeds_quota`, no `repository`.
#   - AIUsageReport (May 2026+): dropped `exceeds_quota`, added `repository`,
#     and `total_monthly_quota` went to 0 (per-seat quota retired).
#   - AIUsageReport (Jun 2026+, all-credit billing): `total_monthly_quota`
#     returned as a pooled allowance; `sku`/`unit_type` flipped from
#     premium-request to ai-credit (see module docstring & AGENTS.md).
OPTIONAL_SOURCE_COLUMNS: Final[frozenset[str]] = frozenset({
    "unit_type", "applied_cost_per_quantity", "gross_amount",
    "discount_amount", "net_amount", "total_monthly_quota",
    "exceeds_quota", "repository",
})

# Columns hashed to form the per-row idempotency key. This is the row's IDENTITY
# (the bucket the usage belongs to) — deliberately NOT the measures (`quantity`,
# `aic_quantity`, cost). That makes re-ingesting a partial-month export upsert
# correctly: when GitHub revises a still-open day, the row keeps the same hash and
# `INSERT OR REPLACE` overwrites the prior measures instead of inserting a twin.
# Order is part of the contract — changing it invalidates every previously-stored
# hash, so the events table must be rebuilt (re-ingest the cumulative export).
# `repository` is absent from pre-AIUsageReport files; _row_hash treats a missing
# source column as empty so the digest stays stable across formats.
HASH_COLUMNS: Final[tuple[str, ...]] = (
    "date", "username", "organization", "cost_center_name",
    "product", "sku", "model", "repository",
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
    """Stable blake2s-128 hex digest of HASH_COLUMNS, joined by ASCII unit separator.

    A HASH_COLUMN absent from the source (e.g. `repository` in pre-AIUsageReport
    files) contributes an empty string, so the digest is stable as GitHub's
    export shape drifts.
    """
    empty = pd.Series("", index=df.index, dtype="string")
    parts = [
        (df[c].astype("string").fillna("") if c in df.columns else empty)
        for c in HASH_COLUMNS
    ]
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


def _detect_format(columns: set[str]) -> str:
    """Best-effort label for the source export shape (for logging/provenance only)."""
    if "exceeds_quota" in columns:
        return "premiumRequestUsageReport"  # ≤ Apr 2026
    if "repository" in columns:
        return "AIUsageReport"               # May 2026+
    return "unknown"


def transform(raw: pd.DataFrame, *, source: str) -> pd.DataFrame:
    """Project a Copilot DataFrame onto the canonical schema.

    Tolerant of GitHub's export drift: only REQUIRED_SOURCE_COLUMNS must be
    present. Optional columns (`exceeds_quota`, `total_monthly_quota`,
    `repository`) are filled with NA when GitHub omits them in a given export.
    """
    missing = REQUIRED_SOURCE_COLUMNS - set(raw.columns)
    if missing:
        raise CopilotSchemaError(f"Copilot export missing required columns: {sorted(missing)}")

    cols = set(raw.columns)
    log.info(
        "copilot adapter: detected %s format (%d source columns; "
        "exceeds_quota=%s, repository=%s, total_monthly_quota=%s)",
        _detect_format(cols), len(cols),
        "exceeds_quota" in cols, "repository" in cols, "total_monthly_quota" in cols,
    )

    df = _drop_sidecar_rows(raw)
    for c in ("username", "product", "sku", "model", "organization", "cost_center_name"):
        df[c] = df[c].astype("string")

    out = pd.DataFrame(index=df.index)
    out["event_date"] = pd.to_datetime(df["date"])
    org_for_id = df["organization"].fillna("_")
    out["actor_id"] = (VENDOR + ":" + org_for_id + ":" + df["username"]).astype("string")
    out["org"] = df["organization"]
    out["cost_center"] = df["cost_center_name"]
    # repository: new per-repo attribution dimension (AIUsageReport, May 2026+).
    # NA when the export predates it (premiumRequestUsageReport) or leaves it blank.
    if "repository" in df.columns:
        out["repository"] = df["repository"].astype("string")
    else:
        out["repository"] = pd.Series(pd.NA, index=df.index, dtype="string")
    out["vendor"] = pd.Series(VENDOR, index=df.index, dtype="string")
    out["product"] = df["product"]
    out["agent_kind"] = _derive_agent_kind(df["sku"], df["model"])
    out["model"] = df["model"]
    out["sku"] = df["sku"]
    out["quantity_requests"] = df["quantity"].astype("Float64")
    # unit_type qualifies quantity_requests: 'requests' (≤May) vs 'ai-credits'
    # (Jun+ all-credit billing). Captured so downstream never sums across units.
    if "unit_type" in df.columns:
        out["unit_type"] = df["unit_type"].astype("string")
    else:
        out["unit_type"] = pd.Series(pd.NA, index=df.index, dtype="string")
    out["input_tokens"] = pd.Series(pd.NA, index=df.index, dtype="Int64")
    out["output_tokens"] = pd.Series(pd.NA, index=df.index, dtype="Int64")
    out["cache_read_tokens"] = pd.Series(pd.NA, index=df.index, dtype="Int64")
    out["cache_creation_tokens"] = pd.Series(pd.NA, index=df.index, dtype="Int64")
    # Chosen over gross_amount: aic_gross_amount is the inference-cost view, which
    # is the apples-to-apples number for cross-vendor forecasting. Retail/net/discount
    # detail is intentionally not on the canonical row — recover from raw if needed.
    out["native_cost_usd"] = df["aic_gross_amount"].astype("Float64")
    out["normalised_cost_usd"] = pd.Series(pd.NA, index=df.index, dtype="Float64")
    # quota_tier / exceeds_quota: GitHub stopped emitting these in the May 2026
    # AIUsageReport (quota went to 0, exceeds_quota dropped) and partially
    # restored a pooled total_monthly_quota in June. Fill NA when absent rather
    # than failing — nothing downstream treats them as required.
    if "total_monthly_quota" in df.columns:
        out["quota_tier"] = df["total_monthly_quota"].astype("Int32")
    else:
        out["quota_tier"] = pd.Series(pd.NA, index=df.index, dtype="Int32")
    if "exceeds_quota" in df.columns:
        out["exceeds_quota"] = _to_nullable_bool(df["exceeds_quota"])
    else:
        out["exceeds_quota"] = pd.Series(pd.NA, index=df.index, dtype="boolean")
    out["source"] = pd.Series(source, index=df.index, dtype="string")
    out["source_row_hash"] = _row_hash(df)

    out = _aggregate_to_identity(out)
    out = out[list(column_names())]
    validate_dataframe(out)
    return out


# How each non-identity column folds when source lines share one identity.
# Measures are additive; the quota signals take the strongest line (a bucket
# exceeded quota if ANY line did); everything else is constant within the
# identity (it IS the identity, or derives from it) so "first" is exact.
_AGG_OVERRIDES: Final[dict[str, str]] = {
    "quantity_requests": "sum",
    "native_cost_usd": "sum",
    "exceeds_quota": "max",   # any True wins
    "quota_tier": "max",
}


def _aggregate_to_identity(out: pd.DataFrame) -> pd.DataFrame:
    """Collapse source lines sharing one identity into a single canonical row.

    The canonical grain is one row per `(date, actor, product, sku, model,
    repository)` — exactly the identity in `source_row_hash`. Real GitHub exports
    already arrive at that grain, so the common path returns unchanged after a
    single O(n) duplicate scan (no groupby). Line-level inputs (the synthetic
    generator emits many lines per bucket) are folded per `_AGG_OVERRIDES`, which
    preserves totals while enforcing the grain so the identity stays a valid
    upsert key.
    """
    if not out["source_row_hash"].duplicated().any():
        return out
    n_lines, n_ident = len(out), out["source_row_hash"].nunique()
    dtypes = out.dtypes
    agg = {c: _AGG_OVERRIDES.get(c, "first") for c in out.columns
           if c != "source_row_hash"}
    grouped = out.groupby("source_row_hash", sort=False, as_index=False).agg(agg)
    # groupby can widen/relax extension dtypes (e.g. Int32→Int64); restore them so
    # the DuckDB load and schema validation stay exact.
    for c in grouped.columns:
        if grouped[c].dtype != dtypes[c]:
            grouped[c] = grouped[c].astype(dtypes[c])
    log.info(
        "copilot adapter: collapsed %d source lines into %d identity rows "
        "(summed measures to the canonical grain).", n_lines, n_ident,
    )
    return grouped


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
            "repository": "string",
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
