"""Generic config (lexicon, UI signals, domains) and the context-driven privacy guard."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.agent import parsers
from app.agent.policies.permissions import is_official, navigation_policy, subresource_allowed
from app.agent.templates import en, render, ta
from app.knowledge import _no_bools, lexicon
from app.memory.privacy import Context, looks_sensitive, mask, protect, scrub, tokens_in
from app.agent.language import detect_language

APP = Path(__file__).resolve().parents[2]
# -- no scenario code in app/ ------------------------------------------------------------


def test_no_scenario_strings_in_app_code():
    # No service names and no ID-format catalogue in app code.
    banned = re.compile(r"tneb|tangedco|consumer.?number|electricity|1912|1100|aadhaar|pan|voter|passport|"
                        r"verhoeff|luhn", re.I)
    hits = []
    for f in APP.rglob("*"):
        if "tests" in f.parts or f.suffix not in (".py", ".yaml", ".md", ".html") or "__pycache__" in f.parts:
            continue
        for i, line in enumerate(f.read_text("utf-8").splitlines(), 1):
            if banned.search(line):
                hits.append(f"{f.relative_to(APP)}:{i}: {line.strip()[:80]}")
    assert hits == []


def test_yaml_boolean_trap_is_caught():
    with pytest.raises(ValueError):
        _no_bools({"yes": [True]}, "x.yaml")
    assert "yes" in lexicon().yes and "no" in lexicon().no


# -- privacy guard (context + shape, no ID catalogue) -----------------------------------------


@pytest.mark.parametrize("text", [
    "my number is 2345 6789 0124",          # any long number, whatever scheme it belongs to
    "account 12345678901234",
    "ration card 3301 2345 6789",
    "call me on 98765 43210",
    "id ABCDE1234F", "card no. ABC1234567", "doc A1234567",  # mixed letter+digit identifiers
    "four five two one eight eight three zero six seven",    # spoken as words
])
def test_identifiers_by_shape(text):
    r = protect(text)
    assert [i.kind for i in r.items] == ["identifier"]
    assert r.items[0].value not in r.text and "[ID " in r.text


@pytest.mark.parametrize("text", [
    "the OTP is 482913", "ஓடிபி 4829", "password is hunter2", "upi pin 1234", "my PIN: 9911",
])
def test_credentials_by_cue_are_dropped(text):
    r = protect(text)
    assert [i.kind for i in r.items] == ["credential"] and "[REMOVED]" in r.text


@pytest.mark.parametrize("text", [
    "pin code 600001", "bill of 1240 for October 2026", "password reset help", "I didn't get the OTP",
    "my age is 72", "reference EB-4521", "Tamil la pesu", "covid19",
])
def test_normal_text_is_left_alone(text):
    assert not protect(text).found


def test_context_makes_short_answers_protected():
    assert protect("482913", Context(credential_answer=True)).of("credential")
    assert protect("hunter two", Context(credential_answer=True)).text == "[REMOVED]"
    sens = protect("600123", Context(sensitive_answer=True))
    assert sens.of("identifier") and sens.items[0].value == "600123"
    assert not protect("600123").found  # same digits, nobody asked for a sensitive value


def test_scrub_known_values_any_spacing():
    out = scrub("You typed 2345 6789 0124 and 2345-6789-0124 and 234567890124.", ["234567890124"])
    assert "0124" in out and "234567890124" not in out.replace(" ", "").replace("-", "").replace("*", "")
    assert out.count("[ID ********0124]") == 3
    assert scrub("Helpline 1800-000-1111", ["234567890124"]) == "Helpline 1800-000-1111"  # not a known secret


def test_helpers():
    assert mask("234567890124") == "********0124"
    assert looks_sensitive("my number is 234567890124") and not looks_sensitive("Visit the office on Monday")
    assert tokens_in(protect("OTP is 4829, id 234567890124").text) == ["REMOVED", "ID ********0124"]


# -- parsers / language ------------------------------------------------------------------------


@pytest.mark.parametrize("text,digits", [
    ("four five two one", "4521"), ("நாலு அஞ்சு ரெண்டு ஒண்ணு", "4521"), ("naalu anju", "45"),
    ("௪௫௨௧", "4521"), ("double eight three", "883"), ("chaar paanch", "45"), ("please do it", ""),
])
def test_extract_digits(text, digits):
    assert parsers.extract_digits(text) == digits


@pytest.mark.parametrize("text,yes", [
    ("yes", True), ("haan kar do", True), ("ஆமா", True), ("go ahead", True),
    ("hmm ok", False), ("maybe yes", False), ("yes but wait", False), ("no", False),
])
def test_clear_yes(text, yes):
    assert parsers.clear_yes(text) is yes


@pytest.mark.parametrize("text,cmd", [
    ("repeat", "repeat"), ("Tamil la pesu", "switch_ta"), ("speak English", "switch_en"),
    ("talk to a human", "human"), ("my tasks", "tasks"), ("stop", "stop"),
    ("stop my connection from next month please", None),
])
def test_commands(text, cmd):
    assert parsers.detect_command(text) == cmd


def test_language_detection():
    assert detect_language("My bill is too high").lang == "en"
    assert detect_language("என் பில் ரொம்ப அதிகமா வந்திருக்கு").script == "tamil"
    t = detect_language("en current bill romba adhigam ah irukku")
    assert t.lang == "ta" and t.mixed


# -- domains ------------------------------------------------------------------------------------


@pytest.mark.parametrize("url,outcome", [
    ("https://pension.example.gov.in/apply", "allow"),
    ("https://services.example.nic.in/", "allow"),
    ("https://www.rbi.org.in/", "allow"),
    ("https://someblog.example.com/", "approve"),
    ("https://example.gov.in.evil.com/", "approve"),
    ("http://169.254.169.254/latest", "deny"),
    ("http://127.0.0.1:8000/", "deny"),
    ("http://localhost/", "deny"),
    ("file:///etc/passwd", "deny"),
])
def test_navigation_policy(url, outcome):
    assert navigation_policy(url)[0] == outcome


def test_approved_and_dev_hosts():
    assert navigation_policy("https://someblog.example.com/x", approved=["someblog.example.com"])[0] == "allow"
    assert navigation_policy("http://127.0.0.1:5000/", dev_hosts=["127.0.0.1"])[0] == "allow"
    assert subresource_allowed("https://cdn.example.com/app.js")  # CDNs allowed unless strict
    assert not subresource_allowed("http://10.0.0.5/x.js")
    assert is_official("uidai.gov.in") and not is_official("uidai-gov.in")


def test_templates_parity_and_per_language_params():
    assert set(en.T) == set(ta.T)
    assert render("reuse_fact", "ta", **{"value": "Madurai", "value@ta": "மதுரை"}) \
        == "முன்னாடி மதுரை-ன்னு சொன்னீங்க. அதையே பயன்படுத்தட்டுமா?"
    assert render("reuse_fact", "en", **{"value": "Madurai", "value@ta": "x"}).startswith("Earlier you told me Madurai")


def test_talk_during_a_login_step_is_not_removed():
    """On a login/OTP page the user keeps talking ("I can't see the box"); only codes are secrets."""
    step = Context(credential_step=True)
    assert protect("Man.", step).text == "Man."
    assert protect("எனக்கு ஒண்ணுமே தெரியல", step).text == "எனக்கு ஒண்ணுமே தெரியல"
    assert protect("I don't know how to log in", step).text == "I don't know how to log in"
    assert protect("482913", step).text == "[REMOVED]"
    assert protect("Pa55word!", step).text == "[REMOVED]"
