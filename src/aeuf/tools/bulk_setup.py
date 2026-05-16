"""One-shot setup: build users.csv, ingest Copilot + all Claude Code JSONs, refresh pricing, normalise.

Run order:
  1. Ingest Copilot CSV   → events table
  2. Ingest every JSON in data/claude_code/ → events table
  3. Generate users.csv mapping every Copilot username + every CC actor → user_key
     - Cross-vendor mappings come from synthesise_claude_code.SYNTH_PROFILES
     - Plus a manual Ada mapping (real CC data → a chosen Copilot synth username)
     - All other Copilot users get a Copilot-only row, plan_type='enterprise'
  4. Load practices.csv + users.csv into DuckDB
  5. Refresh pricing (live LiteLLM)
  6. Normalise events
"""
from __future__ import annotations

import argparse
import csv
import random
from pathlib import Path
from typing import Final

from aeuf.adapters.claude_code import ingest as cc_ingest
from aeuf.adapters.copilot import ingest as cp_ingest
from aeuf.core.identity import (
    ensure_identity_schema,
    load_practices_csv,
    load_users_csv,
)
from aeuf.core.normalise import normalise
from aeuf.core.pricing import refresh as pricing_refresh
from aeuf.core.store import connect, ensure_events_schema, insert_events
from aeuf.tools.synthesise_claude_code import SYNTH_PROFILES

PRACTICES: Final[tuple[str, ...]] = (
    "engineering",
    "product",
    "data-and-ai",
    "platform",
    "sales",
    "pmo",
    "cto",
    "operations",
)

# Ada is our real Claude Code user. For demo purposes, map to one synth Copilot identity.
ADA_COPILOT_USERNAME: Final[str] = "synth_user_00001"

# Plan distribution for Copilot-only users (Copilot is enterprise-licensed only here).
COPILOT_PLAN: Final[str] = "enterprise"


def _slugify_name(name: str) -> str:
    return name.lower().replace(" ", "_").replace("-", "_")


def _display_name_for_copilot(username: str) -> str:
    """Convert 'synth_user_00042' → 'Synth User 00042' for display."""
    parts = username.replace("_", " ").title()
    return parts


