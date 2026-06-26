# Contributing to AEUF

Thanks for your interest in AEUF! AEUF is MIT-licensed and contributions are
welcome. For conceptual background read [`README.md`](README.md) first, then
[`AGENTS.md`](AGENTS.md) (canonical schema + data caveats).

## Reporting issues and proposing changes

- **Bugs and feature requests** — open a GitHub Issue. Please include repro
  steps, expected vs actual behaviour, and the commit SHA you observed it
  against. Search existing issues first to avoid duplicates.
- **Security vulnerabilities** — do **not** open a public issue. Report
  privately per [`SECURITY.md`](SECURITY.md).
- When filing an issue or PR, never paste real customer data, vendor invoices,
  or licence counts — use synthetic or redacted examples.

## Branch, commit, PR

1. Fork the repo and clone your fork.
2. Branch from `main` — `feature/<short-slug>` or `fix/<short-slug>`.
3. Run the checks below before pushing.
4. Open a PR against `main` from your branch. The CI workflow builds the
   Dockerfile and runs the test suite on every PR.
5. A maintainer reviews and merges once green.

Commit messages: short imperative subject (≤ 72 chars), body explaining the
*why* not the *what*. Conventional-Commits-style prefixes (`feat:`, `fix:`,
`refactor:`, `docs:`, `test:`, `chore:`, `infra:`) are encouraged but not
enforced.

## Local development

```bash
python -m venv .venv
.venv/bin/pip install -e '.[dev]'   # also pulls the FastAPI web stack
.venv/bin/pytest -q
```

To run the app against a seeded demo database (auth bypassed, local only):

```bash
./scripts/run-local.sh   # serves on http://localhost:3420/
```

## Before opening a PR

Run both of these and make sure they pass:

```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
```

## Conventions

- **Edit existing files** over creating new ones. New modules only when an
  existing one would lose cohesion.
- **No emojis in code or commits** unless explicitly requested.
- **Test what changes.** New module → new test file. Bug fix → regression
  test. The Python suite is fast; keep it that way.
- **Don't commit secrets.** `.env`, PATs, client secrets, real customer data.
  `.gitignore` already excludes the obvious shapes.
- **Don't change the canonical schema in passing.** Edits to
  `src/aeuf/core/schema.py` or the `unified_user_costs` view require
  corresponding adapter + view + bootstrap changes and a docstring update in
  `AGENTS.md`.

## When touching pricing / forecasting / billing

The pricing and billing logic underpins everything the dashboard calls "the
bill". When you change it, please note in the PR description:

- **Per-period overrides** added in `data/licenses.yaml` (or via Admin →
  Licences) with the source of the override noted in a YAML comment.
- **Rate-table refreshes** — cite the upstream pricing source/commit you
  derived the rates from.
- **Forecast logic changes** — include before/after totals on the synthetic
  dataset (`data/synthetic.csv`) so the impact is visible.
- A line stating which **billing view** is affected (current subscription /
  usage-based / inference).

## When touching the schema

- Regenerate the canonical schema docstring in `src/aeuf/core/schema.py`.
- Update `AGENTS.md` §Canonical event schema in the same PR.
- Add or update adapter tests so a fixture row exercises the new column.

## UI smoke tests (optional)

Automated tests cover most behaviour. If you've changed the UI and want to
verify it interactively, any Playwright-based browser tooling works against the
locally running app at <http://localhost:3420/>. This step is best-effort and
not required for a PR.

## Code review

PRs are reviewed by a maintainer. Maintainers may run additional automated
review tooling on a change before merging — please address any findings they
surface.
