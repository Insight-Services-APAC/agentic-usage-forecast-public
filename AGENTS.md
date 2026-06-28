# AGENTS.md — Agentic Engineering Usage & Forecast (AEUF)

Enterprise tooling for ingesting, normalising, analysing, and forecasting the **cost of
agentic developer tools** (GitHub Copilot, Claude Code, future vendors). It reconciles
each vendor's bill, attributes spend to people and business units, and projects forward
under tool-mix and optimisation scenarios.

This file is the canonical, vendor-neutral project reference. `CLAUDE.md` is a thin
Claude-Code overlay; `README.md` is the operator-facing quickstart.

## Project purpose

Finance and engineering leaders cannot compare like-for-like across agentic dev tools —
each vendor reports usage in its own unit (Copilot in "premium-request equivalents",
Claude Code in token classes) and bills on its own model. AEUF:

1. Ingests vendor-native exports.
2. Lifts them onto a **canonical event schema**.
3. Recomputes inference cost from a single **pricebook** (LiteLLM-sourced).
4. Resolves **cross-vendor user identity** so one person collapses to one row.
5. Computes the **actual enterprise bill** — both the current subscription model and the
   usage-based model that takes effect **2026-06-01**.
6. Attributes spend to **users and business units (practices)**.
7. **Forecasts** forward and simulates tool-mix / optimisation what-ifs.

## Agent quickstart

Enough to act from the first screen. Deep detail follows in the sections below.

**Run / test.**

```bash
scripts/run-local.sh                 # blessed local entrypoint: seeds the demo DB via
                                     #   `python -m aeuf.tools.bulk_setup` if data/events.duckdb
                                     #   is missing, then serves on :3420 with auth bypassed
                                     #   (AEUF_AUTH_BYPASS=1 + AEUF_LOCAL_DEV=1 — local-dev only).
                                     #   ⚠️ first-run seeding fetches the LiteLLM pricebook over the network.
# Raw alternative (no seeding, no bypass):
pip install -e '.[dev]'             # `dev` pulls in the `web` extra (fastapi, uvicorn,
                                     #   python-multipart, jinja2, slowapi)
uvicorn design_app.server:app --port 3420
.venv/bin/pytest -q                  # tests (~406)
ruff check . && ruff format --check .   # lint
```

**Where to change each concern** (one-line map):

| Concern | File(s) |
|---|---|
| Canonical schema | `src/aeuf/core/schema.py` |
| Adapters | `src/aeuf/adapters/{copilot,claude_code}.py` |
| Pricebook | `src/aeuf/core/pricing.py` |
| Billing | `src/aeuf/core/billing.py` + `data/licenses.yaml` |
| Forecast | `src/aeuf/core/forecast.py` — **MUST mirror `design_app/static/assets/forecast.js`** |
| UI | `design_app/static/` |

**Deploy.** CI is **image-only** — merging a Bicep change passes CI green but does NOT
apply it. Infra changes need a manual `infra/deploy.sh` run. See §Deploy model.

**All settings + auth.** `docs/CONFIGURATION.md` is the canonical settings reference;
`docs/DEPLOY-AZURE.md` covers deploy; roles are in §Auth & roles below.

**Before committing.** Run the [Quality gate](#quality-gate).

## Status

Beta. Ingests Copilot + Claude Code. The Copilot usage-based-billing
reconciliation matches GitHub's official calculator for a real enterprise (via
per-period overrides — see Billing). Anthropic's Claude Enterprise rates in
`data/licenses.yaml` are **placeholders** pending confirmation from your Anthropic
account contact. The pytest suite (~406 tests) passes; `ruff` clean.

## Architecture

```
data/*.csv (Copilot)  ─┐
data/*.json (ccusage) ─┴─► adapters ──► canonical events (DuckDB: data/events.duckdb)
                                             │
                        identity + pricing + normalise + billing modules
                                             │
                        FastAPI (design_app/server.py) builds window.AEUF_BOOT
                                             │
                        static HTML + vanilla JS + Plotly  (design_app/static/)
```

