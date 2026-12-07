from __future__ import annotations

import json
import re

from ..knowledge import domain_policy, lexicon, lexicon_for, ui_signals
from .state import Approval, BrowserObservation, Fact, Handoff, Question, Stage, TaskState, ToolResult, utcnow
# --- templates/en.py ---
"""Fixed English messages for anything critical: numbers, approvals, OTP, secrets, helpline.

Generic only: no service or department is named here. Service details come from research.
"""

EN_T = {
    "greeting": "Hello! I'm BolSeva. What can I help you with today?",
    "readback_digits": "You said {digits}. Is that right?",
    "readback_masked": "I have the number ending in {last4}. Is that right?",
    "number_partial": "I have {have} digits so far, ending {last}. Please say the remaining {need}.",
    "number_too_long": "I heard {heard} digits, but it should be {n}. Please say it again, slowly.",
    "invalid_digits": "One number seems missing. I need {n} digits. Please say it again.",
    "number_mismatch": "I'm not sure I heard the numbers right. Please say them slowly.",
    "fact_updated": "Okay, I changed it.",
    "approval_request": "Before I submit: {details}. Shall I go ahead? Please say yes or no.",
    "approval_amount": "Rs {amount} will be paid. Are you sure?",
    "approval_domain": "{host} is not a government website. Shall I open it? Please say yes or no.",
    "approval_unclear": "Please say clearly: yes or no?",
    "approval_expired": "The page changed, so I need to ask you again.",
    "approval_rejected": "Okay, I won't do that. What should I change?",
    "no_pending_approval": "There is nothing waiting for your approval.",
    "handoff_otp": "An OTP has come to your phone. Please type it on the screen yourself. Don't say it aloud.",
    "handoff_captcha": "Please fill the picture code on the screen yourself, then tell me.",
    "handoff_payment": "This is the payment page. Please complete it yourself, then tell me.",
    "handoff_steps": "On the screen, tap the '{field}' box and type it there. Then press '{button}'.",
    "handoff_button": "On the screen, press '{button}' and follow the page.",
    "handoff_how": "The website is live right here in the app. Interact directly with the page above, and tell me whenever you're ready to continue.",
    "handoff_login": "Please log in directly on the live page above.",
    "handoff_face_auth": "This step needs your fingerprint or face scan. Please complete it directly on the page.",
    "handoff_upload": "Please attach or upload the document directly on the page.",
    "handoff_takeover": "Please complete this step directly on the live page.",
    "handoff_not_done": "The page looks the same. Please finish the step on the page above.",
    "handoff_resumed": "Thank you. I'll continue now.",
    "sensitive_spoken": "Please don't say ID numbers aloud in public. I have hidden it.",
    "secret_dropped": "Never tell anyone your OTP, PIN or password. I have removed it.",
    "reuse_fact": "Earlier you told me {value}. Shall I use the same?",
    "helpline": "You can talk to a person on {helpline}.",
    "helpline_unknown": "I'll find the official helpline number for you.",
    "repeat_none": "I haven't said anything yet.",
    "stopped": "Okay, I've stopped.",
    "went_back": "Okay, let's go back.",
    "nothing_to_go_back": "We are at the first step already.",
    "lang_switched": "Okay, I'll speak in English.",
    "noisy": "It's a bit noisy. Please bring the phone closer and say it again.",
    "silence_prompt": "I'm listening. Take your time.",
    "parked": "I'm paused here for now. Tell me whenever you want to carry on.",
    "resume": "Last time we were discussing {goal}. Would you like to continue?",
    "stuck_alternatives": "No problem. Tell me when you have it, or we can try another way.",
    "handoff_error": "The page says: \"{error}\". Please check it on the screen and try again, then say done.",
    "stuck_person": "A family member can help. I can send them this task, or you can call {helpline}.",
    "budget_exceeded": "This has taken many steps. Shall I continue?",
    "emergency": "This sounds like an emergency. Please call 112 now.",
    "distress": "I'm sorry this is hard. You can also talk to a person on {helpline}.",
    "completed": "Done. Your reference number is {ref}.",
    "step_done": "I've done that step. Tell me when you want me to continue.",
    "turn_failed": "Sorry, something went wrong on my side. Please say that again.",
    "verify_complete": "I've finished that step. Did this complete your request? Please say yes or no.",
    "completed_verified": "Great, everything is completed. Let me know if you need anything else.",
    "repeat_escalated": "I've asked this three times without getting it. You can fill it directly on the live page above, or tell me to try another way or find the helpline.",
    "repeat_user_helpline": "We hit the same block three times. You can act directly on the live page above or call {helpline}.",
    "researching": "Let me check the official process.",
    "research_failed": "I couldn't find the official process right now. I'll try again soon.",
    "search_budget": "I can't search more this month. I'll use what I already know.",
    "working": "One moment, I'm working on it.",
    "site_down": "The website is not working now. I'll try again later and tell you.",
    "llm_down": "I'm having trouble right now. I'll try again in a minute.",
    "cannot_do": "Sorry, I can't do that step.",
    "task_parked_new": "Okay, let's start the new request.",
    "task_switched": "Okay, let's look at that one.",
    "open_tasks": "You have {n} tasks: {items}.",
    "no_tasks": "You don't have any tasks yet.",
    "consent_remember": "Shall I remember your {key} as {value} for next time?",
    "remembered": "Okay, I'll remember that.",
    "stuck_person_no_helpline": "A family member can help. I can send them this task, or find the official helpline.",
    "distress_no_helpline": "I'm sorry this is hard. I can find a person you can talk to.",
    "fallback": "Sorry, could you say that again?",
}

