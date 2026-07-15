"""
llm-hello-py — Daari secrets-binding smoke test app.

A minimal FastAPI app that proves an LLM Gateway service binding made
its way into a running pod's environment via `c2a daari secrets bind`.

Required environment variables (all fail-fast at import time if missing):
    OPENAI_API_KEY
    OPENAI_BASE_URL
Optional:
    LLM_MODEL   (default: llama-3.1-8b-instant)

Endpoints:
    GET /          simple HTML landing page linking to /llm-check
    GET /llm-check calls the Daari LLM Gateway with a trivial prompt, returns JSON
"""
import os
import sys

import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

REQUIRED_ENV_VARS = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
)


def _check_required_env() -> None:
    """Fail loudly (and immediately) if any required env var is missing.

    This is intentional: a silently-missing binding is exactly the bug
    class this demo app exists to surface (coordinator#187). Better to
    crash on boot with a clear message than to serve requests that will
    fail confusingly later at connection time.
    """
    missing = [name for name in REQUIRED_ENV_VARS if not os.environ.get(name)]
    if missing:
        sys.stderr.write(
            "FATAL: llm-hello-py is missing required environment variable(s): "
            f"{', '.join(missing)}\n"
            "These should come from a Daari service binding "
            "(see `c2a daari secrets bind`). Refusing to start.\n"
        )
        raise SystemExit(1)


_check_required_env()

OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]
OPENAI_BASE_URL = os.environ["OPENAI_BASE_URL"]
LLM_MODEL = os.environ.get("LLM_MODEL", "llama-3.1-8b-instant")

app = FastAPI(title="llm-hello-py")


@app.get("/", response_class=HTMLResponse)
def root() -> str:
    return f"""<!doctype html>
<html>
  <head><title>llm-hello-py</title></head>
  <body style="font-family: sans-serif; max-width: 640px; margin: 4rem auto;">
    <h1>llm-hello-py</h1>
    <p>Daari secrets-binding smoke test app.</p>
    <p>Configured to talk to <code>{OPENAI_BASE_URL}</code> using model <code>{LLM_MODEL}</code>.</p>
    <p><a href="/llm-check">GET /llm-check</a> &mdash; calls the Daari LLM Gateway
       with a trivial prompt.</p>
  </body>
</html>
"""


@app.get("/llm-check")
def llm_check():
    try:
        resp = httpx.post(
            f"{OPENAI_BASE_URL}/v1/chat/completions",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            json={
                "model": LLM_MODEL,
                "messages": [{"role": "user", "content": "Reply with just the word: pong"}],
                "max_tokens": 10,
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        reply = data["choices"][0]["message"]["content"]
        return JSONResponse({
            "ok": True,
            "model": LLM_MODEL,
            "reply": reply,
        })
    except Exception as e:  # noqa: BLE001 - deliberately broad: surface any failure as ok:false
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
