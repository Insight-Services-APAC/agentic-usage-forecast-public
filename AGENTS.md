# AGENTS.md — Agentic Engineering Usage & Forecast (AEUF)

Enterprise tooling for ingesting, normalising, analysing, and forecasting the cost of agentic developer tools (GitHub Copilot, Claude Code, future). Outputs a dashboard and a what-if simulator for shifting workload between tools.

## Project purpose

Finance and engineering leaders cannot currently compare like-for-like across agentic dev tools because each vendor reports usage in its own unit (Copilot in "premium request equivalents", Claude Code in token classes). AEUF:

1. Ingests vendor-native exports.
2. Lifts them onto a **canonical event schema**.
3. Recomputes cost from a single pricebook so cross-vendor comparisons are apples-to-apples.
4. Learns the historical interaction-mix pattern.
5. Projects forward by `users × agents/user × interactions × per-interaction cost`.
6. Simulates "what if we shift X% of workload from tool A to tool B".

## Data sources

### 1. GitHub Copilot enterprise billing CSV

Sample: `data/synthetic.csv` (108,046 rows · April 2026 · 1,976 synthetic users · 10 orgs · 14 cost centres).

**Granularity**: one row per `(date, username, product, sku, model)`. Median 2 rows/user/day.

**Columns** (17):

| Column | Notes |
|---|---|
| `date` | ISO date, UTC. |
| `username` | Vendor-native ID. Not unique across `organization` — always group by both. |
| `product` | `copilot` (97.6%), `spark` (rare). |
| `sku` | `copilot_premium_request`, `coding_agent_premium_request`, `coding_agent_ai_credit`, `spark_premium_request`. |
| `model` | Vendor-native name (25+ distinct). Includes special models (`Code Review model`, `Coding Agent model`) and auto-routed (`Auto: …`). |
| `quantity` | Premium-request equivalents. **Fractional** — never round. |
| `unit_type` | Always `requests` in this export. |
| `applied_cost_per_quantity` | Effectively constant at $0.04 (the overage rate). |
| `gross_amount` | `quantity × applied_cost_per_quantity` — the **retail** cost view. |
| `discount_amount` | Entitlement coverage. In sample, covers 97.2% of rows. |
| `net_amount` | What the enterprise actually pays for that row (overage). |
| `exceeds_quota` | Boolean. ~3% of rows in sample. |
| `total_monthly_quota` | License tier: 0, 300, or 1000. |
| `organization` | Often null. |
| `cost_center_name` | Often null. |
| `aic_quantity`, `aic_gross_amount` | **Second cost view** — see below. |

**The dual-cost shape (most important detail)**:

| View | Formula | Interpretation |
|---|---|---|
| Retail | `quantity × $0.04 = gross_amount` | What GitHub bills the enterprise. Hides model economics behind a flat per-request rate. |
| AIC | `aic_quantity × (rate) = aic_gross_amount` | Underlying token-driven cost. ~3.4× the request count and ~0.85× the gross dollars in synthetic data. |

**`aic_*` semantics are unverified**. Two interpretations to keep in mind until confirmed against real data:

- **A. Wholesale view.** `aic_*` is what GitHub pays the model provider; gross − aic ≈ Copilot margin.
- **B. Compute-credit view.** `aic_quantity` is the "AI compute" unit Copilot uses internally for capacity planning; the relationship to provider invoices is indirect.

Tag any forecast output that uses these columns with the active interpretation so consumers can read the numbers correctly.

**Synthetic-data caveat**: in `data/synthetic.csv` the `aic_quantity / quantity` ratio is uniform (~3.4) across every model. Real Copilot data should not be. Do not calibrate per-model economics from the synthetic file.

### 2. Claude Code via `ccusage --json` (per user)

Source: `https://github.com/ryoppippi/ccusage`. Each user runs `ccusage daily --json` (or `monthly`, `session`, etc.) on their own machine; the resulting JSON is uploaded to AEUF.

**ccusage is an offline reader** of `~/.claude/projects/<slug>/<uuid>.jsonl` — there is no Anthropic per-user usage API for Max/Pro subscribers. ccusage joins token counts against the LiteLLM public pricing dataset to compute cost.

**JSON shape (illustrative for `daily`)**:

```jsonc
{
  "daily": [
    {
      "date": "2026-05-13",
      "inputTokens": 12345,
      "outputTokens": 6789,
      "cacheCreationTokens": 1024,
      "cacheReadTokens": 512,
      "totalCost": 1.2345,
      "modelsUsed": ["claude-sonnet-4-20250514", "claude-opus-4-20250514"],
      "modelBreakdowns": [
        {
          "modelName": "claude-sonnet-4-20250514",
          "inputTokens": ..., "outputTokens": ...,
          "cacheCreationTokens": ..., "cacheReadTokens": ...,
          "cost": ...
        }
      ],
      "project": "<slug-if-grouped>"
    }
  ],
  "totals": { "...": "..." }
}
```

