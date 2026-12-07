# DECISIONS

One line per decision made inside the spec's freedom, or by the owner. Newest at the bottom
of each section. Format: `date — decision (why)`. Items marked **[owner to confirm]** are
proposals awaiting the owner's OK.

## Owner decisions on the M0 questions (A–L)

- 2026-12-06 — A: CLAUDE.md rule 8 wins. `activity.feedback_review` is append-only; current status = latest row per `feedback_id`. UPDATE grant removed from SPEC §5.6.
- 2026-12-06 — B: with no `app.tenant_id`, every table returns zero rows, shared rows included. Policies use `current_setting('app.tenant_id', true)` with `IS NOT NULL AND <> ''`. SPEC §5.6 updated.
- 2026-12-06 — C: `tenant_id` added to document_version, page, section, chunk_enrichment, ocr_correction, ingestion_job, approval, user_role, device, answer_citation, feedback, feedback_review, eval_run, eval_result. Copied from parent by BEFORE INSERT trigger; mismatch rejected. Shared-document content uses NULL; identity/activity NOT NULL. One standard policy. SPEC §5 updated.
- 2026-12-06 — D: `cryptography` (PyCA) approved and added to SPEC §3.
- 2026-12-06 — E: abbreviation seeds: CID = Criminal Investigations Department; IGP = Inspector-General of Police; DCOP = Deputy Commissioner of Police; MTTD = Motor Traffic and Transport Department (owner to confirm Department vs Directorate); OCC = `TODO-owner`. Owner will confirm all five with an officer.
- 2026-12-06 — F: role permission list proposed in the M0 migration; owner reviews before M0 sign-off.
- 2026-12-06 — G: `question_original_enc` carries a version byte and key-id prefix inside the bytea. SPEC §5.4 updated.
- 2026-12-06 — H: `query_log` PK `(id, created_at)`; `answer_citation` and `feedback` get `query_created_at` and a composite FK to `query_log`. Fallback if it blocks partition retention: no FK + nightly orphan check (report to owner).
- 2026-12-06 — I: minimal `models-svc` with `/healthz` only in M0.
- 2026-12-06 — J: status lives on `document_version`; `document.status` derived; `chunk.status` copied from its version; publishing a new version supersedes the old version's chunks. Details confirmed in M1. SPEC §5.2 updated.
- 2026-12-06 — K: Python tooling and gitleaks run in Docker; Python lock files made with uv. SPEC §3 notes this.
- 2026-12-06 — L: owner puts AWS credentials in `.env`; Bedrock model and SMS numbers to follow; domain not bought — use `localhost` in M0 and stop before anything fixes the passkey RP ID.

## Implementation decisions (M0)
- 2026-12-06 — All Make targets run through Docker Compose (`-p citecheck`, `infra/docker-compose.yml`); GNU Make 3.81 compatible because macOS ships it.
- 2026-12-06 — `make dev` creates `.env` from `.env.example` with random hex local passwords (`infra/local/init-env.sh`); never overwrites an existing `.env`.
- 2026-12-06 — Secret scan: `zricethezav/gitleaks:v8.30.1` over git history and working tree; `.gitleaks.toml` allowlists only untracked local paths (`.env`, `data/`, caches).
- 2026-12-06 — Targets not yet built (`ingest`, `eval`, `e2e`, `deploy`) exit 1 with the milestone that adds them, so nobody mistakes them for passing.
