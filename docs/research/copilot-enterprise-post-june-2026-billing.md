# GitHub Copilot Enterprise — Post-2026-06-01 Billing Model

**Status:** Research synthesised 2026-05-24 from official GitHub docs, blog, and discussions. Citations at bottom. This is the source-of-truth for the AEUF billing engine's post-June behaviour.

## Headline

**Premium requests are gone.** From 2026-06-01, Copilot Enterprise (and Business) moves from per-user 1000-PRU quota + $0.04/request overage to **token-metered "GitHub AI Credits" with org-level pooling**.

| Aspect | Pre-2026-06-01 (today) | Post-2026-06-01 |
|---|---|---|
| Unit | Premium request | Token (input + output + cached) |
| Per-user quota | 1000 requests/month (per-user) | None |
| Allotment | n/a | $39/user/month in AI Credits, **pooled org-wide** |
| Overage rate | $0.04/request | Per-model token rate from published API pricelist |
| Per-model multiplier | Yes (Sonnet 4.6 ≈ 26×, Opus 4.7 ≈ 51×, GPT-4.1 ≈ 6×) | **Removed** for usage-based plans (legacy annual Pro/Pro+ retains it until renewal) |
| Code completions | Free (don't consume PRUs) | Free (don't consume credits) |
| Seat fee | $39/user/month | $39/user/month unchanged |

**1 AI Credit = $0.01 USD.** Per-user allotment of $39 = 3,900 credits, but the allotment is pooled at the billing-entity level (= an org of 50 users has $1,950 / 195,000 credits pooled, not 50 × $39 individual buckets).

## Promotional rate, June through August 2026

Copilot Business and Enterprise customers get **$70/user/month** in AI Credits for **June, July, August 2026**. From **2026-09-01** the allotment drops back to **$39/user/month**. The AEUF engine MUST encode this step-down or it will overstate cost-savings during the promo and understate from September.

## Per-model token rates (per 1M tokens)

Format: input / cached-input / output.

| Model | Input | Cached input | Output |
|---|---:|---:|---:|
| Claude Sonnet 4.6 | $3.00 | $0.30 | $15.00 |
| Claude Opus 4.7 | $5.00 | $0.50 | $25.00 (verify) |
| GPT-5.4 | $2.50 | $0.25 | $15.00 |
| GPT-5.5 | $5.00 | $0.50 | $30.00 |
| GPT-5 mini | $0.25 | $0.025 | $2.00 |
| GPT-4.1 | $2.00 | $0.50 | $8.00 |

"GPT-5" as a plain SKU is not in the published tables — only the .4 / .5 / mini variants. Treat "Auto: GPT-5.x" CSV strings as the highest-cost variant unless we get a contradiction from a real export.

## CSV / API schema impact

- **`aic_quantity` and `aic_gross_amount` columns persist** — they are exactly the post-June billable fields. They were always the credit-denominated number.
- The pre-June columns (`quantity`, `applied_cost_per_quantity`, `gross_amount`, `total_monthly_quota`, `exceeds_quota`) are **kept during the transition export** but their meaning is informational only after June 1 (you're not billed by request anymore).
- **`exceeds_quota` becomes meaningless** under pooled token billing. The org-level overage signal is `org_credits_consumed > org_credits_allotted`, not a per-row boolean. Treat as removed in post-June outputs until a real export confirms otherwise.
- **No dedicated `premium_request_usage` REST endpoint** for mid-month preview surfaced in docs. There is a "Billing Overview" page rolling out for live preview; programmatic access goes through the existing billing reports API.
- The post-June CSV likely adds **token-count columns per row** (input/output/cached). Schema not publicly documented column-by-column — plan a sample-export reverse-engineering pass once GitHub's billing preview tool publishes a download.

## Worked example — what 1500 mixed requests cost in June

Direct PR → credit translation is impossible (the new model bills tokens, not requests). Using an illustrative ~8k input + 1k output per chat turn:

- 750 Claude Sonnet 4.6: 750 × (8k × $3/M + 1k × $15/M) = **$29.25** / 2,925 credits
- 750 GPT-5.4: 750 × (8k × $2.50/M + 1k × $15/M) = **$26.25** / 2,625 credits
- **Per-user total: $55.50 / 5,550 credits**

Against allotments:

- **June promo allotment $70/user → $0 overage** (within included).
- **Post-September $39/user allotment → $16.50/user overage** ($55.50 - $39).
- **Org pooling matters.** 50-user org has 350,000 credits pooled during promo, 195,000 from September. The "overage" signal triggers when the pooled bucket empties, not when an individual user exceeds their nominal share.

The 8k+1k tokens-per-request assumption is illustrative — real distributions vary by model and workload and need calibration from actual exports.

## Implications for AEUF

The current billing engine (`src/aeuf/core/billing.py`) needs three substantive changes for post-June dates:

1. **Bill = seat_fee + max(0, total_token_cost_org - pooled_allotment_org)**, where `pooled_allotment_org = num_users × $39` (or $70 during promo months).
2. **Token cost MUST be derived per-request from input/output/cached token counts** at the per-model rate from the table above, not from a per-AIC multiplier or per-request fee.
3. **The $0.04/request multiplier MUST NOT apply** to any date ≥ 2026-06-01. The forecast that pre-anchors weeks across the transition needs vendor-config switching on `event_date`.

A standalone "what-if I had been on usage-based throughout April" calculation IS already useful and the engine partially supports it (the `usage_total_usd` field). But the **current usage-based output is computed against the wrong model** (it uses pre-June pool/$0.04 semantics) — the dashboard's "Usage-based bill from 2026-06-01" card therefore lies about both the structure (pool granularity) and the unit (request not token). PR #21 is the corrective.

## Caveats / open questions

- **Opus 4.7 token rates inferred from one source.** Re-fetch closer to launch.
- **"GPT-5" plain SKU** — does not exist in docs; "Auto: GPT-5.x" model strings in our CSV map to the .4 / .5 / mini variants, but the mapping rule is undocumented.
- **Post-June CSV schema** is not publicly documented column-by-column. Plan for sample-export reverse-engineering.
- **8k+1k tokens-per-request** is a guess; the real distribution varies by model and workload. Calibrate from actual exports once available.
- **Code Review model rows** in our April CSV — how are they priced post-June? Not addressed in any source consulted.

## Citations

- [GitHub Blog — Copilot is moving to usage-based billing](https://github.blog/news-insights/company-news/github-copilot-is-moving-to-usage-based-billing/)
- [Community Discussion #192948 — Usage-based billing announcement + FAQ](https://github.com/orgs/community/discussions/192948)
- [Docs — Models and pricing for GitHub Copilot](https://docs.github.com/en/copilot/reference/copilot-billing/models-and-pricing)
- [Docs — Model multipliers for annual plans staying on request-based billing](https://docs.github.com/en/copilot/reference/copilot-billing/model-multipliers-for-annual-plans)
- [Docs — Preparing for your move to usage-based billing](https://docs.github.com/en/copilot/how-tos/manage-and-track-spending/prepare-for-your-move-to-usage-based-billing)
- [Docs — About billing for Copilot in organizations and enterprises](https://docs.github.com/en/copilot/concepts/billing/organizations-and-enterprises)
- [Lantern — GitHub Copilot Billing Change FAQ](https://lanternstudios.com/insights/blog/github-copilot-billing-change-faq/)
- [TokenCost — GitHub Copilot metered billing: cost per token (2026)](https://tokencost.app/blog/github-copilot-metered-billing-2026)
