from __future__ import annotations

# --- types.py ---
"""Provider-neutral request/response types and the error hierarchy the client reacts to."""


from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel

Role = Literal["user", "assistant"]


@dataclass(frozen=True)
class Image:
    data: bytes
    mime: str = "image/png"


@dataclass(frozen=True)
class Message:
    role: Role
    content: str
    images: tuple[Image, ...] = ()  # sent as inline image parts to vision-capable providers


@dataclass(frozen=True)
class Request:
    messages: tuple[Message, ...]
    system: str | None
    temperature: float
    max_output_tokens: int
    timeout_s: float
    schema: type[BaseModel] | None = None
    tools: tuple[dict[str, Any], ...] = ()
    tool_choice: Literal["auto", "any"] = "auto"


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0  # part of input_tokens the provider served from its prompt cache


@dataclass
class LLMResponse:
    text: str
    model: str
    usage: Usage = field(default_factory=Usage)
    latency_ms: int = 0
    cached: bool = False
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


class LLMError(Exception):
    """Base class. Anything else raised by a provider is a bug."""


class TransientError(LLMError):
    """Timeout, network drop, 5xx, empty reply. Safe to retry."""

    def __init__(self, msg: str, timeout: bool = False):
        super().__init__(msg)
        # A timed-out model is likely to time out again: try the other model instead.
        self.timeout = timeout


class RateLimitError(LLMError):
    """Provider returned 429."""

    def __init__(self, msg: str, retry_after: float | None = None, daily: bool = False):
        super().__init__(msg)
        self.retry_after = retry_after
        self.daily = daily  # the per-day quota is gone, not just the per-minute one


class BudgetExceededError(LLMError):
    """Our own guard refused the call before it reached the provider."""

    def __init__(self, msg: str, retry_after: float | None = None):
        super().__init__(msg)
        self.retry_after = retry_after


class InvalidRequestError(LLMError):
    """4xx other than 429: bad key, bad model, bad schema. Retrying will not help."""

    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


class ConfigRetry(LLMError):
    """The provider rejected an optional setting; it has been dropped, retry right away."""


class StructuredOutputError(LLMError):
    """The model's JSON did not match the schema, even after one repair attempt."""

# --- cache.py ---
"""On-disk response cache (SQLite). The same request twice costs one API call."""


import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CacheHit:
    text: str
    model: str


class ResponseCache:
    def __init__(self, path: Path, ttl_s: int, enabled: bool = True):
        self.enabled = enabled
        self._ttl = ttl_s
        self._db: sqlite3.Connection | None = None
        if enabled:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(path, check_same_thread=False)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS responses ("
                "key TEXT PRIMARY KEY, text TEXT NOT NULL, model TEXT NOT NULL, created REAL NOT NULL)"
            )
            self._db.commit()

    @staticmethod
    def make_key(**parts: object) -> str:
        blob = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def get(self, key: str) -> CacheHit | None:
        if self._db is None:
            return None
        row = self._db.execute(
            "SELECT text, model, created FROM responses WHERE key = ?", (key,)
        ).fetchone()
        if row is None or time.time() - row[2] > self._ttl:
            return None
        return CacheHit(text=row[0], model=row[1])

    def put(self, key: str, text: str, model: str) -> None:
        if self._db is None:
            return
        self._db.execute(
            "INSERT OR REPLACE INTO responses (key, text, model, created) VALUES (?, ?, ?, ?)",
            (key, text, model, time.time()),
        )
        self._db.commit()

# --- rate_limiter.py ---
"""Local credit guard: per-model requests-per-minute and requests-per-day caps.

The daily count is saved to disk, so restarting the server or re-running tests does not
reset it. Gemini's free-tier daily quota resets at midnight Pacific time, so we do too.
"""


import asyncio
import json
import os
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


QUOTA_TZ = ZoneInfo("America/Los_Angeles")


@dataclass(frozen=True)
class Limits:
    rpm: int
    rpd: int


