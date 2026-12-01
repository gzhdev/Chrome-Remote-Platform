"""Live Docker Compose + Nginx TLS E2E verification (Tasks 12.8, 15.6, 18.1, 18.2)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest
from playwright.async_api import async_playwright
from rbp_sdk import RbpAsyncClient
from rbp_worker.config import WorkerSettings
from rbp_worker.control_client import ControlClient, build_ssl_context, enroll_with_control_plane
from rbp_worker.instance_manager import InstanceManager
from rbp_worker.store import WorkerStore
from rbp_worker.tunnel_manager import TunnelManager
from rbp_worker.win32_utils import kill_process_tree

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_CFT_EXE = REPO_ROOT / "poc" / ".cft" / "chrome-win64-157.0.8103.78" / "chrome-win64" / "chrome.exe"
CA_CERT = REPO_ROOT / "deploy" / "certs" / "ca.crt"


async def _run_cmd(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, check=check)


def _compose_running() -> bool:
    res = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(REPO_ROOT / "deploy" / "docker-compose.yml"),
            "ps",
            "--status",
            "running",
            "--services",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return False
    services = {line.strip() for line in res.stdout.splitlines() if line.strip()}
    return {"postgres", "rbp-api", "rbp-hub", "nginx"}.issubset(services)


@pytest.mark.asyncio
async def test_compose_nginx_tls_cdp_console_drain_and_redacted_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not _compose_running():
        pytest.skip("Central Docker Compose stack is not running")
    if not REAL_CFT_EXE.exists():
        pytest.skip(f"CfT binary missing at {REAL_CFT_EXE}")
    if not CA_CERT.exists():
        pytest.skip(f"CA cert missing at {CA_CERT}")
    if os.environ.get("RBP_RUN_COMPOSE_E2E") != "1":
        pytest.skip("Set RBP_RUN_COMPOSE_E2E=1 when testing live Compose stack")

    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", str(CA_CERT))

    compose_file = str(REPO_ROOT / "deploy" / "docker-compose.yml")

    # 1) Verify both rbp-api and rbp-hub /readyz return 200 inside internal Compose network
    for svc, port in (("rbp-api", 8000), ("rbp-hub", 8001)):
        probe_py = (
            f"import urllib.request; r = urllib.request.urlopen('http://127.0.0.1:{port}/readyz', "
            "timeout=3); print(r.status, r.read().decode())"
        )
        chk = await _run_cmd(
            ["docker", "compose", "-f", compose_file, "exec", "-T", svc, "python", "-c", probe_py],
        )
        assert "200" in chk.stdout and "ready" in chk.stdout

    # 2) Verify Nginx blocks /internal/* externally with 404
    base_https = "https://127.0.0.1:8443"
    async with httpx.AsyncClient(base_url=base_https, verify=str(CA_CERT), trust_env=False) as hc:
        r_int = await hc.get("/internal/v1/ping")
        assert r_int.status_code == 404

    # 3) Bootstrap initial admin via rbp-control CLI inside rbp-api container
    boot = await _run_cmd(
        [
            "docker",
            "compose",
            "-f",
            compose_file,
            "exec",
            "-T",
            "rbp-api",
            "rbp-control",
            "bootstrap-admin",
            "--name",
            "compose-admin",
            "--force",
            "--reason",
            "compose_e2e_verify",
        ],
    )
    adm_data = json.loads(boot.stdout)
    adm_key = str(adm_data["api_key"])

    # 4) Enroll local Windows Worker through Nginx HTTPS & connect WSS through Nginx TLS
    store: WorkerStore | None = None
    ctrl: ControlClient | None = None
    try:
        async with httpx.AsyncClient(base_url=base_https, verify=str(CA_CERT), trust_env=False) as hc:
            tok_res = await hc.post(
                "/api/v1/nodes/enroll-tokens",
                headers={"Authorization": f"Bearer {adm_key}"},
                json={"display_name": "compose-win-1"},
            )
            assert tok_res.status_code == 201
            enroll_tok = tok_res.json()["enroll_token"]

        w_settings = WorkerSettings(
            data_dir=tmp_path / "worker",
            chrome_path=REAL_CFT_EXE,
            public_base_url=base_https,
            control_ws_url="wss://127.0.0.1:8443/ws/v1/nodes/control",
            tunnel_ws_url="wss://127.0.0.1:8443/ws/v1/nodes/tunnel",
            ca_bundle_path=CA_CERT,
            min_free_memory_mb=256,
            cpu_soft_limit_percent=99.0,
            heartbeat_interval_seconds=5.0,
            allow_non_interactive=True,
        )
        w_settings.ensure_directories()
        cred = await enroll_with_control_plane(
            api_base_url=base_https,
            enroll_token=enroll_tok,
            node_name="compose-win-1",
            credential_path=w_settings.credential_path,
            ca_bundle_path=CA_CERT,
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
            ssl_context=build_ssl_context(CA_CERT),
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
        await ctrl.wait_ready(timeout_seconds=10.0)

        # 5) SDK client over HTTPS + CA bundle -> acquire -> WSS /cdp/connect via Nginx TLS -> Playwright
        async with RbpAsyncClient(base_url=base_https, api_key=adm_key, ca_bundle=str(CA_CERT)) as rbp:
            async with await rbp.acquire() as session:
                cdp_url = await session.cdp_url()
                assert cdp_url.startswith("wss://127.0.0.1:8443/cdp/connect?ticket=")

                async with async_playwright() as p:
                    # 12.8 Playwright over Nginx wss:// reverse proxy
                    b_cdp = await p.chromium.connect_over_cdp(cdp_url)
                    ctx_cdp = b_cdp.contexts[0] if b_cdp.contexts else await b_cdp.new_context()
                    pg_cdp = await ctx_cdp.new_page()
                    await pg_cdp.set_content("<h1 id='proxy'>NGINX_WSS_OK</h1>")
                    assert await pg_cdp.locator("#proxy").inner_text() == "NGINX_WSS_OK"
                    await pg_cdp.close()
                    await b_cdp.close()

                    # 15.6 Visit /console/ via Nginx HTTPS and perform a Drain operation
                    b_ui = await p.chromium.launch(executable_path=str(REAL_CFT_EXE), headless=True)
                    try:
                        ui_ctx = await b_ui.new_context(ignore_https_errors=True)
                        ui_page = await ui_ctx.new_page()
                        await ui_page.goto(f"{base_https}/console/login")
                        await ui_page.get_by_test_id("login-api-key").fill(adm_key)
                        await ui_page.get_by_test_id("login-submit").click()
                        await ui_page.get_by_test_id(f"drain-node-{cred.node_id}").wait_for()
                        await ui_page.get_by_test_id(f"drain-node-{cred.node_id}").click()
                        await ui_page.get_by_test_id(f"resume-node-{cred.node_id}").wait_for()
                        await ui_ctx.close()
                    finally:
                        await b_ui.close()

        # 6) Check Nginx access logs omit ?ticket= query params
        logs = await _run_cmd(
            ["docker", "compose", "-f", compose_file, "logs", "--tail", "100", "nginx"],
        )
        assert "ticket=" not in logs.stdout
    finally:
        if ctrl is not None:
            await ctrl.stop()
        if store is not None:
            for row in store.list_instances(active_only=True):
                if row.pid is not None:
                    kill_process_tree(row.pid)
            store.close()
