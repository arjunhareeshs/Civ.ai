"""LLM client behaviour, fully offline (MockProvider). No test here calls a real API."""

import json

import pytest
from pydantic import BaseModel

from app.llm.cache import ResponseCache
from app.llm.client import LLMClient
from app.llm.providers import MockProvider
from app.llm.rate_limiter import Limits, UsageGuard
from app.llm.types import (
    BudgetExceededError,
    InvalidRequestError,
    RateLimitError,
    StructuredOutputError,
    TransientError,
)

FAST, SMART = "fast-model", "smart-model"


def make(tmp_path, script=(), rpm=100, rpd=100, cache=False):
    provider = MockProvider(list(script))
    guard = UsageGuard(tmp_path / "usage.json", {FAST: Limits(rpm, rpd), SMART: Limits(rpm, rpd)})
    client = LLMClient(
        provider, guard, ResponseCache(tmp_path / "c.sqlite", 3600, enabled=cache),
        fast_model=FAST, smart_model=SMART, backoff_base_s=0.0,
    )
    return client, provider, guard


async def test_cache_hit_skips_provider(tmp_path):
    client, provider, _ = make(tmp_path, ["vanakkam"], cache=True)
    a = await client.generate("hi")
    b = await client.generate("hi")
    assert a.text == b.text == "vanakkam"
    assert b.cached and len(provider.calls) == 1


async def test_transient_error_retried_on_same_model(tmp_path):
    client, provider, _ = make(tmp_path, [TransientError("503"), "ok"])
    resp = await client.generate("hi")
    assert resp.text == "ok" and [m for m, _ in provider.calls] == [FAST, FAST]


async def test_timeout_moves_to_other_model_without_retry(tmp_path):
    client, provider, _ = make(tmp_path, [TransientError("slow", timeout=True), "from smart"])
    resp = await client.generate("hi")
    assert resp.model == SMART and [m for m, _ in provider.calls] == [FAST, SMART]


async def test_long_rate_limit_falls_back_to_other_model(tmp_path):
    client, provider, _ = make(tmp_path, [RateLimitError("429", retry_after=30), "from smart"])
    resp = await client.generate("hi")
    assert resp.model == SMART and resp.text == "from smart"


async def test_daily_quota_marks_model_exhausted(tmp_path):
    client, provider, guard = make(tmp_path, [RateLimitError("429", daily=True), "a", "b"])
    await client.generate("one")
    await client.generate("two")
    assert guard.remaining_today(FAST) == 0
    assert [m for m, _ in provider.calls] == [FAST, SMART, SMART]


async def test_daily_budget_is_a_hard_stop(tmp_path):
    client, provider, _ = make(tmp_path, rpd=1)
    await client.generate("1")  # fast
    await client.generate("2")  # smart
    with pytest.raises(BudgetExceededError):
        await client.generate("3")
    assert len(provider.calls) == 2


async def test_budget_survives_restart(tmp_path):
    client, _, _ = make(tmp_path, rpd=5)
    await client.generate("1")
    _, _, guard2 = make(tmp_path, rpd=5)
    assert guard2.remaining_today(FAST) == 4


async def test_day_rollover_resets_counts(tmp_path, monkeypatch):
    client, _, guard = make(tmp_path, rpd=1)
    await client.generate("1")
    assert guard.remaining_today(FAST) == 0
    monkeypatch.setattr(UsageGuard, "_today", staticmethod(lambda: "2099-01-01"))
    assert guard.remaining_today(FAST) == 1


async def test_invalid_request_is_not_retried(tmp_path):
    client, provider, _ = make(tmp_path, [InvalidRequestError("bad key", status=403)])
    with pytest.raises(InvalidRequestError):
        await client.generate("hi")
    assert len(provider.calls) == 1


class Objective(BaseModel):
    goal: str
    language: str
    confidence: float


async def test_generate_json_parses_and_strips_fences(tmp_path):
    reply = '```json\n{"goal": "bill complaint", "language": "ta", "confidence": 0.9}\n```'
    client, _, _ = make(tmp_path, [reply])
    obj = await client.generate_json("en bill romba adhigam", Objective)
    assert obj.goal == "bill complaint" and obj.language == "ta"


async def test_generate_json_repairs_once(tmp_path):
    good = json.dumps({"goal": "pension", "language": "en", "confidence": 0.8})
    client, provider, _ = make(tmp_path, ['{"goal": "pension"}', good])
    obj = await client.generate_json("pension", Objective)
    assert obj.goal == "pension" and len(provider.calls) == 2


async def test_generate_json_gives_up_after_repair(tmp_path):
    client, _, _ = make(tmp_path, ["nope", "still nope"])
    with pytest.raises(StructuredOutputError):
        await client.generate_json("x", Objective)


async def test_stream_falls_back_before_first_chunk(tmp_path):
    client, provider, _ = make(tmp_path, [RateLimitError("429", retry_after=30), "streamed reply"])
    chunks = [c async for c in client.stream("hi")]
    assert "".join(chunks) == "streamed reply"
    assert [m for m, _ in provider.calls] == [FAST, SMART]


async def test_prefer_smart_tries_smart_first(tmp_path):
    client, provider, _ = make(tmp_path, ["x"])
    await client.generate("plan this", prefer="smart")
    assert provider.calls[0][0] == SMART


async def test_circuit_breaker_skips_a_failing_model(tmp_path):
    client, provider, guard = make(tmp_path, [TransientError("smart down", timeout=True), "a", "b"])
    await client.generate("plan 1", prefer="smart")  # smart fails -> fast answers, smart is tripped
    await client.generate("plan 2", prefer="smart")  # smart skipped entirely: no timeout, no quota burned
    assert [m for m, _ in provider.calls] == [SMART, FAST, FAST]
    assert SMART in client.health() and guard.remaining_today(SMART) == 99