| Layer | Where | Notes |
|---|---|---|
| Ingest | `src/aeuf/adapters/{copilot,claude_code}.py` | CSV → canonical, ccusage JSON → canonical |
| Schema | `src/aeuf/core/schema.py` | Single canonical event row; derives pandas dtypes + DuckDB DDL from one declaration |
| Store | `src/aeuf/core/store.py` | DuckDB connect / `ensure_events_schema` / idempotent `insert_events` |
| Identity | `src/aeuf/core/identity.py` + `github_identity.py` | `users` / `practices` tables, `unified_user_costs` view, GitHub SAML SSO email sync |
| Pricing | `src/aeuf/core/pricing.py` | LiteLLM-sourced rates + manual overrides + vendor discounts |
| Normalise | `src/aeuf/core/normalise.py` | SQL UPDATE: events × pricing → `normalised_cost_usd` |
| Billing | `src/aeuf/core/billing.py` | Current vs usage-based bill, per-period overrides |
| Forecast | `src/aeuf/core/forecast.py` | Tool-mix + R1–R6 optimisation projection (ported to JS in `static/`) |
| UI | `design_app/server.py` + `design_app/static/` | FastAPI + vanilla JS (no build step) — the **only** UI |
| Infra | `infra/*.bicep`, `infra/deploy.sh`, `.github/workflows/deploy.yml` | Azure Container Apps |

The static UI gets its data from `window.AEUF_BOOT`, a JSON payload `server.py` injects
into each page above `assets/data.js`. There is no SPA framework and no client build.

> **There is only one UI: `design_app/`.** An earlier Streamlit dashboard was retired in
> Jun 2026 (its one reusable module moved to `src/aeuf/core/forecast.py`). Do not add new
> views as Streamlit pages — add a `design_app/static/<page>.html` + wire it into the
> `AEUF_BOOT` payload in `design_app/server.py`.

## Auth & roles

Container Apps Easy Auth validates the user against Entra and forwards
`X-MS-CLIENT-PRINCIPAL`; `design_app/auth.py` parses it (`_parse_principal`) and maps
the Entra `roles` claim to **three app roles**:

| Role | Sees |
|---|---|
| `aeuf.admin` | all data; the admin UI. |
| `aeuf.bu_owner` | their business unit's named individuals only — and **default-denies to "self"** when their practice is unmapped (was a privilege-escalation bug; see `AeufUser.can_see_practice`). |
| `aeuf.viewer` / no role | their own row only. |

**Unauthenticated → 401** (`get_user` raises) — org data is never served anonymously.

Redaction lives in `build_bootstrap_data`, which calls `auth.visibility(viewer)` →
`(mode, practice_slug, email)` with `mode ∈ {all, practice, self}`, then runs
`_redact_individuals` over the per-named-individual arrays (`users[]`, spend top-drivers,
overage drivers, forecast per-user). `_redact_individuals` hides **out-of-scope NAMED
individuals** (name/email/key → `(hidden)`/anon) while **preserving array length and every
numeric field** — so billing, totals, plan-mix and every org-wide aggregate stay visible to
**every authenticated role**. Admin endpoints gate on `Depends(require_admin)` (**403** on
the wrong role).

- **Local-dev bypass**: `AEUF_AUTH_BYPASS=1` **+** `AEUF_LOCAL_DEV=1` (treats every request
  as `admin@local`). Refused — loudly — in a deployed env (`CONTAINER_APP_NAME` /
  `WEBSITE_SITE_NAME` present). `scripts/run-local.sh` sets both for you.
- **Bootstrap admin**: `AEUF_FORCE_ADMINS` (comma-separated emails) always promote to
  `aeuf.admin`, surviving an Entra misconfiguration.
- ⚠️ **There is no `manager` role** — it's `aeuf.bu_owner`. (The UI label is "business
  unit"; the role/code keep "practice" — see §Conventions.)

## Deploy model (read before touching `infra/`)

CI (`.github/workflows/deploy.yml`) on merge to `main` is **image-only**: it builds/pushes
the container image and runs `az containerapp update --image …`. **It does NOT apply
Bicep.** Infra changes — `infra/*.bicep` (scale, env vars, secrets, Easy Auth) — require a
manual **two-phase** `infra/deploy.sh` run:

- **`phase1`** — deploys Bicep with `enableAuth=false` + a bootstrap image (so the app comes
  up before the real image exists).
- **`phase2`** — re-deploys with auth **on**, **preserving** the already-pushed image. Needs
  `AEUF_ENTRA_CLIENT_ID` / `AEUF_ENTRA_CLIENT_SECRET`; set `AEUF_FORCE_ADMINS` first or
  nobody can reach the admin UI.

⚠️ **A merged Bicep change passes CI green but does NOT deploy** — someone must run
`infra/deploy.sh` by hand. Full walkthrough: `docs/DEPLOY-AZURE.md`.

## Security model

Don't regress these (each has a test and a one-line rationale in `server.py`):

- **Nonce-based CSP** via `SecurityHeadersMiddleware`: `script-src` carries a per-response
  `'nonce-…'` (stamped by `_render_page` onto every inline `<script>`) and has **NO
  `'unsafe-inline'`**. `'unsafe-eval'` is **kept** — Plotly's bundle uses `Function()`/`eval`
  internally. `style-src` keeps `'unsafe-inline'` (inline `style=""` attributes; not script
  execution).
