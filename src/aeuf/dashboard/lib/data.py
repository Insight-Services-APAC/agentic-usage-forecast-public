"""DuckDB-backed query helpers cached for Streamlit."""
from __future__ import annotations

import os
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

DB_PATH = Path(os.environ.get("AEUF_DB", "data/events.duckdb"))


@st.cache_resource
def get_conn() -> duckdb.DuckDBPyConnection:
    """One read-write connection per Streamlit process.

    Read-write because the Upload page needs to write back to the same DB
    file; DuckDB does not allow a mix of read-only and read-write handles
    on the same file.
    """
    return duckdb.connect(str(DB_PATH))


def clear_caches() -> None:
    """Clear all @st.cache_data after an ingest so the rest of the app sees fresh data."""
    st.cache_data.clear()


@st.cache_data(ttl=300)
def list_practices() -> list[str]:
    conn = get_conn()
    return [r[0] for r in conn.execute("SELECT name FROM practices ORDER BY name").fetchall()]


@st.cache_data(ttl=300)
def practice_lookup() -> dict[str, str]:
    """name → display_name."""
    conn = get_conn()
    return {r[0]: r[1] for r in conn.execute("SELECT name, display_name FROM practices").fetchall()}


@st.cache_data(ttl=300)
def user_directory(practice: str | None = None) -> pd.DataFrame:
    """One row per user_key with vendors-they-use, plan summary, practice, total spend."""
    conn = get_conn()
    where = "WHERE u.practice = ?" if practice else ""
    params = [practice] if practice else []
    return conn.execute(
        f"""
        SELECT
            u.user_key,
            MAX(u.display_name)   AS display_name,
            MAX(u.practice)       AS practice,
            STRING_AGG(DISTINCT u.vendor, ', ' ORDER BY u.vendor) AS vendors,
            STRING_AGG(DISTINCT u.plan_type, ', ' ORDER BY u.plan_type) AS plans,
            COALESCE(SUM(e.native_cost_usd), 0)            AS native_cost_usd,
            COALESCE(SUM(e.normalised_cost_usd), 0)        AS normalised_cost_usd,
            MIN(e.event_date)     AS first_seen,
            MAX(e.event_date)     AS last_seen
        FROM users u
        LEFT JOIN events e ON e.actor_id = u.actor_id AND e.vendor = u.vendor
        {where}
        GROUP BY u.user_key
        ORDER BY native_cost_usd DESC
        """,
        params,
    ).fetch_df()


@st.cache_data(ttl=300)
def totals(practice: str | None = None) -> dict[str, float]:
    """Headline totals scoped to the optional practice."""
    conn = get_conn()
    where = "WHERE practice = ?" if practice else ""
    params = [practice] if practice else []
    r = conn.execute(
        f"""
        SELECT
            COUNT(DISTINCT user_key)        AS users,
            SUM(native_cost_usd)            AS native_usd,
            SUM(normalised_cost_usd)        AS norm_usd,
            MIN(event_date)                  AS first_date,
            MAX(event_date)                  AS last_date
        FROM unified_user_costs
        {where}
        """,
        params,
    ).fetchone()
    return {
        "users": int(r[0] or 0),
        "native_usd": float(r[1] or 0),
        "normalised_usd": float(r[2] or 0),
        "first_date": r[3], "last_date": r[4],
    }


@st.cache_data(ttl=300)
def vendor_split(practice: str | None = None) -> pd.DataFrame:
    conn = get_conn()
    where = "WHERE practice = ?" if practice else ""
    params = [practice] if practice else []
    return conn.execute(
        f"""
        SELECT vendor,
               COUNT(DISTINCT user_key)        AS users,
               COUNT(*)                          AS events,
               SUM(native_cost_usd)              AS native_usd
        FROM unified_user_costs
        {where}
        GROUP BY vendor ORDER BY 4 DESC
        """,
        params,
    ).fetch_df()


@st.cache_data(ttl=300)
def model_split(practice: str | None = None, top: int = 12) -> pd.DataFrame:
    conn = get_conn()
    where = "WHERE practice = ?" if practice else ""
    params = [practice] if practice else []
    return conn.execute(
        f"""
        SELECT vendor, model, SUM(native_cost_usd) AS native_usd
        FROM unified_user_costs
        {where}
        GROUP BY vendor, model
        ORDER BY 3 DESC
        LIMIT {int(top)}
        """,
        params,
    ).fetch_df()


@st.cache_data(ttl=300)
def daily_trend(practice: str | None = None) -> pd.DataFrame:
    conn = get_conn()
    where = "WHERE practice = ?" if practice else ""
    params = [practice] if practice else []
    return conn.execute(
        f"""
        SELECT event_date, vendor, SUM(native_cost_usd) AS native_usd
        FROM unified_user_costs
        {where}
        GROUP BY 1, 2 ORDER BY 1, 2
        """,
        params,
    ).fetch_df()


@st.cache_data(ttl=300)
def weekly_trend(practice: str | None = None) -> pd.DataFrame:
    conn = get_conn()
    where = "WHERE practice = ?" if practice else ""
    params = [practice] if practice else []
    return conn.execute(
        f"""
        SELECT date_trunc('week', event_date)::DATE AS week_start,
               vendor,
               SUM(native_cost_usd) AS native_usd
        FROM unified_user_costs
        {where}
        GROUP BY 1, 2 ORDER BY 1, 2
        """,
        params,
    ).fetch_df()