**Important properties**:

- **Four billable token classes**: input, output, `cache_creation_input`, `cache_read_input`. All four priced separately.
- **No `username` field**. User attribution is external — by upload metadata or filename convention.
- **`totalCost` is synthetic API-equivalent**, not what a Max/Pro user actually paid Anthropic. Disclose this in dashboards.
- **Project name** is the encoded working directory slug, e.g. `-Users-vmv-workspace-aeuf`. Useful as a grouping dimension but not for cross-user joins.
- Model names are Anthropic-native (`claude-sonnet-4-20250514`) — different from the human-readable forms in the Copilot CSV (`Claude Sonnet 4.6`). The pricebook must bridge both.

## Canonical event schema

One row per (date, actor, vendor, product, model, sku-or-agent-kind):

```
event_date            DATE        UTC
actor_id              TEXT        normalised user identity
org                   TEXT        nullable
cost_center           TEXT        nullable
vendor                TEXT        'copilot' | 'claude-code' | ...
product               TEXT        vendor-native product label
agent_kind            TEXT        'interactive' | 'coding-agent' | 'code-review' | 'auto-routed' (extensible per vendor)
model                 TEXT        vendor-native model name
sku                   TEXT        nullable (Copilot-only)
quantity_requests     DOUBLE      nullable (Copilot)
input_tokens          BIGINT      nullable (Claude Code)
output_tokens         BIGINT      nullable (Claude Code)
cache_read_tokens     BIGINT      nullable (Claude Code)
cache_creation_tokens BIGINT      nullable (Claude Code)
native_cost_usd       DOUBLE      vendor-reported cost (aic_gross_amount or ccusage cost)
normalised_cost_usd   DOUBLE      recomputed from canonical pricebook
quota_tier            INTEGER     nullable
exceeds_quota         BOOLEAN     nullable
source                TEXT        ingestion run identifier
source_row_hash       TEXT        for dedup / idempotency
```

Token columns are null for Copilot rows; `quantity_requests` is null for Claude Code rows. `normalised_cost_usd` is always populated.

## Pricebook

DuckDB sibling table `pricing` keyed by `(vendor, model)`. Source: LiteLLM's public `model_prices_and_context_window.json` (same as ccusage). Each row stores the four per-token rates plus a `cost_per_request` slot for future Copilot calibration, the matched LiteLLM key, and provenance (`source`, `fetched_at`).

**Matching**: exact → slugified-exact → vendor-flavoured prefix scan (`anthropic/`, `openai/`, `azure/`, `github_copilot/`) → bidirectional substring fallback. Skips known-unpriceable Copilot meta-models (`Code Review model`, `Coding Agent model`, `Auto: …`). Anything still unmatched is recorded with null rates and surfaces in `pricing missing` ranked by spend.

**v1 scope (intentionally narrow)**: flat per-token rates only — no time-varying pricing, no Anthropic 200k tiered rates, no fast-mode speed multiplier. Add when calibration data demands them.

## Normalise step

`aeuf.core.normalise` runs three SQL passes against the events table:

1. Reset `normalised_cost_usd = NULL` (so stale values get cleared when pricing changes).
2. For Claude-Code-style rows (token counts present and pricing matched): `normalised_cost_usd = Σ tokens × rate` over the four token classes.
3. For Copilot-style rows (`quantity_requests` not null): `normalised_cost_usd = native_cost_usd` passthrough. The honest alternative is null; we lack tokens on Copilot rows so cannot recompute. Passthrough preserves cross-vendor totals at the cost of conflating views — flagged in `normalise.py`.

## Forecast model

```
projected_cost(t)
  = forecasted_users(t)
  × active_ratio(t)
  × agents_per_active_user(t)               ← assumption
  × interactions_per_agent_per_day(t)        ← learned from historical pattern
  × Σ_(agent_kind, model) mix_share × per_interaction_cost(agent_kind, model)
```

Workload-shift simulation = change the `mix_share` distribution and re-evaluate. Per-(agent_kind, model) cost is read from the pricebook; the mix-share matrix is the dial the user moves in the dashboard.

## Architecture (planned — repo currently has only the sample CSV)

