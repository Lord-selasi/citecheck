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
- 2026-12-06 — Image pins (all ≥ 2 weeks old at pin time unless noted): `python:3.12.16-slim-bookworm`, `ghcr.io/astral-sh/uv:0.13.9`, `pgvector/pgvector:0.8.7-pg16` (pgvector 0.8.7), `redis:7.4.12-alpine`, `caddy:2.11.9-alpine`, `quay.io/keycloak/keycloak:26.8.2`. Python image 3.12.16 is 12 days old; acceptable for a CPython patch release, revisit at M5 scan.
- 2026-12-06 — Python lock files pinned with `[tool.uv] exclude-newer = 2026-11-22` (no package younger than ~2 weeks). Exact versions live in `backend/uv.lock` and `models-svc/uv.lock`.
- 2026-12-06 — Local Postgres init (`infra/postgres/init/`) creates roles `app_owner`, `app_rw`, `keycloak` (all NOSUPERUSER, NOBYPASSRLS), databases `citecheck`, `citecheck_test`, `keycloak`, and installs `vector` (needs superuser). RDS does the same by hand (infra/aws/README.md).
- 2026-12-06 — Only Caddy publishes ports locally, bound to 127.0.0.1 (8443 HTTPS, 8080 HTTP). Keycloak served under `/auth` (`KC_HTTP_RELATIVE_PATH`), hostname `https://localhost:8443/auth` until the domain exists (decision L).
- 2026-12-06 — Caddy: app CSP/security headers on `/api` and `/`; Keycloak routes get HSTS/nosniff/referrer but keep Keycloak's own CSP (the app CSP breaks its login pages). `/auth/admin*` refused unless from `ADMIN_ALLOWED_CIDRS` (default private ranges locally). Body cap 1 MB at the edge, 200 MB only for `/api/v1/admin/documents`; the api enforces 16 KB JSON.
- 2026-12-06 — **[owner to confirm]** SPEC §9.4's per-IP 300 req/min "at Caddy" needs a third-party Caddy plugin (caddy-ratelimit) and a custom Caddy build; standard Caddy has no rate limiter. Not added. Options for M3: approve the plugin, or enforce the per-IP limit in the api via the Redis token bucket already planned.
- 2026-12-06 — Prod secrets: a boot script pulls Secrets Manager values into `/run/citecheck/secrets.env` (tmpfs, root-only, never on EBS) for `docker compose --env-file`; the app fetches the field key and audit signing key itself at runtime (M2/M5). Prod compose uses `ssl=verify-full` to RDS and the awslogs driver for CloudWatch.
- 2026-12-06 — Redis runs without persistence (`--save '' --appendonly no`), `allkeys-lru`, password required, private network only.
- 2026-12-06 — Locally `api`/`worker` read `.env` via `env_file`, so the local Postgres superuser password is visible inside those containers. Local only; prod env has no superuser credential.
- 2026-12-06 — UUID v7 implemented in `app/core/ids.py` (RFC 9562 method 1, monotonic per process) rather than adding a dependency; Python 3.12 has no stdlib uuid7.
- 2026-12-06 — Error envelope: fixed message per code so no internal detail reaches clients. SPEC §12 lists no 500 code; unexpected errors return 500 with code `internal`. **[owner to confirm]**
- 2026-12-06 — Oversized JSON body (> 16 KB, declared or streamed) returns 400 `invalid_request` per SPEC §9.4 (not 413). FastAPI validation errors return 400 (not FastAPI's default 422) and log only field locations/types, never values.
- 2026-12-06 — Request ID is always generated server-side (UUID v7) and returned as `X-Request-ID`; a client-supplied ID is ignored.
- 2026-12-06 — Unhandled exceptions are logged as type + traceback frames only, without the exception message, because messages can echo user input.
- 2026-12-06 — Log scrubber redacts known sensitive keys (question, transcript, answer, quote, text, tokens, otp, phone, password, secret) as a safety net behind SPEC §10.
- 2026-12-06 — No `/docs`, `/redoc` or `/openapi.json` in any environment.
- 2026-12-06 — `/readyz` returns `{"status","checks"}` with 200 or 503 (a health body, not the error envelope); each check has a 2 s timeout.
