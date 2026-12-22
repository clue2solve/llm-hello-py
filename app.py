"""speech-hello-py: a small test app for speech through the Daari LLM Gateway.

Type text and hear it, record or upload audio and read the transcript, and see
in plain words why the gateway refuses when it does.

Where the gateway address and token come from
    Only from the service binding. `c2a llm bind <app> <binding>` writes one JSON
    document into the app's environment as C2A_SYSTEM_ENV:

        {"variables": {}, "secrets": {},
         "binding": {"<instance>": {"OPENAI_BASE_URL": "https://...",
                                    "OPENAI_API_KEY": "<token>"}}}

    There is no other setting for either value, and neither the token nor the
    text, audio or transcripts are ever logged.

The app starts without a binding and says so on its page. The platform only binds
an app that is up (Ready), so an app that exits when it is unbound can't be bound.

Endpoints
    GET  /                the page
    GET  /healthz         liveness, never calls the gateway
    GET  /api/status      what is bound, which models and voices are offered
    GET  /llm-check       one short chat call (cached for 30 seconds)
    POST /speech-check    speak a phrase, transcribe it back, compare   (access code)
    POST /api/speak       text to WAV audio                              (access code)
    POST /api/transcribe  audio file to text                             (access code)

Speech calls cost money, so they need an access code. It is a normal Daari
Secret with one key, ACCESS_CODE, bound to the app the same way.
"""
from __future__ import annotations

import base64
import difflib
import hmac
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import openai
from fastapi import FastAPI, File, Form, Header, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

MAX_TEXT_CHARS = 1000
MAX_AUDIO_BYTES = 10 * 1024 * 1024
CHAT_MODEL = "auto"
CHECK_PHRASE = "Hello from Clue to App. The speech gateway is working."
# WAV on purpose: the gateway makes it without any extra encoder.
AUDIO_FORMAT = "wav"
C2A_HEADERS = ("x-c2a-request-id", "x-c2a-provider", "x-c2a-model", "x-c2a-units", "x-c2a-cost-usd")

PAGE = (Path(__file__).parent / "page.html").read_text(encoding="utf-8")

app = FastAPI(title="speech-hello-py", docs_url=None, redoc_url=None, openapi_url=None)


# ---------------------------------------------------------------- the binding


class Gateway:
    """The bound gateway: its address and token, plus the binding's name."""

    def __init__(self, name: str, base_url: str, token: str) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/").removesuffix("/v1")
        self._token = token

    @property
    def api(self) -> str:
        return f"{self.base_url}/v1"

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).netloc

    def token_expires_at(self) -> int | None:
        """The token's own expiry, read from its claims (not verified here)."""
        try:
            part = self._token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            return int(claims["exp"])
        except (IndexError, KeyError, TypeError, ValueError):
            return None

    def sdk(self) -> openai.OpenAI:
        return openai.OpenAI(api_key=self._token, base_url=self.api, max_retries=0, timeout=130.0)

    def get(self, path: str) -> httpx.Response:
        return httpx.get(
            f"{self.api}{path}", headers={"Authorization": f"Bearer {self._token}"}, timeout=15.0
        )


def _bindings() -> dict[str, dict[str, Any]]:
    try:
        env = json.loads(os.environ.get("C2A_SYSTEM_ENV") or "{}")
    except ValueError:
        return {}
    bound = env.get("binding") if isinstance(env, dict) else None
    if not isinstance(bound, dict):
        return {}
    return {str(k): v for k, v in sorted(bound.items()) if isinstance(v, dict)}


def bound_gateway() -> Gateway | None:
    for name, values in _bindings().items():
        url, token = values.get("OPENAI_BASE_URL"), values.get("OPENAI_API_KEY")
        if isinstance(url, str) and url.strip() and isinstance(token, str) and token.strip():
            return Gateway(name, url.strip(), token.strip())
    return None


def access_code() -> str | None:
    for values in _bindings().values():
        code = values.get("ACCESS_CODE")
        if isinstance(code, str) and code.strip():
            return code.strip()
    return None


# ------------------------------------------------------ refusals in plain words

