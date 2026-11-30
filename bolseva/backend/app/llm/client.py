"""LLMClient: the one object the rest of the app uses to talk to a model.

Order for every call:  cache -> credit guard -> provider -> retry / fallback -> cache.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from typing import Literal, TypeVar

from pydantic import BaseModel, ValidationError

from .cache import ResponseCache
from .providers import Provider
from .rate_limiter import UsageGuard
from .types import (
    BudgetExceededError,
    ConfigRetry,
    InvalidRequestError,
    LLMError,
    LLMResponse,
    Message,
    RateLimitError,
    Request,
    StructuredOutputError,
    TransientError,
)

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
        use_cache: bool = True,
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
    ) -> Request:
        msgs = (Message("user", messages),) if isinstance(messages, str) else tuple(messages)
        return Request(
            messages=msgs,
            system=system,
            temperature=self._temperature if temperature is None else temperature,
            max_output_tokens=max_output_tokens or self._max_tokens,
            timeout_s=self._timeout,
            schema=schema,
        )

    def _key(self, req: Request, prefer: Prefer) -> str:
        return ResponseCache.make_key(
            provider=self._provider.name,
            prefer=prefer,
            system=req.system,
            messages=[(m.role, m.content) for m in req.messages],
            temperature=req.temperature,
            max_output_tokens=req.max_output_tokens,
            schema=req.schema.model_json_schema() if req.schema else None,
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
                        "llm ok model=%s ms=%d in=%d out=%d left_today=%d",
                        model, resp.latency_ms, resp.usage.input_tokens,
                        resp.usage.output_tokens, self._guard.remaining_today(model),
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
