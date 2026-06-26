"""Canonical event schema.

Single source of truth for the unified row that all vendor adapters target.
Derives the pandas dtype map and the DuckDB DDL from one declaration so the
two cannot drift.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Final

import pandas as pd


@dataclass(frozen=True)
class Column:
    name: str
    duckdb_type: str
    pandas_dtype: str
    nullable: bool
    description: str


CANONICAL_EVENT_COLUMNS: Final[tuple[Column, ...]] = (
    Column(
        "event_date", "DATE", "datetime64[ns]", False,
        "UTC calendar date the usage event belongs to.",
    ),
    Column(
        "actor_id", "VARCHAR", "string", False,
        "Normalised actor identity '<vendor>:<org-or-_>:<vendor-native-username>'. "
        "Disambiguates a username that recurs across organisations.",
    ),
    Column(
        "org", "VARCHAR", "string", True,
        "Vendor-provided organisation name. Nullable (Copilot CSV can omit it).",
    ),
    Column(
        "cost_center", "VARCHAR", "string", True,
        "Vendor-provided cost centre name. Nullable.",
    ),
    Column(
        "repository", "VARCHAR", "string", True,
        "Vendor-provided repository attribution. Nullable. Present from the "
        "GitHub Copilot AIUsageReport (May 2026+); absent from the older "
        "premiumRequestUsageReport export, and empty in early AIUsageReport files.",
    ),
    Column(
        "vendor", "VARCHAR", "string", False,
        "Lowercase short code: 'copilot' | 'claude-code' | ...",
    ),
    Column(
        "product", "VARCHAR", "string", False,
        "Vendor-native product label (e.g. 'copilot', 'spark', 'claude-code').",
    ),
    Column(
        "agent_kind", "VARCHAR", "string", False,
        "What the activity was: 'interactive' | 'coding-agent' | 'code-review' | "
        "'auto-routed'. Extensible per vendor; see adapter for the mapping rules.",
    ),
    Column(
        "model", "VARCHAR", "string", False,
        "Vendor-native model name, NEVER renamed. Bridge across vendors via the pricebook.",
    ),
    Column(
        "sku", "VARCHAR", "string", True,
        "Vendor-native SKU. Nullable (Claude Code has no SKU concept).",
    ),
    Column(
        "quantity_requests", "DOUBLE", "Float64", True,
        "Vendor billing-unit quantity (Copilot). Fractional. Unit given by "
        "`unit_type` — premium-request equivalents ('requests') pre-Jun-2026, "
        "AI credits ('ai-credits') after. Null for token-native sources.",
    ),
    Column(
        "unit_type", "VARCHAR", "string", True,
        "Unit of `quantity_requests`: 'requests' (≤May 2026) or 'ai-credits' "
        "(Jun 2026+ all-credit billing). Null for token-native sources. Do not "
        "sum `quantity_requests` across rows with differing `unit_type`.",
    ),
    Column(
        "input_tokens", "BIGINT", "Int64", True,
        "Input tokens (Claude Code). Null for request-native sources.",
    ),
    Column(
        "output_tokens", "BIGINT", "Int64", True,
        "Output tokens (Claude Code).",
    ),
    Column(
        "cache_read_tokens", "BIGINT", "Int64", True,
        "Prompt-cache read tokens (Claude Code).",
    ),
    Column(
        "cache_creation_tokens", "BIGINT", "Int64", True,
        "Prompt-cache creation tokens (Claude Code).",
    ),
    Column(
        "native_cost_usd", "DOUBLE", "Float64", False,
        "Vendor-reported cost. Copilot CSV adapter = aic_gross_amount (inference-cost view); "
        "Copilot billing-API adapter = grossAmount (the billable UBB $). "
        "Claude Code adapter = ccusage totalCost (synthetic API-equivalent for Max users).",
    ),
    Column(
        "normalised_cost_usd", "DOUBLE", "Float64", True,
        "Recomputed from canonical pricebook. Filled by the normalise step, not the adapter.",
    ),
    Column(
        "quota_tier", "INTEGER", "Int32", True,
        "Vendor-reported monthly quota tier (Copilot: 0/300/1000). Null when not applicable.",
    ),
    Column(
        "exceeds_quota", "BOOLEAN", "boolean", True,
        "Whether this row's usage exceeded quota at the source.",
    ),
    Column(
        "source", "VARCHAR", "string", False,
        "Ingestion run identifier, e.g. 'copilot:synthetic.csv:<mtime-epoch>'.",
    ),
    Column(
        "source_row_hash", "VARCHAR", "string", False,
        "Stable blake2s-128 hex digest of the source row's identifying content. "
        "Primary key for idempotent re-ingestion.",
    ),
)


_COLUMN_INDEX: Final[dict[str, Column]] = {c.name: c for c in CANONICAL_EVENT_COLUMNS}


def column_names() -> tuple[str, ...]:
    """Return canonical column names in their declared (storage) order."""
    return tuple(c.name for c in CANONICAL_EVENT_COLUMNS)


def pandas_dtypes() -> dict[str, str]:
    """Map column → pandas extension dtype string."""
    return {c.name: c.pandas_dtype for c in CANONICAL_EVENT_COLUMNS}


def required_columns() -> tuple[str, ...]:
    """Names of columns that must be non-null on every row."""
    return tuple(c.name for c in CANONICAL_EVENT_COLUMNS if not c.nullable)


def duckdb_ddl(table: str = "events") -> str:
    """DDL for the canonical events table.

    PRIMARY KEY on source_row_hash makes INSERT OR IGNORE idempotent across re-ingests.
    """
    lines = []
    for c in CANONICAL_EVENT_COLUMNS:
        nullable = "" if c.nullable else " NOT NULL"
        lines.append(f"    {c.name} {c.duckdb_type}{nullable}")
    cols_sql = ",\n".join(lines)
    return (
        f"CREATE TABLE IF NOT EXISTS {table} (\n"
        f"{cols_sql},\n"
        f"    PRIMARY KEY (source_row_hash)\n"
        f");"
    )


class SchemaValidationError(ValueError):
    """Adapter output does not conform to the canonical schema."""


def validate_dataframe(df: pd.DataFrame) -> None:
    """Cheap structural check on an adapter's output. Raises SchemaValidationError on first failure.

    Verifies column presence + order + non-null guarantees. Does not enforce dtypes
    (DuckDB will surface type mismatches at load time, which is the right place
    for that signal).
    """
    expected = column_names()
    actual = tuple(df.columns)
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    if missing:
        raise SchemaValidationError(f"missing columns: {missing}")
    if extra:
        raise SchemaValidationError(f"unexpected columns: {extra}")
    if actual != expected:
        raise SchemaValidationError(
            f"column order mismatch:\n  got:      {actual}\n  expected: {expected}"
        )
    for c in CANONICAL_EVENT_COLUMNS:
        if not c.nullable:
            n_null = int(df[c.name].isna().sum())
            if n_null:
                raise SchemaValidationError(
                    f"column {c.name!r} is NOT NULL but has {n_null} null value(s)"
                )
