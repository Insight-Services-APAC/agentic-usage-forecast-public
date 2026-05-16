"""Upload page — self-serve ingest for Copilot CSV and ccusage daily JSON.

Files are written to data/uploads/<ingest_id>/ and then ingested through the
existing adapters. Each file gets an ingest_runs row with full attribution
(vendor, user_key, plan, practice, row counts, status).
"""
from __future__ import annotations

import json
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

from aeuf.adapters.claude_code import ingest as cc_ingest
from aeuf.adapters.copilot import ingest as cp_ingest
from aeuf.core.identity import ensure_identity_schema, record_ingest_run, upsert_user
from aeuf.core.normalise import normalise
from aeuf.core.pricing import refresh as pricing_refresh
from aeuf.core.store import ensure_events_schema, insert_events
from aeuf.dashboard.lib import data as D
from aeuf.dashboard.lib import theme as T
from aeuf.dashboard.lib.components import fmt_int, fmt_usd, header

st.set_page_config(
    page_title="AEUF — Upload",
    page_icon="*",
    layout="wide",
    initial_sidebar_state="expanded",
)

T.inject(st)

UPLOAD_ROOT = Path("data/uploads")
PLAN_OPTIONS = ["pro", "max", "max20", "api"]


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


def _existing_cc_users() -> pd.DataFrame:
    """Existing claude-code users available as attribution targets."""
    conn = D.get_conn()
    return conn.execute(
        """
        SELECT user_key, display_name, plan_type, practice
        FROM users WHERE vendor = 'claude-code'
        ORDER BY user_key
        """
    ).fetch_df()


def _new_ingest_id() -> str:
    return f"ts-{int(time.time())}-{uuid.uuid4().hex[:6]}"


def _slugify_user_key(text: str) -> str:
    """Strip and lowercase; preserve `_` and `-`. Used to coerce free-text into an actor handle."""
    cleaned = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in (text or "").strip().lower())
    cleaned = "".join(c for c, prev in zip(cleaned, " " + cleaned, strict=False) if not (c == "_" and prev == "_"))
    return cleaned.strip("_-") or "user"


def _peek_cc_json(uploaded_file) -> dict:
    """Read uploaded ccusage JSON without consuming the file handle for later writes."""
    pos = uploaded_file.tell()
    uploaded_file.seek(0)
    data = json.loads(uploaded_file.read().decode("utf-8"))
    uploaded_file.seek(pos)
    daily = data.get("daily") or []
    totals = data.get("totals") or {}
    return {
        "daily_count": len(daily),
        "first_date": daily[0].get("date") if daily else None,
        "last_date":  daily[-1].get("date") if daily else None,
        "total_cost": float(totals.get("totalCost") or 0.0),
        "models": sorted({
            mb.get("modelName")
            for d in daily
            for mb in (d.get("modelBreakdowns") or [])
            if isinstance(mb.get("modelName"), str)
        }),
    }


def _peek_copilot_csv(uploaded_file) -> dict:
    pos = uploaded_file.tell()
    uploaded_file.seek(0)
    df = pd.read_csv(uploaded_file)
    uploaded_file.seek(pos)
    return {
        "rows": len(df),
        "first_date": str(df["date"].min()) if "date" in df.columns and len(df) else None,
        "last_date":  str(df["date"].max()) if "date" in df.columns and len(df) else None,
        "users": int(df["username"].nunique()) if "username" in df.columns else 0,
    }


def _save_upload(uploaded_file, target_dir: Path) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / uploaded_file.name
    pos = uploaded_file.tell()
    uploaded_file.seek(0)
    target.write_bytes(uploaded_file.read())
    uploaded_file.seek(pos)
    return target


