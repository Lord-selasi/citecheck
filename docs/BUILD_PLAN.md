# BUILD PLAN — Police Reference Assistant, prototype

Follow in order. Each milestone ends with acceptance checks; stop and report to the owner
when they pass (CLAUDE.md rule 3). Section references (§) point to `docs/SPEC.md`.

Estimated effort: about 10 to 12 weeks full-time for one developer working with Claude Code.

---

## M0 — Foundations (2 to 3 days)

**Goal:** an empty but secure skeleton that deploys, with the database schema in place.

Tasks
1. Repo layout exactly as §4. `.gitignore` (includes `.env`, `*.pem`, `/data`), `.env.example`,
   `Makefile` with the commands in CLAUDE.md, `docs/DECISIONS.md`.
2. `infra/docker-compose.yml`: caddy, api, worker, models, redis, keycloak, postgres
   (`pgvector/pgvector:pg16`) for local; prod compose uses RDS instead of postgres.
3. Backend skeleton: FastAPI app, pydantic-settings config (§15), structlog JSON logging
   with request ID, `/healthz`, `/readyz`, error envelope (§12).
4. Alembic migrations for **all** tables in §5, enums, indexes (HNSW, GIN, btree),
   monthly partitioning for `query_log`, DB roles and grants (§5.6), RLS policies on
   every tenant table. Seed tenant `GPS`, roles, and the abbreviation list.
5. DB session helper that opens a transaction and sets `app.tenant_id` / `app.user_id`
   from the verified token; impossible to get a session without it (except migrations
   and named system jobs, which set a system tenant context explicitly).
6. Storage interface (`put/get/presign/delete-forbidden-for-audit`) with S3 and local
   filesystem implementations.
7. Audit chain writer (§5.5) with advisory lock and `seq`; unit tests for tamper detection.
8. CI (GitHub Actions or local `make ci`): lint, type check, tests.
9. `infra/aws/README.md`: step-by-step for EC2 (Ubuntu LTS, encrypted EBS, instance role),
   RDS Postgres 16 (encrypted, TLS required, pgvector enabled, private subnet), S3 bucket
   (block public access, SSE-KMS, versioning, Object Lock bucket for audit/backups),
   Secrets Manager entries, AWS Budget with action, CloudWatch agent. The owner runs it.
10. Feasibility checks, each recorded in DECISIONS.md:
    - the chosen Bedrock model is enabled in the region and supports streaming structured
      output (one test call);
    - SNS delivers a test SMS to MTN, Telecel and AT numbers in Ghana;
    - the owner has registered the domain the app will live on (needed for passkeys, §9.1).

**Owner inputs needed before M2:** the 50 officer questions with correct answers, and
the 20 out-of-scope questions. Ask for them at the end of M0 so they are ready.

Acceptance
- [ ] `make dev` starts all services; `/readyz` is green.
- [ ] `make migrate` creates every table in §5; `make test` passes.
- [ ] Test: a session without tenant context reads 0 rows from `content.chunk` and
      `activity.query_log`.
- [ ] Test: `app_rw` cannot UPDATE or DELETE `activity.query_log` or `audit.audit_event`.
- [ ] Test: altering one audit row is detected by chain verification.
- [ ] `git log` and the repo contain no secrets (run a secret scanner, e.g. gitleaks via Docker).
- [ ] The three feasibility checks in task 10 are recorded, with any failure reported.

---

## M1 — Ingestion (weeks 1 to 3)

**Goal:** the seed PDFs in `data/sources/` (no fixed document set; owner, 2026-12-13)
turned into reviewed, structured, embedded chunks. This milestone
decides answer quality; do not rush it.

Tasks
1. Admin upload endpoint and job creation (§6 steps 1–2), metadata validation; bulk
   upload from a folder of PDFs with `metadata.csv` (checked in full before ingesting).
2. Page split + text-layer detection + page images to storage (§6 step 3).
3. Docling extraction for text pages (§6 step 4).
4. OCR path for scanned pages: preprocessing, Docling's built-in OCR, confidence recorded
   per page; pages below `OCR_CONFIDENCE_MIN` flagged `needs_ocr_review` (§6 step 5).
   Textract only when a curator re-runs a flagged page from the review screen.
5. Targeted checks: clause numbering gaps/repeats, low-confidence numbers and time
   expressions, failed headings (§6 step 6).
6. Minimal admin review screen in the PWA (admin route): page image beside extracted text,
   flagged spans highlighted, edit + save as `ocr_correction`; corrections re-applied;
   re-run a flagged page with Textract; curator sign-off per flagged page (publish is
   refused while a flagged page lacks one).
