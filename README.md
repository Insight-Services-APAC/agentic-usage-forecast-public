# AEUF — Agentic Engineering Usage & Forecast

Cross-vendor usage + cost reconciliation for agentic dev tools.
Ingests GitHub Copilot CSV exports and Claude Code (`ccusage`) JSON, normalises
them against a single canonical event schema, and surfaces the **actual
enterprise bill** — both today's subscription model and the usage-based model
that takes effect on **2026-06-01** — for every vendor, business unit and user.

> **Status:** beta. Ingests GitHub Copilot + Claude Code. The Copilot
> usage-based-billing reconciliation has matched GitHub's official calculator to
> the cent for a real enterprise (via per-period overrides — see Billing). The
> example Claude Enterprise rates in `data/licenses.yaml` are placeholders — set
> them for your own agreement.
>
> **Provided as-is and unsupported.** MIT-licensed with no warranty or liability
> (see [`LICENSE`](LICENSE)). Issues and pull requests are welcome and answered
> on a **best-effort** basis — there is no SLA or guaranteed support. **You are
> responsible for validating that it meets your requirements before relying on
> it** — particularly the billing/cost figures, and **particularly if you connect
> it to your GitHub enterprise** via a personal access token (the optional
> billing-API integration requests broad scopes such as `manage_billing:enterprise`
> and `admin:org`). See [`SUPPORT.md`](SUPPORT.md).

---

## Screenshots

| Enterprise overview | Cost forecaster |
|---|---|
| [![Enterprise overview](docs/img/enterprise.png)](docs/img/enterprise.png) | [![Cost forecaster](docs/img/forecaster.png)](docs/img/forecaster.png) |

Unified spend across vendors and business units, and the tool-mix + optimisation
forecaster. _All figures shown are from the bundled **synthetic** demo dataset._

## What it does

- **Reconciles the bill.** Two parallel models per vendor, always shown:
  - **Current bill (subscription)** — `licence_count × monthly_fee × months`. Valid until 2026-06-01.
  - **Usage-based bill** — `licence_fee + max(0, consumed_AICs − pooled_allowance) × $0.01`. Live from 2026-06-01.
- **Per-period overrides.** When GitHub's billing engine applies filters the CSV doesn't surface, paste the official `consumed AICs` number from their calculator into `data/licenses.yaml` (or via Admin → Licences) and the dashboard matches their invoice exactly.
- **Cross-vendor user identity.** Pulls GitHub SAML SSO mappings (`login → email`) via GraphQL `samlIdentityProvider.externalIdentities`; same person across Copilot + Claude Code collapses to one canonical row.
- **Forecasts forward.** Project current & usage-based bills across 30 / 90 / 365-day horizons with tool-mix sliders and a six-lever optimisation diagnostic.
- **Business-unit attribution.** Eight BUs with colour-coded rollups and per-business-unit drilldowns.

## Architecture

```
data/*.csv / *.json          → adapters → canonical events (DuckDB)
                                                ↓
                              identity + pricing + billing modules
                                                ↓
                                FastAPI bootstrap → window.AEUF
                                                ↓
                                static HTML + JS (no framework)
                                                ↓
                                Plotly charts, Streamlit-free
```

| Layer | Where | Notes |
|---|---|---|
| Ingest | `src/aeuf/adapters/{copilot,claude_code}.py` | CSV→canonical, JSON→canonical |
| Schema | `src/aeuf/core/schema.py` | Single canonical event row, vendor-agnostic |
| Identity | `src/aeuf/core/identity.py` + `github_identity.py` | `users` table + SAML SSO email sync |
| Pricing | `src/aeuf/core/pricing.py` | LiteLLM-sourced rates + manual overrides + vendor discounts |
| Billing | `src/aeuf/core/billing.py` | Current vs usage-based bill, per-period config |
| UI | `design_app/server.py` + `design_app/static/` | FastAPI + vanilla JS |
| Infra | `infra/*.bicep`, `infra/deploy.sh`, `.github/workflows/deploy.yml` | Azure Container Apps |

For the canonical event schema, vendor caveats, and data-source provenance, see [`AGENTS.md`](AGENTS.md). For a short orientation when using an AI coding agent on this repo, see [`CLAUDE.md`](CLAUDE.md).

## Getting started (local)

```bash
# 1. Install
python -m venv .venv
.venv/bin/pip install -e '.[dev]'

# 2. Seed a demo DB (synthetic data) and serve, with auth bypassed for local dev
./scripts/run-local.sh
```

