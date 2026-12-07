"""Internal models service (SPEC §2.1). Private Docker network only, never behind Caddy.

M0 provides /healthz only (owner decision I). /embed, /rerank, /pii and /tts arrive in
M1, M2 and M4.
"""

from fastapi import FastAPI

app = FastAPI(title="citecheck-models", docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}
