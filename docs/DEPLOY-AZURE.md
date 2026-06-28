# Deploy AEUF to Azure

This guide walks a fresh Azure subscription through a first deploy of AEUF
(Agentic Engineering Usage & Forecast) for your GitHub Copilot organisation. The
target is **Azure Container Apps** with **Microsoft Entra ID** SSO ("Easy Auth").

You deploy in **two phases** because Entra needs the app's public hostname (FQDN)
to register a redirect URI, and Container Apps only mints that FQDN after the
first deploy. Phase 1 stands up the infrastructure (no auth); you then register
the redirect URI and build the real image; phase 2 enables auth.

This document is the end-to-end walkthrough. It deliberately does **not**
duplicate the two reference docs it links — read them where pointed:

- [`../infra/README.md`](../infra/README.md) — RBAC modes, CI/CD details, day-2 ops (logs, backups, secret rotation).
- [`../infra/entra-setup.md`](../infra/entra-setup.md) — the exact Entra App Registration clicks (app roles, client secret, redirect URI).
- [`CONFIGURATION.md`](CONFIGURATION.md) — every environment variable and config file.

---

## Prerequisites

- **Azure CLI** 2.55+ (`az --version`) and the **Bicep CLI** 0.21+ (`az bicep version`; `az bicep upgrade` to update). `deploy.sh` installs the `containerapp` az extension for you.
- An **Azure subscription** where you hold **Owner** (recommended) or **Contributor** on the target resource group. Owner is needed only for the managed-identity mode (it creates role assignments); Contributor is enough for the default key-based mode. Run `./infra/deploy.sh preflight` to have it inspect your roles and recommend a mode.
- An **Entra (Azure AD) tenant** where you can create an App Registration and assign app roles (Global Admin or Application Admin). The deployer's tenant/subscription/client IDs are yours — supply them as `<your-tenant-id>`, `<your-subscription-id>`, `<your-client-id>`; never hardcode them.
- `git` and a clone of this repo (the build step uploads the build context to ACR Tasks server-side; no local Docker required).

Region note: the examples use `australiaeast` *(change to your region)*. Resource
group `rg-aeuf`, Container App `aeuf-app`.

---

## Step 1 — Create the Entra App Registration

Follow [`../infra/entra-setup.md`](../infra/entra-setup.md) sections 1–4 **before**
deploying. That gives you:

- The **Application (client) ID** → `AEUF_ENTRA_CLIENT_ID`
- The **Directory (tenant) ID** → `AEUF_ENTRA_TENANT_ID`
- A **client secret value** → `AEUF_ENTRA_CLIENT_SECRET`
- The three app roles: `aeuf.admin`, `aeuf.bu_owner`, `aeuf.viewer`

You will register the **redirect URI** later (Step 4) — you need the FQDN from
phase 1 first.

---

## Step 2 — Set environment variables

Export the deploy-time configuration. At minimum:

```bash
# Where to deploy
export AZURE_RESOURCE_GROUP=rg-aeuf
export AZURE_LOCATION=australiaeast          # change to your region

# Entra SSO (from Step 1)
export AEUF_ENTRA_CLIENT_ID=<your-client-id>
export AEUF_ENTRA_TENANT_ID=<your-tenant-id>
export AEUF_ENTRA_CLIENT_SECRET=<your-client-secret>

# Bootstrap admin — set BEFORE phase2 or nobody can reach the admin UI.
# Comma-separated; these emails are force-promoted to admin regardless of role.
export AEUF_FORCE_ADMINS=admin@your-org.com
```

Optional — enable the live GitHub Copilot AI-credit billing API (otherwise you
upload the CSV export in the UI):

```bash
export AEUF_GITHUB_ENTERPRISE_SLUG=your-enterprise
export AEUF_GITHUB_ADMIN_TOKEN=<classic enterprise PAT with manage_billing:enterprise>
```

> **⚠️ `deploy.sh phase2` does NOT pass these billing-API params.** Phase 2
> passes its parameters inline and **omits** `githubEnterpriseSlug` and
> `nightlySyncEnabled`, so re-running `phase2` reverts them to the Bicep defaults
> (slug → empty, nightly → `false`) — silently disabling the live Copilot billing
> API and the nightly sync, even if you exported the env vars above. Until
> `deploy.sh` is fixed, either:
> - **(a)** configure the billing token/slug in the **Admin UI** after deploy
>   (it persists in the DB, not via Bicep), or
> - **(b)** deploy via
>   `az deployment group create … --parameters infra/main.bicepparam` instead of
>   `deploy.sh phase2` — the `.bicepparam` reads `AEUF_GITHUB_ENTERPRISE_SLUG` /
>   `AEUF_NIGHTLY_SYNC_ENABLED` from your environment, so the values stick.

Optional — RBAC mode (run `preflight` first to pick one):

```bash
# true  → managed identity for ACR pull + Storage (needs Owner / User Access Admin)  [default]
# false → ACR admin user + storage key (Contributor opt-out — works with plain Contributor)
export AEUF_USE_MANAGED_IDENTITY=true
```

> The secure default is `AEUF_USE_MANAGED_IDENTITY=true` (managed identity; needs
> Owner / User Access Administrator on the RG). If you only have plain Contributor,
> opt out with `AEUF_USE_MANAGED_IDENTITY=false`.

See [`CONFIGURATION.md`](CONFIGURATION.md) for the full variable list and defaults.

---

## Step 3 — Phase 1: infrastructure (no auth)

```bash
cd infra
./deploy.sh preflight   # optional: inspect RBAC, recommend MI vs key mode
./deploy.sh phase1
```

