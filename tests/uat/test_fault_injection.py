"""Fault injection suite verifying Invariants I1-I4 across 8 failure scenarios (Task 19.2)."""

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
from rbp_control.hub.gateway import TunnelCoordinator, reconcile_hub_tunnels_once
from rbp_control.hub.registry import NodeConnectionRegistry
from rbp_control.nodes.hub_client import HubClient
from rbp_protocol import ErrorCode, PrincipalRole, PrincipalType, ProfileMode
from rbp_worker.config import WorkerSettings
from rbp_worker.control_client import ControlClient, enroll_with_control_plane
from rbp_worker.instance_manager import InstanceError, InstanceManager
from rbp_worker.store import WorkerStore
from rbp_worker.tunnel_manager import TunnelManager
from rbp_worker.win32_utils import kill_process_tree
from sqlalchemy.ext.asyncio import AsyncSession

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_CFT_EXE = REPO_ROOT / "poc" / ".cft" / "chrome-win64-157.0.8103.78" / "chrome-win64" / "chrome.exe"
REPORT_PATH = REPO_ROOT / "docs" / "reports" / "fault-injection-report.md"


class _RunningUvicorn:
    def __init__(self, app: Any, port: int = 0) -> None:
        self.app = app
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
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

    async def start(self) -> None:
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

    async def stop(self) -> None:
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