def _run_ingest(jobs: list[dict], do_pricing_refresh: bool = True) -> dict:
    """Execute all staged jobs sequentially. Returns a summary dict for the result card."""
    conn = D.get_conn()
    ensure_events_schema(conn)
    ensure_identity_schema(conn)

    ingest_id = _new_ingest_id()
    upload_dir = UPLOAD_ROOT / ingest_id
    results: list[dict] = []
    total_new_rows = 0
    new_models_total: set[tuple[str, str]] = set()
    failures = 0

    for idx, job in enumerate(jobs):
        started = datetime.now()
        status = "success"
        err = None
        new_rows = 0
        total_rows = 0
        cost = 0.0
        try:
            saved_path = _save_upload(job["file"], upload_dir)
            if job["vendor"] == "copilot":
                df = cp_ingest(saved_path, source=f"copilot:{job['file'].name}:{ingest_id}")
                total_rows = len(df)
                cost = float(df["native_cost_usd"].sum())
                new_rows, _ = insert_events(conn, df, staging=f"staging_{idx}")
            else:
                actor = job["user_key"]
                df = cc_ingest(
                    saved_path, actor=actor,
                    source=f"claude-code:{job['file'].name}:{ingest_id}",
                )
                total_rows = len(df)
                cost = float(df["native_cost_usd"].sum())
                new_rows, _ = insert_events(conn, df, staging=f"staging_{idx}")
                # Upsert the user identity row
                upsert_user(
                    conn,
                    user_key=job["user_key"],
                    display_name=job["display_name"],
                    vendor="claude-code",
                    actor_id=f"claude-code:_:{actor}",
                    plan_type=job["plan_type"],
                    practice=job["practice"],
                )
            # Track new models for the missing-price report
            for (v, m) in conn.execute(
                "SELECT DISTINCT vendor, model FROM events WHERE vendor = ? AND model NOT IN "
                "(SELECT model FROM pricing WHERE vendor = ?)",
                [job["vendor"], job["vendor"]],
            ).fetchall():
                new_models_total.add((v, m))
        except Exception as e:
            status = "failed"
            err = str(e)
            failures += 1
            traceback.print_exc()
        completed = datetime.now()
        record_ingest_run(
            conn,
            ingest_id=ingest_id,
            file_index=idx,
            started_at=started, completed_at=completed,
            vendor=job["vendor"], file_name=job["file"].name,
            file_path=str(upload_dir / job["file"].name),
            user_key=job.get("user_key"),
            display_name=job.get("display_name"),
            plan_type=job.get("plan_type"),
            practice=job.get("practice"),
            rows_ingested=total_rows, new_rows=new_rows,
            native_cost_usd=cost, status=status, error_msg=err,
        )
        total_new_rows += new_rows
        results.append({**job, "status": status, "error": err, "new_rows": new_rows, "cost": cost})

    pricing_summary = None
    if do_pricing_refresh and total_new_rows > 0:
        try:
            pb = pricing_refresh(conn)
            matched = int(pb["matched_litellm_key"].notna().sum())
            pricing_summary = {"rows": len(pb), "matched": matched, "unmatched": len(pb) - matched}
            normalise(conn)
        except Exception as e:
            pricing_summary = {"error": str(e)}

    D.clear_caches()

    return {
        "ingest_id":      ingest_id,
        "total_jobs":     len(jobs),
        "failures":       failures,
        "total_new_rows": total_new_rows,
        "results":        results,
        "pricing":        pricing_summary,
        "new_models":     sorted(new_models_total),
    }


