"""SPEC §7.1: only app/llm/gateway.py talks to the LLM (litellm or Bedrock clients)."""

import re
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[2] / "app"
FORBIDDEN = re.compile(
    r"^\s*(import litellm|from litellm)|bedrock-runtime|client\(\s*[\"']bedrock", re.MULTILINE
)


def test_only_gateway_reaches_the_llm() -> None:
    offenders = [
        str(path.relative_to(APP_DIR))
        for path in APP_DIR.rglob("*.py")
        if path.relative_to(APP_DIR).as_posix() != "llm/gateway.py"
        and FORBIDDEN.search(path.read_text())
    ]
    assert offenders == []


def test_pinned_litellm_installed() -> None:
    from importlib.metadata import version

    assert version("litellm") == "1.108.15"
