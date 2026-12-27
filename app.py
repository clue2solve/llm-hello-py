"""speech-hello-py: a small test app for speech through Daari.

Record your voice and read the transcript, type text and hear it, and see in
plain words why the gateway refuses when it does. The page is a small React app:
its source is in web/, and static/ holds the built files this server sends.

Where the gateway address and token come from
    Only from the service bindings. Binding a service writes one JSON document
    into the app's environment as C2A_SYSTEM_ENV:

        {"variables": {}, "secrets": {},
         "binding": {"<speech gateway>": {"SPEECH_BASE_URL": "https://...",
                                          "SPEECH_API_KEY": "<token>"},
                     "<llm gateway>": {"OPENAI_BASE_URL": "https://...",
                                       "OPENAI_API_KEY": "<token>"}}}

    Speech uses the Speech Gateway, and chat uses the LLM Gateway. While no Speech
    Gateway is bound, speech still goes through the LLM Gateway, as it did before.
    There is no other setting for these values, and neither a token nor the
    text, audio or transcripts are ever logged.

The app starts without a binding. The platform only binds an app that is up
(Ready), so an app that exits when it is unbound can't be bound.

Endpoints
    GET  /healthz         liveness, never calls the gateway; the only open one
    GET  /                the page, with /app.js and /app.css
    GET  /api/status      what is bound, which models and voices are offered
    GET  /llm-check       one short chat call (cached for 30 seconds)
    POST /speech-check    speak a phrase, transcribe it back, compare
    POST /api/speak       text to WAV audio
    POST /api/transcribe  audio file to text

Everything but /healthz needs the password, because every other route costs money
or says something about the binding. The password is a normal Daari Secret with
one key, ACCESS_CODE, bound to the app the same way. While none is bound the app
stays up and closed: it never opens without one.
"""
from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import hmac
import ipaddress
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
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

MAX_TEXT_CHARS = 1000
MAX_AUDIO_BYTES = 10 * 1024 * 1024
CHAT_MODEL = "auto"
CHECK_PHRASE = "Hello from Clue to App. The speech gateway is working."
# WAV on purpose: the gateway makes it without any extra encoder.
AUDIO_FORMAT = "wav"
C2A_HEADERS = ("x-c2a-request-id", "x-c2a-provider", "x-c2a-model", "x-c2a-units", "x-c2a-cost-usd")

STATIC = Path(__file__).parent / "static"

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


def _bound(prefix: str) -> Gateway | None:
    for name, values in _bindings().items():
        url, token = values.get(f"{prefix}_BASE_URL"), values.get(f"{prefix}_API_KEY")
        if isinstance(url, str) and url.strip() and isinstance(token, str) and token.strip():
            return Gateway(name, url.strip(), token.strip())
    return None


def chat_gateway() -> Gateway | None:
    return _bound("OPENAI")


def speech_gateway() -> Gateway | None:
    """The Speech Gateway, or the LLM Gateway while no Speech Gateway is bound."""
    return _bound("SPEECH") or _bound("OPENAI")


# ---------------------------------------------------------------- the password

MIN_PASSWORD_CHARS = 12
WRONG_ANSWER_DELAY_S = 1.0
WRONG_ANSWERS_ALLOWED = 10  # from one address, in one window
WRONG_ANSWER_WINDOW_S = 600.0

NO_PASSWORD = (
    "This app is closed: it has no password yet. Create a Daari Secret with the key ACCESS_CODE "
    "and bind it to this app."
)
SHORT_PASSWORD = (
    f"This app is closed: its password is shorter than {MIN_PASSWORD_CHARS} characters. "
    "Set a longer one and bind it again."
)
ASK_PASSWORD = "This page needs its password. Any user name works."

_wrong: dict[str, tuple[int, float]] = {}  # address -> (wrong answers, when the window ends)


def page_password() -> str | None:
    for values in _bindings().values():
        code = values.get("ACCESS_CODE")
        if isinstance(code, str) and code.strip():
            return code.strip()
    return None


