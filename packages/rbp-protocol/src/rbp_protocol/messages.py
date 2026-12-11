"""Control-plane WebSocket message envelopes, typed payloads, versioning, and size limits."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from rbp_protocol.errors import ErrorCode
from rbp_protocol.states import InstanceState, ProfileMode

PROTOCOL_VERSION = "1.1"
SUPPORTED_MAJOR_VERSION = 1
MAX_CONTROL_MESSAGE_BYTES = 256 * 1024  # 256 KiB


class ProtocolModel(BaseModel):
    """Base model ignoring unknown optional fields for same-major compatibility."""

    model_config = ConfigDict(extra="ignore")


class MessageType(StrEnum):
    NODE_HELLO = "NODE_HELLO"
    NODE_WELCOME = "NODE_WELCOME"
    NODE_SNAPSHOT = "NODE_SNAPSHOT"
    SNAPSHOT_ACK = "SNAPSHOT_ACK"
    HEARTBEAT = "HEARTBEAT"
    HEARTBEAT_ACK = "HEARTBEAT_ACK"
    CREATE_BROWSER = "CREATE_BROWSER"
    STOP_BROWSER = "STOP_BROWSER"
    GET_BROWSER = "GET_BROWSER"
    OPEN_TUNNEL = "OPEN_TUNNEL"
    CLOSE_TUNNEL = "CLOSE_TUNNEL"
    SCREENSHOT = "SCREENSHOT"
    ROTATE_CREDENTIAL = "ROTATE_CREDENTIAL"
    INSTANCE_EVENT = "INSTANCE_EVENT"
    COMMAND_RESULT = "COMMAND_RESULT"
    ERROR = "ERROR"


COMMAND_MESSAGE_TYPES: frozenset[MessageType] = frozenset(
    {
        MessageType.CREATE_BROWSER,
        MessageType.STOP_BROWSER,
        MessageType.GET_BROWSER,
        MessageType.OPEN_TUNNEL,
        MessageType.CLOSE_TUNNEL,
        MessageType.SCREENSHOT,
    }
)


class InstanceSummary(ProtocolModel):
    instance_id: str
    profile_id: str
    profile_mode: ProfileMode
    state: InstanceState
    generation: int = Field(ge=1)
    fenced_epoch: int = Field(default=0, ge=0)
    last_error: str | None = None


class NodeHelloPayload(ProtocolModel):
    worker_version: str
    protocol_version: str = PROTOCOL_VERSION
    os_version: str
    windows_session_id: int
    windows_username: str
    interactive_session: bool
    chrome_version: str
    max_instances: int = Field(ge=1)
    cpu_cores: int = Field(ge=1)
    total_memory_mb: int = Field(ge=1)


class NodeWelcomePayload(ProtocolModel):
    assigned_node_id: str
    connection_epoch: int = Field(ge=1)
    heartbeat_interval_seconds: int = Field(default=10, ge=1)
    offline_after_seconds: int = Field(default=35, ge=5)
    server_time: datetime
    max_control_message_bytes: int = MAX_CONTROL_MESSAGE_BYTES


class NodeSnapshotPayload(ProtocolModel):
    instances: list[InstanceSummary] = Field(default_factory=list)
    profile_bindings: list[str] = Field(default_factory=list)


class SnapshotAckPayload(ProtocolModel):
    accepted: bool = True
    reconciled_orphans: int = 0
    reconciled_missing: int = 0
    reconciled_generation_mismatch: int = 0


class HeartbeatPayload(ProtocolModel):
    cpu_percent: float = Field(ge=0.0, le=100.0)
    memory_used_mb: int = Field(ge=0)
    memory_available_mb: int = Field(ge=0)
    disk_free_mb: int = Field(ge=0)
    disk_free_percent: float = Field(default=100.0, ge=0.0, le=100.0)
    instance_count: int = Field(ge=0)
    max_instances: int = Field(ge=1)
    interactive_session: bool = True
    instance_states: dict[str, int] = Field(default_factory=dict)


class HeartbeatAckPayload(ProtocolModel):
    server_time: datetime


class CreateBrowserPayload(ProtocolModel):
    instance_id: str
    profile_id: str
    profile_mode: ProfileMode
    lease_epoch: int = Field(default=0, ge=0)


class StopBrowserPayload(ProtocolModel):
    instance_id: str
    profile_id: str | None = None
    generation: int | None = Field(default=None, ge=1)
    reason: str = "requested"
    delete_profile_dir: bool = False


class GetBrowserPayload(ProtocolModel):
    instance_id: str
    include_targets: bool = False


_FORBIDDEN_TUNNEL_ADDRESS_FIELDS = frozenset(
    {"host", "port", "target_host", "target_port", "url", "ws_url", "path", "cdp_url"}
)


class OpenTunnelPayload(BaseModel):
    """Open data tunnel payload; rejects any address/port/URL injection fields."""

    model_config = ConfigDict(extra="allow")

    tunnel_id: str
    tunnel_nonce: str
    instance_id: str
    lease_epoch: int = Field(ge=1)
    instance_generation: int = Field(ge=1)
    connection_epoch: int = Field(ge=1)
    expires_at: datetime

    @model_validator(mode="before")
    @classmethod
    def reject_address_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            forbidden = _FORBIDDEN_TUNNEL_ADDRESS_FIELDS.intersection(data.keys())
            if forbidden:
                raise ValueError(f"OPEN_TUNNEL forbids address fields: {sorted(forbidden)}")
        return data


class CloseTunnelPayload(ProtocolModel):
    instance_id: str
    fence_epoch: int = Field(ge=0)
    tunnel_id: str | None = None
    reason: str = "lease_ended"


class ScreenshotPayload(ProtocolModel):
    capture_id: str
    instance_id: str
    target_id: str
    upload_token: str
    upload_url: str
    full_page: bool = False
    max_height_px: int = Field(default=16384, ge=1)
    timeout_seconds: int = Field(default=10, ge=1)
    lease_epoch: int | None = Field(default=None, ge=1)
    instance_generation: int | None = Field(default=None, ge=1)


class RotateCredentialPayload(ProtocolModel):
    reason: str = "expiring"


class InstanceEventPayload(ProtocolModel):
    instance_id: str
    generation: int = Field(ge=1)
    state: InstanceState
    reason: str
    exit_code: int | None = None
    diagnostic_log_path: str | None = None


class CommandResultPayload(ProtocolModel):
    ok: bool
    command_type: MessageType
    error_code: ErrorCode | None = None
    error_message: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class ErrorPayload(ProtocolModel):
    code: ErrorCode
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


PAYLOAD_MODELS: dict[MessageType, type[BaseModel]] = {
    MessageType.NODE_HELLO: NodeHelloPayload,
    MessageType.NODE_WELCOME: NodeWelcomePayload,
    MessageType.NODE_SNAPSHOT: NodeSnapshotPayload,
    MessageType.SNAPSHOT_ACK: SnapshotAckPayload,
    MessageType.HEARTBEAT: HeartbeatPayload,
    MessageType.HEARTBEAT_ACK: HeartbeatAckPayload,
    MessageType.CREATE_BROWSER: CreateBrowserPayload,
    MessageType.STOP_BROWSER: StopBrowserPayload,
    MessageType.GET_BROWSER: GetBrowserPayload,
    MessageType.OPEN_TUNNEL: OpenTunnelPayload,
    MessageType.CLOSE_TUNNEL: CloseTunnelPayload,
    MessageType.SCREENSHOT: ScreenshotPayload,
    MessageType.ROTATE_CREDENTIAL: RotateCredentialPayload,
    MessageType.INSTANCE_EVENT: InstanceEventPayload,
    MessageType.COMMAND_RESULT: CommandResultPayload,
    MessageType.ERROR: ErrorPayload,
}


class ControlEnvelope(ProtocolModel):
    """Unified control WebSocket message envelope."""

    protocol_version: str = PROTOCOL_VERSION
    type: MessageType
    message_id: uuid.UUID
    request_id: str
    node_id: str
    connection_epoch: int = Field(ge=0)
    sent_at: datetime
    deadline_at: datetime | None = None
    payload: dict[str, Any]

    @model_validator(mode="after")
    def _validate_command_deadline_and_payload(self) -> ControlEnvelope:
        if self.type in COMMAND_MESSAGE_TYPES and self.deadline_at is None:
            raise ValueError(f"{self.type.value} requires deadline_at")
        return self

    def parse_payload(self) -> BaseModel:
        """Validate and return the typed payload model for this envelope's message type."""
        model_cls = PAYLOAD_MODELS[self.type]
        return model_cls.model_validate(self.payload)


