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
        system = req.system or ""
        if req.schema is not None:
            import json as _json

            system += ("\n\nReply with ONLY one JSON object (no prose, no code fences) that matches this "
                       "JSON schema:\n" + _json.dumps(req.schema.model_json_schema(), ensure_ascii=False))
        msgs = ([{"role": "system", "content": system.strip()}] if system.strip() else []) + [
            {"role": m.role, "content": m.content} for m in req.messages]
        # Sarvam writes longer JSON than Gemini for the same task; a cut-off object costs a repair
        # round trip, so structured requests get double the room.
        max_tokens = min(req.max_output_tokens * 2, 4096) if req.schema is not None else req.max_output_tokens
        body: dict = {"model": model, "messages": msgs, "temperature": req.temperature,
                      "max_tokens": max_tokens, "stream": stream}
        if model in _SARVAM_REASONING_MODELS and model not in _SARVAM_V1_MODELS:
            body["reasoning_effort"] = "none"
        return body

    async def generate(self, req: Request, model: str) -> LLMResponse:
        start = time.perf_counter()
        try:
            r = await asyncio.wait_for(self._client.post(self._url(model), json=self._body(req, model, False)),
                                       timeout=req.timeout_s)
        except Exception as e:  # noqa: BLE001 - mapped below
            raise self._map_exc(e, model) from e
        self._raise_for(r, model)
        data = r.json()
        text = _THINK_RE.sub("", (data.get("choices") or [{}])[0].get("message", {}).get("content") or "").strip()
        if not text:
            raise TransientError(f"{model} returned no text")
        u = data.get("usage") or {}
        return LLMResponse(text=text, model=f"sarvam:{model}",
                           usage=Usage(input_tokens=u.get("prompt_tokens", 0) or 0,
                                       output_tokens=u.get("completion_tokens", 0) or 0),
                           latency_ms=int((time.perf_counter() - start) * 1000))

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