def build_users_csv(
    copilot_pairs: list[tuple[str, str]],
    cc_pairs: list[tuple[str, str]],
    *,
    out_path: Path,
    seed: int = 42,
) -> int:
    """Generate the users.csv mapping. Returns the number of rows written.

    Each (user_key, vendor) pair is one row. Cross-vendor users have two rows
    sharing a user_key. Inputs are (actor_id, username) pairs from the events table.
    """
    practice_choices = list(PRACTICES)
    practice_seed = random.Random(seed)

    # Cross-vendor map keyed by Copilot username (last : segment) and by CC actor.
    cv_by_cpu: dict[str, dict] = {}
    cv_by_actor: dict[str, dict] = {}
    for prof in SYNTH_PROFILES:
        record = {
            "user_key": prof.actor,
            "display_name": prof.display_name,
            "cc_plan": prof.plan_type,
            "practice": prof.practice,
        }
        cv_by_actor[prof.actor] = record
        if prof.copilot_username:
            cv_by_cpu[prof.copilot_username] = record

    ada_record = {
        "user_key": "ada",
        "display_name": "Ada Lovelace",
        "cc_plan": "max20",
        "practice": "data-and-ai",
    }
    cv_by_actor["ada"] = ada_record
    cv_by_cpu[ADA_COPILOT_USERNAME] = ada_record

    rows: list[dict] = []
    for actor_id, username in copilot_pairs:
        cv = cv_by_cpu.get(username)
        user_key = cv["user_key"] if cv else username
        display_name = cv["display_name"] if cv else _display_name_for_copilot(username)
        practice = cv["practice"] if cv else practice_seed.choice(practice_choices)
        rows.append({
            "user_key": user_key,
            "display_name": display_name,
            "vendor": "copilot",
            "actor_id": actor_id,
            "plan_type": COPILOT_PLAN,
            "practice": practice,
        })

    for actor_id, actor in cc_pairs:
        cv = cv_by_actor.get(actor)
        if cv:
            user_key = cv["user_key"]
            display_name = cv["display_name"]
            plan = cv["cc_plan"]
            practice = cv["practice"]
        else:
            user_key = actor
            display_name = _display_name_for_copilot(actor)
            plan = "max"
            practice = practice_seed.choice(practice_choices)
        rows.append({
            "user_key": user_key,
            "display_name": display_name,
            "vendor": "claude-code",
            "actor_id": actor_id,
            "plan_type": plan,
            "practice": practice,
        })

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=["user_key", "display_name", "vendor", "actor_id", "plan_type", "practice"]
        )
        writer.writeheader()
        for r in rows:
            writer.writerow(r)
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bulk setup the AEUF events DB end to end.")
    parser.add_argument("--copilot-csv", type=Path, default=Path("data/synthetic.csv"))
    parser.add_argument("--cc-dir", type=Path, default=Path("data/claude_code"))
    parser.add_argument("--db", type=Path, default=Path("data/events.duckdb"))
    parser.add_argument("--users-csv", type=Path, default=Path("data/users.csv"))
    parser.add_argument("--practices-csv", type=Path, default=Path("data/practices.csv"))
    parser.add_argument("--litellm-source", default=None,
                        help="Local LiteLLM JSON snapshot. Default: live URL.")
    parser.add_argument("--rebuild", action="store_true", help="Delete the DB first.")
    args = parser.parse_args(argv)

    if args.rebuild and args.db.exists():
        args.db.unlink()
        print(f"deleted {args.db}")

    conn = connect(args.db)
    try:
        ensure_events_schema(conn)
        ensure_identity_schema(conn)

        # 1. Copilot
        print(f"== ingesting Copilot CSV {args.copilot_csv}")
        cp_events = cp_ingest(args.copilot_csv, source=f"copilot:{args.copilot_csv.name}")
        new, total = insert_events(conn, cp_events)
        print(f"   {new:,} new rows ({total:,} total)")

        # 2. Claude Code (every JSON in cc-dir, plus ada.json if it's elsewhere)
        cc_files = sorted(args.cc_dir.glob("*.json"))
        # If the legacy data/ada.json is present, pick it up too.
        ada_legacy = Path("data/ada.json")
        if ada_legacy.exists() and ada_legacy not in cc_files:
            cc_files.append(ada_legacy)
        print(f"== ingesting {len(cc_files)} Claude Code JSONs")
        for f in cc_files:
            # actor name = filename stem (synth_alex, ada, ...)
            actor = f.stem
            ev = cc_ingest(f, actor=actor, source=f"claude-code:{f.name}")
            n, _ = insert_events(conn, ev)
            print(f"   {actor:18s}  +{n} rows")

        # 3+4. Practices + users
        n_p = load_practices_csv(conn, args.practices_csv)
        print(f"== loaded {n_p} practices")

        # (actor_id, username) pairs — username is the last ':' segment.
        copilot_pairs = [
            (r[0], r[1]) for r in conn.execute(
                "SELECT DISTINCT actor_id, regexp_extract(actor_id, ':([^:]+)$', 1) AS username "
                "FROM events WHERE vendor='copilot'"
            ).fetchall()
            if r[0] and r[1]
        ]
        cc_pairs = [
            (r[0], r[1]) for r in conn.execute(
                "SELECT DISTINCT actor_id, regexp_extract(actor_id, ':([^:]+)$', 1) AS username "
                "FROM events WHERE vendor='claude-code'"
            ).fetchall()
            if r[0] and r[1]
        ]
        n_u = build_users_csv(copilot_pairs, cc_pairs, out_path=args.users_csv)
        print(f"== built {args.users_csv} ({n_u} rows)")
        load_users_csv(conn, args.users_csv)
        print(f"== loaded {n_u} user rows")

        # 5. Pricing
        print("== refreshing pricing from LiteLLM")
        pb = pricing_refresh(conn, litellm_source=args.litellm_source)
        matched = int(pb["matched_litellm_key"].notna().sum())
        print(f"   {len(pb)} models, {matched} matched, {len(pb)-matched} unmatched")

        # 6. Normalise
        print("== normalising")
        with_val, null_val = normalise(conn)
        print(f"   {with_val:,} rows with normalised cost, {null_val:,} null")

        # Sanity summary
        print("\n=== Per-vendor cost summary ===")
        for r in conn.execute(
            "SELECT vendor, COUNT(*) AS n, ROUND(SUM(native_cost_usd),2) AS native_usd, "
            "ROUND(SUM(normalised_cost_usd),2) AS norm_usd "
            "FROM events GROUP BY vendor ORDER BY 3 DESC"
        ).fetchall():
            print(f"   {r[0]:14s}  rows={r[1]:>7,}  native=${r[2]:>10,.2f}  norm=${r[3]:>10,.2f}")

        print("\n=== Per-practice cost summary ===")
        for r in conn.execute(
            "SELECT practice, COUNT(DISTINCT user_key) AS users, "
            "ROUND(SUM(native_cost_usd),2) AS native_usd "
            "FROM unified_user_costs GROUP BY practice ORDER BY 3 DESC"
        ).fetchall():
            print(f"   {r[0] or '(none)':25s}  users={r[1]:>5,}  ${r[2]:>10,.2f}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
