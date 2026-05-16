## Summary
<!-- 1-3 bullets: what changed and why. Skip the obvious "what" if the diff is self-evident. -->
-

## Billing / pricing impact
<!-- Required when touching src/aeuf/core/{billing,pricing}.py or data/licenses.yaml.
     Otherwise: "none". -->
- [ ] None
- [ ] Affects current-bill calculation
- [ ] Affects usage-based-bill calculation
- [ ] Updates LiteLLM rate snapshot (commit hash: ___)
- [ ] Adds/changes a per-period override

## Schema impact
<!-- Required when touching src/aeuf/core/schema.py or unified_user_costs view. -->
- [ ] None
- [ ] New canonical column added (docstring + AGENTS.md updated)
- [ ] Column type changed
- [ ] View definition changed

## Test plan
- [ ] `pytest -q` passes locally
- [ ] `az bicep build --file infra/main.bicep --stdout` passes (if infra touched)
- [ ] UI smoke via `playwright-cli` (if UI touched) — link or paste screenshot
- [ ] Reviewed two adversarial-review rounds per `.claude/CLAUDE.md` quality gate

## Notes for the reviewer
<!-- Anything non-obvious: chose option A over B because… / known caveat / follow-up planned -->
