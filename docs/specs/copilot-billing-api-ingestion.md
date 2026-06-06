# Spec — Copilot billing-API ingestion (retire the CSV)

**Status:** proposed (Jun 2026). Replaces the manual GitHub Copilot CSV upload with a
nightly pull from GitHub's enterprise AI-credit billing API, plus an on-demand admin
trigger. Token lives in Key Vault.

## Goal

Stop depending on a human exporting/uploading the `AIUsageReport` CSV. Instead, fetch
the same data nightly from GitHub's billing API and feed the existing canonical pipeline.
On-demand re-runs from the Admin UI. The manual CSV upload stays as a backfill/fallback.

## Validated facts (live, Jun 2026 — see `copilot-billing-api.md`)

- Endpoint: `GET /enterprises/{enterprise}/settings/billing/ai_credit/usage`
  params `year`, `month`, `day`, `organization`, `user`, `model`. Daily granularity works.
- Per-item fields: `product, sku, model, unitType, pricePerUnit, grossQuantity,
  grossAmount, discountQuantity, discountAmount, netQuantity, netAmount`.
  `grossQuantity` = billable credits consumed (reconciled EXACTLY to the CSV's `quantity`:
  APAC 84,030; user octocat 13,895; non-member org emea 38,248).
  `netQuantity` = overage; `discountQuantity` = pool-covered. No per-item `date` (from the
  query day). No `user` field in the body — filter via `?user=`.
- **Per-user requires the ENTERPRISE endpoint `?user=` and an enterprise owner/billing-manager.**
  Org admins get `403` on enterprise-owned orgs; `/users/{name}/…` is self-only.
- The enterprise token reads **all orgs regardless of token-owner membership** (verified
  against emea, which the owner is not a member of). One token, every current/future org.
- Auth: **classic PAT, scope `manage_billing:enterprise` only.** Enterprise billing is
  **classic-PAT-only** (no GitHub App, no fine-grained). `aic_quantity` (the old CSV
  inference view, ~22% higher) is NOT billable — `grossQuantity` is.

## Architecture — reuse, don't reinvent

The API adapter is a thin **fetch → map to the CSV row shape → reuse `copilot.transform()`**.
That reuses ALL existing canonical mapping, `agent_kind` derivation, identity hashing,
line-level aggregation, and schema validation — and guarantees API-sourced rows dedupe
against any CSV-sourced rows for the same bucket (same `source_row_hash`).

```
enterprise seats  ─┐
  (login, org)      │   for each (login, org), per day:
                    ├─► GET …/ai_credit/usage?day&organization=org&user=login
                    │        → usageItems[]
                    │        → map to CSV-shaped rows (sku normalised, quantity=grossQuantity)
                    └─► concat → copilot.transform(df) → store.insert_events (UPSERT)
                                                       → billing_sync_log row
```

### API item → CSV-shaped row → canonical

| CSV-shaped column | Source |
|---|---|
| `date` | the query day (YYYY-MM-DD) |
| `username` | the `user` login queried |
| `organization` | the org queried |
| `product` | item.product (`Copilot`) |
| `sku` | normalise item.sku: `Copilot AI Credits`→`copilot_ai_credit`, `Copilot Cloud Agent`→`coding_agent_ai_credit` (so `_derive_agent_kind` + dedup match the CSV) |
| `model` | item.model (already matches CSV strings) |
| `quantity` | **item.grossQuantity** (billable credits) |
| `unit_type` | `ai-credits` |
| `aic_gross_amount` | item.grossAmount (→ `native_cost_usd`, the billable $ for the UBB era) |
| `aic_quantity` | item.grossQuantity (parity; not used in the identity hash) |
| `cost_center_name`, `repository`, `exceeds_quota`, `total_monthly_quota` | absent → NA |

`native_cost_usd` for API rows is the **billable** `grossAmount` (UBB era), not the older
`aic_gross_amount` inference view. The bill itself uses `quantity` (post-fix), so this is
consistent; documented as a known cross-era nuance.

### Seat enumeration

Primary: `GET /enterprises/{enterprise}/copilot/billing/seats` (paginated) → `(login, org)`
per seat. Fallback when a seat lacks an org or the endpoint is unavailable: the distinct
`(org, login)` already in `events` (prior ingests). New, never-seen users are picked up by
the seats API. **[VERIFY live: enterprise seats endpoint shape + that the `manage_billing:enterprise`
PAT can read it — written defensively with the DB fallback.]**

## Credential + Key Vault

- **Token:** classic `manage_billing:enterprise` PAT owned by a **service / billing-manager
  account** (not a person). Enterprise slug `acme-enterprise`.
- **Storage:** Azure **Key Vault** secret, referenced by the Container App as env
  `AEUF_GITHUB_ADMIN_TOKEN` via the app's system-assigned managed identity
  (`Key Vault Secrets User`). The nightly trigger is GitHub Actions hitting the app, so only
  the app needs the token. Code reads the env — KV vs inline is an infra detail.
