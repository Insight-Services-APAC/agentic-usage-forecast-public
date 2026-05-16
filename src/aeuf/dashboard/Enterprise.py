"""AEUF — Agentic Engineering Usage & Forecast dashboard.

Entry page = enterprise landing. The sidebar's Practice selector is consumed by
this and every page via st.session_state. Practice 'All' (no scope) is the default.
"""
from __future__ import annotations

import streamlit as st

from aeuf.dashboard.lib import data as D
from aeuf.dashboard.lib import theme as T
from aeuf.dashboard.lib.components import (
    diag_card,
    fmt_int,
    fmt_usd,
    header,
    headline_metrics,
    model_bar,
    plan_donut,
    practice_bar,
    vendor_donut,
    weekly_trend_line,
)

st.set_page_config(
    page_title="AEUF — Enterprise overview",
    page_icon="*",
    layout="wide",
    initial_sidebar_state="expanded",
)

T.inject(st)


def _scope_label_for_nav(practice: str | None) -> str:
    if practice is None:
        return "All business units"
    return D.practice_lookup().get(practice, practice)


def _sidebar_practice_selector() -> str | None:
    """One global filter, persisted to session state."""
    practices = ["All"] + D.list_practices()
    lookup = D.practice_lookup()
    default_idx = practices.index(st.session_state.get("practice", "All")) if st.session_state.get("practice") in practices else 0

    def _display(name: str) -> str:
        return "All practices" if name == "All" else lookup.get(name, name)

    choice = st.sidebar.selectbox(
        "Practice scope",
        options=practices,
        index=default_idx,
        format_func=_display,
        key="practice_selector",
    )
    st.session_state["practice"] = choice
    return None if choice == "All" else choice


def main() -> None:
    practice = _sidebar_practice_selector()
    T.tweaks_panel(st)
    T.render_topnav(st, active="enterprise", scope_label=_scope_label_for_nav(practice))

    scope_label = "all business units" if practice is None else D.practice_lookup().get(practice, practice)
    header(
        "Unified agentic-engineering spend",
        f"Cross-vendor usage across <b>GitHub Copilot</b> and <b>Claude Code</b>, with a single "
        f"canonical pricebook and one user identity per person. Scope: <b>{scope_label}</b>.",
        crumb="Enterprise · Cost overview",
    )

    tot = D.totals(practice)
    if tot["users"] == 0:
        st.warning("No data for the selected practice.")
        return

    period = ""
    if tot["first_date"] and tot["last_date"]:
        period = f"{tot['first_date']} → {tot['last_date']}"
    avg_per_user = tot["native_usd"] / max(tot["users"], 1)

    headline_metrics(
        ("Users", fmt_int(tot["users"]), None),
        ("Native cost", fmt_usd(tot["native_usd"]), period),
        ("Normalised cost", fmt_usd(tot["normalised_usd"]), "LiteLLM-recomputed"),
        ("Avg per user", fmt_usd(avg_per_user, decimals=2), None),
    )

    st.markdown("---")

    left, right = st.columns([1, 1])
    with left:
        st.subheader("Spend by vendor")
        v_split = D.vendor_split(practice)
        st.plotly_chart(vendor_donut(v_split), use_container_width=True, config={"displayModeBar": False})
        # Inline detail
        for _, row in v_split.iterrows():
            st.markdown(
                f"<span class='aeuf-badge aeuf-badge-indigo'>{row['vendor']}</span>"
                f"<span style='color:{T.SLATE_700};'>"
                f"{fmt_int(row['users'])} users · {fmt_int(row['events'])} events · "
                f"<b>{fmt_usd(row['native_usd'])}</b>"
                f"</span>",
                unsafe_allow_html=True,
            )
    with right:
        st.subheader("Claude Code plan mix")
        p_mix = D.plan_mix(practice)
        if p_mix.empty:
            st.info("No Claude Code users in this scope.")
        else:
            st.plotly_chart(plan_donut(p_mix), use_container_width=True, config={"displayModeBar": False})
            for _, row in p_mix.iterrows():
                if not row["plan_type"]:
                    continue
                st.markdown(
                    f"<span class='aeuf-badge aeuf-badge-slate'>{row['plan_type']}</span>"
                    f"<span style='color:{T.SLATE_700};'>"
                    f"{fmt_int(row['users'])} users · <b>{fmt_usd(row['native_usd'])}</b>"
                    f"</span>",
                    unsafe_allow_html=True,
                )

    st.markdown("---")
    st.subheader("Weekly spend trend")
    wt = D.weekly_trend(practice)
    st.plotly_chart(weekly_trend_line(wt), use_container_width=True, config={"displayModeBar": False})

    st.markdown("---")
    left, right = st.columns([1.2, 1])
    with left:
        st.subheader("Top models by spend")
        ms = D.model_split(practice, top=12)
        st.plotly_chart(model_bar(ms), use_container_width=True, config={"displayModeBar": False})
    with right:
        st.subheader("Top 10 users")
        top = D.top_users(practice, n=10)
        if not top.empty:
            practice_lookup = D.practice_lookup()
            disp = top.copy()
            disp["practice"] = disp["practice"].map(lambda n: practice_lookup.get(n, n))
            disp["native_usd"] = disp["native_usd"].map(lambda v: fmt_usd(v))
            disp = disp.rename(columns={
                "display_name": "User",
                "practice": "Practice",
                "vendors": "Vendors",
                "native_usd": "Spend",
            })[["User", "Practice", "Vendors", "Spend"]]
            st.dataframe(disp, hide_index=True, use_container_width=True)

    if practice is None:
        st.markdown("---")
        st.subheader("Spend by practice")
        ps = D.practice_split()
        st.plotly_chart(
            practice_bar(ps, display_name_lookup=D.practice_lookup()),
            use_container_width=True, config={"displayModeBar": False},
        )

    st.markdown("---")
    st.markdown(
        diag_card(
            "info",
            "What is this view?",
            "The Enterprise overview shows unified spend across vendors after cross-vendor user "
            "identity has been resolved. A user who appears in both Copilot and Claude Code "
            "counts once in the user total and is summed across both. Use the sidebar to scope "
            "to a single practice, or open the Forecaster page to project this spend forward "
            "under different optimisation assumptions.",
        ),
        unsafe_allow_html=True,
    )


main()
