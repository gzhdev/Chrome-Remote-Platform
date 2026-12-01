"""Integration and unit tests for Group 6: Node Registry & Central Control Channel."""

from __future__ import annotations

import asyncio
import contextlib
import re
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets
from rbp_control.api.app import create_api_app
from rbp_control.auth.service import ROLE_ALLOWED_SCOPES, create_api_key, create_principal
from rbp_control.config import ControlSettings
from rbp_control.db.models import (
    ApiKey,
    AuditEvent,
    BrowserInstance,
    BrowserProfile,
    Lease,
    Node,
    NodeCredential,
    NodeEnrollToken,
    Principal,
)
from rbp_control.db.session import create_engine_and_factory
from rbp_control.errors import AppError
from rbp_control.events import PgEventListener
from rbp_control.hub.app import create_hub_app
from rbp_control.hub.registry import NodeConnectionRegistry
from rbp_control.metrics import (
    CONTROL_AUTH_FAILURES,
    CONTROL_HANDSHAKE_TIMEOUTS,
    CONTROL_HEARTBEAT_TIMEOUTS,
    CONTROL_TLS_ERRORS,
)
from rbp_control.nodes.hub_client import HubClient
from rbp_control.nodes.service import (
    authenticate_node_credential,
    create_enroll_token,
    mark_stale_nodes_offline,
)
from rbp_protocol import (
    CommandResultPayload,
    ErrorCode,
    HeartbeatPayload,
    InstanceState,
    InstanceSummary,
    LeaseState,
    MessageType,
    NodeHelloPayload,
    NodeSnapshotPayload,
    NodeState,
    PrincipalRole,
    PrincipalType,
    ProfileMode,
    RotateCredentialPayload,
    StopBrowserPayload,
    build_envelope,
    decode_control_message,
    encode_control_message,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


async def _cleanup_db(session: AsyncSession) -> None:
    for model in (
        AuditEvent,
        Lease,
        BrowserInstance,
        BrowserProfile,
        NodeCredential,
        NodeEnrollToken,
        Node,
        ApiKey,
        Principal,
    ):
        await session.execute(model.__table__.delete())
    await session.commit()


class RunningHubServer:
    """Run FastAPI/uvicorn hub on an ephemeral 127.0.0.1 TCP port for real WebSocket tests."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = int(self.sock.getsockname()[1])
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/ws/v1/nodes/control"

    async def __aenter__(self) -> RunningHubServer:
        import uvicorn

        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning")
        self._server = uvicorn.Server(config)
        self._server.install_signal_handlers = lambda: None
        self._task = asyncio.create_task(self._server.serve(sockets=[self.sock]))
        for _ in range(100):
            if self._server.started:
                break
            await asyncio.sleep(0.05)
        return self

    async def __aexit__(self, *_args: Any) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._task, timeout=5.0)
        with contextlib.suppress(OSError):
            self.sock.close()


async def _handshake_worker(
    ws: Any,
    *,
    node_id: str,
    max_instances: int = 4,
    snapshot_instances: list[InstanceSummary] | None = None,
) -> tuple[int, Any]:
    hello = build_envelope(
        MessageType.NODE_HELLO,
        node_id=node_id,
        connection_epoch=0,
        request_id="hello-1",
        payload=NodeHelloPayload(
            worker_version="0.1.0",
            os_version="Windows-10-Test",
            windows_session_id=1,
            windows_username="devman",
            interactive_session=True,
            chrome_version="157.0.8103.78",
            max_instances=max_instances,
            cpu_cores=8,
            total_memory_mb=16384,
        ),
    )
    await ws.send(encode_control_message(hello))
    w_env, w_pay = decode_control_message(await asyncio.wait_for(ws.recv(), timeout=5.0))
    assert w_env.type == MessageType.NODE_WELCOME
    epoch = w_env.connection_epoch
    assert w_pay.assigned_node_id == node_id  # type: ignore[attr-defined]

    snap = build_envelope(
        MessageType.NODE_SNAPSHOT,
        node_id=node_id,
        connection_epoch=epoch,
        request_id="snap-1",
        payload=NodeSnapshotPayload(instances=snapshot_instances or []),
    )
    await ws.send(encode_control_message(snap))
    ack_env, ack_pay = decode_control_message(await asyncio.wait_for(ws.recv(), timeout=5.0))
    assert ack_env.type == MessageType.SNAPSHOT_ACK
    return epoch, ack_pay


@pytest.mark.asyncio
async def test_enroll_policy_tags_drain_and_docs_examples() -> None:
    """Tests 6.1, 6.7, and 6.9 doc protocol example validation."""
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    api_app = create_api_app(cfg, db_engine=engine, enable_leader_tasks=False)
    transport = httpx.ASGITransport(app=api_app)

    try:
        async with factory() as s:
            await _cleanup_db(s)
            admin = await create_principal(
                s, name="n-admin", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, admin_tok = await create_api_key(
                s,
                principal_id=admin.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            # Create an expired enroll token directly with past time
            past = datetime.now(UTC) - timedelta(hours=48)
            _, expired_tok = await create_enroll_token(
                s,
                created_by=admin.id,
                pepper=cfg.auth.server_pepper,
                display_name="expired-node",
                ttl_hours=1,
                now=past,
            )
            await s.commit()

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            hdrs = {"Authorization": f"Bearer {admin_tok}"}

            # Invalid tag on enroll token -> 422
            r_bad_tag = await client.post(
                "/api/v1/nodes/enroll-tokens",
                headers=hdrs,
                json={"display_name": "n1", "tags": ["Bad Tag!"]},
            )
            assert r_bad_tag.status_code == 422
            assert r_bad_tag.json()["error"]["code"] == "VALIDATION_FAILED"

            # Valid enroll token
            r_tok = await client.post(
                "/api/v1/nodes/enroll-tokens",
                headers=hdrs,
                json={"display_name": "win-node-1", "tags": ["win11", "project:alpha"]},
            )
            assert r_tok.status_code == 201
            enroll_tok = r_tok.json()["enroll_token"]

            # 6.1 Self-reported node_id is ignored; central generates node_id
            r_enroll = await client.post(
                "/api/v1/nodes/enroll",
                json={"enroll_token": enroll_tok, "node_id": "attacker-node-id"},
            )
            assert r_enroll.status_code == 201
            data = r_enroll.json()
            assert data["node_id"] != "attacker-node-id"
            assert data["node_id"].startswith("node-")
            assert data["node_credential"].startswith(f"rbpn_{data['node_id']}_")
            assert data["tags"] == ["win11", "project:alpha"]
            node_id = data["node_id"]

            # 6.1 Reuse of consumed token -> 401 and no extra node created
            r_reuse = await client.post("/api/v1/nodes/enroll", json={"enroll_token": enroll_tok})
            assert r_reuse.status_code == 401
            nodes_list = (await client.get("/api/v1/nodes", headers=hdrs)).json()
            assert [n["id"] for n in nodes_list] == [node_id]

            # 6.1 Expired enroll token -> 401 + failed audit event written
            r_exp = await client.post("/api/v1/nodes/enroll", json={"enroll_token": expired_tok})
            assert r_exp.status_code == 401
            async with factory() as s:
                fail_ev = (
                    await s.execute(
                        select(AuditEvent).where(
                            AuditEvent.action == "node.enroll",
                            AuditEvent.result == "denied",
                            AuditEvent.reason == "enroll_token_expired",
                        )
                    )
                ).scalar_one_or_none()
                assert fail_ev is not None

            # 6.7 Policy max_instances min() calculation & drain/resume & illegal tag update
            r_pol = await client.patch(
                f"/api/v1/nodes/{node_id}/policy",
                headers=hdrs,
                json={"policy_max_instances": 2, "cpu_soft_limit_percent": 80.0},
            )
            assert r_pol.status_code == 200
            assert r_pol.json()["reported_max_instances"] == 4
            assert r_pol.json()["policy_max_instances"] == 2
            assert r_pol.json()["effective_max_instances"] == 2

            r_pol_up = await client.patch(
                f"/api/v1/nodes/{node_id}/policy",
                headers=hdrs,
                json={"policy_max_instances": 8},
            )
            assert r_pol_up.status_code == 200
            assert r_pol_up.json()["effective_max_instances"] == 4  # min(reported=4, policy=8)

            r_drain = await client.post(f"/api/v1/nodes/{node_id}/drain", headers=hdrs)
            assert r_drain.status_code == 200
            assert r_drain.json()["draining"] is True

            r_resume = await client.post(f"/api/v1/nodes/{node_id}/resume", headers=hdrs)
            assert r_resume.status_code == 200
            assert r_resume.json()["draining"] is False

            r_bad_tags = await client.put(
                f"/api/v1/nodes/{node_id}/tags",
                headers=hdrs,
                json={"tags": ["Win 11!"]},
            )
            assert r_bad_tags.status_code == 422
            assert r_bad_tags.json()["error"]["code"] == "VALIDATION_FAILED"
            node_after = (await client.get(f"/api/v1/nodes/{node_id}", headers=hdrs)).json()
            assert node_after["tags"] == ["win11", "project:alpha"]  # unchanged

    finally:
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()


def test_node_protocol_docs_examples() -> None:
    """6.9 Validate every JSON protocol example in docs/node-protocol.md with rbp-protocol."""
    doc_path = Path(__file__).resolve().parents[3] / "docs" / "node-protocol.md"
    doc_text = doc_path.read_text(encoding="utf-8")
    json_blocks = re.findall(r"```json\s*\n(.*?)\n```", doc_text, flags=re.DOTALL)
    assert len(json_blocks) >= 6
    for raw_json in json_blocks:
        env, payload = decode_control_message(raw_json)
        assert env.type is not None
        assert payload is not None


@pytest.mark.asyncio
async def test_hub_handshake_commands_heartbeat_rotation_and_revoke(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Tests 6.2, 6.3, 6.4, 6.6, and 6.8 telemetry over real loopback Hub WebSocket."""
    clock = FakeClock()
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(
        offline_after_seconds=35,
        handshake_timeout_seconds=0.6,
        watchdog_interval_seconds=60.0,
        clock=clock,
    )
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)

    async with RunningHubServer(hub_app) as hub:
        hub_client = HubClient(
            hub_base_url=hub.base_url,
            internal_token=cfg.internal.rpc_token,
            default_timeout_seconds=10.0,
        )
        api_app = create_api_app(cfg, db_engine=engine, hub_client=hub_client, enable_leader_tasks=False)
        api_transport = httpx.ASGITransport(app=api_app)

        try:
            async with factory() as s:
                await _cleanup_db(s)
                admin = await create_principal(
                    s, name="hub-admin", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
                )
                _, admin_tok = await create_api_key(
                    s,
                    principal_id=admin.id,
                    pepper=cfg.auth.server_pepper,
                    scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
                )
                await s.commit()

            async with httpx.AsyncClient(transport=api_transport, base_url="http://test") as api:
                hdrs = {"Authorization": f"Bearer {admin_tok}"}
                r_t1 = await api.post(
                    "/api/v1/nodes/enroll-tokens", headers=hdrs, json={"display_name": "n1"}
                )
                r_n1 = await api.post(
                    "/api/v1/nodes/enroll", json={"enroll_token": r_t1.json()["enroll_token"]}
                )
                n1_data = r_n1.json()
                n1_id = n1_data["node_id"]
                n1_cred = n1_data["node_credential"]

                r_t2 = await api.post(
                    "/api/v1/nodes/enroll-tokens", headers=hdrs, json={"display_name": "n2"}
                )
                r_n2 = await api.post(
                    "/api/v1/nodes/enroll", json={"enroll_token": r_t2.json()["enroll_token"]}
                )
                n2_data = r_n2.json()
                n2_id = n2_data["node_id"]
                n2_cred = n2_data["node_credential"]

            # Track PG LISTEN/NOTIFY node_changed events
            changed_nodes: list[str] = []

            async def _on_notify(_ch: str, payload: str) -> None:
                changed_nodes.append(payload)

            listener = PgEventListener(cfg.database_url, ["node_changed"], _on_notify)
            await listener.start()
            await listener.wait_connected()

            try:
                # 6.8 Bad token rejected + counter incremented
                auth_fail_before = CONTROL_AUTH_FAILURES.labels(reason="invalid_token")._value.get()
                with pytest.raises((websockets.exceptions.WebSocketException, OSError)):
                    async with websockets.connect(
                        hub.ws_url,
                        additional_headers={"Authorization": "Bearer rbpn_fake_badsecret"},
                        proxy=None,
                    ):
                        pass
                auth_fail_after = CONTROL_AUTH_FAILURES.labels(reason="invalid_token")._value.get()
                assert auth_fail_after == auth_fail_before + 1

                # 6.8 Handshake timeout -> counter incremented + handshake incomplete
                hs_to_before = CONTROL_HANDSHAKE_TIMEOUTS._value.get()
                async with websockets.connect(
                    hub.ws_url,
                    additional_headers={"Authorization": f"Bearer {n1_cred}"},
                    proxy=None,
                ) as ws_idle:
                    err_raw = await asyncio.wait_for(ws_idle.recv(), timeout=3.0)
                    err_env, err_pay = decode_control_message(err_raw)
                    assert err_env.type == MessageType.ERROR
                    assert err_pay.code == ErrorCode.HANDSHAKE_INCOMPLETE  # type: ignore[attr-defined]
                assert CONTROL_HANDSHAKE_TIMEOUTS._value.get() == hs_to_before + 1

                # 6.2 Major version mismatch rejected + non-snapshot before SNAPSHOT_ACK rejected
                async with websockets.connect(
                    hub.ws_url,
                    additional_headers={"Authorization": f"Bearer {n1_cred}"},
                    proxy=None,
                ) as ws_bad_ver:
                    bad_ver_msg = encode_control_message(
                        build_envelope(
                            MessageType.NODE_HELLO,
                            node_id=n1_id,
                            connection_epoch=0,
                            protocol_version="2.0",
                            payload=NodeHelloPayload(
                                worker_version="0.1.0",
                                protocol_version="2.0",
                                os_version="Win10",
                                windows_session_id=1,
                                windows_username="devman",
                                interactive_session=True,
                                chrome_version="157",
                                max_instances=4,
                                cpu_cores=8,
                                total_memory_mb=16384,
                            ),
                        )
                    )
                    await ws_bad_ver.send(bad_ver_msg)
                    raw_bad_ver = await asyncio.wait_for(ws_bad_ver.recv(), timeout=3.0)
                    r_env, r_pay = decode_control_message(raw_bad_ver)
                    assert r_env.type == MessageType.ERROR
                    assert r_pay.code == ErrorCode.PROTOCOL_VERSION_UNSUPPORTED  # type: ignore[attr-defined]

                # 6.2 Handshake + replacement connection + 6.3 RPC + 6.4 heartbeat + 6.6 rotate
                ws1 = await websockets.connect(
                    hub.ws_url,
                    additional_headers={"Authorization": f"Bearer {n1_cred}"},
                    proxy=None,
                )
                epoch1, _ = await _handshake_worker(ws1, node_id=n1_id)
                assert epoch1 >= 1

                # Connect second WS for n1 -> replaces ws1 and gets higher epoch
                ws1_new = await websockets.connect(
                    hub.ws_url,
                    additional_headers={"Authorization": f"Bearer {n1_cred}"},
                    proxy=None,
                )
                epoch2, _ = await _handshake_worker(ws1_new, node_id=n1_id)
                assert epoch2 > epoch1
                with pytest.raises(websockets.exceptions.ConnectionClosed) as cc:
                    await asyncio.wait_for(ws1.recv(), timeout=3.0)
                assert cc.value.rcvd is not None
                assert cc.value.rcvd.code == 4409

                # Keep n2 online on its own socket to prove isolation during rotation/revocation
                ws2 = await websockets.connect(
                    hub.ws_url,
                    additional_headers={"Authorization": f"Bearer {n2_cred}"},
                    proxy=None,
                )
                epoch_n2, _ = await _handshake_worker(ws2, node_id=n2_id)

                # 6.3 RPC command: success path
                async def _worker_reply_once() -> None:
                    raw_cmd = await asyncio.wait_for(ws1_new.recv(), timeout=3.0)
                    cmd_env, _ = decode_control_message(raw_cmd)
                    assert cmd_env.type == MessageType.GET_BROWSER
                    reply = build_envelope(
                        MessageType.COMMAND_RESULT,
                        node_id=n1_id,
                        connection_epoch=epoch2,
                        request_id=cmd_env.request_id,
                        payload=CommandResultPayload(
                            ok=True,
                            command_type=MessageType.GET_BROWSER,
                            data={"state": "READY"},
                        ),
                    )
                    await ws1_new.send(encode_control_message(reply))

                reply_task = asyncio.create_task(_worker_reply_once())
                rpc_res = await hub_client.send_command(
                    n1_id,
                    command_type=MessageType.GET_BROWSER,
                    payload={"instance_id": "i-1", "include_targets": False},
                    request_id="req-ok-1",
                    deadline_seconds=5.0,
                )
                await reply_task
                assert rpc_res.ok is True
                assert rpc_res.data["state"] == "READY"

                # 6.3 RPC command: timeout path -> DEADLINE_EXCEEDED with reconcile_required
                with pytest.raises(AppError) as exc_to:
                    await hub_client.send_command(
                        n1_id,
                        command_type=MessageType.GET_BROWSER,
                        payload={"instance_id": "i-1", "include_targets": False},
                        request_id="req-timeout-1",
                        deadline_seconds=0.3,
                    )
                assert exc_to.value.code == ErrorCode.DEADLINE_EXCEEDED
                assert exc_to.value.details.get("reconcile_required") is True
                # Drain the timed-out command from ws1_new
                _ = await asyncio.wait_for(ws1_new.recv(), timeout=3.0)

                # 6.3 RPC command: disconnected node -> NODE_OFFLINE
                with pytest.raises(AppError) as exc_unconn:
                    await hub_client.send_command(
                        "node-not-connected",
                        command_type=MessageType.GET_BROWSER,
                        payload={"instance_id": "i-1"},
                        request_id="req-unconn-1",
                        deadline_seconds=2.0,
                    )
                assert exc_unconn.value.code == ErrorCode.NODE_OFFLINE

                # 6.4 Heartbeat: soft resource breach -> DEGRADED, normal -> ONLINE
                hb_bad = build_envelope(
                    MessageType.HEARTBEAT,
                    node_id=n1_id,
                    connection_epoch=epoch2,
                    request_id="hb-bad",
                    payload=HeartbeatPayload(
                        cpu_percent=92.0,
                        memory_used_mb=14000,
                        memory_available_mb=1500,
                        disk_free_mb=50000,
                        instance_count=0,
                        max_instances=2,
                        interactive_session=True,
                    ),
                )
                await ws1_new.send(encode_control_message(hb_bad))
                hb_ack, _ = decode_control_message(await asyncio.wait_for(ws1_new.recv(), timeout=3.0))
                assert hb_ack.type == MessageType.HEARTBEAT_ACK
                async with factory() as s:
                    db_n1 = await s.get(Node, n1_id)
                    assert db_n1 is not None
                    assert db_n1.status == NodeState.DEGRADED.value
                    assert db_n1.reported_max_instances == 2

                # Recover via normal heartbeat
                hb_good = build_envelope(
                    MessageType.HEARTBEAT,
                    node_id=n1_id,
                    connection_epoch=epoch2,
                    request_id="hb-good",
                    payload=HeartbeatPayload(
                        cpu_percent=15.0,
                        memory_used_mb=4000,
                        memory_available_mb=12000,
                        disk_free_mb=50000,
                        instance_count=0,
                        max_instances=4,
                        interactive_session=True,
                    ),
                )
                await ws1_new.send(encode_control_message(hb_good))
                _ = decode_control_message(await asyncio.wait_for(ws1_new.recv(), timeout=3.0))
                async with factory() as s:
                    db_n1 = await s.get(Node, n1_id)
                    assert db_n1 is not None
                    assert db_n1.status == NodeState.ONLINE.value
                    assert db_n1.reported_max_instances == 4

                # 6.6 Credential rotation: old cred works in grace period, fails after grace, n2 unaffected
                rot_env = build_envelope(
                    MessageType.ROTATE_CREDENTIAL,
                    node_id=n1_id,
                    connection_epoch=epoch2,
                    request_id="rot-1",
                    payload=RotateCredentialPayload(reason="expiring"),
                )
                await ws1_new.send(encode_control_message(rot_env))
                rot_ack_env, rot_ack_pay = decode_control_message(
                    await asyncio.wait_for(ws1_new.recv(), timeout=3.0)
                )
                assert rot_ack_env.type == MessageType.COMMAND_RESULT
                new_n1_cred = rot_ack_pay.data["node_credential"]  # type: ignore[attr-defined]
                assert new_n1_cred != n1_cred
                async with factory() as s:
                    ok_old_in_grace, _ = await authenticate_node_credential(
                        s, token=n1_cred, pepper=cfg.auth.server_pepper, now=clock()
                    )
                    assert ok_old_in_grace is not None
                    ok_old_expired, reason_exp = await authenticate_node_credential(
                        s,
                        token=n1_cred,
                        pepper=cfg.auth.server_pepper,
                        now=clock() + timedelta(seconds=cfg.node.credential_rotation_grace_seconds + 5),
                    )
                    assert ok_old_expired is None
                    assert reason_exp == "expired"
                    ok_new, _ = await authenticate_node_credential(
                        s,
                        token=new_n1_cred,
                        pepper=cfg.auth.server_pepper,
                        now=clock() + timedelta(seconds=cfg.node.credential_rotation_grace_seconds + 5),
                    )
                    assert ok_new is not None
                    # n2 credential still valid
                    ok_n2, _ = await authenticate_node_credential(
                        s, token=n2_cred, pepper=cfg.auth.server_pepper, now=clock()
                    )
                    assert ok_n2 is not None

                # 6.4 Controlled clock heartbeat timeout: advance +36s -> n1 OFFLINE + counter incremented
                hb_to_before = CONTROL_HEARTBEAT_TIMEOUTS._value.get()
                clock.advance(36.0)
                timed_out = await registry.check_heartbeat_timeouts_once()
                assert n1_id in timed_out
                assert CONTROL_HEARTBEAT_TIMEOUTS._value.get() >= hb_to_before + 1
                async with factory() as s:
                    db_n1 = await s.get(Node, n1_id)
                    assert db_n1 is not None
                    assert db_n1.status == NodeState.OFFLINE.value
                with pytest.raises(websockets.exceptions.ConnectionClosed):
                    await asyncio.wait_for(ws1_new.recv(), timeout=3.0)

                # Reconnect n1 with rotated cred, then test 6.4 immediate DEGRADED on disconnect
                ws1_reconn = await websockets.connect(
                    hub.ws_url,
                    additional_headers={"Authorization": f"Bearer {new_n1_cred}"},
                    proxy=None,
                )
                _, _ = await _handshake_worker(ws1_reconn, node_id=n1_id)
                await ws1_reconn.close()
                await asyncio.sleep(0.25)
                async with factory() as s:
                    db_n1 = await s.get(Node, n1_id)
                    assert db_n1 is not None
                    assert db_n1.status == NodeState.DEGRADED.value

                # 6.4 API fallback offline marking when hub stops completely
                clock.advance(40.0)
                async with factory() as s:
                    fallback_marked = await mark_stale_nodes_offline(
                        s, offline_after_seconds=35, now=clock()
                    )
                    await s.commit()
                    assert n1_id in fallback_marked
                    db_n1 = await s.get(Node, n1_id)
                    assert db_n1 is not None
                    assert db_n1.status == NodeState.OFFLINE.value

                # 6.6 Revoke n2 credential via REST API -> disconnects ws2 immediately & rejects reconnect
                async with httpx.AsyncClient(transport=api_transport, base_url="http://test") as api:
                    r_rev = await api.post(
                        f"/api/v1/nodes/{n2_id}/credentials/revoke",
                        headers={"Authorization": f"Bearer {admin_tok}"},
                    )
                    assert r_rev.status_code == 200
                    assert r_rev.json()["disconnected"] is True
                    assert r_rev.json()["status"] == "OFFLINE"
                with pytest.raises(websockets.exceptions.ConnectionClosed):
                    await asyncio.wait_for(ws2.recv(), timeout=3.0)
                with pytest.raises((websockets.exceptions.WebSocketException, OSError)):
                    async with websockets.connect(
                        hub.ws_url,
                        additional_headers={"Authorization": f"Bearer {n2_cred}"},
                        proxy=None,
                    ):
                        pass

                # 6.8 TLS error metric endpoint increments counter & logs
                tls_before = CONTROL_TLS_ERRORS._value.get()
                async with httpx.AsyncClient(base_url=hub.base_url, trust_env=False) as hclient:
                    r_tls = await hclient.post(
                        "/internal/v1/metrics/tls-error",
                        headers={"X-Internal-Token": cfg.internal.rpc_token},
                        json={"reason": "cert_expired", "source_ip": "10.0.0.5"},
                    )
                    assert r_tls.status_code == 200
                assert CONTROL_TLS_ERRORS._value.get() == tls_before + 1
                assert n1_id in changed_nodes
                logs_out = capsys.readouterr().out
                for expected_event in (
                    "control_auth_rejected",
                    "control_handshake_timeout",
                    "control_heartbeat_timeout",
                    "control_tls_failure",
                ):
                    assert expected_event in logs_out
            finally:
                await listener.stop()
        finally:
            pass

    # 6.3 Outside hub context (hub stopped) -> HubClient maps ConnectError to NODE_OFFLINE
    dead_client = HubClient(hub_base_url=hub.base_url, internal_token=cfg.internal.rpc_token)
    with pytest.raises(AppError) as exc_dead:
        await dead_client.send_command(
            "any-node",
            command_type=MessageType.GET_BROWSER,
            payload={"instance_id": "x"},
            request_id="req-dead",
            deadline_seconds=1.0,
        )
    assert exc_dead.value.code == ErrorCode.NODE_OFFLINE

    async with factory() as s:
        await _cleanup_db(s)
    await engine.dispose()