class UsageGuard:
    def __init__(self, state_file: Path, limits: dict[str, Limits], max_wait_s: float = 2.0):
        self._file = state_file
        self._limits = limits
        self._max_wait = max_wait_s
        self._minute: dict[str, deque[float]] = {m: deque() for m in limits}
        self._lock = asyncio.Lock()
        self._state = self._load()

    # -- persistence ---------------------------------------------------------

    @staticmethod
    def _today() -> str:
        return datetime.now(QUOTA_TZ).date().isoformat()

    def _fresh(self) -> dict:
        return {"day": self._today(), "counts": {}, "exhausted": []}

    def _load(self) -> dict:
        try:
            state = json.loads(self._file.read_text("utf-8"))
        except (FileNotFoundError, ValueError):
            return self._fresh()
        return state if state.get("day") == self._today() else self._fresh()

    def _save(self) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state), "utf-8")
        os.replace(tmp, self._file)  # atomic: a crash never leaves a half-written file

    # -- queries -------------------------------------------------------------

    def remaining_today(self, model: str) -> int:
        if self._state.get("day") != self._today():
            self._state = self._fresh()
        if model in self._state["exhausted"]:
            return 0
        return max(0, self._limits[model].rpd - self._state["counts"].get(model, 0))

    def report(self) -> dict[str, dict[str, int]]:
        return {
            m: {"used_today": self._state["counts"].get(m, 0), "left_today": self.remaining_today(m)}
            for m in self._limits
        }

    # -- the gate ------------------------------------------------------------

    async def acquire(self, model: str) -> None:
        """Reserve one request for `model`, or raise BudgetExceededError."""
        limits = self._limits[model]
        async with self._lock:
            self._state = self._load()  # pick up counts written by other processes
            if self.remaining_today(model) <= 0:
                raise BudgetExceededError(f"{model}: daily budget used up")

            window = self._minute[model]
            now = time.monotonic()
            while window and now - window[0] >= 60:
                window.popleft()
            if len(window) >= limits.rpm:
                wait = 60 - (now - window[0])
                if wait > self._max_wait:
                    # Don't stall the user; let the client try another model instead.
                    raise BudgetExceededError(
                        f"{model}: per-minute budget used, frees in {wait:.0f}s", retry_after=wait
                    )
                await asyncio.sleep(wait)
                window.popleft()

            window.append(time.monotonic())
            self._state["counts"][model] = self._state["counts"].get(model, 0) + 1
            self._save()

    def mark_exhausted(self, model: str) -> None:
        """The provider says the daily quota is gone; stop trying this model today."""
        if model not in self._state["exhausted"]:
            self._state["exhausted"].append(model)
            self._save()

# --- providers.py ---
"""Provider adapters. Each turns a `Request` into one API call and maps its errors to ours.

Providers never retry, cache or count quota: that is the client's job.
"""


import asyncio
import re
import time
from collections.abc import AsyncIterator, Sequence
from typing import Protocol




class Provider(Protocol):
    name: str

    async def generate(self, req: Request, model: str) -> LLMResponse: ...

    def stream(self, req: Request, model: str) -> AsyncIterator[str]: ...


