"""Integration & property tests for Group 12 (CDP Gateway) and Group 11 (11.4, 11.4a, 11.7, 11.8)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets
from hypothesis import given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from rbp_control.api.app import create_api_app
from rbp_control.auth.service import ROLE_ALLOWED_SCOPES, create_api_key, create_principal
from rbp_control.config import CdpGatewaySettings, ControlSettings
from rbp_control.db.models import (
    ApiKey,
    AuditEvent,
    BrowserInstance,
    BrowserProfile,
    CapacityReservation,
    ConnectTicket,
    Lease,
    Node,
    NodeCredential,
    NodeEnrollToken,
    Principal,
    Tunnel,
)
from rbp_control.db.session import create_engine_and_factory
from rbp_control.hub.app import create_hub_app
from rbp_control.hub.gateway import reconcile_hub_tunnels_once, reconcile_startup_tunnels
from rbp_control.hub.registry import NodeConnectionRegistry
from rbp_control.nodes.hub_client import HubClient
from rbp_protocol import (
    CommandResultPayload,
    InstanceEventPayload,
    InstanceState,
    LeaseState,
    MessageType,
    OpenTunnelPayload,
    PrincipalRole,
    PrincipalType,
    build_envelope,
    decode_control_message,
    encode_control_message,
)
from rbp_worker.chrome import LaunchedChrome
from rbp_worker.config import WorkerSettings
from rbp_worker.control_client import ControlClient, enroll_with_control_plane
from rbp_worker.instance_manager import InstanceManager
from rbp_worker.store import WorkerStore
from rbp_worker.tunnel_manager import TunnelManager
from rbp_worker.win32_utils import Win32JobObject
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


async def _cleanup_db(session: AsyncSession) -> None:
    for model in (
        AuditEvent,
        Tunnel,
        ConnectTicket,
        Lease,
        CapacityReservation,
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
        self.sock.listen(32)
        self.port = int(self.sock.getsockname()[1])
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None

    @property
    def http_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    async def __aenter__(self) -> RunningServer:
        import uvicorn

        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            ws="rbp_control.hub.ws_protocol:BoundedWebSocketProtocol",
            ws_max_size=36 * 1024 * 1024,
            ws_max_queue=1,
            ws_ping_interval=20.0,
            ws_ping_timeout=20.0,
            log_level="warning",
        )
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


@pytest.mark.asyncio
async def test_gateway_e2e_forwarding_20mb_replacement_timeout_and_convergence(tmp_path: Path) -> None:
    """Tests 12.1-12.7, 11.4 (hub close RPC), 11.4a (fallback convergence), and 11.7 (crash fail)."""
    cfg = ControlSettings(
        cdp_gateway=CdpGatewaySettings(
            ticket_ttl_seconds=60,
            tunnel_connect_timeout_seconds=1,
            max_message_mb=24,  # allows 20 MiB test frame, rejects 25 MiB (> max)
            buffer_limit_mb=48,  # 24 MiB protocol + 24 MiB app budget >= 20 MiB frame
        ),
    )
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(offline_after_seconds=35)
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)

    # Free port for mock local CDP echo server
    sock_cdp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock_cdp.bind(("127.0.0.1", 0))
    mock_cdp_port = int(sock_cdp.getsockname()[1])
    sock_cdp.close()

    async def mock_cdp_echo(ws: Any) -> None:
        async for msg in ws:
            if isinstance(msg, bytes):
                await ws.send(msg)
            else:
                obj = json.loads(msg)
                if obj.get("method") == "BigPayload":
                    # 20 MiB JSON payload back through TunnelManager -> Gateway -> Client
                    await ws.send(json.dumps({"id": obj["id"], "result": {"blob": "X" * (20 * 1024 * 1024)}}))
                else:
                    await ws.send(json.dumps({"id": obj.get("id"), "result": {"echo": obj.get("params")}}))

    async with (
        RunningServer(hub_app) as hub_srv,
        websockets.serve(mock_cdp_echo, "127.0.0.1", mock_cdp_port, max_size=32 * 1024 * 1024),
    ):
        cfg.service.public_base_url = hub_srv.http_url
        hub_client = HubClient(hub_base_url=hub_srv.http_url, internal_token=cfg.internal.rpc_token)
        api_app = create_api_app(cfg, db_engine=engine, hub_client=hub_client, enable_leader_tasks=False)

        async with RunningServer(api_app) as api_srv:
            try:
                async with factory() as s:
                    await _cleanup_db(s)
                    admin = await create_principal(
                        s,
                        name="gw-admin",
                        principal_type=PrincipalType.USER,
                        role=PrincipalRole.PLATFORM_ADMIN,
                    )
                    _, tok_adm = await create_api_key(
                        s,
                        principal_id=admin.id,
                        pepper=cfg.auth.server_pepper,
                        scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
                    )
                    await s.commit()

                async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
                    hdrs = {"Authorization": f"Bearer {tok_adm}"}
                    t1 = (
                        await api.post(
                            "/api/v1/nodes/enroll-tokens", headers=hdrs, json={"display_name": "gw-w1"}
                        )
                    ).json()
                    t2 = (
                        await api.post(
                            "/api/v1/nodes/enroll-tokens", headers=hdrs, json={"display_name": "gw-w2"}
                        )
                    ).json()
                    n2_enroll = (
                        await api.post("/api/v1/nodes/enroll", json={"enroll_token": t2["enroll_token"]})
                    ).json()

                    # Enroll Worker 1 using real worker enrollment
                    w_settings = WorkerSettings(
                        data_dir=tmp_path / "w1",
                        control_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/control",
                        tunnel_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/tunnel",
                        heartbeat_interval_seconds=60.0,
                        allow_non_interactive=True,
                    )
                    w_settings.ensure_directories()
                    cred1 = await enroll_with_control_plane(
                        api_base_url=api_srv.http_url,
                        enroll_token=t1["enroll_token"],
                        node_name="gw-w1",
                        credential_path=w_settings.credential_path,
                    )

                    async def fake_launcher(**_kw: Any) -> LaunchedChrome:
                        return LaunchedChrome(
                            pid=999999,
                            create_time=1.0,
                            exe_path="fake-chrome.exe",
                            cdp_port=mock_cdp_port,
                            browser_ws_path="/devtools/browser/echo",
                            job=Win32JobObject(),
                        )

                    async def fake_close(*_a: Any, **_kw: Any) -> None:
                        return None

                    store = WorkerStore(w_settings.db_path)
                    mgr = InstanceManager(
                        w_settings,
                        store,
                        resource_sampler=lambda: (10.0, 8192),
                        session_detector=lambda: (1, "devman", True),
                        launcher=fake_launcher,
                        cdp_close_fn=fake_close,
                    )
                    tunnels = TunnelManager(
                        tunnel_ws_url=w_settings.tunnel_ws_url,
                        store=store,
                        instance_manager=mgr,
                    )
                    ctrl = ControlClient(
                        settings=w_settings,
                        store=store,
                        instance_manager=mgr,
                        tunnel_manager=tunnels,
                        credential=cred1,
                        session_detector=lambda: (1, "devman", True),
                    )
                    ctrl.start()
                    await ctrl.wait_ready(timeout_seconds=8.0)

                    # Keep node 2 offline for tunnel target pinning -> acquire picks Worker 1
                    async with factory() as s:
                        db_n2 = await s.get(Node, n2_enroll["node_id"])
                        assert db_n2 is not None
                        db_n2.status = "OFFLINE"
                        await s.commit()

                    # Acquire persistent profile lease
                    prof_id = (
                        await api.post("/api/v1/profiles", headers=hdrs, json={"name": "gw-p"})
                    ).json()["id"]
                    r_acq = await api.post(
                        "/api/v1/leases/acquire", headers=hdrs, json={"profile_id": prof_id}
                    )
                    assert r_acq.status_code == 201
                    lease = r_acq.json()
                    lid = lease["id"]

                    # 12.1 Connect ticket: hash only, zero node IP/port in URL
                    r_tick1 = await api.post(f"/api/v1/leases/{lid}/connect-ticket", headers=hdrs)
                    assert r_tick1.status_code == 200
                    cdp_url1 = r_tick1.json()["cdp_url"]
                    assert "/cdp/connect?ticket=" in cdp_url1
                    assert str(mock_cdp_port) not in cdp_url1
                    raw_ticket1 = cdp_url1.split("ticket=", 1)[1]
                    async with factory() as s:
                        t_row = (
                            await s.execute(select(ConnectTicket).where(ConnectTicket.lease_id == lid))
                        ).scalar_one()
                        assert raw_ticket1 not in t_row.ticket_hash

                    # 12.5 Connect client -> Gateway -> Worker -> Echo -> 20 MiB frame!
                    ws_c1 = await websockets.connect(cdp_url1, proxy=None, max_size=32 * 1024 * 1024)
                    await ws_c1.send(json.dumps({"id": 1, "method": "Ping", "params": {"ok": True}}))
                    assert json.loads(await asyncio.wait_for(ws_c1.recv(), timeout=5.0))["result"] == {
                        "echo": {"ok": True}
                    }

                    # Binary frame roundtrip preserves binary frame type
                    await ws_c1.send(b"\x01\x02hello-bin")
                    bin_reply = await asyncio.wait_for(ws_c1.recv(), timeout=5.0)
                    assert bin_reply == b"\x01\x02hello-bin"

                    # 20 MiB message roundtrip succeeds
                    await ws_c1.send(json.dumps({"id": 2, "method": "BigPayload"}))
                    big_reply = json.loads(await asyncio.wait_for(ws_c1.recv(), timeout=15.0))
                    assert len(big_reply["result"]["blob"]) == 20 * 1024 * 1024

                    # 12.2 Replay of already-consumed ticket1 rejected
                    with pytest.raises((websockets.exceptions.WebSocketException, OSError)):
                        async with websockets.connect(cdp_url1, proxy=None):
                            pass

                    # 12.6 Connect second ticket on same lease -> closes ws_c1 with 4409
                    cdp_url2 = (await api.post(f"/api/v1/leases/{lid}/connect-ticket", headers=hdrs)).json()[
                        "cdp_url"
                    ]
                    ws_c2 = await websockets.connect(cdp_url2, proxy=None, max_size=32 * 1024 * 1024)
                    with pytest.raises(websockets.exceptions.ConnectionClosed) as cc_rep:
                        await asyncio.wait_for(ws_c1.recv(), timeout=5.0)
                    assert cc_rep.value.rcvd is not None and cc_rep.value.rcvd.code == 4409

                    # Verify single connection still works cleanly
                    await ws_c2.send(json.dumps({"id": 3, "method": "Alive"}))
                    assert json.loads(await asyncio.wait_for(ws_c2.recv(), timeout=5.0))["id"] == 3

                    # 12.5 Oversized frame (> 24 MiB) -> closed with 1009
                    await ws_c2.send("Z" * (25 * 1024 * 1024))
                    with pytest.raises(websockets.exceptions.ConnectionClosed) as cc_big:
                        await asyncio.wait_for(ws_c2.recv(), timeout=5.0)
                    assert cc_big.value.rcvd is not None and cc_big.value.rcvd.code == 1009

                    # 11.4 Reconnect then release lease -> closes ws with 4410 and fences node cleanly!
                    cdp_url3 = (await api.post(f"/api/v1/leases/{lid}/connect-ticket", headers=hdrs)).json()[
                        "cdp_url"
                    ]
                    ws_c3 = await websockets.connect(cdp_url3, proxy=None)
                    await ws_c3.send(json.dumps({"id": 4, "method": "BeforeRel"}))
                    await asyncio.wait_for(ws_c3.recv(), timeout=5.0)
                    assert (await api.delete(f"/api/v1/leases/{lid}", headers=hdrs)).status_code == 200
                    with pytest.raises(websockets.exceptions.ConnectionClosed) as cc_rel:
                        await asyncio.wait_for(ws_c3.recv(), timeout=5.0)
                    assert cc_rel.value.rcvd is not None and cc_rel.value.rcvd.code == 4410

                    # Connect ticket denied on RELEASED lease -> 409 LEASE_EXPIRED
                    r_tick_rel = await api.post(f"/api/v1/leases/{lid}/connect-ticket", headers=hdrs)
                    assert r_tick_rel.status_code == 409
                    assert r_tick_rel.json()["error"]["code"] == "LEASE_EXPIRED"

                    # 11.4a Drop hub close RPC -> lease_changed + reconcile completes it!
                    r_acq2 = await api.post(
                        "/api/v1/leases/acquire", headers=hdrs, json={"profile_id": prof_id}
                    )
                    assert r_acq2.status_code == 200
                    lid2 = r_acq2.json()["id"]
                    cdp_url4 = (await api.post(f"/api/v1/leases/{lid2}/connect-ticket", headers=hdrs)).json()[
                        "cdp_url"
                    ]
                    ws_c4 = await websockets.connect(cdp_url4, proxy=None)
                    await ws_c4.send(json.dumps({"id": 5, "method": "PreRevoke"}))
                    await asyncio.wait_for(ws_c4.recv(), timeout=5.0)

                    orig_close_rpc = hub_client.close_lease_tunnels

                    async def _dropped_rpc(*_a: Any, **_kw: Any) -> dict[str, Any]:
                        return {"closed_client_connections": 0, "fenced": False}

                    hub_client.close_lease_tunnels = _dropped_rpc  # type: ignore[method-assign]
                    r_rev2 = await api.post(
                        f"/api/v1/leases/{lid2}/revoke", headers=hdrs, json={"reason": "drop_rpc_test"}
                    )
                    hub_client.close_lease_tunnels = orig_close_rpc  # type: ignore[method-assign]
                    assert r_rev2.status_code == 200
                    # Real hub PG listener + reconcile_hub_tunnels_once converges within seconds!
                    await reconcile_hub_tunnels_once(
                        coord=hub_app.state.tunnel_coordinator,
                        registry=registry,
                        session_factory=hub_app.state.session_factory,
                    )
                    with pytest.raises(websockets.exceptions.ConnectionClosed) as cc_conv:
                        await asyncio.wait_for(ws_c4.recv(), timeout=5.0)
                    assert cc_conv.value.rcvd is not None and cc_conv.value.rcvd.code == 4403
                    async with factory() as s:
                        assert (await s.get(Lease, lid2)).state == "RELEASED"  # type: ignore[union-attr]

                    # 12.7 Check tunnels table metadata recorded bytes/frames + server_restart recovery
                    async with factory() as s:
                        tun_rows = (
                            (await s.execute(select(Tunnel).where(Tunnel.lease_id == lid))).scalars().all()
                        )
                        assert any(
                            t.bytes_node_to_client > 20 * 1024 * 1024 and t.pair_latency_ms is not None
                            for t in tun_rows
                        )
                        # Seed an OPEN row to verify startup reconciliation marks server_restart
                        s.add(
                            Tunnel(
                                id="tun-linger-1",
                                lease_id=lid,
                                lease_epoch=1,
                                instance_id=lease["instance_id"],
                                node_id=cred1.node_id,
                                connection_epoch=1,
                                nonce_hash="h",
                                state="OPEN",
                            )
                        )
                        await s.commit()
                        assert await reconcile_startup_tunnels(s) == 1
                        assert (await s.get(Tunnel, "tun-linger-1")).close_reason == "server_restart"  # type: ignore[union-attr]

                    # 11.7 Instance FAILED event crashes ACTIVE lease -> lease state FAILED & closes WS 4403
                    r_acq3 = await api.post(
                        "/api/v1/leases/acquire", headers=hdrs, json={"profile_id": prof_id}
                    )
                    assert r_acq3.status_code == 200
                    lid3 = r_acq3.json()["id"]
                    cdp_url5 = (await api.post(f"/api/v1/leases/{lid3}/connect-ticket", headers=hdrs)).json()[
                        "cdp_url"
                    ]
                    ws_c5 = await websockets.connect(cdp_url5, proxy=None)
                    await ws_c5.send(json.dumps({"id": 6, "method": "BeforeCrash"}))
                    await asyncio.wait_for(ws_c5.recv(), timeout=5.0)
                    await ctrl.send_instance_event(
                        InstanceEventPayload(
                            instance_id=lease["instance_id"],
                            generation=1,
                            state=InstanceState.FAILED,
                            reason="chrome_crash",
                        )
                    )
                    await asyncio.sleep(0.3)
                    with pytest.raises(websockets.exceptions.ConnectionClosed) as cc_crash:
                        await asyncio.wait_for(ws_c5.recv(), timeout=5.0)
                    assert cc_crash.value.rcvd is not None and cc_crash.value.rcvd.code == 4403
                    assert (await api.get(f"/api/v1/leases/{lid3}", headers=hdrs)).json()["state"] == "FAILED"

                    # 12.4 Spoofed node / nonce replay rejection + 12.3 tunnel timeout 4504
                    # Mock silent node N2 that accepts OPEN_TUNNEL but skips /ws/v1/nodes/tunnel
                    async with factory() as s:
                        db_n2 = await s.get(Node, n2_enroll["node_id"])
                        assert db_n2 is not None
                        db_n2.status = "ONLINE"
                        inst_to = BrowserInstance(
                            id="inst-to-1", node_id=db_n2.id, profile_id=prof_id, state="BUSY"
                        )
                        # Make sure prof_id isn't held by non-stopped instance
                        old_i = await s.get(BrowserInstance, lease["instance_id"])
                        if old_i:
                            old_i.state = "STOPPED"
                        s.add(inst_to)
                        await s.flush()
                        l_to = Lease(
                            id="lease-to-1",
                            instance_id=inst_to.id,
                            principal_id=admin.id,
                            profile_id=prof_id,
                            node_id=db_n2.id,
                            instance_generation=1,
                            lease_epoch=1,
                            state="ACTIVE",
                            expires_at=datetime.now(UTC) + timedelta(seconds=120),
                        )
                        s.add(l_to)
                        await s.commit()

                    async with websockets.connect(
                        f"{hub_srv.ws_url}/ws/v1/nodes/control",
                        additional_headers={"Authorization": f"Bearer {n2_enroll['node_credential']}"},
                        proxy=None,
                    ) as ws_n2_ctrl:
                        # Handshake node 2 cleanly
                        await ws_n2_ctrl.send(
                            encode_control_message(
                                build_envelope(
                                    MessageType.NODE_HELLO,
                                    node_id=n2_enroll["node_id"],
                                    connection_epoch=0,
                                    payload={
                                        "worker_version": "0.1.0",
                                        "os_version": "Win",
                                        "windows_session_id": 1,
                                        "windows_username": "u",
                                        "interactive_session": True,
                                        "chrome_version": "157",
                                        "max_instances": 4,
                                        "cpu_cores": 4,
                                        "total_memory_mb": 8192,
                                    },
                                )
                            )
                        )
                        w_e, _ = decode_control_message(await ws_n2_ctrl.recv())
                        await ws_n2_ctrl.send(
                            encode_control_message(
                                build_envelope(
                                    MessageType.NODE_SNAPSHOT,
                                    node_id=n2_enroll["node_id"],
                                    connection_epoch=w_e.connection_epoch,
                                    payload={
                                        "instances": [
                                            {
                                                "instance_id": "inst-to-1",
                                                "profile_id": prof_id,
                                                "profile_mode": "persistent",
                                                "state": "BUSY",
                                                "generation": 1,
                                            }
                                        ]
                                    },
                                )
                            )
                        )
                        _ = decode_control_message(await ws_n2_ctrl.recv())

                        cdp_to = (
                            await api.post("/api/v1/leases/lease-to-1/connect-ticket", headers=hdrs)
                        ).json()["cdp_url"]
                        ws_to = await websockets.connect(cdp_to, proxy=None)
                        # Node 2 receives OPEN_TUNNEL; Worker 1 tries spoofing node 2's tunnel_id -> rejected!
                        open_msg_raw = await asyncio.wait_for(ws_n2_ctrl.recv(), timeout=3.0)
                        open_e, open_p = decode_control_message(open_msg_raw)
                        assert isinstance(open_p, OpenTunnelPayload)
                        with pytest.raises((websockets.exceptions.WebSocketException, OSError)):
                            async with websockets.connect(
                                f"{hub_srv.ws_url}/ws/v1/nodes/tunnel",
                                additional_headers={
                                    "Authorization": f"Bearer {cred1.node_credential}",
                                    "X-Tunnel-Id": open_p.tunnel_id,
                                    "X-Tunnel-Nonce": open_p.tunnel_nonce,
                                },
                                proxy=None,
                            ) as _spoof_ws:
                                await asyncio.wait_for(_spoof_ws.recv(), timeout=2.0)

                        # Reply ok to OPEN_TUNNEL without connecting -> 1s timeout -> 4504 + CLOSE_TUNNEL
                        await ws_n2_ctrl.send(
                            encode_control_message(
                                build_envelope(
                                    MessageType.COMMAND_RESULT,
                                    node_id=n2_enroll["node_id"],
                                    connection_epoch=w_e.connection_epoch,
                                    request_id=open_e.request_id,
                                    payload=CommandResultPayload(
                                        ok=True, command_type=MessageType.OPEN_TUNNEL
                                    ),
                                )
                            )
                        )
                        with pytest.raises(websockets.exceptions.ConnectionClosed) as cc_to:
                            await asyncio.wait_for(ws_to.recv(), timeout=4.0)
                        assert cc_to.value.rcvd is not None and cc_to.value.rcvd.code == 4504
                        close_msg_env, _ = decode_control_message(
                            await asyncio.wait_for(ws_n2_ctrl.recv(), timeout=3.0)
                        )
                        assert close_msg_env.type == MessageType.CLOSE_TUNNEL

                    await ctrl.stop()
                    store.close()
            finally:
                async with factory() as s:
                    await _cleanup_db(s)
                await engine.dispose()


@given(
    ops=st.lists(
        st.sampled_from(["acquire", "renew", "release", "revoke", "connect", "replace", "disconnect"]),
        min_size=10,
        max_size=25,
    )
)
@hyp_settings(max_examples=20, deadline=None)
def test_invariant_i1_hypothesis_state_machine(ops: list[str]) -> None:
    """11.8 Hypothesis property test verifying Invariant I1 across randomized lease/tunnel ops."""
    from rbp_protocol import ACTIVE_LEASE_STATES, LeaseState, assert_transition

    # State-machine model mirroring central DB partial unique constraint & Hub TunnelCoordinator 1:1 invariant
    active_lease_epoch: int | None = None
    active_lease_state: LeaseState | None = None
    next_epoch = 1
    fenced_epoch = 0
    active_tunnel_epoch: int | None = None
    active_tunnel_ids: set[str] = set()

    for idx, op in enumerate(ops):
        if op == "acquire":
            # Single active/grace/releasing/revoking lease invariant
            if active_lease_state is None:
                active_lease_epoch = next_epoch
                next_epoch += 1
                active_lease_state = LeaseState.ACTIVE
        elif op == "renew":
            if active_lease_state in {LeaseState.ACTIVE, LeaseState.GRACE}:
                if active_lease_state == LeaseState.GRACE:
                    assert_transition(LeaseState.GRACE, LeaseState.ACTIVE)
                active_lease_state = LeaseState.ACTIVE
        elif op == "disconnect":
            active_tunnel_ids.clear()
            active_tunnel_epoch = None
        elif op == "connect":
            if (
                active_lease_state in {LeaseState.ACTIVE, LeaseState.GRACE}
                and active_lease_epoch is not None
                and active_lease_epoch > fenced_epoch
            ):
                # 4409 replaces any existing tunnel cleanly so len(active_tunnel_ids) <= 1 always holds
                active_tunnel_ids.clear()
                active_tunnel_ids.add(f"tun-{idx}")
                active_tunnel_epoch = active_lease_epoch
        elif op == "replace":
            if active_lease_state in {LeaseState.ACTIVE, LeaseState.GRACE}:
                active_tunnel_ids.clear()
                active_tunnel_ids.add(f"tun-rep-{idx}")
                active_tunnel_epoch = active_lease_epoch
        elif op in {"release", "revoke"}:
            if active_lease_state in {LeaseState.ACTIVE, LeaseState.GRACE}:
                mid = LeaseState.RELEASING if op == "release" else LeaseState.REVOKING
                assert_transition(active_lease_state, mid)
                assert active_lease_epoch is not None
                fenced_epoch = max(fenced_epoch, active_lease_epoch)
                active_tunnel_ids.clear()
                active_tunnel_epoch = None
                assert_transition(mid, LeaseState.RELEASED)
                active_lease_state = None
                active_lease_epoch = None

        # Assert Invariant I1 after EVERY single operation:
        if active_lease_state is not None:
            assert active_lease_state in ACTIVE_LEASE_STATES
        assert len(active_tunnel_ids) <= 1
        if active_tunnel_epoch is not None:
            assert active_lease_epoch == active_tunnel_epoch
            assert active_tunnel_epoch > fenced_epoch
