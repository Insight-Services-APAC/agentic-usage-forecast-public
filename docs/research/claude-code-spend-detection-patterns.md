---
title: Claude Code spend — detection patterns and optimisation recommendations
type: research-pattern
status: draft
started: 2026-05-14
last_updated: 2026-05-14
applies_to: any Claude Code user with a `ccusage --json daily` export
tags: [claude-code, finops, prompt-caching, detection, optimisation]
---

# Claude Code spend — detection patterns and optimisation recommendations

A reusable framework for analysing a single user's Claude Code usage and producing a per-user diagnostic plus a ranked recommendation list. Designed to be runnable against any `ccusage --json daily` export ingested via AEUF's Claude Code adapter (`src/aeuf/adapters/claude_code.py`).

The framework answers two questions:

1. **Is this user's spend pattern healthy, or does it show specific pathologies** — cache bug, model over-reach, context bloat, TTL-driven cache churn?
2. **What optimisations apply to this user, and what is the expected savings range** for each?

## Why this exists

A naive "expensive month" report tells finance how much was spent. It doesn't tell them whether the spend was efficient. Two users with identical $5K monthly bills can have radically different optimisation potential — one is doing genuine heavy reasoning on Opus, the other is over-using Opus on tasks Sonnet would handle. Distinguishing them requires looking at the **shape** of the spend (token-class distribution, model mix, cache dynamics, daily variance), not just the total.

This note codifies the shape signatures we've observed and the optimisation recommendations they map to.

## Inputs the framework operates on

Per user, aggregated over a chosen time window (typically 30–60 days):

- The four token classes: `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_creation_tokens` — with per-token rates from the AEUF pricebook
- `native_cost_usd` per `(date, model)` — actual cost as reported by ccusage
- `model` distribution — share of cost on Opus vs Sonnet vs Haiku
- `event_date` series — daily spend variance

Everything below is derived from these. No session-level granularity is required for the v1 framework — the daily aggregate is sufficient for the diagnostics listed. Session-level detection (item 6 below) is noted as a future enhancement.

## Detection signals

### Signal 1 — Cache hit ratio
`cache_read_tokens / (input_tokens + cache_read_tokens)` per model, weighted by tokens.