```
aeuf/
├── data/
│   ├── copilot/             # *.csv enterprise exports (gitignored except sample)
│   ├── claude_code/         # *.json from ccusage per user
│   └── synthetic.csv        # current sample
├── docs/                    # design notes, ADRs
├── src/aeuf/
│   ├── adapters/
│   │   ├── copilot.py       # CSV → canonical events
│   │   └── claude_code.py   # ccusage JSON → canonical events
│   ├── core/
│   │   ├── schema.py        # canonical event schema + DuckDB DDL + validation
│   │   ├── store.py         # DuckDB connect / ensure_events_schema / insert_events
│   │   ├── pricing.py       # LiteLLM fetch + matcher + pricing table + missing report
│   │   └── normalise.py     # SQL UPDATE: events × pricing → normalised_cost_usd
│   ├── forecast/
│   │   ├── pattern.py       # learn historical mix-share + interactions/agent
│   │   ├── simulator.py     # forward projection
│   │   └── shift.py         # workload-shift what-ifs
│   └── dashboard/
│       └── app.py           # Streamlit entry point
├── tests/
│   └── fixtures/            # small CSV/JSON samples
├── pyproject.toml
└── AGENTS.md / CLAUDE.md
```

## Stack

- **Python 3.11+** with `pandas`, `duckdb`, `streamlit`, `pydantic`, `pytest`, `ruff`.
- **DuckDB** as the analytical store — file-backed `events.duckdb`, reads CSV natively, scales to tens of millions of rows on a laptop.
- **Streamlit** for the dashboard/simulator — fastest path to interactive Python UI.
- No Node, no TypeScript, no SPA — keep the surface small.

## Commands

```bash
# Environment (one-time)
python -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'

# Ingest
python -m aeuf.adapters.copilot data/copilot/<file>.csv --db data/events.duckdb
python -m aeuf.adapters.claude_code data/claude_code/<user>.json --actor <id> --db data/events.duckdb

# Refresh pricebook (live from LiteLLM, or pin to a local snapshot)
python -m aeuf.core.pricing --db data/events.duckdb refresh
python -m aeuf.core.pricing --db data/events.duckdb refresh --source path/to/litellm.json

# Report models with no LiteLLM match, ranked by spend
python -m aeuf.core.pricing --db data/events.duckdb missing

# Recompute normalised_cost_usd on events from the current pricebook
python -m aeuf.core.normalise --db data/events.duckdb

# Dashboard / simulator (bind to 0.0.0.0 so port-forwarding from host works)
streamlit run src/aeuf/dashboard/app.py --server.address 0.0.0.0 --server.port 3420

# Tests / lint / typecheck
pytest
ruff check .
ruff format --check .
```

## Conventions

- **Currency**: always USD, `DOUBLE` in storage, display to 4dp where precision matters (per-row costs are sub-cent), 2dp in aggregate reports.
- **Dates**: `DATE` in DuckDB, ISO `YYYY-MM-DD` in JSON, UTC throughout. ccusage timezone defaults to system; always pass `--timezone UTC` when collecting from users.
- **Token counts**: `BIGINT`. They genuinely can be very large.
- **Model names**: keep vendor-native — never rename or normalise the string. The pricebook bridges (`claude-sonnet-4-20250514` ↔ `Claude Sonnet 4.6`).
- **Idempotency**: every adapter row computes a stable `source_row_hash`; re-ingestion of the same file is a no-op.
- **Tests**: pytest with fixtures under `tests/fixtures/`. Adapter tests check (input → canonical row) shape. Pricing math is tested separately against known LiteLLM snapshots.
- **No premature abstraction**: two adapters is two adapters, not a plugin framework. Add the third adapter when the third vendor lands.
- **Comments**: explain WHY (e.g., the `aic_*` interpretation pinning), not WHAT — the canonical schema is self-documenting.

## Open questions (track in `docs/decisions/`)

- `aic_*` semantics: confirm wholesale vs compute-credit interpretation against a real Copilot export.
- Pricebook policy: pin LiteLLM by commit (reproducible) or fetch live (current). Probably pin per ingest run.
- User attribution for ccusage JSON: upload metadata, filename convention (`<user>.json`), or embed via an upload form.
- Forecast horizon defaults (12 months? 24?) and confidence-interval treatment.
- Whether to surface `native_cost_usd` and `normalised_cost_usd` side-by-side in the dashboard, or hide native behind a debug toggle.

## Quality gate (project-specific, additive to repo-wide Tech Lead checklist)

Before any PR:

1. **Adapters**: round-trip fixture → canonical schema, no missing required columns, no token columns populated for Copilot rows or vice-versa.
2. **Pricebook**: every model present in either dataset has either a price or an explicit `null` with a stub-cost flag. CI publishes a missing-price report.
3. **Forecast smoke test**: when the "forecast period" equals the observed period and assumption inputs equal observed values, projected totals match historical totals within 1% (no-arbitrage sanity check).
4. **Disclosure**: any dashboard panel that surfaces a synthetic/derived cost (ccusage Max-subscription cost, normalised cost) carries a footnote describing the derivation.
