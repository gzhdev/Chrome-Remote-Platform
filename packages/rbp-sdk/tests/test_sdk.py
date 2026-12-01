# mypy: disable-error-code="import-untyped"
"""Unit and end-to-end integration tests for packages/rbp-sdk (Tasks 16.1-16.5)."""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from browser_use import Agent, Browser
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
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
from rbp_protocol import ErrorCode, PrincipalRole, PrincipalType
from rbp_sdk import (
    AsyncBrowserSession,
    BrowserSession,
    ForbiddenError,
    LeaseExpiredError,
    ProfileInUseError,
    RbpAsyncClient,
    RbpClient,
    ResourceExhaustedError,
    ScreenshotResult,
    SdkConfig,
    TargetInfo,
    sync_client,
)
from rbp_sdk.exceptions import exception_from_response
from rbp_worker.config import WorkerSettings
from rbp_worker.control_client import ControlClient, enroll_with_control_plane
from rbp_worker.instance_manager import InstanceManager
from rbp_worker.store import WorkerStore
from rbp_worker.tunnel_manager import TunnelManager
from rbp_worker.win32_utils import kill_process_tree
from sqlalchemy.ext.asyncio import AsyncSession

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_CFT_EXE = (
    REPO_ROOT / "poc" / ".cft" / "chrome-win64-157.0.8103.78" / "chrome-win64" / "chrome.exe"
)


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


class _LocalTestHttpServer:
    def __init__(self) -> None:
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                payload = (
                    b"<html><head><title>RBP SDK Page</title></head>"
                    b"<body><h1 id='h'>Example Heading</h1></body></html>"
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
        ApiKey,
        Principal,
    ):
        await session.execute(model.__table__.delete())
    await session.commit()


def test_sdk_config_env_redaction_and_error_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "rbp_super_secret_sdk_key_999"
    monkeypatch.setenv("RBP_BASE_URL", "https://rbp.example.internal/")
    monkeypatch.setenv("RBP_API_KEY", secret)
    monkeypatch.setenv("RBP_CA_BUNDLE", "/etc/ssl/rbp-ca.pem")

    cfg = SdkConfig()
    assert cfg.normalized_base_url() == "https://rbp.example.internal"
    assert cfg.ssl_verify() == "/etc/ssl/rbp-ca.pem"
    assert secret not in repr(cfg)
    assert "***" in repr(cfg)

    err1 = exception_from_response(
        409,
        {"error": {"code": "PROFILE_IN_USE", "message": "busy", "details": {}, "retryable": False}},
    )
    assert isinstance(err1, ProfileInUseError)
    err2 = exception_from_response(
        403,
        {"error": {"code": "FORBIDDEN", "message": "denied", "details": {}, "retryable": False}},
    )
    assert isinstance(err2, ForbiddenError)
    err3 = exception_from_response(
        503,
        {"error": {"code": "RESOURCE_EXHAUSTED", "message": "none", "details": {}, "retryable": True}},
    )
    assert isinstance(err3, ResourceExhaustedError)
    err4 = exception_from_response(
        410,
        {"error": {"code": "LEASE_EXPIRED", "message": "expired", "details": {}, "retryable": False}},
    )
    assert isinstance(err4, LeaseExpiredError)
    assert secret not in str(err1)


