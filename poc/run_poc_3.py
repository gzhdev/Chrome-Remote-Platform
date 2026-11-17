"""PoC-3: Launch 4 CfT instances with isolated profiles, verify cookie isolation, dynamic ports, and CPU/RAM usage."""

from __future__ import annotations

import asyncio
import datetime as dt
import http.server
import json
import shutil
import socket
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import psutil
import websockets

from cft_launcher import LaunchedBrowser, launch_cft


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _CookieHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/set-cookie":
            qs = urllib.parse.parse_qs(parsed.query)
            val = qs.get("val", ["empty"])[0]
            body = json.dumps({"set": val}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", f"rbp_test={val}; Path=/")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/whoami":
            cookie = self.headers.get("Cookie", "")
            body = json.dumps({"cookie": cookie}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        return


async def cdp_navigate_and_read(ws_url: str, target_url: str) -> dict[str, Any]:
    async with websockets.connect(ws_url, proxy=None) as ws:
        req_id = 0

        async def call(method: str, params: dict[str, Any] | None = None, session_id: str | None = None) -> Any:
            nonlocal req_id
            req_id += 1
            cid = req_id
            msg: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
            if session_id:
                msg["sessionId"] = session_id
            await ws.send(json.dumps(msg))
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
                data = json.loads(raw)
                if data.get("id") == cid:
                    if "error" in data:
                        raise RuntimeError(f"CDP error for {method}: {data['error']}")
                    return data.get("result", {})

        targets = (await call("Target.getTargets"))["targetInfos"]
        page_target = next((t for t in targets if t["type"] == "page"), None)
        if page_target is None:
            created = await call("Target.createTarget", {"url": "about:blank"})
            tid = created["targetId"]
        else:
            tid = page_target["targetId"]

        sid = (await call("Target.attachToTarget", {"targetId": tid, "flatten": True}))["sessionId"]
        await call("Page.enable", {}, session_id=sid)
        await call("Runtime.enable", {}, session_id=sid)
        await call("Page.navigate", {"url": target_url}, session_id=sid)

        # Poll until document.readyState == 'complete' and expected URL is loaded
        for _ in range(40):
            ev = await call(
                "Runtime.evaluate",
                {"expression": "JSON.stringify({ready: document.readyState, href: location.href, text: document.body ? document.body.innerText : ''})", "returnByValue": True},
                session_id=sid,
            )
            val = json.loads(ev["result"]["value"])
            if val["ready"] == "complete" and target_url in val["href"]:
                return json.loads(val["text"])
            await asyncio.sleep(0.1)
        raise TimeoutError(f"Page did not finish loading {target_url}")


def measure_tree(pid: int) -> dict[str, Any]:
    proc = psutil.Process(pid)
    procs = [proc] + proc.children(recursive=True)
    rss_bytes = 0
    cpu_pct = 0.0
    for p in procs:
        try:
            p.cpu_percent(interval=None)
        except Exception:
            pass
    time.sleep(0.5)
    for p in procs:
        try:
            rss_bytes += p.memory_info().rss
            cpu_pct += p.cpu_percent(interval=None)
        except Exception:
            pass
    return {"proc_count": len(procs), "rss_mib": round(rss_bytes / (1024 * 1024), 1), "cpu_pct": round(cpu_pct, 1)}


async def main() -> None:
    poc_dir = Path(__file__).resolve().parent
    runtime_dir = poc_dir / ".runtime" / "poc3"
    shutil.rmtree(runtime_dir, ignore_errors=True)
    runtime_dir.mkdir(parents=True, exist_ok=True)

    http_port = free_port()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", http_port), _CookieHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    browsers: list[LaunchedBrowser] = []
    try:
        for i in range(1, 5):
            b = launch_cft(runtime_dir / f"profile-{i}")
            browsers.append(b)

        ports = [b.port for b in browsers]
        assert len(set(ports)) == 4, f"Port collision detected: {ports}"

        # Set cookies on instance 1 and 2
        await cdp_navigate_and_read(browsers[0].ws_url, f"http://127.0.0.1:{http_port}/set-cookie?val=user_alpha")
        await cdp_navigate_and_read(browsers[1].ws_url, f"http://127.0.0.1:{http_port}/set-cookie?val=user_beta")

        who = []
        for b in browsers:
            res = await cdp_navigate_and_read(b.ws_url, f"http://127.0.0.1:{http_port}/whoami")
            who.append(res["cookie"])

        assert who[0] == "rbp_test=user_alpha", f"Unexpected cookie on profile-1: {who[0]}"
        assert who[1] == "rbp_test=user_beta", f"Unexpected cookie on profile-2: {who[1]}"
        assert who[2] == "", f"Cookie leaked to profile-3: {who[2]}"
        assert who[3] == "", f"Cookie leaked to profile-4: {who[3]}"

        metrics = [measure_tree(b.process.pid) for b in browsers]
        total_rss = round(sum(m["rss_mib"] for m in metrics), 1)
        total_procs = sum(m["proc_count"] for m in metrics)

        now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")
        rows = "\n".join(
            f"| instance-{i+1} | {browsers[i].process.pid} | `127.0.0.1:{browsers[i].port}` | `{who[i] or '(none)'}` | {metrics[i]['proc_count']} | {metrics[i]['rss_mib']} MiB | {metrics[i]['cpu_pct']}% |"
            for i in range(4)
        )
        report = f"""# PoC-3 验证报告：同会话 4 实例独立 Profile、Cookie 隔离与资源占用

- **验证时间：** {now_str}
- **结论：** PASS
- **CfT 版本：** `{browsers[0].version}`

## 验证结果摘要

| 实例 | 主进程 PID | 动态 CDP 端口 | `/whoami` Cookie | 进程树数 | RSS 内存 | CPU% (采样) |
|---|---:|---|---|---:|---:|---:|
{rows}

- **动态端口冲突检查：** 4 个实例分配端口 `{ports}`，全部唯一且仅监听 `127.0.0.1`。
- **Cookie 隔离检查：** `instance-1` 持有 `rbp_test=user_alpha`，`instance-2` 持有 `rbp_test=user_beta`，`instance-3`/`instance-4` Cookie 为空，无串 Cookie 现象。
- **汇总资源占用：** 4 实例合计 {total_procs} 个子孙进程，总 RSS 约 **{total_rss} MiB**（本地 `about:blank`/轻量测试页基线）。
"""
        report_dir = poc_dir / "reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "poc-3.md").write_text(report, encoding="utf-8")
        print(f"PoC-3 PASSED: ports={ports}, cookies={who}, total_rss={total_rss} MiB")
    finally:
        srv.shutdown()
        for b in browsers:
            try:
                p = psutil.Process(b.process.pid)
                for c in p.children(recursive=True):
                    c.kill()
                p.kill()
            except Exception:
                pass
        await asyncio.sleep(0.5)
        shutil.rmtree(runtime_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