`run-local.sh` seeds `data/events.duckdb` from synthetic data on first run, then
serves on <http://localhost:3420/> with `AEUF_AUTH_BYPASS=1 AEUF_LOCAL_DEV=1` so
you can browse without an auth proxy in front. **Local evaluation only** — the
bypass refuses to engage in a deployed environment.

Prefer to run the steps yourself:

```bash
.venv/bin/python -m aeuf.tools.bulk_setup          # seed the demo DB
AEUF_AUTH_BYPASS=1 AEUF_LOCAL_DEV=1 \
  .venv/bin/python -m uvicorn design_app.server:app --host 0.0.0.0 --port 3420
.venv/bin/pytest -q                                # run the tests
```

`bulk_setup` is **required before the first `uvicorn` run** — the server creates
empty tables on startup but does not seed demo data, so skipping it yields a
blank dashboard. (`run-local.sh` already runs it for you.)

First-run seeding needs **internet**: it fetches a pinned LiteLLM price table
from `raw.githubusercontent.com` with no offline fallback. To seed offline, pass
a local copy: `python -m aeuf.tools.bulk_setup --litellm-source path/to/model_prices.json`.

Open <http://localhost:3420/>. The Enterprise overview is the landing page; pick a month from the period dropdown in the top nav. All configuration (env vars + config files) is documented in [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).

### Real data

Upload your Copilot CSV via **Upload → Copilot CSV**. The CSV must match GitHub's "Premium Request Usage Report" schema. After ingest the data is auto-attributed to users; assign BU and SSO email via **Admin → Users** or run a GitHub SAML sync via **Admin → Identity sync** (needs a PAT with `admin:org` or `read:enterprise`).

Once `users.email` is populated, run `python -m aeuf.tools.sync_practices --dry-run` to preview which users would be auto-stamped with a business unit via their Entra `department` (mapping in `data/department_to_practice.csv`). Drop `--dry-run` to apply. Manual business-unit assignments are never overwritten.

## Deploy to your own Azure

AEUF deploys to Azure Container Apps via Bicep. A step-by-step guide for a fresh
subscription — app registration, region, secrets, and the phased deploy — is in
[`docs/DEPLOY-AZURE.md`](docs/DEPLOY-AZURE.md); the infra reference is in
[`infra/README.md`](infra/README.md). Typical cost ≈ $45–50/month.

The deploy is **phased** (infra without auth → image build → infra with auth) to
sidestep the chicken-and-egg around Easy Auth redirect URIs and AcrPull RBAC
propagation. Trigger via `infra/deploy.sh` or push to `main` (GitHub Actions).

## Key concepts (read before changing pricing or forecast code)

1. **Inference cost ≠ billed cost.** Sum of `events.native_cost_usd` is what Microsoft/Anthropic pays the model providers, **not** what we pay them. Headline cards always show billed cost; inference cost is tooltip detail.
2. **Bill is pool-based, not per-row.** GitHub's usage-based model pools AIC entitlement across all seats — so a per-row "billable amount" is meaningless. Always compute via `compute_bill()`.
3. **Pool tiers change Sep 1, 2026.** Copilot Enterprise: 7,000 AICs/seat promo → 3,900 standard. `included_aics_for_period()` day-prorates across the tier change.
4. **GitHub's AIC count ≠ raw CSV total.** They filter suspended seats, internal SKUs, etc. For exact invoice match, paste their published `consumed_aics_override` per period.
5. **CSV doesn't expose IDE source.** Copilot CSV has `model` and our derived `agent_kind` (interactive / coding-agent / code-review / auto-routed) but not VS Code vs JetBrains vs CLI. Claude Code's `ccusage` JSON has no IDE field either.

## Repo layout

```
src/aeuf/                 Python package (importable, tested)
  ├─ adapters/            vendor ingest
  ├─ core/                schema, identity, pricing, billing, store, forecast
  │                       (forecast.py = Python-side projection; ported to JS in static/)
  └─ tools/bulk_setup.py  one-shot seed for fresh installs
design_app/               FastAPI server + static UI (the only UI)
  ├─ server.py            bootstrap + all API endpoints
  ├─ auth.py              Entra Easy Auth middleware
  └─ static/              HTML + JS + CSS (no build step)
infra/                    Bicep + deploy.sh + entra-setup.md
tests/                    pytest suite (400+ tests)
data/                     runtime data + seed configs (mostly gitignored)
docs/                     research notes, specs, configuration + deploy guides
.github/workflows/        CI/CD (validate on PR, deploy on main)
```

## Licence

MIT — see [`LICENSE`](LICENSE). © 2026 Insight Enterprises Australia Pty Ltd.
Third-party attributions are in [`NOTICE`](NOTICE).
