from __future__ import annotations

from .knowledge import ui_signals

# --- privacy.py ---
"""Privacy guard. Context-driven, not a catalogue of ID formats.

Nothing here knows the format of any particular government ID. A value is protected
because of WHERE it appears and WHAT shape it has, so any scheme's identifier is covered:

  1. Context   - the agent asked for a sensitive slot (procedure says sensitive), or for a
                 credential (the slot or the page is OTP / password / PIN): the answer is
                 protected even if it is short.
  2. Shape     - long digit runs (>= 9 digits, spaces/hyphens allowed, also spoken as
                 number words) and mixed letter+digit tokens (7-20 chars) are identifiers.
  3. Cue       - "<credential word> is X" (credential words from knowledge/ui_signals.yaml)
                 is a credential.
  4. Known     - values already in the vault for this task are scrubbed exactly from any
                 text leaving the system (page text, tool output, artifacts).

identifier -> vaulted (encrypted); the LLM, logs and transcript see "[ID ******1234]"
credential -> dropped entirely; never stored anywhere
"""


import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cache
from typing import Literal


ID_MIN_DIGITS = 9  # shorter numbers (age, PIN code, amounts, years) stay readable
SENSITIVE_MIN_DIGITS = 4  # when the agent itself asked for a sensitive value

_DIGIT_RUN = re.compile(r"(?<![\w*])\d(?:[ -]?\d){%d,}(?![\w*])" % (ID_MIN_DIGITS - 1))
_SHORT_RUN = re.compile(r"(?<![\w*])\d(?:[ -]?\d){%d,}(?![\w*])" % (SENSITIVE_MIN_DIGITS - 1))
_ALNUM_ID = re.compile(r"(?<![\w*])(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{7,20}(?![\w*])")
_TOKEN = re.compile(r"\[(ID [*\w]+|REMOVED)\]")


@dataclass(frozen=True)
class Item:
    kind: Literal["identifier", "credential"]
    value: str  # normalised raw value; only ever handed to the vault
    masked: str
    shape: Literal["digits", "alnum", "text"] = "digits"


@dataclass
class Protected:
    text: str
    items: list[Item] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return bool(self.items)

    def of(self, kind: str) -> list[Item]:
        return [i for i in self.items if i.kind == kind]


@dataclass(frozen=True)
class Context:
    """What the agent is expecting right now."""

    sensitive_answer: bool = False  # e.g. the procedure marked this slot sensitive
    credential_answer: bool = False  # the agent asked for an OTP / password / PIN: the answer IS it
    credential_step: bool = False  # the user is on a login / OTP page: only code-like parts are secrets


def mask(value: str, keep: int = 4) -> str:
    core = re.sub(r"[\s-]", "", value)
    return "*" * max(0, len(core) - keep) + core[-keep:]


def id_token(masked: str) -> str:
    return f"[ID {masked}]"


@cache
def _cue_rx() -> re.Pattern:
    words = "|".join(re.escape(w) for w in ui_signals().credential_words)
    return re.compile(rf"(?<!\w)(?:{words})(?!\w)\s*(is|was|:|=|-)?\s*([^\s,.;]{{3,64}})", re.I)


def _code_like(text: str) -> bool:
    """An OTP / PIN / password, not a sentence: 3+ digits, or ONE token mixing letters with digits
    or symbols. "Man." or "I can't see the box" are words and must reach the agent."""
    from .agent.guard import extract_digits

    if len(re.sub(r"\D", "", text)) >= 3 or len(extract_digits(text)) >= 3:
        return True
    tokens = text.split()
    if len(tokens) == 1:
        t = tokens[0].strip(".,!?")
        return len(t) >= 4 and any(c.isdigit() or not c.isalnum() for c in t) and any(c.isalpha() for c in t)
    return False


def is_credential_word(text: str | None) -> bool:
    t = (text or "").lower().replace("_", " ")
    return any(w.lower() in t for w in ui_signals().credential_words)