`phase1` validates the Bicep template, ensures the resource group exists, and
deploys with `enableAuth=false` and a bootstrap "hello world" image. It prints
the values you need next:

```
App FQDN:     https://aeuf-app.<region-hash>.azurecontainerapps.io/
Redirect URI: https://aeuf-app.<region-hash>.azurecontainerapps.io/.auth/login/aad/callback
ACR name:     aeuf<env><hash>
```

The `<env>` in the ACR/storage names is `AEUF_ENV` (default `prod`). **Note:**
local `./deploy.sh build` only finds a `prod`-suffixed ACR — for a non-prod
`AEUF_ENV`, build via the GitHub workflow or `az acr build` directly. Changing
`envName` also creates a brand-new, **separate** set of storage/ACR resources
(it does not rename the existing ones).

---

## Step 4 — Register the Entra redirect URI

Using the **Redirect URI** printed by phase 1, complete
[`../infra/entra-setup.md`](../infra/entra-setup.md) section 5: in the App
Registration → **Authentication** → **+ Add a platform → Web**, add the redirect
URI and tick **ID tokens** + **Access tokens**, then save.

While you are there, assign yourself (and/or others) one of the app roles in
**Enterprise applications → AEUF Cost Forecaster → Users and groups**
(section 6). Your `AEUF_FORCE_ADMINS` email is force-promoted to admin in any
case, so this is belt-and-braces.

---

## Step 5 — Build and push the real image

```bash
./deploy.sh build
```

`build` runs an ACR Tasks server-side build (no local Docker), tags the image,
and points the Container App at it. (You can equivalently trigger the GitHub
Actions workflow — see [GitHub Actions alternative](#github-actions-alternative).)

---

## Step 6 — Phase 2: enable auth

```bash
# AEUF_ENTRA_CLIENT_ID and AEUF_ENTRA_CLIENT_SECRET must be set (Step 2)
./deploy.sh phase2
```

`phase2` re-deploys with `enableAuth=true`, pre-flights that the redirect URI is
actually registered on the App Registration (it will prompt before continuing if
not), forces a new revision so the auth config + secrets re-resolve, and polls
until the revision is **Healthy**. When it finishes, open the App FQDN and sign
in.

> `AEUF_ENTRA_TENANT_ID` defaults to your current `az login` tenant if unset.

---

## Step 7 — Verify

```bash
# Anonymous request should 302-redirect to the Entra login
curl -I https://<your-app-fqdn>/
# Expect: HTTP/2 302  /  Location: https://login.microsoftonline.com/...
```

A signed-in browser session should land on the Overview page. From there, upload
your Copilot CSV (or rely on the billing API if you set the GitHub vars) and
attribute users to business units via **Admin → Users**.

For day-2 operations — logs, restoring from backup, adding admins, rotating the
Entra client secret — see [`../infra/README.md`](../infra/README.md).

---

## GitHub Actions alternative

Instead of running `build` + `phase2` from your laptop, you can let the
**Deploy to Azure** workflow (`.github/workflows/deploy.yml`) build and roll out
on every push to `main`. It authenticates to Azure via **OIDC federation** (no
long-lived credentials).

You still run `phase1` once (the workflow expects the ACR and Container App to
already exist), register the redirect URI, and configure SSO via `phase2` (or by
setting the Entra parameters). The workflow then handles subsequent image builds
and rollouts.

Configure on the GitHub repo (Settings → Secrets and variables → Actions):

**Repository Secrets** (OIDC credentials — the deployer's own IDs):

| Secret | Value |
|---|---|
| `AZURE_CLIENT_ID` | App ID of the federated service principal (`<your-client-id>`) |
| `AZURE_TENANT_ID` | `<your-tenant-id>` |
| `AZURE_SUBSCRIPTION_ID` | `<your-subscription-id>` |

**Repository Variables:**

| Variable | Value | Default if unset |
|---|---|---|
| `AZURE_RESOURCE_GROUP` | Target resource group | `rg-aeuf` |
| `AEUF_CONTAINER_APP_NAME` | Container App name | `aeuf-app` |

> **⚠️ Trap — `AZURE_RESOURCE_GROUP` is not just a "default".** If your RG is
> **not** `rg-aeuf`, you **must** set this Actions **Variable**. Otherwise CI's
> ACR discovery runs against `rg-aeuf`, finds nothing, and the build job fails
> with the misleading error
> `No ACR with tag project=aeuf found in rg-aeuf. Run infra/deploy.sh phase1 first.`
> — even though you ran `phase1` correctly, just in a different RG.

The federated-credential setup for the service principal (so OIDC trusts your
repo's `main` branch and PRs) is documented in
[`../infra/README.md`](../infra/README.md) under "GitHub OIDC federation".

Once configured, **push to `main`** (paths under `design_app/`, `src/aeuf/`,
`infra/`, the `Dockerfile`, or the workflow): the workflow runs an ACR Tasks
build, updates the Container App, polls the new revision until Healthy, and
smoke-tests `/health`. Pull requests run a build + test validation job with **no**
Azure access (so fork PRs are safe).

> **⚠️ CI auto-deploy is IMAGE-ONLY.** The workflow's deploy step runs
> `az containerapp update --image …` only — it does **not** apply Bicep
> (`infra/main.bicep`). Any change to env vars, health probes, RBAC mode, scale,
> Key Vault, or the GitHub billing-API params requires a manual
> `./infra/deploy.sh phase2` (or `az deployment group create`). A merged change
> under `infra/**` rebuilds and rolls the image, but leaves the deployed infra
> **unchanged** — the new Bicep is never applied by CI.
