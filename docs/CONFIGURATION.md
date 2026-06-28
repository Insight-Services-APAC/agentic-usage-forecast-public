# Configuration reference

This is the single reference for how AEUF (Agentic Engineering Usage & Forecast)
is configured: every environment variable the application and its deploy tooling
read, and every on-disk config file it seeds from.

Two parts:

- [Environment variables](#environment-variables) — runtime + deploy-time settings.
- [Configuration files](#configuration-files) — the seed YAML/CSV files under `data/`.

For deployment steps that set these, see [`DEPLOY-AZURE.md`](DEPLOY-AZURE.md),
[`../infra/README.md`](../infra/README.md) and
[`../infra/entra-setup.md`](../infra/entra-setup.md).

---

## Environment variables

All variables are read from the process environment. Booleans are matched
case-insensitively against the literal noted in each row (e.g. `AEUF_NIGHTLY_SYNC_ENABLED`
must be the string `true`; anything else is off). Unless stated otherwise, an
unset variable falls back to the listed default.

### Application runtime

| Name | Controls | Default | Required? |
|---|---|---|---|
| `AEUF_DB` | Path to the DuckDB database file the app reads/writes. | `data/events.duckdb` | Optional |
| `AEUF_LICENSES_PATH` | Path to the billing/licence config YAML (see [`licenses.yaml`](#datalicensesyaml)). | `/data/licenses.yaml` if a `/data` directory exists (the Azure Files mount), else `data/licenses.yaml` | Optional |
| `AEUF_LOG_LEVEL` | Log level for the `aeuf` loggers (`DEBUG`/`INFO`/`WARNING`/…). Invalid values fall back to `INFO`. | `INFO` | Optional |
| `AEUF_GRAPH_MAX_MANAGER_HOPS` | Max manager-chain hops to walk when deriving a practice from the Entra/Graph org tree. | `5` | Optional |

### Upload size limits

These cap inbound upload sizes. Values `<1` clamp to 1 MiB; a non-integer value
falls back to the listed default.

| Name | Controls | Default | Required? |
|---|---|---|---|
| `AEUF_MAX_UPLOAD_MB` | Cap (MiB) for admin-only enterprise/member CSV uploads (streamed to disk, 413 over cap). | `2048` | Optional |
| `AEUF_MAX_CCUSAGE_MB` | Per-file cap (MiB) for self-service ccusage JSON uploads (any authenticated user). | `50` | Optional |
| `AEUF_MAX_CCUSAGE_TOTAL_MB` | Combined cap (MiB) across all files in one ccusage multi-file request (also capped at 200 files). | `200` | Optional |

### Authentication & authorisation

| Name | Controls | Default | Required? |
|---|---|---|---|
| `AEUF_FORCE_ADMINS` | Comma-separated allow-list of emails always promoted to `aeuf.admin`, regardless of Entra role assignment. This is the bootstrap admin. | empty (no baked-in admin) | Optional, but set at least one before first sign-in or nobody can reach the admin UI |
| `AEUF_AUTH_BYPASS` | Set to `1` to bypass SSO and treat every request as admin. **Local development only.** Refuses to engage unless `AEUF_LOCAL_DEV=1` is also set, and refuses outright in a deployed environment (Container Apps / App Service detected via `CONTAINER_APP_NAME` / `WEBSITE_SITE_NAME`). | unset (auth enforced) | Optional — never set in production |
| `AEUF_LOCAL_DEV` | Required companion to `AEUF_AUTH_BYPASS`. Both `AEUF_AUTH_BYPASS=1` **and** `AEUF_LOCAL_DEV=1` must be set for the bypass to engage, and only on a non-deployed host. | unset | Optional — never set in production |

> **Auth bypass needs both flags and is local-only.** `./scripts/run-local.sh`
> sets `AEUF_AUTH_BYPASS=1 AEUF_LOCAL_DEV=1` for you. The double-positive is a
> deliberate guard: a single stray `AEUF_AUTH_BYPASS` copied into a deployed env
> cannot disable auth, and the app logs an error and refuses if it sees the flags
> in a Container Apps / App Service environment.

### Entra (Microsoft Entra ID / Azure AD) SSO

These back the SSO sign-in and the Graph-based identity sync. In a deployed
Container App they are injected by Bicep; locally they are read directly from
the environment (or passed as CLI flags to `aeuf.tools.sync_practices`).

| Name | Controls | Default | Required? |
|---|---|---|---|
| `AEUF_ENTRA_CLIENT_ID` | Entra App Registration application (client) ID. | none | Required for SSO / Graph identity sync (and for `deploy.sh phase2`) |
| `AEUF_ENTRA_TENANT_ID` | Entra directory (tenant) ID. | falls back to the current `az login` tenant at deploy time | Required for SSO; deploy tooling will derive it if unset |
| `AEUF_ENTRA_CLIENT_SECRET` | Client secret value for the App Registration. Treat as a secret. | none | Required for SSO / Graph identity sync (and for `deploy.sh phase2`) |

### GitHub Copilot billing API

Enable the live Copilot AI-credit usage sync (an alternative to uploading the
CSV export). The PAT must be a classic enterprise token with
`manage_billing:enterprise`. Prefer the narrowest scope: `read:org`/`read:enterprise`
for identity sync, `manage_billing:enterprise` for the Copilot billing API. Avoid
`admin:org`.

| Name | Controls | Default | Required? |
|---|---|---|---|
| `AEUF_GITHUB_ENTERPRISE_SLUG` | GitHub enterprise slug to query (e.g. `your-enterprise`). | none | Required to use the Copilot billing API / nightly sync |
| `AEUF_GITHUB_ADMIN_TOKEN` | Classic enterprise PAT for the billing API. Stored as a Container App secret (or in Key Vault — see `AEUF_USE_KEY_VAULT`). Prefer the narrowest scope: `read:org`/`read:enterprise` for identity sync, `manage_billing:enterprise` for the Copilot billing API. Avoid `admin:org`. | none | Required to use the Copilot billing API / nightly sync |
| `AEUF_GITHUB_ALLOWED_SLUGS` | Comma-separated allow-list of orgs/enterprises the server's own privileged PAT may target (confused-deputy guard, CWE-441). A sync request supplying its OWN token may target anything that token authorizes; a request that falls back to `AEUF_GITHUB_ADMIN_TOKEN` is rejected (403) unless the target is in this list. The configured `AEUF_GITHUB_ENTERPRISE_SLUG` is always implicitly allowed. | empty (only the configured enterprise slug allowed) | Optional |

### Nightly Copilot billing sync

The app schedules itself (always-on, single replica, sole DuckDB writer), so
there is no external cron or shared secret. These two switches gate it.

| Name | Controls | Default | Required? |
|---|---|---|---|
| `AEUF_NIGHTLY_SYNC_ENABLED` | Turns the in-process nightly Copilot billing sync on. Must be the literal `true` (case-insensitive). Requires `AEUF_GITHUB_ENTERPRISE_SLUG` + `AEUF_GITHUB_ADMIN_TOKEN`. | off | Optional |
| `AEUF_NIGHTLY_SYNC_HOUR_UTC` | UTC hour-of-day (0–23) to run the sync. Non-integer values fall back to `17`. Taken `% 24`. | `17` (≈03:00 AEST, off-hours) | Optional |

### Seed-source overrides (one-time)

These point the one-time CSV seeders at alternate files. Each table seeds only
when empty, so after the first deploy these can be removed. See
[Configuration files](#configuration-files) for the schemas.

| Name | Controls | Default | Required? |
|---|---|---|---|
| `AEUF_PRACTICES_SEED_CSV` | Source CSV for the business-unit / practice catalogue. | `data/practices.csv` | Optional |
| `AEUF_DEPT_PRACTICE_SEED_CSV` | Source CSV for the Entra department → practice mapping. | `data/department_to_practice.csv` | Optional |
| `AEUF_BU_ROLE_MAPPING_SEED_CSV` | Source CSV for the email → practice mapping that scopes `bu_owner` RBAC. | `data/bu_role_mapping.csv` | Optional |

### Azure deploy-time (read by `infra/deploy.sh` and Bicep)

These are consumed by the deploy tooling, not the running app. See
[`DEPLOY-AZURE.md`](DEPLOY-AZURE.md).

| Name | Controls | Default | Required? |
|---|---|---|---|
| `AZURE_RESOURCE_GROUP` | Target resource group for the deploy. | `rg-aeuf` (`deploy.sh` + GitHub Actions) | Optional |
| `AZURE_LOCATION` | Azure region for the resource group. | `australiaeast` *(change to your region)* | Optional |
| `PROJECT_NAME` | Resource name prefix; the Container App is `${PROJECT_NAME}-app` (e.g. `aeuf-app`). | `aeuf` | Optional |
| `AEUF_ENV` | Environment suffix baked into globally-unique storage / ACR names (`aeuf<envName><hash>`). One of `prod` / `dev` / `staging` / `test` / `sbx` (Bicep `@allowed`-gated). | `prod` | Optional |
| `AEUF_USE_MANAGED_IDENTITY` | `true` switches the Container App + backup job to managed identity for ACR pulls and Storage writes (needs Owner / User Access Administrator on the RG to create role assignments). `false` uses ACR admin user + storage key (works with plain Contributor). Deploy-time only. SECURE DEFAULT. Managed-identity mode REQUIRES the deployer to have Owner / User Access Administrator on the RG (to create AcrPull/Storage role assignments). Set `=false` for plain-Contributor key-based mode (ACR admin user + storage key). | `true` | Optional |
| `AEUF_USE_KEY_VAULT` | When `true`, the GitHub admin token is stored in Key Vault and read via a live reference (system identity → Key Vault Secrets User) instead of an inline Container App secret. Read by `infra/main.bicepparam`. | `true` (both the Bicep param and the `main.bicepparam` env-read default to `true`) | Optional |
| `AEUF_ENABLE_AUTH` | Easy Auth (Entra, fail-closed) on the Container App. Secure default `true`. `false` only for a deliberate, never-public bootstrap; `deploy.sh`'s phased bootstrap sets it explicitly per phase. Read by `infra/main.bicepparam`. | `true` | Optional |

> **Tip:** `./infra/deploy.sh preflight` inspects your RBAC on the target RG and
> recommends whether to set `AEUF_USE_MANAGED_IDENTITY=true` (Owner / UAA) or keep
> it `false` (plain Contributor).

> **GitHub Actions OIDC** uses repo *Secrets* `AZURE_CLIENT_ID`,
> `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` and a repo *Variable*
> `AZURE_RESOURCE_GROUP` (and optionally `AEUF_CONTAINER_APP_NAME`). These are
> GitHub Actions configuration, not process env vars on the running app — see
> [`DEPLOY-AZURE.md`](DEPLOY-AZURE.md).

---

## Configuration files

All seed files live under `data/`. The two CSV mapping tables and the practices
catalogue are **seed-once**: they populate a DuckDB table only when that table is
empty, after which the in-app **Admin** UI owns them and re-deploys never
overwrite admin edits. `licenses.yaml` is admin-editable through the **Admin →
Licences** UI (which writes to `AEUF_LICENSES_PATH`). `model_capabilities.yaml`
is a static catalogue read directly from disk.

| File | Purpose | Schema | When read |
|---|---|---|---|
| [`data/licenses.yaml`](#datalicensesyaml) | Billing model: seat counts, monthly fees, AI-credit pool tiers, per-period overrides. Drives the "Current" vs "Usage-based" billing views. | YAML (see below) | Read live on every billing computation from `AEUF_LICENSES_PATH`. Admin-editable via **Admin → Licences**; on a fresh `/data` mount the image-baked copy is seeded once, then the mount copy is authoritative. |
| [`data/practices.csv`](#datapracticescsv) | Business-unit (practice) taxonomy — the canonical list of BUs every dropdown and attribution uses. | `name,display_name,colour,owner_name` | Seed-once into the `practices` table when empty (`AEUF_PRACTICES_SEED_CSV`). Admin-editable thereafter. |
| [`data/department_to_practice.csv`](#datadepartment_to_practicecsv) | Maps an Entra/Graph department string → a practice slug, so identity sync can auto-attribute users to a BU. | `department,practice_slug` | Seed-once into `department_to_practice` when empty (`AEUF_DEPT_PRACTICE_SEED_CSV`). Admin-editable via **Admin → Department mapping**. |
| [`data/bu_role_mapping.csv`](#databu_role_mappingcsv) | Maps an email → practice slug to scope the `aeuf.bu_owner` RBAC role (which BU a BU-owner may see). | `email,practice` | Seed-once into `bu_role_mapping` when empty (`AEUF_BU_ROLE_MAPPING_SEED_CSV`). Admin-editable via **Admin → Users**. |
| [`data/model_capabilities.yaml`](#datamodel_capabilitiesyaml) | Model capability + benchmark catalogue (SWE-bench scores, operational tier, Copilot per-model multipliers, model-name aliases). Powers capability-aware recommendation advice. | YAML keyed by model with `aliases`, `tier`, benchmark scores + `sources`. | Read directly from `data/model_capabilities.yaml` by `aeuf.core.capabilities`. Static — edit the file (no admin UI). If missing, recommendations fall back to generic advice. |

Source modules to verify against: `src/aeuf/core/billing.py`,
`src/aeuf/core/identity.py`, `src/aeuf/core/department_to_practice.py`,
`src/aeuf/core/bu_role_mapping.py`, `src/aeuf/core/capabilities.py`.

### `data/licenses.yaml`

Per-vendor billing configuration. Edit seat counts and negotiated rates to match
your org; auto-detect fallbacks fill in unset values.

```yaml
billing_transition_date: "2026-06-01"   # subscription → usage-based cutover

vendors:
  copilot:
    plan_label: "GitHub Copilot Enterprise"
    monthly_fee_per_seat_usd: 39.00
    licence_count: 100                  # or null to auto-detect from active seats
    usage_model:
      cost_per_aic_overage_usd: 0.01    # 1 AI credit = $0.01
      pool_per_seat:                    # pooled allowance, credits per seat
        promo_through_2026_09_01: 7000
        standard_after_2026_09_01: 3900
      consumed_aics_override: null      # paste GitHub's official "consumed AICs" to match the invoice exactly
    periods: {}                         # optional YYYY-MM overrides for the above
    notes: >
      ...
  claude-code:
    plan_label: "Claude Enterprise"
    monthly_fee_per_seat_usd: 0.00      # $0/seat — all-credit usage-based billing
    licence_count: null                 # auto-detect from active actors
    usage_model:
      cost_per_aic_overage_usd: 0.01
      pool_per_seat:
        promo_through_2026_09_01: 0     # no allotment — every credit is billable
        standard_after_2026_09_01: 0
```

Key points (verify in `src/aeuf/core/billing.py`):

- The pool allowance is **org-pooled**: `total_org_pool = licence_count × pool_per_seat`.
  A single heavy user triggers nothing until the whole org pool empties.
- `pool_per_seat` values are credits-per-seat (e.g. `7000` = $70/user at $0.01/credit).
- The pool tier steps down at `2026-09-01`; periods straddling the transition or
  the tier change are day-prorated.
- `aic_quantity` from GitHub is consumed directly as the credit count — per-model
  multipliers are already baked in upstream; do not re-apply them.

### `data/practices.csv`

The business-unit (practice) taxonomy.

```csv
name,display_name,colour,owner_name
engineering,Engineering,#582873,
product,Product,#d40e8c,
data-and-ai,Data & AI,#5990f0,
```

- `name` — the slug used everywhere (attribution, BU mappings, dropdowns).
- `display_name` — human label.
- `colour` — hex colour for charts.
- `owner_name` — optional display name of the BU owner.

### `data/department_to_practice.csv`

Maps Entra/Graph department strings to a practice slug for auto-attribution
during identity sync. Multiple department strings can map to the same slug.

```csv
department,practice_slug
Engineering,engineering
Software Engineering,engineering
Data & AI,data-and-ai
```

### `data/bu_role_mapping.csv`

Maps an email to the practice slug a `aeuf.bu_owner` is allowed to see. A BU
owner with no mapping is default-denied (sees nothing) — this is intentional.

```csv
email,practice
bu-owner@example.com,data-and-ai
```

### `data/model_capabilities.yaml`

Static catalogue covering what the LiteLLM pricebook does not: SWE-bench
resolved-rates, operational tier (`frontier` / `workhorse` / `lightweight` /
`router` / `specialised`), pre-June-2026 Copilot per-model multipliers, and the
`aliases` list that lets vendor-native model strings (Copilot pretty names,
Claude Code API slugs, `Auto: X` routed events) all resolve to one entry. Every
entry must cite at least one source URL. Read by `aeuf.core.capabilities`; there
is no admin UI — edit the file directly and run `tests/test_capabilities.py`.
