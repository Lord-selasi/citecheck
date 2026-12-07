"""Error envelope (SPEC §12), request IDs, body cap (SPEC §9.4), health endpoints."""

import uuid
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from app.api import health
from app.core.envelope import UxMessage
from app.core.errors import ApiError
from app.main import create_app


class Body(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    name: str


@pytest.fixture
def app() -> FastAPI:
    app = create_app()

    @app.post("/test/echo")
    async def echo(body: Body) -> dict[str, str]:
        return {"name": body.name}

    @app.get("/test/conflict")
    async def conflict() -> None:
        raise ApiError(409, log_reason="test")

    @app.get("/test/limited")
    async def limited() -> None:
        raise ApiError(429)

    @app.get("/test/deactivated")
    async def deactivated() -> None:
        raise ApiError(403, message=UxMessage.DEACTIVATED)

    @app.get("/test/boom")
    async def boom() -> None:
        raise RuntimeError("SELECT secret FROM internal")

    return app


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


UX_FIXED_MESSAGES = {
    "That didn't work. Check your signal and try again.",
    "Too many questions in a short time. Try again in a few minutes.",
    "This account is no longer active. Contact your station administrator.",
}


def assert_envelope(
    response_json: dict[str, object],
    code: str,
    message: str = "That didn't work. Check your signal and try again.",
) -> None:
    error = response_json["error"]
    assert isinstance(error, dict)
    assert set(error) == {"code", "message", "request_id"}
    assert error["code"] == code
    assert error["message"] == message
    assert error["message"] in UX_FIXED_MESSAGES  # owner decision 2: UX.md §6.2 only
    uuid.UUID(str(error["request_id"]))


def test_healthz(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_every_response_has_a_request_id(client: TestClient) -> None:
    r1 = client.get("/healthz")
    r2 = client.get("/healthz", headers={"X-Request-ID": "attacker-chosen"})
    assert uuid.UUID(r1.headers["x-request-id"]).version == 7
    assert r2.headers["x-request-id"] != "attacker-chosen"


def test_unknown_path_is_not_found_envelope(client: TestClient) -> None:
    r = client.get("/nope")
    assert r.status_code == 404
    assert_envelope(r.json(), "not_found")


def test_validation_error_is_400_without_echoing_input(client: TestClient) -> None:
    r = client.post("/test/echo", json={"name": "ok", "extra": "SENSITIVE"})
    assert r.status_code == 400
    assert_envelope(r.json(), "invalid_request")
    assert "SENSITIVE" not in r.text


def test_strict_types(client: TestClient) -> None:
    r = client.post("/test/echo", json={"name": 123})
    assert r.status_code == 400


def test_api_error_maps_code(client: TestClient) -> None:
    r = client.get("/test/conflict")
    assert r.status_code == 409
    assert_envelope(r.json(), "conflict")


def test_rate_limited_uses_ux_wording(client: TestClient) -> None:
    r = client.get("/test/limited")
    assert r.status_code == 429
    assert_envelope(
        r.json(), "rate_limited", "Too many questions in a short time. Try again in a few minutes."
    )


def test_deactivated_uses_ux_wording(client: TestClient) -> None:
    r = client.get("/test/deactivated")
    assert r.status_code == 403
    assert_envelope(
        r.json(),
        "forbidden",
        "This account is no longer active. Contact your station administrator.",
    )


def test_unexpected_error_leaks_nothing(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    r = client.get("/test/boom")
    assert r.status_code == 500
    assert_envelope(r.json(), "internal")
    for leak in ("SELECT", "Traceback", "RuntimeError", "File ", "boom"):
        assert leak not in r.text
    # The server log has the detail, under the same request_id the client received.
    log = capsys.readouterr().out
    assert '"event":"unhandled_exception"' in log
    assert r.json()["error"]["request_id"] in log
    assert "builtins.RuntimeError" in log
    assert "in boom" in log  # the failing frame


def test_body_over_16kb_rejected_by_declared_length(client: TestClient) -> None:
    r = client.post("/test/echo", json={"name": "x" * 17_000})
    assert r.status_code == 400
    assert_envelope(r.json(), "invalid_request")


def test_body_over_16kb_rejected_when_streamed(client: TestClient) -> None:
    def chunks() -> Iterator[bytes]:
        yield b'{"name": "'
        for _ in range(20):
            yield b"x" * 1024
        yield b'"}'

    r = client.post(
        "/test/echo",
        content=chunks(),
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 400


def test_no_docs_or_schema_exposed(client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


async def _ok() -> None:
    return None


async def _fail() -> None:
    raise ConnectionError("down")


def test_readyz_green_when_all_checks_pass(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "CHECKS", {"database": _ok, "redis": _ok})
    r = client.get("/readyz")
    assert r.status_code == 200
    assert r.json() == {"status": "ready", "checks": {"database": "ok", "redis": "ok"}}


def test_readyz_503_when_any_check_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "CHECKS", {"database": _ok, "models": _fail})
    r = client.get("/readyz")
    assert r.status_code == 503
    assert r.json()["checks"] == {"database": "ok", "models": "fail"}
