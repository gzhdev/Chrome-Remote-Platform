"""Integration tests for Groups 13 (Screenshots / MEDIA) & 14 (Admin API & OpenAPI)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.server
import json
import socket
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets
from rbp_control.api.app import create_api_app
from rbp_control.auth.service import ROLE_ALLOWED_SCOPES, create_api_key, create_principal
from rbp_control.captures.service import purge_expired_captures
from rbp_control.captures.storage import LocalCaptureStore
from rbp_control.config import CaptureSettings, ControlSettings
from rbp_control.db.models import (
    AcquisitionRequest,
    ApiKey,
    AuditEvent,
    BrowserInstance,
    BrowserProfile,
    CapacityReservation,
    Capture,
    ConnectTicket,
    Lease,
    Node,
    NodeCredential,
    NodeEnrollToken,
    Principal,
    Project,
    ProjectMember,
    Tunnel,
)
from rbp_control.db.session import create_engine_and_factory
from rbp_control.hub.app import create_hub_app
from rbp_control.hub.registry import NodeConnectionRegistry
from rbp_control.nodes.hub_client import HubClient
from rbp_control.openapi_export import build_openapi_spec
from rbp_protocol import (
    CommandResultPayload,
    ErrorCode,
    MessageType,
    PrincipalRole,
    PrincipalType,
)
from rbp_worker.config import WorkerSettings
from rbp_worker.control_client import ControlClient, enroll_with_control_plane
from rbp_worker.instance_manager import InstanceManager
from rbp_worker.store import WorkerStore
from rbp_worker.tunnel_manager import TunnelManager
from rbp_worker.win32_utils import kill_process_tree
from sqlalchemy.ext.asyncio import AsyncSession

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_CFT_EXE = (
    REPO_ROOT
    / "poc"
    / ".cft"
    / "chrome-win64-157.0.8103.78"
    / "chrome-win64"
    / "chrome.exe"
)


class _TallPageServer:
    """Serves a very tall (>20000px) interactive page to test screenshot non-interference & clipping."""

    def __init__(self) -> None:
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                html = (
                    "<html><head><title>TallShot</title></head>"
                    "<body style='margin:0'>"
                    "<input id='inp' value='focused' autofocus />"
                    "<div style='height:20000px;background:linear-gradient(#eef,#559)'>Tall</div>"
                    "</body></html>"
                )
                payload = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args: Any) -> None:
                return

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/tall"

    def __enter__(self) -> _TallPageServer:
        self._thread.start()
        return self

    def __exit__(self, *_args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class _RunningUvicorn:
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
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    async def __aenter__(self) -> _RunningUvicorn:
        import uvicorn

        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            ws_max_size=36 * 1024 * 1024,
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


async def _cleanup_db(session: AsyncSession) -> None:
    for model in (
        AuditEvent,
        Capture,
        Tunnel,
        ConnectTicket,
        AcquisitionRequest,
        Lease,
        CapacityReservation,
        BrowserInstance,
        BrowserProfile,
        NodeCredential,
        NodeEnrollToken,
        Node,
        ProjectMember,
        Project,
        ApiKey,
        Principal,
    ):
        await session.execute(model.__table__.delete())
    await session.commit()


@pytest.mark.asyncio
async def test_group13_real_cft_screenshots_parallel_non_interfering_and_security(
    tmp_path: Path,
) -> None:
    """Tests 13.1-13.6 end-to-end with real CfT, independent CDP capture, 20x parallel, & retention."""
    if not REAL_CFT_EXE.exists():
        pytest.skip(f"CfT binary missing at {REAL_CFT_EXE}")

    cap_dir = tmp_path / "captures"
    cfg = ControlSettings(
        capture=CaptureSettings(
            storage_dir=str(cap_dir),
            sync_wait_seconds=15,
            capture_timeout_seconds=10,
            max_upload_mb=10,
        )
    )
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(offline_after_seconds=35)
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)
    capture_store = LocalCaptureStore(cap_dir)

    store: WorkerStore | None = None
    ctrl: ControlClient | None = None

    with _TallPageServer() as site:
        async with _RunningUvicorn(hub_app) as hub_srv:
            hub_client = HubClient(hub_base_url=hub_srv.http_url, internal_token=cfg.internal.rpc_token)
            api_app = create_api_app(
                cfg,
                db_engine=engine,
                hub_client=hub_client,
                capture_store=capture_store,
                enable_leader_tasks=False,
            )
            async with _RunningUvicorn(api_app) as api_srv:
                cfg.service.public_base_url = api_srv.http_url
                try:
                    async with factory() as s:
                        await _cleanup_db(s)
                        admin = await create_principal(
                            s,
                            name="cap-adm",
                            principal_type=PrincipalType.USER,
                            role=PrincipalRole.PLATFORM_ADMIN,
                        )
                        owner = await create_principal(
                            s,
                            name="cap-owner",
                            principal_type=PrincipalType.USER,
                            role=PrincipalRole.OPERATOR,
                        )
                        outsider = await create_principal(
                            s,
                            name="cap-other",
                            principal_type=PrincipalType.USER,
                            role=PrincipalRole.OPERATOR,
                        )
                        _, tok_adm = await create_api_key(
                            s,
                            principal_id=admin.id,
                            pepper=cfg.auth.server_pepper,
                            scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
                        )
                        _, tok_owner = await create_api_key(
                            s,
                            principal_id=owner.id,
                            pepper=cfg.auth.server_pepper,
                            scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
                        )
                        _, tok_out = await create_api_key(
                            s,
                            principal_id=outsider.id,
                            pepper=cfg.auth.server_pepper,
                            scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
                        )
                        await s.commit()

                    async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
                        hadm = {"Authorization": f"Bearer {tok_adm}"}
                        hown = {"Authorization": f"Bearer {tok_owner}"}
                        hout = {"Authorization": f"Bearer {tok_out}"}

                        t_res = await api.post(
                            "/api/v1/nodes/enroll-tokens",
                            headers=hadm,
                            json={"display_name": "cap-node"},
                        )
                        w_settings = WorkerSettings(
                            data_dir=tmp_path / "worker",
                            chrome_path=REAL_CFT_EXE,
                            control_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/control",
                            tunnel_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/tunnel",
                            min_free_memory_mb=256,
                            cpu_soft_limit_percent=99.0,
                            heartbeat_interval_seconds=0.5,
                            allow_non_interactive=True,
                        )
                        w_settings.ensure_directories()
                        cred = await enroll_with_control_plane(
                            api_base_url=api_srv.http_url,
                            enroll_token=t_res.json()["enroll_token"],
                            node_name="cap-node",
                            credential_path=w_settings.credential_path,
                        )
                        store = WorkerStore(w_settings.db_path)
                        mgr = InstanceManager(
                            w_settings,
                            store,
                            resource_sampler=lambda: (10.0, 8192),
                            session_detector=lambda: (1, "devman", True),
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
                            credential=cred,
                            session_detector=lambda: (1, "devman", True),
                        )
                        ctrl.start()
                        await ctrl.wait_ready(timeout_seconds=8.0)

                        prof = (
                            await api.post("/api/v1/profiles", headers=hown, json={"name": "cap-p"})
                        ).json()
                        lease = (
                            await api.post(
                                "/api/v1/leases/acquire", headers=hown, json={"profile_id": prof["id"]}
                            )
                        ).json()
                        iid = lease["instance_id"]

                        # Navigate via Agent CDP tunnel to tall page & check state unchanged after shot
                        hub_url_cfg = hub_srv.http_url
                        orig_pub = cfg.service.public_base_url
                        cfg.service.public_base_url = hub_url_cfg
                        cdp_url = (
                            await api.post(f"/api/v1/leases/{lease['id']}/connect-ticket", headers=hown)
                        ).json()["cdp_url"]
                        cfg.service.public_base_url = orig_pub

                        ws_agent = await websockets.connect(cdp_url, proxy=None)
                        try:
                            await ws_agent.send(json.dumps({"id": 1, "method": "Target.getTargets"}))
                            t_reply = json.loads(await asyncio.wait_for(ws_agent.recv(), timeout=5.0))
                            page_id = next(
                                t["targetId"]
                                for t in t_reply["result"]["targetInfos"]
                                if t["type"] == "page"
                            )
                            await ws_agent.send(
                                json.dumps(
                                    {
                                        "id": 2,
                                        "method": "Target.attachToTarget",
                                        "params": {"targetId": page_id, "flatten": True},
                                    }
                                )
                            )
                            # Receive attachedToTarget event + attach result
                            sid = None
                            for _ in range(5):
                                m = json.loads(await asyncio.wait_for(ws_agent.recv(), timeout=5.0))
                                if m.get("id") == 2:
                                    sid = m["result"]["sessionId"]
                                    break
                            assert sid is not None
                            await ws_agent.send(
                                json.dumps(
                                    {
                                        "id": 3,
                                        "sessionId": sid,
                                        "method": "Page.navigate",
                                        "params": {"url": site.url},
                                    }
                                )
                            )
                            await asyncio.sleep(0.8)

                            # 13.1 Authorized GET /targets works; unauthorized gets 404
                            r_t_out = await api.get(f"/api/v1/instances/{iid}/targets", headers=hout)
                            assert r_t_out.status_code == 404
                            r_t_ok = await api.get(f"/api/v1/instances/{iid}/targets", headers=hown)
                            assert r_t_ok.status_code == 200
                            assert any(t["target_id"] == page_id for t in r_t_ok.json())

                            # 13.2 Outsider screenshot -> 404
                            assert (
                                await api.post(
                                    f"/api/v1/instances/{iid}/targets/{page_id}/screenshots",
                                    headers=hout,
                                    json={},
                                )
                            ).status_code == 404

                            # 13.3 Full-page tall screenshot (> 16384px -> truncated=True!)
                            r_shot = await api.post(
                                f"/api/v1/instances/{iid}/targets/{page_id}/screenshots",
                                headers=hown,
                                json={"full_page": True, "max_height_px": 16384},
                            )
                            assert r_shot.status_code == 200
                            cap = r_shot.json()
                            assert cap["state"] == "COMPLETED"
                            assert cap["truncated"] is True
                            assert cap["height"] == 16384
                            assert cap["sha256"]

                            # Verify object_key is random and does not contain "TallShot" or URL
                            async with factory() as s:
                                db_cap = await s.get(Capture, cap["id"])
                                assert db_cap is not None and db_cap.object_key is not None
                                assert "TallShot" not in db_cap.object_key
                                assert "tall" not in db_cap.object_key

                            # Verify Agent session focus & URL completely undisturbed after screenshot!
                            await ws_agent.send(
                                json.dumps(
                                    {
                                        "id": 4,
                                        "sessionId": sid,
                                        "method": "Runtime.evaluate",
                                        "params": {
                                            "expression": "document.activeElement.id + '|' + location.href"
                                        },
                                    }
                                )
                            )
                            for _ in range(10):
                                ev_m = json.loads(await asyncio.wait_for(ws_agent.recv(), timeout=5.0))
                                if ev_m.get("id") == 4:
                                    assert ev_m["result"]["result"]["value"] == f"inp|{site.url}"
                                    break

                            # 13.5 Authorized download + SHA256 + audit, outsider gets 404
                            assert (
                                await api.get(f"/api/v1/captures/{cap['id']}/content", headers=hout)
                            ).status_code == 404
                            r_dl = await api.get(
                                f"/api/v1/captures/{cap['id']}/content", headers=hown
                            )
                            assert r_dl.status_code == 200
                            assert r_dl.content.startswith(b"\x89PNG\r\n\x1a\n")
                            assert hashlib.sha256(r_dl.content).hexdigest() == cap["sha256"]

                            # 13.6 20 parallel full-page screenshots while heartbeats keep node ONLINE
                            par_res = await asyncio.gather(
                                *[
                                    api.post(
                                        f"/api/v1/instances/{iid}/targets/{page_id}/screenshots",
                                        headers=hown,
                                        json={"full_page": False},
                                    )
                                    for _ in range(20)
                                ]
                            )
                            assert all(
                                r.status_code == 200 and r.json()["state"] == "COMPLETED"
                                for r in par_res
                            )
                            node_st = (await api.get(f"/api/v1/nodes/{cred.node_id}", headers=hadm)).json()
                            assert node_st["status"] == "ONLINE"
                        finally:
                            await ws_agent.close()

                        # 13.4 Direct upload security: token replay -> 401, sha mismatch -> 422, >max -> 413
                        async with factory() as s:
                            from rbp_control.auth.keys import generate_opaque_token

                            tok_bad, th_bad = generate_opaque_token(cfg.auth.server_pepper)
                            tok_ov, th_ov = generate_opaque_token(cfg.auth.server_pepper)
                            now_dt = datetime.now(UTC)
                            s.add_all(
                                [
                                    Capture(
                                        id="cap-bad-sha",
                                        instance_id=iid,
                                        target_id="t1",
                                        requester_id=owner.id,
                                        upload_token_hash=th_bad,
                                        upload_token_expires_at=now_dt + timedelta(seconds=120),
                                        expires_at=now_dt + timedelta(days=7),
                                    ),
                                    Capture(
                                        id="cap-oversize",
                                        instance_id=iid,
                                        target_id="t1",
                                        requester_id=owner.id,
                                        upload_token_hash=th_ov,
                                        upload_token_expires_at=now_dt + timedelta(seconds=120),
                                        expires_at=now_dt + timedelta(days=7),
                                    ),
                                ]
                            )
                            await s.commit()

                        r_sha_bad = await api.put(
                            "/api/v1/internal/captures/cap-bad-sha/upload",
                            content=b"png-data",
                            headers={"X-Upload-Token": tok_bad, "X-Capture-Sha256": "0" * 64},
                        )
                        assert r_sha_bad.status_code == 422
                        # Token consumed -> replay gets 401!
                        r_replay = await api.put(
                            "/api/v1/internal/captures/cap-bad-sha/upload",
                            content=b"png-data",
                            headers={"X-Upload-Token": tok_bad},
                        )
                        assert r_replay.status_code == 401
                        # Oversize (> 10 MiB) -> 413
                        r_big = await api.put(
                            "/api/v1/internal/captures/cap-oversize/upload",
                            content=b"X" * (11 * 1024 * 1024),
                            headers={"X-Upload-Token": tok_ov},
                        )
                        assert r_big.status_code == 413

                        # 13.5 7-day expiration purge & manual delete
                        r_del_cap = await api.delete(f"/api/v1/captures/{cap['id']}", headers=hown)
                        assert r_del_cap.status_code == 200
                        r_gone = await api.get(f"/api/v1/captures/{cap['id']}/content", headers=hown)
                        assert r_gone.status_code == 404

                        par_id = par_res[0].json()["id"]
                        async with factory() as s:
                            purged = await purge_expired_captures(
                                s, capture_store=capture_store, now=datetime.now(UTC) + timedelta(days=8)
                            )
                            assert purged >= 1
                        assert (await api.get(f"/api/v1/captures/{par_id}", headers=hown)).status_code == 404

                        # Release lease cleanly
                        r_rel = await api.delete(f"/api/v1/leases/{lease['id']}", headers=hown)
                        assert r_rel.status_code == 200
                        await mgr.stop_instance(iid, reason="cap_done")
                finally:
                    if ctrl is not None:
                        await ctrl.stop()
                    if store is not None:
                        for row in store.list_instances(active_only=True):
                            if row.pid is not None:
                                kill_process_tree(row.pid)
                        store.close()
                    async with factory() as s:
                        await _cleanup_db(s)
                    await engine.dispose()


@pytest.mark.asyncio
async def test_group14_admin_api_and_openapi_export() -> None:
    """Tests 14.1-14.5: instance LEASE_CONFLICT guard, admin queue cancel, & OpenAPI schema check."""
    from rbp_protocol import CommandResultPayload

    class _AdminMockHub(HubClient):
        def __init__(self) -> None:
            super().__init__(hub_base_url="http://mock-hub", internal_token="t")

        async def send_command(
            self,
            node_id: str,
            *,
            command_type: MessageType,
            payload: Any,
            request_id: str,
            deadline_seconds: float = 15.0,
        ) -> CommandResultPayload:
            return CommandResultPayload(ok=True, command_type=command_type, data={})

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    app = create_api_app(cfg, db_engine=engine, hub_client=_AdminMockHub(), enable_leader_tasks=False)

    try:
        async with factory() as s:
            await _cleanup_db(s)
            admin = await create_principal(
                s, name="adm14", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=admin.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            node = Node(id="node-adm-1", name="node-adm-1", status="ONLINE", tags=["win10"])
            prof = BrowserProfile(id="prof-adm-1", name="p-adm", owner_id=admin.id, mode="persistent")
            inst = BrowserInstance(
                id="inst-adm-1", node_id=node.id, profile_id=prof.id, state="BUSY"
            )
            s.add_all([node, prof])
            await s.flush()
            s.add(inst)
            await s.flush()
            now = datetime.now(UTC)
            lease = Lease(
                id="lease-adm-1",
                instance_id=inst.id,
                principal_id=admin.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state="ACTIVE",
                expires_at=now + timedelta(seconds=120),
            )
            acq = AcquisitionRequest(
                id="acq-adm-1",
                principal_id=admin.id,
                profile_id=prof.id,
                request_json={"profile_id": prof.id},
                state="WAITING",
                deadline_at=now + timedelta(seconds=120),
            )
            s.add_all([lease, acq])
            await s.commit()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as api:
            hadm = {"Authorization": f"Bearer {tok_adm}"}

            # 14.1 Node list & detail fields parity
            n_list = (await api.get("/api/v1/nodes", headers=hadm)).json()
            n_det = (await api.get("/api/v1/nodes/node-adm-1", headers=hadm)).json()
            assert n_list[0] == n_det

            # 14.2 Instance list & DELETE protected by 409 LEASE_CONFLICT
            insts_page = (await api.get("/api/v1/instances?node_id=node-adm-1", headers=hadm)).json()
            insts = insts_page["items"]
            assert len(insts) == 1 and insts[0]["active_lease_id"] == "lease-adm-1"
            r_del_guard = await api.delete("/api/v1/instances/inst-adm-1", headers=hadm)
            assert r_del_guard.status_code == 409
            assert r_del_guard.json()["error"]["code"] == ErrorCode.LEASE_CONFLICT.value
            r_rst_guard = await api.post("/api/v1/instances/inst-adm-1/restart", headers=hadm)
            assert r_rst_guard.status_code == 409

            # 14.3 Leases filter & acquisition queue list + cancel
            leases = (
                await api.get("/api/v1/leases?node_id=node-adm-1&state=ACTIVE", headers=hadm)
            ).json()["items"]
            assert [le["id"] for le in leases] == ["lease-adm-1"]
            acqs = (await api.get("/api/v1/acquisition-requests?state=WAITING", headers=hadm)).json()[
                "items"
            ]
            assert [a["id"] for a in acqs] == ["acq-adm-1"]
            r_c_acq = await api.post("/api/v1/acquisition-requests/acq-adm-1/cancel", headers=hadm)
            assert r_c_acq.status_code == 200
            assert r_c_acq.json()["state"] == "CANCELLED"

            # Force-fence lease, then DELETE instance succeeds
            assert (
                await api.post(
                    "/api/v1/leases/lease-adm-1/force-fence",
                    headers=hadm,
                    json={"reason": "admin_cleanup"},
                )
            ).status_code == 200
            assert (await api.delete("/api/v1/instances/inst-adm-1", headers=hadm)).status_code == 200

        # 14.5 Committed docs/openapi.json matches live OpenAPI output
        openapi_path = REPO_ROOT / "docs" / "openapi.json"
        if openapi_path.exists():
            committed = json.loads(openapi_path.read_text(encoding="utf-8"))
            assert committed == build_openapi_spec()
    finally:
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()