- Infra (bicep): a Key Vault, RBAC role assignment for the CA identity, the secret as a
  `keyVaultUrl` reference. Operational: a human/service puts the PAT in KV (one-time + rotation).

## Triggers

The **app is the sole DuckDB writer** (the store is on an SMB-mounted Azure File, where
DuckDB's advisory locks are unreliable across processes). So both triggers run the
ingestion *in the app process* — no separate job opens the DB.

1. **Nightly cron** — a **GitHub Actions** scheduled workflow
   (`.github/workflows/copilot-billing-sync.yml`, `0 17 * * *`) that POSTs
   `/internal/cron/copilot-billing` with the `X-Cron-Secret` header. The endpoint is
   excluded from Easy Auth and gated by a constant-time secret compare (fails closed when
   `AEUF_CRON_SECRET` is unset). The **app** fetches + writes. Needs repo var
   `AEUF_APP_URL` + repo secret `AEUF_CRON_SECRET`.
2. **On-demand admin** — `POST /api/admin/sync/copilot-billing` (admin-gated) with optional
   `{day}`; a button on `admin.html` (Admin → Identity sync). Same in-process ingestion.

(The `sync_copilot_billing` CLI exists for local/backfill or app-stopped maintenance — it
opens the DB directly, so it must NOT run against the live prod share.)

## Idempotency

Re-running a day upserts (identity-keyed `source_row_hash` + `INSERT OR REPLACE`, already in
`store`). Nightly re-fetch of an already-loaded day is safe; same-day partial re-runs replace.

## CSV adapter

Kept as a backfill/fallback path (historical months, or if the API is unavailable). The
`/api/ingest/copilot` endpoint and the Upload page stay.

## Risks / open questions

- **Seat enumeration** (live-verify the enterprise seats endpoint; DB fallback written).
- **Rate limits:** N seat calls/night (≈ seat count). Enterprise install budget ~15k/hr — fine.
- **`native_cost` cross-era semantics** (API=billable, old CSV=inference) — documented.
- **`organization`+`user` together is forbidden** — GitHub returns HTTP 400
  ("Cannot filter by both user and organization"). Per-user ingestion fetches `?user=`
  alone (enterprise-wide for that user) and attributes the org from the seat list; a user
  spanning multiple orgs is attributed to their mapped org (rare; not split across orgs).
- **Token is classic-PAT** (no App possible for enterprise billing) — service account + rotation.

## Implementation plan

1. `src/aeuf/core/github_billing.py` — `fetch_ai_credit_usage`, `fetch_copilot_seats`,
   `_items_to_raw_df`, `ingest_copilot_billing_day`, `sync_copilot_seat_count`,
   `ensure_billing_sync_log`. GET transport injectable for tests.
2. `src/aeuf/tools/sync_copilot_billing.py` — CLI for local/backfill runs (`--enterprise`,
   `--day`, `--token-env`, `--db`, `--sync-licence-count`).
3. `design_app/server.py` — shared `_run_copilot_billing_sync` + `POST /api/admin/sync/copilot-billing`
   (admin-gated) + `POST /internal/cron/copilot-billing` (secret-gated, Easy-Auth-excluded).
4. `design_app/static/admin.html` — "Copilot billing API sync" button + result.
5. `infra/main.bicep` (+ param file) — Key Vault, RBAC for CA identity, github-admin-token as
   a KV reference, `AEUF_GITHUB_ENTERPRISE_SLUG` + `AEUF_CRON_SECRET` env, and the cron path
   added to Easy Auth `excludedPaths`. All gated behind default-off params.
6. `.github/workflows/copilot-billing-sync.yml` — nightly scheduler → the internal endpoint.
6. Tests (`tests/test_github_billing.py`) — stubbed transport: fetch shape, sku
   normalisation, item→canonical via `copilot.transform`, idempotent upsert, seat fallback.
7. `AGENTS.md` — note the API as the primary ingest, CSV as fallback; operational runbook.

## Operational runbook (post-merge)

1. Create the service-account classic PAT (`manage_billing:enterprise`, SSO-authorized for
   `acme-enterprise`).
2. **Enabling deploy (seed the KV secret IN THE SAME deploy, or the revision breaks).** The
   Container App reads `github-admin-token` via a *live* KV reference, so the KV secret must
   exist before the new revision starts. Deploy with:
   `AEUF_USE_KEY_VAULT=true`, `AEUF_GITHUB_ADMIN_TOKEN=<the PAT>` (seeds the KV secret on this
   deploy), `AEUF_GITHUB_ENTERPRISE_SLUG=acme-enterprise`, `AEUF_CRON_SECRET=<random>`.
   (Alternatively pre-create the `github-admin-token` secret in the vault, then deploy.)
   Rotate later by updating the KV secret directly — no redeploy.
3. In GitHub repo settings: set variable `AEUF_APP_URL` (the app FQDN) and secret
   `AEUF_CRON_SECRET` (== the app's) so the nightly workflow can call the internal endpoint.
4. Trigger once from Admin → Identity sync ("Copilot billing API sync") to backfill the
   current month; confirm the dashboard matches GitHub. The nightly workflow keeps it current.
