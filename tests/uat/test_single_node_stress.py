"""Single-node progressive 1 -> 2 -> 4 Chrome load benchmark (Task 19.3)."""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import socket
import statistics
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psutil
import pytest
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
    IdempotencyRecord,
    Lease,
    Node,
    NodeCredential,
    NodeEnrollToken,
    Principal,
    ProfileAcl,
    Project,
    ProjectMember,
    Tunnel,
)
from rbp_control.db.session import create_engine_and_factory
from rbp_control.hub.app import create_hub_app
from rbp_control.hub.registry import NodeConnectionRegistry
from rbp_control.nodes.hub_client import HubClient
from rbp_protocol import PrincipalRole, PrincipalType
from rbp_sdk import RbpAsyncClient
from rbp_worker.config import WorkerSettings
from rbp_worker.control_client import ControlClient, enroll_with_control_plane
from rbp_worker.instance_manager import InstanceManager
from rbp_worker.store import WorkerStore
from rbp_worker.tunnel_manager import TunnelManager
from rbp_worker.win32_utils import kill_process_tree
from sqlalchemy.ext.asyncio import AsyncSession

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_CFT_EXE = REPO_ROOT / "poc" / ".cft" / "chrome-win64-157.0.8103.78" / "chrome-win64" / "chrome.exe"
REPORT_PATH = REPO_ROOT / "docs" / "reports" / "single-node-stress-report.md"


