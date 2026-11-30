"""Memory layer. One hub, several scopes:

  task state      tasks table (via store)            the current task, always in the packet
  conversation    messages                           full redacted transcript per session/task
  sessions        sessions                           sittings; which task is active
  user            user_memories (consented)          language, state, district... never secrets
  tasks           Mere Kaam over all tasks           status lines, lookup by reference
  knowledge       verified procedures                reused across tasks until stale
  artifacts       files + artifacts table            screenshots, extracts, receipts (encrypted)
  secrets         vault                              identifiers; the LLM only sees handles  
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .artifacts import ArtifactStore
from .conversation_memory import ConversationMemory
from .knowledge_cache import KnowledgeCache
from .session_memory import SessionMemory
from .task_memory import TaskMemory
from .user_memory import UserMemory
from .vault import Vault


@dataclass
class MemoryHub:
    sessions: SessionMemory
    conversation: ConversationMemory
    users: UserMemory
    tasks: TaskMemory
    knowledge: KnowledgeCache
    artifacts: ArtifactStore
    vault: Vault

    @classmethod
    def build(cls, store, key: bytes, artifacts_root: Path) -> "MemoryHub":
        return cls(
            sessions=SessionMemory(store), conversation=ConversationMemory(store), users=UserMemory(store),
            tasks=TaskMemory(store), knowledge=KnowledgeCache(store),
            artifacts=ArtifactStore(store, artifacts_root, key), vault=Vault(store, key),
        )