def parse_protocol_version(version: str) -> tuple[int, int]:
    """Parse '<major>.<minor>' protocol version string."""
    parts = version.split(".")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise ValueError(f"Invalid protocol_version format: {version!r}")
    return int(parts[0]), int(parts[1])


def is_compatible_version(version: str, expected_major: int = SUPPORTED_MAJOR_VERSION) -> bool:
    """Return True iff version parses as '<major>.<minor>' and major == expected_major."""
    major, _ = parse_protocol_version(version)
    return major == expected_major


def protocol_supports_stop_profile_id(version: str | None) -> bool:
    """Return True if a peer's protocol_version supports StopBrowserPayload.profile_id (>= 1.1)."""
    if not version:
        return False
    try:
        major, minor = parse_protocol_version(version)
    except ValueError:
        return False
    return major == SUPPORTED_MAJOR_VERSION and minor >= 1


class ProtocolError(ValueError):
    """Raised when encoding or decoding a control message violates protocol rules."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        self.code = code
        super().__init__(message)


def build_envelope(
    msg_type: MessageType,
    *,
    node_id: str,
    connection_epoch: int,
    payload: BaseModel | dict[str, Any],
    request_id: str | None = None,
    message_id: uuid.UUID | None = None,
    deadline_at: datetime | None = None,
    protocol_version: str = PROTOCOL_VERSION,
) -> ControlEnvelope:
    """Construct and validate a ControlEnvelope with a typed or dict payload."""
    payload_dict = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
    # Validate payload eagerly
    PAYLOAD_MODELS[msg_type].model_validate(payload_dict)
    return ControlEnvelope(
        protocol_version=protocol_version,
        type=msg_type,
        message_id=message_id or uuid.uuid4(),
        request_id=request_id or str(uuid.uuid4()),
        node_id=node_id,
        connection_epoch=connection_epoch,
        sent_at=datetime.now(UTC),
        deadline_at=deadline_at,
        payload=payload_dict,
    )


def encode_control_message(
    envelope: ControlEnvelope,
    *,
    max_bytes: int = MAX_CONTROL_MESSAGE_BYTES,
) -> str:
    """Serialize a ControlEnvelope to JSON text, enforcing the control-frame size cap."""
    raw = envelope.model_dump_json()
    if len(raw.encode("utf-8")) > max_bytes:
        raise ProtocolError(
            ErrorCode.MESSAGE_TOO_LARGE,
            f"Control message exceeds max size {max_bytes} bytes",
        )
    return raw


def decode_control_message(
    raw: str | bytes,
    *,
    max_bytes: int = MAX_CONTROL_MESSAGE_BYTES,
    expected_major: int = SUPPORTED_MAJOR_VERSION,
) -> tuple[ControlEnvelope, BaseModel]:
    """Decode and validate raw JSON control message, checking size, version, type, and payload."""
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    if len(raw_bytes) > max_bytes:
        raise ProtocolError(
            ErrorCode.MESSAGE_TOO_LARGE,
            f"Control message exceeds max size {max_bytes} bytes",
        )

    try:
        obj = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise ProtocolError(ErrorCode.PROTOCOL_INVALID, f"Invalid JSON: {exc}") from exc

    if not isinstance(obj, dict):
        raise ProtocolError(ErrorCode.PROTOCOL_INVALID, "Control message must be a JSON object")

    raw_version = obj.get("protocol_version")
    if not isinstance(raw_version, str):
        raise ProtocolError(ErrorCode.PROTOCOL_INVALID, "Missing or invalid protocol_version")
    try:
        major, _ = parse_protocol_version(raw_version)
    except ValueError as exc:
        raise ProtocolError(ErrorCode.PROTOCOL_INVALID, str(exc)) from exc
    if major != expected_major:
        raise ProtocolError(
            ErrorCode.PROTOCOL_VERSION_UNSUPPORTED,
            f"Unsupported protocol major version {major}; expected {expected_major}.x",
        )

    raw_type = obj.get("type")
    if not isinstance(raw_type, str):
        raise ProtocolError(ErrorCode.PROTOCOL_INVALID, "Missing or invalid message type")
    try:
        MessageType(raw_type)
    except ValueError as exc:
        raise ProtocolError(ErrorCode.UNKNOWN_TYPE, f"Unknown message type: {raw_type}") from exc

    try:
        envelope = ControlEnvelope.model_validate(obj)
        typed_payload = envelope.parse_payload()
    except (ValidationError, ValueError) as exc:
        raise ProtocolError(ErrorCode.PROTOCOL_INVALID, f"Invalid control message: {exc}") from exc

    return envelope, typed_payload
