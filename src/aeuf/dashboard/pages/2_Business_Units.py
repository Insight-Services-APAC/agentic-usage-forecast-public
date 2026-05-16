"""Practice view — same charts as Enterprise but scoped to a single practice."""
from __future__ import annotations

import streamlit as st

from aeuf.dashboard.lib import data as D
from aeuf.dashboard.lib import theme as T
from aeuf.dashboard.lib.components import (
    daily_trend_line,
    fmt_int,
    fmt_usd,
    headline_metrics,
    model_bar,
    plan_donut,
    vendor_donut,
)

st.set_page_config(
    page_title="AEUF — Practices",
    page_icon="*",
    layout="wide",
    initial_sidebar_state="expanded",
)

T.inject(st)


def main() -> None:
    practices = D.list_practices()
    lookup = D.practice_lookup()

    # Practice picker on the page (sidebar still has scope, but this page is practice-driven)
    default_idx = 0
    if st.session_state.get("practice") and st.session_state["practice"] in practices:
        default_idx = practices.index(st.session_state["practice"])
    picked = st.sidebar.selectbox(
        "Practice scope",
        options=practices,
        index=default_idx,
        format_func=lambda n: lookup.get(n, n),
        key="practice_selector",
    )
    st.session_state["practice"] = picked
    T.tweaks_panel(st)
    T.render_topnav(st, active="business_units", scope_label=lookup.get(picked, picked))

    practice_colour = T.practice_color(picked)
    st.markdown(
        f"<div class='aeuf-crumb' style='color:{practice_colour};'>"
        f"<span style='background:{practice_colour}!important;'></span>Business Unit · "
        f"{lookup.get(picked, picked)}</div>",
        unsafe_allow_html=True,
    )
    st.markdown(
        f"<div style='display:flex;align-items:center;gap:14px;margin-bottom:0.2rem;'>"
        f"<span style='display:inline-block;width:14px;height:42px;background:{practice_colour};border-radius:3px;'></span>"
        f"<h1 style='margin:0;'>{lookup.get(picked, picked)}</h1>"
        f"</div>"
        f"<div class='aeuf-divider' style='background:{practice_colour};'></div>"
        f"<div class='aeuf-subtle'>Business Unit-scoped roll-up for the BU owner: spend, vendor mix, "
        f"model preferences, and a ranked user table. Switch BU via the sidebar.</div>",
        unsafe_allow_html=True,
    )

    tot = D.totals(picked)
    if tot["users"] == 0:
        st.warning("No data for this practice.")
        return
    avg = tot["native_usd"] / max(tot["users"], 1)

    headline_metrics(
        ("Users", fmt_int(tot["users"]), None),
        ("Native cost", fmt_usd(tot["native_usd"]),
         f"{tot['first_date']} → {tot['last_date']}" if tot['first_date'] else None),
        ("Normalised cost", fmt_usd(tot["normalised_usd"]), None),
        ("Avg per user", fmt_usd(avg, decimals=2), None),
    )

    st.markdown("---")
    left, right = st.columns([1, 1])
    with left:
        st.subheader("Spend by vendor")
        v = D.vendor_split(picked)
        st.plotly_chart(vendor_donut(v), use_container_width=True, config={"displayModeBar": False})
        for _, row in v.iterrows():
            st.markdown(
                f"<span class='aeuf-badge aeuf-badge-indigo'>{row['vendor']}</span>"
                f"<span style='color:{T.SLATE_700};'>{fmt_int(row['users'])} users · "
                f"<b>{fmt_usd(row['native_usd'])}</b></span>",
                unsafe_allow_html=True,
            )
    with right:
        st.subheader("Claude Code plan mix")
        p = D.plan_mix(picked)
        if p.empty:
            st.info("No Claude Code users in this practice.")
        else:
            st.plotly_chart(plan_donut(p), use_container_width=True, config={"displayModeBar": False})

    st.markdown("---")
    st.subheader("Daily spend trend")
    st.plotly_chart(daily_trend_line(D.daily_trend(picked)),
                    use_container_width=True, config={"displayModeBar": False})

    st.markdown("---")
    left, right = st.columns([1.2, 1])
    with left:
        st.subheader("Top models by spend")
        ms = D.model_split(picked, top=12)
        st.plotly_chart(model_bar(ms), use_container_width=True, config={"displayModeBar": False})
    with right:
        st.subheader("Users in this practice (top 15)")
        ud = D.user_directory(picked).head(15).copy()
        ud["native_cost_usd"] = ud["native_cost_usd"].map(lambda v: fmt_usd(v))
        ud = ud.rename(columns={
            "display_name": "User",
            "vendors": "Vendors",
            "plans": "Plans",
            "native_cost_usd": "Spend",
        })[["User", "Vendors", "Plans", "Spend"]]
        st.dataframe(ud, hide_index=True, use_container_width=True)


main()
