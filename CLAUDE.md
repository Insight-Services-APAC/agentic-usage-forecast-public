# CLAUDE.md — Claude-specific notes for AEUF

Read `AGENTS.md` first. It is the canonical project reference and is vendor-neutral.

This file is a thin overlay for Claude Code. It assumes you already have:

- `~/.claude/CLAUDE.md` — global defaults (collaboration style, tool usage, review skills).
- `.claude/CLAUDE.md` — auto-managed Tech Lead role (workflow, dispatch-worker, quality gates).

## Domain shortcuts

- **"the export"** — the GitHub Copilot enterprise billing CSV. Sample: `data/synthetic.csv`.
- **"ccusage"** — `https://github.com/ryoppippi/ccusage`. Before designing or touching the Claude Code adapter, read the vault note:
  ```
  docs-lookup show 'docs/31-Technical-Patterns/llm/ccusage-claude-code-usage-analysis.md'
  ```
  It documents the JSONL schema, dedup invariant, cost modes, and the LiteLLM pricing source.
- **"the canonical event"** — the unified row in `src/aeuf/core/schema.py`. Both adapters target it.
- **"the pricebook"** — LiteLLM-derived `(vendor, model, date) → rates` table. See `src/aeuf/core/pricing.py`.
- **"the simulator"** — the forecaster: `src/aeuf/core/forecast.py` (tool-mix + R1–R6 projection), mirrored as `design_app/static/assets/forecast.js` and surfaced on `design_app/static/forecaster.html`. (The UI is `design_app/` only — the old Streamlit dashboard was retired Jun 2026.)

## Known caveats (do not rediscover)

- The synthetic Copilot dataset has a **uniform** `aic_quantity / quantity` multiplier (~3.4) across every model. Real Copilot data will not. Do not calibrate per-model behaviour from `data/synthetic.csv` — only validate that the *schema* and *pipeline* work.
- `aic_*` column semantics are **unverified**. Two interpretations are documented in `AGENTS.md` §Data sources. Label any output that uses these columns with the active interpretation.
- ccusage cost for Max/Pro subscribers is **synthetic API-equivalent**, not what was actually paid Anthropic. Always disclose this in dashboards and reports.
- ccusage's per-class tiered pricing uses a hard-coded 200k threshold per token class. A request with 150k input + 150k output **does not** trigger tiered pricing. Mirror this behaviour in our pricebook.
- ccusage exports do not contain a user identity — attribution is external. Never assume `username`-style fields in the JSON.

## Before non-trivial work

Run a vault check before designing anything around pricing, token economics, or forecasting. The cheapest wrong turn is rebuilding something the vault already documents:

```
docs-lookup search '<2-3 keywords>'
docs-lookup files --zone docs
```

If you find a high-similarity hit, cite it in your proposal so the user can see what already exists.

## Subagent picks

- **`Explore`** — when looking for where a model name, column, or pricing key flows through the codebase. Stays read-only and protects context.
- **`Plan`** — before any change to the forecast model or the canonical schema. The assumption stack is easy to break; a written plan helps.
- **`Agent` (general-purpose)** — for cross-cutting refactors when two adapters need to move in lockstep.
- **`/vault-adversarial-review`** — required twice per epic before PR per the Tech Lead role. Both rounds must be evaluated and acted on.

## Working with the data

- **Don't load the full CSV in pandas** if a DuckDB SQL query suffices. DuckDB reads CSV natively and is dramatically faster on the 10M+ row exports we'll see in production.
- **Don't assume `username` is unique** across orgs — always group by `(organization, username)`.
- **`quantity` is fractional** — premium-request equivalents, not call counts. Never round.
- **Model name strings are vendor-native** — never rename or canonicalise the string itself. Bridge via the pricebook.
- **Date filters in DuckDB** want `DATE '2026-04-01'`, not strings. Cast at the boundary.

## Tech-Lead quality gate, project-specific additions

In addition to the workflow in `.claude/CLAUDE.md`:

- **New adapter columns** → regenerate the canonical schema docstring and update `AGENTS.md` §Canonical event schema in the same PR.
- **Pricebook updates** → include the LiteLLM commit hash in the PR description.
- **Forecast logic changes** → include before/after totals on the synthetic dataset in the PR body so the reviewer can see the impact.
- **Dashboard panels surfacing derived cost** → every such panel needs a one-line provenance footnote (which cost view, which pricebook commit).

## When to capture a lesson

If you discover something that future agents on this project would want to know — e.g., a non-obvious vendor quirk, a calibration trap, an assumption that turned out wrong — capture it immediately:

```
/lesson <one or two sentences with the insight and why it matters>
```

The librarian curates these into vault patterns. Don't wait until session end.

## When to stop and ask

Per `.claude/CLAUDE.md` Autonomous Execution Mode, stop and ask the user for:

- Ambiguous forecast assumptions (e.g., default `agents_per_user`, growth curve shape).
- Decisions about which cost view to surface by default (retail / AIC / normalised).
- Confirmation of `aic_*` semantics once a real export lands.
- Any change to the project's external contract (CSV schema expectations, JSON upload format).