# Gemini 429 bodies carry e.g. 'retryDelay': '17s'
_RETRY_DELAY_RE = re.compile(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s")
_GEN_RE = re.compile(r"gemini-(\d+)")


def _network_error_types() -> tuple[type[Exception], ...]:
    """The SDK has used both httpx and httpx2; catch whichever is installed."""
    found: list[type[Exception]] = []
    for name in ("httpx", "httpx2"):
        try:
            mod = __import__(name)
            found += [mod.TimeoutException, mod.TransportError]
        except (ImportError, AttributeError):
            pass
    return tuple(found)


class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str, thinking: str = "minimal"):
        from google import genai
        from google.genai import types

        self._types = types
        self._client = genai.Client(api_key=api_key)
        self._thinking = thinking  # minimal | low | default
        # Per-model downgrade after a rejection: minimal -> low -> default (send nothing).
        self._thinking_for: dict[str, str] = {}

    def _level(self, model: str) -> str:
        return self._thinking_for.get(model, self._thinking)

    def _thinking_config(self, model: str):
        """Gemini 2.x takes a token budget; Gemini 3+ takes a level."""
        level = self._level(model)
        if level == "default":
            return None
        t = self._types
        m = _GEN_RE.search(model)
        if m and int(m.group(1)) < 3:
            budget = 0 if level == "minimal" else 1024
            if "pro" in model and budget == 0:
                budget = 128  # 2.5 Pro cannot switch thinking off fully
            return t.ThinkingConfig(thinking_budget=budget)
        lv = t.ThinkingLevel.MINIMAL if level == "minimal" else t.ThinkingLevel.LOW
        return t.ThinkingConfig(thinking_level=lv)

    # -- request building --------------------------------------------------

    def _contents(self, req: Request):
        t = self._types
        return [
            t.Content(
                role="model" if m.role == "assistant" else "user",
                parts=[t.Part(text=m.content)]
                + [t.Part.from_bytes(data=img.data, mime_type=img.mime) for img in m.images],
            )
            for m in req.messages
        ]

    def _config(self, req: Request, model: str):
        t = self._types
        cfg: dict = {
            "temperature": req.temperature,
            "max_output_tokens": req.max_output_tokens,
        }
        if req.system:
            cfg["system_instruction"] = req.system
        if req.tools:
            decls = [
                t.FunctionDeclaration(
                    name=tool["name"],
                    description=tool.get("description", ""),
                    parameters_json_schema=tool.get("parameters") or {"type": "object", "properties": {}},
                )
                for tool in req.tools
            ]
            cfg["tools"] = [t.Tool(function_declarations=decls)]
            mode = "ANY" if req.tool_choice == "any" else "AUTO"
            cfg["tool_config"] = t.ToolConfig(
                function_calling_config=t.FunctionCallingConfig(mode=mode)
            )
        elif req.schema is not None:
            cfg["response_mime_type"] = "application/json"
            cfg["response_json_schema"] = req.schema.model_json_schema()
        if (thinking := self._thinking_config(model)) is not None:
            cfg["thinking_config"] = thinking
        if not req.tools:
            cfg["automatic_function_calling"] = t.AutomaticFunctionCallingConfig(disable=True)
        return t.GenerateContentConfig(**cfg)

    # -- calls ---------------------------------------------------------------

    async def generate(self, req: Request, model: str) -> LLMResponse:
        import json as _json

        start = time.perf_counter()
        try:
            resp = await asyncio.wait_for(
                self._client.aio.models.generate_content(
                    model=model, contents=self._contents(req), config=self._config(req, model)
                ),
                timeout=req.timeout_s,
            )
        except Exception as e:  # noqa: BLE001 - mapped below
            raise self._map(e, model) from e

        calls: list[dict[str, Any]] = []
        if getattr(resp, "function_calls", None):
            for fc in resp.function_calls:
                calls.append({"name": fc.name, "args": dict(fc.args or {})})

        text = resp.text or ""
        if not text.strip() and calls:
            first = calls[0]
            text = _json.dumps({"action": first["name"], **first["args"]}, ensure_ascii=False)
        if not text.strip():
            reason = resp.candidates[0].finish_reason if resp.candidates else "none"
            raise TransientError(f"{model} returned no text (finish_reason={reason})")
        u = resp.usage_metadata
        return LLMResponse(
            text=text,
            model=model,
            usage=Usage(
                input_tokens=(u.prompt_token_count or 0) if u else 0,
                output_tokens=(u.candidates_token_count or 0) if u else 0,
                cached_tokens=(u.cached_content_token_count or 0) if u else 0,
            ),
            latency_ms=int((time.perf_counter() - start) * 1000),
            tool_calls=calls,
        )

    async def stream(self, req: Request, model: str) -> AsyncIterator[str]:
        try:
            it = await asyncio.wait_for(
                self._client.aio.models.generate_content_stream(
                    model=model, contents=self._contents(req), config=self._config(req, model)
                ),
                timeout=req.timeout_s,
            )
            ait = it.__aiter__()
            while True:
                try:
                    chunk = await asyncio.wait_for(ait.__anext__(), timeout=req.timeout_s)
                except StopAsyncIteration:
                    return
                if chunk.text:
                    yield chunk.text
        except LLMError:
            raise
        except Exception as e:  # noqa: BLE001
            raise self._map(e, model) from e

    # -- error mapping -------------------------------------------------------

    def _map(self, e: Exception, model: str) -> LLMError:
        from google.genai import errors

        if isinstance(e, TimeoutError):
            return TransientError(f"{model} timed out", timeout=True)
        net = _network_error_types()
        if net and isinstance(e, net):
            return TransientError(
                f"{model} network error: {type(e).__name__}",
                timeout="Timeout" in type(e).__name__,
            )
        if isinstance(e, errors.APIError):
            msg, code = str(e), e.code
            if code == 429:
                m = _RETRY_DELAY_RE.search(msg)
                return RateLimitError(
                    f"{model} rate limited",
                    retry_after=float(m.group(1)) if m else None,
                    daily="PerDay" in msg,
                )
            if code is None or code >= 500:
                return TransientError(f"{model} server error {code}")
            if code == 400 and "thinking" in msg.lower() and self._level(model) != "default":
                nxt = "low" if self._level(model) == "minimal" else "default"
                self._thinking_for[model] = nxt
                return ConfigRetry(f"{model} rejected thinking setting; retrying with {nxt}")
            return InvalidRequestError(f"{model}: {code} {msg[:300]}", status=code)
        return LLMError(f"{model}: unexpected {type(e).__name__}: {e}")


