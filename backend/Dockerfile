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

# prod: runtime dependencies only, non-root.
FROM base AS prod
RUN uv sync --no-dev --no-install-project
COPY alembic.ini ./
COPY app ./app
COPY migrations ./migrations
RUN useradd --system --uid 10001 --no-create-home app
USER 10001
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--proxy-headers", "--forwarded-allow-ips", "*"]
