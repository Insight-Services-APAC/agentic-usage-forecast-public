# AEUF — onboarding for the next Claude

You are taking over the **AEUF** project from a previous Claude session running on a different PC. The repo lives at:

**https://github.com/Insight-Services-APAC/aeuf**

Clone it, follow this doc, and you'll be at the same state I was in.

---

## 1) Read these first, in this order

1. `README.md` — what AEUF is, architecture, getting started.
2. `AGENTS.md` — canonical event schema, data caveats, vendor-specific quirks.
3. `CLAUDE.md` — Claude-Code-specific domain shortcuts + project notes.
4. `.claude/CLAUDE.md` — the **Tech Lead workflow + quality gate** you operate under.
5. `infra/README.md` — Azure deployment runbook.
6. `CONTRIBUTING.md` — branch/PR workflow, schema/pricing review expectations.

Don't skip — every one has load-bearing facts I needed and you'll need too.

## 2) Save these memories immediately (they don't transfer between PCs)

Run these via your `auto memory` system so the next conversation has them:

### Memory: billing-first orientation (type: feedback)
> AEUF dashboards must surface **actual billed cost** as the headline, never inference/native cost. Inference is tooltip detail.
> **Why:** the user said: *"the whole POINT of this tool is to show the BILLED and FORECASTED actual costs. Not what the vendors might be charged."* Showing $11,727 inference next to GitHub's $3,042 actual bill confused the value prop.
> **How to apply:** headline cards = "Current bill (subscription)" + "Usage-based bill (from 2026-06-01)". Inference cost goes in a tooltip or a secondary diagnostic row. Per-user / per-practice views show proportional **share of org bill** since licence fees are pooled.

### Memory: use playwright-cli for UI smoke tests (type: feedback)
> For UI smoke testing use **Microsoft's `playwright-cli`** (`/usr/local/bin/playwright-cli`, source: https://github.com/microsoft/playwright-cli). It's agent-friendly — each command is a single bash call, state persists across calls via `-s=<session>`, and `snapshot` returns ARIA you can read directly. The skill doc is at `/usr/local/lib/node_modules/@playwright/cli/node_modules/playwright-core/lib/tools/cli-client/skill/SKILL.md`.
> **Why:** the user called this out as the preferred tool. Hand-rolled Playwright Node scripts or scripted `.spec.mjs` test specs are the wrong approach here — slow, opaque, and the user dislikes them.
> **How to apply:** default to `playwright-cli` for "is the page rendering / does the dropdown work / what's it showing" questions. Common pattern: `playwright-cli -s=audit open <url>` → `snapshot` / `click` / `eval` / `select` → `close`.

### Memory: billing model architecture (type: project)
> `src/aeuf/core/billing.py` + `data/licenses.yaml` drive two parallel billing views, always shown together:
> - **current** (subscription) = `licence_count × monthly_fee × months`. Valid pre-2026-06-01.
> - **usage-based** = `licence + max(0, AICs_consumed − pooled_entitlement) × $0.01`. Live from 2026-06-01.
> Pool tiers: Copilot Enterprise 7,000 AICs/seat promo through 2026-09-01, then 3,900. `included_aics_for_period()` day-prorates across the tier change.
> Per-period overrides (in `data/licenses.yaml` under `vendors.<v>.periods.<YYYY-MM>`) let the admin paste GitHub's official `consumed_aics` number when GitHub's billing engine filters that the CSV doesn't expose make our raw sum differ from their invoice.
> Per-user / per-practice "bill share" is computed as `(user_inference / org_inference) × org_bill` — labelled as "attributable share" in the UI so it's not mistaken for a literal per-user invoice.
> Related files: `compute_bill()`, `to_dict()`, `resolve_vendor_config()`, the `unified_user_costs` view in `src/aeuf/core/identity.py`.

## 3) Bootstrap on the new PC

```bash
git clone git@github.com:Insight-Services-APAC/aeuf.git
cd agentic-engineering-usage-forecast

# Python env
python -m venv .venv
.venv/bin/pip install -e '.[dev]' fastapi 'uvicorn[standard]' python-multipart jinja2

# Seed (synthetic Copilot + ccusage, practice catalogue, licence defaults)
.venv/bin/python -m aeuf.tools.bulk_setup

# Tests
.venv/bin/pytest -q   # expect 120 passed

# Serve (always bind to 0.0.0.0 if you're in a container/forwarded env)
.venv/bin/python -m uvicorn design_app.server:app --host 0.0.0.0 --port 3420
```

Open <http://localhost:3420/>. You should see April-2026 demo data with the current/usage-based bill split. **The synthetic data won't match GitHub's calculator** because that's only true for the real CSV with the per-period override applied.

### To restore the real-data state from the old PC

Two options:

**Option A — copy the DuckDB across (fastest, single file):**
```bash
scp old-pc:/workspace/data/events.duckdb data/events.duckdb
```
~5 MB. Carries the ingested April data + computed identity-sync results.

