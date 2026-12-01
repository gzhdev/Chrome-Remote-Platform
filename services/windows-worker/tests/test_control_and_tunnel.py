"""Integration tests for Group 8: Windows Worker ControlClient, TunnelManager, DPAPI, Fencing & Rotation."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import socket
import sys
import uuid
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
from rbp_control.hub.app import create_hub_app
from rbp_control.hub.registry import NodeConnectionRegistry
from rbp_control.nodes.hub_client import HubClient
from rbp_protocol import (
    CommandResultPayload,
    ErrorCode,
    MessageType,
    OpenTunnelPayload,
    PrincipalRole,
    PrincipalType,
    ProfileMode,
    SnapshotAckPayload,
    build_envelope,
    decode_control_message,
    encode_control_message,
)
from rbp_worker.chrome import LaunchedChrome
from rbp_worker.config import WorkerSettings
from rbp_worker.control_client import (
    ControlClient,
    StoredNodeCredential,
    enroll_with_control_plane,
    load_node_credential,
)
from rbp_worker.instance_manager import InstanceManager
from rbp_worker.store import WorkerStore
from rbp_worker.tunnel_manager import TunnelManager
from rbp_worker.win32_utils import Win32JobObject
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _non_win32_dpapi_compat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow central-PG integration tests to run on Linux CI while real Win32 DPAPI runs on Windows."""
    if sys.platform != "win32":
        monkeypatch.setattr(
            "rbp_worker.control_client.dpapi_protect",
            lambda data, **_kw: b"MOCKDPAPI:" + base64.b64encode(data),
        )
        monkeypatch.setattr(
            "rbp_worker.control_client.dpapi_unprotect",
            lambda blob: base64.b64decode(blob.removeprefix(b"MOCKDPAPI:")),
        )


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


async def _cleanup_central_db(session: AsyncSession) -> None:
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


class RunningServer:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = int(self.sock.getsockname()[1])
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None

    @property
    def http_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws_control_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/ws/v1/nodes/control"

    async def __aenter__(self) -> RunningServer:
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


def _make_fake_cdp_and_launcher(cdp_port: int, browser_path: str):
    """Build a fake launcher pointing at an in-process mock CDP WebSocket server."""
    create_calls = [0]

    async def fake_launcher(**_kw: Any) -> LaunchedChrome:
        create_calls[0] += 1
        return LaunchedChrome(
            pid=999999,
            create_time=1.0,
            exe_path="fake-chrome.exe",
            cdp_port=cdp_port,
            browser_ws_path=browser_path,
            job=Win32JobObject(),
        )

    async def fake_close(*_args: Any, **_kwargs: Any) -> None:
        return None

    return fake_launcher, fake_close, create_calls


