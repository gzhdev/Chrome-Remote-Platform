"""Unit tests for all 16 control message types, versioning, size limits, and address validation."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from rbp_protocol import (
    MAX_CONTROL_MESSAGE_BYTES,
    CloseTunnelPayload,
    CommandResultPayload,
    CreateBrowserPayload,
    ErrorCode,
    ErrorPayload,
    GetBrowserPayload,
    HeartbeatAckPayload,
    HeartbeatPayload,
    InstanceEventPayload,
    InstanceState,
    InstanceSummary,
    MessageType,
    NodeHelloPayload,
    NodeSnapshotPayload,
    NodeWelcomePayload,
    OpenTunnelPayload,
    ProfileMode,
    ProtocolError,
    RotateCredentialPayload,
    ScreenshotPayload,
    SnapshotAckPayload,
    StopBrowserPayload,
    build_envelope,
    decode_control_message,
    encode_control_message,
    is_compatible_version,
)


def _deadline() -> datetime:
    return datetime.now(UTC) + timedelta(seconds=30)


def _sample_messages() -> list[tuple[MessageType, object, datetime | None]]:
    now = datetime.now(UTC)
    dl = _deadline()
    return [
        (
            MessageType.NODE_HELLO,
            NodeHelloPayload(
                worker_version="0.1.0",
                os_version="Windows 10 IoT LTSC",
                windows_session_id=1,
                windows_username="browser-runner",
                interactive_session=True,
                chrome_version="157.0.8103.78",
                max_instances=4,
                cpu_cores=8,
                total_memory_mb=16384,
            ),
            None,
        ),
        (
            MessageType.NODE_WELCOME,
            NodeWelcomePayload(assigned_node_id="node-1", connection_epoch=1, server_time=now),
            None,
        ),
        (
            MessageType.NODE_SNAPSHOT,
            NodeSnapshotPayload(
                instances=[
                    InstanceSummary(
                        instance_id="inst-1",
                        profile_id="prof-1",
                        profile_mode=ProfileMode.PERSISTENT,
                        state=InstanceState.READY,
                        generation=1,
                        fenced_epoch=2,
                    )
                ],
                profile_bindings=["prof-1"],
            ),
            None,
        ),
        (MessageType.SNAPSHOT_ACK, SnapshotAckPayload(accepted=True, reconciled_orphans=0), None),
        (
            MessageType.HEARTBEAT,
            HeartbeatPayload(
                cpu_percent=12.5,
                memory_used_mb=4096,
                memory_available_mb=12288,
                disk_free_mb=50000,
                instance_count=1,
                max_instances=4,
            ),
            None,
        ),
        (MessageType.HEARTBEAT_ACK, HeartbeatAckPayload(server_time=now), None),
        (
            MessageType.CREATE_BROWSER,
            CreateBrowserPayload(
                instance_id="inst-2",
                profile_id="prof-2",
                profile_mode=ProfileMode.EPHEMERAL,
                lease_epoch=1,
            ),
            dl,
        ),
        (MessageType.STOP_BROWSER, StopBrowserPayload(instance_id="inst-2", generation=1), dl),
        (MessageType.GET_BROWSER, GetBrowserPayload(instance_id="inst-2", include_targets=True), dl),
        (
            MessageType.OPEN_TUNNEL,
            OpenTunnelPayload(
                tunnel_id="tun-1",
                tunnel_nonce="nonce-abc",
                instance_id="inst-1",
                lease_epoch=3,
                instance_generation=1,
                connection_epoch=1,
                expires_at=dl,
            ),
            dl,
        ),
        (MessageType.CLOSE_TUNNEL, CloseTunnelPayload(instance_id="inst-1", fence_epoch=3), dl),
        (
            MessageType.SCREENSHOT,
            ScreenshotPayload(
                capture_id="cap-1",
                instance_id="inst-1",
                target_id="target-1",
                upload_token="tok-1",
                upload_url="https://rbp.example.com/api/v1/internal/captures/cap-1/upload",
            ),
            dl,
        ),
        (MessageType.ROTATE_CREDENTIAL, RotateCredentialPayload(reason="expiring"), None),
        (
            MessageType.INSTANCE_EVENT,
            InstanceEventPayload(
                instance_id="inst-1",
                generation=1,
                state=InstanceState.FAILED,
                reason="process_crashed",
                exit_code=1,
            ),
            None,
        ),
        (
            MessageType.COMMAND_RESULT,
            CommandResultPayload(
                ok=True,
                command_type=MessageType.CREATE_BROWSER,
                data={"instance_id": "inst-2"},
            ),
            None,
        ),
        (
            MessageType.ERROR,
            ErrorPayload(code=ErrorCode.UNKNOWN_TYPE, message="Unsupported message"),
            None,
        ),
    ]


def test_all_16_message_types_covered_and_roundtrip() -> None:
    samples = _sample_messages()
    assert {m[0] for m in samples} == set(MessageType)
    assert len(samples) == 16

    for msg_type, payload, dl in samples:
        env = build_envelope(
            msg_type,
            node_id="node-1",
            connection_epoch=5,
            payload=payload,  # type: ignore[arg-type]
            deadline_at=dl,
        )
        wire = encode_control_message(env)
        decoded_env, decoded_payload = decode_control_message(wire)
        assert decoded_env.type == msg_type
        assert decoded_env.message_id == env.message_id
        assert type(decoded_payload) is type(payload)
        assert decoded_payload == payload


def test_minor_version_ignores_unknown_optional_fields() -> None:
    assert is_compatible_version("1.3") is True
    env = build_envelope(
        MessageType.HEARTBEAT_ACK,
        node_id="node-1",
        connection_epoch=1,
        payload=HeartbeatAckPayload(server_time=datetime.now(UTC)),
        protocol_version="1.4",
    )
    obj = json.loads(encode_control_message(env))
    obj["future_envelope_field"] = "ok"
    obj["payload"]["future_payload_field"] = 42
    decoded_env, _ = decode_control_message(json.dumps(obj))
    assert decoded_env.protocol_version == "1.4"


def test_incompatible_major_version_rejected() -> None:
    assert is_compatible_version("2.0") is False
    env = build_envelope(
        MessageType.ROTATE_CREDENTIAL,
        node_id="node-1",
        connection_epoch=1,
        payload=RotateCredentialPayload(),
        protocol_version="2.0",
    )
    with pytest.raises(ProtocolError) as exc_info:
        decode_control_message(env.model_dump_json())
    assert exc_info.value.code == ErrorCode.PROTOCOL_VERSION_UNSUPPORTED


def test_unknown_type_and_missing_required_fields() -> None:
    bad_type = json.dumps(
        {
            "protocol_version": "1.0",
            "type": "REBOOT_VM",
            "message_id": str(uuid.uuid4()),
            "request_id": "req-1",
            "node_id": "node-1",
            "connection_epoch": 1,
            "sent_at": datetime.now(UTC).isoformat(),
            "payload": {},
        }
    )
    with pytest.raises(ProtocolError) as exc_type:
        decode_control_message(bad_type)
    assert exc_type.value.code == ErrorCode.UNKNOWN_TYPE

    missing_mid = json.dumps(
        {
            "protocol_version": "1.0",
            "type": "HEARTBEAT_ACK",
            "request_id": "req-1",
            "node_id": "node-1",
            "connection_epoch": 1,
            "sent_at": datetime.now(UTC).isoformat(),
            "payload": {"server_time": datetime.now(UTC).isoformat()},
        }
    )
    with pytest.raises(ProtocolError) as exc_mid:
        decode_control_message(missing_mid)
    assert exc_mid.value.code == ErrorCode.PROTOCOL_INVALID

    missing_deadline = json.dumps(
        {
            "protocol_version": "1.0",
            "type": "CREATE_BROWSER",
            "message_id": str(uuid.uuid4()),
            "request_id": "req-1",
            "node_id": "node-1",
            "connection_epoch": 1,
            "sent_at": datetime.now(UTC).isoformat(),
            "payload": {
                "instance_id": "i1",
                "profile_id": "p1",
                "profile_mode": "persistent",
            },
        }
    )
    with pytest.raises(ProtocolError) as exc_dl:
        decode_control_message(missing_deadline)
    assert exc_dl.value.code == ErrorCode.PROTOCOL_INVALID


def test_oversized_control_message_rejected() -> None:
    huge = "x" * (MAX_CONTROL_MESSAGE_BYTES + 1)
    with pytest.raises(ProtocolError) as exc_info:
        decode_control_message(huge)
    assert exc_info.value.code == ErrorCode.MESSAGE_TOO_LARGE

    env = build_envelope(
        MessageType.ERROR,
        node_id="node-1",
        connection_epoch=1,
        payload=ErrorPayload(code=ErrorCode.INTERNAL, message="a" * MAX_CONTROL_MESSAGE_BYTES),
    )
    with pytest.raises(ProtocolError) as exc_enc:
        encode_control_message(env)
    assert exc_enc.value.code == ErrorCode.MESSAGE_TOO_LARGE


def test_open_tunnel_rejects_address_injection() -> None:
    with pytest.raises(ValueError, match="forbids address fields"):
        OpenTunnelPayload.model_validate(
            {
                "tunnel_id": "tun-1",
                "tunnel_nonce": "n-1",
                "instance_id": "inst-1",
                "lease_epoch": 1,
                "instance_generation": 1,
                "connection_epoch": 1,
                "expires_at": _deadline().isoformat(),
                "target_port": 3389,
            }
        )
