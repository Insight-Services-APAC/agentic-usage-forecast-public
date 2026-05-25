# Lifted from UBB-Business-Value-Analyser

Upstream: <https://github.com/githubpartners-community/UBB-Business-Value-Analyser>

Lifted at commit `4fc6d37be5db455e20a96c57cf3e6efd2fa37d9f` on 2026-05-25 under the
MIT License (`LICENSE.txt` in this directory; full text retained verbatim).

## What we pulled from this project

| AEUF file                              | Upstream file                          | Notes |
|----------------------------------------|----------------------------------------|-------|
| `data/model_capabilities.yaml`         | `docs/js/model-bench-data.js`          | SWE-Verified / SWE-Pro scores, tier classification, Copilot multipliers, and citation URLs. We re-shaped the data into AEUF's catalog YAML and (where time allowed) re-verified each row against the same primary sources the upstream cites. |
| `design_app/static/token-optimization.html` | `docs/token-optimization.html`    | Standalone token-optimisation field guide. Re-styled to match AEUF shell + theme. Content text retained. |
| `design_app/static/forecaster.html` (ULB lever) | `docs/js/simulator.js`         | Concept and math for per-user AIC cap (ULB) lever. Implementation rewritten against AEUF's Forecaster architecture. |
| Copilot CSV parser quirks              | `docs/js/parser.js`                    | Two known April-2026 export quirks: duplicate quota=0 sidecar rows + missing 0× model usage Apr 1–24. Verified handling in AEUF's ingest. |
| `scripts/generate_synthetic.py`        | `scripts/generate_synthetic.py`        | Real-distribution-calibrated synthetic generator. Adapted for AEUF's column schema. |

## Why we didn't lift the rest

- **Sankey diagram, Lorenz curve, full dashboard layout** — AEUF already has its own
  visualisation language; lifting these would be a downgrade or duplicate work.
- **Pareto frontier + model policy simulator** — depends on a richer per-model
  capability lookup than R1 currently exercises. Deferred until the bench-data
  upgrade lands and we see how operators use it.
- **Static readiness checklist** — separable concern; if useful, future addition.

## Re-syncing

If upstream publishes meaningful updates:

1. `gh repo clone githubpartners-community/UBB-Business-Value-Analyser /tmp/ubb-bva -- --depth 1`
2. Diff the upstream files listed above against our lifted copies
3. Update this README's commit-SHA line and the affected files together