def _attribution_form(uploaded_file, *, idx: int, existing_users: pd.DataFrame, practices: list[str]) -> dict | None:
    """Render the per-file attribution form for a Claude Code JSON upload.

    Returns a job dict if valid, else None.
    """
    try:
        peek = _peek_cc_json(uploaded_file)
    except Exception as e:
        st.error(f"Could not parse `{uploaded_file.name}` as ccusage JSON: {e}")
        return None

    default_stem = Path(uploaded_file.name).stem
    with st.container(border=True):
        st.markdown(f"**`{uploaded_file.name}`**  · {peek['daily_count']} days · "
                    f"{peek['first_date']} → {peek['last_date']} · "
                    f"native cost **{fmt_usd(peek['total_cost'])}** · "
                    f"models: {', '.join(peek['models']) if peek['models'] else '—'}")
        cols = st.columns([2, 2, 1.5, 2])
        with cols[0]:
            options = ["(new user)"] + existing_users["user_key"].tolist()
            label_map = {
                u["user_key"]: f"{u['display_name']} ({u['user_key']})"
                for _, u in existing_users.iterrows()
            }
            default_idx = options.index(default_stem) if default_stem in options else 0
            chosen = st.selectbox(
                "Attribute to",
                options=options,
                index=default_idx,
                format_func=lambda v: "+ Create new user" if v == "(new user)" else label_map.get(v, v),
                key=f"upload_user_select_{idx}",
            )
        if chosen == "(new user)":
            with cols[0]:
                user_key_input = st.text_input(
                    "New user_key (handle)", value=default_stem,
                    key=f"upload_new_userkey_{idx}",
                )
            with cols[1]:
                display_name = st.text_input(
                    "Display name", value=default_stem.replace("_", " ").title(),
                    key=f"upload_new_display_{idx}",
                )
            existing_match = None
        else:
            row = existing_users[existing_users["user_key"] == chosen].iloc[0]
            user_key_input = chosen
            display_name = row["display_name"]
            with cols[1]:
                st.text_input("Display name", value=display_name, disabled=True, key=f"upload_disp_{idx}")
            existing_match = row
        with cols[2]:
            default_plan = (
                existing_match["plan_type"] if existing_match is not None
                and existing_match.get("plan_type") in PLAN_OPTIONS
                else "max"
            )
            plan = st.selectbox(
                "Plan",
                options=PLAN_OPTIONS,
                index=PLAN_OPTIONS.index(default_plan),
                key=f"upload_plan_{idx}",
            )
        with cols[3]:
            default_practice = (
                existing_match["practice"] if existing_match is not None
                and existing_match.get("practice") in practices
                else practices[0] if practices else ""
            )
            practice_pick = st.selectbox(
                "Practice",
                options=practices,
                index=practices.index(default_practice) if default_practice in practices else 0,
                format_func=lambda n: D.practice_lookup().get(n, n),
                key=f"upload_practice_{idx}",
            )
    return {
        "vendor": "claude-code",
        "file": uploaded_file,
        "user_key": _slugify_user_key(user_key_input or default_stem),
        "display_name": display_name or default_stem,
        "plan_type": plan,
        "practice": practice_pick,
    }


