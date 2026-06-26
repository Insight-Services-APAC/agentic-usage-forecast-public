"""Import GitHub identity (login -> SSO email) mappings from a member CSV export.

GitHub's org member CSV export (People > Export) carries `login` and, for SAML
orgs, `saml_name_id` — the SSO email. This loads those into users.email without
needing an admin:org PAT. The export may come from ANY org the same people
belong to: identity matching is by login, org-agnostic.

Stop the dashboard server before running — DuckDB allows a single writer.

    python -m aeuf.tools.import_identities data/GitHub/export-<org>-<ts>.csv
"""
from __future__ import annotations

import argparse
from pathlib import Path

from aeuf.core.github_identity import sync_identities_from_file
from aeuf.core.identity import ensure_identity_schema
from aeuf.core.store import connect, ensure_events_schema


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import a GitHub org member CSV export into users.email."
    )
    parser.add_argument("csv", type=Path, help="Path to the GitHub member CSV export.")
    parser.add_argument("--db", type=Path, default=Path("data/events.duckdb"))
    args = parser.parse_args(argv)

    conn = connect(args.db)
    try:
        ensure_events_schema(conn)
        ensure_identity_schema(conn)
        result = sync_identities_from_file(conn, path=args.csv)
    finally:
        conn.close()

    if result["status"] != "success":
        print(f"import failed: {result['error']}")
        return 1
    print(f"imported {result['fetched']} identities from {args.csv}")
    print(f"  matched {result['matched_logins']} logins -> {result['updated_rows']} user rows updated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
