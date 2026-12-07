"""/healthz (process alive) and /readyz (DB, Redis, models, Keycloak) — SPEC §16."""

import asyncio
from collections.abc import Awaitable, Callable

import httpx
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from app.core.config import get_settings
from app.core.db import ping_database
from app.core.logging import get_logger

router = APIRouter()
log = get_logger(__name__)

Check = Callable[[], Awaitable[None]]


async def _check_redis() -> None:
    client: Redis = Redis.from_url(get_settings().redis_url.get_secret_value())
    try:
        await client.ping()
    finally:
        await client.aclose()


async def _http_ok(url: str) -> None:
    async with httpx.AsyncClient(timeout=get_settings().readiness_timeout_s) as client:
        response = await client.get(url)
        response.raise_for_status()


async def _check_models() -> None:
    await _http_ok(f"{get_settings().models_url}/healthz")


async def _check_keycloak() -> None:
    await _http_ok(get_settings().keycloak_health_url)


CHECKS: dict[str, Check] = {
    "database": ping_database,
    "redis": _check_redis,
    "models": _check_models,
    "keycloak": _check_keycloak,
}


async def _run(name: str, check: Check, limit_s: float) -> tuple[str, str]:
    try:
        async with asyncio.timeout(limit_s):
            await check()
    except Exception as exc:  # any failure means "not ready"; the type is logged
        log.warning("readiness_check_failed", check=name, exc_type=type(exc).__name__)
        return name, "fail"
    return name, "ok"


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz() -> JSONResponse:
    limit_s = get_settings().readiness_timeout_s
    results = dict(
        await asyncio.gather(*(_run(name, check, limit_s) for name, check in CHECKS.items()))
    )
    ready = all(v == "ok" for v in results.values())
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "not_ready", "checks": results},
    )
