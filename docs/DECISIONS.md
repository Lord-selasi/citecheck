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
- 2026-12-06 — Migrations are hand-written SQL in Alembic (`0001_initial_schema.py`) and are the schema's source of truth. SQLAlchemy models are added in the milestone that first uses each table. Multi-statement DDL goes through the raw asyncpg connection (simple protocol) in the migration's own transaction.
- 2026-12-06 — Two extra schemas beyond SPEC §5's four: `app` (RLS helper functions: `current_tenant()`, `tenant_visible()`, `include_unpublished()`, `inherit_tenant_id()`) and `activity_part` (query_log partitions, no USAGE for app_rw, because direct partition access would bypass the parent's RLS).
- 2026-12-06 — Standard policy `tenant_isolation` on every table: `USING/WITH CHECK app.tenant_visible(tenant_id)` = tenant context set AND (tenant_id IS NULL OR = context). Implements decisions B and C as one predicate.
- 2026-12-06 — **[owner to confirm]** Officers' published-only chunk rule is a RESTRICTIVE SELECT policy `chunk_read` (`status = 'published' OR app.include_unpublished()`). `app.include_unpublished` is set by the session helper only for curator review and the ingestion/eval system jobs, from DB permissions. Postgres also applies it to UPDATEs that unpublish a chunk, so only those contexts can retire/supersede chunks (tested).
- 2026-12-06 — **[owner to confirm]** Shared content (tenant_id NULL) can be written from any tenant context under RLS; who may create shared national documents is enforced in the app by the `documents.*` permissions. Only one tenant exists in the prototype.
- 2026-12-06 — **[owner to confirm]** `content.tenant` has its own policy `tenant_self`: visible to its own tenant context, or looked up by code when a named system job sets `app.tenant_code` (how `system_session` resolves TENANT_CODE). No context → zero rows, as decision B requires.
- 2026-12-06 — Tenant inheritance trigger runs as the invoker, so a parent row in another tenant is "not found" (insert rejected), and a supplied tenant_id differing from the parent's is rejected with `check_violation`.
- 2026-12-06 — `query_log`: monthly partitions created 12 months ahead by the migration and kept 3 months ahead by a nightly worker cron (`activity.ensure_query_log_partitions`, SECURITY DEFINER, owned by app_owner); a DEFAULT partition catches any row for a missing month so no log is ever rejected (CLAUDE.md rule 9); the worker logs an error if it is ever non-empty.
- 2026-12-06 — Decision H verified by test: the composite FK does not block retention. A partition with dependent `feedback`/`answer_citation` rows cannot be detached (FK error); retention, run as app_owner, deletes dependents first, then detaches and drops the month. No fallback needed.
- 2026-12-06 — Grants: app_rw has SELECT/INSERT on all four schemas, UPDATE only on content/identity, no DELETE or TRUNCATE anywhere; default privileges carry this to future tables (tested with probe tables).
- 2026-12-06 — Columns the spec leaves open: hashes/HMACs as `bytea` (identity), but `audit_event.ip_hmac`/`prev_hash`/`hash` as 64-char hex `text` so the canonical JSON for the chain is simple; `answer_citation` gets its own `id` PK (a sentence can cite several chunks); `document_version.created_at` added; status/decision/kind/category/trigger columns have CHECK lists; `audit_event.action` CHECKs the SPEC §5.5 list (new actions need a migration); `feedback_review.status` is free text until the feedback queue is designed (M3); `document.short_title` unique with NULLS NOT DISTINCT so shared documents can't collide either.
- 2026-12-06 — Seed: tenant GPS, five roles with the proposed permission list (decision F, see migration `ROLE_PERMISSIONS`), five abbreviations (decision E), `corpus_version` 0.
- 2026-12-06 — Integration tests drop and re-create the app schemas in `citecheck_test` and re-run the migration on every `make test`, so the migration is always tested from scratch. `tests/world.py` fills every table so zero-row assertions are never vacuous.
- 2026-12-06 — Session helper: `tenant_session(TenantContext)` and `system_session(SystemJob)` are the only ways to reach tables; both set `app.tenant_id`, `app.user_id`, `app.include_unpublished` with `set_config(..., true)` (transaction-local) inside the session's transaction. A test fails if any other module creates an engine, sessionmaker or asyncpg connection.
- 2026-12-06 — `SystemJob` names (partition_maintenance, ingestion, audit_checkpoint, audit_verify, offline_pack_build, hr_roster_check, eval); only ingestion and eval see unpublished chunks.
- 2026-12-06 — Storage interface is async (`put/get/presign/delete`); boto3 calls run in a thread. S3 writes always set `ServerSideEncryption=aws:kms`. Deletes under `audit-checkpoints/` and `backups/` raise before any AWS call; S3 Object Lock is the real guarantee. Other prefixes (e.g. `quarantine/`) may be deleted.
- 2026-12-06 — Storage keys: relative, `[A-Za-z0-9._/-]`, no empty/`.`/`..` segments, ≤ 1024 chars; local adapter also checks the resolved path stays under its root, writes atomically with mode 0600. Presigned URLs live 1–3600 s; local ones are HMAC-SHA256 signed (`STORAGE_URL_SIGNING_KEY`) for a later `/v1/storage/local/...` dev endpoint.
- 2026-12-06 — Storage tests use botocore's Stubber (part of boto3), not moto, so no new dependency.
