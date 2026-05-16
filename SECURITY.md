# Security policy

## Reporting a vulnerability

Use the internal security channel — **do not open a public GitHub issue**.

- **Slack:** `#security` (your organisation workspace)
- **Email:** security@example.com (preferred for anything that includes attachments or PII)

Please include:

- A description of the issue and its impact
- Repro steps or proof-of-concept
- The commit SHA / deployed revision you observed it against
- Whether the vulnerability has been disclosed elsewhere

We aim to acknowledge reports within one business day and to triage within
three. Critical issues affecting the production deployment will be patched
on a hot-fix branch and rolled out via the standard `infra/deploy.sh phase2`.

## Scope

In-scope:

- The AEUF FastAPI application (`design_app/`)
- The ingest adapters (`src/aeuf/adapters/`)
- The Bicep + GitHub Actions deployment pipeline (`infra/`, `.github/workflows/`)
- The Container Apps / Azure Files / ACR configuration

Out of scope (report to the upstream maintainer):

- Vulnerabilities in Python or Node dependencies — open a Dependabot issue or upgrade in a PR
- GitHub Copilot / Anthropic platform issues — escalate via vendor support

## What's protected

- **Easy Auth** at the edge (Entra ID) — every request requires an authenticated session.
- **Three role tiers** — `aeuf.admin`, `aeuf.bu_owner`, `aeuf.viewer` — enforced via the auth middleware (`design_app/auth.py`).
- **Force-admin allow-list** — emails in `AEUF_FORCE_ADMINS` are promoted to admin regardless of Entra role assignment (avoids the "I can't get into my own app" trap).
- **Secrets** — Entra client secret, ACR admin password, storage key, GitHub admin token — all live in Container App secrets, never in env-var values, never in source.
- **No customer data in source.** Real Copilot CSVs and ccusage JSONs are `.gitignored`. The repo ships only synthetic samples.

## Known-and-accepted caveats

- The DuckDB file at `/data/events.duckdb` is single-writer; backup is via the nightly Container Apps Job to a blob container with 14-day retention.
- The GitHub Actions workflow uses OIDC federation against the `aeuf-gh-deploy` service principal — no long-lived secrets in the repo.
- Audit log: identity-sync runs are recorded in the `identity_sync_log` table; standard FastAPI access logs go to Application Insights with 30-day retention.

## Disclosure

We do not run a public bug bounty. Researchers operating in good faith and
adhering to this policy will be acknowledged internally; please don't
publicly disclose findings before we've had a chance to remediate.
