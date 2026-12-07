"""The schema the LLM is told about must match the schema the code validates."""

from __future__ import annotations

import re

from app.agent.loop import _SYSTEM_PROMPT, ActionKind, PlanOut


def test_prompt_documents_every_action():
    """The system prompt the model receives (prompt.md + generated tool reference)."""
    assert "{{" not in _SYSTEM_PROMPT
    for name in ActionKind.__args__:
        assert re.search(rf"`{name}`", _SYSTEM_PROMPT), f"action '{name}' missing from the system prompt"


def test_prompt_covers_plan_fields():
    prompt = _SYSTEM_PROMPT
    for f in ("reply_en", "reply_ta", "target", "value", "ask_slot", "ask_digits", "ask_secret",
              "ask_choices", "handoff_kind", "handoff_reason"):
        assert f in prompt, f"field '{f}' missing from prompt.md"


def test_plan_out_null_coercion():
    p = PlanOut.model_validate({"action": "answer", "target": None, "value": None, "reply_en": "Hi", "reply_ta": None, "ask_choices": None, "ask_secret": None})
    assert p.target == ""
    assert p.value == ""
    assert p.reply_ta == ""
    assert p.ask_choices == []
    assert p.ask_secret is False


def test_stale_element_error_maps_to_locator():
    from app.browser import _map_error

    e = _map_error(RuntimeError("element is not attached to the DOM"), [])
    assert e.kind == "locator"
    assert "changed" in str(e)


def test_tool_declarations_derive_from_catalogue_and_planout():
    from app.agent.tools import AGENT_TOOLS, CATALOGUE

    assert [d["name"] for d in AGENT_TOOLS] == list(ActionKind.__args__) == [t.name for t in CATALOGUE]
    for d in AGENT_TOOLS:
        props, required = d["parameters"]["properties"], d["parameters"]["required"]
        assert set(props) <= set(PlanOut.model_fields), d["name"]
        assert set(required) <= set(props) and {"reply_en", "reply_ta"} <= set(required), d["name"]


def test_every_executable_tool_has_a_runner():
    """search/browser tools must be reachable by the ACT node; browser ones by the Playwright adapter."""
    from app.agent.loop import AgentRuntime
    from app.agent.tools import CATALOGUE

    from app.browser import Target

    args = {"navigate": "https://example.gov.in/", "press": "Enter", "scroll": "down", "wait": ""}
    for t in CATALOGUE:
        if t.executor == "browser":
            call = AgentRuntime._browser_call(t.name, args.get(t.name, "Submit"), "x",
                                              lambda v: Target(kind="label", value=v), approved=False)
            assert call is not None, t.name


def test_plan_call_matches_llm_client_signature():
    """_plan's kwargs must exist on the real LLMClient (fakes accept **kw and would hide a mismatch)."""
    import inspect

    from app.llm import LLMClient

    for fn in (LLMClient.generate_tool_step, LLMClient.generate_json):
        params = inspect.signature(fn).parameters
        for kw in ("prefer", "max_output_tokens", "temperature", "use_cache"):
            assert kw in params, (fn.__name__, kw)
