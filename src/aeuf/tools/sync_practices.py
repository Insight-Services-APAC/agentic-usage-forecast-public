"""Sync Copilot users' practice field from Microsoft Graph `department`.

For every user with `users.email` set but `users.practice` still NULL, this
calls Graph `/users/{email}?$select=department,...`, maps the department
string to one of the project's practice slugs via the
`data/department_to_practice.csv` mapping (admin-editable), and stamps
`users.practice`. Manual practice assignments are never overwritten.

Auth: client_credentials flow against the AEUF app registration. Needs
`User.Read.All` Application permission with tenant admin consent.

    # preview what would change
    python -m aeuf.tools.sync_practices --dry-run

    # apply
    python -m aeuf.tools.sync_practices
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from aeuf.core.graph_practices import (
    load_department_mapping,
    sync_practices_from_graph,
)
from aeuf.core.identity import ensure_identity_schema
from aeuf.core.store import connect, ensure_events_schema


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync users.practice from Microsoft Graph department field."
    )
    parser.add_argument("--db", type=Path, default=Path("data/events.duckdb"))
    parser.add_argument(
        "--mapping-csv",
        type=Path,
        default=Path("data/department_to_practice.csv"),
        help="CSV mapping Entra department string → practice slug. Two columns: "
        "department,practice_slug. Default: data/department_to_practice.csv.",
    )
    parser.add_argument(
        "--client-id",
        default=os.environ.get("AEUF_ENTRA_CLIENT_ID"),
        help="App reg client ID (default: env AEUF_ENTRA_CLIENT_ID).",
    )
    parser.add_argument(
        "--tenant",
        default=os.environ.get("AEUF_ENTRA_TENANT_ID"),
        help="Entra tenant ID (default: env AEUF_ENTRA_TENANT_ID).",
    )
    parser.add_argument(
        "--client-secret-file",
        help="Path to a file containing the app-reg client secret. PREFERRED over "
        "passing the secret on the command line — a value flag leaks via the process "
        "list (`ps`), shell history, and CI logs (secret_sprawl:0006). Defaults to "
        "the env var AEUF_ENTRA_CLIENT_SECRET.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch + map but skip the UPDATE. No identity_sync_log row written.",
    )
    args = parser.parse_args(argv)

    # Resolve the secret from env (default) or a file — never from an argv value.
    args.client_secret = os.environ.get("AEUF_ENTRA_CLIENT_SECRET")
    if args.client_secret_file:
        args.client_secret = Path(args.client_secret_file).read_text(encoding="utf-8").strip()

    missing = [
        name
        for name, val in [
            ("--client-id / AEUF_ENTRA_CLIENT_ID", args.client_id),
            ("--tenant / AEUF_ENTRA_TENANT_ID", args.tenant),
            ("--client-secret-file / AEUF_ENTRA_CLIENT_SECRET", args.client_secret),
        ]
        if not val
    ]
    if missing:
        print(f"missing credential(s): {', '.join(missing)}")
        return 2

    mapping = load_department_mapping(args.mapping_csv)
    if not mapping:
        print(
            f"warning: department mapping at {args.mapping_csv} is empty or absent. "
            f"Every fetched user will be reported as unmapped — useful for discovery, "
            f"useless for applying. Continuing anyway."
        )

    conn = connect(args.db)
    try:
        ensure_events_schema(conn)
        ensure_identity_schema(conn)
        result = sync_practices_from_graph(
            conn,
            tenant_id=args.tenant,
            client_id=args.client_id,
            client_secret=args.client_secret,
            mapping=mapping,
            apply=not args.dry_run,
        )
    finally:
        conn.close()

    if result["status"] != "success":
        print(f"sync failed: {result['error']}")
        return 1

    prefix = "[dry-run] " if result.get("dry_run") else ""
    print(f"{prefix}sync_id: {result['sync_id']}")
    print(f"{prefix}fetched {result['fetched']} user profiles from Graph")
    print(
        f"{prefix}  would match {result['matched_users']} users -> "
        f"would update {result['matched_users']} rows of {result['fetched']} fetched"
        if result.get("dry_run")
        else f"  matched {result['matched_users']} users -> "
        f"{result['updated_rows']} rows updated"
    )

    unmapped = result.get("unmapped", [])
    if unmapped:
        print(
            f"  {len(unmapped)} users had a department that didn't match any "
            f"entry in {args.mapping_csv}:"
        )
        for entry in unmapped[:10]:
            dept = entry.get("department") or "(no department set in Entra)"
            print(f"    {entry['email']}  →  department: {dept!r}")
        if len(unmapped) > 10:
            print(f"    ... ({len(unmapped) - 10} more)")
        print(
            f"  Add the missing department strings to {args.mapping_csv} and "
            f"re-run; no redeploy needed."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
