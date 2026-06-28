---
title: AEUF — Agentic Engineering Usage & Forecast
---

# AEUF — Agentic Engineering Usage & Forecast

**Cross-vendor usage, cost reconciliation, and forecasting for agentic developer
tools** — GitHub Copilot and Claude Code. AEUF ingests each vendor's usage
export, normalises it onto one canonical event schema, reconciles the **actual
enterprise bill** (subscription and usage-based), attributes spend to people and
business units, and forecasts forward under tool-mix and optimisation scenarios.

> **Provided as-is, MIT-licensed, unsupported.** Help is best-effort via GitHub
> issues. **You are responsible for validating that it meets your needs** —
> especially the billing figures, and especially if you connect it to your
> GitHub enterprise via a personal access token. See
> [`SUPPORT.md`](https://github.com/Insight-Services-APAC/agentic-usage-forecast-public/blob/main/SUPPORT.md).

## What it looks like

[![Enterprise overview](img/enterprise.png)](img/enterprise.png)
[![Cost forecaster](img/forecaster.png)](img/forecaster.png)

_All figures shown are from the bundled **synthetic** demo dataset._

## What it does

- **Reconciles the actual bill** per vendor — today's subscription model and the
  usage-based model — and can match the vendor's own calculator via per-period
  overrides.
- **Cross-vendor identity** — one person across Copilot + Claude Code collapses
  to a single row, keyed on SSO email.
- **Business-unit attribution** with colour-coded per-practice rollups.
- **Forecaster** — project 30 / 90 / 365-day spend with a tool-mix slider and six
  optimisation levers (model routing, context discipline, cache awareness, …).

## Run it locally

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
./scripts/run-local.sh          # seeds a synthetic demo DB and serves on :3420
```

Open <http://localhost:3420/>.

## Deploy to your own Azure

Azure Container Apps via Bicep. See the **[deploy guide](DEPLOY-AZURE.md)** and
the **[configuration reference](CONFIGURATION.md)**.

## More

- [README](https://github.com/Insight-Services-APAC/agentic-usage-forecast-public#readme) — quickstart + overview
- [AGENTS.md](https://github.com/Insight-Services-APAC/agentic-usage-forecast-public/blob/main/AGENTS.md) — canonical technical reference (schema, adapters, billing, forecast)
- [Configuration](CONFIGURATION.md) · [Deploy to Azure](DEPLOY-AZURE.md) · [Support](https://github.com/Insight-Services-APAC/agentic-usage-forecast-public/blob/main/SUPPORT.md)