**Option B — re-ingest from source files (cleaner):**
1. Copy `data/premiumRequestUsageReport_1_*.csv` (the real Copilot CSV) and `data/ada.json` (your ccusage export) from old PC
2. From the **Upload** page, drop the Copilot CSV
3. From the **Admin → Identity sync** tab, paste a GitHub PAT (`admin:org` scope on `acme-apac`) and run the sync
4. From the **Admin → Licences** tab, verify `2026-04` has `consumed_aics_override: 700000`

## 4) Where you are in the work

### Done (in main)

- Canonical schema, Copilot + Claude Code adapters, LiteLLM pricing
- Two-model billing (current vs usage-based), per-period overrides
- Month picker in global nav, comparison page across periods
- GitHub SAML identity sync via GraphQL (Admin → Identity sync tab)
- Per-user real model + agent_kind splits (no more hardcoded GPT-5/GPT-4o fakes)
- Azure Container Apps deploy, Entra Easy Auth, phased Bicep, GH Actions CI/CD
- 120 pytest tests, all green

### Known caveats / unresolved

- **17% AIC discrepancy**: raw CSV totals 780,000 AICs, GitHub's billing engine reports 700,000 — a filter we can't replicate from the CSV alone. **Workaround:** `consumed_aics_override` per period. If you ever figure out what GitHub's filter is, document it in `data/licenses.yaml` and adjust the adapter.
- **Claude Enterprise rates are placeholders.** All Claude subs in our org transition to Claude Enterprise on 2026-06-01, but Anthropic hasn't fully published Enterprise + usage-based pricing as of 2026-05-16. Default monthly fee $60/seat, AIC pool 0 — admin needs to update once CSM confirms.
- **Per-user "share of bill"** is proportional to inference share (not literal). Documented in the UI but watch for users misreading it as their own seat cost.
- **Many auto-created Copilot users have no practice assigned.** Admin can map via **Admin → Users** or upload a `data/bu_role_mapping.csv` patch.

### Likely next asks from the user

- Real Claude Code ccusage data ingested for the team (currently only synthetic + Ada's personal)
- Claude Enterprise rate confirmation + per-period overrides for CC
- The "May 2026" billing data when it lands — paste `consumed_aics_override` for that month
- Polishing the practices page (one user noticed CTO BU sub-spaces missing)
- Maybe a scheduled GitHub identity sync (Container Apps Job)

## 5) Operational constraints (don't bypass)

- **Branch protection on `main`**: requires PR + 1 CODEOWNERS approval + the `validate` status check. You can't push to main directly. Force-push is blocked.
- **CODEOWNERS = `@alovelace` everywhere.** User self-approval is blocked by GitHub; if the user wants to merge their own PR, they need a second reviewer added to CODEOWNERS OR use the admin bypass (they have admin rights since `enforce_admins: false`).
- **Squash-only merge.** No merge commits, no rebase merges. Auto-delete head branches on merge.
- **Secret scanning + push protection are on.** Don't try to commit anything that looks like a token, PAT, or key.

## 6) The user's preferences (saved across PCs would be ideal)

- **Ada Lovelace**, CTO, your organisation. GitHub: `alovelace`. Email: `ada.lovelace@example.com`.
- His BU in the system: `cto` (corrected from the earlier `data-and-ai` default; `data/bu_role_mapping.csv` reflects this).
- He has **GitHub admin** on `acme-apac` org → can grant identity-sync PAT scope. Also has **Contributor** (not Owner) on Azure → Bicep defaults to `useManagedIdentity=false` to avoid role-assignment RBAC issues.
- Force-admin allow-list (`AEUF_FORCE_ADMINS` env var) defaults to his email so he's always admin regardless of Entra role assignment.

## 7) Tools available to you on the new PC

Same toolset you should have everywhere:

- **`playwright-cli`** — UI smoke testing (use this, not hand-rolled scripts)
- **`gh`** — GitHub CLI (will need to re-auth: `gh auth login`)
- **`az`** — Azure CLI (re-auth: `az login` + `az account set --subscription <id>`)
- **`docs-lookup`** — internal knowledge base (check before reinventing anything around pricing/forecasting/LLM economics)
- **Skills:** `/vault-adversarial-review`, `/vault-code-review`, `/vault-architecture-review`, `/vault-security-review`, `/lesson`, `/loop`, `/schedule`

Confirm each works before you need it.

## 8) When you finish a non-trivial change

Per `.claude/CLAUDE.md` Tech Lead role:
1. Run tests + bicep validation
2. Run `/vault-adversarial-review` — fix everything that warrants fixing
3. Run `/vault-adversarial-review` a second time
4. Only then create a PR (the user will merge)

Good luck. Anything in this doc is wrong or stale — fix it and reshare.
