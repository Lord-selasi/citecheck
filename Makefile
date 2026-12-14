# CiteCheck developer commands (CLAUDE.md). Everything runs in Docker; no host Python.
# GNU Make 3.81 compatible (macOS default).

SHELL := /bin/sh
COMPOSE := docker compose --env-file .env -f infra/docker-compose.yml -p citecheck
GITLEAKS_IMAGE := zricethezav/gitleaks:v8.30.1

.PHONY: help env dev down logs migrate test lint ci secrets ingest collection eval e2e deploy

help:
	@echo "make dev | down | logs | migrate | test | lint | ci | secrets | ingest DOC=<pdf> META=<json> | SOURCES=<dir> UPLOADER=<service no> | collection COLLECTION=<path>|LIST=1 CURATOR=<service no> | eval | e2e"

env:
	@sh infra/local/init-env.sh

## Start the full local stack and wait until /readyz is green.
dev: env
	$(COMPOSE) up -d --build --wait
	@echo "Checking /readyz through Caddy..."
	@curl -fsk --retry 10 --retry-delay 3 --retry-all-errors https://localhost:8443/api/readyz && echo

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f --tail=100

## Apply Alembic migrations as app_owner (the only role that may change schema).
migrate: env
	$(COMPOSE) up -d --wait postgres
	$(COMPOSE) run --rm --no-deps api alembic upgrade head

## Unit and integration tests. Integration tests use the citecheck_test database.
test: env
	$(COMPOSE) up -d --wait postgres redis
	$(COMPOSE) run --rm --no-deps worker pytest
	$(COMPOSE) run --rm --no-deps models pytest
	if [ -f pwa/package.json ]; then cd pwa && npm run test; fi

lint: env
	$(COMPOSE) run --rm --no-deps worker sh -c "ruff check . && ruff format --check . && mypy"
	$(COMPOSE) run --rm --no-deps models sh -c "ruff check . && ruff format --check . && mypy"
	if [ -f pwa/package.json ]; then cd pwa && npm run lint && npx tsc --noEmit; fi

## Secret scan of the full git history and the working tree (gitleaks in Docker).
secrets:
	docker run --rm -v "$(CURDIR):/repo" $(GITLEAKS_IMAGE) git /repo --redact --no-banner
	docker run --rm -v "$(CURDIR):/repo" $(GITLEAKS_IMAGE) dir /repo --redact --no-banner --config /repo/infra/gitleaks-worktree.toml

ci: lint test secrets

# Needs the stack running (make dev). One PDF with a metadata JSON file, or a folder of
# PDFs with a metadata.csv (columns: see backend/app/ingest/bulk.py).
ingest:
	@test -n "$(UPLOADER)" && { { test -n "$(DOC)" && test -n "$(META)" && test -z "$(SOURCES)"; } || \
	  { test -n "$(SOURCES)" && test -z "$(DOC)$(META)"; }; } || \
	  { echo "usage: make ingest DOC=<pdf> META=<metadata.json> UPLOADER=<service number>"; \
	    echo "       make ingest SOURCES=<folder with metadata.csv> UPLOADER=<service number>"; exit 1; }
ifneq ($(SOURCES),)
	$(COMPOSE) run --rm --no-deps -v "$(abspath $(SOURCES)):/ingest/sources:ro" \
	  worker python -m scripts.ingest --sources /ingest/sources --uploader "$(UPLOADER)"
else
	$(COMPOSE) run --rm --no-deps \
	  -v "$(abspath $(DOC)):/ingest/document.pdf:ro" \
	  -v "$(abspath $(META)):/ingest/metadata.json:ro" \
	  worker python -m scripts.ingest --doc /ingest/document.pdf \
	  --meta /ingest/metadata.json --uploader "$(UPLOADER)"
endif

# Needs the stack running. Creates the missing levels of a collection path, or lists them.
collection:
	@test -n "$(CURATOR)" && test -n "$(COLLECTION)$(LIST)" || \
	  { echo 'usage: make collection COLLECTION="Law > Constitution" CURATOR=<service number>'; \
	    echo '       make collection LIST=1 CURATOR=<service number>'; exit 1; }
	$(COMPOSE) run --rm --no-deps worker python -m scripts.collection --curator "$(CURATOR)" \
	  $(if $(COLLECTION),--path "$(COLLECTION)") $(if $(LIST),--list)

eval:
	@echo "make eval arrives in M2 (BUILD_PLAN M2 task 9)." && exit 1

e2e:
	@echo "make e2e arrives in M3 (Playwright, run with --trace off)." && exit 1

deploy:
	@echo "make deploy arrives with the production setup (SPEC §16)." && exit 1