def main() -> None:
    practice = _sidebar_practice_selector()
    T.tweaks_panel(st)
    T.render_topnav(
        st, active="upload",
        scope_label=("All business units" if practice is None else D.practice_lookup().get(practice, practice)),
    )
    # Ensure ingest_runs / users / practices tables exist before anything queries them.
    conn = D.get_conn()
    ensure_events_schema(conn)
    ensure_identity_schema(conn)
    header(
        "Upload usage data",
        "Drop a Copilot CSV or one-or-more <code>ccusage daily --json</code> files. "
        "Files ingest immediately; pricing refresh and normalisation run automatically.",
        crumb="Ingest · Self-serve",
    )

    existing_users = _existing_cc_users()
    practices = D.list_practices()

    col_csv, col_json = st.columns(2)

    with col_csv:
        st.markdown(
            "<div class='aeuf-vendor-card copilot'>"
            "<div class='vendor-ico'>GH</div>"
            "<h3>GitHub Copilot CSV</h3>"
            "<div class='meta'>One enterprise billing export. Headers expected: "
            "<code>date, username, product, sku, model, quantity, …</code></div>"
            "</div>",
            unsafe_allow_html=True,
        )
        csv_files = st.file_uploader(
            "Drop CSV",
            type=["csv"],
            accept_multiple_files=False,
            key="upload_csv",
            label_visibility="collapsed",
        )
        csv_job = None
        if csv_files is not None:
            try:
                peek = _peek_copilot_csv(csv_files)
                with st.container(border=True):
                    st.markdown(
                        f"**`{csv_files.name}`** · {fmt_int(peek['rows'])} rows · "
                        f"{peek['first_date']} → {peek['last_date']} · "
                        f"{fmt_int(peek['users'])} usernames"
                    )
                csv_job = {"vendor": "copilot", "file": csv_files}
            except Exception as e:
                st.error(f"Could not parse CSV: {e}")

    with col_json:
        st.markdown(
            "<div class='aeuf-vendor-card cc'>"
            "<div class='vendor-ico'>CC</div>"
            "<h3>Claude Code (<code>ccusage --json daily</code>)</h3>"
            "<div class='meta'>Drop one file per user. Attribution form appears below each file.</div>"
            "</div>",
            unsafe_allow_html=True,
        )
        json_files = st.file_uploader(
            "Drop JSON(s)",
            type=["json"],
            accept_multiple_files=True,
            key="upload_json",
            label_visibility="collapsed",
        )

    json_jobs: list[dict] = []
    if json_files:
        st.markdown("### Attribution")
        for i, f in enumerate(json_files):
            job = _attribution_form(f, idx=i, existing_users=existing_users, practices=practices)
            if job is not None:
                json_jobs.append(job)

    staged = ([] if csv_job is None else [csv_job]) + json_jobs

    st.markdown("---")
    left, right = st.columns([3, 1])
    with left:
        st.markdown(f"**{len(staged)} file(s) staged.**  Click ingest to write under `data/uploads/<ingest_id>/` and load into DuckDB.")
    with right:
        ingest_clicked = st.button("Ingest", type="primary", disabled=(len(staged) == 0), use_container_width=True)

    if ingest_clicked and staged:
        with st.status("Ingesting…", expanded=True) as status:
            st.write("Writing files under `data/uploads/<ingest_id>/`…")
            summary = _run_ingest(staged, do_pricing_refresh=True)
            if summary["failures"] == 0:
                status.update(label=f"Ingested {summary['total_new_rows']:,} new rows from {summary['total_jobs']} file(s).", state="complete")
            else:
                status.update(label=f"Completed with {summary['failures']} failure(s).", state="error")
        # Result detail card
        for r in summary["results"]:
            if r["status"] == "success":
                st.success(
                    f"`{r['file'].name}` · {r['vendor']} · "
                    f"+{r['new_rows']:,} new rows · {fmt_usd(r['cost'])} native cost"
                )
            else:
                st.error(f"`{r['file'].name}` failed: {r['error']}")
        if summary["pricing"]:
            p = summary["pricing"]
            if "error" in p:
                st.warning(f"Pricing refresh failed: {p['error']}")
            else:
                st.info(
                    f"Pricing refreshed · {p['rows']} models · "
                    f"{p['matched']} matched · {p['unmatched']} unmatched"
                )
        if summary["new_models"]:
            st.warning(
                f"Models still without LiteLLM prices ({len(summary['new_models'])}): "
                + ", ".join(f"`{v}:{m}`" for v, m in summary["new_models"][:8])
                + ("…" if len(summary["new_models"]) > 8 else "")
            )

    # === Uploads history ===
    st.markdown("---")
    st.subheader("Recent uploads")
    hist = conn.execute(
        """
        SELECT started_at, vendor, file_name, user_key, plan_type, practice,
               rows_ingested, new_rows, ROUND(native_cost_usd, 2) AS native_cost_usd, status, error_msg
        FROM ingest_runs
        ORDER BY started_at DESC
        LIMIT 30
        """
    ).fetch_df()
    if hist.empty:
        st.info("No uploads recorded yet. The table will populate after the first ingest.")
    else:
        display = hist.copy()
        display["native_cost_usd"] = display["native_cost_usd"].map(lambda v: fmt_usd(v or 0))
        display = display.rename(columns={
            "started_at":      "When",
            "vendor":          "Vendor",
            "file_name":       "File",
            "user_key":        "User",
            "plan_type":       "Plan",
            "practice":        "Practice",
            "rows_ingested":   "Rows",
            "new_rows":        "New rows",
            "native_cost_usd": "Native cost",
            "status":          "Status",
            "error_msg":       "Error",
        })
        st.dataframe(display, hide_index=True, use_container_width=True)


main()
