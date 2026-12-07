"""Exception handlers that turn errors into the SPEC §12 envelope.

Unexpected exceptions are caught one level further out, in RequestContextMiddleware, so
the request ID is still bound when the 500 envelope is written.
"""

from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.envelope import UxMessage, envelope
from app.core.logging import get_logger
from app.core.request_context import current_request_id

log = get_logger(__name__)


class ApiError(Exception):
    """Raise from handlers to return the envelope with a known code."""

    def __init__(
        self,
        status_code: int,
        *,
        log_reason: str | None = None,
        message: UxMessage | None = None,
    ) -> None:
        super().__init__(log_reason or str(status_code))
        self.status_code = status_code
        self.log_reason = log_reason
        self.message = message


def error_response(status_code: int, message: UxMessage | None = None) -> JSONResponse:
    body = envelope(status_code, current_request_id(), message)
    return JSONResponse(status_code=status_code, content=body)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_request: Request, exc: ApiError) -> JSONResponse:
        log.info("api_error", status=exc.status_code, reason=exc.log_reason)
        return error_response(exc.status_code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def _validation(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # Log field locations and error types only, never the submitted values.
        problems = [{"loc": list(e.get("loc", ())), "type": e.get("type")} for e in exc.errors()]
        log.info("validation_failed", problems=problems)
        return error_response(HTTPStatus.BAD_REQUEST)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return error_response(exc.status_code)
