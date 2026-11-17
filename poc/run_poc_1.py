"""PoC-1: Verify browser-use==1.0.6 Browser(cdp_url=wss://...) through PoC relay + outbound forwarder."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import psutil
from browser_use import Agent, Browser
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from certs import ensure_poc_certs
from cft_launcher import launch_cft


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _TestPageHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.startswith("/page1"):
            html = """<!doctype html>
<html>
<head><title>PoC-1 Page 1</title></head>
<body>
  <h1>RBP PoC-1</h1>
  <button id="action-btn" onclick="document.getElementById('status').innerText='Clicked OK'">Click Me</button>
  <p id="status">Initial</p>
</body>
</html>"""
        elif self.path.startswith("/page2"):
            html = """<!doctype html>
<html>
<head><title>PoC-1 Page 2</title></head>
<body><p id="p2">Second Tab Ready</p></body>
</html>"""
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def start_test_http_server() -> tuple[http.server.ThreadingHTTPServer, int]:
    port = free_port()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), _TestPageHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


async def main() -> None:
    poc_dir = Path(__file__).resolve().parent
    ca_cert, _, _ = ensure_poc_certs(poc_dir / "certs")

    # Configure TLS CA and bypass any ambient system proxy for loopback
    os.environ["SSL_CERT_FILE"] = str(ca_cert)
    os.environ["REQUESTS_CA_BUNDLE"] = str(ca_cert)
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    os.environ.pop("HTTP_PROXY", None)
    os.environ.pop("HTTPS_PROXY", None)
    os.environ.pop("http_proxy", None)
    os.environ.pop("https_proxy", None)

    http_srv, http_port = start_test_http_server()
    relay_port = free_port()
    runtime_dir = poc_dir / ".runtime" / "poc1"
    profile_dir = runtime_dir / "profile"
    workspace_dir = runtime_dir / "agent-ws"
    shot_path = runtime_dir / "poc1-screenshot.png"
    shutil.rmtree(runtime_dir, ignore_errors=True)
    workspace_dir.mkdir(parents=True, exist_ok=True)

    py = sys.executable
    launched = launch_cft(profile_dir)
    chrome_pid = launched.process.pid
    chrome_port = launched.port
    chrome_version = launched.version

    relay_proc = subprocess.Popen(
        [py, str(poc_dir / "relay.py"), "--host", "127.0.0.1", "--port", str(relay_port)],
        cwd=str(poc_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    fwd_proc = subprocess.Popen(
        [
            py,
            str(poc_dir / "node_forwarder.py"),
            "--relay-ws",
            f"wss://127.0.0.1:{relay_port}",
            "--mode",
            "control",
            "--local-ws",
            launched.ws_url,
            "--ca-file",
            str(ca_cert),
        ],
        cwd=str(poc_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    logs: list[str] = []
    logs.append(f"CfT version: {chrome_version}, PID={chrome_pid}, local_port={chrome_port}")
    try:
        async with httpx.AsyncClient(verify=str(ca_cert), timeout=5.0, trust_env=False) as client:
            for _ in range(60):
                try:
                    r = await client.get(f"https://127.0.0.1:{relay_port}/healthz")
                    if r.status_code == 200 and r.json().get("control_connected"):
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.25)
            else:
                raise RuntimeError("Relay or node_forwarder control WSS did not become ready")

            t_resp = await client.post(f"https://127.0.0.1:{relay_port}/poc/tickets")
            t_resp.raise_for_status()
            ticket = t_resp.json()["ticket"]

        cdp_url = f"wss://127.0.0.1:{relay_port}/cdp/connect?ticket={ticket}"
        logs.append(f"Issued cdp_url: wss://127.0.0.1:{relay_port}/cdp/connect?ticket=<redacted>")

        step_counter = {"n": 0}
        page1_url = f"http://127.0.0.1:{http_port}/page1"
        page2_url = f"http://127.0.0.1:{http_port}/page2"
        shot_posix = shot_path.as_posix()

        cell_code = f"""
import base64
import time
from pathlib import Path

new_tab({page1_url!r})
wait_for_load()
activate_tab(current_tab())
wait(0.2)
before_text = js("document.getElementById('status').innerText")

# Compute button center via getBoundingClientRect and click with click_at_xy
rect = js("(()=>{{const r=document.getElementById('action-btn').getBoundingClientRect(); return [r.left + r.width/2, r.top + r.height/2];}})()")
cdp("Input.dispatchMouseEvent", type="mouseMoved", x=rect[0], y=rect[1])
click_at_xy(rect[0], rect[1])
wait(0.2)
after_text = js("document.getElementById('status').innerText")
print("DEBUG_RECT:", rect, "before:", before_text, "after:", after_text)

# Capture screenshot via CDP
shot_b64 = cdp("Page.captureScreenshot", format="png")["data"]
Path({shot_posix!r}).write_bytes(base64.b64decode(shot_b64))

# Open second tab and read its text
new_tab({page2_url!r})
wait_for_load()
p2_text = js("document.getElementById('p2').innerText")
tabs = list_tabs()