# --- templates/ta.py ---
"""Fixed Tamil messages (colloquial spoken Tamil, Tamil script). Generic: no service named.

Must be reviewed by a native Tamil speaker before the demo.
"""

TA_T = {
    "greeting": "வணக்கம்! நான் போல்சேவா. இன்னைக்கு உங்களுக்கு என்ன உதவி வேணும்?",
    "readback_digits": "நீங்க சொன்னது {digits}. சரியா?",
    "readback_masked": "நம்பர் கடைசி நாலு {last4}. சரியா?",
    "number_partial": "இதுவரை {have} இலக்கம் கிடைச்சிருக்கு, கடைசியா {last}. மீதி {need} இலக்கத்தை சொல்லுங்க.",
    "number_too_long": "{heard} இலக்கம் கேட்டுச்சு, ஆனா {n} இலக்கம் தான் வேணும். மெதுவா மறுபடியும் சொல்லுங்க.",
    "invalid_digits": "ஒரு நம்பர் குறையுது. {n} இலக்கம் வேணும். மறுபடியும் சொல்லுங்க.",
    "number_mismatch": "நம்பர் சரியா கேட்கல. மெதுவா மறுபடியும் சொல்லுங்க.",
    "fact_updated": "சரி, மாத்திட்டேன்.",
    "approval_request": "சமர்ப்பிக்கும் முன்: {details}. நான் தொடரலாமா? ஆமா இல்லை சொல்லுங்க.",
    "approval_amount": "₹{amount} கட்டணும். உறுதியா?",
    "approval_domain": "{host} அரசு வெப்சைட் இல்ல. திறக்கட்டுமா? ஆமா இல்லை சொல்லுங்க.",
    "approval_unclear": "தெளிவா சொல்லுங்க: ஆமா, இல்லையா?",
    "approval_expired": "பக்கம் மாறிடுச்சு. அதனால மறுபடியும் கேட்கிறேன்.",
    "approval_rejected": "சரி, அதை பண்ணல. என்ன மாத்தணும்?",
    "no_pending_approval": "உங்க ஒப்புதலுக்கு எதுவும் காத்திருக்கல.",
    "handoff_otp": "உங்க போனுக்கு OTP வந்திருக்கும். திரையில நீங்களே டைப் பண்ணுங்க. சத்தமா சொல்லாதீங்க.",
    "handoff_captcha": "திரையில இருக்கிற படக் குறியீட்டை நீங்களே போடுங்க. அப்புறம் சொல்லுங்க.",
    "handoff_payment": "இது பணம் கட்டும் பக்கம். நீங்களே முடிச்சுட்டு சொல்லுங்க.",
    "handoff_steps": "திரையில '{field}' பெட்டியை தொட்டு அங்கே டைப் பண்ணுங்க. அப்புறம் '{button}' அழுத்துங்க.",
    "handoff_button": "திரையில '{button}' அழுத்துங்க, அப்புறம் பக்கம் சொல்றபடி செய்யுங்க.",
    "handoff_how": "வெப்சைட் இங்கேயே ஆப்ல நேரடியா தெரியுது. பக்கத்துல நீங்களே செஞ்சுட்டு சொல்லுங்க.",
    "handoff_login": "திரையில நீங்களே நேரடியா லாகின் பண்ணுங்க.",
    "handoff_face_auth": "இதுக்கு உங்க கைரேகை அல்லது முகம் ஸ்கேன் வேணும். பக்கத்துல பண்ணுங்க.",
    "handoff_upload": "டாக்குமெண்டை திரையில நேரடியா ஏத்துங்க.",
    "handoff_takeover": "இந்த படியை திரையில நீங்களே நேரடியா பண்ணுங்க.",
    "handoff_not_done": "பக்கம் இன்னும் மாறல. அந்த படியை திரையில முடிச்சுட்டு சொல்லுங்க.",
    "handoff_resumed": "நன்றி. இப்போ நான் தொடர்றேன்.",
    "sensitive_spoken": "அடையாள எண்களை வெளியில சத்தமா சொல்லாதீங்க. நான் அதை மறைச்சுட்டேன்.",
    "secret_dropped": "OTP, PIN, பாஸ்வேர்ட் எதையும் யார்கிட்டயும் சொல்லாதீங்க. நான் அதை நீக்கிட்டேன்.",
    "reuse_fact": "முன்னாடி {value}-ன்னு சொன்னீங்க. அதையே பயன்படுத்தட்டுமா?",
    "helpline": "{helpline} நம்பருக்கு கூப்பிட்டு ஒருத்தர்கிட்ட பேசலாம்.",
    "helpline_unknown": "அதிகாரப்பூர்வ உதவி எண்ணை நான் கண்டுபிடிச்சு சொல்றேன்.",
    "repeat_none": "நான் இன்னும் எதுவும் சொல்லல.",
    "stopped": "சரி, நிறுத்திட்டேன்.",
    "went_back": "சரி, பின்னாடி போகலாம்.",
    "nothing_to_go_back": "நாம முதல் படியிலேயே இருக்கோம்.",
    "lang_switched": "சரி, இனிமே தமிழ்ல பேசுறேன்.",
    "noisy": "கொஞ்சம் சத்தமா இருக்கு. போனை கிட்ட வெச்சு மறுபடியும் சொல்லுங்க.",
    "silence_prompt": "நான் கேட்டுட்டு இருக்கேன். நிதானமா சொல்லுங்க.",
    "parked": "இப்போதைக்கு இங்கே நிறுத்தியிருக்கேன். தொடரணும்னா சொல்லுங்க.",
    "resume": "போன தடவை {goal} பத்தி பேசிட்டு இருந்தோம். தொடரலாமா?",
    "handoff_error": "பக்கத்துல இப்படி வருது: \"{error}\". திரையில சரி பார்த்து மறுபடியும் முயற்சி பண்ணுங்க, அப்புறம் முடிஞ்சதுன்னு சொல்லுங்க.",
    "stuck_alternatives": "பரவாயில்ல. கையில வந்ததும் சொல்லுங்க, இல்லனா வேற வழி பார்க்கலாம்.",
    "stuck_person": "வீட்டுல யாராவது உதவலாம். அவங்களுக்கு இதை அனுப்பட்டுமா? இல்லனா {helpline}-க்கு கூப்பிடுங்க.",
    "budget_exceeded": "இதுக்கு நிறைய படிகள் ஆயிடுச்சு. தொடரட்டுமா?",
    "emergency": "இது அவசரம் மாதிரி இருக்கு. உடனே 112-க்கு கூப்பிடுங்க.",
    "distress": "கஷ்டமா இருக்குன்னு புரியுது. {helpline}-ல ஒருத்தர்கிட்டயும் பேசலாம்.",
    "completed": "முடிஞ்சது. உங்க ரெஃபரன்ஸ் நம்பர் {ref}.",
    "step_done": "அந்த படியை முடிச்சுட்டேன். தொடரணும்னா சொல்லுங்க.",
    "turn_failed": "மன்னிக்கணும், என் பக்கம் ஏதோ தவறு. மறுபடியும் சொல்லுங்க.",
    "verify_complete": "அந்தப் படி முடிஞ்சது. நீங்க கேட்ட வேலை முழுசா முடிஞ்சிடுச்சா? ஆமா இல்லை சொல்லுங்க.",
    "completed_verified": "சரி, எல்லாம் முழுசா முடிஞ்சது!",
    "repeat_escalated": "இதை மூணு தடவை கேட்டும் முடியல. மேல இருக்கிற திரையில நீங்களே நேரடியா போடலாம், இல்லனா வேற வழி பார்க்கட்டுமா?",
    "repeat_user_helpline": "ஒரே இடத்துல மூணு தடவை நின்னுடுச்சு. மேல இருக்கிற பக்கத்துல நேரடியா பார்க்கலாம், அல்லது {helpline}-க்கு கூப்பிடலாம்.",
    "researching": "அதிகாரப்பூர்வ வழிமுறையை பார்க்கிறேன்.",
    "research_failed": "இப்போ அதிகாரப்பூர்வ வழிமுறை கிடைக்கல. கொஞ்ச நேரத்துல மறுபடியும் பார்க்கிறேன்.",
    "search_budget": "இந்த மாசம் இன்னும் தேட முடியாது. தெரிஞ்சதை வெச்சு பண்றேன்.",
    "working": "ஒரு நிமிஷம், பார்க்கிறேன்.",
    "site_down": "வெப்சைட் இப்போ வேலை செய்யல. அப்புறம் முயற்சி பண்ணி சொல்றேன்.",
    "llm_down": "இப்போ கொஞ்சம் சிக்கல். ஒரு நிமிஷத்துல மறுபடியும் முயற்சி பண்றேன்.",
    "cannot_do": "மன்னிக்கணும், அந்த படியை என்னால பண்ண முடியாது.",
    "task_parked_new": "சரி, புதுசா ஆரம்பிக்கலாம்.",
    "task_switched": "சரி, அதை பார்க்கலாம்.",
    "open_tasks": "உங்களுக்கு {n} வேலைகள் இருக்கு: {items}.",
    "no_tasks": "இன்னும் எந்த வேலையும் இல்ல.",
    "consent_remember": "அடுத்த தடவைக்கு உங்க {key} {value}-ன்னு ஞாபகம் வெச்சுக்கட்டுமா?",
    "remembered": "சரி, ஞாபகம் வெச்சுக்கிறேன்.",
    "stuck_person_no_helpline": "வீட்டுல யாராவது உதவலாம். அவங்களுக்கு இதை அனுப்பட்டுமா, இல்லனா உதவி எண்ணை கண்டுபிடிக்கட்டுமா?",
    "distress_no_helpline": "கஷ்டமா இருக்குன்னு புரியுது. பேச ஒருத்தரை கண்டுபிடிச்சு தர்றேன்.",
    "fallback": "மன்னிக்கணும், மறுபடியும் சொல்லுங்க?",
}

