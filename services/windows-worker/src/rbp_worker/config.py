"""Worker configuration loading (runtime.yaml + RBP_WORKER_* env) and hot reload."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class HotReloadableConfig(BaseModel):
    max_instances: int = Field(default=4, ge=1, le=64)
    cpu_soft_limit_percent: float = Field(default=85.0, ge=10.0, le=100.0)
    min_free_memory_mb: int = Field(default=2048, ge=128)
    log_level: str = "INFO"


class WorkerSettings(BaseSettings):
    """Configuration for the Windows Browser Service Worker."""

    model_config = SettingsConfigDict(
        env_prefix="RBP_WORKER_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    data_dir: Path = Path("C:/RBP-Worker")
    runtime_yaml_path: Path | None = None
    chrome_path: Path = Path("C:/RBP-Worker/cft/chrome.exe")
    worker_version: str = "0.1.0"

    # Central control connectivity
    public_base_url: str = "https://browser.example.com"
    control_ws_url: str = "wss://browser.example.com/ws/v1/nodes/control"
    tunnel_ws_url: str = "wss://browser.example.com/ws/v1/nodes/tunnel"
    ca_bundle_path: Path | None = None

    # Hot-reloadable runtime tuning
    max_instances: int = Field(default=4, ge=1, le=64)
    cpu_soft_limit_percent: float = Field(default=85.0, ge=10.0, le=100.0)
    min_free_memory_mb: int = Field(default=2048, ge=128)
    log_level: str = "INFO"

    # Timeouts & intervals
    start_timeout_seconds: float = Field(default=20.0, gt=0.5)
    stop_grace_seconds: float = Field(default=10.0, gt=0.5)
    health_probe_interval_seconds: float = Field(default=15.0, gt=0.05)
    health_probe_timeout_seconds: float = Field(default=5.0, gt=0.05)
    heartbeat_interval_seconds: float = Field(default=10.0, gt=0.05)
    reconnect_max_backoff_seconds: float = Field(default=60.0, gt=1.0)
    screenshot_timeout_seconds: float = Field(default=10.0, gt=1.0)
    credential_rotate_threshold_fraction: float = Field(default=0.20, gt=0.0, lt=0.9)

    # Local diagnostic API (loopback only)
    local_api_host: str = "127.0.0.1"
    local_api_port: int = 8765
    local_api_token: str | None = None

    # Behavior flags
    auto_recreate_idle_on_crash: bool = False
    allow_non_interactive: bool = False

    @property
    def profiles_dir(self) -> Path:
        return self.data_dir / "profiles"

    @property
    def downloads_dir(self) -> Path:
        return self.data_dir / "downloads"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "worker.db"

    @property
    def credential_path(self) -> Path:
        return self.data_dir / "node-credential.bin"

    def ensure_directories(self) -> None:
        for d in (self.data_dir, self.profiles_dir, self.downloads_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)

    def apply_runtime_yaml(self, yaml_path: Path | None = None) -> HotReloadableConfig:
        """Load hot-reloadable fields from runtime.yaml and apply them in place."""
        path = yaml_path or self.runtime_yaml_path or (self.data_dir / "runtime.yaml")
        if not path.exists():
            return HotReloadableConfig(
                max_instances=self.max_instances,
                cpu_soft_limit_percent=self.cpu_soft_limit_percent,
                min_free_memory_mb=self.min_free_memory_mb,
                log_level=self.log_level,
            )
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError("runtime.yaml must contain a YAML mapping")
        updated = HotReloadableConfig(
            max_instances=int(raw.get("max_instances", self.max_instances)),
            cpu_soft_limit_percent=float(raw.get("cpu_soft_limit_percent", self.cpu_soft_limit_percent)),
            min_free_memory_mb=int(raw.get("min_free_memory_mb", self.min_free_memory_mb)),
            log_level=str(raw.get("log_level", self.log_level)),
        )
        self.max_instances = updated.max_instances
        self.cpu_soft_limit_percent = updated.cpu_soft_limit_percent
        self.min_free_memory_mb = updated.min_free_memory_mb
        self.log_level = updated.log_level
        return updated


class RuntimeConfigWatcher:
    """Watches runtime.yaml for changes and reloads hot-updatable worker settings."""

    def __init__(
        self,
        settings: WorkerSettings,
        yaml_path: Path | None = None,
        *,
        on_reload: Callable[[HotReloadableConfig], None] | None = None,
    ) -> None:
        self._settings = settings
        self._yaml_path = yaml_path or settings.runtime_yaml_path or (settings.data_dir / "runtime.yaml")
        self._on_reload = on_reload
        self._task: asyncio.Task[None] | None = None

    def reload_now(self) -> HotReloadableConfig:
        updated = self._settings.apply_runtime_yaml(self._yaml_path)
        if self._on_reload is not None:
            self._on_reload(updated)
        return updated

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._watch_loop(), name="worker-config-watcher")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None

    def _matches_yaml_path(self, changed_path: str) -> bool:
        return Path(changed_path).resolve() == self._yaml_path.resolve()

    async def _watch_loop(self) -> None:
        from watchfiles import awatch

        watch_dir = self._yaml_path.parent
        await asyncio.to_thread(watch_dir.mkdir, parents=True, exist_ok=True)
        async for changes in awatch(watch_dir):
            for _change, changed_path in changes:
                if self._matches_yaml_path(changed_path):
                    with contextlib.suppress(Exception):
                        self.reload_now()