class MockProvider:
    """Offline provider for tests and credit-free development.

    `script` is consumed in order: a string is returned as the reply, an exception is raised.
    When the script runs out it echoes the last user message (or a default JSON object).
    """

    name = "mock"

    def __init__(self, script: Sequence[str | Exception] | None = None):
        self._script = list(script or [])
        self.calls: list[tuple[str, Request]] = []

    def _next(self, req: Request) -> str:
        if self._script:
            item = self._script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if req.schema is not None:
            try:
                return req.schema().model_dump_json()
            except Exception:  # noqa: BLE001 - schema has required fields
                return "{}"
        return f"[mock] {req.messages[-1].content if req.messages else ''}"

    async def generate(self, req: Request, model: str) -> LLMResponse:
        self.calls.append((model, req))
        return LLMResponse(text=self._next(req), model=model)

    async def stream(self, req: Request, model: str) -> AsyncIterator[str]:
        self.calls.append((model, req))
        text = self._next(req)
        for i in range(0, len(text), 8):
            yield text[i : i + 8]


# -- Sarvam (Indian languages; OpenAI-style chat API) -----------------------------------------

SARVAM_API = "https://api.sarvam.ai"
_SARVAM_V1_MODELS = {"sarvam-105b-conversations"}  # every other Sarvam model is served on /v2
_SARVAM_REASONING_MODELS = {"sarvam-105b", "gemma4", "glm5.2"}
_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.S)


