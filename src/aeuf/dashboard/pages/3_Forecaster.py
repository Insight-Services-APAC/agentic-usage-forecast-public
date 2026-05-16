"""Cost forecaster + workload-shift simulator — the centrepiece feature.

Two scopes:
- Aggregate (all practices OR a single practice)
- Single user — baseline is that user's last-30d spend; the optimisation toggles
  default to whatever the user's diagnostic suggests, so the scenario shown
  on first render answers the question "what could this person save?"
"""
from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from aeuf.dashboard.lib import data as D
from aeuf.dashboard.lib import theme as T
from aeuf.dashboard.lib.components import fmt_usd, header, scenario_card
from aeuf.dashboard.lib.diagnostic import recommended_for
from aeuf.dashboard.lib.forecast import (
    OPTIMISATIONS,
    PLAN_PRICE_PER_MONTH,
    forecast,
)

st.set_page_config(
    page_title="AEUF — Forecaster",
    page_icon="*",
    layout="wide",
    initial_sidebar_state="expanded",
)

T.inject(st)

HORIZON_LABELS = {30: "30 days", 90: "90 days", 365: "12 months"}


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


def _baseline_30d(practice: str | None) -> dict:
    """Aggregate last-30-day baseline (all users in the practice scope)."""
    conn = D.get_conn()
    where = "WHERE practice = ?" if practice else ""
    params = [practice] if practice else []
    last_date = conn.execute(
        f"SELECT MAX(event_date) FROM unified_user_costs {where}", params,
    ).fetchone()[0]
    if last_date is None:
        return {"copilot": 0.0, "claude-code": 0.0, "copilot_users": 0, "cc_users": 0, "cc_plans": {}, "last_date": None}
    where_clause = where + (" AND" if where else "WHERE")
    rows = conn.execute(
        f"""
        SELECT vendor, SUM(native_cost_usd) AS native_usd
        FROM unified_user_costs
        {where_clause} event_date > (? - INTERVAL 30 DAY)
        GROUP BY vendor
        """,
        params + [last_date],
    ).fetchall()
    cost_by_vendor = {r[0]: float(r[1] or 0) for r in rows}

    user_rows = conn.execute(
        f"""
        SELECT vendor, COUNT(DISTINCT user_key)
        FROM users {('WHERE practice = ?' if practice else '')}
        GROUP BY vendor
        """,
        [practice] if practice else [],
    ).fetchall()
    users_by_vendor = {r[0]: int(r[1] or 0) for r in user_rows}

    plan_rows = conn.execute(
        f"""
        SELECT plan_type, COUNT(DISTINCT user_key)
        FROM users
        WHERE vendor = 'claude-code' {('AND practice = ?' if practice else '')}
        GROUP BY plan_type
        """,
        [practice] if practice else [],
    ).fetchall()
    cc_plans = {r[0]: int(r[1] or 0) for r in plan_rows if r[0]}

    return {
        "copilot":          cost_by_vendor.get("copilot", 0.0),
        "claude-code":      cost_by_vendor.get("claude-code", 0.0),
        "copilot_users":    users_by_vendor.get("copilot", 0),
        "cc_users":         users_by_vendor.get("claude-code", 0),
        "cc_plans":         cc_plans,
        "last_date":        last_date,
    }


def _baseline_30d_user(user_key: str) -> dict:
    """Last-30-day baseline scoped to one user_key. Returns the same shape as
    _baseline_30d so the rest of the page is scope-agnostic."""
    conn = D.get_conn()
    last_date = conn.execute(
        "SELECT MAX(event_date) FROM unified_user_costs WHERE user_key = ?",
        [user_key],
    ).fetchone()[0]
    if last_date is None:
        return {"copilot": 0.0, "claude-code": 0.0, "copilot_users": 0, "cc_users": 0, "cc_plans": {}, "last_date": None}
    rows = conn.execute(
        """
        SELECT vendor, SUM(native_cost_usd) AS native_usd
        FROM unified_user_costs
        WHERE user_key = ? AND event_date > (? - INTERVAL 30 DAY)
        GROUP BY vendor
        """,
        [user_key, last_date],
    ).fetchall()
    cost_by_vendor = {r[0]: float(r[1] or 0) for r in rows}

    # Per-user this is 0 or 1 in each vendor, but query it to be honest
    vendor_rows = conn.execute(
        "SELECT vendor, COUNT(*) FROM users WHERE user_key = ? GROUP BY vendor",
        [user_key],
    ).fetchall()
    users_by_vendor = {r[0]: int(r[1] or 0) for r in vendor_rows}

    plan_rows = conn.execute(
        "SELECT plan_type, COUNT(*) FROM users WHERE user_key = ? AND vendor = 'claude-code' GROUP BY plan_type",
        [user_key],
    ).fetchall()
    cc_plans = {r[0]: int(r[1] or 0) for r in plan_rows if r[0]}

    return {
        "copilot":          cost_by_vendor.get("copilot", 0.0),
        "claude-code":      cost_by_vendor.get("claude-code", 0.0),
        "copilot_users":    users_by_vendor.get("copilot", 0),
        "cc_users":         users_by_vendor.get("claude-code", 0),
        "cc_plans":         cc_plans,
        "last_date":        last_date,
    }


