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



def test_r21_sdk_screenshot_poll_timeout_sync_and_async() -> None:
    """Round 21 P2-7: Both sync and async SDK screenshot polling must enforce total deadline."""
    from rbp_sdk import RbpAsyncClient, RbpError
    lease_obj = {
        "id": "lease-poll-to",
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "node_id": "node-1",
        "lease_epoch": 1,
        "state": "ACTIVE",
        "renew_after_seconds": 300,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/leases/acquire":
            return httpx.Response(200, json=lease_obj)
        if request.url.path.endswith("/screenshots"):
            return httpx.Response(202, json={"id": "cap-stuck", "state": "PENDING"})
        if request.url.path == "/api/v1/captures/cap-stuck":
            return httpx.Response(200, json={"id": "cap-stuck", "state": "PENDING"})
        if request.url.path == "/api/v1/leases/lease-poll-to" and request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    cfg = SdkConfig(base_url="http://mock.rbp", api_key="test-key")
    with RbpClient(config=cfg, transport=httpx.MockTransport(handler)) as client:
        with client.acquire(profile_id="prof-1") as lease:
            with pytest.raises(RbpError) as exc_sync:
                lease.screenshot(
                    "t1",
                    poll_interval_seconds=0.02,
                    poll_timeout_seconds=0.06,
                )
            assert exc_sync.value.code == ErrorCode.CAPTURE_TIMEOUT

    async def _run_async() -> None:
        async with RbpAsyncClient(config=cfg, transport=httpx.MockTransport(handler)) as aclient:
            async with await aclient.acquire(profile_id="prof-1") as alease:
                with pytest.raises(RbpError) as exc_async:
                    await alease.screenshot(
                        "t1",
                        poll_interval_seconds=0.02,
                        poll_timeout_seconds=0.06,
                    )
                assert exc_async.value.code == ErrorCode.CAPTURE_TIMEOUT

    asyncio.run(_run_async())


def test_r22_sdk_screenshot_poll_rechecks_after_sleep_and_bounds_http_get() -> None:
    """Round 22 P2-7: No GET after sleeping to deadline, and slow GET is bounded by remaining budget."""
    from rbp_sdk import CaptureTimeoutError, RbpAsyncClient

    lease_obj = {
        "id": "lease-poll-r22",
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "node_id": "node-1",
        "lease_epoch": 1,
        "state": "ACTIVE",
        "renew_after_seconds": 300,
    }
    poll_get_count = {"sync": 0, "async": 0}
    seen_timeouts: list[float] = []

    def handler_no_extra_get_sync(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/leases/acquire":
            return httpx.Response(200, json=lease_obj)
        if request.url.path.endswith("/screenshots"):
            return httpx.Response(202, json={"id": "cap-r22-1", "state": "PENDING"})
        if request.url.path == "/api/v1/captures/cap-r22-1":
            poll_get_count["sync"] += 1
            return httpx.Response(200, json={"id": "cap-r22-1", "state": "COMPLETED"})
        if request.url.path == "/api/v1/leases/lease-poll-r22" and request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    def handler_slow_get_sync(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/leases/acquire":
            return httpx.Response(200, json=lease_obj)
        if request.url.path.endswith("/screenshots"):
            return httpx.Response(202, json={"id": "cap-r22-slow", "state": "PENDING"})
        if request.url.path == "/api/v1/captures/cap-r22-slow":
            to_ext = request.extensions.get("timeout", {})
            read_to = to_ext.get("read") if isinstance(to_ext, dict) else None
            if isinstance(read_to, (int, float)):
                seen_timeouts.append(float(read_to))
            raise httpx.ReadTimeout("simulated slow capture poll", request=request)
        if request.url.path == "/api/v1/leases/lease-poll-r22" and request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    cfg = SdkConfig(base_url="http://mock.rbp", api_key="test-key")
    # 1) When poll_interval > poll_timeout, sleep consumes full budget -> 0 GETs issued
    with RbpClient(config=cfg, transport=httpx.MockTransport(handler_no_extra_get_sync)) as client:
        with client.acquire(profile_id="prof-1") as lease:
            with pytest.raises(CaptureTimeoutError) as exc_s1:
                lease.screenshot("t1", poll_interval_seconds=0.5, poll_timeout_seconds=0.05)
            assert exc_s1.value.code == ErrorCode.CAPTURE_TIMEOUT
    assert poll_get_count["sync"] == 0

    # 2) Sync GET passes remaining budget as timeout and maps httpx.TimeoutException -> CaptureTimeoutError
    with RbpClient(config=cfg, transport=httpx.MockTransport(handler_slow_get_sync)) as client:
        with client.acquire(profile_id="prof-1") as lease:
            with pytest.raises(CaptureTimeoutError) as exc_s2:
                lease.screenshot("t1", poll_interval_seconds=0.01, poll_timeout_seconds=0.15)
            assert exc_s2.value.code == ErrorCode.CAPTURE_TIMEOUT
    assert seen_timeouts and 0.0 < seen_timeouts[0] <= 0.15

    async def _run_async() -> None:
        async def handler_no_extra_get_async(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/leases/acquire":
                return httpx.Response(200, json=lease_obj)
            if request.url.path.endswith("/screenshots"):
                return httpx.Response(202, json={"id": "cap-r22-2", "state": "PENDING"})
            if request.url.path == "/api/v1/captures/cap-r22-2":
                poll_get_count["async"] += 1
                return httpx.Response(200, json={"id": "cap-r22-2", "state": "COMPLETED"})
            if request.url.path == "/api/v1/leases/lease-poll-r22" and request.method == "DELETE":
                return httpx.Response(204)
            return httpx.Response(404)

        async def handler_hanging_get_async(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/leases/acquire":
                return httpx.Response(200, json=lease_obj)
            if request.url.path.endswith("/screenshots"):
                return httpx.Response(202, json={"id": "cap-r22-hang", "state": "PENDING"})
            if request.url.path == "/api/v1/captures/cap-r22-hang":
                await asyncio.sleep(5.0)
                return httpx.Response(200, json={"id": "cap-r22-hang", "state": "COMPLETED"})
            if request.url.path == "/api/v1/leases/lease-poll-r22" and request.method == "DELETE":
                return httpx.Response(204)
            return httpx.Response(404)

        async with RbpAsyncClient(
            config=cfg, transport=httpx.MockTransport(handler_no_extra_get_async)
        ) as aclient:
            async with await aclient.acquire(profile_id="prof-1") as alease:
                with pytest.raises(CaptureTimeoutError) as exc_a1:
                    await alease.screenshot("t1", poll_interval_seconds=0.5, poll_timeout_seconds=0.05)
                assert exc_a1.value.code == ErrorCode.CAPTURE_TIMEOUT
        assert poll_get_count["async"] == 0

        t0 = time.monotonic()
        async with RbpAsyncClient(
            config=cfg, transport=httpx.MockTransport(handler_hanging_get_async)
        ) as aclient2:
            async with await aclient2.acquire(profile_id="prof-1") as alease2:
                with pytest.raises(CaptureTimeoutError) as exc_a2:
                    await alease2.screenshot("t1", poll_interval_seconds=0.01, poll_timeout_seconds=0.12)
                assert exc_a2.value.code == ErrorCode.CAPTURE_TIMEOUT
        assert time.monotonic() - t0 < 1.0

    asyncio.run(_run_async())


def test_r23_sync_sdk_chunked_slow_poll_enforces_monotonic_deadline() -> None:
    """Round 23 P2-3: Sync SDK polling rejects slow chunked HTTP metadata exceeding total deadline."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rbp_sdk import CaptureTimeoutError

    lease_obj = {
        "id": "lease-poll-r23",
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "node_id": "node-1",
        "lease_epoch": 1,
        "state": "ACTIVE",
        "renew_after_seconds": 300,
    }
    completed_body = json.dumps(
        {
            "id": "cap-r23-chunked",
            "state": "COMPLETED",
            "sha256": "abc",
            "width": 100,
            "height": 100,
        }
    ).encode("utf-8")

    class _ChunkedSlowHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            if self.path == "/api/v1/leases/acquire":
                data = json.dumps(lease_obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif self.path.endswith("/screenshots"):
                data = json.dumps({"id": "cap-r23-chunked", "state": "PENDING"}).encode("utf-8")
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

        def do_GET(self) -> None:
            if self.path == "/api/v1/captures/cap-r23-chunked":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                # Drip 5 chunks of 0.22s each (~1.1s total, each < per-read timeout 0.30s)
                chunk_size = max(1, len(completed_body) // 5)
                parts = [
                    completed_body[i : i + chunk_size]
                    for i in range(0, len(completed_body), chunk_size)
                ]
                try:
                    for part in parts:
                        time.sleep(0.22)
                        self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            elif self.path == "/api/v1/captures/cap-r23-chunked/content":
                data = b"\x89PNG\r\n\x1a\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _ChunkedSlowHandler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = SdkConfig(base_url=f"http://127.0.0.1:{port}", api_key="test-key")
        with RbpClient(config=cfg) as client:
            with client.acquire(profile_id="prof-1") as lease:
                t0 = time.monotonic()
                with pytest.raises(CaptureTimeoutError) as exc_chunked:
                    lease.screenshot(
                        "t1",
                        poll_interval_seconds=0.05,
                        poll_timeout_seconds=0.35,
                    )
                elapsed = time.monotonic() - t0
                assert exc_chunked.value.code == ErrorCode.CAPTURE_TIMEOUT
                # Must abort promptly once monotonic deadline passes (~0.35s), NOT wait ~1.1s for full stream!
                assert elapsed < 0.65
    finally:
        srv.shutdown()
        srv.server_close()


def test_r24_sync_sdk_trickled_headers_enforces_hard_total_deadline() -> None:
    """Round 24 P2-2: Sync SDK enforces total poll deadline even when HTTP response headers trickle."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rbp_sdk import CaptureTimeoutError

    lease_obj = {
        "id": "lease-poll-r24",
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "node_id": "node-1",
        "lease_epoch": 1,
        "state": "ACTIVE",
        "renew_after_seconds": 300,
    }
    completed_body = json.dumps(
        {
            "id": "cap-r24-hdr",
            "state": "COMPLETED",
            "sha256": "abc",
            "width": 100,
            "height": 100,
        }
    ).encode("utf-8")

    class _TrickledHeadersHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            if self.path == "/api/v1/leases/acquire":
                data = json.dumps(lease_obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif self.path.endswith("/screenshots"):
                data = json.dumps({"id": "cap-r24-hdr", "state": "PENDING"}).encode("utf-8")
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

        def do_GET(self) -> None:
            if self.path == "/api/v1/captures/cap-r24-hdr":
                # Trickle response headers line-by-line (~0.56s total, each < 0.17s per-read timeout)
                header_lines = [
                    b"HTTP/1.1 200 OK\r\n",
                    b"Content-Type: application/json\r\n",
                    b"X-Trickle-1: a\r\n",
                    b"X-Trickle-2: b\r\n",
                    f"Content-Length: {len(completed_body)}\r\n\r\n".encode("ascii"),
                ]
                try:
                    for line in header_lines:
                        time.sleep(0.14)
                        self.wfile.write(line)
                        self.wfile.flush()
                    self.wfile.write(completed_body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            else:
                self.send_response(404)
                self.end_headers()

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TrickledHeadersHandler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = SdkConfig(base_url=f"http://127.0.0.1:{port}", api_key="test-key")
        with RbpClient(config=cfg) as client:
            with client.acquire(profile_id="prof-1") as lease:
                t0 = time.monotonic()
                with pytest.raises(CaptureTimeoutError) as exc_hdr:
                    lease.screenshot(
                        "t1",
                        poll_interval_seconds=0.03,
                        poll_timeout_seconds=0.20,
                    )
                elapsed = time.monotonic() - t0
                assert exc_hdr.value.code == ErrorCode.CAPTURE_TIMEOUT
                # Must fire right around 0.20s total, NOT wait ~0.70s for trickled headers!
                assert elapsed < 0.35

        # Round 25 P2-1: Three consecutive timeouts on trickled headers must cancel underlying I/O
        # and leave ZERO zombie polling threads alive after RbpClient closes!
        with RbpClient(config=cfg) as client2:
            with client2.acquire(profile_id="prof-1") as lease2:
                for _ in range(3):
                    t_i = time.monotonic()
                    with pytest.raises(CaptureTimeoutError):
                        lease2.screenshot(
                            "t1",
                            poll_interval_seconds=0.03,
                            poll_timeout_seconds=0.20,
                        )
                    assert time.monotonic() - t_i < 0.40
        alive_poll_threads = [
            th
            for th in threading.enumerate()
            if (th.name.startswith("rbp-cap-poll") or th.name.startswith("rbp-cap-dns"))
            and th.is_alive()
        ]
        assert alive_poll_threads == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_r26_sync_sdk_slow_dns_respects_poll_deadline_and_caps_inflight_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 26 P2-2: Slow system DNS must not stretch poll_timeout_seconds and must be bounded."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rbp_sdk import CaptureTimeoutError

    lease_obj = {
        "id": "lease-dns-r26",
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "node_id": "node-1",
        "lease_epoch": 1,
        "state": "ACTIVE",
        "renew_after_seconds": 300,
    }

    class _FastPostHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            if self.path == "/api/v1/leases/acquire":
                data = json.dumps(lease_obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif self.path.endswith("/screenshots"):
                data = json.dumps({"id": "cap-r26-dns", "state": "PENDING"}).encode("utf-8")
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                slow_mode["enabled"] = True
            else:
                self.send_response(404)
                self.end_headers()

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FastPostHandler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    orig_getaddrinfo = socket.getaddrinfo
    slow_dns_host = "slow-dns.rbp.test"
    slow_mode = {"enabled": False}
    blocked_entries = {"count": 0}
    release_dns = threading.Event()
    dns_lock = threading.Lock()

    def _patched_getaddrinfo(
        host: Any, port_arg: Any, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> Any:
        if host == slow_dns_host:
            if slow_mode["enabled"]:
                with dns_lock:
                    blocked_entries["count"] += 1
                release_dns.wait(timeout=2.5)
            return orig_getaddrinfo("127.0.0.1", port_arg, family, type, proto, flags)
        return orig_getaddrinfo(host, port_arg, family, type, proto, flags)

    monkeypatch.setattr(socket, "getaddrinfo", _patched_getaddrinfo)
    try:
        cfg = SdkConfig(base_url=f"http://{slow_dns_host}:{port}", api_key="test-key")
        client = RbpClient(config=cfg)
        lease = client.acquire(profile_id="prof-1")
        for _ in range(4):
            slow_mode["enabled"] = False
            t0 = time.monotonic()
            with pytest.raises(CaptureTimeoutError) as exc_dns:
                lease.screenshot(
                    "t1",
                    poll_interval_seconds=0.02,
                    poll_timeout_seconds=0.15,
                )
            elapsed = time.monotonic() - t0
            assert exc_dns.value.code == ErrorCode.CAPTURE_TIMEOUT
            # Must return right around 0.15s, NEVER blocking 2.5s for slow DNS shutdown!
            assert elapsed < 0.40

        # In-flight DNS resolutions must be strictly capped at max_inflight (2), NOT 4!
        assert blocked_entries["count"] <= 2

        # Closing client must also return promptly even while the 2 slow DNS calls are still stuck
        t_close = time.monotonic()
        slow_mode["enabled"] = False
        lease.release()
        client.close()
        assert time.monotonic() - t_close < 0.50
    finally:
        release_dns.set()
        srv.shutdown()
        srv.server_close()


def test_r27_sync_sdk_slow_client_init_and_process_exit_decoupled_from_slow_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 27 P2-2 (slow client init bounded, no late GET) & P2-3 (process exit ignores slow DNS)."""
    import json
    import subprocess
    import sys
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rbp_sdk import CaptureTimeoutError

    lease_obj = {
        "id": "lease-r27",
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "node_id": "node-1",
        "lease_epoch": 1,
        "state": "ACTIVE",
        "renew_after_seconds": 300,
    }
    get_count = {"n": 0}

    class _SlowInitCheckHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            if self.path == "/api/v1/leases/acquire":
                data = json.dumps(lease_obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif self.path.endswith("/screenshots"):
                data = json.dumps({"id": "cap-r27-init", "state": "PENDING"}).encode("utf-8")
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

        def do_GET(self) -> None:
            get_count["n"] += 1
            data = json.dumps({"id": "cap-r27-init", "state": "COMPLETED"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SlowInitCheckHandler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # 1) P2-2: Slow SSL/AsyncClient initialization exceeding poll_timeout_seconds aborts without GET
        orig_async_init = httpx.AsyncClient.__init__
        slow_init_done = threading.Event()

        def _slow_async_init(self_c: Any, *args: Any, **kwargs: Any) -> None:
            slow_init_done.wait(timeout=0.35)
            orig_async_init(self_c, *args, **kwargs)

        cfg = SdkConfig(base_url=f"http://127.0.0.1:{port}", api_key="test-key")
        with RbpClient(config=cfg) as client:
            with client.acquire(profile_id="prof-1") as lease:
                monkeypatch.setattr(httpx.AsyncClient, "__init__", _slow_async_init)
                t0 = time.monotonic()
                with pytest.raises(CaptureTimeoutError):
                    lease.screenshot(
                        "t1",
                        poll_interval_seconds=0.02,
                        poll_timeout_seconds=0.18,
                    )
                elapsed = time.monotonic() - t0
                slow_init_done.set()
                monkeypatch.setattr(httpx.AsyncClient, "__init__", orig_async_init)
                assert elapsed < 0.32
                assert get_count["n"] == 0
    finally:
        srv.shutdown()
        srv.server_close()

    # 2) P2-3: Subprocess exits promptly even while a slow 4.0s DNS lookup is still stuck in daemon pool
    sub_code = """
import atexit, json, socket, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from rbp_sdk import CaptureTimeoutError, RbpClient, SdkConfig

lease_obj = {
    "id": "lease-exit", "instance_id": "inst-1", "profile_id": "prof-1",
    "node_id": "node-1", "lease_epoch": 1, "state": "ACTIVE", "renew_after_seconds": 300,
}
slow = {"on": False}
t_closed = {"t": 0.0}

def _on_exit():
    print(f"EXIT_DELTA={time.monotonic() - t_closed['t']:.3f}")

atexit.register(_on_exit)

class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a): return
    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        if n: self.rfile.read(n)
        if self.path == "/api/v1/leases/acquire":
            b = json.dumps(lease_obj).encode()
            self.send_response(200)
        else:
            b = json.dumps({"id": "cap-exit", "state": "PENDING"}).encode()
            self.send_response(202)
            slow["on"] = True
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)
    def do_DELETE(self):
        self.send_response(204)
        self.end_headers()

srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
srv.daemon_threads = True
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

orig = socket.getaddrinfo
def slow_gai(host, port_arg, *a, **kw):
    if host == "slow-exit.rbp.test":
        if slow["on"]:
            time.sleep(4.0)
        return orig("127.0.0.1", port_arg, *a, **kw)
    return orig(host, port_arg, *a, **kw)
socket.getaddrinfo = slow_gai

client = RbpClient(config=SdkConfig(base_url=f"http://slow-exit.rbp.test:{port}", api_key="k"))
lease = client.acquire(profile_id="prof-1")
try:
    lease.screenshot("t1", poll_interval_seconds=0.02, poll_timeout_seconds=0.15)
except CaptureTimeoutError:
    pass
slow["on"] = False
lease.release()
client.close()
srv.shutdown()
srv.server_close()
t_closed["t"] = time.monotonic()
"""
    t_proc = time.monotonic()
    proc = subprocess.run([sys.executable, "-c", sub_code], capture_output=True, text=True, timeout=10)
    proc_elapsed = time.monotonic() - t_proc
    assert proc.returncode == 0, proc.stderr
    assert "EXIT_DELTA=" in proc.stdout, proc.stdout
    exit_delta = float(proc.stdout.split("EXIT_DELTA=")[1].splitlines()[0])
    # Interpreter exit must start immediately (< 0.5s after close) and NOT wait 4.0s for stuck DNS!
    assert exit_delta < 0.5
    assert proc_elapsed < 3.0


def test_r28_sync_sdk_custom_http_transport_deadline_and_atomic_executor_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 28 P2-2 & P2-3: Custom sync transport poll deadline & atomic shutdown cancel."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rbp_sdk import CaptureTimeoutError
    from rbp_sdk.sync_client import _BoundedDaemonExecutor

    lease_obj = {
        "id": "lease-r28-custom",
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "node_id": "node-1",
        "lease_epoch": 1,
        "state": "ACTIVE",
        "renew_after_seconds": 300,
    }
    completed_body = json.dumps({"id": "cap-r28-custom", "state": "COMPLETED"}).encode("utf-8")
    poll_entered = threading.Event()
    release_server = threading.Event()

    class _TrickledCustomHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            if self.path == "/api/v1/leases/acquire":
                data = json.dumps(lease_obj).encode("utf-8")
                self.send_response(200)
            elif self.path.endswith("/screenshots"):
                data = json.dumps({"id": "cap-r28-custom", "state": "PENDING"}).encode("utf-8")
                self.send_response(202)
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/api/v1/captures/cap-r28-custom":
                poll_entered.set()
                header_lines = [
                    b"HTTP/1.1 200 OK\r\n",
                    b"Content-Type: application/json\r\n",
                    b"X-Trickle-1: a\r\n",
                    b"X-Trickle-2: b\r\n",
                    f"Content-Length: {len(completed_body)}\r\n\r\n".encode("ascii"),
                ]
                try:
                    for line in header_lines:
                        if release_server.wait(timeout=0.14):
                            break
                        self.wfile.write(line)
                        self.wfile.flush()
                    self.wfile.write(completed_body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            else:
                self.send_response(404)
                self.end_headers()

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TrickledCustomHandler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        # 1) P2-2: Explicit httpx.HTTPTransport() must honor total 0.20s poll deadline on trickled headers
        cfg = SdkConfig(base_url=f"http://127.0.0.1:{port}", api_key="test-key")
        with RbpClient(config=cfg, transport=httpx.HTTPTransport()) as client:
            with client.acquire(profile_id="prof-1") as lease:
                t0 = time.monotonic()
                with pytest.raises(CaptureTimeoutError) as exc_hdr:
                    lease.screenshot(
                        "t1",
                        poll_interval_seconds=0.03,
                        poll_timeout_seconds=0.20,
                    )
                elapsed = time.monotonic() - t0
                assert exc_hdr.value.code == ErrorCode.CAPTURE_TIMEOUT
                assert elapsed < 0.35

        # 2) P2-3a: Unstarted queued futures in _BoundedDaemonExecutor cancel atomically on force_shutdown()
        ex = _BoundedDaemonExecutor(max_workers=2, thread_name_prefix="rbp-test-ex")
        monkeypatch.setattr(ex, "_ensure_worker_locked", lambda: None)
        ran = {"n": 0}
        f_queued = ex.submit(lambda: ran.__setitem__("n", ran["n"] + 1))
        ex.force_shutdown(wait_if_idle=True, cancel_futures=True)
        assert f_queued.done()
        assert f_queued.cancelled()
        assert ran["n"] == 0
        # Submitting after shutdown resolves immediately with TimeoutError
        f_after = ex.submit(lambda: 123)
        assert f_after.done()
        with pytest.raises(TimeoutError):
            f_after.result(timeout=0.0)

        # 3) P2-3b: Closing RbpClient while custom-transport poll is blocked aborts caller immediately
        poll_entered.clear()
        client2 = RbpClient(config=cfg, transport=httpx.HTTPTransport())
        lease2 = client2.acquire(profile_id="prof-1")
        result_box: dict[str, Any] = {}

        def _do_poll() -> None:
            t_start = time.monotonic()
            try:
                lease2.screenshot("t1", poll_interval_seconds=0.03, poll_timeout_seconds=1.5)
            except CaptureTimeoutError as exc:
                result_box["exc"] = exc
                result_box["elapsed"] = time.monotonic() - t_start

        th_poll = threading.Thread(target=_do_poll, daemon=True)
        th_poll.start()
        assert poll_entered.wait(timeout=1.0)
        t_close = time.monotonic()
        client2.close()
        th_poll.join(timeout=1.0)
        close_to_abort = time.monotonic() - t_close
        assert not th_poll.is_alive()
        assert isinstance(result_box.get("exc"), CaptureTimeoutError)
        assert close_to_abort < 0.25
    finally:
        release_server.set()
        srv.shutdown()
        srv.server_close()


def test_r29_cancellable_sync_transport_frees_slots_and_direct_browser_session_deadline() -> None:
    """Round 29 P2-2 & P2-3: Timed-out HTTPTransport aborts socket & direct BrowserSession honors deadline."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rbp_sdk import BrowserSession, CaptureTimeoutError

    lease_obj = {
        "id": "lease-r29",
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "node_id": "node-1",
        "lease_epoch": 1,
        "state": "ACTIVE",
        "renew_after_seconds": 300,
    }
    png_bytes = b"\x89PNG\r\n\x1a\nfake-r29"
    completed_body = json.dumps(
        {
            "id": "cap-r29",
            "state": "COMPLETED",
            "sha256": "deadbeef",
            "width": 100,
            "height": 80,
        }
    ).encode("utf-8")
    state = {"slow": True, "get_meta_calls": 0}
    release_server = threading.Event()

    class _SwitchableSlowHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            if self.path == "/api/v1/leases/acquire":
                data = json.dumps(lease_obj).encode("utf-8")
                self.send_response(200)
            elif self.path.endswith("/screenshots"):
                data = json.dumps({"id": "cap-r29", "state": "PENDING"}).encode("utf-8")
                self.send_response(202)
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/api/v1/captures/cap-r29":
                state["get_meta_calls"] += 1
                if state["slow"]:
                    header_lines = [
                        b"HTTP/1.1 200 OK\r\n",
                        b"Content-Type: application/json\r\n",
                        b"X-Slow-1: a\r\n",
                        b"X-Slow-2: b\r\n",
                        b"X-Slow-3: c\r\n",
                        f"Content-Length: {len(completed_body)}\r\n\r\n".encode("ascii"),
                    ]
                    try:
                        for line in header_lines:
                            if release_server.wait(timeout=0.12):
                                break
                            self.wfile.write(line)
                            self.wfile.flush()
                        self.wfile.write(completed_body)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(completed_body)))
                    self.end_headers()
                    self.wfile.write(completed_body)
            elif self.path == "/api/v1/captures/cap-r29/content":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png_bytes)))
                self.end_headers()
                self.wfile.write(png_bytes)
            else:
                self.send_response(404)
                self.end_headers()

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SwitchableSlowHandler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        cfg = SdkConfig(base_url=f"http://127.0.0.1:{port}", api_key="test-key")
        # 1) P2-2: Two slow timeouts on httpx.HTTPTransport() must abort sockets & free worker slots
        #    so the 3rd screenshot immediately issues metadata GET and succeeds!
        with RbpClient(config=cfg, transport=httpx.HTTPTransport()) as client:
            with client.acquire(profile_id="prof-1") as lease:
                for _ in range(2):
                    t0 = time.monotonic()
                    with pytest.raises(CaptureTimeoutError):
                        lease.screenshot("t1", poll_interval_seconds=0.02, poll_timeout_seconds=0.18)
                    assert time.monotonic() - t0 < 0.35

                calls_before_third = state["get_meta_calls"]
                state["slow"] = False
                shot = lease.screenshot("t1", poll_interval_seconds=0.02, poll_timeout_seconds=1.0)
                assert state["get_meta_calls"] > calls_before_third
                assert shot.data == png_bytes

        # 2) P2-3: Directly constructed public BrowserSession must honor total 0.16s poll deadline
        state["slow"] = True
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as raw_http:
            direct_sess = BrowserSession(client=raw_http, lease_data=lease_obj)
            try:
                t1 = time.monotonic()
                with pytest.raises(CaptureTimeoutError) as exc_dir:
                    direct_sess.screenshot(
                        "t1",
                        poll_interval_seconds=0.02,
                        poll_timeout_seconds=0.16,
                    )
                elapsed_dir = time.monotonic() - t1
                assert exc_dir.value.code == ErrorCode.CAPTURE_TIMEOUT
                assert elapsed_dir < 0.32
            finally:
                direct_sess.release()
    finally:
        release_server.set()
        srv.shutdown()
        srv.server_close()


def test_r30_sync_sdk_http2_isolation_and_explicit_http_transport_slow_dns_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 30 P2-2 (HTTP/2 stream isolation) & P2-3 (explicit HTTPTransport slow DNS recovery)."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rbp_sdk import CaptureTimeoutError
    from rbp_sdk.sync_client import (
        _abort_tagged_pool_request,
        _clone_sync_http_transport_to_async,
    )

    # 1) P2-2a: Plain httpx.HTTPTransport clones to a dedicated per-poll AsyncHTTPTransport
    base_tr = httpx.HTTPTransport(http1=True, http2=False)
    cloned = _clone_sync_http_transport_to_async(base_tr)
    assert cloned is not None
    assert cloned._pool is not base_tr._pool
    assert cloned._pool._ssl_context is base_tr._pool._ssl_context
    base_tr.close()

    # 2) P2-2b: _abort_tagged_pool_request MUST NOT close a shared/multiplexed HTTP2Connection
    class HTTP2Connection:
        pass

    class _FakeConn:
        def __init__(self, inner: Any) -> None:
            self._connection = inner
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    class _FakeReq:
        def __init__(self, exts: dict[str, Any]) -> None:
            self.extensions = exts

    class _FakePoolReq:
        def __init__(self, tag: str, conn: _FakeConn) -> None:
            self.request = _FakeReq({"rbp_poll_tag": tag})
            self.connection = conn

    class _FakePool:
        def __init__(self, reqs: list[_FakePoolReq]) -> None:
            self._optional_thread_lock = threading.Lock()
            self._requests = reqs

    class _FakeTransport(httpx.BaseTransport):
        def __init__(self, pool: _FakePool) -> None:
            self._pool = pool

    h2_conn = _FakeConn(HTTP2Connection())
    h2_pool = _FakePool([_FakePoolReq("tag-slow", h2_conn), _FakePoolReq("tag-other", h2_conn)])
    assert _abort_tagged_pool_request(_FakeTransport(h2_pool), "tag-slow") is False
    assert h2_conn.closed == 0

    # Dedicated unshared HTTP/1.1 connection IS closed cleanly
    h1_conn = _FakeConn(object())
    h1_pool = _FakePool([_FakePoolReq("tag-h1", h1_conn)])
    assert _abort_tagged_pool_request(_FakeTransport(h1_pool), "tag-h1") is True
    assert h1_conn.closed == 1

    # 3) P2-3: Explicit httpx.HTTPTransport() recovers immediately on 3rd screenshot after 2 slow DNS timeouts
    lease_obj = {
        "id": "lease-r30-dns",
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "node_id": "node-1",
        "lease_epoch": 1,
        "state": "ACTIVE",
        "renew_after_seconds": 300,
    }
    png_bytes = b"\x89PNG\r\n\x1a\nfake-r30-dns"
    completed_body = json.dumps(
        {
            "id": "cap-r30-dns",
            "state": "COMPLETED",
            "sha256": "cafebabe",
            "width": 64,
            "height": 64,
        }
    ).encode("utf-8")
    dns_state: dict[str, Any] = {
        "slow_next_get": True,
        "slow_active": False,
        "meta_gets": 0,
    }
    release_dns = threading.Event()

    class _DnsRecoveryHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            if self.path == "/api/v1/leases/acquire":
                data = json.dumps(lease_obj).encode("utf-8")
                self.send_response(200)
            elif self.path.endswith("/screenshots"):
                data = json.dumps({"id": "cap-r30-dns", "state": "PENDING"}).encode("utf-8")
                self.send_response(202)
                dns_state["slow_active"] = bool(dns_state["slow_next_get"])
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/api/v1/captures/cap-r30-dns":
                dns_state["meta_gets"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(completed_body)))
                self.end_headers()
                self.wfile.write(completed_body)
            elif self.path == "/api/v1/captures/cap-r30-dns/content":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png_bytes)))
                self.end_headers()
                self.wfile.write(png_bytes)
            else:
                self.send_response(404)
                self.end_headers()

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _DnsRecoveryHandler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    orig_gai = socket.getaddrinfo
    slow_host = "slow-r30.rbp.test"

    def _patched_gai(
        host: Any, port_arg: Any, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> Any:
        if host == slow_host:
            if dns_state["slow_active"]:
                release_dns.wait(timeout=2.5)
            return orig_gai("127.0.0.1", port_arg, family, type, proto, flags)
        return orig_gai(host, port_arg, family, type, proto, flags)

    monkeypatch.setattr(socket, "getaddrinfo", _patched_gai)
    try:
        cfg = SdkConfig(base_url=f"http://{slow_host}:{port}", api_key="test-key")
        with RbpClient(config=cfg, transport=httpx.HTTPTransport()) as client:
            with client.acquire(profile_id="prof-1") as lease:
                # Two slow-DNS timeouts (old lookup STILL blocked on release_dns!)
                for _ in range(2):
                    dns_state["slow_active"] = False
                    dns_state["slow_next_get"] = True
                    t0 = time.monotonic()
                    with pytest.raises(CaptureTimeoutError):
                        lease.screenshot(
                            "t1",
                            poll_interval_seconds=0.02,
                            poll_timeout_seconds=0.18,
                        )
                    assert time.monotonic() - t0 < 0.35

                # DNS recovers (slow DNS unblocks): 3rd screenshot MUST issue metadata GET & succeed!
                dns_state["slow_active"] = False
                dns_state["slow_next_get"] = False
                release_dns.set()
                shot = lease.screenshot(
                    "t1",
                    poll_interval_seconds=0.02,
                    poll_timeout_seconds=1.0,
                )
                assert dns_state["meta_gets"] >= 1
                assert shot.data == png_bytes
    finally:
        release_dns.set()
        srv.shutdown()
        srv.server_close()


def test_r31_dns_callback_no_deadlock_first_retry_recovery_and_client_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 31 P1 (no callback self-deadlock), P2-1 (first retry after DNS recovery), P2-2 (params)."""
    import json
    from concurrent.futures import Future
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rbp_sdk import BrowserSession, CaptureTimeoutError
    from rbp_sdk.sync_client import _BoundedDaemonExecutor

    # 1) P1: Completing in-flight DNS future between done() check & add_done_callback() must not deadlock!
    ex = _BoundedDaemonExecutor(max_workers=2, thread_name_prefix="rbp-r31-dns", enable_dns_dedup=True)

    class _RaceCompleteFuture(Future[Any]):
        def __init__(self) -> None:
            super().__init__()
            self._checked = False

        def done(self) -> bool:
            if not self._checked:
                self._checked = True
                # Complete right after done() returns False, simulating worker finishing mid-submit
                self.set_result(["resolved"])
                return False
            return super().done()

    race_key = ("race.rbp.test", 80, 0, 0, 0, 0)
    ex._inflight_dns[race_key] = _RaceCompleteFuture()

    box: dict[str, Any] = {}

    def _submit_and_close() -> None:
        fut = ex.submit(socket.getaddrinfo, "race.rbp.test", 80)
        box["result"] = fut.result(timeout=1.0)
        ex.force_shutdown(wait_if_idle=True, cancel_futures=True)

    th_race = threading.Thread(target=_submit_and_close, daemon=True)
    th_race.start()
    th_race.join(timeout=2.0)
    assert not th_race.is_alive(), "Deadlock detected in _BoundedDaemonExecutor DNS callback registration!"
    assert box.get("result") == ["resolved"]

    # 2) P2-1 & P2-2: Server requires ?tenant=alpha on BOTH POST and GET; verify:
    #    - Direct BrowserSession with default client params={"tenant": "alpha"} preserves query params
    #    - After 1 slow-DNS timeout (Thread #1 still stuck!), DNS recovery lets the VERY FIRST retry
    #      (2nd screenshot) immediately use idle Thread #2 and succeed!
    lease_obj = {
        "id": "lease-r31",
        "instance_id": "inst-1",
        "profile_id": "prof-1",
        "node_id": "node-1",
        "lease_epoch": 1,
        "state": "ACTIVE",
        "renew_after_seconds": 300,
    }
    png_bytes = b"\x89PNG\r\n\x1a\nfake-r31"
    completed_body = json.dumps(
        {
            "id": "cap-r31",
            "state": "COMPLETED",
            "sha256": "faceb00c",
            "width": 32,
            "height": 32,
        }
    ).encode("utf-8")
    state: dict[str, Any] = {
        "slow_next_get": True,
        "slow_active": False,
        "meta_gets": 0,
        "seen_paths": [],
    }
    release_dns = threading.Event()

    class _TenantParamsHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _require_tenant(self) -> bool:
            state["seen_paths"].append(self.path)
            if "tenant=alpha" not in self.path:
                self.send_response(404)
                self.end_headers()
                return False
            return True

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            if not self._require_tenant():
                return
            if self.path.startswith("/api/v1/instances/inst-1/targets/t1/screenshots"):
                data = json.dumps({"id": "cap-r31", "state": "PENDING"}).encode("utf-8")
                self.send_response(202)
                state["slow_active"] = bool(state["slow_next_get"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

        def do_GET(self) -> None:
            if not self._require_tenant():
                return
            if self.path.startswith("/api/v1/captures/cap-r31/content"):
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png_bytes)))
                self.end_headers()
                self.wfile.write(png_bytes)
            elif self.path.startswith("/api/v1/captures/cap-r31"):
                state["meta_gets"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(completed_body)))
                self.end_headers()
                self.wfile.write(completed_body)
            else:
                self.send_response(404)
                self.end_headers()

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TenantParamsHandler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    orig_gai = socket.getaddrinfo
    slow_host = "slow-r31.rbp.test"

    def _patched_gai(
        host: Any, port_arg: Any, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> Any:
        if host == slow_host:
            if state["slow_active"]:
                release_dns.wait(timeout=2.5)
            return orig_gai("127.0.0.1", port_arg, family, type, proto, flags)
        return orig_gai(host, port_arg, family, type, proto, flags)

    monkeypatch.setattr(socket, "getaddrinfo", _patched_gai)
    try:
        with httpx.Client(
            base_url=f"http://{slow_host}:{port}",
            params={"tenant": "alpha"},
            trust_env=False,
        ) as raw_http:
            sess = BrowserSession(client=raw_http, lease_data=lease_obj)
            try:
                # 1st screenshot hits slow DNS -> times out at ~0.18s (Thread #1 still stuck!)
                state["slow_active"] = False
                state["slow_next_get"] = True
                t0 = time.monotonic()
                with pytest.raises(CaptureTimeoutError):
                    sess.screenshot("t1", poll_interval_seconds=0.02, poll_timeout_seconds=0.18)
                assert time.monotonic() - t0 < 0.35

                # DNS recovers (Thread #1 STILL stuck on release_dns!):
                # 2nd screenshot (VERY FIRST retry) MUST immediately succeed & carry ?tenant=alpha!
                state["slow_active"] = False
                state["slow_next_get"] = False
                shot = sess.screenshot("t1", poll_interval_seconds=0.02, poll_timeout_seconds=1.0)
                assert state["meta_gets"] == 1
                assert shot.data == png_bytes
                assert any(
                    p.startswith("/api/v1/captures/cap-r31?") and "tenant=alpha" in p
                    for p in state["seen_paths"]
                )
            finally:
                sess.release()
    finally:
        release_dns.set()
        srv.shutdown()
        srv.server_close()
