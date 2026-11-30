"""Provider-neutral request/response types and the error hierarchy the client reacts to."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel

Role = Literal["user", "assistant"]


@dataclass(frozen=True)
class Message:
    role: Role
    content: str


@dataclass(frozen=True)
class Request:
    messages: tuple[Message, ...]
    system: str | None
    temperature: float
    max_output_tokens: int
    timeout_s: float
    schema: type[BaseModel] | None = None


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class LLMResponse:
    text: str
    model: str
    usage: Usage = field(default_factory=Usage)
    latency_ms: int = 0
    cached: bool = False


class LLMError(Exception):
    """Base class. Anything else raised by a provider is a bug."""


class TransientError(LLMError):
    """Timeout, network drop, 5xx, empty reply. Safe to retry."""

    def __init__(self, msg: str, timeout: bool = False):
        super().__init__(msg)
        # A timed-out model is likely to time out again: try the other model instead.
        self.timeout = timeout


class RateLimitError(LLMError):
    """Provider returned 429."""

    def __init__(self, msg: str, retry_after: float | None = None, daily: bool = False):
        super().__init__(msg)
        self.retry_after = retry_after
        self.daily = daily  # the per-day quota is gone, not just the per-minute one


class BudgetExceededError(LLMError):
    """Our own guard refused the call before it reached the provider."""

    def __init__(self, msg: str, retry_after: float | None = None):
        super().__init__(msg)
        self.retry_after = retry_after


class InvalidRequestError(LLMError):
    """4xx other than 429: bad key, bad model, bad schema. Retrying will not help."""

    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


class ConfigRetry(LLMError):
    """The provider rejected an optional setting; it has been dropped, retry right away."""


class StructuredOutputError(LLMError):
    """The model's JSON did not match the schema, even after one repair attempt."""
