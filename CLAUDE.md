# CLAUDE.md — Police Reference Assistant (prototype)

You are building a grounded, voice-capable reference assistant for officers of the
Ghana Police Service. It answers questions **only** from six approved police documents,
cites the exact clause for every sentence, and refuses when the documents do not
support an answer. Every query is logged.

The architecture is fixed. Read these before writing any code, and re-read the
relevant section before starting each task:

- `docs/SPEC.md` — the architecture, data model, API, security and quality rules.
- `docs/BUILD_PLAN.md` — the ordered milestones and tasks, each with acceptance checks.
- `docs/UX.md` — screens, states, typography, colours and exact wording. Binding for all UI.

## Non-negotiable rules

1. **Follow the spec exactly.** Do not change the stack, the schema, the API shapes,
   the grounding pipeline or the security controls. If something in the spec is
   impossible, ambiguous or clearly wrong, STOP and ask the owner. Do not improvise.
2. **No new dependencies** beyond the list in `docs/SPEC.md` §3 without asking first.
   When the owner approves one, add it to §3 in the same change.
3. **Work in milestone order** (`docs/BUILD_PLAN.md`). Do not start a milestone until
   the previous one's acceptance checks pass. At the end of each milestone, stop,
   summarise what was built, show the acceptance results, and wait for the owner.
4. **Grounding is sacred.** Never return a generated sentence to a user unless it has
   passed: cited-ID check, verbatim quote check, and (when available) the entailment
   check. Never weaken a check, threshold or test to make something pass. If a check
   fails, fix the cause or report it.
5. **The model never decides access.** Tenant, user status and permissions come only
   from the verified token and the database. Model output is untrusted input.
6. **No secrets in code, config files, logs, tests or commits.** Secrets come from AWS
   Secrets Manager (production) or an untracked `.env` (local only). `.env` is in
   `.gitignore` from the first commit.
7. **No personal data leaves our servers unmasked.** Every question passes the
   personal-data filter (`SPEC.md` §9.3) before any call to Bedrock or any cache.
8. **Logs are append-only.** The application database role must never have UPDATE or
   DELETE on `activity.*` or `audit.*` tables. Do not add code paths that edit logs.
9. **Every query is logged**, including refusals, errors, blocked requests and cache hits.
10. **Validate every input** at the service that receives it (`SPEC.md` §9.4).
    Reject and log on failure; never silently repair.
11. **Never compute legal deadlines or dates in answers.** Quote the rule. (Build
    watch-out W2.)
12. **Do not disable, skip or delete tests** to get a green build.
13. **UI follows `docs/UX.md`.** Use only the specified self-hosted font (Atkinson
    Hyperlegible Next and Mono), never a default system font stack, a font CDN or a
    decorative font. Use the exact wording in UX.md §6; do not invent marketing copy,
    emoji or jokes. No police logos or branding.

## Ways of working

- Write the test (or acceptance script) for a task first, then the code.
- Small commits, one task per commit, message format: `M<n>.<task>: <what>`.
- Keep `docs/DECISIONS.md` (create it in M0): one line per decision you made inside
  the spec's freedom (library version, file layout detail), with the date.
- After any change to retrieval, prompts, thresholds or models, run
  `make eval` and report the numbers. A drop in any metric must be explained.
- Prefer boring, readable code over clever code. Type hints everywhere
  (`mypy --strict` on `backend/`), `ruff` clean, TypeScript `strict`.
- Comments explain *why*, not *what*.

## Commands (create these in M0)

| Command | Does |
| --- | --- |
| `make dev` | Start the full stack locally with Docker Compose |
| `make test` | Unit and integration tests (pytest, vitest) |
| `make lint` | ruff, mypy, eslint, tsc |
| `make migrate` | Apply Alembic migrations |
| `make ingest DOC=<path>` | Run ingestion for one PDF |
| `make eval` | Run the evaluation suite and print metrics |
| `make e2e` | Playwright end-to-end tests (pass `--trace off`) |

## When to stop and ask

- Any change to `docs/SPEC.md` or this file.
- A new dependency, cloud service or paid API.
- A test or acceptance check you cannot make pass without changing a rule above.
- Anything that would send document text, questions or logs to a service not named
  in the spec.
- Spend: anything expected to cost more than USD 20 in a day.