@pytest.mark.asyncio
async def test_enroll_dpapi_control_client_commands_and_rotation(tmp_path: Path) -> None:
    """Tests 8.1 (DPAPI), 8.2 (ONLINE + heartbeat), 8.3 (dedup/deadline), 8.4 (GET/STOP), 8.7 (rotate)."""
    clock = FakeClock()
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(offline_after_seconds=35, clock=clock)
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)
    api_app = create_api_app(cfg, db_engine=engine, enable_leader_tasks=False)

    async with RunningServer(hub_app) as hub_srv, RunningServer(api_app) as api_srv:
        hub_client = HubClient(hub_base_url=hub_srv.http_url, internal_token=cfg.internal.rpc_token)
        try:
            async with factory() as s:
                await _cleanup_central_db(s)
                admin = await create_principal(
                    s, name="w8-admin", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
                )
                _, admin_tok = await create_api_key(
                    s,
                    principal_id=admin.id,
                    pepper=cfg.auth.server_pepper,
                    scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
                )
                await s.commit()

            async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
                r_tok = await api.post(
                    "/api/v1/nodes/enroll-tokens",
                    headers={"Authorization": f"Bearer {admin_tok}"},
                    json={"display_name": "worker-e2e", "tags": ["win10"]},
                )
                assert r_tok.status_code == 201
                enroll_tok = r_tok.json()["enroll_token"]

            # 8.1 Enroll and persist DPAPI-protected credential
            w_settings = WorkerSettings(
                data_dir=tmp_path,
                control_ws_url=hub_srv.ws_control_url,
                tunnel_ws_url=f"{hub_srv.ws_control_url.replace('/control', '/tunnel')}",
                heartbeat_interval_seconds=0.3,
                max_instances=3,
                allow_non_interactive=True,
            )
            w_settings.ensure_directories()
            stored = await enroll_with_control_plane(
                api_base_url=api_srv.http_url,
                enroll_token=enroll_tok,
                node_name="worker-e2e",
                credential_path=w_settings.credential_path,
            )
            raw_disk = w_settings.credential_path.read_bytes()
            assert b"rbpn_" not in raw_disk  # encrypted via DPAPI, no plaintext on disk
            loaded = load_node_credential(w_settings.credential_path)
            assert loaded.node_id == stored.node_id
            assert loaded.node_credential == stored.node_credential

            # Separate rotation_clock keeps hub watchdog clock independent from TTL jump
            rotation_clock = FakeClock(loaded.issued_at)
            store = WorkerStore(w_settings.db_path)
            fake_launch, fake_close, create_calls = _make_fake_cdp_and_launcher(
                44555, "/devtools/browser/abc"
            )
            mgr = InstanceManager(
                w_settings,
                store,
                resource_sampler=lambda: (12.0, 8192),
                session_detector=lambda: (1, "devman", True),
                launcher=fake_launch,
                cdp_close_fn=fake_close,
            )
            tunnels = TunnelManager(
                tunnel_ws_url=w_settings.tunnel_ws_url,
                store=store,
                instance_manager=mgr,
                clock=rotation_clock,
            )
            client = ControlClient(
                settings=w_settings,
                store=store,
                instance_manager=mgr,
                tunnel_manager=tunnels,
                credential=loaded,
                clock=rotation_clock,
                session_detector=lambda: (1, "devman", True),
            )
            client.start()
            await client.wait_ready(timeout_seconds=8.0)

            # 8.2 Node is ONLINE on central API and heartbeat updates reported_max_instances=3
            await asyncio.sleep(0.5)
            async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
                r_node = await api.get(
                    f"/api/v1/nodes/{loaded.node_id}",
                    headers={"Authorization": f"Bearer {admin_tok}"},
                )
                assert r_node.status_code == 200
                assert r_node.json()["status"] == "ONLINE"
                assert r_node.json()["reported_max_instances"] == 3

            # 8.4 CREATE_BROWSER -> GET_BROWSER -> STOP_BROWSER via HubClient
            iid = str(uuid.uuid4())
            pid = str(uuid.uuid4())
            r_create = await hub_client.send_command(
                loaded.node_id,
                command_type=MessageType.CREATE_BROWSER,
                payload={
                    "instance_id": iid,
                    "profile_id": pid,
                    "profile_mode": ProfileMode.EPHEMERAL.value,
                    "lease_epoch": 1,
                },
                request_id="cmd-c1",
                deadline_seconds=10.0,
            )
            assert r_create.ok is True
            assert r_create.data["state"] == "READY"
            assert create_calls[0] == 1

            r_get = await hub_client.send_command(
                loaded.node_id,
                command_type=MessageType.GET_BROWSER,
                payload={"instance_id": iid, "include_targets": False},
                request_id="cmd-g1",
                deadline_seconds=10.0,
            )
            assert r_get.ok is True
            assert r_get.data["instance_id"] == iid
            assert r_get.data["generation"] == 1

            # 8.3 Persistent message_id dedup across Worker restart + expired deadline rejection
            conn = registry.get(loaded.node_id)
            assert conn is not None
            dup_msg_id = uuid.uuid4()
            env_once = build_envelope(
                MessageType.CREATE_BROWSER,
                node_id=loaded.node_id,
                connection_epoch=conn.connection_epoch,
                message_id=dup_msg_id,
                request_id="req-dedup-1",
                deadline_at=clock() + timedelta(seconds=30),
                payload={
                    "instance_id": str(uuid.uuid4()),
                    "profile_id": str(uuid.uuid4()),
                    "profile_mode": ProfileMode.EPHEMERAL.value,
                    "lease_epoch": 1,
                },
            )
            fut1 = asyncio.get_running_loop().create_future()
            conn.pending["req-dedup-1"] = fut1
            await conn.send_envelope(env_once)
            res1 = await asyncio.wait_for(fut1, timeout=5.0)
            assert res1.ok is True
            assert create_calls[0] == 2

            # Restart ControlClient & WorkerStore, then replay exact same message_id -> NOT re-executed
            await client.stop()
            store.close()
            store = WorkerStore(w_settings.db_path)
            mgr2 = InstanceManager(
                w_settings,
                store,
                resource_sampler=lambda: (12.0, 8192),
                session_detector=lambda: (1, "devman", True),
                launcher=fake_launch,
                cdp_close_fn=fake_close,
            )
            tunnels2 = TunnelManager(
                tunnel_ws_url=w_settings.tunnel_ws_url,
                store=store,
                instance_manager=mgr2,
                clock=rotation_clock,
            )
            client2 = ControlClient(
                settings=w_settings,
                store=store,
                instance_manager=mgr2,
                tunnel_manager=tunnels2,
                credential=loaded,
                clock=rotation_clock,
                session_detector=lambda: (1, "devman", True),
            )
            client2.start()
            await client2.wait_ready(timeout_seconds=8.0)

            conn2 = registry.get(loaded.node_id)
            assert conn2 is not None
            env_replay = build_envelope(
                MessageType.CREATE_BROWSER,
                node_id=loaded.node_id,
                connection_epoch=conn2.connection_epoch,
                message_id=dup_msg_id,
                request_id="req-dedup-replay",
                deadline_at=clock() + timedelta(seconds=30),
                payload=env_once.payload,
            )
            fut2 = asyncio.get_running_loop().create_future()
            conn2.pending["req-dedup-replay"] = fut2
            await conn2.send_envelope(env_replay)
            res_replay = await asyncio.wait_for(fut2, timeout=5.0)
            assert res_replay.ok is True
            assert create_calls[0] == 2  # Replay served from SQLite cache; launcher NOT called again!

            # Expired deadline rejected
            env_expired = build_envelope(
                MessageType.GET_BROWSER,
                node_id=loaded.node_id,
                connection_epoch=conn2.connection_epoch,
                request_id="req-expired-cmd",
                deadline_at=rotation_clock() - timedelta(seconds=5),
                payload={"instance_id": iid, "include_targets": False},
            )
            fut_exp = asyncio.get_running_loop().create_future()
            conn2.pending["req-expired-cmd"] = fut_exp
            await conn2.send_envelope(env_expired)
            res_exp = await asyncio.wait_for(fut_exp, timeout=5.0)
            assert res_exp.ok is False
            assert res_exp.error_code == ErrorCode.DEADLINE_EXCEEDED

            # Stop browser instance cleanly
            r_stop = await hub_client.send_command(
                loaded.node_id,
                command_type=MessageType.STOP_BROWSER,
                payload={"instance_id": iid, "reason": "test_done"},
                request_id="cmd-s1",
                deadline_seconds=10.0,
            )
            assert r_stop.ok is True
            assert r_stop.data["state"] == "STOPPED"

            # 8.7 Auto credential rotation with controlled clock
            assert await client2.maybe_rotate_credential_once() is False
            ttl_secs = (loaded.expires_at - loaded.issued_at).total_seconds()
            rotation_clock.advance(ttl_secs * 0.85)  # 15% remaining <= 20% threshold
            rotated = await client2.maybe_rotate_credential_once()
            assert rotated or client2.rotation_count >= 1
            reloaded = load_node_credential(w_settings.credential_path)
            assert reloaded.node_credential != loaded.node_credential

            await client2.stop()
            store.close()
        finally:
            async with factory() as s:
                await _cleanup_central_db(s)
            await engine.dispose()


