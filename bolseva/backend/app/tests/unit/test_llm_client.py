"""LLM client behaviour, fully offline (MockProvider). No test here calls a real API."""

import json

import pytest
from pydantic import BaseModel

from app.llm import ResponseCache
from app.llm import LLMClient
from app.llm import MockProvider
from app.llm import Limits, UsageGuard
from app.llm import (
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


async def test_falls_back_to_another_provider_when_gemini_is_overloaded(tmp_path):
    """Gemini 503s twice (circuit opens) -> the same call is answered by the sarvam: fallback."""
    from app.llm import RoutedProvider
    from app.llm import TransientError

    gemini = MockProvider([TransientError("503"), TransientError("503"), TransientError("503"), TransientError("503")])
    sarvam = MockProvider(["வணக்கம் from sarvam"])
    limits = {m: Limits(60, 100) for m in ("fast", "smart", "sarvam:sarvam-105b")}
    client = LLMClient(RoutedProvider(gemini, sarvam), UsageGuard(tmp_path / "u.json", limits),
                       ResponseCache(tmp_path / "c.sqlite", 60, enabled=False),
                       fast_model="fast", smart_model="smart", fallback_models=["sarvam:sarvam-105b"],
                       max_retries=1, backoff_base_s=0.0)
    r = await client.generate("hello")
    assert r.text == "வணக்கம் from sarvam"
    assert [m for m, _ in sarvam.calls] == ["sarvam-105b"]  # routed with the prefix removed
    assert set(client.health()) == {"fast", "smart"}  # both Gemini models are cooling down


async def test_unknown_model_is_benched_not_retried_every_call(tmp_path):
    from app.llm import RoutedProvider
    from app.llm import InvalidRequestError

    gemini = MockProvider([InvalidRequestError("no such model", status=404)])
    sarvam = MockProvider(["one", "two"])
    limits = {m: Limits(60, 100) for m in ("bad", "sarvam:sarvam-105b")}
    client = LLMClient(RoutedProvider(gemini, sarvam), UsageGuard(tmp_path / "u.json", limits),
                       ResponseCache(tmp_path / "c.sqlite", 60, enabled=False),
                       fast_model="bad", smart_model="bad", fallback_models=["sarvam:sarvam-105b"])
    assert (await client.generate("a")).text == "one"
    assert (await client.generate("b")).text == "two"
    assert len(gemini.calls) == 1 and "bad" in client.health()  # tried once, then skipped


async def test_waits_for_a_per_minute_limit_instead_of_failing(tmp_path):
    """Every model at its per-minute cap: wait for the first to free up (once), then answer."""
    from app.llm import BudgetExceededError

    class BusyOnce(UsageGuard):
        refused = 0

        async def acquire(self, model):
            if self.refused < 2:  # both models refused on the first pass
                self.refused += 1
                raise BudgetExceededError(f"{model}: per-minute budget used", retry_after=0.05)
            await super().acquire(model)

    limits = {m: Limits(60, 100) for m in ("fast", "smart")}
    client = LLMClient(MockProvider(["answer"]), BusyOnce(tmp_path / "u.json", limits),
                       ResponseCache(tmp_path / "c.sqlite", 60, enabled=False), fast_model="fast", smart_model="smart")
    assert (await client.generate("hi")).text == "answer"
    stream_client = LLMClient(MockProvider(["streamed"]), BusyOnce(tmp_path / "u2.json", limits),
                              ResponseCache(tmp_path / "c2.sqlite", 60, enabled=False),
                              fast_model="fast", smart_model="smart")
    assert "".join([c async for c in stream_client.stream("hi")]) == "streamed"


async def test_native_tool_step_and_cache_disabled_by_default(tmp_path):
    from app.agent.loop import AGENT_TOOLS, PlanOut
    from app.llm import LLMResponse, Message

    class ToolProvider:
        name = "custom"
        calls = 0
        seen_tools = None

        async def generate(self, req, model):
            self.calls += 1
            self.seen_tools = req.tools
            return LLMResponse(
                text='{"action":"search","target":"tn pension portal","reply_en":"Searching.","reply_ta":"தேடுகிறேன்."}',
                model=model,
                tool_calls=[{"name": "search", "args": {"target": "tn pension portal"}}],
            )

    tp = ToolProvider()
    limits = {FAST: Limits(60, 100), SMART: Limits(60, 100)}
    client = LLMClient(tp, UsageGuard(tmp_path / "u3.json", limits),
                       ResponseCache(tmp_path / "c3.sqlite", 60, enabled=True),
                       fast_model=FAST, smart_model=SMART)
    out1 = await client.generate_tool_step([Message("user", "pension")], AGENT_TOOLS, PlanOut)
    out2 = await client.generate_tool_step([Message("user", "pension")], AGENT_TOOLS, PlanOut)
    assert out1.action == "search" and out2.target == "tn pension portal"
    assert tp.calls == 2  # never replays cached decisions between turns/sessions
    assert tp.seen_tools and any(t["name"] == "search" for t in tp.seen_tools)
