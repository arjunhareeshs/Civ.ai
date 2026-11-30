"""Tool catalogue and shared result types. Every external effect goes through a registered tool."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

ErrorKind = Literal["locator", "timeout", "site_down", "blocked", "control", "unavailable",
                    "quota", "bad_args", "other"]


class ToolError(Exception):
    def __init__(self, kind: ErrorKind, message: str):
        super().__init__(message)
        self.kind = kind


class NetworkSummary(BaseModel):
    failed_requests: list[str] = Field(default_factory=list)
    http_errors: list[str] = Field(default_factory=list)  # "500 https://..."
    page_errors: list[str] = Field(default_factory=list)


class ToolResult(BaseModel):
    ok: bool
    status: Literal["ok", "error", "unknown"] = "ok"
    error: str | None = None
    error_kind: ErrorKind | None = None
    observation: Any = None  # BrowserObservation
    network: NetworkSummary | None = None
    verification_notes: list[str] = Field(default_factory=list)
    artifact_ids: list[str] = Field(default_factory=list)
    data: dict[str, Any] = Field(default_factory=dict)
    replayed: bool = False


@dataclass
class ToolCall:
    task_id: str
    args: dict[str, Any]
    secret_value: str | None = None


Handler = Callable[[ToolCall], Awaitable[ToolResult]]


@dataclass
class ToolSpec:
    name: str
    description: str
    risk: Literal["low", "medium", "high"]
    handler: Handler
    capabilities: list[str] = field(default_factory=list)


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool {spec.name} already registered")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        try:
            return self._tools[name]
        except KeyError:
            raise ToolError("unavailable", f"no tool named {name}") from None

    def names(self) -> list[str]:
        return sorted(self._tools)

    def by_capability(self, capability: str) -> list[ToolSpec]:
        return [t for t in self._tools.values() if capability in t.capabilities]