def _projection_chart(
    historical_weekly: pd.DataFrame,
    scenario_30d_total: float,
    horizon_days: int,
) -> go.Figure:
    fig = go.Figure()
    if not historical_weekly.empty:
        agg = historical_weekly.groupby("week_start", as_index=False)["native_usd"].sum()
        fig.add_trace(go.Scatter(
            x=agg["week_start"], y=agg["native_usd"],
            mode="lines+markers", name="Historical (actual)",
            line=dict(color=T.INDIGO_600, width=2.5),
            marker=dict(size=5),
        ))
        if not agg.empty:
            last_x = pd.to_datetime(agg["week_start"].max())
            weeks = max(1, horizon_days // 7)
            future_x = pd.date_range(start=last_x + pd.Timedelta(days=7), periods=weeks, freq="7D")
            weekly = scenario_30d_total * 7 / 30
            fig.add_trace(go.Scatter(
                x=future_x, y=[weekly] * weeks,
                mode="lines", name="Scenario (forecast)",
                line=dict(color=T.EMERALD_500, width=2.5, dash="dash"),
            ))
    fig.update_layout(
        xaxis_title="", yaxis_title="USD per week",
        margin=dict(t=10, b=10, l=10, r=10), height=300,
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="left", x=0),
    )
    fig.update_yaxes(showgrid=True, gridcolor=T.SLATE_100, tickprefix="$", tickformat=",.0f")
    return fig


def _weekly_trend_for_user(user_key: str) -> pd.DataFrame:
    conn = D.get_conn()
    return conn.execute(
        """
        SELECT date_trunc('week', event_date)::DATE AS week_start,
               vendor,
               SUM(native_cost_usd) AS native_usd
        FROM unified_user_costs
        WHERE user_key = ?
        GROUP BY 1, 2 ORDER BY 1, 2
        """,
        [user_key],
    ).fetch_df()


