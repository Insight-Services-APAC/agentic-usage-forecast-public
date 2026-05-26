# Lifted from Microsoft AI Engineering Coach

Upstream: <https://github.com/microsoft/AI-Engineering-Coach>

Lifted at commit `1fef41a18ac0a074edefc916500c180fa286fd62` on 2026-05-27 under the
MIT License (`LICENSE.txt` in this directory; full text retained verbatim).

## What we pulled from this project

| AEUF file                                    | Upstream concept                       | Notes |
|----------------------------------------------|----------------------------------------|-------|
| `src/aeuf/dashboard/lib/forecast.py`         | Practice-group taxonomy                | Five-bucket grouping originating in Coach's `src/core/rules/*.md` frontmatter `group:` field (`prompt-quality`, `session-hygiene`, `code-review`, `tool-mastery`, `context-management`). AEUF currently uses only the three buckets R1–R6 land in; see the `PracticeGroup` Literal in `forecast.py` for the narrowed surface. |
| `src/aeuf/core/patterns.py`                  | Detector naming + per-finding shape    | One direct name lift (`cache-hit-starvation` exists in Coach's rules dir verbatim); one rename of a Coach rule (`model-concentration` is our name for Coach's `model-overreliance.md`); one original coinage in the same vein (`frontier-overreliance` has no Coach counterpart, but uses Coach's naming idiom). Per-finding fields (`group`, `severity`, `related_codes`, `headline`, `evidence`) mirror the spirit of Coach's rule frontmatter + emit shape, but the dataclass and JSON schema are ours. |

We did NOT lift any of Coach's rule DSL, interpreter, parser, or rule
markdown files. AEUF's detectors are SQL queries against the canonical
events table; Coach's rules are DSL expressions against per-request session
logs. The two systems answer different questions and have an
incompatible schema shape — see `docs-lookup show
'docs/lessons/2026-05-26_aeuf-input-cache-tokens-disjoint.md'` for the
one important semantic difference (`input_tokens` is fresh-only in AEUF,
total in Coach).

## Why we didn't lift the rest

- **DSL + 45 rule markdowns** — most of Coach's rules need per-request
  fields (`messageText`, `toolsUsed`, `reasoningEffort`, `sessionId`,
  `customInstructions`) that AEUF's daily-aggregate canonical row doesn't
  carry. Porting the DSL without those fields would compile maybe 5 of
  the 45 rules. Out of scope until / unless AEUF adds a per-request event
  tier.
- **Anti-pattern scoring UI, achievements, learning centre** — Coach is a
  per-developer behavioural dashboard. AEUF is a finance / BU-allocation
  tool. The behavioural-coaching UI doesn't fit AEUF's product orientation
  (billing-first dashboards per `docs/.../feedback_billing_first_orientation.md`).
- **Rule trust gate + personal/project rule loading** — out of scope; AEUF
  has no in-tool rule authoring story.
