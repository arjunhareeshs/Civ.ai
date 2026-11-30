"""Encrypted store for protected values (identity numbers, account numbers...).

The LLM only ever sees a handle (secret://task/id-1) and a masked display.
Only the browser tool calls `resolve`, at fill time.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from cryptography.fernet import Fernet, InvalidToken

from .privacy import mask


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
