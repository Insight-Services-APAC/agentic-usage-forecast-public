# AEUF — Agentic Engineering Usage & Forecast

Cross-vendor usage + cost reconciliation for agentic dev tools.
Ingests GitHub Copilot CSV exports and Claude Code (`ccusage`) JSON, normalises
them against a single canonical event schema, and surfaces the **actual
enterprise bill** — both today's subscription model and the usage-based model
that takes effect on **2026-06-01** — for every vendor, business unit and user.

> **Status:** internal-use beta. Currently ingests Copilot + Claude Code. The
> Copilot billing reconciliation matches GitHub's official usage-based-billing
> calculator to the cent for our org. Anthropic's Claude Enterprise rates are
> placeholders pending CSM confirmation.

---

## What it does

- **Reconciles the bill.** Two parallel models per vendor, always shown:
  - **Current bill (subscription)** — `licence_count × monthly_fee × months`. Valid until 2026-06-01.
  - **Usage-based bill** — `licence_fee + max(0, consumed_AICs − pooled_allowance) × $0.01`. Live from 2026-06-01.
- **Per-period overrides.** When GitHub's billing engine applies filters the CSV doesn't surface, paste the official `consumed AICs` number from their calculator into `data/licenses.yaml` (or via Admin → Licences) and the dashboard matches their invoice exactly.
- **Cross-vendor user identity.** Pulls GitHub SAML SSO mappings (`login → email`) via GraphQL `samlIdentityProvider.externalIdentities`; same person across Copilot + Claude Code collapses to one canonical row.
- **Forecasts forward.** Project current & usage-based bills across 30 / 90 / 365-day horizons with tool-mix sliders and a six-lever optimisation diagnostic.
- **Business-unit attribution.** Eight BUs with colour-coded rollups and per-practice drilldowns.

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

For the canonical event schema, vendor caveats, and data-source provenance, see [`AGENTS.md`](AGENTS.md). For Claude-Code-specific notes and the project's tech-lead workflow, see [`CLAUDE.md`](CLAUDE.md) and [`.claude/CLAUDE.md`](.claude/CLAUDE.md).

## Getting started

```bash
# Setup
python -m venv .venv
.venv/bin/pip install -e '.[dev]' fastapi 'uvicorn[standard]' python-multipart jinja2

# Seed (synthetic data + practice catalogue + licence defaults)
.venv/bin/python -m aeuf.tools.bulk_setup

# Serve
.venv/bin/python -m uvicorn design_app.server:app --host 0.0.0.0 --port 3420

# Tests
.venv/bin/pytest -q
```

Open <http://localhost:3420/>. The Enterprise overview is the landing page; pick a month from the period dropdown in the top nav.

### Real data

Upload your Copilot CSV via **Upload → Copilot CSV**. The CSV must match GitHub's "Premium Request Usage Report" schema. After ingest the data is auto-attributed to users; assign BU and SSO email via **Admin → Users** or run a GitHub SAML sync via **Admin → Identity sync** (needs a PAT with `admin:org` or `read:enterprise`).

Once `users.email` is populated, run `python -m aeuf.tools.sync_practices --dry-run` to preview which users would be auto-stamped with a practice via their Entra `department` (mapping in `data/department_to_practice.csv`). Drop `--dry-run` to apply. Manual practice assignments are never overwritten.

## Deploy

Production runs on Azure Container Apps in `australiaeast`. End-to-end deploy + ops runbook in [`infra/README.md`](infra/README.md). Estimated monthly cost ≈ $45–50.

The deploy is **phased** (infra without auth → image build → infra with auth) to sidestep the chicken-and-egg around Easy Auth redirect URIs and AcrPull RBAC propagation. Trigger via `infra/deploy.sh` or push to `main` (GitHub Actions workflow).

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
  ├─ core/                schema, identity, pricing, billing, store
  ├─ dashboard/lib/       forecast logic (Python-side; ported to JS in static/)
  └─ tools/bulk_setup.py  one-shot seed for fresh installs
design_app/               FastAPI server + static UI (canonical UI)
  ├─ server.py            bootstrap + all API endpoints
  ├─ auth.py              Entra Easy Auth middleware
  └─ static/              HTML + JS + CSS (no build step)
infra/                    Bicep + deploy.sh + entra-setup.md
tests/                    pytest suite (120+ tests)
data/                     runtime data + seed configs (mostly gitignored)
docs/                     screenshots, research notes
.github/workflows/        CI/CD (validate on PR, deploy on main)
```

## Licence

Proprietary. © 2026 Insight Enterprises Australia Pty Ltd. All rights reserved.
Internal use only — see [`NOTICE`](NOTICE).