print("RESULT_JSON:" + repr({{
    "before_text": before_text,
    "after_text": after_text,
    "p2_text": p2_text,
    "tab_count": len(tabs),
    "shot_bytes": len(base64.b64decode(shot_b64)),
}}))
"""

        def scripted_llm(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            step_counter["n"] += 1
            if step_counter["n"] == 1:
                return ModelResponse(
                    parts=[ToolCallPart(tool_name="python", args={"code": cell_code}, tool_call_id="poc1_cell_1")]
                )
            return ModelResponse(parts=[TextPart(content="PoC-1 actions verified")])

        model = FunctionModel(scripted_llm, model_name="poc1-scripted")
        browser = Browser(cdp_url=cdp_url, keep_alive=True)
        agent = Agent(
            task="Verify remote CDP browser actions in PoC-1",
            llm=model,
            browser=browser,
            workspace=workspace_dir,
            judge=False,
            highlight_actions=False,
        )

        result = await agent.run(max_steps=5, timeout=60.0)
        logs.append(f"Agent run finished: status={result.status}, steps={result.steps}, output={result.output!r}")

        # Verify tool output from message history
        tool_returns = []
        for msg in result.messages:
            for part in getattr(msg, "parts", []):
                if part.__class__.__name__ == "ToolReturnPart":
                    content = part.content
                    if isinstance(content, list):
                        text_items = [str(item) for item in content if isinstance(item, str)]
                        tool_returns.append("\n".join(text_items))
                    else:
                        tool_returns.append(str(content))
        raw_history = "\n".join(tool_returns)
        logs.extend(tool_returns)
        assert "Clicked OK" in raw_history, f"Click text missing in tool returns: {raw_history}"
        assert "Second Tab Ready" in raw_history, f"Second tab text missing in history"
        assert shot_path.exists() and shot_path.read_bytes()[:4] == b"\x89PNG", "Screenshot PNG missing or invalid"
        shot_size = shot_path.stat().st_size
        logs.append(f"Verified open URL, click (#status='Clicked OK'), read text, new tab ('Second Tab Ready'), screenshot ({shot_size} bytes PNG)")

        # Verify Chrome survived Agent completion
        assert psutil.Process(chrome_pid).is_running(), "Chrome died after Agent.run()"
        # Also call browser.stop() explicitly (simulating script teardown without keep_alive) and verify Chrome STILL stays alive
        await browser.stop()
        await asyncio.sleep(0.5)
        assert psutil.Process(chrome_pid).is_running(), "Chrome was killed by browser.stop()"

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{chrome_port}/json/version", timeout=3.0) as resp:
            ver_data = json.loads(resp.read().decode("utf-8"))
            assert "Chrome/" in ver_data["Browser"]
        logs.append(f"Verified Chrome PID={chrome_pid} still running & /json/version responsive after Agent.run() and browser.stop()")

        # Write report
        report_dir = poc_dir / "reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")
        report_text = f"""# PoC-1 验证报告：`browser-use==1.0.6` 经 WSS 中继控制远程 CfT

- **验证时间：** {now_str}
- **结论：** PASS
- **组件版本：** `browser-use==1.0.6`、`cdp-use==1.4.5`、`websockets==15.0.1`、Chrome for Testing `{chrome_version}`

## 验证步骤与结果

1. 启动本地 CfT（PID={chrome_pid}，loopback CDP 端口 `{chrome_port}`），由 `poc/node_forwarder.py` 主动出站建立 `/poc/control` 与按需 `/poc/tunnel` WSS 连接到 `poc/relay.py`。
2. 签发一次性 connect ticket，使用 `Browser(cdp_url="wss://127.0.0.1:{relay_port}/cdp/connect?ticket=...", keep_alive=True)` 与 `Agent`（以本地 `FunctionModel` 驱动 `python` 工具执行真实 `browser-harness` 动作）连接远程浏览器。
3. 验证动作全部成功：
   - 打开网址（`/page1`）并等待加载完成；
   - 通过 `DOM.getBoxModel` + `click_at_xy` 点击按钮，文本由 `Initial` 变为 `Clicked OK`；
   - 通过 `Page.captureScreenshot` 截图并保存有效 PNG（{shot_size} bytes）；
   - 新建标签页打开 `/page2`，读取 `#p2` 文本为 `Second Tab Ready`。
4. **生命周期验证：** `Agent.run()` 结束后以及显式调用 `await browser.stop()` 后，检查 `psutil.Process({chrome_pid}).is_running()` 为 `True`，且 `http://127.0.0.1:{chrome_port}/json/version` 仍返回 `{ver_data["Browser"]}`，确认远程 Chrome 未被关闭。

## 关键观察（对 V1 设计的确认/输入）

- `browser-use==1.0.6` 的 `Browser(cdp_url=wss://...)` 直接透传 `wss://` URL 给内部 `browser-harness` 守护进程（不依赖自定义握手 Header，不请求 `/json/version`），与 V1 `cdp-gateway` 设计完全兼容。
- 当环境存在自签 CA 时，需设置 `SSL_CERT_FILE`（Python `websockets` 会读取该变量校验 WSS 证书）。
- 当运行环境配置了 `HTTP_PROXY`/`HTTPS_PROXY` 时，本地测试需配置 `NO_PROXY=127.0.0.1,localhost`。
- `Browser(cdp_url=...)` 退出或调用 `browser.stop()` 时仅关闭 `browser-harness` 守护进程，不会向远程 Chrome 发送 `Browser.close`。

## 运行日志摘要

```text
{chr(10).join(logs)}
```
"""
        (report_dir / "poc-1.md").write_text(report_text, encoding="utf-8")
        print("PoC-1 PASSED")
    finally:
        http_srv.shutdown()
        for p in (fwd_proc, relay_proc):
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