def say(_tmpl_key: str, lang: str = "en", **kw) -> str:
    table = TA_T if lang == "ta" else EN_T
    tmpl = table.get(_tmpl_key) or EN_T.get(_tmpl_key) or _tmpl_key
    resolved = {}
    for k, v in kw.items():
        if "@" not in k:
            override = kw.get(f"{k}@{lang}")
            resolved[k] = override if override is not None else v
    try:
        return tmpl.format(**resolved) if resolved else tmpl
    except Exception:
        return tmpl


_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)]+)\)")
_URL_RE = re.compile(r"https?://\S+")
_SECRET_RE = re.compile(r"secret://\S+")
_ELEM_REF_RE = re.compile(r"\[e\d+\]")
_STAGE_TOKEN_RE = re.compile(r"\b(?:UNDERSTAND_REQUEST|IDENTIFY_TYPE|CHECK_ELIGIBILITY|COLLECT_INFORMATION|RESEARCH|BROWSER_STEP|AWAITING_USER_INPUT|AWAITING_CONFIRMATION|VERIFY_COMPLETION|COMPLETED|NEEDS_HUMAN_VISIT)\b")
_BULLET_RE = re.compile(r"(?m)^\s*(?:#{1,6}\s*|[-*•]\s+)")
_FENCE_CODE_RE = re.compile(r"```[\s\S]*?```")
_BOLD_RE = re.compile(r"(?<!\*)\*\*([^*\n]+)\*\*(?!\*)")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*\s][^*\n]*?)\*(?!\*)")
_UNDER_RE = re.compile(r"__([^_\n]+)__")
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")


