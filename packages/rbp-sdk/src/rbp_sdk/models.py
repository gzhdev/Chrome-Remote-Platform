"""Configuration and typed result models for the RBP Client SDK."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class SdkConfig:
    """Client SDK configuration reading explicit args with RBP_* env fallbacks."""

    base_url: str = field(default_factory=lambda: os.environ.get("RBP_BASE_URL", "http://127.0.0.1:8000"))
    api_key: str = field(default_factory=lambda: os.environ.get("RBP_API_KEY", ""))
    ca_bundle: str | Path | None = field(default_factory=lambda: os.environ.get("RBP_CA_BUNDLE"))
    request_timeout_seconds: float = 35.0
    max_acquire_retries: int = 3
    poll_interval_seconds: float = 0.5
    trust_env: bool = False

    def __repr__(self) -> str:
        return (
            f"SdkConfig(base_url={self.base_url!r}, api_key='***', "
            f"ca_bundle={self.ca_bundle!r})"
        )

    def ssl_verify(self) -> bool | str:
        return str(self.ca_bundle) if self.ca_bundle is not None else True

    def normalized_base_url(self) -> str:
        return self.base_url.rstrip("/")


@dataclass(frozen=True)
class TargetInfo:
    target_id: str
    type: str
    title: str
    url: str
    attached: bool = False


@dataclass(frozen=True)
class ScreenshotResult:
    capture_id: str
    data: bytes
    sha256: str
    width: int | None
    height: int | None
    size_bytes: int
    truncated: bool
    captured_at: datetime | None


DEFAULT_RECONNECT_GRACE_SECONDS = 60


def recoverable_grace_deadline(lease: dict[str, Any]) -> datetime | None:
    """Compute true recoverable deadline (explicit grace_until, else expires_at + grace_seconds)."""
    grace_raw = lease.get("grace_until")
    if grace_raw:
        dt = datetime.fromisoformat(str(grace_raw))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    exp_raw = lease.get("expires_at")
    if not exp_raw:
        return None
    exp_dt = datetime.fromisoformat(str(exp_raw))
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.replace(tzinfo=UTC)
    else:
        exp_dt = exp_dt.astimezone(UTC)
    grace_sec = int(lease.get("reconnect_grace_seconds") or DEFAULT_RECONNECT_GRACE_SECONDS)
    return exp_dt + timedelta(seconds=max(0, grace_sec))