7. Cleaning, structure tree, clause-level chunking, enrichment (§6 steps 8–11).
8. `models` service: `/embed` (BGE-M3 dense + sparse), batch support; worker embeds chunks,
   builds `tsv` (§6 step 12).
9. Injection scan and flags (§6 step 13).
10. Publish/supersede/retire/withdraw decisions with four-eyes rule (owner may act as second
    person in the prototype, recorded), `corpus_version` increment, chunk status trigger.
11. `make ingest DOC=...` CLI wrapper for the same job (`SOURCES=<folder>` for bulk).
12. Record each document's edition label and date (watch-out W7).
13. Collection tree (owner, 2026-12-13): `collection` table, one collection per document,
    managed by curators with `documents.decide`, audited; `make collection`. Browsing,
    search scope, per-collection packs and eval use it in M2–M4.

Acceptance
- [ ] All seed documents in `data/sources/` ingested and published; every scanned page either ≥ 0.90 confidence
      or human-reviewed.
- [ ] Spot check: 20 random chunks per document match the original page word for word
      (script picks them; owner confirms in the review screen).
- [ ] No clause-number gaps or repeats remain unexplained.
- [ ] Re-running ingestion on the same file is idempotent (same SHA-256 → no duplicate version)
      and keeps OCR corrections.
- [ ] Malformed, encrypted and non-PDF files are rejected with clear errors (tests).

**Stop and report** chunk counts per document, OCR stats, time spent on review.

---

## M2 — Grounded answers (weeks 4 to 5)

**Goal:** correct, cited answers and refusals from the command line and API, measured.

Tasks
1. LLM gateway via LiteLLM → Bedrock (§7.1); config-driven model; timeout and retry
   (tenacity, max 2 retries); token and cost logging per call.
2. Prompts `rewrite_v1.md`, `answer_v1.md`, `judge_v1.md` with version headers (§7.2, §7.5, §7.6).
3. Search SQL (§7.3) with exact-reference boost; unit tests with fixtures.
4. `models` `/rerank`; rerank + expand (§7.4).
5. Gate and refusal (§7.7).
6. Generation with streaming incremental JSON parsing; per-sentence verification (§7.6).
7. `models` `/pii` with the custom recognizers and Ghanaian names list (§9.3); fail-closed.
8. `/v1/ask` SSE endpoint (§12.2) with validation (§9.4) and full `query_log` +
   `answer_citation` + audit writes (§10). Degraded modes (§2.3).
9. Eval harness `make eval` (§14) with the owner's 50 questions, 20 out-of-scope,
   20 adversarial, 200 PII samples; Markdown report.
10. Tune `GATE_THRESHOLD`, chunking and abbreviations on the **tune** split only; record in
    DECISIONS.md.

Acceptance
- [ ] Recall@8 ≥ 90% on the golden set.
- [ ] 0 sentences released without a verified citation (automated check over all eval answers).
- [ ] Correct refusal ≥ 90%; over-refusal ≤ 15%; 0 adversarial rule breaks.
- [ ] PII recall ≥ 95% on the PII set; masked text is what reaches Bedrock (test with respx
      or a recording gateway stub).
- [ ] Every eval query produced exactly one `query_log` row.
- [ ] Test: answer never contains a computed date/deadline for the 10 "deadline" questions
      in the golden set (watch-out W2).

**Stop and report** the eval report and the 10 worst answers with their error codes
(E1–E7 taxonomy: missing source, retrieval miss, misread, missed exception, stale source,
speech error, wrong refusal).

---

## M3 — Officer app (weeks 6 to 7)

**Goal:** an invited officer installs the PWA and gets cited answers on their phone.

Tasks
1. Keycloak realm config in `infra/keycloak/realm-export.json`: registration off,
   passwordless WebAuthn, PKCE client for the PWA, token lifetimes (§9.1).
2. Invitation flow end to end: admin endpoint, SNS SMS, `/v1/enrol/verify`, Keycloak user
   creation + passkey registration, device record (§9.1).
3. Deactivation endpoint with immediate revocation; revocation check middleware; HR roster
   upload and weekly mismatch report (§9.2).
4. PWA shell: manifest, service worker (Workbox), install instructions, auth (OIDC PKCE),
   auto-lock (§13.1).
5. Ask screen: text input, streaming sentences, citation chips, source panel, page image
   viewer (watermarked), fixed footer, PII and limited-verification banners, feedback.
6. Conversation history (30 days), "my devices" with revoke.
7. Caching layers (§11) with corpus_version invalidation.
8. Rate limiting (§9.4) and Caddy security headers.
9. Supervisor stats endpoint (aggregates only) and auditor investigation endpoints (§10).