def sanitize_tts_text(text: str) -> str:
    """Remove markdown, URLs, element refs, secret handles, and internal tokens for clean TTS playback."""
    if not text:
        return ""
    s = _FENCE_CODE_RE.sub(" ", text)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _URL_RE.sub("", s)
    s = _SECRET_RE.sub("", s)
    s = _ELEM_REF_RE.sub("", s)
    s = _STAGE_TOKEN_RE.sub("", s)
    s = _BULLET_RE.sub("", s)
    s = _BOLD_RE.sub(r"\1", s)
    s = _ITALIC_RE.sub(r"\1", s)
    s = _UNDER_RE.sub(r"\1", s)
    s = _CODE_SPAN_RE.sub(r"\1", s)
    s = s.replace("`", "").replace("~", "").replace("|", " ")
    s = re.sub(r"\(\s*\)|\[\s*\]", "", s)
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\s+([.,?!])", r"\1", s).strip()
    return s


# --- language.py ---
"""Detect English / Tamil / Tanglish per utterance. Dominant language wins; code-mix is normal.

Tanglish markers come from knowledge/lexicon/ta.yaml.
"""


import re
from dataclasses import dataclass
from functools import cache
from typing import Literal

from ..knowledge import lexicon_for

_TAMIL = re.compile(r"[஀-௿]")
_LATIN = re.compile(r"[A-Za-z]")
_WORD = re.compile(r"[A-Za-z]+")


