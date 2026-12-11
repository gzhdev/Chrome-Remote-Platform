"""Central configuration for rbp-api and rbp-hub using pydantic-settings."""

from __future__ import annotations

from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

_pending_yaml_data: ContextVar[dict[str, Any] | None] = ContextVar(
    "_pending_yaml_data", default=None
)


class _YamlDictSettingsSource(PydanticBaseSettingsSource):
    """Low-priority settings source backed by parsed YAML dict (overridden by env vars)."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        data = _pending_yaml_data.get() or {}
        return data.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(_pending_yaml_data.get() or {})


class ServiceSettings(BaseModel):
    public_base_url: str = "https://browser.example.com"
    environment: str = "development"  # development | production
    log_level: str = "INFO"
    gateway_id: str = "hub-1"


class NodeSettings(BaseModel):
    heartbeat_interval_seconds: int = 10
    offline_after_seconds: int = 35
    credential_ttl_days: int = 90
    credential_rotation_grace_seconds: int = 300
    enroll_token_default_ttl_hours: int = 24


class SchedulerSettings(BaseModel):
    default_node_capacity: int = 4
    queue_when_full: bool = True
    max_queue_wait_seconds: int = 300
    sync_wait_seconds: int = 10
    create_command_deadline_seconds: int = 30
    idle_instance_ttl_seconds: int = 1800
    min_idle_before_evict_seconds: int = 60
    queue_poll_interval_seconds: int = 2
    idle_reap_interval_seconds: int = 30


class LeaseSettings(BaseModel):
    ttl_seconds: int = 120
    renew_every_seconds: int = 30
    reconnect_grace_seconds: int = 60
    scanner_interval_seconds: int = 5


class CdpGatewaySettings(BaseModel):
    ticket_ttl_seconds: int = 60
    max_open_connections_per_lease: int = 1
    max_concurrent_wss_per_principal: int = 20
    tunnel_connect_timeout_seconds: int = 8
    max_message_mb: int = 32
    buffer_limit_mb: int = 64
    ws_ping_interval_seconds: int = 20
    ws_ping_timeout_seconds: int = 20
    forbidden_origins: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_buffer_vs_message_limits(self) -> CdpGatewaySettings:
        if self.max_message_mb < 1:
            raise ValueError("cdp_gateway.max_message_mb must be >= 1")
        min_buffer_mb = 2 * self.max_message_mb
        if self.buffer_limit_mb < min_buffer_mb:
            raise ValueError(
                f"cdp_gateway.buffer_limit_mb ({self.buffer_limit_mb} MiB) must be at least "
                f"2 * cdp_gateway.max_message_mb ({min_buffer_mb} MiB) so 1-frame protocol "
                f"queue + app queue can hold a {self.max_message_mb} MiB frame"
            )
        return self


class CaptureSettings(BaseModel):
    upload_token_ttl_seconds: int = 120
    sync_wait_seconds: int = 15
    capture_timeout_seconds: int = 10
    max_upload_mb: int = 50
    storage_dir: str = "/var/lib/rbp/captures"


class RetentionSettings(BaseModel):
    lease_tunnel_days: int = 30
    capture_days: int = 7
    audit_days: int = 90
    idempotency_hours: int = 24
    cleanup_interval_seconds: int = 3600


class AuthSettings(BaseModel):
    server_pepper: str = "dev-insecure-pepper-change-in-production"
    console_session_idle_minutes: int = 480
    rate_limit_rps: float = 50.0
    rate_limit_burst: int = 100
    metrics_scrape_token: str | None = None


class InternalRpcSettings(BaseModel):
    hub_base_url: str = "http://127.0.0.1:8001"
    rpc_token: str = "dev-insecure-internal-token-change-in-production"
    rpc_timeout_seconds: float = 35.0


class ControlSettings(BaseSettings):
    """Top-level settings supporting env vars (RBP_*) and optional YAML file."""

    model_config = SettingsConfigDict(
        env_prefix="RBP_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    database_url: str = "postgresql+asyncpg://rbp:rbp@127.0.0.1:5432/rbp_test"
    config_file: str | None = None

    service: ServiceSettings = Field(default_factory=ServiceSettings)
    node: NodeSettings = Field(default_factory=NodeSettings)
    scheduler: SchedulerSettings = Field(default_factory=SchedulerSettings)
    lease: LeaseSettings = Field(default_factory=LeaseSettings)
    cdp_gateway: CdpGatewaySettings = Field(default_factory=CdpGatewaySettings)
    capture: CaptureSettings = Field(default_factory=CaptureSettings)
    retention: RetentionSettings = Field(default_factory=RetentionSettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    internal: InternalRpcSettings = Field(default_factory=InternalRpcSettings)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            _YamlDictSettingsSource(settings_cls),
            file_secret_settings,
        )

    @classmethod
    def from_yaml_and_env(cls, yaml_path: str | Path | None = None) -> ControlSettings:
        """Load defaults from YAML file if provided, with environment variables taking precedence."""
        data: dict[str, Any] = {}
        if yaml_path is not None:
            p = Path(yaml_path)
            if p.exists():
                loaded = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                if isinstance(loaded, dict):
                    data = loaded
        tok = _pending_yaml_data.set(data)
        try:
            return cls()
        finally:
            _pending_yaml_data.reset(tok)


@lru_cache(maxsize=1)
def get_settings() -> ControlSettings:
    """Return cached ControlSettings instance."""
    base = ControlSettings()
    if base.config_file:
        return ControlSettings.from_yaml_and_env(base.config_file)
    return base
