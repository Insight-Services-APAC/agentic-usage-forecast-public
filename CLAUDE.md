# CLAUDE.md — orientation for AI coding agents on AEUF

Read `AGENTS.md` first. It is the canonical, vendor-neutral project reference
(schema, adapters, pricing, billing, forecast). This file is a thin overlay with
a few shortcuts and hard-won caveats that save you a wrong turn. It is written
for Claude Code but applies to any AI coding agent working in this repo.

## Domain shortcuts

- **"the export"** — the GitHub Copilot enterprise billing CSV. Sample: `data/synthetic.csv`.
- **"ccusage"** — `https://github.com/ryoppippi/ccusage`, an offline reader of Claude
  Code's local JSONL logs. AGENTS.md §Data sources documents the JSON schema, the
  dedup/merge invariant, the synthetic-cost caveat, and the LiteLLM pricing source —
  read it before touching the Claude Code adapter.
- **"the canonical event"** — the unified row in `src/aeuf/core/schema.py`. Both adapters target it.
- **"the pricebook"** — LiteLLM-derived `(vendor, model) → rates` table. See `src/aeuf/core/pricing.py`.
- **"the simulator" / "the forecaster"** — `src/aeuf/core/forecast.py` (tool-mix + R1–R6
  projection), mirrored as `design_app/static/assets/forecast.js` and surfaced on
  `design_app/static/forecaster.html`. The UI is `design_app/` only — the old Streamlit
  dashboard was retired Jun 2026.

## Known caveats (do not rediscover)

- The synthetic Copilot dataset (`data/synthetic.csv`) has a **uniform** `aic_quantity / quantity`
  multiplier (~3.4) across every model. Real Copilot data will not. Do not calibrate per-model
  behaviour from the synthetic file — only validate that the *schema* and *pipeline* work.
- `aic_*` column semantics are documented in `AGENTS.md` §Data sources: GitHub bills the
  `quantity` (ai-credits) column; `aic_quantity` is the ~22%-higher **compute view**, NOT the
  billable number. Use `quantity` for billing/overage; `aic_gross_amount` (= `native_cost_usd`)
  stays the cross-vendor inference-cost diagnostic. Label any output that uses these columns
  with which view it represents.
- ccusage cost for Max/Pro subscribers is **synthetic API-equivalent**, not what was actually
  paid Anthropic. Always disclose this in dashboards and reports.
- ccusage's per-class tiered pricing uses a hard-coded 200k threshold per token class. A request
  with 150k input + 150k output **does not** trigger tiered pricing. Mirror this in the pricebook.
- ccusage exports do not contain a user identity — attribution is external (supplied at upload
  time). Never assume a `username`-style field in the JSON.

## Working with the data

- **Don't load the full CSV in pandas** if a DuckDB SQL query suffices. DuckDB reads CSV natively
  and is dramatically faster on the 10M+ row exports seen in production.
- **Don't assume `username` is unique** across orgs — always group by `(organization, username)`.
- **`quantity` is fractional** — premium-request / ai-credit equivalents, not call counts. Never round.
- **Model name strings are vendor-native** — never rename or canonicalise the string itself. Bridge
  via the pricebook (`claude-sonnet-4-20250514` ↔ `Claude Sonnet 4.6`).
- **Date filters in DuckDB** want `DATE '2026-04-01'`, not strings. Cast at the boundary.

## Conventions worth remembering

These are spelled out fully in `AGENTS.md` §Quality gate; the ones easiest to forget:

- **New adapter columns** → regenerate the canonical schema docstring **and** update
  `AGENTS.md` §Canonical event schema in the same change.
- **Dashboard panels surfacing a derived/synthetic cost** (ccusage Max cost, normalised cost,
  billing estimates) → add a one-line provenance footnote describing the derivation.
- **Forecast smoke test** must hold: when the forecast period equals the observed period and
  inputs equal observed values, projected totals match historical within 1%.