@pytest.mark.asyncio
async def test_tunnel_manager_fencing_injection_and_self_fence(tmp_path: Path) -> None:
    """Tests 8.5 & 8.6: port injection rejected, epoch fencing persisted, forwarder & self-fence."""
    clock = FakeClock()
    sock_cdp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock_cdp.bind(("127.0.0.1", 0))
    cdp_port = int(sock_cdp.getsockname()[1])
    sock_cdp.close()

    sock_gw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock_gw.bind(("127.0.0.1", 0))
    gw_port = int(sock_gw.getsockname()[1])
    sock_gw.close()

    # Start local mock CDP echo server and mock Gateway tunnel+control WS server
    tunnel_connected = asyncio.Event()
    tunnel_closed_on_server = asyncio.Event()
    reconnected_open_ok = asyncio.Event()
    got_frame_from_cdp: list[str] = []
    control_conn_seq = 0
    first_iid_holder: list[str] = []

    async def local_cdp_handler(ws: Any) -> None:
        async for msg in ws:
            req = json.loads(msg)
            await ws.send(json.dumps({"id": req["id"], "result": {"product": "MockCfT"}}))

    async def gateway_handler(ws: Any) -> None:
        nonlocal control_conn_seq
        path = ws.request.path if hasattr(ws, "request") else ""
        if path == "/ws/v1/nodes/tunnel":
            tunnel_connected.set()
            try:
                await ws.send(json.dumps({"id": 42, "method": "Browser.getVersion"}))
                reply = await asyncio.wait_for(ws.recv(), timeout=5.0)
                got_frame_from_cdp.append(str(reply))
                # Wait until closed by fencing or disconnect
                await ws.wait_closed()
            finally:
                tunnel_closed_on_server.set()
            return

        # Control WS mock flow
        control_conn_seq += 1
        conn_num = control_conn_seq
        hello_env, _ = decode_control_message(await ws.recv())
        assert hello_env.type == MessageType.NODE_HELLO
        await ws.send(
            encode_control_message(
                build_envelope(
                    MessageType.NODE_WELCOME,
                    node_id="node-tun-1",
                    connection_epoch=conn_num,
                    request_id=hello_env.request_id,
                    payload={
                        "assigned_node_id": "node-tun-1",
                        "connection_epoch": conn_num,
                        "server_time": clock().isoformat(),
                    },
                )
            )
        )
        snap_env, _ = decode_control_message(await ws.recv())
        assert snap_env.type == MessageType.NODE_SNAPSHOT

        if conn_num > 1:
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.SNAPSHOT_ACK,
                        node_id="node-tun-1",
                        connection_epoch=conn_num,
                        request_id=snap_env.request_id,
                        payload=SnapshotAckPayload(accepted=True),
                    )
                )
            )
            # Re-open lease_epoch=3 on surviving instance to verify transient drop did not poison fenced_epoch
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.OPEN_TUNNEL,
                        node_id="node-tun-1",
                        connection_epoch=conn_num,
                        request_id="req-reconn-3",
                        deadline_at=clock() + timedelta(seconds=10),
                        payload=OpenTunnelPayload(
                            tunnel_id="tun-3-reconn",
                            tunnel_nonce="nonce-3-reconn",
                            instance_id=first_iid_holder[0],
                            lease_epoch=3,
                            instance_generation=1,
                            connection_epoch=conn_num,
                            expires_at=clock() + timedelta(seconds=60),
                        ),
                    )
                )
            )
            while True:
                env, pay = decode_control_message(await asyncio.wait_for(ws.recv(), timeout=5.0))
                if env.type == MessageType.COMMAND_RESULT and isinstance(pay, CommandResultPayload):
                    assert pay.ok is True
                    reconnected_open_ok.set()
                    break
            await ws.wait_closed()
            return

        # 8.6 Send OPEN_TUNNEL BEFORE SNAPSHOT_ACK -> must be rejected as HANDSHAKE_INCOMPLETE
        pre_open = {
            "protocol_version": "1.0",
            "type": "OPEN_TUNNEL",
            "message_id": str(uuid.uuid4()),
            "request_id": "pre-snap-open",
            "node_id": "node-tun-1",
            "connection_epoch": 1,
            "sent_at": clock().isoformat(),
            "deadline_at": (clock() + timedelta(seconds=10)).isoformat(),
            "payload": {
                "tunnel_id": "tun-pre",
                "tunnel_nonce": "nonce-pre",
                "instance_id": "",
                "lease_epoch": 1,
                "instance_generation": 1,
                "connection_epoch": 1,
                "expires_at": (clock() + timedelta(seconds=60)).isoformat(),
            },
        }
        await ws.send(json.dumps(pre_open))
        pre_res_env, pre_res_pay = decode_control_message(await ws.recv())
        assert isinstance(pre_res_pay, CommandResultPayload)
        assert pre_res_pay.ok is False
        assert pre_res_pay.error_code == ErrorCode.HANDSHAKE_INCOMPLETE

        # Now send SNAPSHOT_ACK
        await ws.send(
            encode_control_message(
                build_envelope(
                    MessageType.SNAPSHOT_ACK,
                    node_id="node-tun-1",
                    connection_epoch=1,
                    request_id=snap_env.request_id,
                    payload=SnapshotAckPayload(accepted=True),
                )
            )
        )

        async def _recv_cmd_result() -> tuple[Any, CommandResultPayload]:
            while True:
                env, pay = decode_control_message(await asyncio.wait_for(ws.recv(), timeout=5.0))
                if env.type == MessageType.COMMAND_RESULT and isinstance(pay, CommandResultPayload):
                    return env, pay

        # Create an instance first so TunnelManager has a local CDP target
        iid = str(uuid.uuid4())
        first_iid_holder.append(iid)
        pid = str(uuid.uuid4())
        await ws.send(
            encode_control_message(
                build_envelope(
                    MessageType.CREATE_BROWSER,
                    node_id="node-tun-1",
                    connection_epoch=1,
                    request_id="req-cr",
                    deadline_at=clock() + timedelta(seconds=20),
                    payload={
                        "instance_id": iid,
                        "profile_id": pid,
                        "profile_mode": "ephemeral",
                        "lease_epoch": 1,
                    },
                )
            )
        )
        cr_env, cr_pay = await _recv_cmd_result()
        assert cr_pay.ok is True

        # 8.5 Send OPEN_TUNNEL with injected target_port -> rejected with VALIDATION_FAILED
        inj_msg = {
            "protocol_version": "1.0",
            "type": "OPEN_TUNNEL",
            "message_id": str(uuid.uuid4()),
            "request_id": "req-inj",
            "node_id": "node-tun-1",
            "connection_epoch": 1,
            "sent_at": clock().isoformat(),
            "deadline_at": (clock() + timedelta(seconds=20)).isoformat(),
            "payload": {
                "tunnel_id": "tun-inj",
                "tunnel_nonce": "nonce-inj",
                "instance_id": iid,
                "lease_epoch": 1,
                "instance_generation": 1,
                "connection_epoch": 1,
                "expires_at": (clock() + timedelta(seconds=60)).isoformat(),
                "target_port": 3389,
            },
        }
        await ws.send(json.dumps(inj_msg))
        inj_env, inj_pay = await _recv_cmd_result()
        assert inj_pay.ok is False
        assert inj_pay.error_code == ErrorCode.VALIDATION_FAILED

        # 8.5 Send valid OPEN_TUNNEL (lease_epoch=2) -> relays frame to/from local CDP WS
        await ws.send(
            encode_control_message(
                build_envelope(
                    MessageType.OPEN_TUNNEL,
                    node_id="node-tun-1",
                    connection_epoch=1,
                    request_id="req-open-2",
                    deadline_at=clock() + timedelta(seconds=20),
                    payload=OpenTunnelPayload(
                        tunnel_id="tun-2",
                        tunnel_nonce="nonce-2",
                        instance_id=iid,
                        lease_epoch=2,
                        instance_generation=1,
                        connection_epoch=1,
                        expires_at=clock() + timedelta(seconds=60),
                    ),
                )
            )
        )
        open_env, open_pay = await _recv_cmd_result()
        assert open_pay.ok is True
        await asyncio.wait_for(tunnel_connected.wait(), timeout=5.0)
        await asyncio.sleep(0.2)
        assert len(got_frame_from_cdp) == 1
        assert json.loads(got_frame_from_cdp[0])["result"]["product"] == "MockCfT"

        # 8.6 CLOSE_TUNNEL{fence_epoch=2} -> closes tunnel & persists fence_epoch=2
        await ws.send(
            encode_control_message(
                build_envelope(
                    MessageType.CLOSE_TUNNEL,
                    node_id="node-tun-1",
                    connection_epoch=1,
                    request_id="req-close-2",
                    deadline_at=clock() + timedelta(seconds=10),
                    payload={"instance_id": iid, "fence_epoch": 2, "reason": "revoked"},
                )
            )
        )
        cl_env, cl_pay = await _recv_cmd_result()
        assert cl_pay.ok is True
        await asyncio.wait_for(tunnel_closed_on_server.wait(), timeout=5.0)

        # Replay old lease_epoch=2 -> rejected as STALE_EPOCH
        await ws.send(
            encode_control_message(
                build_envelope(
                    MessageType.OPEN_TUNNEL,
                    node_id="node-tun-1",
                    connection_epoch=1,
                    request_id="req-stale-2",
                    deadline_at=clock() + timedelta(seconds=10),
                    payload=OpenTunnelPayload(
                        tunnel_id="tun-stale",
                        tunnel_nonce="nonce-stale",
                        instance_id=iid,
                        lease_epoch=2,
                        instance_generation=1,
                        connection_epoch=1,
                        expires_at=clock() + timedelta(seconds=60),
                    ),
                )
            )
        )
        st_env, st_pay = await _recv_cmd_result()
        assert st_pay.ok is False
        assert st_pay.error_code == ErrorCode.STALE_EPOCH

        # Open newer tunnel (lease_epoch=3), then drop control WS -> verify 8.6 self-fencing closes tunnel!
        tunnel_closed_on_server.clear()
        tunnel_connected.clear()
        await ws.send(
            encode_control_message(
                build_envelope(
                    MessageType.OPEN_TUNNEL,
                    node_id="node-tun-1",
                    connection_epoch=1,
                    request_id="req-open-3",
                    deadline_at=clock() + timedelta(seconds=10),
                    payload=OpenTunnelPayload(
                        tunnel_id="tun-3",
                        tunnel_nonce="nonce-3",
                        instance_id=iid,
                        lease_epoch=3,
                        instance_generation=1,
                        connection_epoch=1,
                        expires_at=clock() + timedelta(seconds=60),
                    ),
                )
            )
        )
        _, open3_pay = await _recv_cmd_result()
        assert open3_pay.ok is True
        await asyncio.wait_for(tunnel_connected.wait(), timeout=5.0)
        # Drop control connection abruptly -> TunnelManager.close_all() closes tun-3!
        await ws.close()

    async with (
        websockets.serve(local_cdp_handler, "127.0.0.1", cdp_port),
        websockets.serve(gateway_handler, "127.0.0.1", gw_port),
    ):
        w_settings = WorkerSettings(
            data_dir=tmp_path,
            control_ws_url=f"ws://127.0.0.1:{gw_port}/ws/v1/nodes/control",
            tunnel_ws_url=f"ws://127.0.0.1:{gw_port}/ws/v1/nodes/tunnel",
            heartbeat_interval_seconds=60.0,
            allow_non_interactive=True,
        )
        w_settings.ensure_directories()
        store = WorkerStore(w_settings.db_path)
        fake_launch, fake_close, _ = _make_fake_cdp_and_launcher(cdp_port, "/devtools/browser/mock")
        mgr = InstanceManager(
            w_settings,
            store,
            resource_sampler=lambda: (10.0, 8192),
            session_detector=lambda: (1, "devman", True),
            launcher=fake_launch,
            cdp_close_fn=fake_close,
        )
        tunnels = TunnelManager(
            tunnel_ws_url=w_settings.tunnel_ws_url,
            store=store,
            instance_manager=mgr,
            clock=clock,
        )
        cred = StoredNodeCredential(
            node_id="node-tun-1",
            node_credential="rbpn_node-tun-1_secret",
            issued_at=clock(),
            expires_at=clock() + timedelta(days=90),
        )
        client = ControlClient(
            settings=w_settings,
            store=store,
            instance_manager=mgr,
            tunnel_manager=tunnels,
            credential=cred,
            clock=clock,
            session_detector=lambda: (1, "devman", True),
        )
        client.start()
        try:
            await asyncio.wait_for(tunnel_closed_on_server.wait(), timeout=8.0)
            await asyncio.wait_for(reconnected_open_ok.wait(), timeout=8.0)
            inst_row = store.get_instance(first_iid_holder[0])
            assert inst_row is not None and inst_row.fenced_epoch == 2
        finally:
            await client.stop()
            store.close()
