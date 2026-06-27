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

## Data-visibility model

The app authorizes **per-individual** data (named employees' cost/usage) by role.
Org-wide **aggregates** (totals, billing, forecast, per-business-unit rollups) are
visible to every authenticated role; only the named-individual arrays are scoped:

| Role (`aeuf.*`) | Aggregates | Named individuals |
|---|---|---|
| `admin` | all | everyone (+ ingest / sync / admin) |
| `bu_owner` (manager) | all | only their mapped business unit |
| `viewer` | all | only themselves |
| unauthenticated | — | nothing (HTTP 401) |

Out-of-scope individual rows are **redacted** (name → `(hidden)`, key → `anon:…`,
email/behavioural detail dropped) — aggregates stay correct. `bu_owner` → business
unit mapping lives in the admin UI (`bu_role_mapping`); an unmapped `bu_owner`
defaults to self-only (fail-closed).

> **Privacy / employee-monitoring (read before connecting real data).** When wired
> to a real GitHub org / Entra tenant this tool aggregates *named per-individual
> AI-tool usage*. Deployers are responsible for establishing a lawful basis,
> purpose limitation, retention, employee transparency, and (likely) a DPIA before
> connecting live identity/billing data. The bundled data is synthetic.

## Hardening checklist for production

The Bicep ships **secure-by-default** (`enableAuth=true`, `useManagedIdentity=true`,
`useKeyVault=true`). Before exposing a deployment, confirm:

- **Easy Auth is in front and the container is not directly reachable.** The app
  trusts the `X-MS-CLIENT-PRINCIPAL` header (Easy Auth strips client copies at the
  edge); there is no app-side signature check, so direct ingress would allow header
  forgery. Keep `enableAuth=true` and never expose the container bypassing Easy Auth.
- **GitHub PAT = least privilege + expiring.** Prefer enterprise scope
  (`read:enterprise`, read-only) + `manage_billing:enterprise`. Avoid `admin:org`
  unless you must use org-scope SAML sync (GitHub requires it for that read); if so,
  use a fine-grained, single-org, expiring token. Rotate regularly. Store in Key Vault.
- **Allow-list privileged sync targets.** Set `AEUF_GITHUB_ALLOWED_SLUGS` (or rely on
  `AEUF_GITHUB_ENTERPRISE_SLUG`) so the server credential can only be aimed at orgs
  you intend (`/api/admin/sync/*` rejects others with 403).
- **Entra app for the Graph sync** uses `User.Read.All` (tenant-wide directory read);
  isolate it on its own app registration and rotate its secret.
- **Upload caps** are env-tunable: `AEUF_MAX_CCUSAGE_MB` (50, self-service) /
  `AEUF_MAX_UPLOAD_MB` (2048, admin CSV). Size the Container App memory accordingly.
- **CSP** allows the Google Fonts CDN (`fonts.googleapis.com`/`gstatic.com`) and the
  Plotly CDN (SRI-pinned). For zero external calls, self-host those assets and tighten
  the CSP.

## Known residuals (accepted, deployer-owned)

- The **Azure Files mount** uses the storage account key (a platform requirement for
  SMB file mounts in Container Apps); it is a deploy-time `listKeys()`, not an app
  secret. The app/job secrets and ACR admin user are off in managed-identity mode.
- **Bootstrap/helper images** (`containerapps-helloworld`, `azure-cli`) are not
  digest-pinned (they are not on the request-serving path); the application image IS
  built from a digest-pinned base.

## Disclosure

This is a community-maintained open-source project; there is no paid bug
bounty. Researchers operating in good faith and adhering to this policy will be
credited in the advisory. Please give maintainers a reasonable window to
remediate before disclosing findings publicly.
