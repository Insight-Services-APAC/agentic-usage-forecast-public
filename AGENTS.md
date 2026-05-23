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

## Status

Internal-use beta. Ingests Copilot + Claude Code. The Copilot usage-based-billing
reconciliation matches GitHub's official calculator for our org (via per-period
overrides — see Billing). Anthropic's Claude Enterprise rates in `data/licenses.yaml`
are **placeholders** pending CSM confirmation. 120 tests pass; `ruff` clean.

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
| Forecast | `src/aeuf/dashboard/lib/forecast.py` | Tool-mix + R1–R6 optimisation projection (ported to JS in `static/`) |
| UI | `design_app/server.py` + `design_app/static/` | FastAPI + vanilla JS (no build step) — the **canonical UI** |
| Infra | `infra/*.bicep`, `infra/deploy.sh`, `.github/workflows/deploy.yml` | Azure Container Apps |

The static UI gets its data from `window.AEUF_BOOT`, a JSON payload `server.py` injects
into each page above `assets/data.js`. There is no SPA framework and no client build.

> **Legacy:** an earlier Streamlit dashboard lives under `src/aeuf/dashboard/`
> (`Enterprise.py` + `pages/`). It has been **superseded** by `design_app/`. Only
> `src/aeuf/dashboard/lib/forecast.py` is still live — the FastAPI server imports it.

## Data sources

### 1. GitHub Copilot enterprise billing CSV

GitHub's "Premium Request Usage Report". One row per `(date, username, product, sku, model)`.

**Columns** (17):

| Column | Notes |
|---|---|
| `date` | ISO date, UTC. |
| `username` | Vendor-native ID. Not unique across `organization` — always group by both. |
| `product` | `copilot`, `spark` (rare). |
| `sku` | `copilot_premium_request`, `coding_agent_premium_request`, `coding_agent_ai_credit`, `spark_premium_request`. |
| `model` | Vendor-native name. Includes meta-models (`Code Review model`, `Coding Agent model`) and auto-routed (`Auto: …`). |
| `quantity` | Premium-request equivalents. **Fractional** — never round. |
| `unit_type` | Always `requests` in this export. |
| `applied_cost_per_quantity` | Effectively constant at the overage rate (~$0.04). |
| `gross_amount` | `quantity × applied_cost_per_quantity` — the **retail** cost view. |
| `discount_amount` | Entitlement coverage. |
| `net_amount` | What the enterprise pays for that row (overage). |
| `exceeds_quota` | Boolean. |
| `total_monthly_quota` | License tier: 0, 300, or 1000. |
| `organization` | Often null. |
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

**`aic_*` semantics are unverified.** Two interpretations to keep in mind until confirmed
against real data:

- **A. Wholesale view.** `aic_*` is what GitHub pays the model provider; `gross − aic` ≈ Copilot margin.
- **B. Compute-credit view.** `aic_quantity` is an internal "AI compute" unit; the relationship to provider invoices is indirect.

Tag any forecast output that uses these columns with the active interpretation.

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
- **No `username` field.** Actor identity is supplied externally (upload form / filename).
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
vendor                VARCHAR   NOT NULL   'copilot' | 'claude-code' | ...
product               VARCHAR   NOT NULL   Vendor-native product label.
agent_kind            VARCHAR   NOT NULL   'interactive' | 'coding-agent' | 'code-review' | 'auto-routed'.
model                 VARCHAR   NOT NULL   Vendor-native model name — NEVER renamed.
sku                   VARCHAR   nullable   Vendor-native SKU (Copilot only).
quantity_requests     DOUBLE    nullable   Premium-request equivalents (Copilot). Fractional.
input_tokens          BIGINT    nullable   Claude Code.
output_tokens         BIGINT    nullable   Claude Code.
cache_read_tokens     BIGINT    nullable   Claude Code.
cache_creation_tokens BIGINT    nullable   Claude Code.
native_cost_usd       DOUBLE    NOT NULL   Vendor-reported cost (Copilot aic_gross_amount / ccusage cost).
normalised_cost_usd   DOUBLE    nullable   Recomputed from the pricebook by the normalise step.
quota_tier            INTEGER   nullable   Copilot quota tier (0/300/1000).
exceeds_quota         BOOLEAN   nullable   Source-reported quota breach.
source                VARCHAR   NOT NULL   Ingestion run identifier.
source_row_hash       VARCHAR   NOT NULL   blake2s-128 hex digest — PRIMARY KEY, idempotent re-ingest.
```

Token columns are null for Copilot rows; `quantity_requests` is null for Claude Code rows.
`PRIMARY KEY (source_row_hash)` + `INSERT OR IGNORE` make re-ingestion of the same file a no-op.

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

`src/aeuf/dashboard/lib/forecast.py` (Python; mirrored as `design_app/static/assets/forecast.js`).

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
docs/                     # research notes, session reports, screenshots
infra/                    # Azure Container Apps — Bicep + deploy.sh + entra-setup.md
src/aeuf/
  ├── adapters/           # copilot.py, claude_code.py
  ├── core/               # schema, store, identity, github_identity, pricing, normalise, billing
  ├── dashboard/          # legacy Streamlit app; lib/forecast.py still live
  └── tools/              # bulk_setup.py, synthesise_claude_code.py
tests/                    # pytest suite (120 tests) + fixtures/
pyproject.toml
AGENTS.md / CLAUDE.md / README.md
```

## Stack

- **Python 3.11+** — `pandas`, `duckdb`, `pyyaml` (runtime); `pytest`, `ruff` (dev).
  The FastAPI UI also needs `fastapi`, `uvicorn[standard]`, `python-multipart`, `jinja2`
  (installed alongside `-e '.[dev]'` — see `README.md`).
- **DuckDB** as the analytical store — file-backed `data/events.duckdb`, reads CSV
  natively, scales to tens of millions of rows on a laptop.
- **FastAPI + vanilla JS + Plotly** for the UI — static HTML, no SPA framework, no client build.
- **Node** is used only for Playwright screenshot tooling (`scripts/*.mjs`), not at runtime.
- **Azure Container Apps** for deployment (`australiaeast`), Bicep-defined.

## Commands

```bash
# Environment (one-time)
python -m venv .venv
.venv/bin/pip install -e '.[dev]' fastapi 'uvicorn[standard]' python-multipart jinja2

# Serve the canonical UI (bind 0.0.0.0 so host port-forwarding works)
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

- `aic_*` semantics: confirm wholesale vs compute-credit interpretation against a real Copilot export.
- Anthropic Claude Enterprise rates / pool tiers in `data/licenses.yaml` — replace placeholders once the CSM confirms.
- Pricebook policy: pin LiteLLM by commit (reproducible) or fetch live (current). `refresh` currently fetches live by default.
- Forecast: whether to evolve the v1 run-rate model toward the full `users × agents × interactions` driver model.