@cache
def _markers() -> frozenset[str]:
    return frozenset(w.lower() for w in lexicon_for("ta").markers)


@dataclass(frozen=True)
class LangInfo:
    lang: Literal["en", "ta"]
    script: Literal["tamil", "latin", "mixed"]
    confidence: float
    mixed: bool


def detect_language(text: str) -> LangInfo:
    ta = len(_TAMIL.findall(text))
    la = len(_LATIN.findall(text))
    total = ta + la
    if total == 0:
        return LangInfo("en", "latin", 0.3, False)
    if ta:
        ratio = ta / total
        script = "tamil" if ratio > 0.85 else "mixed"
        return LangInfo("ta", script, 0.6 + 0.4 * ratio, script == "mixed")
    words = [w.lower() for w in _WORD.findall(text)]
    hits = sum(1 for w in words if w in _markers())
    if hits >= 2 or (words and hits / len(words) >= 0.3):
        return LangInfo("ta", "latin", min(0.95, 0.55 + 0.1 * hits), True)
    return LangInfo("en", "latin", 0.9 if len(words) >= 3 else 0.6, False)


def tamil_ratio(text: str) -> float:
    ta = len(_TAMIL.findall(text))
    la = len(_LATIN.findall(text))
    return ta / (ta + la) if ta + la else 0.0

# --- parsers.py ---
"""Deterministic parsers over the merged lexicon (knowledge/lexicon/*.yaml).

They cross-check the LLM and keep slot filling working when the LLM is down. No word lists
live in this file: add words or languages in the YAML files.
"""


import re
import unicodedata
from functools import cache

from ..knowledge import lexicon_for

_TOKEN_RE = re.compile(r"[\w஀-௿]+", re.UNICODE)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text).lower()


@cache
def _tables():
    lx = lexicon()
    digit_words = {w.lower(): d for d, words in lx.digits.items() for w in words}
    months = {w.lower(): int(n) for n, words in lx.months.items() for w in words}
    return {
        "digits": digit_words,
        "mult": {k.lower(): v for k, v in lx.multipliers.items()},
        "months": months,
        "yes": {w.lower() for w in lx.yes},
        "yes_phrases": [p.lower() for p in lx.yes_phrases],
        "no": {w.lower() for w in lx.no},
        "hedges": [h.lower() for h in lx.hedges],
        "dont_know": [p.lower() for p in lx.dont_know],
        "commands": {k: [p.lower() for p in v] for k, v in lx.commands.items()},
        "emergency": [k.lower() for k in lx.emergency],
    }


def _tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(_norm(text).replace("'", ""))


# -- numbers -------------------------------------------------------------------------


def extract_digits(text: str) -> str:
    """'four five 2 1', 'நாலு அஞ்சு', '௪௫' -> digits in order. 'double eight' -> '88'."""
    tb = _tables()
    out: list[str] = []
    real_digits = 0
    repeat = 1
    for tok in _TOKEN_RE.findall(_norm(text)):
        if tok in tb["mult"]:
            repeat = tb["mult"][tok]
            continue
        if tok.isdigit():  # includes Tamil numerals ௦-௯
            digits = "".join(str(unicodedata.digit(c)) for c in tok)
            out.append(digits[0] * repeat + digits[1:] if repeat > 1 else digits)
            real_digits += 1
        elif tok in tb["digits"]:
            out.append(tb["digits"][tok] * repeat)
            if tok not in ("oh", "o"):
                real_digits += 1
        repeat = 1
    if out and real_digits == 0:
        return ""  # lone "Oh," / "O" interjection without any real digits or number words
    return "".join(out)


def group_digits(digits: str, size: int = 4) -> str:
    groups = [digits[i : i + size] for i in range(0, len(digits), size)]
    return ", ".join(" ".join(g) for g in groups)


def parse_month(text: str) -> int | None:
    months = _tables()["months"]
    for tok in _TOKEN_RE.findall(_norm(text)):
        if tok in months:
            return months[tok]
    m = re.fullmatch(r"\s*(\d{1,2})\s*", text)
    if m and 1 <= int(m.group(1)) <= 12:
        return int(m.group(1))
    return None


# -- yes / no / don't know -----------------------------------------------------------------


def is_hedged(text: str) -> bool:
    t = _norm(text)
    return any(re.search(rf"(?<!\w){re.escape(h)}(?!\w)", t) for h in _tables()["hedges"])


