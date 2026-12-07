"""Error envelope body (SPEC §12): {"error": {"code", "message", "request_id"}}.

Messages are fixed per code so no internal detail (SQL, stack, input echo) can reach the
client. Detail goes to the log under the same request_id.
"""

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

MESSAGES: Final[dict[str, str]] = {
    "invalid_request": "The request is not valid.",
    "unauthenticated": "Sign in again.",
    "forbidden": "You do not have access to this.",
    "not_found": "Not found.",
    "conflict": "This conflicts with the current state.",
    "rate_limited": "Too many requests. Try again later.",
    "internal": "Unexpected error.",
    "degraded": "Service temporarily unavailable.",
}


def code_for(status_code: int) -> str:
    if status_code in CODE_FOR_STATUS:
        return CODE_FOR_STATUS[status_code]
    if 400 <= status_code < 500:
        return "invalid_request"
    return "internal"


def envelope(status_code: int, request_id: str | None) -> dict[str, dict[str, str | None]]:
    code = code_for(status_code)
    return {"error": {"code": code, "message": MESSAGES[code], "request_id": request_id}}


def envelope_bytes(status_code: int, request_id: str | None) -> bytes:
    return orjson.dumps(envelope(status_code, request_id))
