"""LLM layer. Use `get_llm()` everywhere; never import a provider SDK outside this package."""

from __future__ import annotations

from functools import lru_cache

from ..config import Settings, get_settings
from .cache import ResponseCache
from .client import LLMClient
from .providers import GeminiProvider, MockProvider, Provider, RoutedProvider, SarvamProvider
from .rate_limiter import Limits, UsageGuard
from .types import (
    BudgetExceededError,
    InvalidRequestError,
    LLMError,
    LLMResponse,
    Message,
    RateLimitError,
    StructuredOutputError,
    TransientError,
)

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