def clear_yes(text: str | None) -> bool:
    """A yes that is safe to treat as approval. 'hmm ok' and 'yes but wait' are not."""
    if not text:
        return False
    tb = _tables()
    toks = set(_tokens(text))
    if is_hedged(text) or toks & tb["no"]:
        return False
    t = _norm(text)
    return bool(toks & tb["yes"]) or any(p in t for p in tb["yes_phrases"])


def clear_no(text: str | None) -> bool:
    if not text:
        return False
    tb = _tables()
    toks = set(_tokens(text))
    return bool(toks & tb["no"]) and not (toks & tb["yes"])


def is_dont_know(text: str | None) -> bool:
    return bool(text) and any(p in _norm(text) for p in _tables()["dont_know"])


# -- commands ------------------------------------------------------------------------------


def detect_command(text: str | None) -> str | None:
    if not text:
        return None
    t = _norm(text).strip(" .!?")
    if len(t.split()) > 5:  # "stop my connection from next month" is a request, not a command
        return None
    for name, phrases in _tables()["commands"].items():
        if any(t == p or t.startswith(p + " ") or t.endswith(" " + p) for p in phrases):
            return name
    return None


def is_emergency(text: str | None) -> bool:
    return bool(text) and any(k in _norm(text) for k in _tables()["emergency"])


def slugify(label: str) -> str:
    """'Ration Card No. *' -> 'ration_card_no'. Used to match form fields to facts."""
    s = re.sub(r"[^\w஀-௿]+", "_", _norm(label)).strip("_")
    return re.sub(r"_+", "_", s)

# --- policies/permissions.py ---
"""Where the agent may go. Domain policy comes from knowledge/domains.yaml.

Navigation outcome:
  allow   -> official (.gov.in, .nic.in ...), trusted, or approved for this task
  approve -> a public site outside those: the user must say yes for this task
  deny    -> not http(s), private/internal host (SSRF), or blocked
"""


import ipaddress
from collections.abc import Iterable
from typing import Literal
from urllib.parse import urlparse

from ..knowledge import domain_policy

Outcome = Literal["allow", "approve", "deny"]


def host_of(url: str) -> str | None:
    try:
        p = urlparse(url)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    return p.hostname.lower().rstrip(".")


def _is_private(host: str) -> bool:
    if host == "localhost" or host.endswith((".localhost", ".internal", ".local")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast


def _matches(host: str, domains: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in (x.lower().strip(".") for x in domains if x))


def is_official(host: str) -> bool:
    pol = domain_policy()
    return _matches(host, pol.official_suffixes) or _matches(host, pol.trusted)


def navigation_policy(url: str, approved: Iterable[str] = (), dev_hosts: Iterable[str] = ()) -> tuple[Outcome, str]:
    """Decide a main-frame navigation. `approved` = hosts the user OK'd for this task;
    `dev_hosts` = exact hosts allowed even if private (local mock sites)."""
    host = host_of(url)
    if host is None:
        return "deny", "only http(s) URLs are allowed"
    dev = {h.lower() for h in dev_hosts}
    if host in dev:
        return "allow", ""
    if _is_private(host):
        return "deny", f"private or internal host {host}"
    pol = domain_policy()
    if _matches(host, pol.blocked):
        return "deny", f"{host} is blocked"
    if is_official(host) or _matches(host, approved):
        return "allow", ""
    return "approve", f"{host} is not an official government site"


def subresource_allowed(url: str, approved: Iterable[str] = (), dev_hosts: Iterable[str] = ()) -> bool:
    """Scripts/styles/images a page loads. CDNs are fine unless strict mode is on."""
    if url.startswith(("data:", "blob:", "about:")):
        return True
    outcome, _ = navigation_policy(url, approved, dev_hosts)
    if outcome == "allow":
        return True
    if outcome == "deny":
        return False
    return not domain_policy().strict_subresources


def url_allowed(url: str, approved: Iterable[str] = (), dev_hosts: Iterable[str] = ()) -> tuple[bool, str]:
    """Strict check (no approval path): allowed right now?"""
    outcome, why = navigation_policy(url, approved, dev_hosts)
    return outcome == "allow", why

# --- policies/risk_engine.py ---
"""Scores one browser tool call low / medium / high. High needs a spoken, explicit yes.

Commit words come from knowledge/ui_signals.yaml.
"""


import re
from functools import cache
from typing import Literal

from ..knowledge import ui_signals

Risk = Literal["low", "medium", "high"]


@cache
def _commit_rx() -> re.Pattern:
    return re.compile("|".join(f"(?:{w})" for w in ui_signals().commit_words), re.I)


def is_commit_label(text: str | None) -> bool:
    return bool(text and _commit_rx().search(text))


def classify(call, obs: BrowserObservation | None) -> Risk:
    """`call` is a tools.browser.schemas BrowserCall."""
    tool = call.tool
    if tool == "touch" and call.action == "click":
        name = call.target.value
        role = (call.target.role or "").lower()
        if is_commit_label(name):
            # A link like "Register complaint" only navigates; a button commits.
            if obs is not None and name in obs.links and name not in obs.buttons and role != "button":
                return "low"
            return "high"
        return "medium" if obs and "payment" in obs.flags else "low"
    if tool == "press" and (call.key or "").lower() == "enter":
        if obs and obs.fields and any(is_commit_label(b) for b in obs.buttons):
            return "high"
        return "medium"
    if tool in ("write", "touch"):
        return "medium" if obs and "payment" in obs.flags else "low"
    return "low"

# --- policies/engine.py ---
import hashlib
from typing import Any
from pydantic import BaseModel
from .state import can_transition


class Browser(BaseModel):
    kind: Literal["browser"] = "browser"
    call: Any


class RequestApproval(BaseModel):
    kind: Literal["request_approval"] = "request_approval"
    call: Any


class Complete(BaseModel):
    kind: Literal["complete"] = "complete"
    reference_id: str | None = None


class Research(BaseModel):
    kind: Literal["research"] = "research"
    query: str = ""


class Decision(BaseModel):
    proposal: Any
    next_stage: Stage | None = None


def call_of(p: Any) -> Any:
    return getattr(p, "call", None)


def action_hash(call: Any) -> str:
    if hasattr(call, "model_dump_json"):
        data = call.model_dump_json()
    elif isinstance(call, dict):
        data = json.dumps(call, sort_keys=True, default=str)  # stable across a JSON round-trip
    else:
        data = str(call)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]
