"""Provider adapters. Each turns a `Request` into one API call and maps its errors to ours.

Providers never retry, cache or count quota: that is the client's job.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Sequence
from typing import Protocol

from .types import (
    ConfigRetry,
    InvalidRequestError,
    LLMError,
    LLMResponse,
    RateLimitError,
    Request,
    TransientError,
    Usage,
)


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
                parts=[t.Part(text=m.content)],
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
        if req.schema is not None:
            cfg["response_mime_type"] = "application/json"
            cfg["response_json_schema"] = req.schema.model_json_schema()
        if (thinking := self._thinking_config(model)) is not None:
            cfg["thinking_config"] = thinking
        # We never pass tools here, so turn off the SDK's automatic function calling.
        cfg["automatic_function_calling"] = t.AutomaticFunctionCallingConfig(disable=True)
        return t.GenerateContentConfig(**cfg)

    # -- calls ---------------------------------------------------------------

    async def generate(self, req: Request, model: str) -> LLMResponse:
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

        text = resp.text or ""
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
            ),
            latency_ms=int((time.perf_counter() - start) * 1000),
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