- **Upload caps**: streamed, byte-counted (`_save_upload_capped` / `_read_upload_capped`) →
  **413** over the limit (env-tunable, e.g. `AEUF_MAX_UPLOAD_MB`; see CONFIGURATION.md).
- **Confused-deputy guard**: `_authorize_sync_target` allowlists the org/enterprise the
  server's own high-privilege PAT may target (`AEUF_GITHUB_ALLOWED_SLUGS` ∪
  `AEUF_GITHUB_ENTERPRISE_SLUG`). Don't bypass it — a request supplying its own token may
  target anything that token authorizes.
- **Secrets**: sync tokens are `SecretStr` (masked in logs).
- **Output-encode** any DB-stored string rendered into `innerHTML` through `esc()`
  (`assets/data.js`) — the stored-XSS defence the nonce CSP backstops.

## Data sources

### 1. GitHub Copilot enterprise billing CSV

GitHub's enterprise usage export. One row per `(date, username, product, sku, model[, repository])`.

**The export shape has drifted — the adapter is tolerant of all three (see `_detect_format` and `REQUIRED_/OPTIONAL_SOURCE_COLUMNS` in `copilot.py`):**

| Shape | Window | Header changes |
|---|---|---|
| `premiumRequestUsageReport` | ≤ Apr 2026 | Has `exceeds_quota`; no `repository`. Carries GitHub's quota=0 *sidecar duplicate* rows (see `_drop_sidecar_rows`). |
| `AIUsageReport` | May 2026+ | **Dropped `exceeds_quota`**, **added `repository`**; `total_monthly_quota` went to `0` (per-seat quota retired); no sidecar duplicates. |
| `AIUsageReport` (all-credit) | Jun 2026+ | Same 17-column header, but **billing semantics flipped**: `sku` `*_premium_request → *_ai_credit`, `unit_type` `requests → ai-credits`, per-unit rate `$0.04 → $0.01`, and `total_monthly_quota` returns as a **pooled** allowance (e.g. `3900`), not a per-seat tier. |

Only `REQUIRED_SOURCE_COLUMNS` (`date, username, product, sku, model, quantity, organization, cost_center_name, aic_quantity, aic_gross_amount`) must be present; everything else is filled `NA` when absent. **`native_cost_usd = aic_gross_amount` is stable across all three shapes** — the inference-cost view is the durable cross-format/cross-vendor number.

**Columns** (`AIUsageReport`, 17):

| Column | Notes |
|---|---|
| `date` | ISO date, UTC. |
| `username` | Vendor-native ID. Not unique across `organization` — always group by both. |
| `product` | `copilot`, `spark` (rare). |
| `sku` | `copilot_premium_request` / `copilot_ai_credit`, `coding_agent_premium_request` / `coding_agent_ai_credit`, `spark_premium_request`. The `_ai_credit` family arrived with Jun-2026 all-credit billing. `agent_kind` keys off the `coding_agent_` prefix, which survives the rename. |
| `model` | Vendor-native name. Includes meta-models (`Code Review model`, `Coding Agent model`) and auto-routed (`Auto: …`). |
| `quantity` | **Unit depends on `unit_type`**: premium-request equivalents (`requests`, ≤May) or AI credits (`ai-credits`, Jun+). **Fractional** — never round. ⚠️ Do not sum `quantity` across the May/Jun boundary without checking `unit_type` — the units differ. |
| `unit_type` | `requests` (≤May) or `ai-credits` (Jun+). |
| `applied_cost_per_quantity` | ~$0.04/request (≤May), ~$0.01/credit (Jun+). |
| `gross_amount` | `quantity × applied_cost_per_quantity` — the **retail** cost view. |
| `discount_amount` | Entitlement coverage. |
| `net_amount` | What the enterprise pays for that row (overage). |
| `exceeds_quota` | Boolean. **Removed in `AIUsageReport`** → canonical `NA`. |
| `total_monthly_quota` | ≤Apr: per-seat tier (0/300/1000). May: `0`. Jun+: **pooled** allowance (e.g. 3900). ⚠️ Same column, shifting meaning. |
| `organization` | Often null. |
| `repository` | **New in `AIUsageReport`** (per-repo attribution). Empty in early exports → canonical `NA`. Absent entirely from `premiumRequestUsageReport`. |
| `cost_center_name` | Often null. |
| `aic_quantity`, `aic_gross_amount` | **Second cost view** — see below. |

**The dual-cost shape (most important detail)**:

| View | Formula | Interpretation |
|---|---|---|
| Retail | `quantity × ~$0.04 = gross_amount` | What GitHub bills the enterprise. Hides model economics behind a flat per-request rate. |
| AIC | `aic_quantity × rate = aic_gross_amount` | Underlying token-driven inference cost. |

The Copilot adapter takes **`aic_gross_amount` as `native_cost_usd`** — the inference-cost
view, the apples-to-apples number for cross-vendor comparison. Retail / net / discount
detail is intentionally *not* on the canonical row; recover it from the raw CSV if needed.

**`aic_*` semantics — RESOLVED (Jun 2026) against a real export + GitHub's billing UI.**
Under post-Jun UBB, GitHub bills the **`quantity` (ai-credits)** column against the pooled
allowance: on a real June export, `SUM(quantity)` (121,666) matched GitHub's "included
credits consumed" (121,599) to **0.06%**. `aic_quantity` (= `aic_gross_amount`/0.01) runs
**~22% higher** (148,138) — it is the **compute view**, NOT the billable number. So:

- **Billing / overage** (`billing.compute_bill`, `forecast_overage`): use `quantity`
  on `unit_type='ai-credits'` rows. This is what reconciles with the invoice.
- **`native_cost_usd` = `aic_gross_amount`** stays the cross-vendor inference-cost
  diagnostic on the canonical row. Do not use it as the billable-credit count.

(Pre-Jun premium-request rows have no ai-credit `quantity`; their consumption is the
`native_cost / cost_per_aic` basis. Token-native Claude Code likewise.)

**Primary ingest going forward = the GitHub billing API (not the CSV).** `src/aeuf/core/github_billing.py`
fetches per-user AI-credit usage from `GET /enterprises/{ent}/settings/billing/ai_credit/usage`
(per `?user=` alone per day — GitHub 400s on `user`+`organization` together; org comes from the
seat mapping) and feeds it through `copilot.transform()` — so API rows map to the canonical
schema and dedupe against CSV rows identically. Triggers: an **in-process nightly scheduler**
(`AEUF_NIGHTLY_SYNC_ENABLED`; the app schedules itself — no external trigger, no shared secret,
no Easy-Auth exclusion — safe because it is the sole DuckDB writer with `maxReplicas=1`), and
on-demand from Admin → Identity sync. Token: classic `manage_billing:enterprise` PAT
(enterprise-scope, reads all orgs), in Key Vault, read via a live KV reference. The **CSV upload
stays as a backfill/fallback**. Full design: `docs/specs/copilot-billing-api-ingestion.md`;
validated facts in the `copilot-billing-api` note.

### 2. Claude Code via `ccusage --json` (per user)

Source: `https://github.com/ryoppippi/ccusage`. ccusage is an **offline reader** of
`~/.claude/projects/<slug>/<uuid>.jsonl` — there is no Anthropic per-user usage API for
Max/Pro subscribers. Each user runs `ccusage daily --json` on their own machine and the
JSON is uploaded to AEUF. ccusage joins token counts against the LiteLLM pricing dataset
to compute cost.

**JSON shape (`daily`)** — `daily[]` entries each with `date`, top-level token counts,
`totalCost`, `modelsUsed`, and a `modelBreakdowns[]` array (one per model, with the four
token classes and `cost`). The adapter emits **one canonical row per `(date, modelBreakdown)`**.

**Important properties**:

- **Four billable token classes**: input, output, `cache_creation`, `cache_read` — priced separately.
- **No `username` field.** Identity is supplied at upload — so the **Upload page** drives it,
  not the user. Dropping ccusage file(s) posts to `POST /api/ingest/ccusage-consolidated`
  (`claude_code.consolidate_ccusage`), attributed to **one email** — the caller's own (non-admins
  can't attribute elsewhere); admins may set `email` (teammate) + `absorb` (old actor_ids to
  delete). It **range-replaces** under `claude-code:_:<email>` (re-uploads refresh, never
  accumulate) and **rejects `--group-by-project`**.
- **Merging multiple files (`merge`/`same_machine`):** per (date, model), `merge="max"` (SAME
  machine, the UI default) keeps the **most-complete** copy of each day; `merge="sum"` (DIFFERENT
  machines) adds. ⚠️ Why max, not sum: **ccusage prunes old session logs over time**, so a later
  export reports *fewer* tokens for an old day than an earlier one (verified on real data: a
  May-24 export had May-5 Opus at 411M cache-read tokens / $304; the June-6 export had only 17M /
  $14 for the same day — the rest pruned). Summing overlapping same-machine exports double-counts;
  taking the per-day max recovers the fullest observation and is the system's value over a bare
  `ccusage` run. A consolidated total can therefore legitimately exceed a fresh `ccusage` (it
  preserves usage ccusage has since deleted).
