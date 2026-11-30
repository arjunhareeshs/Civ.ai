"""Validates a proposal, resolves secrets at the last moment, and calls the tool exactly once.

Idempotency key = task + action sequence number + action hash. A crash after the tool ran
but before the checkpoint replays the stored result instead of acting twice.
"""

from __future__ import annotations

import hashlib
import logging

from ...memory.privacy import protect
from ...memory.vault import Vault
from ...tools.registry import ToolCall, ToolRegistry, ToolResult
from ..policies.risk_engine import Risk
from ..proposals import Research, action_hash, proposal_hash
from ..state import TaskState
from .retry import with_retry

log = logging.getLogger("bolseva.executor")


def idempotency_key(task: TaskState, item) -> str:
    h = proposal_hash(item) if isinstance(item, Research) else action_hash(item)
    return hashlib.sha256(f"{task.task_id}:{task.action_seq}:{h}".encode()).hexdigest()[:32]


class Dispatcher:
    def __init__(self, registry: ToolRegistry, ledger, vault: Vault, retry_base_delay_s: float = 0.5):
        self._registry = registry
        self._ledger = ledger  # SqliteStore: ledger_get / ledger_start / ledger_finish
        self._vault = vault
        self.delay = retry_base_delay_s

    async def dispatch(self, task: TaskState, item, risk: Risk) -> ToolResult:
        """`item` is a browser call (schemas.BrowserCall) or a Research proposal."""
        if isinstance(item, Research):
            name, args = "web_search", item.model_dump(mode="json")
        else:
            name, args = "browser", item.model_dump(mode="json")

        key = idempotency_key(task, item)
        prior = await self._ledger.ledger_get(key)
        if prior and prior.status == "done" and prior.result is not None:
            log.info("replaying ledger result for %s", key)
            return ToolResult.model_validate({**prior.result, "replayed": True})
        if prior and prior.status == "started" and risk == "high":
            return ToolResult(
                ok=False, status="unknown", error_kind="other",
                error="a previous attempt was interrupted; read the page to check before retrying",
            )

        spec = self._registry.get(name)
        secret = await self._resolve(task, item)
        await self._ledger.ledger_start(key, task.task_id, _redacted(args))
        result = await with_retry(
            lambda: spec.handler(ToolCall(task.task_id, args, secret)),
            retry_allowed=risk != "high", base_delay_s=self.delay,
        )
        await self._ledger.ledger_finish(key, result.model_dump(mode="json"))
        return result

    async def _resolve(self, task: TaskState, item) -> str | None:
        """Value to type: a confirmed fact (secrets decrypted only here) or the literal value."""
        tool = getattr(item, "tool", None)
        if tool not in ("write", "touch"):
            return None
        if getattr(item, "fact", None):
            f = task.facts[item.fact]
            return await self._vault.resolve(f.secret_ref) if f.secret_ref else f.value
        return getattr(item, "value", None) if tool == "write" else getattr(item, "option", None)


def _redacted(args: dict) -> dict:
    return {k: protect(v).text if isinstance(v, str) else v for k, v in args.items()}
