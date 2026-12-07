"""Per-request context: request ID, body size cap, one access log line per request.

Pure ASGI (not BaseHTTPMiddleware) so SSE streaming is not buffered.
"""

import time
import traceback
from contextvars import ContextVar
from typing import Final

import structlog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.envelope import envelope_bytes
from app.core.ids import uuid7
from app.core.logging import get_logger

_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
log = get_logger("access")

# Paths allowed a larger body than the JSON cap (SPEC §6: uploads <= 200 MB).
LARGE_BODY_PATHS: Final[dict[str, int]] = {"/v1/admin/documents": 200 * 1024 * 1024}


def current_request_id() -> str | None:
    return _request_id.get()


class BodyTooLargeError(Exception):
    pass


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp, *, max_body_bytes: int) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        # Always generated here; a client-supplied ID is never trusted or echoed.
        request_id = str(uuid7())
        token = _request_id.set(request_id)
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)
        started = time.perf_counter()
        status_holder = {"status": 0}

        try:
            if scope["type"] == "websocket":
                await self.app(scope, receive, send)
                return

            limit = LARGE_BODY_PATHS.get(scope["path"], self.max_body_bytes)
            declared = _content_length(scope)
            if declared is not None and declared > limit:
                await _send_too_large(send, request_id)
                status_holder["status"] = 400
                return

            received = 0

            async def limited_receive() -> Message:
                nonlocal received
                message = await receive()
                if message["type"] == "http.request":
                    received += len(message.get("body", b""))
                    if received > limit:
                        raise BodyTooLargeError
                return message

            async def send_with_id(message: Message) -> None:
                if message["type"] == "http.response.start":
                    status_holder["status"] = message["status"]
                    headers = list(message.get("headers", []))
                    headers.append((b"x-request-id", request_id.encode()))
                    message = {**message, "headers": headers}
                await send(message)

            try:
                await self.app(scope, limited_receive, send_with_id)
            except BodyTooLargeError:
                if status_holder["status"] == 0:
                    await _send_too_large(send, request_id)
                    status_holder["status"] = 400
            except Exception as exc:
                # Log type and frames only: exception messages can carry user input
                # (e.g. a driver echoing a bad parameter), which must not reach logs.
                log.error(
                    "unhandled_exception",
                    exc_type=f"{type(exc).__module__}.{type(exc).__qualname__}",
                    frames=traceback.format_tb(exc.__traceback__),
                    caused_by=_exception_chain(exc),
                )
                if status_holder["status"] == 0:
                    await _send_error(send, 500, request_id)
                    status_holder["status"] = 500
        finally:
            log.info(
                "request",
                method=scope.get("method", "WS"),
                path=scope["path"],
                status=status_holder["status"],
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
            )
            structlog.contextvars.clear_contextvars()
            _request_id.reset(token)


def _exception_chain(exc: BaseException) -> list[dict[str, object]]:
    """Types and frames of chained causes (`raise ... from`, implicit context)."""
    chain: list[dict[str, object]] = []
    current = exc.__cause__ or exc.__context__
    while current is not None and len(chain) < 5:
        chain.append(
            {
                "exc_type": f"{type(current).__module__}.{type(current).__qualname__}",
                "frames": traceback.format_tb(current.__traceback__),
            }
        )
        current = current.__cause__ or current.__context__
    return chain


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


async def _send_too_large(send: Send, request_id: str) -> None:
    # SPEC §9.4: an oversized JSON body is a 400, not a 413.
    await _send_error(send, 400, request_id)


async def _send_error(send: Send, status: int, request_id: str) -> None:
    body = envelope_bytes(status, request_id)
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"x-request-id", request_id.encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