- ⚠️ The double-count trap closed earlier: the same person uploaded under different free-text
  labels (or combined + per-project exports) stacked additively. Cleanup of pre-existing duplicate
  labels: Upload page → "Admin · Tidy duplicate Claude labels" (`/api/admin/claude-labels`), a
  vendor-scoped per-label delete that never touches Copilot.
- **`totalCost` is synthetic API-equivalent**, not what a Max/Pro user actually paid Anthropic. Disclose this in dashboards.
- Model names are Anthropic-native (`claude-sonnet-4-20250514`) — different from the human-readable Copilot forms (`Claude Sonnet 4.6`). The pricebook bridges both.

## Canonical event schema

Defined in `src/aeuf/core/schema.py` (single source of truth — pandas dtypes and DuckDB
DDL are both derived from it). One row per `(date, actor, vendor, product, model, sku-or-agent-kind)`.

```
event_date            DATE      NOT NULL   UTC calendar date.
actor_id              VARCHAR   NOT NULL   '<vendor>:<org-or-_>:<vendor-native-username>'.
org                   VARCHAR   nullable   Vendor-provided org name.
cost_center           VARCHAR   nullable   Vendor-provided cost centre.
repository            VARCHAR   nullable   Vendor-provided repo (Copilot AIUsageReport, May 2026+). Null otherwise.
vendor                VARCHAR   NOT NULL   'copilot' | 'claude-code' | ...
product               VARCHAR   NOT NULL   Vendor-native product label.
agent_kind            VARCHAR   NOT NULL   'interactive' | 'coding-agent' | 'code-review' | 'auto-routed'.
model                 VARCHAR   NOT NULL   Vendor-native model name — NEVER renamed.
sku                   VARCHAR   nullable   Vendor-native SKU (Copilot only).
quantity_requests     DOUBLE    nullable   Copilot billing-unit quantity (unit = unit_type). Fractional.
unit_type             VARCHAR   nullable   Unit of quantity_requests: 'requests' (≤May 2026) or 'ai-credits' (Jun+). Don't sum across differing units.
input_tokens          BIGINT    nullable   Claude Code.
output_tokens         BIGINT    nullable   Claude Code.
cache_read_tokens     BIGINT    nullable   Claude Code.
cache_creation_tokens BIGINT    nullable   Claude Code.
native_cost_usd       DOUBLE    NOT NULL   Vendor-reported cost (Copilot aic_gross_amount / ccusage cost).
normalised_cost_usd   DOUBLE    nullable   Recomputed from the pricebook by the normalise step.
quota_tier            INTEGER   nullable   Copilot total_monthly_quota: per-seat tier (≤Apr), 0 (May), or pooled allowance (Jun+). NA if absent.
exceeds_quota         BOOLEAN   nullable   Source-reported quota breach.
source                VARCHAR   NOT NULL   Ingestion run identifier.
source_row_hash       VARCHAR   NOT NULL   blake2s-128 IDENTITY digest — PRIMARY KEY, upsert key.
```

Token columns are null for Copilot rows; `quantity_requests` is null for Claude Code rows.

**Idempotency / partial-month re-uploads.** `source_row_hash` is the row's **identity**
(date, actor, product, sku, model, repository — *not* the measures), and the store uses
`INSERT OR REPLACE` (see `store._upsert_sql`). Re-uploading a month-to-date export
therefore **upserts**: a still-open day whose numbers grew between exports overwrites its
prior row instead of inserting a duplicate; an unchanged re-upload is a no-op. ⚠️ The
Copilot identity scheme changed in Jun 2026 (was a content hash incl. quantity). The store
tracks the hash scheme **per vendor** in `_aeuf_meta`; `check_events_hash_scheme` warns per
vendor when a populated DB predates the current scheme (v2), and a fresh-vendor ingest
self-stamps v2. The two vendors rebuild differently:
- **copilot** can't be auto-migrated (the raw source columns to recompute old hashes aren't
  retained) — delete just its rows (Admin → Danger zone → `copilot`) and re-ingest the
  cumulative exports.
- **claude-code** IS re-hashable in place (every hash input is retained on the canonical row;
  `project=''` for standard `ccusage --json` ingests) — run Admin → "Re-hash Claude Code to v2"
  (`/api/admin/migrate/rehash-claude`, in `claude_code.rehash_canonical_rows`), which preserves
  the per-user data with **no re-upload** of ccusage (often unrecoverable).

