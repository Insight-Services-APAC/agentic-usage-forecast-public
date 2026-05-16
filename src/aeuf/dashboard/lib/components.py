"""Reusable Streamlit chart and card components."""
from __future__ import annotations

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from aeuf.dashboard.lib import theme as T


def header(title: str, caption: str | None = None, *, crumb: str | None = None) -> None:
    """Page header following the brand-essence pattern:

        <crumb (uppercase magenta)>
        <H1 title>
        <brand-gradient divider bar>
        <subtitle muted>
    """
    if crumb:
        st.markdown(f"<div class='aeuf-crumb'>{crumb}</div>", unsafe_allow_html=True)
    st.markdown(f"# {title}")
    st.markdown("<div class='aeuf-divider'></div>", unsafe_allow_html=True)
    if caption:
        st.markdown(f"<div class='aeuf-subtle'>{caption}</div>", unsafe_allow_html=True)


def headline_metrics(*items: tuple[str, str, str | None]) -> None:
    """items: list of (label, value, optional sublabel)."""
    cols = st.columns(len(items))
    for col, (label, value, sub) in zip(cols, items, strict=True):
        with col:
            if sub:
                st.metric(label, value, sub)
            else:
                st.metric(label, value)


def fmt_usd(v: float, *, decimals: int = 0) -> str:
    if v is None:
        return "—"
    if abs(v) >= 1000:
        return f"${v:,.0f}"
    if abs(v) >= 10:
        return f"${v:,.{decimals}f}"
    return f"${v:,.2f}"


def fmt_int(v: int | float | None) -> str:
    if v is None:
        return "—"
    return f"{int(v):,}"


def vendor_donut(df: pd.DataFrame, value_col: str = "native_usd") -> go.Figure:
    fig = px.pie(
        df, names="vendor", values=value_col, hole=0.55,
        color="vendor", color_discrete_map=T.VENDOR_COLOR,
    )
    fig.update_traces(
        textposition="outside",
        textinfo="label+percent",
        marker=dict(line=dict(color="white", width=2)),
    )
    fig.update_layout(
        showlegend=False, margin=dict(t=10, b=10, l=10, r=10), height=260,
        paper_bgcolor="rgba(0,0,0,0)",
    )
    return fig


def plan_donut(df: pd.DataFrame) -> go.Figure:
    df = df.dropna(subset=["plan_type"]).copy()
    if df.empty:
        return go.Figure()
    fig = px.pie(
        df, names="plan_type", values="users", hole=0.55,
        color="plan_type", color_discrete_map=T.PLAN_COLOR,
    )
    fig.update_traces(
        textposition="outside",
        textinfo="label+value",
        marker=dict(line=dict(color="white", width=2)),
    )
    fig.update_layout(
        showlegend=False, margin=dict(t=10, b=10, l=10, r=10), height=260,
        paper_bgcolor="rgba(0,0,0,0)",
    )
    return fig


def model_bar(df: pd.DataFrame, value_col: str = "native_usd") -> go.Figure:
    df = df.copy().sort_values(value_col, ascending=True)
    df["label"] = df["model"].str.slice(0, 40)
    fig = px.bar(
        df, y="label", x=value_col, color="vendor", orientation="h",
        color_discrete_map=T.VENDOR_COLOR,
    )
    fig.update_layout(
        xaxis_title="Native cost (USD)", yaxis_title="",
        margin=dict(t=10, b=10, l=10, r=10),
        height=max(260, 24 * len(df) + 60),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="left", x=0),
    )
    fig.update_xaxes(showgrid=True, gridcolor=T.SLATE_100, tickprefix="$", tickformat=",.0f")
    return fig


def practice_bar(df: pd.DataFrame, *, display_name_lookup: dict[str, str] | None = None) -> go.Figure:
    df = df.copy().sort_values("native_usd", ascending=True)
    if display_name_lookup:
        df["label"] = df["practice"].map(lambda n: display_name_lookup.get(n, n))
    else:
        df["label"] = df["practice"]
    colours = [T.practice_color(n) for n in df["practice"]]
    fig = px.bar(
        df, x="native_usd", y="label", orientation="h",
        color="practice", color_discrete_sequence=colours,
    )
    fig.update_traces(
        hovertemplate="<b>%{y}</b><br>$%{x:,.2f}<br>users: %{customdata}",
        customdata=df["users"],
    )
    fig.update_layout(
        xaxis_title="Native cost (USD)", yaxis_title="",
        margin=dict(t=10, b=10, l=10, r=10), height=max(260, 30 * len(df) + 40),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        showlegend=False,
    )
    fig.update_xaxes(showgrid=True, gridcolor=T.SLATE_100, tickprefix="$", tickformat=",.0f")
    return fig


def weekly_trend_line(df: pd.DataFrame) -> go.Figure:
    if df.empty:
        return go.Figure()
    fig = px.line(
        df, x="week_start", y="native_usd", color="vendor",
        color_discrete_map=T.VENDOR_COLOR, markers=True,
    )
    fig.update_layout(
        xaxis_title="", yaxis_title="USD per week",
        margin=dict(t=10, b=10, l=10, r=10), height=260,
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="left", x=0),
    )
    fig.update_xaxes(showgrid=False)
    fig.update_yaxes(showgrid=True, gridcolor=T.SLATE_100, tickprefix="$", tickformat=",.0f")
    return fig


def daily_trend_line(df: pd.DataFrame) -> go.Figure:
    if df.empty:
        return go.Figure()
    fig = px.area(
        df, x="event_date", y="native_usd", color="vendor",
        color_discrete_map=T.VENDOR_COLOR,
    )
    fig.update_traces(line=dict(width=1.5))
    fig.update_layout(
        xaxis_title="", yaxis_title="USD per day",
        margin=dict(t=10, b=10, l=10, r=10), height=280,
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="left", x=0),
    )
    fig.update_xaxes(showgrid=False)
    fig.update_yaxes(showgrid=True, gridcolor=T.SLATE_100, tickprefix="$", tickformat=",.0f")
    return fig


def diag_card(level: str, title: str, verdict: str) -> str:
    """Render a diagnostic card as raw HTML (callable in st.markdown unsafe_allow_html)."""
    classes = {"ok": "ok", "warn": "warn", "alert": "alert", "info": "info"}.get(level, "info")
    return (
        f"<div class='aeuf-diag-card {classes}'>"
        f"<div class='title'>{title}</div>"
        f"<div class='verdict'>{verdict}</div>"
        f"</div>"
    )


def scenario_card(
    label: str,
    value: str,
    delta: str | None = None,
    *,
    delta_kind: str = "savings",
    highlight: bool = False,
) -> str:
    delta_class = "delta-savings" if delta_kind == "savings" else "delta-warning"
    delta_html = f"<div class='{delta_class}'>{delta}</div>" if delta else ""
    classes = "aeuf-scen-card highlight" if highlight else "aeuf-scen-card"
    return (
        f"<div class='{classes}'>"
        f"<div class='label'>{label}</div>"
        f"<div class='value'>{value}</div>"
        f"{delta_html}"
        f"</div>"
    )
