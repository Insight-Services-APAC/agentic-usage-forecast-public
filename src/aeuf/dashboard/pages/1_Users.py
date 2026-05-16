"""User detail view — per-user breakdown + the diagnostic report card."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from aeuf.dashboard.lib import data as D
from aeuf.dashboard.lib import theme as T
from aeuf.dashboard.lib.components import (
    daily_trend_line,
    diag_card,
    fmt_int,
    fmt_usd,
    header,
    headline_metrics,
    model_bar,
    vendor_donut,
)
from aeuf.dashboard.lib.diagnostic import diagnose

st.set_page_config(
    page_title="AEUF — Users",
    page_icon="*",
    layout="wide",
    initial_sidebar_state="expanded",
)

T.inject(st)


def _sidebar_practice_selector() -> str | None:
    practices = ["All"] + D.list_practices()
    lookup = D.practice_lookup()
    default_idx = practices.index(st.session_state.get("practice", "All")) if st.session_state.get("practice") in practices else 0
    choice = st.sidebar.selectbox(
        "Practice scope",
        options=practices,
        index=default_idx,
        format_func=lambda n: "All practices" if n == "All" else lookup.get(n, n),
        key="practice_selector",
    )
    st.session_state["practice"] = choice
    return None if choice == "All" else choice


def main() -> None:
    practice = _sidebar_practice_selector()
    T.tweaks_panel(st)
    T.render_topnav(
        st, active="users",
        scope_label=("All business units" if practice is None else D.practice_lookup().get(practice, practice)),
    )
    header(
        "Who's driving spend — and how to optimise it",
        "Pick a user to inspect their spend shape, surface model and cache-efficiency signals, "
        "and run the optimisation diagnostic.",
        crumb="Users · Per-person view",
    )

    users_all = D.user_keys_with_costs(practice)
    if users_all.empty:
        st.warning("No users in scope.")
        return

    # === Search + practice filter row ===
    practices_list = D.list_practices()
    practice_lookup = D.practice_lookup()
    col_search, col_practice = st.columns([2, 1])
    with col_search:
        search = st.text_input(
            "Find user",
            value="",
            placeholder="Type a name or handle (matches both)…",
            key="user_search",
            label_visibility="visible",
        )
    with col_practice:
        page_practice = st.selectbox(
            "Filter by practice (page-local)",
            options=["(use sidebar scope)"] + practices_list,
            index=0,
            format_func=lambda n: "(use sidebar scope)" if n == "(use sidebar scope)" else practice_lookup.get(n, n),
            key="user_page_practice_filter",
        )

    # Apply page-local practice filter on top of the sidebar scope
    users = users_all.copy()
    if page_practice != "(use sidebar scope)":
        from aeuf.dashboard.lib.data import get_conn
        keys_in_practice = {
            r[0]
            for r in get_conn().execute(
                "SELECT DISTINCT user_key FROM users WHERE practice = ?",
                [page_practice],
            ).fetchall()
        }
        users = users[users["user_key"].isin(keys_in_practice)]
    if search:
        needle = search.casefold()
        mask = (
            users["display_name"].fillna("").str.casefold().str.contains(needle, regex=False)
            | users["user_key"].fillna("").str.casefold().str.contains(needle, regex=False)
        )
        users = users[mask]

    if users.empty:
        st.warning("No users match those filters.")
        return

    user_options = users["user_key"].tolist()
    labels = {
        r["user_key"]: f"{r['display_name']}  ·  {fmt_usd(r['native_usd'])}"
        for _, r in users.iterrows()
    }
    st.caption(f"**{len(user_options):,}** user(s) match (sorted by spend).")
    selected = st.selectbox(
        "User",
        options=user_options,
        index=0,
        format_func=lambda k: labels.get(k, k),
        key="user_selector",
    )

    detail = D.user_detail(selected)
    if detail["events"] == 0:
        st.info("Selected user has no events in this database.")
        return

    period = ""
    if detail["first_seen"] and detail["last_seen"]:
        period = f"{detail['first_seen']} → {detail['last_seen']}"

    practice_slug = detail["practice"]
    practice_display = D.practice_lookup().get(practice_slug, practice_slug)
    practice_colour = T.practice_color(practice_slug)
    st.markdown(
        f"### {detail['display_name']}  "
        f"<span class='aeuf-badge' style='background:{practice_colour}22;color:{practice_colour};"
        f"border:1px solid {practice_colour}44;'>{practice_display}</span>",
        unsafe_allow_html=True,
    )

    # Per-vendor plan badges
    if detail["plans"]:
        plan_badges = " ".join(
            f"<span class='aeuf-badge aeuf-badge-slate'>{p.strip()}</span>"
            for p in detail["plans"].split(",")
            if p.strip()
        )
        st.markdown(f"Plans across vendors: {plan_badges}", unsafe_allow_html=True)
    st.markdown(f"<div class='aeuf-subtle'>{period} · {detail['events']:,} events</div>",
                unsafe_allow_html=True)

    headline_metrics(
        ("Native cost", fmt_usd(detail["native_usd"]), None),
        ("Normalised cost", fmt_usd(detail["norm_usd"]), None),
        ("Vendors", detail["vendors"] or "—", None),
        ("Events", fmt_int(detail["events"]), None),
    )

    st.markdown("---")

    left, right = st.columns([1, 1.3])
    with left:
        st.subheader("By vendor")
        if not detail["by_vendor"].empty:
            st.plotly_chart(vendor_donut(detail["by_vendor"]), use_container_width=True,
                            config={"displayModeBar": False})
            for _, row in detail["by_vendor"].iterrows():
                st.markdown(
                    f"<span class='aeuf-badge aeuf-badge-indigo'>{row['vendor']}</span> "
                    f"<span style='color:{T.SLATE_700};'>{fmt_int(row['events'])} events · "
                    f"<b>{fmt_usd(row['native_usd'])}</b></span>",
                    unsafe_allow_html=True,
                )
    with right:
        st.subheader("By model")
        if not detail["by_model"].empty:
            st.plotly_chart(model_bar(detail["by_model"]), use_container_width=True,
                            config={"displayModeBar": False})

    st.markdown("---")
    st.subheader("Daily spend")
    st.plotly_chart(daily_trend_line(detail["daily"]), use_container_width=True,
                    config={"displayModeBar": False})

    st.markdown("---")
    st.subheader("Optimisation diagnostic")
    st.markdown(
        "<div class='aeuf-subtle'>Signals from "
        "<code>docs/research/claude-code-spend-detection-patterns.md</code>. "
        "Each card states the verdict and the action implied.</div>",
        unsafe_allow_html=True,
    )

    signals = diagnose(detail)
    if not signals:
        st.info(
            "Diagnostic is currently Claude-Code-aware; this user has no Claude Code events "
            "to evaluate against the framework."
        )
    else:
        for sig in signals:
            st.markdown(
                diag_card(
                    sig.level,
                    f"{sig.name} — <b>{sig.headline}</b>"
                    + (f"  <span style='color:{T.SLATE_500};font-weight:400;'>· {sig.metric}</span>"
                       if sig.metric else ""),
                    sig.verdict,
                ),
                unsafe_allow_html=True,
            )

    # Token shape footer for CC-aware users
    tk = detail["tokens"]
    if any(tk.values()):
        st.markdown("---")
        st.subheader("Token shape (Claude Code)")
        token_df = pd.DataFrame([
            {"class": "input",          "tokens": tk["input"]},
            {"class": "output",         "tokens": tk["output"]},
            {"class": "cache_read",     "tokens": tk["cache_read"]},
            {"class": "cache_creation", "tokens": tk["cache_creation"]},
        ])
        token_df["tokens"] = token_df["tokens"].map(lambda v: f"{int(v):,}")
        st.dataframe(token_df, hide_index=True, use_container_width=True)


main()