Separately, the Claude Code hash includes the measures (tokens+cost), so a *revised* re-upload
of the same day still inserts a new row rather than upserting (see §Open questions — the two
adapters are asymmetric).

## Identity layer

Vendor `actor_id` values map to a canonical person. A user appears as one row **per
vendor** they use. Sibling DuckDB tables, all created by `ensure_identity_schema`:

- **`users`** — `(user_key, display_name, vendor, actor_id, plan_type, practice, email)`, PK `(user_key, vendor)`.
- **`practices`** — business-unit catalogue: `(name, display_name, colour, owner_name)`. Seeded from `data/practices.csv`.
- **`ingest_runs`** — one row per file processed through the Upload page (audit trail).
- **`identity_sync_log`** — one row per GitHub SAML sync run.
- **`unified_user_costs`** — view joining `events` × `users` on `(actor_id, vendor)`.
  `canonical_user_key = COALESCE(LOWER(email), user_key)` collapses cross-vendor rows:
  any users sharing an SSO email are treated as the same person.

**Cross-vendor identity** is keyed on SSO email. `github_identity.py` pulls
`login → email` mappings from GitHub's GraphQL `samlIdentityProvider.externalIdentities`
(org or enterprise scope; needs a PAT with `admin:org` or `read:enterprise`) and stamps
them onto `users.email`. Claude Code users supply their email/identity at upload time.

## Pricebook

DuckDB `pricing` table keyed by `(vendor, model)`. Source: LiteLLM's public
`model_prices_and_context_window.json` (same source as ccusage).

- Stores four **effective** per-token rates + a `cost_per_request` slot, plus four
  `original_*` rates preserving the last LiteLLM-fetched values.
- `source_kind ∈ {litellm, manual, discount}`: `litellm` = rate as fetched; `manual` =
  admin-set, preserved across refresh; `discount` = `original × (1 − discount_pct/100)`,
  re-derived on refresh. Admin edits via **Admin → Pricing**.
- **Matching**: exact → slugified-exact → vendor-flavoured prefix scan
  (`anthropic/`, `openai/`, `azure/`, `github_copilot/`) → bidirectional substring
  fallback. Skips known-unpriceable Copilot meta-models (`Code Review model`,
  `Coding Agent model`, `Auto: …`). Unmatched models surface in `pricing missing`
  ranked by spend.

**v1 scope (intentionally narrow)**: flat per-token rates only — no time-varying pricing,
no Anthropic 200k tiered rates, no fast-mode speed multiplier. Add when calibration
data demands them.

## Normalise step

`aeuf.core.normalise` runs three SQL passes against `events`:

1. Reset `normalised_cost_usd = NULL` (stale values cleared when pricing changes).
2. Claude-Code-style rows (token counts present, pricing matched):
   `normalised_cost_usd = Σ tokens × rate` over the four token classes.
3. Copilot-style rows (`quantity_requests` not null): `normalised_cost_usd = native_cost_usd`
   passthrough. The honest alternative is null — we lack tokens on Copilot rows so cannot
   recompute. Passthrough preserves cross-vendor totals at the cost of conflating views
   (flagged in `normalise.py`).

## Billing model

`src/aeuf/core/billing.py` + `data/licenses.yaml`. Computes the **actual bill** the
enterprise pays — the headline number, distinct from inference cost. Two models, both
always shown:

- **Current (subscription)** — `licence_count × monthly_fee_per_seat × months`. Valid until `billing_transition_date` (default 2026-06-01).
- **Usage-based** — `licence_fee + max(0, aics_consumed − pooled_allowance) × cost_per_aic_overage`. Live from 2026-06-01.

The pooled allowance is `licence_count × per-seat pool`, with **two pool tiers**: a promo
rate through 2026-09-01 and a standard rate after. `compute_bill` day-prorates across
both the transition date and the pool-tier cutoff, so arbitrary date windows are accurate.

`aics_consumed` defaults to `Σ native_cost_usd / cost_per_aic_overage`, but vendor billing
engines apply filters (suspended seats, internal SKUs, licence transfers) the CSV cannot
replicate. Pasting the official `consumed_aics` from GitHub's calculator into a
**per-period override** (`vendors.<v>.periods.<YYYY-MM>.consumed_aics_override`, editable
via **Admin → Licences**) makes the dashboard match the invoice exactly.

> Per-row `native_cost_usd` is **inference cost** — what Microsoft/Anthropic pays the
> model providers, not what we pay them. It stays available as a diagnostic / tooltip;
> headline cards always show the billed total.

## Forecast model

`src/aeuf/core/forecast.py` (Python; mirrored as `design_app/static/assets/forecast.js`).