"""The policy engine. Deterministic. Every LLM proposal passes through `evaluate` before anything runs.

Outcomes: allow | needs_approval (action or domain) | deny (reason fed back to the LLM) | handoff.
"""


from dataclasses import dataclass
from typing import Literal

from ..privacy import looks_sensitive

HANDOFF_FLAGS = ("otp", "captcha", "payment", "face_auth", "login", "upload")
ACTING_TOOLS = {"write", "touch", "press"}


@dataclass(frozen=True)
class Limits:
    max_turns: int = 200
    max_llm_calls: int = 150
    max_browser_actions: int = 120
    max_research_calls: int = 12
    max_vision_calls: int = 10


@dataclass(frozen=True)
class Verdict:
    outcome: Literal["allow", "needs_approval", "deny", "handoff"]
    reason: str = ""
    risk: Risk = "low"
    handoff_kind: str | None = None
    approval_kind: Literal["action", "domain"] = "action"
    host: str | None = None


def budget_left(task: TaskState, limits: Limits) -> dict[str, int]:
    b = task.budgets
    return {
        "turns": limits.max_turns - b.turns,
        "llm_calls": limits.max_llm_calls - b.llm_calls,
        "browser_actions": limits.max_browser_actions - b.browser_actions,
        "research_calls": limits.max_research_calls - b.research_calls,
    }


def budget_exceeded(task: TaskState, limits: Limits) -> str | None:
    for k, v in budget_left(task, limits).items():
        if v <= 0:
            return k
    return None


def evaluate(task: TaskState, decision: Decision, limits: Limits, dev_hosts: list[str] | None = None) -> Verdict:
    p = decision.proposal

    if decision.next_stage and not can_transition(task.stage, decision.next_stage):
        return Verdict("deny", f"stage {task.stage.value} -> {decision.next_stage.value} is not allowed")
    # The "stop and ask" gate runs before each LLM call (decide/progress_check). Here we only
    # refuse real overflow, so the proposal that used the last call is not thrown away.
    if (over := next((k for k, v in budget_left(task, limits).items() if v < 0), None)) is not None:
        return Verdict("deny", f"budget exhausted: {over}")
    if isinstance(p, Research) and task.budgets.research_calls >= limits.max_research_calls:
        return Verdict("deny", "research budget exhausted")

    if isinstance(p, Complete):
        if not can_transition(task.stage, Stage.COMPLETED) and task.stage != Stage.VERIFY_COMPLETION:
            return Verdict("deny", f"cannot complete from stage {task.stage.value}; verify first")
        if task.submitted and not _reference_on_page(task, p.reference_id):
            return Verdict("deny", "a submission was made but no reference id is visible on the page")
        return Verdict("allow")
    if isinstance(p, Handoff):
        return Verdict("allow", handoff_kind=p.handoff_kind)

    call = call_of(p)
    if call is None:
        return Verdict("allow")
    return _browser(task, call, dev_hosts or [], force_approval=isinstance(p, RequestApproval))


