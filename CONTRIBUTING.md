# Contributing to AEUF

Thanks for picking up an issue — quick orientation below. For deeper conceptual
guidance read [`README.md`](README.md) first, then [`AGENTS.md`](AGENTS.md)
(canonical schema + data caveats) and [`CLAUDE.md`](CLAUDE.md) (Claude
Code-specific domain shortcuts).

## Branch, commit, PR

1. Branch from `main` — `feature/<short-slug>` or `fix/<short-slug>`.
2. Run `pytest -q` and `infra/deploy.sh` Bicep validation locally before pushing.
3. Open a PR against `main`. The CI workflow validates the Dockerfile builds and runs the test suite on every PR.
4. Squash-merge once green and approved. Branch auto-deletes on merge.

Commit messages: short imperative subject (≤ 72 chars), body explaining the *why* not the *what*. Conventional-Commits-style prefixes (`feat:`, `fix:`, `refactor:`, `docs:`, `test:`, `chore:`, `infra:`) are encouraged but not enforced.

## Local development

```bash
python -m venv .venv
.venv/bin/pip install -e '.[dev]' fastapi 'uvicorn[standard]' python-multipart jinja2
.venv/bin/pytest -q
.venv/bin/python -m uvicorn design_app.server:app --host 0.0.0.0 --port 3420
```

## Conventions

- **Edit existing files** over creating new ones. New modules only when an existing one would lose cohesion.
- **No emojis in code or commits** unless explicitly requested.
- **Test what changes.** New module → new test file. Bug fix → regression test. The Python suite is fast (~1.5 s for 120 tests); keep it that way.
- **Don't commit secrets.** `.env`, PATs, `entraClientSecret` values, real customer data. `.gitignore` already excludes the obvious shapes.
- **Don't change canonical schema in passing.** Edits to `src/aeuf/core/schema.py` or the `unified_user_costs` view require corresponding adapter + view + bootstrap changes and a docstring update in `AGENTS.md`.

## When touching pricing / forecasting / billing

The pricing + billing logic underpins everything the dashboard claims is "the bill". Reviewers expect:

- **Per-period overrides** added in `data/licenses.yaml` (or via Admin → Licences) with the source of the override noted in the YAML comment.
- **LiteLLM-derived rate refreshes** include the LiteLLM commit hash in the PR description.
- **Forecast logic changes** include before/after totals on the synthetic dataset.
- A line in the PR description stating which **billing view** is affected (current subscription / usage-based / inference).

## When touching the schema

- Regenerate the canonical schema docstring in `src/aeuf/core/schema.py`.
- Update `AGENTS.md` §Canonical event schema in the same PR.
- Add or update adapter tests so a fixture row exercises the new column.

## UI smoke tests

The repo uses Microsoft's [`playwright-cli`](https://github.com/microsoft/playwright-cli) for interactive UI verification:

```bash
playwright-cli -s=dev open http://localhost:3420/
playwright-cli -s=dev snapshot
playwright-cli -s=dev close
```

Don't hand-roll Playwright Node scripts — use `playwright-cli` directly.

## Reporting issues

Internal channel only. Don't open public issues that disclose customer
data, vendor invoices, or licence counts. For security concerns see
[`SECURITY.md`](SECURITY.md).

## Code review

Two rounds of automated adversarial review are required before merging large
changes — see [`.claude/CLAUDE.md`](.claude/CLAUDE.md) "Quality gate". Use
`/vault-adversarial-review` or the IDE's equivalent.
