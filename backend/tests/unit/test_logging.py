from typing import Any

from app.core.logging import REDACTED, scrub_forbidden_keys


def test_forbidden_keys_are_redacted() -> None:
    event: dict[str, Any] = {
        "event": "x",
        "question": "who is the suspect",
        "Transcript": "spoken words",
        "answer_json": {"sentences": []},
        "access_token": "eyJ...",
        "user_id": "u1",
        "latency_ms": 12,
    }
    out = scrub_forbidden_keys(None, "info", event)
    assert out["question"] == REDACTED
    assert out["Transcript"] == REDACTED
    assert out["answer_json"] == REDACTED
    assert out["access_token"] == REDACTED
    assert out["user_id"] == "u1"
    assert out["latency_ms"] == 12