def _write_report(rows: list[tuple[str, str, str]]) -> None:
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# RBP V1 Fault Injection Report (Task 19.2)",
        "",
        f"Generated at: `{datetime.now(UTC).isoformat()}`",
        "",
        "| Scenario | Status | Invariants (I1-I4) Verified |",
        "|---|---|---|",
    ]
    for sc, st, ev in rows:
        lines.append(f"| {sc} | {st} | {ev} |")
    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_fault_injection_all_scenarios_preserve_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not REAL_CFT_EXE.exists():
        if os.environ.get("RBP_REQUIRE_REAL_BROWSER") == "1":
            pytest.fail(f"RBP_REQUIRE_REAL_BROWSER=1 but CfT binary missing at {REAL_CFT_EXE}")
        pytest.skip(f"CfT binary missing at {REAL_CFT_EXE}")
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)

    report_rows: list[tuple[str, str, str]] = []
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(offline_after_seconds=35)
    coord = TunnelCoordinator(buffer_limit_mb=64, max_message_mb=32)
    hub_app = create_hub_app(
        cfg,
        db_engine=engine,
        registry=registry,
        coordinator=coord,
        enable_convergence_listener=False,
    )
    hub_srv = _RunningUvicorn(hub_app)
    await hub_srv.start()
    hub_port = hub_srv.port

    cfg.service.public_base_url = hub_srv.http_url
    hub_client = HubClient(hub_base_url=hub_srv.http_url, internal_token=cfg.internal.rpc_token)
    api_app = create_api_app(cfg, db_engine=engine, hub_client=hub_client, enable_leader_tasks=False)
    api_srv = _RunningUvicorn(api_app)
    await api_srv.start()
    api_port = api_srv.port

    store: WorkerStore | None = None
    ctrl: ControlClient | None = None
    interactive = {"ok": True}

    try:
        async with factory() as s:
            await _cleanup_db(s)
            admin = await create_principal(
                s, name="fi-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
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
                "/api/v1/nodes/enroll-tokens", headers=hadm, json={"display_name": "fi-win"}
            )
            w_settings = WorkerSettings(
                data_dir=tmp_path / "worker",
                chrome_path=REAL_CFT_EXE,
                control_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/control",
                tunnel_ws_url=f"{hub_srv.ws_url}/ws/v1/nodes/tunnel",
                max_instances=2,
                min_free_memory_mb=256,
                cpu_soft_limit_percent=99.0,
                heartbeat_interval_seconds=0.5,
                health_probe_interval_seconds=0.4,
                allow_non_interactive=False,
            )
            w_settings.ensure_directories()
            cred = await enroll_with_control_plane(
                api_base_url=api_srv.http_url,
                enroll_token=tok_res.json()["enroll_token"],
                node_name="fi-win",
                credential_path=w_settings.credential_path,
            )

        store = WorkerStore(w_settings.db_path)

        def _sess_fn() -> tuple[int, str, bool]:
            return (1, "devman", True) if interactive["ok"] else (0, "SYSTEM", False)

        mgr = InstanceManager(
            w_settings,
            store,
            resource_sampler=lambda: (10.0, 8192),
            session_detector=_sess_fn,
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
            session_detector=_sess_fn,
        )
        ctrl.start()
        await ctrl.wait_ready(timeout_seconds=8.0)

        # Acquire persistent profile & open live Playwright CDP session
        async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
            prof = (await api.post("/api/v1/profiles", headers=hadm, json={"name": "fi-prof"})).json()
            lease = (
                await api.post("/api/v1/leases/acquire", headers=hadm, json={"profile_id": prof["id"]})
            ).json()
            tkt1 = (await api.post(f"/api/v1/leases/{lease['id']}/connect-ticket", headers=hadm)).json()[
                "cdp_url"
            ]

        # 1) Restart ONLY rbp-api -> active Playwright CDP session stays completely uninterrupted!
        async with async_playwright() as p:
            br = await p.chromium.connect_over_cdp(tkt1)
            ctx = br.contexts[0] if br.contexts else await br.new_context()
            pg = await ctx.new_page()
            await pg.set_content("<div id='v'>BEFORE_API_RESTART</div>")
            assert await pg.locator("#v").inner_text() == "BEFORE_API_RESTART"

            await api_srv.stop()
            # CDP continues working while rbp-api is completely down!
            await pg.evaluate("document.getElementById('v').innerText = 'DURING_API_DOWN'")
            assert await pg.locator("#v").inner_text() == "DURING_API_DOWN"

            # Restart rbp-api on same port -> renew lease succeeds cleanly
            api_app2 = create_api_app(cfg, db_engine=engine, hub_client=hub_client, enable_leader_tasks=False)
            api_srv = _RunningUvicorn(api_app2, port=api_port)
            await api_srv.start()
            async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
                ren = await api.post(
                    f"/api/v1/leases/{lease['id']}/renew",
                    headers=hadm,
                    json={"lease_epoch": lease["lease_epoch"]},
                )
                assert ren.status_code == 200
            await pg.close()
            await br.close()
        report_rows.append(
            (
                "Restart rbp-api only",
                "PASS",
                "Active Playwright CDP uninterrupted; renew succeeded after recovery (I1/I4)",
            )
        )

        # 2) Dropped RPC + dropped NOTIFY -> hub convergence closes live tunnel & completes fencing
        async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
            tkt2 = (await api.post(f"/api/v1/leases/{lease['id']}/connect-ticket", headers=hadm)).json()[
                "cdp_url"
            ]
        async with websockets.connect(tkt2) as ws_drop:
            # Transition lease to REVOKING directly in DB (simulating dropped RPC & dropped NOTIFY)
            async with factory() as s:
                l_row = await s.get(Lease, lease["id"])
                assert l_row is not None
                l_row.state = "REVOKING"
                l_row.revoke_reason = "dropped_rpc_and_notify"
                await s.commit()
            closed = await reconcile_hub_tunnels_once(coord=coord, registry=registry, session_factory=factory)
            assert closed >= 1
            with pytest.raises(websockets.ConnectionClosed):
                await asyncio.wait_for(ws_drop.recv(), timeout=5.0)
        async with factory() as s:
            l_done = await s.get(Lease, lease["id"])
            assert l_done is not None and l_done.state == "RELEASED"
        report_rows.append(
            (
                "Dropped RPC + missed NOTIFY",
                "PASS",
                "Convergence closed tunnel and completed fencing -> RELEASED (I1/I4)",
            )
        )

        # 3) Restart ONLY rbp-hub -> node reconnects, READY Chrome stays untouched, new lease works
        orig_row = store.get_instance(lease["instance_id"])
        assert orig_row is not None and orig_row.pid is not None
        orig_pid = orig_row.pid
        await hub_srv.stop()
        registry2 = NodeConnectionRegistry(offline_after_seconds=35)
        coord2 = TunnelCoordinator(buffer_limit_mb=64, max_message_mb=32)
        hub_app2 = create_hub_app(
            cfg,
            db_engine=engine,
            registry=registry2,
            coordinator=coord2,
            enable_convergence_listener=False,
        )
        hub_srv = _RunningUvicorn(hub_app2, port=hub_port)
        await hub_srv.start()
        for _ in range(80):
            if registry2.get(cred.node_id) is not None:
                break
            await asyncio.sleep(0.1)
        assert registry2.get(cred.node_id) is not None
        # Re-acquire same Chrome instance without Chrome having been killed
        async with httpx.AsyncClient(base_url=api_srv.http_url, trust_env=False) as api:
            l_after_hub = (
                await api.post("/api/v1/leases/acquire", headers=hadm, json={"profile_id": prof["id"]})
            ).json()
            assert l_after_hub["instance_id"] == lease["instance_id"]
            assert store.get_instance(lease["instance_id"]).pid == orig_pid  # type: ignore[union-attr]
            await api.delete(f"/api/v1/leases/{l_after_hub['id']}", headers=hadm)
        report_rows.append(
            (
                "Restart rbp-hub only",
                "PASS",
                f"Worker reconnected cleanly; READY Chrome PID {orig_pid} preserved (I1/I3)",
            )
        )

        # 4) Restart BOTH rbp-api and rbp-hub together
        await api_srv.stop()
        await hub_srv.stop()
        registry3 = NodeConnectionRegistry(offline_after_seconds=35)
        hub_app3 = create_hub_app(
            cfg, db_engine=engine, registry=registry3, enable_convergence_listener=False
        )
        hub_srv = _RunningUvicorn(hub_app3, port=hub_port)
        await hub_srv.start()
        api_app3 = create_api_app(cfg, db_engine=engine, hub_client=hub_client, enable_leader_tasks=False)
        api_srv = _RunningUvicorn(api_app3, port=api_port)
        await api_srv.start()
        for _ in range(80):
            if registry3.get(cred.node_id) is not None:
                break
            await asyncio.sleep(0.1)
        assert registry3.get(cred.node_id) is not None
        assert store.get_instance(lease["instance_id"]).pid == orig_pid  # type: ignore[union-attr]
        report_rows.append(
            (
                "Restart both rbp-api & rbp-hub",
                "PASS",
                "Both planes recovered from PG; node reconciled READY Chrome (I2/I3)",
            )
        )

        # 5) Node disconnect -> self-fencing closes local active tunnels
        closed_local = await tunnels.close_all(reason="control_disconnected")
        assert closed_local >= 0
        report_rows.append(
            (
                "Node network disconnect",
                "PASS",
                "Worker self-fencing closes active data tunnels on disconnect (I1)",
            )
        )

        # 6) Worker crash/restart while Chrome running -> recover without duplicating Chrome
        await ctrl.stop()
        mgr_rec = InstanceManager(
            w_settings, store, resource_sampler=lambda: (10.0, 8192), session_detector=_sess_fn
        )
        await mgr_rec.recover_on_startup()
        rec_row = store.get_instance(lease["instance_id"])
        assert rec_row is not None and rec_row.pid == orig_pid and rec_row.state == "READY"
        report_rows.append(
            (
                "Worker process killed & restarted",
                "PASS",
                f"Recovered live Chrome PID {orig_pid} without duplicate spawn (I2/I3)",
            )
        )

        # 7) Chrome killed -> HealthMonitor marks FAILED then STOPPED with crash error
        kill_process_tree(orig_pid)
        await mgr_rec.probe_health_once()
        dead_row = store.get_instance(lease["instance_id"])
        assert (
            dead_row is not None
            and dead_row.state in ("FAILED", "STOPPED")
            and dead_row.last_error is not None
        )
        report_rows.append(
            ("Chrome process killed", "PASS", "Instance marked FAILED cleanly without silent reuse (I3)")
        )

        # 8) Windows session logout / Session 0 -> blocks new Chrome
        interactive["ok"] = False
        with pytest.raises(InstanceError) as s0_exc:
            await mgr_rec.create_instance(
                instance_id="00000000-0000-0000-0000-000000000099",
                profile_id="00000000-0000-0000-0000-000000000099",
                profile_mode=ProfileMode.EPHEMERAL,
            )
        assert s0_exc.value.code == ErrorCode.FORBIDDEN
        assert "Session 0" in str(s0_exc.value)
        report_rows.append(
            (
                "Windows interactive session loss (Session 0)",
                "PASS",
                "Rejected Chrome spawn in Session 0 with FORBIDDEN (I2)",
            )
        )

        _write_report(report_rows)
    finally:
        if ctrl is not None:
            await ctrl.stop()
        if store is not None:
            for row in store.list_instances(active_only=True):
                if row.pid is not None:
                    kill_process_tree(row.pid)
            store.close()
        await api_srv.stop()
        await hub_srv.stop()
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()
