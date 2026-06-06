"""Nightly Copilot billing-API sync — entrypoint for the scheduled Container Apps Job.

    python -m aeuf.tools.sync_copilot_billing --enterprise acme-enterprise --day yesterday

Fetches one day of per-user AI-credit usage from the GitHub enterprise billing API,
upserts it into the canonical events store, and runs pricing + normalise. Token is read
from an env var (Key-Vault-backed in prod).

This CLI opens the DuckDB store DIRECTLY. It is for local runs, backfill, or an
app-stopped maintenance window only — do NOT run it against the prod /data share while
the app is live (DuckDB is single-writer and advisory locks are unreliable over SMB).
The production nightly path is the cron → app HTTP endpoint, where the app is the sole
writer. `--sync-licence-count` is opt-in because it rewrites licenses.yaml (drops comments).
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, timedelta

from aeuf.core.github_billing import ingest_copilot_billing_day, sync_copilot_licence_count
from aeuf.core.store import connect

log = logging.getLogger("aeuf.sync_copilot_billing")


def _resolve_day(value: str, *, today: date | None = None) -> date:
    today = today or date.today()
    if value in (None, "", "yesterday"):
        return today - timedelta(days=1)
    if value == "today":
        return today
    return date.fromisoformat(value)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sync Copilot billing from the GitHub API.")
    ap.add_argument("--enterprise", default=os.environ.get("AEUF_GITHUB_ENTERPRISE_SLUG"),
                    help="Enterprise slug (or AEUF_GITHUB_ENTERPRISE_SLUG).")
    ap.add_argument("--day", default="yesterday", help="'yesterday' (default), 'today', or YYYY-MM-DD.")
    ap.add_argument("--token-env", default="AEUF_GITHUB_ADMIN_TOKEN",
                    help="Env var holding the classic manage_billing:enterprise PAT.")
    ap.add_argument("--db", default=os.environ.get("AEUF_DB", "data/events.duckdb"))
    ap.add_argument("--sync-licence-count", action="store_true",
                    help="Also set licence_count from the seat count (rewrites licenses.yaml, drops comments).")
    ap.add_argument("--skip-normalise", action="store_true", help="Skip pricing refresh + normalise.")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if not args.enterprise:
        print("error: --enterprise or AEUF_GITHUB_ENTERPRISE_SLUG is required", file=sys.stderr)
        return 2
    token = os.environ.get(args.token_env)
    if not token:
        print(f"error: token env var {args.token_env!r} is not set", file=sys.stderr)
        return 2

    day = _resolve_day(args.day)
    conn = connect(args.db)
    try:
        res = ingest_copilot_billing_day(conn, token, enterprise=args.enterprise, day=day)
        print(f"ingest: {res}")
        if args.sync_licence_count:
            print(f"licence_count: {sync_copilot_licence_count(conn, token, enterprise=args.enterprise)}")
        if res.get("status") in ("success", "partial") and res.get("new_rows", 0) > 0 and not args.skip_normalise:
            try:
                from aeuf.core.normalise import normalise
                from aeuf.core.pricing import refresh as pricing_refresh
                pb = pricing_refresh(conn)
                normalise(conn)
                print(f"normalised; pricebook rows: {len(pb)}")
            except Exception as e:  # noqa: BLE001 — ingest already committed; don't fail the job
                print(f"pricing/normalise warning: {e}", file=sys.stderr)
    finally:
        conn.close()
    return 0 if res.get("status") in ("success", "partial") else 1


if __name__ == "__main__":
    raise SystemExit(main())