| Band | Interpretation |
|---|---|
| <50% | Short-session usage (one-off API calls) or cache disabled. Caching benefit minimal. |
| 50–60% | Below the documented ~60% break-even threshold — cache-write premium (1.25×) isn't being amortised. |
| 60–80% | Typical production agentic workload (Vellum / Helicone benchmarks). |
| 74–84% | Well-tuned (ProjectDiscovery's published target after CLAUDE.md and session-structure restructuring). |
| 95%+ | Long-session heavy Claude Code use. **Top of spectrum — not pathology.** |

**Action**: ratio <60% with `cache_creation > input` → user has caching enabled but isn't getting reuse. Investigate prompt-prefix stability (tool definitions changing between turns, timestamps in system prompt, etc.).

### Signal 2 — Cache_creation vs cache_read balance
`cache_creation_tokens / cache_read_tokens`.

| Ratio | Interpretation |
|---|---|
| <0.05 | Healthy long-session reuse. Cache is amortising well. |
| 0.05–0.20 | Normal. Some churn from new context being added. |
| 0.20–0.50 | Cache writes barely amortising. Investigate TTL gaps (5-minute window) or prompt instability. |
| >0.50 | Pathological. Either the cache bug (e.g. v2.1.76 attestation drift), or sessions are too short to benefit. |

### Signal 3 — Token-class cost share
% of total cost in each of (input, output, cache_read, cache_creation).

| Profile | input | output | cache_read | cache_creation |
|---|---|---|---|---|
| **Heavy-cached (healthy)** | <1% | 5–15% | 60–85% | 5–15% |
| **Light-cached (short sessions / API user)** | 30–50% | 20–40% | 0–20% | 5–25% |
| **Pathological cache-bug** | >5% | varies | <30% | >25% |

The "heavy-cached healthy" profile is the dominant pattern for users with >$1K/month Claude Code spend. The shape itself isn't a problem — but high cache_read costs are still costs, and the optimisation levers (model routing, context discipline) still apply.

### Signal 4 — Model mix
Per-model share of `native_cost_usd`.

| Pattern | Reading |
|---|---|
| Opus > 70% AND Sonnet < 10% AND Haiku < 5% | Strong routing opportunity. User is reaching for Opus by default. |
| Opus 40–60%, Sonnet 30–50% | Routing is in active use. Look elsewhere for savings. |
| Opus < 30%, Sonnet > 50% | Mature routing. Optimisation must come from context/effort discipline. |
| Sonnet/Haiku > 80% with budget concerns | Quality may be capped — check whether Opus would help on specific task types. |

For Opus 4.7 vs Sonnet 4.6 at LiteLLM rates (May 2026):

| Token class | Opus 4.7 | Sonnet 4.6 | Ratio |
|---|---|---|---|
| input | $5.00 / MTok | $3.00 / MTok | Sonnet at 60% of Opus |
| output | $25.00 / MTok | $15.00 / MTok | 60% |
| cache_read | $0.50 / MTok | $0.30 / MTok | 60% |
| cache_creation | $6.25 / MTok | $3.75 / MTok | 60% |

So Sonnet is uniformly **40% cheaper** than Opus per token. Routing the right workload down a tier yields roughly that savings rate on the routed share.

### Signal 5 — Daily spend variance
Coefficient of variation `stddev(daily_native_cost) / mean(daily_native_cost)` over the window.

| CV | Pattern | TTL sensitivity |
|---|---|---|
| <0.5 | Smooth — continuous workflow | Low |
| 0.5–1.0 | Moderate burstiness | Moderate |
| >1.0 | Bursty — spike days surrounded by zeros | High (5-min TTL eats cache during gaps) |

Bursty users pay disproportionate cache_creation costs because each spike day rebuilds cache from cold. Anthropic's early-2026 TTL change from 60 min → 5 min inflated bills 30–60% for bursty workflows specifically.

### Signal 6 — Cost-per-turn trajectory (future — requires session-level data)
Within a single Claude Code session, cost per turn should DECLINE as cache accumulates.

**Healthy**: log-time decline, e.g. turn 1 = $0.40, turn 10 = $0.05, turn 50 = $0.02.

**Pathological** (cache bug e.g. v2.1.76): cost per turn stays constant or rises — cache writes happen but reads invalidate.

**Note**: requires raw JSONL ingestion, not the `ccusage --json daily` aggregate. A future AEUF adapter against `~/.claude/projects/**/*.jsonl` could surface this; for now, only inferable indirectly via cross-day `cache_creation / cache_read` trends.

## Optimisation recommendations, ranked by typical impact

### R1 — Model routing Opus → Sonnet/Haiku
**Estimated impact**: 25–40% of total spend, often more.

**Recommend when**: Opus share > 50% of cost AND total spend > $500/month.

**The change**: Default to Sonnet 4.6; reserve Opus 4.7 for genuine architectural reasoning, long-form code review, or hard debugging. Use Haiku 4.5 for lightweight edits, summaries, classification, formatting.

**Mechanism**: Sonnet is uniformly 40% cheaper per token than Opus; Haiku is roughly 80% cheaper. Published case studies report 40–60% blended-cost reduction from routing alone. The arithmetic: if 50% of Opus work can run on Sonnet, that share gets a 40% discount → 20% reduction in Opus spend. More aggressive routing (70% downgradeable) approaches 28%.

**Validation method**: A/B one week with Sonnet-default; measure cost-per-task and subjective quality. Decision in days, not months.

### R2 — Context discipline and aggressive /compact
**Estimated impact**: 10–20% of total spend for heavy-cached users.

**Recommend when**: `cache_read × cache_read_rate` > 50% of cost AND average daily cache_read > 100M tokens.

**The change**:
- Set `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=70` (compact at 70% context, vs default ~95%).
- Use `/compact` explicitly between sub-tasks.
- Deny-list `node_modules/`, `dist/`, `build/`, log dirs in `~/.claude/settings.json`.

**Mechanism**: every turn carries the cached context. A 30% context reduction yields roughly 30% reduction in cache_read cost, which for heavy users is most of the bill.

### R3 — 5-minute TTL awareness
**Estimated impact**: 10–25% for bursty users specifically.

**Recommend when**: Daily CV > 1.0 AND cache_creation share > 15%.

**The change**: be aware that gaps > 5 min between requests invalidate cache. For long-running tasks, keep the session active with periodic small turns. For genuinely intermittent work, accept the cache_creation cost rather than gaming the TTL.

**Mechanism**: reduces unnecessary cache writes. Note: this is awareness-driven, not a config change — it requires the user to understand session cadence.

### R4 — Output filtering at the tool boundary
**Estimated impact**: 5–10% of total spend.

**Recommend when**: Any user with > $500/month spend, especially if cache_creation share > 10%.

**The change**:
- `BASH_MAX_OUTPUT_LENGTH=20000`
- `MAX_MCP_OUTPUT_TOKENS=8000`
- Pre-filter logs before sending to Claude (e.g. `pnpm test 2>&1 | grep -A 5 -E "FAIL|ERROR" | head -120`).

**Mechanism**: tool outputs are cached as context. Bloated outputs bloat cache_creation AND subsequent cache_read on every following turn.

### R5 — Effort level and thinking discipline
**Estimated impact**: 5–10%.

**Recommend when**: High Opus share with routine workload (mixed task complexity).

**The change**:
- `/effort low` or `/effort medium` for routine tasks.
- `CLAUDE_CODE_DISABLE_THINKING=1` for non-reasoning work.

**Mechanism**: thinking tokens count as output. `xhigh` effort multiplies output spend on simple tasks where the reasoning isn't load-bearing.

### R6 — /clear between unrelated tasks
**Estimated impact**: Varies; can be substantial for users who chain unrelated tasks in one session.

**Recommend when**: Always recommend the habit; can't size impact from daily aggregates.

**The change**: `/clear` between task switches.

**Mechanism**: stops carrying irrelevant prior context into a new task's cache.

## Pathology detection — when caching is BROKEN

Heuristics for the v2.1.76-style cache bug or similar invalidation issue:

| Symptom | Threshold |
|---|---|
| `cache_creation / cache_read > 0.30` | Cache writes barely amortising |
| `input share > 5%` on a heavy user | Cache reads should make input share trivial |
| Cost-per-token-volume rising week-over-week with stable workload | Per-week comparison flag |
| Sudden spend spike with no usage change | Compare cost-per-MTok across weeks |

**Triage**: combine two or more symptoms before flagging. A single symptom in isolation can be explained by usage-pattern changes.

**Action**: tell the user to (a) check Claude Code version (`claude --version`), (b) try pinning to a known-good version, (c) report to Anthropic if pattern persists across versions.

## Worked example — heavy single-user profile, May 2026

A real anonymised profile observed during AEUF validation:

| Metric | Value | Diagnostic |
|---|---|---|
| Total spend, 2 months | $11,243 | Heavy individual user |
| Models used | 99% Opus 4.6+4.7 · 0.7% Sonnet · 0.3% Haiku | Strong routing opportunity (Signal 4) |
| Cache hit ratio | ~100% on Opus, 99.79% on Haiku | Excellent — top of spectrum (Signal 1) |
| `cache_creation / cache_read` | 0.012 on Opus 4.7 | Healthy, well-amortised (Signal 2) |
| Token-class cost share | input 0.03% · output 6.8% · cache_read 81.6% · cache_create 11.6% | Heavy-cached healthy profile (Signal 3) |
| Daily CV | ≈1.8 | Bursty — TTL change matters (Signal 5) |
| Top recommendations, ranked | R1 (routing) · R2 (/compact) · R4 (output filtering) · R3 (TTL awareness) | Estimated 30–50% savings |

**Verdict**: not pathology; this user's caching is optimal. The optimisation opportunity sits entirely in **what work is sent to Opus** (R1) and **how large the context Opus is reasoning over** (R2). The user could realistically reduce spend by **$1,700–2,800/month** without changing what work gets done — almost all of it sitting in R1.

## Implications for the AEUF forecast model

Patterns from this analysis that affect forecast accuracy:

1. **The four token classes are unequal-weight features.** For heavy users, `cache_read × cache_read_rate` is 60–85% of cost. An input+output-only forecast model misestimates by 5–10×. The per-(agent_kind, model) cost function MUST sum all four classes.
2. **Model mix is the primary variance driver across users.** Opus vs Sonnet is a 1.67× per-token rate difference. The forecast's per-user "Opus share" parameter is more sensitive than user count or total tokens. Default assumption matters a lot.
3. **Daily variance (burstiness) affects cache_creation share.** A "session cadence" parameter is needed in v2 of the forecast. For v1 we can ignore it as long as we report uncertainty bands that admit this missing variable.
4. **The "shift workload between tools" simulator's killer feature is model-routing what-if** within Claude Code, not vendor-shift between Copilot and Claude Code. The 40-60% savings range from routing dominates any cross-vendor migration story. Build the routing what-if first.

## Operationalisation — what AEUF needs to compute these signals automatically

For a v2 of the dashboard, generating this diagnostic per user requires:

| Signal | SQL shape against the canonical events table |
|---|---|
| Cache hit ratio | `SUM(cache_read_tokens) / NULLIF(SUM(input_tokens + cache_read_tokens), 0)` per (actor_id, model) |
| Cache_creation/read ratio | `SUM(cache_creation_tokens) / NULLIF(SUM(cache_read_tokens), 0)` per (actor_id, model) |
| Token-class cost share | Four `SUM(tokens × rate) / SUM(native_cost_usd)` queries, joined to `pricing` table |
| Model mix | `SUM(native_cost_usd) GROUP BY model` per actor_id |
| Daily CV | `STDDEV(daily_cost) / NULLIF(AVG(daily_cost), 0)` after grouping by event_date |

Each recommendation in §Optimisation maps to a boolean derived from these signals. A dashboard panel can run all of these against any actor_id and produce a per-user "report card" — exactly the "detection shape" this note describes.

## Open questions

- **Session-level cost-per-turn trajectory** requires JSONL access (not `ccusage daily --json`). A future adapter against `~/.claude/projects/**/*.jsonl` would enable Signal 6.
- **Longitudinal drift** — how does a user's pattern shift over time as they discover optimisations? Need 6+ months of data per user to characterise.
- **Genuine reasoning need vs habit** — how much of observed Opus over-use is real (the task genuinely needed Opus) vs habit? Heuristics won't answer this; need either A/B data per task type or user-reported quality scoring.
- **Cache bug version-detection at scale** — across a population of users, can we detect a specific Claude Code version producing pathological patterns? Probably yes, given the canonical schema has the data and a small version field could be added to the Claude Code adapter via session metadata.
- **Copilot equivalent of this framework** — Copilot doesn't expose token granularity, so most of these signals don't have analogues. The model-routing recommendation (use cheaper models for routine work) still applies, but the diagnostic must be inferred from request-volume × per-request cost rather than from token shape.

## Sources

- [Pricing — Claude API Docs](https://platform.claude.com/docs/en/about-claude/pricing)
- [Prompt caching — Claude API Docs](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
- [Manage costs effectively — Claude Code Docs](https://code.claude.com/docs/en/costs)
- [Claude Opus 4.7 — what's new (Anthropic)](https://platform.claude.com/docs/en/about-claude/models/whats-new-claude-4-7)
- [Claude Code Pricing 2026 (Finout)](https://www.finout.io/blog/claude-code-pricing-2026)
- [Claude Opus 4.7 Pricing — the real cost story (Finout)](https://www.finout.io/blog/claude-opus-4.7-pricing-the-real-cost-story-behind-the-unchanged-price-tag)
- [Claude API Cache Pricing 2026 (TokenMix)](https://tokenmix.ai/blog/claude-api-cache-pricing)
- [Claude Code Token Caching — 5-Hour Quota deep-dive (Barazany)](https://barazany.dev/blog/claude-code-token-caching)
- [Claude Prompt Caching 2026 — 5-Minute TTL change (DEV.to)](https://dev.to/whoffagents/claude-prompt-caching-in-2026-the-5-minute-ttl-change-thats-costing-you-money-4363)
- [How We Cut Claude Code Costs 70% (Branch8)](https://branch8.com/posts/claude-code-token-limits-cost-optimization-apac-teams)
- [Why Claude Code Burns Through Tokens — Cache Bug analysis (SmartScope)](https://smartscope.blog/en/blog/claude-code-token-consumption-cache-bug/)
- [Don't Break the Cache — long-horizon agentic tasks (arXiv 2601.06007v2)](https://arxiv.org/html/2601.06007v2)
- [How We Cut LLM Costs 59% With Prompt Caching (ProjectDiscovery)](https://projectdiscovery.io/blog/how-we-cut-llm-cost-with-prompt-caching)
- [23 Tips for Smart Claude Code Token Saving (Analytics Vidhya)](https://www.analyticsvidhya.com/blog/2026/05/tips-for-claude-code-token-saving/)
- [Claude Opus 4.7 Best Practices for Claude Code (ClaudeFast)](https://claudefa.st/blog/guide/development/opus-4-7-best-practices)

## Related AEUF files

- `src/aeuf/adapters/claude_code.py` — ingest the ccusage JSON these signals are computed against
- `src/aeuf/core/pricing.py` — LiteLLM-sourced per-token rates required for token-class cost share
- `src/aeuf/core/normalise.py` — recompute cost from tokens × rates so the framework can re-cost a workload at hypothetical rates (e.g. "what if we re-routed to Sonnet?")
- (future) `src/aeuf/forecast/shift.py` — the workload-shift simulator that will operationalise R1's "model routing what-if"