class _ComplexPageServer:
    def __init__(self) -> None:
        svg = (
            "<svg xmlns='http://www.w3.org/2000/svg' width='600' height='300'>"
            "<rect width='600' height='300' fill='#2b6cb0'/>"
            "<text x='40' y='150' fill='#fff' font-size='32'>RBP Stress Graphic</text></svg>"
        )
        grid = "".join(f"<div class='cell'>Row {i}</div>" for i in range(250))
        html = (
            "<html><head><title>RBP Stress Page</title><style>"
            ".grid{display:grid;grid-template-columns:repeat(5,1fr);gap:6px}"
            ".cell{padding:8px;background:#edf2f7;border:1px solid #cbd5e0}"
            "</style></head><body>"
            "<h1>Complex Load Page</h1>"
            "<form><input id='user' value='demo'/><input id='pass' type='password' value='p'/></form>"
            f"{svg}<div class='grid'>{grid}</div></body></html>"
        ).encode()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)

            def log_message(self, *_args: Any) -> None:
                return

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> _ComplexPageServer:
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

    async def __aenter__(self) -> _RunningUvicorn:
        import uvicorn

        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, ws_max_size=36 * 1024 * 1024, log_level="warning"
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
        IdempotencyRecord,
        ConsoleSession,
        Capture,
        Tunnel,
        ConnectTicket,
        Lease,
        AcquisitionRequest,
        CapacityReservation,
        BrowserInstance,
        ProfileAcl,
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
async def test_single_node_progressive_1_2_4_chrome_stress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not REAL_CFT_EXE.exists():
        pytest.skip(f"CfT binary missing at {REAL_CFT_EXE}")
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)

    cfg = ControlSettings()
    cfg.capture.storage_dir = str(tmp_path / "captures")
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(offline_after_seconds=35)
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)
    store: WorkerStore | None = None
    ctrl: ControlClient | None = None
    stage_metrics: list[dict[str, Any]] = []

    with _ComplexPageServer() as site:
        async with _RunningUvicorn(hub_app) as hub_srv:
            hub_client = HubClient(hub_base_url=hub_srv.http_url, internal_token=cfg.internal.rpc_token)
            api_app = create_api_app(cfg, db_engine=engine, hub_client=hub_client, enable_leader_tasks=False)

            async with _RunningUvicorn(api_app) as api_srv:
                try:
                    async with factory() as s:
                        await _cleanup_db(s)
                        admin = await create_principal(
                            s,
                            name="stress-adm",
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

                    hadm = {"Authorization": f"Bearer {tok_adm}"}
                    async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
                        tok_res = await api.post(
                            "/api/v1/nodes/enroll-tokens",
                            headers=hadm,
                            json={"display_name": "stress-win"},
                        )
                        w_settings = WorkerSettings(
                            data_dir=tmp_path / "worker",
                            chrome_path=REAL_CFT_EXE,
                            control_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/control",
                            tunnel_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/tunnel",
                            max_instances=4,
                            min_free_memory_mb=256,
                            cpu_soft_limit_percent=100.0,
                            heartbeat_interval_seconds=2.0,
                            allow_non_interactive=True,
                        )
                        w_settings.ensure_directories()
                        cred = await enroll_with_control_plane(
                            api_base_url=api_srv.http_url,
                            enroll_token=tok_res.json()["enroll_token"],
                            node_name="stress-win",
                            credential_path=w_settings.credential_path,
                        )
                        pol_r = await api.patch(
                            f"/api/v1/nodes/{cred.node_id}/policy",
                            headers=hadm,
                            json={
                                "policy_max_instances": 4,
                                "cpu_soft_limit_percent": 100.0,
                                "min_free_memory_mb": 256,
                            },
                        )
                        assert pol_r.status_code == 200

                    psutil.cpu_percent(interval=None)
                    store = WorkerStore(w_settings.db_path)
                    mgr = InstanceManager(
                        w_settings,
                        store,
                        resource_sampler=lambda: (
                            min(95.0, psutil.cpu_percent(interval=None)),
                            int(psutil.virtual_memory().available // (1024 * 1024)),
                        ),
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

                    async with RbpAsyncClient(base_url=api_srv.http_url, api_key=tok_adm) as rbp:
                        async with async_playwright() as pw:
                            for concurrency in (1, 2, 4):
                                acq_latencies: list[float] = []
                                shot_latencies: list[float] = []

                                async def _run_one(
                                    idx: int,
                                    acq_list: list[float] = acq_latencies,
                                    shot_list: list[float] = shot_latencies,
                                ) -> None:
                                    cfg.service.public_base_url = hub_srv.http_url
                                    t0 = time.monotonic()
                                    async with await rbp.acquire() as sess:
                                        acq_list.append(time.monotonic() - t0)
                                        cdp_url = await sess.cdp_url()
                                        br = await pw.chromium.connect_over_cdp(cdp_url)
                                        try:
                                            ctx = br.contexts[0] if br.contexts else await br.new_context()
                                            p1 = await ctx.new_page()
                                            p2 = await ctx.new_page()
                                            await p1.goto(site.base_url)
                                            await p2.goto(site.base_url)
                                            await p1.fill("#user", f"agent-{idx}")
                                            s0 = time.monotonic()
                                            png = await p1.screenshot(
                                                type="png",
                                                animations="disabled",
                                                timeout=45000,
                                            )
                                            shot_list.append(time.monotonic() - s0)
                                            assert png.startswith(b"\x89PNG\r\n\x1a\n")
                                            await p1.close()
                                            await p2.close()
                                        finally:
                                            await br.close()

                                await asyncio.gather(*[_run_one(i) for i in range(concurrency)])
                                vm = psutil.virtual_memory()
                                stage_metrics.append(
                                    {
                                        "concurrency": concurrency,
                                        "acquire_avg_s": round(statistics.mean(acq_latencies), 3),
                                        "acquire_max_s": round(max(acq_latencies), 3),
                                        "shot_avg_s": round(statistics.mean(shot_latencies), 3),
                                        "host_cpu_pct": round(psutil.cpu_percent(interval=0.2), 1),
                                        "host_ram_used_pct": round(vm.percent, 1),
                                        "host_ram_avail_mb": int(vm.available // (1024 * 1024)),
                                    }
                                )

                    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
                    lines = [
                        "# RBP V1 Single-Node Progressive Load Report (1 / 2 / 4 Chrome, Task 19.3)",
                        "",
                        f"Generated at: `{datetime.now(UTC).isoformat()}`",
                        f"Binary: `{REAL_CFT_EXE.name}` (CfT 157.0.8103.78)",
                        "",
                        (
                            "| Concurrency | Avg Acquire (s) | Max Acquire (s) | Avg Screenshot (s) "
                            "| Host CPU (%) | Host RAM Used (%) | Host RAM Avail (MB) |"
                        ),
                        "|---:|---:|---:|---:|---:|---:|---:|",
                    ]
                    for m in stage_metrics:
                        lines.append(
                            f"| {m['concurrency']} | {m['acquire_avg_s']} | {m['acquire_max_s']} | "
                            f"{m['shot_avg_s']} | {m['host_cpu_pct']} | {m['host_ram_used_pct']} | "
                            f"{m['host_ram_avail_mb']} |"
                        )
                    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    assert len(stage_metrics) == 3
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