@pytest.mark.asyncio
async def test_snapshot_reconciliation_table_driven() -> None:
    """6.5 Table-driven integration test covering orphan, missing, generation mismatch, and healthy keep."""
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    hub_app = create_hub_app(cfg, db_engine=engine)

    async with RunningHubServer(hub_app) as hub:
        try:
            async with factory() as s:
                await _cleanup_db(s)
                admin = await create_principal(
                    s, name="rec-admin", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
                )
                _, _ = await create_api_key(
                    s,
                    principal_id=admin.id,
                    pepper=cfg.auth.server_pepper,
                    scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
                )
                _, enroll_tok = await create_enroll_token(
                    s, created_by=admin.id, pepper=cfg.auth.server_pepper, display_name="rec-node"
                )
                from rbp_control.nodes.service import enroll_node

                node, _, node_cred = await enroll_node(
                    s,
                    enroll_token=enroll_tok,
                    pepper=cfg.auth.server_pepper,
                    credential_ttl_days=90,
                )

                now = datetime.now(UTC)
                p_miss = BrowserProfile(
                    id="prof-miss", name="p-miss", owner_id=admin.id, mode="persistent"
                )
                p_gen = BrowserProfile(id="prof-gen", name="p-gen", owner_id=admin.id, mode="persistent")
                p_ok = BrowserProfile(id="prof-ok", name="p-ok", owner_id=admin.id, mode="persistent")
                s.add_all([p_miss, p_gen, p_ok])
                await s.flush()

                inst_miss = BrowserInstance(
                    id="inst-miss", node_id=node.id, profile_id=p_miss.id, generation=1, state="BUSY"
                )
                inst_gen = BrowserInstance(
                    id="inst-gen", node_id=node.id, profile_id=p_gen.id, generation=1, state="BUSY"
                )
                inst_ok = BrowserInstance(
                    id="inst-ok", node_id=node.id, profile_id=p_ok.id, generation=2, state="BUSY"
                )
                s.add_all([inst_miss, inst_gen, inst_ok])
                await s.flush()

                l_miss = Lease(
                    id="lease-miss",
                    instance_id=inst_miss.id,
                    principal_id=admin.id,
                    profile_id=p_miss.id,
                    node_id=node.id,
                    instance_generation=1,
                    lease_epoch=1,
                    state=LeaseState.ACTIVE.value,
                    expires_at=now + timedelta(seconds=120),
                )
                l_gen = Lease(
                    id="lease-gen",
                    instance_id=inst_gen.id,
                    principal_id=admin.id,
                    profile_id=p_gen.id,
                    node_id=node.id,
                    instance_generation=1,
                    lease_epoch=1,
                    state=LeaseState.ACTIVE.value,
                    expires_at=now + timedelta(seconds=120),
                )
                l_ok = Lease(
                    id="lease-ok",
                    instance_id=inst_ok.id,
                    principal_id=admin.id,
                    profile_id=p_ok.id,
                    node_id=node.id,
                    instance_generation=2,
                    lease_epoch=1,
                    state=LeaseState.ACTIVE.value,
                    expires_at=now + timedelta(seconds=120),
                )
                s.add_all([l_miss, l_gen, l_ok])
                await s.commit()

            snapshot_items = [
                InstanceSummary(
                    instance_id="inst-orphan",
                    profile_id="prof-orphan",
                    profile_mode=ProfileMode.PERSISTENT,
                    state=InstanceState.READY,
                    generation=1,
                ),
                InstanceSummary(
                    instance_id="inst-gen",
                    profile_id="prof-gen",
                    profile_mode=ProfileMode.PERSISTENT,
                    state=InstanceState.READY,
                    generation=3,  # differs from central gen=1
                ),
                InstanceSummary(
                    instance_id="inst-ok",
                    profile_id="prof-ok",
                    profile_mode=ProfileMode.PERSISTENT,
                    state=InstanceState.BUSY,
                    generation=2,  # matches
                ),
            ]
            async with websockets.connect(
                hub.ws_url,
                additional_headers={"Authorization": f"Bearer {node_cred}"},
                proxy=None,
            ) as ws:
                epoch, ack = await _handshake_worker(
                    ws, node_id=node.id, snapshot_instances=snapshot_items
                )
                assert ack.reconciled_orphans == 1
                assert ack.reconciled_missing == 1
                assert ack.reconciled_generation_mismatch == 1

                # Expect STOP_BROWSER command for inst-orphan only
                cmd_raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                cmd_env, cmd_pay = decode_control_message(cmd_raw)
                assert cmd_env.type == MessageType.STOP_BROWSER
                assert isinstance(cmd_pay, StopBrowserPayload)
                assert cmd_pay.instance_id == "inst-orphan"
                assert cmd_pay.delete_profile_dir is False
                await ws.send(
                    encode_control_message(
                        build_envelope(
                            MessageType.COMMAND_RESULT,
                            node_id=node.id,
                            connection_epoch=epoch,
                            request_id=cmd_env.request_id,
                            payload=CommandResultPayload(ok=True, command_type=MessageType.STOP_BROWSER),
                        )
                    )
                )

            async with factory() as s:
                assert (await s.get(BrowserInstance, "inst-miss")).state == "STOPPED"  # type: ignore[union-attr]
                assert (await s.get(Lease, "lease-miss")).state == "FAILED"  # type: ignore[union-attr]
                db_gen = await s.get(BrowserInstance, "inst-gen")
                assert db_gen is not None and db_gen.generation == 3
                assert (await s.get(Lease, "lease-gen")).state == "FAILED"  # type: ignore[union-attr]
                assert (await s.get(BrowserInstance, "inst-ok")).state == "BUSY"  # type: ignore[union-attr]
                assert (await s.get(Lease, "lease-ok")).state == "ACTIVE"  # type: ignore[union-attr]

                rec_audits = (
                    await s.execute(
                        select(AuditEvent).where(AuditEvent.action == "node.snapshot_reconcile")
                    )
                ).scalars().all()
                reasons = {a.reason for a in rec_audits}
                expected = {"orphan_instance", "missing_instance_marked_stopped", "generation_mismatch"}
                assert expected <= reasons
        finally:
            async with factory() as s:
                await _cleanup_db(s)
            await engine.dispose()
