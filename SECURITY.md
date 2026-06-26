# Security policy

## Reporting a vulnerability

Please report security vulnerabilities **privately** — do not open a public
GitHub issue.

- **Preferred:** GitHub Security Advisories. Go to the repository's **Security**
  tab and choose **"Report a vulnerability"**. This opens a private advisory
  visible only to you and the maintainers.
- **Email:** as an alternative, contact security@example.com (replace with the
  maintainer's address for your fork/deployment).

Please include:

- A description of the issue and its impact
- Repro steps or proof-of-concept
- The commit SHA / deployed revision you observed it against
- Whether the vulnerability has been disclosed elsewhere

We aim to acknowledge reports within a few business days and to keep you updated
as we triage and remediate.

## Scope

In-scope:

- The AEUF FastAPI application (`design_app/`)
- The ingest adapters (`src/aeuf/adapters/`)
- The deployment pipeline (`infra/`, `.github/workflows/`)

Out of scope (report to the upstream maintainer):

- Vulnerabilities in Python or Node dependencies — open a Dependabot alert or
  upgrade in a PR.
- GitHub Copilot / Anthropic platform issues — escalate via vendor support.

## What's protected

- **Authentication at the edge** — when deployed to Azure, the app runs behind
  Entra ID Easy Auth, so every request requires an authenticated session.
- **Role tiers** — `aeuf.admin`, `aeuf.bu_owner`, `aeuf.viewer` — enforced via
  the auth middleware (`design_app/auth.py`).
- **Bootstrap-admin allow-list** — emails in `AEUF_FORCE_ADMINS` are promoted
  to admin regardless of directory role assignment (avoids the
  "I can't get into my own app" trap). Empty by default.
- **Local-dev auth bypass is fail-safe** — `AEUF_AUTH_BYPASS` only engages
  alongside `AEUF_LOCAL_DEV` and refuses to activate in a deployed environment.
- **Secrets stay out of source** — client secrets, registry credentials,
  storage keys, and API tokens are supplied via environment/secret stores,
  never committed.
- **No customer data in source.** Real Copilot CSVs and ccusage JSONs are
  `.gitignored`. The repo ships only synthetic samples.

## Disclosure

This is a community-maintained open-source project; there is no paid bug
bounty. Researchers operating in good faith and adhering to this policy will be
credited in the advisory. Please give maintainers a reasonable window to
remediate before disclosing findings publicly.