def _given_password(header: str | None) -> bytes | None:
    """The password in a Basic sign-in, or None when there isn't one."""
    scheme, _, value = (header or "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        _user, colon, password = base64.b64decode(value.strip(), validate=True).partition(b":")
    except ValueError:
        return None
    return password if colon else None


def _same(a: bytes, b: bytes) -> bool:
    # Hashed first, so the comparison takes the same time whatever the lengths.
    return hmac.compare_digest(hashlib.sha256(a).digest(), hashlib.sha256(b).digest())


def _caller(request: Request) -> str | None:
    """The caller's public address, or None when the proxies in front don't show one.

    Each proxy adds the address it saw at the end of X-Forwarded-For, so the last
    public one is the nearest to the truth; earlier ones can be made up.
    """
    for part in reversed(",".join(request.headers.getlist("x-forwarded-for")).split(",")):
        try:
            ip = ipaddress.ip_address(part.strip())
        except ValueError:
            continue
        if ip.is_global:
            # One IPv6 customer holds a whole /64, so count it as one address.
            return str(ipaddress.ip_network(f"{ip}/64", strict=False)) if ip.version == 6 else str(ip)
    return None


def _count_wrong(caller: str) -> None:
    now = time.monotonic()
    if len(_wrong) >= 10_000:
        for key in [k for k, (_, ends) in _wrong.items() if ends <= now] or list(_wrong)[:5_000]:
            del _wrong[key]
    count, ends = _wrong.get(caller, (0, 0.0))
    _wrong[caller] = (count + 1, ends) if ends > now else (1, now + WRONG_ANSWER_WINDOW_S)


def _closed(status: int, code: str, message: str, path: str, headers: dict[str, str] | None = None) -> Response:
    headers = {"Cache-Control": "no-store", **(headers or {})}
    if path == "/":
        return PlainTextResponse(message, status_code=status, headers=headers)
    return JSONResponse({"ok": False, "code": code, "message": message}, status_code=status, headers=headers)


@app.middleware("http")
async def password_gate(request: Request, call_next: Any) -> Response:
    """Every route but /healthz, unknown paths included, sits behind this."""
    # The path the router matches on, not one rebuilt from the caller's Host header.
    path = request.scope["path"]
    if path == "/healthz":
        return await call_next(request)
    password = page_password()
    if password is None:
        return _closed(503, "no_password", NO_PASSWORD, path)
    if len(password) < MIN_PASSWORD_CHARS:
        return _closed(503, "short_password", SHORT_PASSWORD, path)
    # A browser adds the password to any request it makes here, so another site's
    # page must not be able to make one. Following a link to the page itself is fine.
    if path != "/" and request.headers.get("sec-fetch-site", "none") not in ("same-origin", "none"):
        return _closed(403, "other_site", "Open this app's own page to use it.", path)
    # Wrong answers are slowed for everyone, and refused for a while only from the
    # address that keeps sending them, so a stranger can't shut anyone else out.
    caller = _caller(request)
    count, ends = _wrong.get(caller, (0, 0.0)) if caller else (0, 0.0)
    left = int(ends - time.monotonic()) + 1
    if count >= WRONG_ANSWERS_ALLOWED and left > 0:
        return _closed(
            429, "too_many_tries", "Too many wrong passwords from your address. Try again in a few minutes.",
            path, {"Retry-After": str(left)},
        )
    given = _given_password(request.headers.get("authorization"))
    if given is not None and _same(given, password.encode()):
        if caller:
            _wrong.pop(caller, None)
        return await call_next(request)
    if given is not None:
        if caller:
            _count_wrong(caller)
        await asyncio.sleep(WRONG_ANSWER_DELAY_S)
    return _closed(
        401, "password_needed", ASK_PASSWORD, path,
        {"WWW-Authenticate": 'Basic realm="speech-hello", charset="UTF-8"'},
    )


# ------------------------------------------------------ refusals in plain words

NOT_BOUND = (
    "This app isn't bound to a gateway for speech yet. Create a Speech Gateway in Daari, "
    "then bind it to this app."
)
NO_CHAT = (
    "This app isn't bound to an LLM Gateway, so it can't chat. Speech doesn't need one. For chat, "
    "create an LLM Gateway in Daari, then bind it to this app."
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


def _need_speech() -> Gateway:
    gateway = speech_gateway()
    if gateway is None:
        raise Refused(503, "not_bound", NOT_BOUND)
    return gateway


def _need_chat() -> Gateway:
    gateway = chat_gateway()
    if gateway is None:
        raise Refused(503, "not_bound", NO_CHAT)
    return gateway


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
    gateway = _need_chat()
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
    gateway, chat = speech_gateway(), chat_gateway()
    if gateway is None:
        return {"bound": False, "message": NOT_BOUND}
    out: dict[str, Any] = {
        "bound": True,
        "binding": gateway.name,
        "gateway": gateway.host,
        "token_expires_at": gateway.token_expires_at(),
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
    chat_models = models
    if chat is not None and chat.name != gateway.name:
        try:
            chat_models = _read(chat, "/models").get("data") or []
        except Refused:
            chat_models = []  # speech works without chat; /llm-check names the reason
    if chat is not None:
        out["chat_models"] = [m["id"] for m in chat_models if m.get("capability") == "chat"]
    # The gateway lists provider:model entries only when that provider has a key,
    # but it lists the aliases regardless, so keep an alias only if it leads somewhere.
    live = {m["id"] for m in models if m.get("capability") == "speech" and not m.get("alias")}
    for m in models:
        # Speaker labels need a model that can tell voices apart, and this page shows plain text.
        if m["id"] == "stt-diarize":
            continue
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
def speak(body: SpeakRequest) -> Response:
    gateway = _need_speech()
    audio, facts = _speak(gateway, body.text, body.model, body.voice)
    headers = {f"x-c2a-{k}": v for k, v in facts.items()}
    return Response(audio, media_type="audio/wav", headers=headers)


@app.post("/api/transcribe")
def transcribe(
    file: UploadFile = File(...),
    model: str = Form(default="stt-auto", max_length=200),
) -> dict[str, Any]:
    gateway = _need_speech()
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
def speech_check() -> dict[str, Any]:
    """Speak a phrase, transcribe the result, and compare the two."""
    gateway = _need_speech()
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


PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "media-src blob:; img-src data:; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
    "Permissions-Policy": "microphone=(self), camera=(), geolocation=()",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-cache",  # kept, but checked with the server each time
}


@app.get("/")
def page() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers=PAGE_HEADERS)


@app.get("/app.js")
def script() -> FileResponse:
    return FileResponse(STATIC / "app.js", media_type="text/javascript", headers=PAGE_HEADERS)


@app.get("/app.css")
def style() -> FileResponse:
    return FileResponse(STATIC / "app.css", media_type="text/css", headers=PAGE_HEADERS)