The conceptual driver model is `users × agents/user × interactions × per-interaction cost`.
The **v1 implementation** is deliberately simpler:

- **Baseline** = observed last-30-day spend per vendor, scaled to the horizon (30 / 90 / 365 days).
- **Tool-mix slider** re-allocates the *combined* total between Copilot and Claude Code at
  dollar parity (same workload, different tool split).
- **Optimisations R1–R6** (model routing, context discipline, cache-TTL awareness, output
  filtering, effort discipline, `/clear` hygiene — see `docs/research/`) each reduce the
  applicable vendor's spend; they compound **multiplicatively**: `combined = 1 − Π(1 − sᵢ)`.

Each scenario reports two cost views: **API-equivalent** (pure per-token recompute) and
**Actual paid** (subscription fees + plan overage + API spend for api-tier users).
Plan prices: Pro $20, Max $100, Max20 $200, Enterprise $39/seat.

## Repository layout

```
data/
  ├── claude_code/        # *.json ccusage exports
  ├── uploads/<ingest-id>/ # raw uploaded files, created at ingest time
  ├── events.duckdb       # the analytical store (gitignored)
  ├── practices.csv       # business-unit catalogue (seed config)
  ├── licenses.yaml       # billing / licence config
  └── users.csv           # generated user-identity map
design_app/               # canonical UI — FastAPI + static (no build step)
  ├── server.py           # bootstrap payload + all API endpoints
  ├── auth.py             # Entra Easy Auth middleware
  └── static/             # HTML + JS + CSS
docs/                     # research notes, specs, configuration + deploy guides
infra/                    # Azure Container Apps — Bicep + deploy.sh + entra-setup.md
src/aeuf/
  ├── adapters/           # copilot.py, claude_code.py
  ├── core/               # schema, store, identity, github_identity, pricing, normalise, billing, forecast
  └── tools/              # bulk_setup.py, synthesise_claude_code.py
tests/                    # pytest suite + fixtures/
pyproject.toml
AGENTS.md / CLAUDE.md / README.md
```

## Stack

- **Python 3.11+** — `pandas`, `duckdb`, `pyyaml` (runtime); `pytest`, `ruff` (dev).
  The FastAPI UI deps live in the **`web` extra** (`fastapi`, `uvicorn[standard]`,
  `python-multipart`, `jinja2`, `slowapi`); `pip install -e '.[dev]'` pulls `web` in
  transitively, so one install covers everything. `scripts/run-local.sh` is the blessed
  local entrypoint — see §Agent quickstart.
- **DuckDB** as the analytical store — file-backed `data/events.duckdb`, reads CSV
  natively, scales to tens of millions of rows on a laptop.
- **FastAPI + vanilla JS + Plotly** for the UI — static HTML, no SPA framework, no client build.
- **Node** is used only for Playwright screenshot tooling (`scripts/*.mjs`), not at runtime.
- **Azure Container Apps** for deployment (`australiaeast`), Bicep-defined.

## Commands

```bash
# Environment (one-time) — `.[dev]` pulls in the `web` extra (fastapi, uvicorn,
# python-multipart, jinja2, slowapi); no need to list web deps by hand.
python -m venv .venv
.venv/bin/pip install -e '.[dev]'

# Serve the canonical UI (scripts/run-local.sh wraps this + seeds + bypasses auth;
# bind 0.0.0.0 so host port-forwarding works)
.venv/bin/python -m uvicorn design_app.server:app --host 0.0.0.0 --port 3420

# Seed a demo DB end-to-end (synthetic data — ingest → identity → pricing → normalise)
.venv/bin/python -m aeuf.tools.bulk_setup [--rebuild]

# Ingest individual files (also possible via the Upload page in the UI)
.venv/bin/python -m aeuf.adapters.copilot     <file>.csv  --db data/events.duckdb
.venv/bin/python -m aeuf.adapters.claude_code <user>.json --actor <id> --db data/events.duckdb

# Pricebook + normalise
.venv/bin/python -m aeuf.core.pricing   --db data/events.duckdb refresh [--source <litellm.json>]
.venv/bin/python -m aeuf.core.pricing   --db data/events.duckdb missing
.venv/bin/python -m aeuf.core.normalise --db data/events.duckdb

# Tests / lint
.venv/bin/pytest -q
ruff check . && ruff format --check .
```

Real data is normally loaded through the UI: **Upload → Copilot CSV** or **Upload →
Claude Code JSON**. Ingest auto-creates `users` rows; assign business unit / SSO email
via **Admin → Users**, or run a GitHub SAML sync via **Admin → Identity sync**.
Once emails are populated, `python -m aeuf.tools.sync_practices` (Microsoft Graph,
client-credentials flow against the AEUF app reg) stamps practice slugs from
each user's Entra `department` via the editable `data/department_to_practice.csv`
mapping. Manual practice assignments are never overwritten; `--dry-run` previews
matches without applying.

