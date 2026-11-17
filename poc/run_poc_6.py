"""PoC-6: Test >=20 MiB CDP message, continuous screenshots, multi-tab, ping/pong, and reconnect (via Nginx TLS or direct TLS)."""

from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as dt
import http.server
import json
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import psutil
import websockets

from certs import ensure_poc_certs
from cft_launcher import launch_cft


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _BigDomHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        # Serve a ~21 MiB HTML document on /big
        if self.path.startswith("/big"):
            chunk = ("<span>" + ("A" * 1000) + "</span>\n") * 21000
            html = f"<!doctype html><html><head><title>Big DOM</title></head><body><div id='big'>{chunk}</div></body></html>"
        else:
            html = f"<!doctype html><html><head><title>Tab {self.path}</title></head><body><p id='t'>{self.path}</p></body></html>"
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


async def cdp_call(ws: Any, req_id: list[int], method: str, params: dict[str, Any] | None = None, session_id: str | None = None) -> Any:
    req_id[0] += 1
    cid = req_id[0]
    msg: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
    if session_id:
        msg["sessionId"] = session_id
    await ws.send(json.dumps(msg))
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout=60.0)
        data = json.loads(raw)
        if data.get("id") == cid:
            if "error" in data:
                raise RuntimeError(f"CDP error {method}: {data['error']}")
            return data.get("result", {})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-https", default=None, help="Existing Nginx TLS base URL, e.g. https://localhost:8443")
    parser.add_argument("--base-wss", default=None, help="Existing Nginx TLS WSS base URL, e.g. wss://localhost:8443")
    parser.add_argument("--docker-nginx", action="store_true", help="Spin up ephemeral Docker Nginx TLS container")
    parser.add_argument("--nginx-image", default=None, help="Docker image containing nginx (auto-detected if omitted)")
    args = parser.parse_args()

    poc_dir = Path(__file__).resolve().parent
    ca_cert, _, _ = ensure_poc_certs(poc_dir / "certs")
    ssl_ctx = ssl.create_default_context(cafile=str(ca_cert))

    http_port = free_port()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", http_port), _BigDomHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    runtime_dir = poc_dir / ".runtime" / "poc6"
    profile_dir = runtime_dir / "profile"
    shutil.rmtree(runtime_dir, ignore_errors=True)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    launched = launch_cft(profile_dir)

    relay_proc = None
    fwd_proc = None
    nginx_container_name: str | None = None
    nginx_logs = ""

    if args.base_https and args.base_wss:
        base_https = args.base_https.rstrip("/")
        base_wss = args.base_wss.rstrip("/")
        via_nginx = True
    elif args.docker_nginx:
        relay_port = free_port()
        nginx_port = free_port()
        base_https = f"https://localhost:{nginx_port}"
        base_wss = f"wss://localhost:{nginx_port}"
        via_nginx = True

        # Render nginx.conf pointing to host.docker.internal:<relay_port> and stdout access log
        conf_src = (poc_dir / "nginx.conf").read_text(encoding="utf-8")
        conf_rendered = (
            conf_src.replace("host.docker.internal:8080", f"host.docker.internal:{relay_port}")
            .replace("/var/log/nginx/access.log", "/dev/stdout")
        )
        nginx_conf_path = runtime_dir / "nginx.conf"
        nginx_conf_path.write_text(conf_rendered, encoding="utf-8")

        relay_proc = subprocess.Popen(
            [sys.executable, str(poc_dir / "relay.py"), "--host", "0.0.0.0", "--port", str(relay_port), "--no-tls"],
            cwd=str(poc_dir),
        )
        nginx_image = args.nginx_image
        if not nginx_image:
            for candidate in ("nginx:alpine", "nginx:latest", "dmp-frontend:latest"):
                chk = subprocess.run(["docker", "image", "inspect", candidate], capture_output=True, check=False)
                if chk.returncode == 0:
                    nginx_image = candidate
                    break
            nginx_image = nginx_image or "nginx:alpine"

        nginx_container_name = f"rbp-poc6-nginx-{nginx_port}"
        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                nginx_container_name,
                "-p",
                f"127.0.0.1:{nginx_port}:8443",
                "--add-host=host.docker.internal:host-gateway",
                "-v",
                f"{nginx_conf_path}:/etc/nginx/nginx.conf:ro",
                "-v",
                f"{poc_dir / 'certs'}:/etc/nginx/certs:ro",
                nginx_image,
                "nginx",
                "-g",
                "daemon off;",
            ],
            check=True,
        )
        fwd_proc = subprocess.Popen(
            [
                sys.executable,
                str(poc_dir / "node_forwarder.py"),
                "--relay-ws",
                base_wss,
                "--mode",
                "control",
                "--local-ws",
                launched.ws_url,
                "--ca-file",
                str(ca_cert),
            ],
            cwd=str(poc_dir),
        )
    else:
        relay_port = free_port()
        base_https = f"https://127.0.0.1:{relay_port}"
        base_wss = f"wss://127.0.0.1:{relay_port}"
        via_nginx = False
        relay_proc = subprocess.Popen(
            [sys.executable, str(poc_dir / "relay.py"), "--host", "127.0.0.1", "--port", str(relay_port)],
            cwd=str(poc_dir),
        )
        fwd_proc = subprocess.Popen(
            [
                sys.executable,
                str(poc_dir / "node_forwarder.py"),
                "--relay-ws",
                base_wss,
                "--mode",
                "control",
                "--local-ws",
                launched.ws_url,
                "--ca-file",
                str(ca_cert),
            ],
            cwd=str(poc_dir),
        )

    try:
        async with httpx.AsyncClient(verify=str(ca_cert), timeout=10.0, trust_env=False) as client:
            for _ in range(60):
                try:
                    r = await client.get(f"{base_https}/healthz")
                    if r.status_code == 200 and r.json().get("control_connected"):
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.25)
            else:
                raise RuntimeError("Relay not ready")

            t1 = (await client.post(f"{base_https}/poc/tickets")).json()["ticket"]

        req_id = [0]
        async with websockets.connect(
            f"{base_wss}/cdp/connect?ticket={t1}",
            ssl=ssl_ctx,
            max_size=64 * 1024 * 1024,
            proxy=None,
        ) as ws:
            # 1) Ping/Pong check
            pong_waiter = await ws.ping(b"rbp-poc6")
            await asyncio.wait_for(pong_waiter, timeout=5.0)

            # 2) Multi-tab creation
            t_big = (await cdp_call(ws, req_id, "Target.createTarget", {"url": f"http://127.0.0.1:{http_port}/big"}))["targetId"]
            t_tab2 = (await cdp_call(ws, req_id, "Target.createTarget", {"url": f"http://127.0.0.1:{http_port}/tab2"}))["targetId"]
            s_big = (await cdp_call(ws, req_id, "Target.attachToTarget", {"targetId": t_big, "flatten": True}))["sessionId"]
            await cdp_call(ws, req_id, "Page.enable", {}, session_id=s_big)
            await cdp_call(ws, req_id, "DOM.enable", {}, session_id=s_big)
            await asyncio.sleep(1.5)

            # 3) >=20 MiB DOM.getOuterHTML
            doc = await cdp_call(ws, req_id, "DOM.getDocument", {"depth": 1}, session_id=s_big)
            outer = await cdp_call(ws, req_id, "DOM.getOuterHTML", {"nodeId": doc["root"]["nodeId"]}, session_id=s_big)
            outer_bytes = len(outer["outerHTML"].encode("utf-8"))
            assert outer_bytes >= 20 * 1024 * 1024, f"Expected >=20 MiB DOM, got {outer_bytes}"

            # 4) Continuous screenshots (5x)
            shot_sizes: list[int] = []
            for _ in range(5):
                shot = await cdp_call(ws, req_id, "Page.captureScreenshot", {"format": "png"}, session_id=s_big)
                raw_png = base64.b64decode(shot["data"])
                assert raw_png[:4] == b"\x89PNG"
                shot_sizes.append(len(raw_png))

        # 5) Disconnect & reconnect with fresh ticket, verify browser & tabs survived
        async with httpx.AsyncClient(verify=str(ca_cert), timeout=10.0, trust_env=False) as client:
            t2 = (await client.post(f"{base_https}/poc/tickets")).json()["ticket"]
        async with websockets.connect(
            f"{base_wss}/cdp/connect?ticket={t2}",
            ssl=ssl_ctx,
            max_size=64 * 1024 * 1024,
            proxy=None,
        ) as ws2:
            targets = (await cdp_call(ws2, req_id, "Target.getTargets"))["targetInfos"]
            urls = [t.get("url", "") for t in targets if t["type"] == "page"]
            assert any("/big" in u for u in urls) and any("/tab2" in u for u in urls), f"Tabs lost after reconnect: {urls}"

        if nginx_container_name:
            res_logs = subprocess.run(
                ["docker", "logs", nginx_container_name],
                capture_output=True,
                text=True,
                check=False,
            )
            nginx_logs = res_logs.stdout + res_logs.stderr
            assert t1 not in nginx_logs and t2 not in nginx_logs, "Secret ticket leaked into Nginx logs!"
            assert "/cdp/connect" in nginx_logs, f"Expected /cdp/connect in Nginx logs: {nginx_logs}"

        mode_label = "Nginx TLS 反向代理" if via_nginx else "直连 TLS 中继（本地未启动 Nginx/Docker，Nginx 配置见 poc/nginx.conf）"
        now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")
        nginx_log_section = (
            f"\n## Nginx 访问日志脱敏检查\n\n```text\n{nginx_logs.strip()}\n```\n"
            if nginx_logs.strip()
            else ""
        )
        report = f"""# PoC-6 验证报告：长 CDP 消息、连续截图、多标签页、Ping/Pong 与断线重连

- **验证时间：** {now_str}
- **测试通道：** {mode_label}
- **结论：** {"PASS" if via_nginx else "PARTIAL (待经 Nginx TLS 实测复跑)"}
- **CfT 版本：** `{launched.version}`

## 测试项与结果

1. **WebSocket Ping/Pong：** 发送 `ping(b"rbp-poc6")` 在 5s 内收到 `pong`。
2. **多标签页：** 创建 `/big` 与 `/tab2` 两个页面目标均成功。
3. **长 CDP 消息（≥ 20 MiB）：** 调用 `DOM.getOuterHTML` 完整接收 `{outer_bytes}` 字节（`{outer_bytes / (1024 * 1024):.2f} MiB`）。
4. **连续截图：** 连续执行 5 次 `Page.captureScreenshot`，均返回有效 PNG（字节数 `{shot_sizes}`）。
5. **断线重连：** 主动断开第一条 CDP WSS 后，申请新票据重连 `/cdp/connect`，`Target.getTargets` 确认 `/big` 与 `/tab2` 均存活。
{nginx_log_section}"""
        report_dir = poc_dir / "reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "poc-6.md").write_text(report, encoding="utf-8")
        print(f"PoC-6 finished (via_nginx={via_nginx}): outer_bytes={outer_bytes}, shots={shot_sizes}")
    finally:
        srv.shutdown()
        if nginx_container_name:
            subprocess.run(["docker", "rm", "-f", nginx_container_name], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for p in (fwd_proc, relay_proc):
            if p is not None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
        if launched.process.poll() is None:
            launched.process.terminate()
            try:
                launched.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                launched.process.kill()
        await asyncio.sleep(0.5)
        shutil.rmtree(runtime_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
