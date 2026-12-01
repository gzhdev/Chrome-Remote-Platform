"""Playwright E2E tests for Admin Console SPA (Tasks 15.1-15.6)."""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import socket
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from playwright.async_api import async_playwright
from rbp_control.api.app import create_api_app
from rbp_control.auth.service import ROLE_ALLOWED_SCOPES, create_api_key, create_principal
from rbp_control.config import ControlSettings
from rbp_control.db.models import (
    AcquisitionRequest,
    ApiKey,
    AuditEvent,
    BrowserInstance,
    BrowserProfile,
    CapacityReservation,
    Capture,
    ConnectTicket,
    ConsoleSession,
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
from rbp_protocol import PrincipalRole, PrincipalType
from rbp_worker.config import WorkerSettings
from rbp_worker.control_client import ControlClient, enroll_with_control_plane
from rbp_worker.instance_manager import InstanceManager
from rbp_worker.store import WorkerStore
from rbp_worker.tunnel_manager import TunnelManager
from rbp_worker.win32_utils import kill_process_tree
from sqlalchemy.ext.asyncio import AsyncSession

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_CFT_EXE = (
    REPO_ROOT / "poc" / ".cft" / "chrome-win64-157.0.8103.78" / "chrome-win64" / "chrome.exe"
)
CONSOLE_DIST = REPO_ROOT / "web" / "admin-console" / "dist"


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


class _LocalTestHttpServer:
    def __init__(self) -> None:
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                payload = (
                    b"<html><head><title>Console E2E Page</title></head>"
                    b"<body><h1>Hello</h1></body></html>"
                )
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
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> _LocalTestHttpServer:
        self._thread.start()
        return self

    def __exit__(self, *_args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


async def _cleanup_db(session: AsyncSession) -> None:
    for model in (
        AuditEvent,
        ConsoleSession,
        Capture,
        Tunnel,
        ConnectTicket,
        Lease,
        AcquisitionRequest,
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


def _attach_console_static(app: FastAPI) -> None:
    assets_dir = CONSOLE_DIST / "assets"
    if assets_dir.exists():
        app.mount("/console/assets", StaticFiles(directory=str(assets_dir)), name="console-assets")

    @app.get("/console")
    @app.get("/console/{full_path:path}")
    async def serve_spa(full_path: str = "") -> FileResponse:
        target = CONSOLE_DIST / full_path
        if full_path and target.is_file():
            return FileResponse(target)
        return FileResponse(CONSOLE_DIST / "index.html")


@pytest.mark.asyncio
async def test_admin_console_playwright_e2e_workflows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not REAL_CFT_EXE.exists():
        pytest.skip(f"CfT binary missing at {REAL_CFT_EXE}")
    if not (CONSOLE_DIST / "index.html").exists():
        pytest.fail(f"Built SPA missing at {CONSOLE_DIST}; run pnpm --dir web/admin-console build")
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)

    cfg = ControlSettings()
    cfg.capture.storage_dir = str(tmp_path / "captures")
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(offline_after_seconds=35)
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)
    store: WorkerStore | None = None
    ctrl: ControlClient | None = None

    with _LocalTestHttpServer():
        async with _RunningUvicorn(hub_app) as hub_srv:
            hub_client = HubClient(hub_base_url=hub_srv.http_url, internal_token=cfg.internal.rpc_token)
            api_app = create_api_app(cfg, db_engine=engine, hub_client=hub_client, enable_leader_tasks=False)
            _attach_console_static(api_app)

            async with _RunningUvicorn(api_app) as api_srv:
                cfg.service.public_base_url = api_srv.http_url
                try:
                    async with factory() as s:
                        await _cleanup_db(s)
                        admin = await create_principal(
                            s,
                            name="spa-admin",
                            principal_type=PrincipalType.USER,
                            role=PrincipalRole.PLATFORM_ADMIN,
                        )
                        _, tok_adm = await create_api_key(
                            s,
                            principal_id=admin.id,
                            pepper=cfg.auth.server_pepper,
                            scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
                        )
                        op = await create_principal(
                            s,
                            name="spa-op",
                            principal_type=PrincipalType.USER,
                            role=PrincipalRole.OPERATOR,
                        )
                        _, tok_op = await create_api_key(
                            s,
                            principal_id=op.id,
                            pepper=cfg.auth.server_pepper,
                            scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
                        )
                        await s.commit()

                    async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
                        hadm = {"Authorization": f"Bearer {tok_adm}"}
                        tok_res = await api.post(
                            "/api/v1/nodes/enroll-tokens",
                            headers=hadm,
                            json={"display_name": "spa-win-1"},
                        )
                        w_settings = WorkerSettings(
                            data_dir=tmp_path / "worker",
                            chrome_path=REAL_CFT_EXE,
                            control_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/control",
                            tunnel_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/tunnel",
                            min_free_memory_mb=256,
                            cpu_soft_limit_percent=99.0,
                            heartbeat_interval_seconds=10.0,
                            allow_non_interactive=True,
                        )
                        w_settings.ensure_directories()
                        cred = await enroll_with_control_plane(
                            api_base_url=api_srv.http_url,
                            enroll_token=tok_res.json()["enroll_token"],
                            node_name="spa-win-1",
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

                        hop = {"Authorization": f"Bearer {tok_op}"}
                        prof = (
                            await api.post("/api/v1/profiles", headers=hop, json={"name": "spa-prof"})
                        ).json()
                        lease_resp = await api.post(
                            "/api/v1/leases/acquire",
                            headers=hop,
                            json={"profile_id": prof["id"]},
                        )
                        assert lease_resp.status_code in (200, 201), lease_resp.text
                        lease = lease_resp.json()

                        async with async_playwright() as p:
                            browser = await p.chromium.launch(
                                executable_path=str(REAL_CFT_EXE), headless=True
                            )
                            try:
                                page = await browser.new_page()

                                # 1) Operator logs in -> no admin menu visible, sees own lease
                                await page.goto(f"{api_srv.http_url}/console/login")
                                await page.get_by_test_id("login-api-key").fill(tok_op)
                                await page.get_by_test_id("login-submit").click()
                                await page.get_by_test_id("session-role").wait_for()
                                assert await page.get_by_test_id("session-role").inner_text() == "operator"
                                assert await page.get_by_test_id("nav-nodes").count() == 0
                                assert await page.get_by_test_id("nav-iam").count() == 0
                                await page.get_by_text(lease["id"]).wait_for()

                                # Logout -> login as Platform Admin
                                await page.get_by_test_id("logout-btn").click()
                                await page.get_by_test_id("login-api-key").fill(tok_adm)
                                await page.get_by_test_id("login-submit").click()
                                await page.get_by_test_id("nav-nodes").wait_for()

                                # 2) 10s auto-refresh observes API tag/drain change without clicking Refresh!
                                node_id = cred.node_id
                                await page.get_by_test_id(f"node-draining-{node_id}").wait_for()
                                assert (
                                    await page.get_by_test_id(f"node-draining-{node_id}").inner_text()
                                    == "ACTIVE"
                                )
                                await api.post(f"/api/v1/nodes/{node_id}/drain", headers=hadm)
                                js_check = (
                                    f"() => document.querySelector"
                                    f"('[data-testid=\"node-draining-{node_id}\"]')"
                                    "?.textContent?.includes('DRAINING')"
                                )
                                await page.wait_for_function(js_check, timeout=12500)
                                # Also test Drain dialog (disabled until reason + confirm) and Resume via UI
                                await page.get_by_test_id(f"resume-node-{node_id}").click()
                                await page.get_by_test_id(f"drain-node-{node_id}").wait_for()
                                await page.get_by_test_id(f"drain-node-{node_id}").click()
                                drain_confirm = page.get_by_test_id("confirm-drain-btn")
                                assert await drain_confirm.is_disabled()
                                await page.get_by_test_id("drain-reason-input").fill("spa e2e drain")
                                await page.get_by_test_id("drain-confirm-checkbox").click()
                                assert not await drain_confirm.is_disabled()
                                await drain_confirm.click()
                                await page.get_by_test_id(f"resume-node-{node_id}").wait_for()
                                await page.get_by_test_id(f"resume-node-{node_id}").click()
                                await page.get_by_test_id(f"drain-node-{node_id}").wait_for()

                                # 3) Instances detail + Targets + Screenshot
                                await page.get_by_test_id("nav-instances").click()
                                await page.get_by_text(lease["instance_id"]).first.click()
                                await page.get_by_role("button", name="Viewport Shot").first.click()
                                await page.get_by_role("button", name="View PNG").first.wait_for(
                                    timeout=15000
                                )

                                # 4) Leases Revoke dialog disabled until non-empty reason + confirm
                                await page.get_by_test_id("nav-leases").click()
                                await page.get_by_test_id(f"revoke-lease-{lease['id']}").click()
                                confirm_btn = page.get_by_test_id("confirm-revoke-btn")
                                assert await confirm_btn.is_disabled()
                                await page.get_by_test_id("revoke-reason-input").fill("spa e2e revoke")
                                await page.get_by_test_id("revoke-confirm-checkbox").click()
                                assert not await confirm_btn.is_disabled()
                                await confirm_btn.click()
                                await page.get_by_text("spa e2e revoke").wait_for()

                                # 5) Audit Events & IAM one-time API key modal
                                await page.get_by_test_id("nav-iam").click()
                                await page.get_by_test_id("issue-api-key-btn").wait_for()
                                await page.get_by_test_id("nav-audit").click()
                                await page.get_by_text("lease.revoke").first.wait_for()
                            finally:
                                await browser.close()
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