def test_sync_client_retry_same_idempotency_key_queue_poll_and_atexit() -> None:
    seen_idem_keys: list[str] = []
    poll_count = 0
    released_ids: list[str] = []
    ticket_seq = 0

    lease_obj = {
        "id": "lease-sync-1",
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "node_id": "node-1",
        "lease_epoch": 2,
        "state": "ACTIVE",
        "renew_after_seconds": 30,
        "grace_until": (datetime.now(UTC) + timedelta(minutes=2)).isoformat(),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count, ticket_seq
        if request.url.path == "/api/v1/leases/acquire":
            seen_idem_keys.append(request.headers["Idempotency-Key"])
            if len(seen_idem_keys) == 1:
                raise httpx.ConnectError("transient drop", request=request)
            if len(seen_idem_keys) == 2:
                return httpx.Response(503, json={"error": {"code": "RESOURCE_EXHAUSTED", "message": "busy"}})
            return httpx.Response(202, json={"acquisition_request_id": "acq-1"})

        if request.url.path == "/api/v1/acquisition-requests/acq-1" and request.method == "GET":
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(200, json={"id": "acq-1", "state": "QUEUED"})
            return httpx.Response(200, json={"id": "acq-1", "state": "FULFILLED", "lease": lease_obj})

        if request.url.path == "/api/v1/leases/lease-sync-1/connect-ticket":
            ticket_seq += 1
            return httpx.Response(
                201, json={"cdp_url": f"wss://gw.example/cdp/connect?ticket=t{ticket_seq}"}
            )

        if request.url.path == "/api/v1/leases/lease-sync-1" and request.method == "DELETE":
            released_ids.append("lease-sync-1")
            return httpx.Response(204)

        return httpx.Response(404)

    cfg = SdkConfig(
        base_url="http://mock.rbp",
        api_key="test-key",
        poll_interval_seconds=0.01,
        max_acquire_retries=4,
    )
    client = RbpClient(config=cfg, transport=httpx.MockTransport(handler))
    session = client.acquire(profile_id="prof-1", wait_timeout=5, node_tags=["win10"])
    assert isinstance(session, BrowserSession)
    assert len(seen_idem_keys) == 3
    assert len(set(seen_idem_keys)) == 1
    assert poll_count == 2
    assert session.cdp_url() != session.cdp_url()
    assert session in sync_client._OPEN_SYNC_SESSIONS
    sync_client._cleanup_open_sessions_on_exit()
    assert released_ids == ["lease-sync-1"]
    assert session.state == "released"
    client.close()


def test_sync_with_preserves_caller_exception_on_release() -> None:
    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/leases/acquire":
            return httpx.Response(
                201,
                json={
                    "id": "lease-ctx",
                    "instance_id": "inst-1",
                    "profile_id": "prof-1",
                    "node_id": "node-1",
                    "lease_epoch": 1,
                    "state": "ACTIVE",
                    "renew_after_seconds": 60,
                },
            )
        if request.url.path == "/api/v1/leases/lease-ctx" and request.method == "DELETE":
            deleted.append("lease-ctx")
            raise httpx.ConnectError("release failed too", request=request)
        return httpx.Response(404)

    with pytest.raises(RuntimeError, match="caller boom"):
        with RbpClient(
            base_url="http://mock.rbp",
            api_key="k",
            transport=httpx.MockTransport(handler),
        ) as client:
            with client.acquire():
                raise RuntimeError("caller boom")
    assert deleted == ["lease-ctx"]


@pytest.mark.asyncio
async def test_async_client_renew_backoff_and_on_revoked_callback() -> None:
    revoked_reasons: list[str] = []
    renew_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal renew_calls
        if request.url.path == "/api/v1/leases/acquire":
            return httpx.Response(
                201,
                json={
                    "id": "lease-async-1",
                    "instance_id": "inst-1",
                    "profile_id": "prof-1",
                    "node_id": "node-1",
                    "lease_epoch": 1,
                    "state": "ACTIVE",
                    "renew_after_seconds": 0.2,
                    "grace_until": (datetime.now(UTC) + timedelta(seconds=10)).isoformat(),
                },
            )
        if request.url.path == "/api/v1/leases/lease-async-1/renew":
            renew_calls += 1
            if renew_calls == 1:
                return httpx.Response(503, json={"error": {"code": "INTERNAL", "message": "blip"}})
            return httpx.Response(
                410,
                json={"error": {"code": "LEASE_EXPIRED", "message": "gone", "retryable": False}},
            )
        if request.url.path == "/api/v1/leases/lease-async-1" and request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    async def on_revoked(reason: str) -> None:
        revoked_reasons.append(reason)

    async with RbpAsyncClient(
        base_url="http://mock.rbp",
        api_key="k",
        transport=httpx.MockTransport(handler),
    ) as client:
        session = await client.acquire(on_revoked=on_revoked)
        assert isinstance(session, AsyncBrowserSession)
        session.start_background_renew()
        for _ in range(40):
            if revoked_reasons:
                break
            await asyncio.sleep(0.08)
        assert revoked_reasons == [ErrorCode.LEASE_EXPIRED.value]
        assert session.state == "revoked"
        await session.release()


@pytest.mark.asyncio
async def test_sdk_e2e_targets_screenshot_and_browser_use_keep_alive(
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
                            name="sdk-admin",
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
                            name="sdk-op",
                            principal_type=PrincipalType.USER,
                            role=PrincipalRole.OPERATOR,
                        )
                        _, op_key = await create_api_key(
                            s,
                            principal_id=op.id,
                            pepper=cfg.auth.server_pepper,
                            scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
                        )
                        await s.commit()

                    async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
                        tok_res = await api.post(
                            "/api/v1/nodes/enroll-tokens",
                            headers={"Authorization": f"Bearer {tok_adm}"},
                            json={"display_name": "sdk-win"},
                        )
                        assert tok_res.status_code == 201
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
                            node_name="sdk-win",
                            credential_path=w_settings.credential_path,
                        )
                        tag_res = await api.put(
                            f"/api/v1/nodes/{cred.node_id}/tags",
                            headers={"Authorization": f"Bearer {tok_adm}"},
                            json={"tags": ["win10"]},
                        )
                        assert tag_res.status_code == 200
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

                        prof_resp = await api.post(
                            "/api/v1/profiles",
                            headers={"Authorization": f"Bearer {op_key}"},
                            json={"name": "sdk-e2e-prof"},
                        )
                        assert prof_resp.status_code in (200, 201)
                        prof_id = prof_resp.json()["id"]

                    example_file = REPO_ROOT / "packages" / "rbp-sdk" / "examples" / "browser_use_remote.py"
                    assert "keep_alive=True" in example_file.read_text(encoding="utf-8")

                    async with RbpAsyncClient(base_url=api_srv.http_url, api_key=op_key) as rbp:
                        async with await rbp.acquire(profile_id=prof_id, node_tags=["win10"]) as session:
                            instance_id = session.instance_id
                            cdp_url = await session.cdp_url()
                            cdp_url_2 = await session.cdp_url()
                            assert cdp_url != cdp_url_2

                            step = {"n": 0}
                            cell_code = (
                                f"new_tab({site.base_url!r})\n"
                                "wait_for_load()\n"
                                "print('HEADING:' + str(js(\"document.getElementById('h').innerText\")))\n"
                            )

                            def _bu_model(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                                step["n"] += 1
                                if step["n"] == 1:
                                    return ModelResponse(
                                        parts=[
                                            ToolCallPart(
                                                tool_name="python",
                                                args={"code": cell_code},
                                                tool_call_id="bu-sdk-1",
                                            )
                                        ]
                                    )
                                return ModelResponse(parts=[TextPart(content="Example Heading observed")])

                            bu_ws = tmp_path / "bu_sdk_ws"
                            await asyncio.to_thread(bu_ws.mkdir, parents=True, exist_ok=True)
                            browser = Browser(cdp_url=cdp_url, keep_alive=True)
                            agent = Agent(
                                task=f"Open {site.base_url}",
                                llm=FunctionModel(_bu_model, model_name="sdk-scripted"),
                                browser=browser,
                                workspace=bu_ws,
                                judge=False,
                                highlight_actions=False,
                            )
                            result = await agent.run(max_steps=4, timeout=30.0)
                            assert "HEADING:Example Heading" in "\n".join(str(m) for m in result.messages)

                            targets = await session.list_targets()
                            assert any(
                                isinstance(t, TargetInfo) and "RBP SDK Page" in t.title for t in targets
                            )
                            page_t = next(t for t in targets if t.type == "page")

                            cfg.service.public_base_url = api_srv.http_url
                            shot = await session.screenshot(page_t.target_id, full_page=True)
                            assert isinstance(shot, ScreenshotResult)
                            assert shot.data.startswith(b"\x89PNG\r\n\x1a\n")
                            assert shot.size_bytes == len(shot.data)

                    # Persistent profile returns Chrome to READY after Agent(keep_alive=True) + release
                    async with factory() as s:
                        inst = await s.get(BrowserInstance, instance_id)
                        assert inst is not None
                        assert inst.state == "READY"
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


def test_sdk_renew_loop_network_error_honors_reconnect_grace() -> None:
    """Sync renew loop revokes session after reconnect_grace_seconds expires on HTTP errors."""
    revoked_reasons: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/leases/acquire":
            return httpx.Response(
                201,
                json={
                    "id": "lease-net-grace-1",
                    "instance_id": "inst-1",
                    "profile_id": "prof-1",
                    "node_id": "node-1",
                    "lease_epoch": 1,
                    "state": "ACTIVE",
                    "expires_at": (datetime.now(UTC) + timedelta(seconds=0.3)).isoformat(),
                    "renew_after_seconds": 0.2,
                    "reconnect_grace_seconds": 1,
                },
            )
        if request.url.path == "/api/v1/leases/lease-net-grace-1/renew":
            raise httpx.ConnectError("simulated network outage", request=request)
        if request.url.path == "/api/v1/leases/lease-net-grace-1" and request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    with RbpClient(
        base_url="http://mock.rbp",
        api_key="k",
        transport=httpx.MockTransport(handler),
    ) as client:
        session = client.acquire(on_revoked=revoked_reasons.append)
        assert isinstance(session, BrowserSession)
        session.start_background_renew()
        for _ in range(50):
            if revoked_reasons:
                break
            time.sleep(0.1)
        assert revoked_reasons == ["grace_expired"]
        assert session.state == "revoked"
        session.release()