Acceptance
- [ ] Playwright e2e: invite → enrol → ask → see cited answer → open source → give feedback.
- [ ] Deactivating a user blocks their next request within 10 seconds (test), including an
      already-issued access token.
- [ ] Expired, reused and brute-forced invitation links fail (tests).
- [ ] No public sign-up path exists (test against Keycloak and API).
- [ ] Supervisor endpoints never return question text (test); auditor original-text read
      requires case reference and writes an audit event (test).
- [ ] Cache hit returns the same verified answer, is logged with `cache_hit=true`, and is
      invalidated by a publish (tests).
- [ ] Lighthouse PWA installable; initial JS ≤ 300 KB gzipped.
- [ ] Tested on one low-end Android phone and one iPhone (owner confirms).
- [ ] Every officer screen matches `docs/UX.md`: font, tokens, states checklist (§7),
      exact wording (§6); Playwright screenshots in light, dark and high contrast; no
      network request to any font or icon CDN.

**Stop and report** with screenshots of the main screens on a phone.

---

## M4 — Voice and low data (weeks 8 to 9)

**Goal:** hands-free questions and usable service on weak or no signal.

Tasks
1. Voice WebSocket (§12.3) with first-message auth, limits, STT provider switch (§8),
   Transcribe custom vocabulary built from `stt_vocabulary` (ranks, places, Acts, acronyms).
2. PWA push-to-talk recorder (Opus 16 kHz), transcript confirm flow, auto-send rules.
3. TTS on `models` (Piper), sentence-by-sentence audio with spoken citations (§8).
4. Low-data mode (§13.2).
5. Offline pack build job, manifest, delta updates, encrypted storage, key endpoint,
   7-day self-lock, wipe on revoke, MiniSearch offline search and browse (§13.3).
6. Offline question queue and notification on answer; offline event upload.
7. Choose and record the TTS voice after testing outdoors with the owner.

Acceptance
- [ ] Voice question → first spoken words p90 ≤ 9 s on a 4G connection (measured, 20 runs).
- [ ] Audio never written to disk or storage (test asserts no file/S3 writes during voice).
- [ ] Offline (airplane mode): search and browse work; a queued question is answered and
      notified after reconnect.
- [ ] Revoked device: pack deleted on next connect; pack refuses to open after 7 days
      without key refresh (test with mocked clock).
- [ ] A text question and answer uses ≤ 10 KB transferred (measured).
- [ ] Offline pack ≤ 5 MB compressed.

**Stop and report** measured data use and latency.

---

## M5 — Harden and field test (weeks 10 to 12)

**Goal:** safe for 5 to 10 real officers for two weeks, with evidence for the pitch.

Tasks
1. Walk the full validation table (§9.4); add hypothesis fuzz tests for every request model,
   the voice protocol and the upload path.
2. Security review: IAM least privilege check, S3 policies, RDS TLS enforcement, Caddy headers,
   dependency scan (pip-audit, npm audit), container scan (trivy), secret scan.
3. Verification judge in place with `limited_verification` fallback (§2.3).
4. Monitoring: CloudWatch alarms (§16), audit checkpoint nightly + weekly chain verification,
   cost dashboard for Bedrock.
5. Backup and **one timed restore** to a fresh RDS instance; record the time.
6. Short terms of use shown at enrolment (owner supplies text; placeholder until then)
   (watch-out W3).
7. Field test: invite 5 to 10 officers; weekly review of feedback marked wrong; fix and re-eval.
8. Pitch metrics sheet generated from the database: usage, refusal rate, faithfulness on a
   human-checked sample, latency, top topics (aggregates only).

Acceptance
- [ ] All §14 prototype targets met on the latest eval run.
- [ ] No high or critical findings open from scans.
- [ ] Restore completed within 4 hours with ≤ 1 hour of data lost.
- [ ] Every "wrong" feedback from the field test has an error code and a resolution.
- [ ] Owner signs off the metrics sheet.

**Stop and report** the final eval, scan results, restore time and field-test summary.

---

## Out of scope (do not build unless the owner asks)

Other agencies' tenants · local languages · self-hosted LLM or GPU serving · Kubernetes ·
second region and failover · Vault · HR system integration beyond the roster/deactivate
endpoints · native app wrapper · court judgments · answer translation.

## Prompt to start Claude Code

> Read `CLAUDE.md`, `docs/SPEC.md` and `docs/BUILD_PLAN.md` in full. Summarise the
> architecture and the M0 tasks back to me in 15 lines, list anything that is unclear or
> contradictory, then start M0. Do not move to M1 until I approve the M0 acceptance results.