## Sample & synthetic data

`src/aeuf/tools/synthesise_claude_code.py` generates plausible ccusage exports, and
`bulk_setup.py` builds a full demo DB from them plus a synthetic Copilot CSV. These are
**demo/dev tooling only** — production data arrives via the Upload page. Synthetic data
has a uniform `aic_quantity / quantity` multiplier across every model; real Copilot data
will not. Never calibrate per-model economics from synthetic files — only validate that
the schema and pipeline work.

## Conventions

- **Currency**: USD, `DOUBLE` in storage. 4dp where precision matters (sub-cent per-row), 2dp in aggregate reports.
- **Dates**: `DATE` in DuckDB, ISO `YYYY-MM-DD` in JSON, UTC throughout. Collect ccusage with `--timezone UTC`. In DuckDB SQL use `DATE '2026-04-01'`, not strings — cast at the boundary.
- **Token counts**: `BIGINT` — they can genuinely be very large.
- **Model names**: keep vendor-native — never rename or canonicalise the string. The pricebook bridges (`claude-sonnet-4-20250514` ↔ `Claude Sonnet 4.6`).
- **"business unit" vs "practice" is an intentional split, not drift.** The UI says
  "business unit"; the code/schema/seed/tooling deliberately keep **"practice"** —
  `practices` table, `practice_slug`, `data/practices.csv`, `department_to_practice`,
  `sync_practices`, `?practice=`. The UI label is a presentation choice. **Do NOT rename**
  these internal identifiers to match the UI.
- **Idempotency**: every adapter row computes a stable `source_row_hash`; re-ingestion of the same file is a no-op.
- **Grouping**: `username` is not unique across orgs — group by `(organization, username)`. `quantity` is fractional — never round.
- **Performance**: don't load full CSVs into pandas when a DuckDB SQL query suffices.
- **Tests**: pytest with fixtures under `tests/fixtures/`. Adapter tests check (input → canonical row) shape; pricing math is tested against known LiteLLM snapshots.
- **No premature abstraction**: two adapters is two adapters, not a plugin framework. Add the third adapter when the third vendor lands.
- **Comments**: explain WHY (e.g. the `aic_*` interpretation pinning), not WHAT.

## Quality gate

Before any PR:

1. **Adapters**: round-trip fixture → canonical schema, no missing required columns, no token columns populated for Copilot rows or vice-versa.
2. **Pricebook**: every model present in the data has a price or an explicit `null` with a stub flag. A missing-price report is published.
3. **Forecast smoke test**: when the forecast period equals the observed period and assumption inputs equal observed values, projected totals match historical totals within 1%.
4. **Disclosure**: any UI panel surfacing a synthetic/derived cost (ccusage Max-subscription cost, normalised cost, billing estimates) carries a footnote describing the derivation.
5. New adapter columns → regenerate the canonical schema docstring **and** update this file's §Canonical event schema in the same PR.

## Open questions (track in `docs/decisions/`)

- ~~`aic_*` semantics~~ **RESOLVED Jun 2026**: GitHub bills `quantity` (ai-credits); `aic_quantity` is the ~22%-higher compute view. See §Data sources. (Remaining: confirm your enterprise's seat count and promo pooled-credit allotment against the actual GitHub invoice.)
- Anthropic Claude Enterprise rates / pool tiers in `data/licenses.yaml` — replace placeholders once your Anthropic account contact confirms.
- Pricebook policy: pin LiteLLM by commit (reproducible) or fetch live (current). `refresh` currently fetches live by default.
- Forecast: whether to evolve the v1 run-rate model toward the full `users × agents × interactions` driver model.
- **Claude Code re-key to identity.** `claude_code.py` still hashes content (tokens+cost), so its re-uploads can duplicate on revised numbers (the Copilot adapter was re-keyed to identity in Jun 2026; the two are asymmetric until this is done).
- **Unit-mixing guard.** `unit_type` is captured but only documentation prevents summing `quantity_requests` across `requests` vs `ai-credits`. A `normalise`/query-layer guard (or a unit-aware helper) should enforce it. Pairs with the overage-proximity view.
- **Overage-proximity view.** Jun 2026 restored a pooled `total_monthly_quota` (e.g. 3900); reconstruct "who is near the pooled cap" from consumption vs that allowance (the per-row `exceeds_quota` signal is gone from AIUsageReport).
