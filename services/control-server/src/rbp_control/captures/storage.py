"""CaptureStore abstraction and local-volume random-key storage implementation."""

from __future__ import annotations

import asyncio
import secrets
import uuid
from pathlib import Path
from typing import Protocol


class CaptureStore(Protocol):
    async def save_bytes(self, object_key: str, data: bytes) -> None: ...
    async def read_bytes(self, object_key: str) -> bytes | None: ...
    async def delete_object(self, object_key: str) -> None: ...


def generate_random_object_key() -> str:
    """Generate an unguessable storage key independent of URL, target, or user input."""
    return f"{uuid.uuid4().hex[:8]}/{secrets.token_hex(16)}.png"


class LocalCaptureStore:
    """Stores captured PNG binaries under a confined local volume directory."""

    def __init__(self, root_dir: Path | str) -> None:
        self._root = Path(root_dir).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root_dir(self) -> Path:
        return self._root

    def _resolve_key(self, object_key: str) -> Path:
        target = (self._root / object_key).resolve()
        if not target.is_relative_to(self._root) or target == self._root:
            raise ValueError(f"Unsafe capture object_key {object_key!r}")
        return target

    def _write_sync(self, object_key: str, data: bytes) -> None:
        target = self._resolve_key(object_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)

    def _read_sync(self, object_key: str) -> bytes | None:
        target = self._resolve_key(object_key)
        if not target.exists() or not target.is_file():
            return None
        return target.read_bytes()

    def _delete_sync(self, object_key: str) -> None:
        target = self._resolve_key(object_key)
        if target.exists():
            target.unlink(missing_ok=True)

    async def save_bytes(self, object_key: str, data: bytes) -> None:
        await asyncio.to_thread(self._write_sync, object_key, data)

    async def read_bytes(self, object_key: str) -> bytes | None:
        return await asyncio.to_thread(self._read_sync, object_key)

    async def delete_object(self, object_key: str) -> None:
        await asyncio.to_thread(self._delete_sync, object_key)
