"""Security regression test suite generating docs/reports/security-regression-report.md (Task 19.5)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets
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
from rbp_control.logging import redact_text
from rbp_control.nodes.hub_client import HubClient
from rbp_protocol import PrincipalRole, PrincipalType
from rbp_worker.config import WorkerSettings
from rbp_worker.control_client import ControlClient, enroll_with_control_plane
from rbp_worker.instance_manager import InstanceManager
from rbp_worker.local_api import create_local_diagnostic_app
from rbp_worker.paths import UnsafePathError, resolve_safe_subdir
from rbp_worker.store import WorkerStore
from rbp_worker.tunnel_manager import TunnelManager
from rbp_worker.win32_utils import kill_process_tree
from sqlalchemy.ext.asyncio import AsyncSession

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_CFT_EXE = REPO_ROOT / "poc" / ".cft" / "chrome-win64-157.0.8103.78" / "chrome-win64" / "chrome.exe"
REPORT_PATH = REPO_ROOT / "docs" / "reports" / "security-regression-report.md"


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
async def test_security_regression_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if not REAL_CFT_EXE.exists():
        if os.environ.get("RBP_REQUIRE_REAL_BROWSER") == "1":
            pytest.fail(f"RBP_REQUIRE_REAL_BROWSER=1 but CfT binary missing at {REAL_CFT_EXE}")
        pytest.skip(f"CfT binary missing at {REAL_CFT_EXE}")
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)

    checks: list[tuple[str, str, str]] = []
    cfg = ControlSettings()
    cfg.capture.storage_dir = str(tmp_path / "captures")
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(offline_after_seconds=35)
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)
    store: WorkerStore | None = None
    ctrl: ControlClient | None = None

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
                        name="sec-adm",
                        principal_type=PrincipalType.USER,
                        role=PrincipalRole.PLATFORM_ADMIN,
                    )
                    op1 = await create_principal(
                        s, name="sec-op1", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
                    )
                    op2 = await create_principal(
                        s, name="sec-op2", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
                    )
                    _, tok_adm = await create_api_key(
                        s,
                        principal_id=admin.id,
                        pepper=cfg.auth.server_pepper,
                        scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
                    )
                    _, tok_op1 = await create_api_key(
                        s,
                        principal_id=op1.id,
                        pepper=cfg.auth.server_pepper,
                        scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
                    )
                    _, tok_op2 = await create_api_key(
                        s,
                        principal_id=op2.id,
                        pepper=cfg.auth.server_pepper,
                        scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
                    )
                    await s.commit()

                hadm = {"Authorization": f"Bearer {tok_adm}"}
                hop1 = {"Authorization": f"Bearer {tok_op1}"}
                hop2 = {"Authorization": f"Bearer {tok_op2}"}

                async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
                    tok_res = await api.post(
                        "/api/v1/nodes/enroll-tokens", headers=hadm, json={"display_name": "sec-win"}
                    )
                    w_settings = WorkerSettings(
                        data_dir=tmp_path / "worker",
                        chrome_path=REAL_CFT_EXE,
                        control_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/control",
                        tunnel_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/tunnel",
                        min_free_memory_mb=256,
                        cpu_soft_limit_percent=99.0,
                        heartbeat_interval_seconds=5.0,
                        allow_non_interactive=True,
                        local_api_token="local-sec-tok",
                    )
                    w_settings.ensure_directories()
                    cred = await enroll_with_control_plane(
                        api_base_url=api_srv.http_url,
                        enroll_token=tok_res.json()["enroll_token"],
                        node_name="sec-win",
                        credential_path=w_settings.credential_path,
                    )

                    # 1) Domain separation & Node Spoofing
                    assert (
                        await api.get(
                            "/api/v1/profiles", headers={"Authorization": f"Bearer {cred.node_credential}"}
                        )
                    ).status_code == 401
                    with pytest.raises(websockets.InvalidStatus):
                        async with websockets.connect(
                            f"{hub_srv.ws_url}/ws/v1/nodes/control",
                            additional_headers={"Authorization": f"Bearer {tok_adm}"},
                        ):
                            pass
                    checks.append(
                        (
                            "Credential Domain Separation & Node Spoofing",
                            "PASS",
                            "rbpn_ rejected on REST (401); rbp_ rejected on Node WS",
                        )
                    )

                    store = WorkerStore(w_settings.db_path)
                    mgr = InstanceManager(
                        w_settings,
                        store,
                        resource_sampler=lambda: (10.0, 8192),
                        session_detector=lambda: (1, "devman", True),
                    )
                    tunnels = TunnelManager(
                        tunnel_ws_url=w_settings.tunnel_ws_url, store=store, instance_manager=mgr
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

                    # 2) IDOR checks across Profiles, Leases, Captures, and Instances
                    prof = (await api.post("/api/v1/profiles", headers=hop1, json={"name": "sec-p"})).json()
                    lease = (
                        await api.post(
                            "/api/v1/leases/acquire", headers=hop1, json={"profile_id": prof["id"]}
                        )
                    ).json()
                    cfg.service.public_base_url = api_srv.http_url
                    tgs = (
                        await api.get(f"/api/v1/instances/{lease['instance_id']}/targets", headers=hop1)
                    ).json()
                    shot = (
                        await api.post(
                            f"/api/v1/instances/{lease['instance_id']}/targets/{tgs[0]['target_id']}/screenshots",
                            headers=hop1,
                            json={"format": "png", "full_page": False},
                        )
                    ).json()
                    assert (await api.get(f"/api/v1/profiles/{prof['id']}", headers=hop2)).status_code == 404
                    assert (await api.get(f"/api/v1/leases/{lease['id']}", headers=hop2)).status_code == 404
                    assert (await api.get(f"/api/v1/captures/{shot['id']}", headers=hop2)).status_code == 404
                    assert (
                        await api.get(f"/api/v1/captures/{shot['id']}/content", headers=hop2)
                    ).status_code == 404
                    assert (
                        await api.delete(f"/api/v1/instances/{lease['instance_id']}", headers=hop2)
                    ).status_code == 403
                    checks.append(
                        (
                            "Cross-User IDOR (Profile/Lease/Capture/Instance)",
                            "PASS",
                            "Unauthorized operator receives 404/403 with zero data leak",
                        )
                    )

                    # 3) Ticket Replay Rejection
                    cfg.service.public_base_url = hub_srv.http_url
                    cdp_url = (
                        await api.post(f"/api/v1/leases/{lease['id']}/connect-ticket", headers=hop1)
                    ).json()["cdp_url"]
                    async with websockets.connect(cdp_url):
                        pass
                    with pytest.raises(websockets.InvalidStatus):
                        async with websockets.connect(cdp_url):
                            pass
                    checks.append(
                        (
                            "CDP Connect Ticket Single-Use / Replay",
                            "PASS",
                            "Second connect with same ticket rejected at WS handshake",
                        )
                    )

                    # 4) Path Traversal Prevention
                    for bad_id in ("../escape", "..\\..\\Windows", "not-a-uuid", "a/b"):
                        with pytest.raises(UnsafePathError):
                            resolve_safe_subdir(w_settings.profiles_dir, bad_id)
                    checks.append(
                        (
                            "Profile Path Traversal & UUID Validation",
                            "PASS",
                            "Traversal and non-UUID profile IDs rejected",
                        )
                    )

                    # 5) Local API loopback & token enforcement (no unauthenticated remote exposure)
                    assert w_settings.local_api_host == "127.0.0.1"
                    local_app = create_local_diagnostic_app(w_settings, store, mgr)
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=local_app), base_url="http://127.0.0.1:8765"
                    ) as lc:
                        assert (await lc.get("/runtime")).status_code == 401
                        assert (
                            await lc.get("/runtime", headers={"Authorization": "Bearer local-sec-tok"})
                        ).status_code == 200
                    checks.append(
                        (
                            "Worker Loopback Binding & Local Token Auth",
                            "PASS",
                            "Worker local API bound strictly to 127.0.0.1 + requires Bearer token",
                        )
                    )

                    # 6) Structured Log Secret Redaction Scan
                    captured = capsys.readouterr()
                    all_logs = captured.out + "\n" + captured.err
                    assert tok_adm not in all_logs
                    assert tok_op1 not in all_logs
                    assert cred.node_credential not in all_logs
                    raw_ticket = cdp_url.split("ticket=", 1)[1]
                    assert raw_ticket not in all_logs
                    redacted_sample = redact_text(
                        f"Bearer {tok_adm} ticket={raw_ticket} cred={cred.node_credential}"
                    )
                    assert tok_adm not in redacted_sample and raw_ticket not in redacted_sample
                    checks.append(
                        (
                            "Structured Log Secret Redaction Scan",
                            "PASS",
                            "Zero plaintext API keys, node credentials, or tickets in emitted logs",
                        )
                    )

                    await api.delete(f"/api/v1/leases/{lease['id']}", headers=hop1)

                REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
                lines = [
                    "# RBP V1 Security Regression Report (Task 19.5)",
                    "",
                    f"Generated at: `{datetime.now(UTC).isoformat()}`",
                    "",
                    "| Security Check | Result | Details |",
                    "|---|---|---|",
                ]
                for name, res, det in checks:
                    lines.append(f"| {name} | {res} | {det} |")
                REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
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
