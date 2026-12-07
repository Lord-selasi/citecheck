"""Error envelope body (SPEC §12): {"error": {"code", "message", "request_id"}}.

The message is always fixed wording from docs/UX.md §6.2, so no internal detail (SQL,
stack, input echo) can reach the client. Detail goes to the server log under the same
request_id.
"""

import enum
from typing import Final

import orjson

# SPEC §12 codes, plus `internal` for unexpected failures (the spec list has no 500 code;
# recorded in DECISIONS.md).
CODE_FOR_STATUS: Final[dict[int, str]] = {
    400: "invalid_request",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    429: "rate_limited",
    500: "internal",
    503: "degraded",
}


class UxMessage(enum.StrEnum):
    """Client-facing wording, copied exactly from docs/UX.md §6.2 (owner decision 2)."""

    GENERIC_ERROR = "That didn't work. Check your signal and try again."
    RATE_LIMITED = "Too many questions in a short time. Try again in a few minutes."
    DEACTIVATED = "This account is no longer active. Contact your station administrator."


# Default wording per code. Only UX.md text is ever sent; anything without its own UX
# message gets the generic one.
DEFAULT_MESSAGE: Final[dict[str, UxMessage]] = {
    "rate_limited": UxMessage.RATE_LIMITED,
}


def code_for(status_code: int) -> str:
    if status_code in CODE_FOR_STATUS:
        return CODE_FOR_STATUS[status_code]
    if 400 <= status_code < 500:
        return "invalid_request"
    return "internal"


def envelope(
    status_code: int, request_id: str | None, message: UxMessage | None = None
) -> dict[str, dict[str, str | None]]:
    code = code_for(status_code)
    text = message or DEFAULT_MESSAGE.get(code, UxMessage.GENERIC_ERROR)
    return {"error": {"code": code, "message": text.value, "request_id": request_id}}


def envelope_bytes(status_code: int, request_id: str | None) -> bytes:
    return orjson.dumps(envelope(status_code, request_id))
