"""The schema the LLM is told about must match the schema the code validates."""

from __future__ import annotations

import re

from app.agent.prompts import load as load_prompt
from app.agent.proposals import DecisionOut
from app.memory.working_packet import _TOOLS
from app.tools.browser.schemas import TOOL_NAMES, ScriptId

_FIELD_RX = re.compile(r"`([a-z_]+)`")


def test_tools_section_documents_every_tool_and_script():
    for name in TOOL_NAMES:
        assert re.search(rf"\b{name}\b", _TOOLS), f"tool '{name}' missing from the packet TOOLS section"
    for sid in ScriptId:
        assert sid.value in _TOOLS, f"script '{sid.value}' missing from the packet TOOLS section"


def test_tools_section_names_only_real_fields():
    for f in _FIELD_RX.findall(_TOOLS):
        assert f in DecisionOut.model_fields, f"'{f}' in the TOOLS section is not a DecisionOut field"
    for f in ("kind", "tool", "fact", "target_kind", "target_value", "touch_action", "option",
              "expect_url_change", "expect_text", "script_id", "profile", "handoff_kind",
              "reference_id", "updates", "question_kind"):
        assert f in _FIELD_RX.findall(_TOOLS), f"'{f}' missing from the packet TOOLS section"


def test_decide_prompt_documents_every_tool_and_script():
    prompt = load_prompt("decide")
    for name in TOOL_NAMES:
        assert re.search(rf"\b{name}\b", prompt), f"tool '{name}' missing from the decide prompt"
    for sid in ScriptId:
        assert sid.value in prompt, f"script '{sid.value}' missing from the decide prompt"


def test_decide_prompt_covers_every_decision_field():
    prompt = load_prompt("decide")
    mentioned = set(_FIELD_RX.findall(prompt))
    missing = set(DecisionOut.model_fields) - mentioned
    assert not missing, f"the decide prompt never mentions these fields: {sorted(missing)}"


def test_stale_element_error_maps_to_locator():
    from app.tools.browser.actions import _map_error

    e = _map_error(RuntimeError("element is not attached to the DOM"), [])
    assert e.kind == "locator"
    assert "changed" in str(e)