class SarvamProvider:
    """Sarvam chat completions (sarvam-105b: strong in Tamil, English and other Indian languages).

    Used as the fallback when Gemini is overloaded, or as the main provider. Reasoning is switched
    off on /v2 (it adds seconds before the first token); JSON is requested in the instructions
    because the API has no schema mode, and the client's repair step catches the rest.
    """

    name = "sarvam"

    def __init__(self, api_key: str, base_url: str = SARVAM_API):
        import httpx

        self._httpx = httpx
        self._base = base_url.rstrip("/")
        self._client = httpx.AsyncClient(headers={"api-subscription-key": api_key}, timeout=None)

    def _url(self, model: str) -> str:
        return f"{self._base}/{'v1' if model in _SARVAM_V1_MODELS else 'v2'}/chat/completions"

    def _body(self, req: Request, model: str, stream: bool) -> dict:
        import json as _json

        system = req.system or ""
        if not req.tools and req.schema is not None:
            system += ("\n\nReply with ONLY one JSON object (no prose, no code fences) that matches this "
                       "JSON schema:\n" + _json.dumps(req.schema.model_json_schema(), ensure_ascii=False))
        # Text-only provider: say a screenshot existed so the model relies on the PAGE text.
        msgs = ([{"role": "system", "content": system.strip()}] if system.strip() else []) + [
            {"role": m.role, "content": m.content + (
                "\n[A screenshot was attached but this model cannot see images; use the PAGE text.]"
                if m.images else "")}
            for m in req.messages]
        # Sarvam writes longer JSON than Gemini for the same task; a cut-off object costs a repair
        # round trip, so structured requests get double the room.
        max_tokens = min(req.max_output_tokens * 2, 4096) if (req.schema is not None or req.tools) else req.max_output_tokens
        body: dict = {"model": model, "messages": msgs, "temperature": req.temperature,
                      "max_tokens": max_tokens, "stream": stream}
        if req.tools and not stream:
            body["tools"] = [{"type": "function", "function": t} for t in req.tools]
            body["tool_choice"] = "required" if req.tool_choice == "any" else "auto"
        if model in _SARVAM_REASONING_MODELS and model not in _SARVAM_V1_MODELS:
            body["reasoning_effort"] = "none"
        return body

    async def generate(self, req: Request, model: str) -> LLMResponse:
        import json as _json

        start = time.perf_counter()
        try:
            r = await asyncio.wait_for(self._client.post(self._url(model), json=self._body(req, model, False)),
                                       timeout=req.timeout_s)
        except Exception as e:  # noqa: BLE001 - mapped below
            raise self._map_exc(e, model) from e
        self._raise_for(r, model)
        data = r.json()
        msg = (data.get("choices") or [{}])[0].get("message", {})
        calls: list[dict[str, Any]] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            name = fn.get("name", "")
            raw_args = fn.get("arguments") or "{}"
            try:
                args = _json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except Exception:
                args = {}
            if name:
                calls.append({"name": name, "args": args})
        text = _THINK_RE.sub("", msg.get("content") or "").strip()
        if not text and calls:
            first = calls[0]
            text = _json.dumps({"action": first["name"], **first["args"]}, ensure_ascii=False)
        if not text:
            raise TransientError(f"{model} returned no text")
        u = data.get("usage") or {}
        return LLMResponse(text=text, model=f"sarvam:{model}",
                           usage=Usage(input_tokens=u.get("prompt_tokens", 0) or 0,
                                       output_tokens=u.get("completion_tokens", 0) or 0),
                           latency_ms=int((time.perf_counter() - start) * 1000),
                           tool_calls=calls)

    async def stream(self, req: Request, model: str) -> AsyncIterator[str]:
        import json as _json

        try:
            async with self._client.stream("POST", self._url(model), json=self._body(req, model, True),
                                           timeout=req.timeout_s) as r:
                if r.status_code >= 400:
                    await r.aread()
                    self._raise_for(r, model)
                in_think = False
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        return
                    delta = ((_json.loads(payload).get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                    if "<think>" in delta:
                        in_think = True
                    if in_think:
                        if "</think>" in delta:
                            in_think, delta = False, delta.split("</think>", 1)[1]
                        else:
                            continue
                    if delta:
                        yield delta
        except LLMError:
            raise
        except Exception as e:  # noqa: BLE001
            raise self._map_exc(e, model) from e

    def _raise_for(self, r, model: str) -> None:
        code = r.status_code
        if code < 400:
            return
        msg = r.text[:300]
        if code == 429:
            ra = r.headers.get("retry-after")
            raise RateLimitError(f"sarvam:{model} rate limited", retry_after=float(ra) if ra and ra.isdigit() else None)
        if code >= 500:
            raise TransientError(f"sarvam:{model} server error {code}")
        raise InvalidRequestError(f"sarvam:{model}: {code} {msg}", status=code)

    def _map_exc(self, e: Exception, model: str) -> LLMError:
        if isinstance(e, TimeoutError | self._httpx.TimeoutException):
            return TransientError(f"sarvam:{model} timed out", timeout=True)
        if isinstance(e, self._httpx.TransportError):
            return TransientError(f"sarvam:{model} network error: {type(e).__name__}")
        return LLMError(f"sarvam:{model}: unexpected {type(e).__name__}: {e}")


class RoutedProvider:
    """Sends `sarvam:<model>` to Sarvam and every other model id to the primary provider.

    Keeps the primary's name, so the response cache and quota counters stay where they were."""

    def __init__(self, primary: Provider | None, sarvam: SarvamProvider | None):
        self._primary, self._sarvam = primary, sarvam
        self.name = primary.name if primary else "sarvam"

    def _pick(self, model: str):
        if model.startswith("sarvam:"):
            if self._sarvam is None:
                raise InvalidRequestError(f"{model}: SARVAM_API_KEY is not set", status=404)
            return self._sarvam, model.split(":", 1)[1]
        if self._primary is None:
            raise InvalidRequestError(f"{model}: GEMINI_API_KEY is not set", status=404)
        return self._primary, model

    async def generate(self, req: Request, model: str) -> LLMResponse:
        p, m = self._pick(model)
        return await p.generate(req, m)

    async def stream(self, req: Request, model: str) -> AsyncIterator[str]:
        p, m = self._pick(model)
        async for piece in p.stream(req, m):
            yield piece

# --- client.py ---
"""LLMClient: the one object the rest of the app uses to talk to a model.

Order for every call:  cache -> credit guard -> provider -> retry / fallback -> cache.
"""


import asyncio
import logging
import random
import re
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from typing import Literal, TypeVar

from pydantic import BaseModel, ValidationError



log = logging.getLogger("bolseva.llm")

T = TypeVar("T", bound=BaseModel)
Prefer = Literal["fast", "smart"]
Messages = str | Sequence[Message]

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$")


class LLMClient:
    def __init__(
        self,
        provider: Provider,
        guard: UsageGuard,
        cache: ResponseCache,
        *,
        fast_model: str,
        smart_model: str,
        fallback_models: list[str] | None = None,
        timeout_s: float = 20.0,
        max_retries: int = 2,
        max_concurrency: int = 4,
        temperature: float = 0.3,
        max_output_tokens: int = 1024,
        max_retry_wait_s: float = 3.0,
        backoff_base_s: float = 0.5,
        cooldown_s: float = 180.0,
        max_budget_wait_s: float = 45.0,
    ):
        self._provider = provider
        self._guard = guard
        self._cache = cache
        self._fast = fast_model
        self._smart = smart_model
        # Tried after fast + smart (e.g. another provider when Gemini is overloaded).
        self._fallbacks = list(fallback_models or [])
        self._timeout = timeout_s
        self._max_retries = max_retries
        self._sem = asyncio.Semaphore(max_concurrency)
        self._temperature = temperature
        self._max_tokens = max_output_tokens
        self._max_retry_wait = max_retry_wait_s
        self._backoff_base = backoff_base_s
        # Circuit breaker: a model that just failed (overloaded, timing out) is skipped for a
        # while, so every call does not pay the timeout again and burn its daily quota.
        self._cooldown_s = cooldown_s
        # Every model refused by a per-minute limit: wait for the first to free up (once) instead of failing.
        self._max_budget_wait = max_budget_wait_s
        self._cool_until: dict[str, float] = {}
        self._fails: dict[str, int] = {}  # consecutive transient failures per model

    # -- public API ----------------------------------------------------------

    async def generate(
        self,
        messages: Messages,
        *,
        system: str | None = None,
        prefer: Prefer = "fast",
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        use_cache: bool = True,
    ) -> LLMResponse:
        """Plain text reply."""
        req = self._request(messages, system, temperature, max_output_tokens)
        key = self._key(req, prefer)
        if use_cache and (hit := self._cache.get(key)):
            return LLMResponse(text=hit.text, model=hit.model, cached=True)
        resp = await self._run(req, prefer)
        if use_cache:
            self._cache.put(key, resp.text, resp.model)
        return resp

    async def generate_json(
        self,
        messages: Messages,
        schema: type[T],
        *,
        system: str | None = None,
        prefer: Prefer = "fast",
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        use_cache: bool = False,
    ) -> T:
        """Reply parsed and validated into `schema`. One repair attempt if the JSON is bad."""
        req = self._request(messages, system, temperature, max_output_tokens, schema)
        key = self._key(req, prefer)
        if use_cache and (hit := self._cache.get(key)):
            try:
                return schema.model_validate_json(hit.text)
            except ValidationError:
                pass  # schema changed since it was cached; ask again

        resp = await self._run(req, prefer)
        try:
            obj = schema.model_validate_json(_strip_fences(resp.text))
        except ValidationError as e:
            log.warning("llm json invalid model=%s; asking for a repair", resp.model)
            repair = replace(
                req,
                messages=req.messages
                + (
                    Message("assistant", resp.text),
                    Message(
                        "user",
                        "That reply did not match the required JSON schema. "
                        f"Errors: {str(e)[:500]}. Reply with only the corrected JSON.",
                    ),
                ),
            )
            resp = await self._run(repair, prefer)
            try:
                obj = schema.model_validate_json(_strip_fences(resp.text))
            except ValidationError as e2:
                raise StructuredOutputError(f"{resp.model} JSON invalid after repair") from e2

        if use_cache:
            self._cache.put(key, obj.model_dump_json(), resp.model)
        return obj

    async def generate_tool_step(
        self,
        messages: Messages,
        tools: Sequence[dict[str, Any]],
        schema: type[T],
        *,
        system: str | None = None,
        prefer: Prefer = "smart",
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        use_cache: bool = False,
    ) -> T:
        """Hand native function-calling tools to live providers; fall back to JSON schema on mocks or 400s."""
        if getattr(self._provider, "name", "") == "mock" or not tools:
            return await self.generate_json(
                messages, schema, system=system, prefer=prefer,
                temperature=temperature, max_output_tokens=max_output_tokens, use_cache=use_cache,
            )
        req = self._request(
            messages, system, temperature, max_output_tokens, schema,
            tools=tuple(tools), tool_choice="any",
        )
        try:
            resp = await self._run(req, prefer)
            return schema.model_validate_json(_strip_fences(resp.text))
        except (InvalidRequestError, ValidationError, StructuredOutputError, TransientError) as e:
            log.debug("native tool call fallback to JSON schema: %s", e)
            return await self.generate_json(
                messages, schema, system=system, prefer=prefer,
                temperature=temperature, max_output_tokens=max_output_tokens, use_cache=False,
            )

    async def stream(
        self,
        messages: Messages,
        *,
        system: str | None = None,
        prefer: Prefer = "fast",
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        use_cache: bool = True,
    ) -> AsyncIterator[str]:
        """Yield text as it arrives, so TTS can start speaking before the reply is finished.

        Retries and fallback only happen before the first chunk; after that an error is raised,
        because the user has already heard part of the answer.
        """
        req = self._request(messages, system, temperature, max_output_tokens)
        key = self._key(req, prefer)
        if use_cache and (hit := self._cache.get(key)):
            yield hit.text
            return

        last: LLMError | None = None
        frees_in: float | None = None
        chain = self._chain(prefer)
        retried = False
        i = 0
        while i < len(chain) or (not retried and frees_in is not None):
            if i >= len(chain):  # every model refused by a per-minute limit: wait once, go again
                retried = True
                await self._wait_for_budget(frees_in)
                chain, i, frees_in = self._chain(prefer), 0, None
            model = chain[i]
            i += 1
            attempt = 0
            while True:
                started, parts = False, []
                try:
                    await self._guard.acquire(model)
                    async with self._sem:
                        async for piece in self._provider.stream(req, model):
                            started = True
                            parts.append(piece)
                            yield piece
                    if use_cache:
                        self._cache.put(key, "".join(parts), model)
                    return
                except LLMError as e:
                    if started:
                        raise
                    last = e
                    frees_in = self._frees_in(e, frees_in)
                    wait = self._decide(e, model, attempt)
                    if wait is None:
                        break
                    attempt += 1
                    await asyncio.sleep(wait)
        raise last or LLMError("no model available")

    def usage_report(self) -> dict[str, dict[str, int]]:
        return self._guard.report()

    # -- internals -----------------------------------------------------------

    def _chain(self, prefer: Prefer) -> list[str]:
        order = [self._fast, self._smart] if prefer == "fast" else [self._smart, self._fast]
        order = list(dict.fromkeys(order + self._fallbacks))  # no duplicates; fallbacks last
        now = time.monotonic()
        healthy = [m for m in order if self._cool_until.get(m, 0) <= now]
        return healthy or order  # if every model is cooling down, still try rather than fail

    def _trip(self, model: str, seconds: float | None = None) -> None:
        self._cool_until[model] = time.monotonic() + (seconds or self._cooldown_s)
        log.warning("llm circuit open model=%s for %.0fs", model, seconds or self._cooldown_s)

    def health(self) -> dict[str, float]:
        now = time.monotonic()
        return {m: round(t - now) for m, t in self._cool_until.items() if t > now}

    def _request(
        self,
        messages: Messages,
        system: str | None,
        temperature: float | None,
        max_output_tokens: int | None,
        schema: type[BaseModel] | None = None,
        tools: tuple[dict[str, Any], ...] = (),
        tool_choice: Literal["auto", "any"] = "auto",
    ) -> Request:
        msgs = (Message("user", messages),) if isinstance(messages, str) else tuple(messages)
        return Request(
            messages=msgs,
            system=system,
            temperature=self._temperature if temperature is None else temperature,
            max_output_tokens=max_output_tokens or self._max_tokens,
            timeout_s=self._timeout,
            schema=schema,
            tools=tools,
            tool_choice=tool_choice,
        )

    def _key(self, req: Request, prefer: Prefer) -> str:
        return ResponseCache.make_key(
            provider=self._provider.name,
            prefer=prefer,
            system=req.system,
            messages=[(m.role, m.content, [hashlib.sha256(i.data).hexdigest()[:16] for i in m.images])
                      for m in req.messages],
            temperature=req.temperature,
            max_output_tokens=req.max_output_tokens,
            schema=req.schema.model_json_schema() if req.schema else None,
            tools=[t.get("name") for t in req.tools] if req.tools else None,
        )

    async def _run(self, req: Request, prefer: Prefer) -> LLMResponse:
        for first_pass in (True, False):
            last, frees_in = await self._run_chain(req, prefer)
            if isinstance(last, LLMResponse):
                return last
            if first_pass and frees_in is not None:
                await self._wait_for_budget(frees_in)
                continue
            raise last or LLMError("no model available")
        raise LLMError("no model available")

    async def _wait_for_budget(self, seconds: float) -> None:
        log.info("llm every model is at its per-minute limit; waiting %.0fs for the first to free up", seconds)
        await asyncio.sleep(seconds + 0.25)

    def _frees_in(self, e: LLMError, current: float | None) -> float | None:
        if isinstance(e, BudgetExceededError) and e.retry_after is not None and e.retry_after <= self._max_budget_wait:
            return e.retry_after if current is None else min(current, e.retry_after)
        return current

    async def _run_chain(self, req: Request, prefer: Prefer):
        """One pass over the model chain: (response, None) or (last error, seconds until a limit frees)."""
        last: LLMError | None = None
        frees_in: float | None = None
        for model in self._chain(prefer):
            attempt = 0
            while True:
                try:
                    await self._guard.acquire(model)
                    async with self._sem:
                        resp = await self._provider.generate(req, model)
                    self._fails.pop(model, None)
                    log.info(
                        "llm ok model=%s ms=%d in=%d prompt_cached=%d out=%d left_today=%d",
                        model, resp.latency_ms, resp.usage.input_tokens,
                        resp.usage.cached_tokens, resp.usage.output_tokens, self._guard.remaining_today(model),
                    )
                    return resp, None
                except LLMError as e:
                    last = e
                    frees_in = self._frees_in(e, frees_in)
                    wait = self._decide(e, model, attempt)
                    if wait is None:
                        break
                    attempt += 1
                    await asyncio.sleep(wait)
        return last, frees_in

    def _decide(self, e: LLMError, model: str, attempt: int) -> float | None:
        """Seconds to wait before retrying the same model, None to move to the next model.
        Raises if the error is not worth retrying anywhere."""
        can_retry = attempt < self._max_retries
        if isinstance(e, ConfigRetry):
            return 0.0 if can_retry else None
        if isinstance(e, BudgetExceededError):
            log.info("llm skip model=%s: %s", model, e)
            return None
        if isinstance(e, RateLimitError):
            if e.daily:
                log.warning("llm daily quota gone model=%s", model)
                self._guard.mark_exhausted(model)
                return None
            wait = e.retry_after if e.retry_after is not None else self._backoff(attempt)
            return wait if can_retry and wait <= self._max_retry_wait else None
        if isinstance(e, TransientError):
            log.warning("llm transient model=%s attempt=%d: %s", model, attempt, e)
            self._fails[model] = self._fails.get(model, 0) + 1
            # A timeout already cost the full wait: trip at once. Overload (503) trips on the second
            # consecutive failure, so one blip never takes the only healthy model offline.
            if e.timeout or self._fails[model] >= 2:
                self._trip(model)
                return None
            return self._backoff(attempt) if can_retry else None
        if isinstance(e, InvalidRequestError) and e.status == 404:
            log.error("llm model not found: %s (skipped for 1 hour)", model)
            self._trip(model, 3600)  # a wrong name stays wrong: stop paying for it on every call
            return None  # the other models may still work
        raise e

    def _backoff(self, attempt: int) -> float:
        return min(self._backoff_base * 2**attempt, 4.0) * random.uniform(0.5, 1.0)


def _strip_fences(text: str) -> str:
    return _FENCE_RE.sub("", text).strip()

# --- __init__.py ---
"""LLM layer. Use `get_llm()` everywhere; never import a provider SDK outside this package."""


from functools import lru_cache



__all__ = [
    "BudgetExceededError", "InvalidRequestError", "LLMClient", "LLMError", "LLMResponse",
    "Message", "RateLimitError", "StructuredOutputError", "TransientError",
    "build_llm", "get_llm",
]


def build_llm(settings: Settings, provider: Provider | None = None) -> LLMClient:
    fallbacks = settings.llm_fallbacks()
    if provider is None:
        if settings.llm_provider == "mock":
            provider, fallbacks = MockProvider(), []
        else:
            # Gemini serves plain model ids, Sarvam serves "sarvam:<model>" ids. Either can be
            # the main provider (LLM_FAST_MODEL / LLM_SMART_MODEL) or the fallback (LLM_FALLBACK_MODELS).
            models = [settings.llm_fast_model, settings.llm_smart_model, *fallbacks]
            needs_gemini = any(not m.startswith("sarvam:") for m in models)
            sarvam_key = settings.sarvam_key()
            if not sarvam_key:
                fallbacks = [m for m in fallbacks if not m.startswith("sarvam:")]
            provider = RoutedProvider(
                GeminiProvider(settings.gemini_key_opt(), settings.llm_thinking)
                if needs_gemini and settings.gemini_key_opt() else None,
                SarvamProvider(sarvam_key) if sarvam_key else None,
            )

    fast = Limits(settings.llm_fast_rpm, settings.llm_fast_rpd)
    smart = Limits(settings.llm_smart_rpm, settings.llm_smart_rpd)
    if settings.llm_fast_model == settings.llm_smart_model:
        # Same model in both slots: one quota, so apply the stricter limits.
        limits = {settings.llm_fast_model: Limits(min(fast.rpm, smart.rpm), min(fast.rpd, smart.rpd))}
    else:
        limits = {settings.llm_fast_model: fast, settings.llm_smart_model: smart}
    for m in fallbacks:
        limits.setdefault(m, Limits(settings.llm_fallback_rpm, settings.llm_fallback_rpd))
    state = settings.llm_state_dir
    # Mock calls get their own counter file so they never eat the real daily budget.
    guard = UsageGuard(state / f"llm_usage.{provider.name}.json", limits)
    cache = ResponseCache(state / "llm_cache.sqlite", settings.llm_cache_ttl_s, settings.llm_cache_enabled)

    return LLMClient(
        provider,
        guard,
        cache,
        fast_model=settings.llm_fast_model,
        smart_model=settings.llm_smart_model,
        fallback_models=fallbacks,
        timeout_s=settings.llm_timeout_s,
        max_retries=settings.llm_max_retries,
        max_concurrency=settings.llm_max_concurrency,
        temperature=settings.llm_temperature,
        max_output_tokens=settings.llm_max_output_tokens,
    )


@lru_cache
def get_llm() -> LLMClient:
    return build_llm(get_settings())