def main() -> None:
    practice = _sidebar_practice_selector()
    T.tweaks_panel(st)
    T.render_topnav(
        st, active="forecaster",
        scope_label=("All business units" if practice is None else D.practice_lookup().get(practice, practice)),
    )

    # === Scope selector + optional user picker ===
    with st.sidebar:
        st.markdown("---")
        scope_mode = st.radio(
            "Forecast scope",
            options=["Aggregate", "Single user"],
            index=0,
            horizontal=True,
            key="forecast_scope_mode",
            help="Aggregate = all users in the chosen practice. Single user = drill into one person; "
                 "their diagnostic auto-suggests which optimisations to apply.",
        )

    single_user_key: str | None = None
    single_user_display: str = ""
    recommended_codes: set[str] = set()
    user_detail: dict | None = None

    if scope_mode == "Single user":
        users_all = D.user_keys_with_costs(practice)
        if users_all.empty:
            st.warning("No users in scope. Widen the practice filter.")
            return
        with st.sidebar:
            search = st.text_input(
                "Find user",
                value="",
                placeholder="Type a name or handle…",
                key="forecast_user_search",
            )
        users = users_all
        if search:
            needle = search.casefold()
            mask = (
                users["display_name"].fillna("").str.casefold().str.contains(needle, regex=False)
                | users["user_key"].fillna("").str.casefold().str.contains(needle, regex=False)
            )
            users = users[mask]
        if users.empty:
            st.warning("No users match the search. Clear the filter or pick a different practice.")
            return
        user_options = users["user_key"].tolist()
        labels = {
            r["user_key"]: f"{r['display_name']}  ·  {fmt_usd(r['native_usd'])}"
            for _, r in users.iterrows()
        }
        with st.sidebar:
            st.caption(f"**{len(user_options):,}** user(s) match")
            single_user_key = st.selectbox(
                "User",
                options=user_options,
                index=0,
                format_func=lambda k: labels.get(k, k),
                key="forecast_user_selector",
            )
        single_user_display = users.set_index("user_key").loc[single_user_key, "display_name"]
        user_detail = D.user_detail(single_user_key)
        recommended_codes = recommended_for(user_detail)

    # === Header ===
    if single_user_key:
        header(
            f"User forecast — {single_user_display}",
            "Per-user projection with optimisation levers preselected from the diagnostic.",
            crumb="Forecaster · Single user",
        )
    else:
        scope_label = "all business units" if practice is None else D.practice_lookup().get(practice, practice)
        header(
            f"Cost forecaster — {scope_label}",
            "Project forward cost under tool-mix and optimisation scenarios. Adjust the dials on the left.",
            crumb="Forecaster · Aggregate",
        )

    base = _baseline_30d_user(single_user_key) if single_user_key else _baseline_30d(practice)
    if base["copilot"] == 0 and base["claude-code"] == 0:
        st.warning("No spend in scope to forecast.")
        return

    if single_user_key and recommended_codes:
        chips = " ".join(
            f"<span class='aeuf-badge aeuf-badge-emerald'>{c}</span>"
            for c in sorted(recommended_codes)
        )
        st.markdown(
            f"<div class='aeuf-subtle'>Diagnostic suggests "
            f"{len(recommended_codes)} optimisation(s) for this user: {chips} "
            f"<i>(pre-checked in the sidebar)</i></div>",
            unsafe_allow_html=True,
        )

    # === Forecast controls ===
    # Key suffix isolates the toggle/slider state per scope so changing user
    # gives that user a clean recommended-default state.
    scope_key = f"user:{single_user_key}" if single_user_key else f"agg:{practice or 'all'}"

    with st.sidebar:
        st.markdown("---")
        st.markdown("### Forecaster controls")
        horizon_days = st.radio(
            "Horizon",
            options=[30, 90, 365],
            format_func=lambda v: HORIZON_LABELS[v],
            index=1,
            horizontal=True,
            key=f"forecast_horizon_{scope_key}",
        )
        st.markdown("---")
        st.markdown("**Tool mix**")
        st.caption("Re-allocates total spend between vendors at dollar parity.")
        baseline_copilot_share = int(round(
            base["copilot"] / max(base["copilot"] + base["claude-code"], 1) * 100
        ))
        copilot_pct = st.slider(
            "Copilot share %",
            min_value=0, max_value=100,
            value=baseline_copilot_share,
            step=5,
            key=f"copilot_share_{scope_key}",
        )
        cc_pct = 100 - copilot_pct
        # Two-tone mix bar matching the design's mix display.
        st.markdown(
            f"<div class='aeuf-mix-display'>"
            f"<span class='left'>Copilot {copilot_pct}%</span>"
            f"<span class='right'>Claude Code {cc_pct}%</span>"
            f"</div>"
            f"<div class='aeuf-mix-bar'><div class='cc' style='width:{cc_pct}%'></div></div>",
            unsafe_allow_html=True,
        )

    # Optimisation controls live in main content as design-matching R-cards.
    # Read current slider state (or default) BEFORE rendering cards so impact pills are accurate.
    horizon_months = horizon_days / 30.0
    cc_total_30d = base["copilot"] + base["claude-code"]
    sc_cc_30d_pre_opt = cc_total_30d * (1 - copilot_pct / 100.0)

    selected: list[tuple] = []
    rcard_states: list[dict] = []
    for opt in OPTIMISATIONS:
        is_recommended = opt.code in recommended_codes
        toggle_key = f"opt_{opt.code}_{scope_key}"
        slider_key = f"opt_save_{opt.code}_{scope_key}"
        # Default state: on if recommended.
        is_on = st.session_state.get(toggle_key, is_recommended)
        applied_pct = st.session_state.get(slider_key, int(opt.default_savings * 100))
        impact_usd = sc_cc_30d_pre_opt * (applied_pct / 100.0) * horizon_months if is_on else (
            sc_cc_30d_pre_opt * opt.default_savings * horizon_months
        )
        rcard_states.append({
            "opt": opt,
            "is_recommended": is_recommended,
            "is_on": is_on,
            "applied_pct": applied_pct,
            "impact_usd": impact_usd,
            "toggle_key": toggle_key,
            "slider_key": slider_key,
        })
        if is_on:
            selected.append((opt, applied_pct / 100.0))

    # === Compute ===
    cc_plan_counts = dict(base["cc_plans"])
    fc = forecast(
        baseline_copilot_30d=base["copilot"],
        baseline_cc_30d=base["claude-code"],
        cc_user_count=base["cc_users"],
        cc_plan_counts=cc_plan_counts,
        copilot_user_count=base["copilot_users"],
        horizon_days=horizon_days,
        copilot_share=copilot_pct / 100.0,
        selected_savings=selected,
    )

    # === Scenario cards ===
    st.subheader(f"Projected over {HORIZON_LABELS[horizon_days]}")
    delta_api = fc["scenario_api_equiv"] - fc["baseline_api_equiv"]
    delta_actual = fc["scenario_actual"] - fc["baseline_actual"]
    pct_api = (delta_api / fc["baseline_api_equiv"] * 100) if fc["baseline_api_equiv"] else 0
    pct_actual = (delta_actual / fc["baseline_actual"] * 100) if fc["baseline_actual"] else 0

    def _delta_payload(absval: float, pct: float) -> tuple[str | None, str]:
        if abs(pct) < 0.05:
            return (None, "savings")
        sign = "−" if absval < 0 else "+"
        return (f"vs baseline: {sign}{fmt_usd(abs(absval))}  ({sign}{abs(pct):.1f}%)",
                "savings" if absval < 0 else "warning")

    api_delta_str, api_delta_kind = _delta_payload(delta_api, pct_api)
    act_delta_str, act_delta_kind = _delta_payload(delta_actual, pct_actual)

    col1, col2 = st.columns(2)
    with col1:
        st.markdown("#### API-equivalent (pure usage cost)")
        st.markdown(scenario_card("Baseline (today's mix)",
                                  fmt_usd(fc["baseline_api_equiv"])),
                    unsafe_allow_html=True)
        st.markdown(scenario_card(
            "Scenario", fmt_usd(fc["scenario_api_equiv"]),
            delta=api_delta_str, delta_kind=api_delta_kind, highlight=True),
            unsafe_allow_html=True)

    with col2:
        st.markdown("#### Actual paid (subscriptions + overage)")
        st.markdown(scenario_card("Baseline (today's mix)",
                                  fmt_usd(fc["baseline_actual"])),
                    unsafe_allow_html=True)
        st.markdown(scenario_card(
            "Scenario", fmt_usd(fc["scenario_actual"]),
            delta=act_delta_str, delta_kind=act_delta_kind, highlight=True),
            unsafe_allow_html=True)

    # === Optimisation R-cards (design's signature interactive element) ===
    st.markdown("---")
    st.subheader("Optimisations")
    st.markdown(
        "<div class='aeuf-subtle'>Toggle each lever. Combined savings compound multiplicatively; "
        "the emerald pill is the marginal $ impact at the chosen savings % over your horizon. "
        + ("<b>Suggested</b> tags come from this user's diagnostic." if recommended_codes
           else "Suggested tags appear in single-user mode after a diagnostic.")
        + "</div>",
        unsafe_allow_html=True,
    )
    for state in rcard_states:
        opt = state["opt"]
        active_cls = "active" if state["is_on"] else "inactive"
        suggested_cls = "suggested" if state["is_recommended"] else ""
        suggested_badge = " <span class='badge-suggested'>Suggested</span>" if state["is_recommended"] else ""
        impact_str = fmt_usd(state["impact_usd"])
        st.markdown(
            f"<div class='aeuf-rcard {active_cls} {suggested_cls}'>"
            f"<div class='rcode'>{opt.code}</div>"
            f"<div class='body'>"
            f"<div class='nameline'>{opt.label}{suggested_badge}</div>"
            f"<div class='desc'>{opt.short}</div>"
            f"</div>"
            f"<div class='impact'>−{impact_str}</div>"
            f"</div>",
            unsafe_allow_html=True,
        )
        toggle_col, slider_col = st.columns([1, 3])
        with toggle_col:
            st.toggle(
                "Apply", value=state["is_on"], key=state["toggle_key"],
                help=opt.short,
            )
        with slider_col:
            if state["is_on"]:
                st.slider(
                    f"{opt.code} savings %", 0, 80,
                    value=state["applied_pct"], step=1,
                    key=state["slider_key"],
                    label_visibility="collapsed",
                )

    # === Per-vendor decomposition table ===
    st.markdown("---")
    st.subheader("Vendor decomposition")
    decomp = pd.DataFrame([
        {"Vendor": "Copilot",
         "Baseline (30d)":     fmt_usd(base["copilot"]),
         "Scenario (30d)":     fmt_usd(fc["scenario_copilot_30d"]),
         "Optimisation factor": f"{(1 - fc['copilot_savings']) * 100:.1f}% remaining",
         "Users":               f"{base['copilot_users']:,}"},
        {"Vendor": "Claude Code",
         "Baseline (30d)":     fmt_usd(base["claude-code"]),
         "Scenario (30d)":     fmt_usd(fc["scenario_cc_30d"]),
         "Optimisation factor": f"{(1 - fc['cc_savings']) * 100:.1f}% remaining",
         "Users":               f"{base['cc_users']:,}"},
    ])
    st.dataframe(decomp, hide_index=True, use_container_width=True)

    # === Projection chart ===
    st.markdown("---")
    st.subheader("Projection (historical actuals + scenario forecast)")
    wt = _weekly_trend_for_user(single_user_key) if single_user_key else D.weekly_trend(practice)
    st.plotly_chart(
        _projection_chart(wt, fc["scenario_copilot_30d"] + fc["scenario_cc_30d"], horizon_days),
        use_container_width=True, config={"displayModeBar": False},
    )

    # === Diagnostic shortcut for single-user mode ===
    if single_user_key and user_detail and recommended_codes:
        st.markdown("---")
        st.subheader("Why these optimisations are suggested")
        from aeuf.dashboard.lib.components import diag_card
        from aeuf.dashboard.lib.diagnostic import diagnose
        signals = diagnose(user_detail)
        triggered = [s for s in signals if s.level in ("warn", "alert")]
        if triggered:
            for sig in triggered:
                st.markdown(
                    diag_card(
                        sig.level,
                        f"{sig.name} — <b>{sig.headline}</b>"
                        + (f"  <span style='color:{T.SLATE_500};font-weight:400;'>· {sig.metric}</span>" if sig.metric else ""),
                        sig.verdict,
                    ),
                    unsafe_allow_html=True,
                )
        else:
            st.info("No warn/alert signals — the optimisations above are universal levers, not user-specific.")

    # === Assumptions panel ===
    st.markdown("---")
    st.subheader("Assumptions in this forecast")
    plan_summary = ", ".join(
        f"{plan}: {n} users (${PLAN_PRICE_PER_MONTH.get(plan) or 0}/mo)"
        for plan, n in sorted(base["cc_plans"].items(), key=lambda kv: -kv[1])
    )
    st.markdown(f"""
- **Run-rate**: last 30 days of observed data ({fc['baseline_copilot_30d']:.0f} Copilot + {fc['baseline_cc_30d']:.0f} Claude Code) scaled to the chosen horizon ({fc['horizon_months']:.1f} months).
- **Tool-mix slider** re-allocates the COMBINED total at dollar parity — same total work, different tool split.
- **Optimisations compound multiplicatively**: combined savings = 1 − ∏(1 − s_i). All R1–R6 levers apply to Claude Code spend only (Copilot's premium-request opacity prevents per-token optimisation modelling).
- **Actual paid**:
  - Copilot — ${PLAN_PRICE_PER_MONTH['enterprise']}/seat/mo × users + estimated overage ({100*0.05:.0f}% of API-equivalent).
  - Claude Code — subscription fees per plan ({plan_summary or 'no plans assigned'}) + API-equivalent for api-tier users.
- **Single-user mode** sets `users = 1` per vendor present in the user record; subscription-fee math reflects that single seat.
- **Not yet modelled**: tiered pricing (Anthropic >200k context), fast-mode speed multiplier, time-varying rates, premium-request → token conversion for Copilot.
""")


main()