def protect(text: str, ctx: Context = Context()) -> Protected:
    """Protect one inbound utterance. Returns the safe text and what was taken out."""
    from .agent.guard import extract_digits

    items: list[Item] = []
    out = text

    # 1. Credentials announced by a cue word ("the OTP is 4829", "password: abc").
    def cue(m: re.Match) -> str:
        connector, value = m.group(1), m.group(2)
        if connector or any(c.isdigit() for c in value):
            items.append(Item("credential", value, "", "text"))
            return m.group(0)[: m.start(2) - m.start(0)] + "[REMOVED]"
        return m.group(0)

    out = _cue_rx().sub(cue, out)

    # 2. The agent asked for a credential: the whole answer is the credential.
    if (ctx.credential_answer or ctx.credential_step) and not items:
        candidate = out.strip()
        whole = len(candidate.split()) <= 4 if ctx.credential_answer else _code_like(candidate)
        if candidate and whole:
            items.append(Item("credential", candidate, "", "text"))
            return Protected("[REMOVED]", items)

    # 3. Identifiers by shape.
    def ident(m: re.Match, shape: str) -> str:
        raw = re.sub(r"[\s-]", "", m.group(0))
        if shape == "alnum" and sum(c.isdigit() for c in raw) < 3:
            return m.group(0)  # "covid19", "4g5g": words, not identifiers
        it = Item("identifier", raw.upper() if shape == "alnum" else raw, mask(raw), shape)
        items.append(it)
        return id_token(it.masked)

    run = _SHORT_RUN if ctx.sensitive_answer else _DIGIT_RUN
    out = run.sub(lambda m: ident(m, "digits"), out)
    out = _ALNUM_ID.sub(lambda m: ident(m, "alnum"), out)

    # 4. Numbers spoken as words ("four five two one ...") that never appeared as digits.
    if not any(i.kind == "identifier" for i in items):
        spoken = extract_digits(out)
        threshold = SENSITIVE_MIN_DIGITS if ctx.sensitive_answer else ID_MIN_DIGITS
        if len(spoken) >= threshold:
            it = Item("identifier", spoken, mask(spoken), "digits")
            items.append(it)
            out = id_token(it.masked)
    return Protected(out, items)


def looks_sensitive(text: str | None) -> bool:
    """Would this text leak an identifier or credential? (outbound speech, memory, form literals)"""
    return bool(text) and protect(text).found


def _value_rx(value: str) -> re.Pattern:
    chars = [re.escape(c) for c in re.sub(r"[\s-]", "", value)]
    return re.compile(r"[\s-]?".join(chars), re.I)


def scrub(text: str, known: Iterable[str]) -> str:
    """Replace exact occurrences of known secret values (any spacing/case) with masked tokens."""
    out = text
    for v in known:
        if v and len(re.sub(r"[\s-]", "", v)) >= SENSITIVE_MIN_DIGITS:
            out = _value_rx(v).sub(id_token(mask(v)), out)
    return out


def tokens_in(text: str) -> list[str]:
    return [m.group(1) for m in _TOKEN.finditer(text)]

# --- vault.py ---
"""Encrypted store for protected values (identity numbers, account numbers...).

The LLM only ever sees a handle (secret://task/id-1) and a masked display.
Only the browser tool calls `resolve`, at fill time.
"""


from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from cryptography.fernet import Fernet, InvalidToken



class SecretStore(Protocol):
    async def put_secret(self, ref: str, task_id: str, kind: str, ciphertext: bytes) -> None: ...
    async def get_secret(self, ref: str) -> bytes | None: ...
    async def count_secrets(self, task_id: str, kind: str) -> int: ...
    async def delete_secrets(self, task_id: str) -> int: ...


@dataclass(frozen=True)
class SecretRef:
    ref: str
    masked: str


def load_or_create_key(key: str | None, key_file: Path) -> bytes:
    """Use VAULT_KEY if set; in dev, create a key file once (git-ignored)."""
    if key:
        return key.encode()
    if key_file.exists():
        return key_file.read_bytes().strip()
    key_file.parent.mkdir(parents=True, exist_ok=True)
    new = Fernet.generate_key()
    key_file.write_bytes(new)
    return new


class Vault:
    def __init__(self, store: SecretStore, key: bytes):
        self._store = store
        self._fernet = Fernet(key)

    async def put(self, task_id: str, kind: str, value: str) -> SecretRef:
        n = await self._store.count_secrets(task_id, kind) + 1
        ref = f"secret://{task_id}/{kind}-{n}"
        await self._store.put_secret(ref, task_id, kind, self._fernet.encrypt(value.encode()))
        return SecretRef(ref=ref, masked=mask(value))

    async def values(self, refs: list[str]) -> list[str]:
        """Plain values for these handles (used only to scrub them out of outgoing text)."""
        out = []
        for r in refs:
            try:
                out.append(await self.resolve(r))
            except KeyError:
                continue
        return out

    async def purge(self, task_id: str) -> int:
        """Delete every secret stored for a task (called when it is finished)."""
        return await self._store.delete_secrets(task_id)

    async def resolve(self, ref: str) -> str:
        blob = await self._store.get_secret(ref)
        if blob is None:
            raise KeyError(f"unknown secret {ref}")
        try:
            return self._fernet.decrypt(blob).decode()
        except InvalidToken as e:
            raise KeyError(f"secret {ref} cannot be decrypted with this key") from e
