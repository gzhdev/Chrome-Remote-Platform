"""End-to-end compatibility tests with real Playwright CDP and Browser Use 1.0.6."""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import os
import socket
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from browser_use import Agent, Browser
from playwright.async_api import async_playwright
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from rbp_control.api.app import create_api_app
from rbp_control.auth.service import ROLE_ALLOWED_SCOPES, create_api_key, create_principal
from rbp_control.config import ControlSettings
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
    REPO_ROOT
    / "poc"
    / ".cft"
    / "chrome-win64-157.0.8103.78"
    / "chrome-win64"
    / "chrome.exe"
)


class _LocalTestHttpServer:
    """Tiny local HTTP server serving deterministic test HTML for click & multi-tab tests."""

    def __init__(self) -> None:
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                body = (
                    "<html><head><title>RBP Compat Page</title></head>"
                    "<body><h1 id='title'>RBP Compat Ready</h1>"
                    "<button id='btn' onclick=\"document.getElementById('out').innerText='CLICKED'\">"
                    "Click Me</button><div id='out'>INITIAL</div>"
                    "<a id='tab2' href='/page2' target='_blank'>Open Tab 2</a>"
                    "</body></html>"
                )
                if self.path == "/page2":
                    body = (
                        "<html><head><title>Second Tab</title></head>"
                        "<body><p id='p2'>TAB TWO</p></body></html>"
                    )
                payload = body.encode("utf-8")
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


@pytest.mark.asyncio
async def test_browser_use_and_playwright_cdp_e2e_over_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests 12.9 (Browser Use 1.0.6) & 12.10 (Playwright connect_over_cdp) with real CfT."""
    if not REAL_CFT_EXE.exists():
        if os.environ.get("RBP_REQUIRE_REAL_BROWSER") == "1":
            pytest.fail(f"RBP_REQUIRE_REAL_BROWSER=1 but CfT binary missing at {REAL_CFT_EXE}")
        pytest.skip(f"CfT binary missing at {REAL_CFT_EXE}")
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(offline_after_seconds=35)
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)

    store: WorkerStore | None = None
    ctrl: ControlClient | None = None

    with _LocalTestHttpServer() as site:
        async with _RunningUvicorn(hub_app) as hub_srv:
            cfg.service.public_base_url = hub_srv.http_url
            hub_client = HubClient(hub_base_url=hub_srv.http_url, internal_token=cfg.internal.rpc_token)
            api_app = create_api_app(cfg, db_engine=engine, hub_client=hub_client, enable_leader_tasks=False)

            async with _RunningUvicorn(api_app) as api_srv:
                try:
                    async with factory() as s:
                        await _cleanup_db(s)
                        admin = await create_principal(
                            s,
                            name="compat-adm",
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
                        tok_res = await api.post(
                            "/api/v1/nodes/enroll-tokens",
                            headers=hdrs,
                            json={"display_name": "compat-win"},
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
                            node_name="compat-win",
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

                        # Create persistent profile so we also verify instance returns READY after release
                        prof_id = (
                            await api.post("/api/v1/profiles", headers=hdrs, json={"name": "compat-prof"})
                        ).json()["id"]
                        lease = (
                            await api.post(
                                "/api/v1/leases/acquire", headers=hdrs, json={"profile_id": prof_id}
                            )
                        ).json()
                        lid = lease["id"]

                        # 12.10 Playwright Python connect_over_cdp(cdp_url) compatibility
                        pw_cdp_url = (
                            await api.post(f"/api/v1/leases/{lid}/connect-ticket", headers=hdrs)
                        ).json()["cdp_url"]

                        async with async_playwright() as p:
                            browser = await p.chromium.connect_over_cdp(pw_cdp_url)
                            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                            page = await ctx.new_page()
                            await page.goto(site.base_url)
                            assert await page.locator("#title").inner_text() == "RBP Compat Ready"
                            await page.click("#btn")
                            assert await page.locator("#out").inner_text() == "CLICKED"
                            shot = await page.screenshot(type="png")
                            assert shot.startswith(b"\x89PNG\r\n\x1a\n")
                            await page.close()
                            await browser.close()

                        # Disconnecting Playwright leaves Chrome alive; release returns READY
                        assert (await api.delete(f"/api/v1/leases/{lid}", headers=hdrs)).status_code == 200
                        row_after_pw = store.get_instance(lease["instance_id"])
                        assert row_after_pw is not None and row_after_pw.state == "READY"

                        # 12.9 Re-acquire same Chrome instance and run real Browser Use 1.0.6 Agent
                        lease2 = (
                            await api.post(
                                "/api/v1/leases/acquire", headers=hdrs, json={"profile_id": prof_id}
                            )
                        ).json()
                        assert lease2["instance_id"] == lease["instance_id"]
                        bu_cdp_url = (
                            await api.post(f"/api/v1/leases/{lease2['id']}/connect-ticket", headers=hdrs)
                        ).json()["cdp_url"]

                        shot_file = (tmp_path / "bu_shot.png").as_posix()
                        page1_url = site.base_url
                        page2_url = f"{site.base_url}/page2"
                        cell_code = f"""
import base64
from pathlib import Path

new_tab({page1_url!r})
wait_for_load()
activate_tab(current_tab())
wait(0.2)
before = js("document.getElementById('out').innerText")
rect = js(
    "(()=>{{const r=document.getElementById('btn').getBoundingClientRect();"
    "return [r.left+r.width/2,r.top+r.height/2];}})()"
)
click_at_xy(rect[0], rect[1])
wait(0.2)
after = js("document.getElementById('out').innerText")
shot_b64 = cdp("Page.captureScreenshot", format="png")["data"]
Path({shot_file!r}).write_bytes(base64.b64decode(shot_b64))
new_tab({page2_url!r})
wait_for_load()
p2_text = js("document.getElementById('p2').innerText")
print("COMPAT_RESULT:" + repr({{"before": before, "after": after, "p2": p2_text, "tabs": len(list_tabs())}}))
"""
                        step_n = {"n": 0}

                        def _llm(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                            step_n["n"] += 1
                            if step_n["n"] == 1:
                                return ModelResponse(
                                    parts=[
                                        ToolCallPart(
                                            tool_name="python",
                                            args={"code": cell_code},
                                            tool_call_id="compat_1",
                                        )
                                    ]
                                )
                            return ModelResponse(parts=[TextPart(content="Compat done")])

                        bu_ws = tmp_path / "bu_ws"
                        await asyncio.to_thread(bu_ws.mkdir, parents=True, exist_ok=True)
                        bu_browser = Browser(cdp_url=bu_cdp_url, keep_alive=True)
                        agent = Agent(
                            task="Verify Browser Use 1.0.6 actions over RBP Secure CDP Gateway",
                            llm=FunctionModel(_llm, model_name="compat-scripted"),
                            browser=bu_browser,
                            workspace=bu_ws,
                            judge=False,
                            highlight_actions=False,
                        )
                        result = await agent.run(max_steps=5, timeout=45.0)
                        history_text = "\n".join(str(m) for m in result.messages)
                        assert "'after': 'CLICKED'" in history_text
                        assert "'p2': 'TAB TWO'" in history_text
                        assert (await asyncio.to_thread((tmp_path / "bu_shot.png").read_bytes)).startswith(
                            b"\x89PNG\r\n\x1a\n"
                        )

                        assert (
                            await api.delete(f"/api/v1/leases/{lease2['id']}", headers=hdrs)
                        ).status_code == 200
                        await mgr.stop_instance(lease["instance_id"], reason="compat_done")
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
