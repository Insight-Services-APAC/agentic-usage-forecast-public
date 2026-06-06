"""Structural tests for the canonical event schema."""
from __future__ import annotations

import pandas as pd
import pytest

from aeuf.core.schema import (
    CANONICAL_EVENT_COLUMNS,
    SchemaValidationError,
    column_names,
    duckdb_ddl,
    pandas_dtypes,
    required_columns,
    validate_dataframe,
)


def _empty_canonical_df(n: int = 1) -> pd.DataFrame:
    """Build a valid n-row canonical DataFrame for editing in individual tests."""
    df = pd.DataFrame(index=range(n))
    df["event_date"] = pd.to_datetime(["2026-04-01"] * n)
    df["actor_id"] = pd.Series(["copilot:_:u"] * n, dtype="string")
    df["org"] = pd.Series([pd.NA] * n, dtype="string")
    df["cost_center"] = pd.Series([pd.NA] * n, dtype="string")
    df["repository"] = pd.Series([pd.NA] * n, dtype="string")
    df["vendor"] = pd.Series(["copilot"] * n, dtype="string")
    df["product"] = pd.Series(["copilot"] * n, dtype="string")
    df["agent_kind"] = pd.Series(["interactive"] * n, dtype="string")
    df["model"] = pd.Series(["GPT-4.1"] * n, dtype="string")
    df["sku"] = pd.Series([pd.NA] * n, dtype="string")
    df["quantity_requests"] = pd.Series([1.0] * n, dtype="Float64")
    df["unit_type"] = pd.Series(["requests"] * n, dtype="string")
    df["input_tokens"] = pd.Series([pd.NA] * n, dtype="Int64")
    df["output_tokens"] = pd.Series([pd.NA] * n, dtype="Int64")
    df["cache_read_tokens"] = pd.Series([pd.NA] * n, dtype="Int64")
    df["cache_creation_tokens"] = pd.Series([pd.NA] * n, dtype="Int64")
    df["native_cost_usd"] = pd.Series([0.04] * n, dtype="Float64")
    df["normalised_cost_usd"] = pd.Series([pd.NA] * n, dtype="Float64")
    df["quota_tier"] = pd.Series([pd.NA] * n, dtype="Int32")
    df["exceeds_quota"] = pd.Series([pd.NA] * n, dtype="boolean")
    df["source"] = pd.Series(["test"] * n, dtype="string")
    df["source_row_hash"] = pd.Series([f"h{i:032x}" for i in range(n)], dtype="string")
    return df[list(column_names())]


def test_column_names_are_unique():
    names = column_names()
    assert len(set(names)) == len(names), "duplicate column names in CANONICAL_EVENT_COLUMNS"


def test_required_columns_match_non_nullable():
    expected = tuple(c.name for c in CANONICAL_EVENT_COLUMNS if not c.nullable)
    assert required_columns() == expected


def test_pandas_dtypes_covers_every_column():
    dt = pandas_dtypes()
    assert set(dt.keys()) == set(column_names())


def test_duckdb_ddl_has_primary_key_and_table_name():
    ddl = duckdb_ddl()
    assert "CREATE TABLE IF NOT EXISTS events" in ddl
    assert "PRIMARY KEY (source_row_hash)" in ddl


def test_duckdb_ddl_emits_every_column():
    ddl = duckdb_ddl()
    for c in CANONICAL_EVENT_COLUMNS:
        assert c.name in ddl, f"column {c.name} missing from DDL"
        assert c.duckdb_type in ddl, f"type {c.duckdb_type} missing from DDL"


def test_validate_dataframe_accepts_canonical_row():
    validate_dataframe(_empty_canonical_df())


def test_validate_dataframe_rejects_missing_column():
    df = _empty_canonical_df().drop(columns=["vendor"])
    with pytest.raises(SchemaValidationError, match="missing columns"):
        validate_dataframe(df)


def test_validate_dataframe_rejects_extra_column():
    df = _empty_canonical_df()
    df["surprise"] = 1
    with pytest.raises(SchemaValidationError, match="unexpected columns"):
        validate_dataframe(df)


def test_validate_dataframe_rejects_wrong_order():
    df = _empty_canonical_df()
    cols = list(df.columns)
    cols[0], cols[1] = cols[1], cols[0]
    with pytest.raises(SchemaValidationError, match="order mismatch"):
        validate_dataframe(df[cols])


def test_validate_dataframe_rejects_null_in_required():
    df = _empty_canonical_df()
    df["vendor"] = pd.Series([pd.NA], dtype="string")
    with pytest.raises(SchemaValidationError, match="vendor"):
        validate_dataframe(df)
