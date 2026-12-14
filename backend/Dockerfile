# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.13.9 AS uv

FROM python:3.12.16-slim-bookworm AS base
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_FROZEN=1 \
    PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
# wamerican: /usr/share/dict/words for the text-layer dictionary check (SPEC §6 step 3).
RUN apt-get update \
 && apt-get install -y --no-install-recommends wamerican \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY pyproject.toml uv.lock ./

# dev: includes test and lint tools; source is bind-mounted by docker compose.
FROM base AS dev
RUN uv sync --no-install-project
COPY . .

# ingest: runtime dependencies plus the ingest group (Docling, CPU PyTorch, OpenCV) and the
# Docling model weights. Weights are fetched once, here, from Hugging Face (layout and
# table models) and ModelScope (RapidOCR), checked against pinned SHA-256s, and only the
# checked files are kept. At run time the worker is offline: no model hub is contacted.
FROM base AS ingest
RUN uv sync --no-dev --no-install-project --group ingest
COPY docling-models.sha256 /opt/docling-models.sha256
RUN docling-tools models download -o /tmp/models layout tableformer rapidocr \
 && cd /tmp/models && sha256sum --strict -c /opt/docling-models.sha256 \
 && awk '{print $2}' /opt/docling-models.sha256 | while read -r f; do \
      mkdir -p "/opt/docling-models/$(dirname "$f")" && cp "$f" "/opt/docling-models/$f"; done \
 && rm -rf /tmp/models /root/.cache
ENV DOCLING_ARTIFACTS_PATH=/opt/docling-models \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1

# worker-dev: ingest plus test and lint tools. Tests and lint run here, since it is a
# superset of the api's dependencies.
FROM ingest AS worker-dev
RUN uv sync --no-install-project --group ingest
COPY . .

# worker: non-root.
FROM ingest AS worker
COPY alembic.ini ./
COPY app ./app
COPY migrations ./migrations
COPY scripts ./scripts
RUN useradd --system --uid 10001 --no-create-home app
USER 10001
CMD ["arq", "app.worker.WorkerSettings"]

# prod: the api. Runtime dependencies only (no Docling or PyTorch), non-root.
FROM base AS prod
RUN uv sync --no-dev --no-install-project
COPY alembic.ini ./
COPY app ./app
COPY migrations ./migrations
RUN useradd --system --uid 10001 --no-create-home app
USER 10001
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--proxy-headers", "--forwarded-allow-ips", "*"]