NOT_BOUND = (
    "This app isn't bound to an LLM Gateway yet. Run: c2a llm create <name>, then "
    "c2a llm bind <this app> <the binding name it prints>."
)
PLAIN = {
    "speech_not_enabled": "Speech is off for this gateway instance. A project admin has to turn it on "
    "and choose which models it may use.",
    "model_not_allowed": "The gateway has no model it may use for this. Either the model isn't on this "
    "instance's allowed list, or its provider has no key on the gateway yet.",
    "spend_cap_reached": "This instance has reached its speech spending cap for the month.",
    "too_many_concurrent_requests": "Too many speech calls are running at once. Try again in a moment.",
    "unsupported_option": "None of the allowed models can handle this request as sent.",
    "model_retired": "That model has been retired.",
    "upstream_unavailable": "The speech provider couldn't be reached or is over its limit.",
    "upstream_error": "The speech provider refused the request. Its key or request format may be wrong.",
    "request_too_large": "That is larger than the gateway accepts.",
    "file_too_large": "That audio file is larger than the gateway accepts.",
    "unauthorized": "The gateway refused this app's token. It may have expired or been revoked. "
    "Bind the app again.",
    "unreachable": "The gateway couldn't be reached from this app.",
}


class Refused(Exception):
    def __init__(self, status: int, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail

    def body(self) -> dict[str, Any]:
        plain = PLAIN.get(self.code) or self.detail or "The gateway refused the call."
        return {"ok": False, "code": self.code, "message": plain, "detail": self.detail, "status": self.status}


def _refusal(status: int, body: Any) -> Refused:
    """The gateway's error body, in either of its two shapes, as a Refused."""
    error = body.get("error") if isinstance(body, dict) and "error" in body else body
    code, detail = "", ""
    if isinstance(error, dict):
        code = str(error.get("code") or "")
        inner = error.get("message") or error.get("detail") or ""
        if isinstance(inner, dict):
            code, inner = str(inner.get("code") or code), inner.get("message") or ""
        detail = str(inner)
    if status == 401:
        code = "unauthorized"
    return Refused(status, code or f"http_{status}", detail[:300])


def _guard(call: Any) -> Any:
    try:
        return call()
    except openai.APIStatusError as exc:
        # The SDK hands over what was under "error" when there is one.
        raise _refusal(exc.status_code, exc.body) from None
    except (openai.APIConnectionError, httpx.HTTPError):
        raise Refused(502, "unreachable") from None


def _read(gateway: Gateway, path: str) -> dict[str, Any]:
    resp = _guard(lambda: gateway.get(path))
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200:
        raise _refusal(resp.status_code, body)
    return body if isinstance(body, dict) else {}


@app.exception_handler(Refused)
def _on_refused(_request: Any, exc: Refused) -> JSONResponse:
    return JSONResponse(exc.body(), status_code=exc.status if exc.status >= 400 else 502)


def _need_gateway() -> Gateway:
    gateway = bound_gateway()
    if gateway is None:
        raise Refused(503, "not_bound", NOT_BOUND)
    return gateway


def _need_code(given: str | None) -> None:
    code = access_code()
    if code is None:
        raise Refused(
            503,
            "no_access_code",
            "Speech calls cost money, so this app needs an access code first. Create a Daari Secret "
            "with the key ACCESS_CODE and bind it to this app.",
        )
    if not hmac.compare_digest((given or "").strip().encode(), code.encode()):
        raise Refused(403, "wrong_access_code", "Enter this app's access code to use speech.")


def _facts(headers: Any) -> dict[str, str]:
    return {name.removeprefix("x-c2a-"): headers[name] for name in C2A_HEADERS if name in headers}


# ------------------------------------------------------------------- the calls


def _speak(gateway: Gateway, text: str, model: str, voice: str) -> tuple[bytes, dict[str, str]]:
    raw = _guard(
        lambda: gateway.sdk().audio.speech.with_raw_response.create(
            model=model, voice=voice, input=text, response_format=AUDIO_FORMAT
        )
    )
    return raw.content, _facts(raw.headers)


def _transcribe(
    gateway: Gateway, audio: bytes, filename: str, content_type: str, model: str
) -> tuple[str, dict[str, str]]:
    raw = _guard(
        lambda: gateway.sdk().audio.transcriptions.with_raw_response.create(
            model=model, file=(filename, audio, content_type), response_format="json"
        )
    )
    return raw.parse().text, _facts(raw.headers)


_chat_lock = threading.Lock()
_chat_last: tuple[float, dict[str, Any]] | None = None


@app.get("/llm-check")
def llm_check() -> dict[str, Any]:
    """One short chat call. A good answer is kept for 30 s, so reloads are free."""
    global _chat_last
    gateway = _need_gateway()
    with _chat_lock:
        if _chat_last and time.monotonic() - _chat_last[0] < 30:
            return {**_chat_last[1], "cached": True}
        # Room to think: the default model reasons before it answers.
        raw = _guard(
            lambda: gateway.sdk().chat.completions.with_raw_response.create(
                model=CHAT_MODEL,
                messages=[{"role": "user", "content": "Reply with just the word: pong"}],
                max_tokens=200,
            )
        )
        body = json.loads(raw.content)
        reply = (body["choices"][0]["message"].get("content") or "").strip()
        result = {"ok": bool(reply), "reply": reply, "model": body.get("model"), "provider": body.get("provider")}
        if reply:
            _chat_last = (time.monotonic(), result)
        return result


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/status")
def status() -> dict[str, Any]:
    gateway = bound_gateway()
    if gateway is None:
        return {"bound": False, "message": NOT_BOUND}
    out: dict[str, Any] = {
        "bound": True,
        "binding": gateway.name,
        "gateway": gateway.host,
        "token_expires_at": gateway.token_expires_at(),
        "access_code_set": access_code() is not None,
        "connected": False,
        "chat_models": [],
        "speech": {"state": "off", "message": "", "tts": [], "stt": [], "voices": [], "portable_voices": []},
    }
    speech = out["speech"]
    try:
        models = _read(gateway, "/models").get("data") or []
    except Refused as exc:
        out["message"] = exc.body()["message"]
        speech["message"] = out["message"]
        return out
    out["connected"] = True
    out["chat_models"] = [m["id"] for m in models if m.get("capability") == "chat"]
    # The gateway lists provider:model entries only when that provider has a key,
    # but it lists the aliases regardless, so keep an alias only if it leads somewhere.
    live = {m["id"] for m in models if m.get("capability") == "speech" and not m.get("alias")}
    for m in models:
        if m.get("alias") and not live & set(m.get("targets") or []):
            continue
        if m.get("capability") == "speech" and m.get("operation") in ("tts", "stt"):
            speech[m["operation"]].append(
                {"id": m["id"], "alias": bool(m.get("alias")), "default": bool(m.get("default")),
                 "price": m.get("price"), "targets": m.get("targets") or []}
            )
    try:
        # Free to ask, and it names the reason when speech is refused.
        voices = _read(gateway, "/voices")
    except Refused as exc:
        speech["message"], speech["code"] = exc.body()["message"], exc.code
        return out
    speech["voices"] = voices.get("data") or []
    speech["portable_voices"] = voices.get("portable") or []
    if speech["tts"] or speech["stt"]:
        speech["state"] = "ready"
    else:
        speech["state"] = "waiting"
        speech["message"] = (
            "Speech is on for this instance, but no provider is ready. The gateway needs a provider key, "
            "and this instance needs that provider's models on its allowed list."
        )
    return out


class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    model: str = Field(default="tts-auto", min_length=1, max_length=200)
    voice: str = Field(default="narrator-en-f", min_length=1, max_length=200)


@app.post("/api/speak")
def speak(body: SpeakRequest, x_access_code: str | None = Header(default=None)) -> Response:
    gateway = _need_gateway()
    _need_code(x_access_code)
    audio, facts = _speak(gateway, body.text, body.model, body.voice)
    headers = {f"x-c2a-{k}": v for k, v in facts.items()}
    return Response(audio, media_type="audio/wav", headers=headers)


@app.post("/api/transcribe")
def transcribe(
    file: UploadFile = File(...),
    model: str = Form(default="stt-auto", max_length=200),
    x_access_code: str | None = Header(default=None),
) -> dict[str, Any]:
    gateway = _need_gateway()
    _need_code(x_access_code)
    audio = file.file.read(MAX_AUDIO_BYTES + 1)
    if len(audio) > MAX_AUDIO_BYTES:
        raise Refused(413, "too_large_here", "Use a clip under 10 MB.")
    if not audio:
        raise Refused(400, "empty_audio", "That recording is empty.")
    text, facts = _transcribe(
        gateway, audio, file.filename or "audio.wav", file.content_type or "audio/wav", model
    )
    return {"ok": True, "text": text, **facts}


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


@app.post("/speech-check")
def speech_check(x_access_code: str | None = Header(default=None)) -> dict[str, Any]:
    """Speak a phrase, transcribe the result, and compare the two."""
    gateway = _need_gateway()
    _need_code(x_access_code)
    audio, spoke = _speak(gateway, CHECK_PHRASE, "tts-auto", "narrator-en-f")
    heard, listened = _transcribe(gateway, audio, "check.wav", "audio/wav", "stt-auto")
    match = difflib.SequenceMatcher(None, _words(CHECK_PHRASE), _words(heard)).ratio()
    return {
        "ok": match >= 0.6,
        "roundtrip_match": round(match, 2),
        "said": CHECK_PHRASE,
        "heard": heard,
        "audio_bytes": len(audio),
        "tts": spoke,
        "stt": listened,
    }


@app.get("/", response_class=HTMLResponse)
def page() -> HTMLResponse:
    return HTMLResponse(
        PAGE,
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'self'; media-src blob:; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
            "Cache-Control": "no-store",
        },
    )
