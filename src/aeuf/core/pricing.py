"""Canonical pricebook sourced from LiteLLM.

LiteLLM publishes a community-maintained per-token price table at:

  https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json

ccusage uses the same source (see vault note
docs/31-Technical-Patterns/llm/ccusage-claude-code-usage-analysis.md). We
piggy-back on it so cross-vendor comparisons use a single price authority.

v1 scope intentionally narrow:
- Flat per-token rates only (no time-varying, no Anthropic 200k tiered pricing,
  no fast-mode speed multiplier). Add when the calibration data demands it.
- Each (vendor, model) gets ONE pricing row; if a model has multiple LiteLLM
  candidates the matcher picks the first that resolves.

The `pricing` table is a sibling to `events` in the same DuckDB file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    import duckdb
    import pandas as pd

# Pin the LiteLLM pricebook to a known-good commit so a supply-chain compromise
# of the LiteLLM repo (or a `main`-branch typo that re-prices every model 100x)
# can't silently corrupt our cost calculations. To roll forward:
#   1. Pick the new commit from https://github.com/BerriAI/litellm/commits/main/model_prices_and_context_window.json
#   2. Curl the raw file at that SHA, sha256sum it, compare against a manual review of the diff
#   3. Bump both constants below in the same commit, then re-run pytest
#   4. Document the rationale in the bump commit message (and the PR description)
LITELLM_PIN_SHA: Final[str] = "e9f0eddbd1d8f0e4053aaf822ff023e5711563b1"  # 2026-05-22
LITELLM_PIN_SHA256: Final[str] = (
    "38d9d644a281b444a3569289b5c0fc9c8745d7eca14422eeac6063d54da06548"
)
LITELLM_URL: Final[str] = (
    f"https://raw.githubusercontent.com/BerriAI/litellm/{LITELLM_PIN_SHA}/"
    "model_prices_and_context_window.json"
)

# Vendor-flavoured LiteLLM key prefixes to try in order after exact match.
_PREFIXES: Final[dict[str, tuple[str, ...]]] = {
    "claude-code": ("anthropic/",),
    "copilot": ("openai/", "azure/", "github_copilot/", "anthropic/"),
}

# LiteLLM field name → canonical pricing column.
_LITELLM_RATE_FIELDS: Final[dict[str, str]] = {
    "input_cost_per_token": "input_cost_per_token",
    "output_cost_per_token": "output_cost_per_token",
    "cache_read_input_token_cost": "cache_read_cost_per_token",
    "cache_creation_input_token_cost": "cache_creation_cost_per_token",
}

# Models we know LiteLLM cannot price — vendor-internal meta-models. Recording
# them as deliberate non-matches keeps the missing-price report meaningful.
_KNOWN_UNPRICEABLE: Final[frozenset[str]] = frozenset({
    "Code Review model",
    "Coding Agent model",
})


def pricing_ddl(table: str = "pricing") -> str:
    """DDL for the pricing table.

    The four `*_cost_per_token` columns hold the EFFECTIVE rate used by normalise.
    `original_*_cost_per_token` preserves the most recent LiteLLM-fetched rate so
    a per-vendor discount can be re-applied after a LiteLLM refresh.

    `source_kind` ∈ {'litellm', 'manual', 'discount'}:
        - litellm:  effective rate = LiteLLM rate as-is
        - manual:   admin set the rate by hand; preserved across LiteLLM refresh
        - discount: effective rate = original × (1 - discount_pct / 100)
    """
    return (
        f"CREATE TABLE IF NOT EXISTS {table} (\n"
        "    vendor                                 VARCHAR NOT NULL,\n"
        "    model                                  VARCHAR NOT NULL,\n"
        "    input_cost_per_token                   DOUBLE,\n"
        "    output_cost_per_token                  DOUBLE,\n"
        "    cache_read_cost_per_token              DOUBLE,\n"
        "    cache_creation_cost_per_token          DOUBLE,\n"
        "    cost_per_request                       DOUBLE,\n"
        "    original_input_cost_per_token          DOUBLE,\n"
        "    original_output_cost_per_token         DOUBLE,\n"
        "    original_cache_read_cost_per_token     DOUBLE,\n"
        "    original_cache_creation_cost_per_token DOUBLE,\n"
        "    source_kind                            VARCHAR DEFAULT 'litellm',\n"
        "    discount_pct                           DOUBLE  DEFAULT 0.0,\n"
        "    matched_litellm_key                    VARCHAR,\n"
        "    source                                 VARCHAR NOT NULL,\n"
        "    fetched_at                             TIMESTAMP NOT NULL,\n"
        "    updated_at                             TIMESTAMP,\n"
        "    PRIMARY KEY (vendor, model)\n"
        ");"
    )


def ensure_pricing_schema_migration(conn) -> None:
    """Idempotent ALTER for older pricing tables that pre-date the override columns."""
    cols_to_add = [
        ("original_input_cost_per_token",          "DOUBLE"),
        ("original_output_cost_per_token",         "DOUBLE"),
        ("original_cache_read_cost_per_token",     "DOUBLE"),
        ("original_cache_creation_cost_per_token", "DOUBLE"),
        ("source_kind",                            "VARCHAR DEFAULT 'litellm'"),
        ("discount_pct",                           "DOUBLE DEFAULT 0.0"),
        ("updated_at",                             "TIMESTAMP"),
    ]
    for col, typ in cols_to_add:
        try:
            conn.execute(f"ALTER TABLE pricing ADD COLUMN {col} {typ}")
        except Exception:
            pass  # already exists
    # Backfill originals from current rates if NULL (one-time migration)
    conn.execute(
        """
        UPDATE pricing SET
            original_input_cost_per_token          = COALESCE(original_input_cost_per_token, input_cost_per_token),
            original_output_cost_per_token         = COALESCE(original_output_cost_per_token, output_cost_per_token),
            original_cache_read_cost_per_token     = COALESCE(original_cache_read_cost_per_token, cache_read_cost_per_token),
            original_cache_creation_cost_per_token = COALESCE(original_cache_creation_cost_per_token, cache_creation_cost_per_token),
            source_kind                             = COALESCE(source_kind, 'litellm'),
            discount_pct                            = COALESCE(discount_pct, 0.0)
        """
    )


def _slug(name: str) -> str:
    """Lowercase + space-to-dash + collapse repeated dashes, with the dot preserved.

    LiteLLM keys use lowercase with dashes and sometimes dots (e.g. 'gpt-4.1').
    We preserve the dot because removing it would prevent matches.
    """
    s = name.strip().lower().replace(" ", "-")
    return re.sub(r"-+", "-", s)


def fetch_litellm(source: str | Path | None = None, *, timeout: float = 10.0) -> dict:
    """Load LiteLLM's pricing dataset.

    `source` may be a local file path or an HTTP(S) URL. Defaults to the
    SHA-pinned LiteLLM URL. The leading 'sample_spec' documentation entry is
    stripped.

    When fetching the default (pinned) URL, verifies the file's sha256 against
    `LITELLM_PIN_SHA256` and raises ValueError on mismatch — a tripwire for
    GitHub serving altered bytes (shouldn't happen with a content-addressed URL
    but a defensive check costs nothing). Tests and custom sources skip the
    check so synthetic fixtures continue to work.
    """
    src = source if source is not None else LITELLM_URL
    src_str = str(src)
    verify = source is None  # only verify when using the pinned default
    if src_str.startswith("http://") or src_str.startswith("https://"):
        with urllib.request.urlopen(src_str, timeout=timeout) as resp:
            raw = resp.read()
        if verify:
            digest = hashlib.sha256(raw).hexdigest()
            if digest != LITELLM_PIN_SHA256:
                raise ValueError(
                    f"LiteLLM pricebook checksum mismatch: expected "
                    f"{LITELLM_PIN_SHA256}, got {digest}. The pinned commit "
                    f"may have been force-pushed, or the GitHub raw response "
                    f"was tampered with in transit."
                )
        data = json.loads(raw)
    else:
        with open(src_str, encoding="utf-8") as f:
            data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"LiteLLM payload at {src_str!r} is not a JSON object")
    data.pop("sample_spec", None)
    return data


def resolve_litellm_key(
    vendor: str,
    model: str,
    litellm_data: dict,
) -> str | None:
    """Best-effort lookup of a LiteLLM key for our (vendor, model). None if unresolved.

    Order:
      1. Exact match on the raw model name.
      2. Exact match on the slugified model name.
      3. Vendor-flavoured prefix scan (`anthropic/<slug>`, `openai/<slug>`, ...).
      4. Lowercase bidirectional substring fallback against LiteLLM keys.
    Skips known-unpriceable meta-models (e.g. Copilot's 'Coding Agent model').
    """
    if model in _KNOWN_UNPRICEABLE or model.startswith("Auto:"):
        return None
    if model in litellm_data:
        return model
    slug = _slug(model)
    if slug in litellm_data:
        return slug
    for prefix in _PREFIXES.get(vendor, ()):
        candidate = f"{prefix}{slug}"
        if candidate in litellm_data:
            return candidate
    # Final loose pass: substring (mirrors ccusage's permissive matcher).
    for key in litellm_data:
        kl = key.lower()
        if slug in kl or kl in slug:
            return key
    return None


def _row_from_litellm_entry(
    vendor: str,
    model: str,
    matched_key: str | None,
    litellm_data: dict,
    *,
    source: str,
    fetched_at: datetime,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "vendor": vendor,
        "model": model,
        "input_cost_per_token": None,
        "output_cost_per_token": None,
        "cache_read_cost_per_token": None,
        "cache_creation_cost_per_token": None,
        "cost_per_request": None,
        "matched_litellm_key": matched_key,
        "source": source,
        "fetched_at": fetched_at,
    }
    if matched_key is not None:
        entry = litellm_data.get(matched_key, {}) or {}
        for litellm_field, our_field in _LITELLM_RATE_FIELDS.items():
            v = entry.get(litellm_field)
            if v is not None:
                row[our_field] = float(v)
    return row


def build_pricebook(
    vendor_model_pairs: pd.DataFrame,
    litellm_data: dict,
    *,
    source: str,
    fetched_at: datetime | None = None,
) -> pd.DataFrame:
    """Build a pricing DataFrame from distinct (vendor, model) pairs.

    `vendor_model_pairs` must have at least columns 'vendor' and 'model'.
    """
    import pandas as pd
    if fetched_at is None:
        fetched_at = datetime.now(UTC).replace(tzinfo=None)
    rows = []
    seen: set[tuple[str, str]] = set()
    for _, r in vendor_model_pairs[["vendor", "model"]].iterrows():
        key = (r["vendor"], r["model"])
        if key in seen:
            continue
        seen.add(key)
        matched = resolve_litellm_key(r["vendor"], r["model"], litellm_data)
        rows.append(_row_from_litellm_entry(
            r["vendor"], r["model"], matched, litellm_data,
            source=source, fetched_at=fetched_at,
        ))
    df = pd.DataFrame(rows)
    # Stable column order.
    return df[[
        "vendor", "model", "input_cost_per_token", "output_cost_per_token",
        "cache_read_cost_per_token", "cache_creation_cost_per_token",
        "cost_per_request", "matched_litellm_key", "source", "fetched_at",
    ]]


def refresh(
    conn: duckdb.DuckDBPyConnection,
    *,
    litellm_source: str | Path | None = None,
    events_table: str = "events",
    pricing_table: str = "pricing",
) -> pd.DataFrame:
    """Refresh the pricing table for every (vendor, model) present in `events_table`.

    Manual overrides (source_kind='manual') are preserved unchanged. Rows with
    source_kind='discount' get their LiteLLM-fetched 'original_*' rates updated
    AND their effective rates re-derived as original × (1 - discount_pct/100).
    """
    conn.execute(pricing_ddl(pricing_table))
    ensure_pricing_schema_migration(conn)
    pairs = conn.execute(
        f"SELECT DISTINCT vendor, model FROM {events_table}"
    ).fetch_df()
    litellm_data = fetch_litellm(litellm_source)
    src_label = (
        f"litellm:{datetime.now(UTC).isoformat(timespec='seconds')}"
        if litellm_source is None
        else f"litellm:{Path(str(litellm_source)).name}"
    )
    pricebook = build_pricebook(pairs, litellm_data, source=src_label)
    # Snapshot existing per-(vendor,model) source_kind + discount_pct + manual rates
    # so we can preserve manual overrides through the refresh.
    existing = conn.execute(
        f"SELECT vendor, model, source_kind, discount_pct, "
        f"  input_cost_per_token, output_cost_per_token, "
        f"  cache_read_cost_per_token, cache_creation_cost_per_token "
        f"FROM {pricing_table}"
    ).fetch_df()
    by_key = {(r["vendor"], r["model"]): r for _, r in existing.iterrows()}
    # Build the new pricebook DataFrame with proper original_* + effective rates.
    rate_cols = ("input_cost_per_token", "output_cost_per_token",
                 "cache_read_cost_per_token", "cache_creation_cost_per_token")
    pricebook["original_input_cost_per_token"]          = pricebook["input_cost_per_token"]
    pricebook["original_output_cost_per_token"]         = pricebook["output_cost_per_token"]
    pricebook["original_cache_read_cost_per_token"]     = pricebook["cache_read_cost_per_token"]
    pricebook["original_cache_creation_cost_per_token"] = pricebook["cache_creation_cost_per_token"]
    pricebook["source_kind"]  = "litellm"
    pricebook["discount_pct"] = 0.0
    pricebook["updated_at"]   = pricebook["fetched_at"]
    for idx, row in pricebook.iterrows():
        prev = by_key.get((row["vendor"], row["model"]))
        if prev is None:
            continue
        kind = prev.get("source_kind") or "litellm"
        if kind == "manual":
            # Preserve manual rates exactly; update original_* from LiteLLM for reference.
            for c in rate_cols:
                if pd.notna(prev[c]):
                    pricebook.at[idx, c] = prev[c]
            pricebook.at[idx, "source_kind"]  = "manual"
            pricebook.at[idx, "discount_pct"] = float(prev.get("discount_pct") or 0.0)
        elif kind == "discount":
            disc = float(prev.get("discount_pct") or 0.0)
            factor = max(0.0, 1.0 - disc / 100.0)
            for c in rate_cols:
                base = pricebook.at[idx, f"original_{c}"]
                if pd.notna(base):
                    pricebook.at[idx, c] = float(base) * factor
            pricebook.at[idx, "source_kind"]  = "discount"
            pricebook.at[idx, "discount_pct"] = disc
    # Upsert: delete existing rows for these (vendor, model) pairs and re-insert.
    conn.register("staging_pricing", pricebook)
    try:
        conn.execute(
            f"DELETE FROM {pricing_table} "
            f"WHERE (vendor, model) IN (SELECT vendor, model FROM staging_pricing)"
        )
        conn.execute(
            f"INSERT INTO {pricing_table} ("
            "  vendor, model, "
            "  input_cost_per_token, output_cost_per_token, "
            "  cache_read_cost_per_token, cache_creation_cost_per_token, "
            "  cost_per_request, "
            "  original_input_cost_per_token, original_output_cost_per_token, "
            "  original_cache_read_cost_per_token, original_cache_creation_cost_per_token, "
            "  source_kind, discount_pct, "
            "  matched_litellm_key, source, fetched_at, updated_at"
            f") SELECT "
            "  vendor, model, "
            "  input_cost_per_token, output_cost_per_token, "
            "  cache_read_cost_per_token, cache_creation_cost_per_token, "
            "  cost_per_request, "
            "  original_input_cost_per_token, original_output_cost_per_token, "
            "  original_cache_read_cost_per_token, original_cache_creation_cost_per_token, "
            "  source_kind, discount_pct, "
            "  matched_litellm_key, source, fetched_at, updated_at"
            " FROM staging_pricing"
        )
    finally:
        conn.unregister("staging_pricing")
    return pricebook


def missing_models(
    conn: duckdb.DuckDBPyConnection,
    *,
    events_table: str = "events",
    pricing_table: str = "pricing",
) -> pd.DataFrame:
    """Models present in events with no resolved pricing.

    Returns a DataFrame with (vendor, model, n_events, sum_native_cost_usd) ordered
    by total cost desc — i.e. the most expensive holes appear first.
    """
    return conn.execute(
        f"""
        SELECT
            e.vendor,
            e.model,
            COUNT(*) AS n_events,
            ROUND(SUM(e.native_cost_usd), 4) AS sum_native_cost_usd
        FROM {events_table} e
        LEFT JOIN {pricing_table} p
            ON e.vendor = p.vendor AND e.model = p.model
        WHERE p.matched_litellm_key IS NULL
        GROUP BY 1, 2
        ORDER BY 4 DESC, 1, 2
        """
    ).fetch_df()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage the canonical pricebook.")
    parser.add_argument("--db", type=Path, required=True, help="DuckDB file.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_refresh = sub.add_parser("refresh", help="Fetch LiteLLM and refresh pricing.")
    p_refresh.add_argument(
        "--source", default=None,
        help="Local LiteLLM JSON snapshot (path) or URL. Default: live LiteLLM.",
    )

    sub.add_parser("missing", help="Report models with no resolved pricing.")
    sub.add_parser("show", help="Show the current pricing table.")

    args = parser.parse_args(argv)

    from aeuf.core.store import connect
    conn = connect(args.db)
    try:
        if args.cmd == "refresh":
            pricebook = refresh(conn, litellm_source=args.source)
            matched = pricebook["matched_litellm_key"].notna().sum()
            print(f"pricebook rows: {len(pricebook):,}  matched: {matched:,}  "
                  f"unmatched: {len(pricebook) - matched:,}")
        elif args.cmd == "missing":
            df = missing_models(conn)
            if df.empty:
                print("no missing models — every (vendor, model) has a price")
            else:
                print(df.to_string(index=False))
        elif args.cmd == "show":
            df = conn.execute("SELECT * FROM pricing ORDER BY vendor, model").fetch_df()
            print(df.to_string(index=False))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