def _approved(task: TaskState, call) -> bool:
    a = task.pending_approval
    return bool(a and a.approved and a.action_hash == action_hash(call))


def _browser(task: TaskState, call, dev_hosts: list[str], force_approval: bool) -> Verdict:
    obs = task.observation
    tool = call.tool

    # Sensitive pages: the user acts themselves (live mode). Reading is still fine.
    if obs and tool in ACTING_TOOLS:
        for flag in HANDOFF_FLAGS:
            if flag in obs.flags:
                return Verdict("handoff", f"{flag} page: the user must do this step", handoff_kind=flag)

    if tool == "navigate":
        outcome, why = navigation_policy(call.url, task.approved_domains, dev_hosts)
        if outcome == "deny":
            return Verdict("deny", f"navigation blocked: {why}")
        if outcome == "approve":
            if _approved(task, call):
                return Verdict("allow", "domain approved by user", approval_kind="domain", host=host_of(call.url))
            return Verdict("needs_approval", why, risk="medium", approval_kind="domain", host=host_of(call.url))

    fact = getattr(call, "fact", None)
    if fact:
        f = task.facts.get(fact)
        if f is None or f.status != "confirmed":
            return Verdict("deny", f"fact '{fact}' is not confirmed yet; ask the user first")
    if tool == "write":
        if not fact and call.value is None:
            return Verdict("deny", "write needs a value or a fact")
        if call.value and looks_sensitive(call.value):
            return Verdict("deny", "sensitive value in plain text; use fact=<name> instead")
    if tool == "touch" and call.action == "select" and not (fact or call.option):
        return Verdict("deny", "select needs an option or a fact")

    risk = "high" if force_approval else classify(call, obs)
    if risk == "high":
        if _approved(task, call):
            return Verdict("allow", "approved by user", risk=risk)
        return Verdict("needs_approval", "irreversible step needs a clear yes", risk=risk)
    return Verdict("allow", risk=risk)


def _reference_on_page(task: TaskState, ref: str | None) -> bool:
    ref = ref or task.reference_id
    if not ref:
        return False
    page = task.observation.text if task.observation else ""
    return ref in page or ref == task.reference_id

# --- verification/__init__.py ---
"""Did the step do what it should? Pure functions over before/after observations.

Success words and reference keywords come from knowledge/ui_signals.yaml.
"""


import re
from dataclasses import dataclass, field
from functools import cache

from ..knowledge import ui_signals


@cache
def _success_rx() -> re.Pattern:
    return re.compile("|".join(f"(?:{w})" for w in ui_signals().success_words), re.I)


@cache
def _ref_rx() -> re.Pattern:
    kw = "|".join(re.escape(k) for k in ui_signals().reference_keywords)
    return re.compile(
        rf"\b(?:{kw})\s*(?:no\.?|number|id|#)?\s*(?:is\s*)?[:#-]?\s*([A-Z0-9][A-Z0-9/-]{{3,}})", re.I)


@dataclass(frozen=True)
class Check:
    ok: bool
    changed: bool
    reference_id: str | None = None
    notes: list[str] = field(default_factory=list)


def find_reference(text: str) -> str | None:
    for m in _ref_rx().finditer(text):
        cand = m.group(1).rstrip(".")
        if any(c.isdigit() for c in cand):
            return cand
    return None


def success_shown(obs: BrowserObservation | None) -> bool:
    return bool(obs and _success_rx().search(obs.text + " " + obs.heading))


def completion_evidence(obs: BrowserObservation) -> str | None:
    """A reference id shown together with a success message, or None."""
    if _success_rx().search(obs.text + " " + obs.heading):
        return find_reference(obs.text)
    return None


def check_step(call, before: BrowserObservation | None, after: BrowserObservation,
               expected_notes: list[str] | None = None) -> Check:
    tool = call.tool
    changed = before is None or before.page_hash != after.page_hash
    notes = list(expected_notes or [])
    if after.errors and (tool == "press" or (tool == "touch" and call.action == "click")):
        notes.append("page shows errors: " + "; ".join(after.errors[:3]))
    if tool in ("navigate", "back", "press") and not changed:
        notes.append("the action had no visible effect on the page")
    if tool == "touch" and call.action == "click" and not changed:
        notes.append("the click had no visible effect on the page")
    return Check(not notes, changed, completion_evidence(after), notes)