@st.cache_data(ttl=300)
def top_users(practice: str | None = None, n: int = 10) -> pd.DataFrame:
    conn = get_conn()
    where = "WHERE practice = ?" if practice else ""
    params = [practice] if practice else []
    return conn.execute(
        f"""
        SELECT user_key, MAX(display_name) AS display_name, practice,
               STRING_AGG(DISTINCT vendor, ', ' ORDER BY vendor) AS vendors,
               SUM(native_cost_usd) AS native_usd
        FROM unified_user_costs
        {where}
        GROUP BY user_key, practice
        ORDER BY 5 DESC
        LIMIT {int(n)}
        """,
        params,
    ).fetch_df()


@st.cache_data(ttl=300)
def practice_split() -> pd.DataFrame:
    return get_conn().execute(
        """
        SELECT practice,
               COUNT(DISTINCT user_key) AS users,
               SUM(native_cost_usd)      AS native_usd
        FROM unified_user_costs
        GROUP BY practice
        ORDER BY 3 DESC
        """
    ).fetch_df()


@st.cache_data(ttl=300)
def plan_mix(practice: str | None = None, vendor: str = "claude-code") -> pd.DataFrame:
    """Per-plan distribution for a single vendor (default Claude Code).

    Plans are most meaningful on Claude Code (Pro/Max/Max20/api). Copilot's
    'enterprise' tier swamps the picture if both are included.
    """
    conn = get_conn()
    clauses = ["vendor = ?"]
    params: list = [vendor]
    if practice:
        clauses.append("practice = ?")
        params.append(practice)
    where = "WHERE " + " AND ".join(clauses)
    return conn.execute(
        f"""
        SELECT plan_type,
               COUNT(DISTINCT user_key) AS users,
               SUM(native_cost_usd)     AS native_usd
        FROM unified_user_costs
        {where}
        GROUP BY plan_type
        ORDER BY 3 DESC
        """,
        params,
    ).fetch_df()


@st.cache_data(ttl=300)
def user_detail(user_key: str) -> dict:
    """Full snapshot of one user for the User page."""
    conn = get_conn()
    summary = conn.execute(
        """
        SELECT MAX(display_name) AS display_name,
               MAX(practice)     AS practice,
               STRING_AGG(DISTINCT vendor, ', ' ORDER BY vendor) AS vendors,
               STRING_AGG(DISTINCT plan_type, ', ' ORDER BY plan_type) AS plans,
               SUM(native_cost_usd)     AS native_usd,
               SUM(normalised_cost_usd) AS norm_usd,
               MIN(event_date) AS first_seen, MAX(event_date) AS last_seen,
               COUNT(*) AS events
        FROM unified_user_costs
        WHERE user_key = ?
        """,
        [user_key],
    ).fetchone()
    by_vendor = conn.execute(
        """
        SELECT vendor, SUM(native_cost_usd) AS native_usd, COUNT(*) AS events
        FROM unified_user_costs WHERE user_key = ?
        GROUP BY vendor ORDER BY 2 DESC
        """,
        [user_key],
    ).fetch_df()
    by_model = conn.execute(
        """
        SELECT vendor, model, SUM(native_cost_usd) AS native_usd
        FROM unified_user_costs WHERE user_key = ?
        GROUP BY 1, 2 ORDER BY 3 DESC
        """,
        [user_key],
    ).fetch_df()
    daily = conn.execute(
        """
        SELECT event_date, vendor, SUM(native_cost_usd) AS native_usd
        FROM unified_user_costs WHERE user_key = ?
        GROUP BY 1, 2 ORDER BY 1, 2
        """,
        [user_key],
    ).fetch_df()
    # Token shape for CC rows (used by diagnostic)
    token_shape = conn.execute(
        """
        SELECT
            COALESCE(SUM(input_tokens), 0)          AS input_tokens,
            COALESCE(SUM(output_tokens), 0)         AS output_tokens,
            COALESCE(SUM(cache_read_tokens), 0)     AS cache_read_tokens,
            COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens
        FROM unified_user_costs WHERE user_key = ? AND vendor = 'claude-code'
        """,
        [user_key],
    ).fetchone()
    return {
        "display_name": summary[0],
        "practice":     summary[1],
        "vendors":      summary[2],
        "plans":        summary[3],
        "native_usd":   float(summary[4] or 0),
        "norm_usd":     float(summary[5] or 0),
        "first_seen":   summary[6],
        "last_seen":    summary[7],
        "events":       int(summary[8] or 0),
        "by_vendor":    by_vendor,
        "by_model":     by_model,
        "daily":        daily,
        "tokens":       {
            "input":          int(token_shape[0] or 0),
            "output":         int(token_shape[1] or 0),
            "cache_read":     int(token_shape[2] or 0),
            "cache_creation": int(token_shape[3] or 0),
        },
    }


@st.cache_data(ttl=300)
def user_keys_with_costs(practice: str | None = None) -> pd.DataFrame:
    """user_key, display_name for selectors."""
    conn = get_conn()
    where = "WHERE u.practice = ?" if practice else ""
    params = [practice] if practice else []
    return conn.execute(
        f"""
        SELECT u.user_key, MAX(u.display_name) AS display_name,
               COALESCE(SUM(e.native_cost_usd),0) AS native_usd
        FROM users u
        LEFT JOIN events e ON e.actor_id = u.actor_id AND e.vendor = u.vendor
        {where}
        GROUP BY u.user_key
        ORDER BY 3 DESC, 2
        """,
        params,
    ).fetch_df()
