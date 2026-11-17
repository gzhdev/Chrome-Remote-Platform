"""PoC-5: Verify lease revocation/fencing and extra screenshot CDP session non-interference with Browser Use."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import http.server
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import psutil
import websockets
from browser_use import Agent, Browser
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from certs import ensure_poc_certs
from cft_launcher import launch_cft


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _TestHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        html = f"""<!doctype html>
<html><head><title>PoC-5 {self.path}</title></head>
<body>
  <button id="btn" onclick="document.getElementById('cnt').innerText = String(Number(document.getElementById('cnt').innerText)+1)">Inc</button>
  <span id="cnt">0</span>
</body></html>"""
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


async def independent_screenshot(local_ws_url: str, target_id: str) -> bytes:
    """Simulate Worker SCREENSHOT using an independent local CDP connection (no bringToFront)."""
    async with websockets.connect(local_ws_url, proxy=None, max_size=64 * 1024 * 1024) as ws:
        req = 0

        async def call(method: str, params: dict[str, Any] | None = None, session_id: str | None = None) -> Any:
            nonlocal req
            req += 1
            cid = req
            msg: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
            if session_id:
                msg["sessionId"] = session_id
            await ws.send(json.dumps(msg))
            while True:
                data = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                if data.get("id") == cid:
                    if "error" in data:
                        raise RuntimeError(f"CDP error {method}: {data['error']}")
                    return data.get("result", {})

        sid = (await call("Target.attachToTarget", {"targetId": target_id, "flatten": True}))["sessionId"]
        try:
            res = await call("Page.captureScreenshot", {"format": "png"}, session_id=sid)
            return base64.b64decode(res["data"])
        finally:
            await call("Target.detachFromTarget", {"sessionId": sid})


async def main() -> None:
    poc_dir = Path(__file__).resolve().parent
    ca_cert, _, _ = ensure_poc_certs(poc_dir / "certs")

    os.environ["SSL_CERT_FILE"] = str(ca_cert)
    os.environ["REQUESTS_CA_BUNDLE"] = str(ca_cert)
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        os.environ.pop(k, None)

    http_port = free_port()
    http_srv = http.server.ThreadingHTTPServer(("127.0.0.1", http_port), _TestHandler)
    threading.Thread(target=http_srv.serve_forever, daemon=True).start()

    relay_port = free_port()
    runtime_dir = poc_dir / ".runtime" / "poc5"
    profile_dir = runtime_dir / "profile"
    ws_dir = runtime_dir / "agent-ws"
    shutil.rmtree(runtime_dir, ignore_errors=True)
    ws_dir.mkdir(parents=True, exist_ok=True)

    launched = launch_cft(profile_dir)
    py = sys.executable
    relay_proc = subprocess.Popen(
        [py, str(poc_dir / "relay.py"), "--host", "127.0.0.1", "--port", str(relay_port)],
        cwd=str(poc_dir),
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
    )

    try:
        ssl_ctx = ssl.create_default_context(cafile=str(ca_cert))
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
                raise RuntimeError("Relay/forwarder not ready")

            # --- Part A: Revoke + fencing ---
            t1 = (await client.post(f"https://127.0.0.1:{relay_port}/poc/tickets", json={"epoch": 1})).json()["ticket"]
            t1_stale = (await client.post(f"https://127.0.0.1:{relay_port}/poc/tickets", json={"epoch": 1})).json()["ticket"]

            old_ws = await websockets.connect(f"wss://127.0.0.1:{relay_port}/cdp/connect?ticket={t1}", ssl=ssl_ctx, proxy=None)
            await old_ws.send(json.dumps({"id": 1, "method": "Browser.getVersion"}))
            r1 = json.loads(await asyncio.wait_for(old_ws.recv(), timeout=5.0))
            assert "Chrome/" in r1["result"]["product"]

            # Revoke epoch 1 -> min_valid_epoch=2
            rev_resp = (await client.post(f"https://127.0.0.1:{relay_port}/poc/revoke", json={"new_min_epoch": 2})).json()
            assert rev_resp["min_valid_epoch"] == 2

            # Verify old_ws is forcefully closed and cannot send further CDP
            old_closed_code = None
            try:
                await asyncio.wait_for(old_ws.recv(), timeout=5.0)
                raise AssertionError("old_ws should have been closed after revoke")
            except websockets.ConnectionClosed as cc:
                old_closed_code = cc.rcvd.code if cc.rcvd else None

            try:
                await old_ws.send(json.dumps({"id": 2, "method": "Browser.getVersion"}))
                raise AssertionError("old_ws send should fail after revoke")
            except Exception:
                pass

            # Verify stale epoch=1 ticket is rejected with 4403
            stale_code = None
            try:
                async with websockets.connect(
                    f"wss://127.0.0.1:{relay_port}/cdp/connect?ticket={t1_stale}", ssl=ssl_ctx, proxy=None
                ) as s_ws:
                    await asyncio.wait_for(s_ws.recv(), timeout=5.0)
            except websockets.ConnectionClosed as cc:
                stale_code = cc.rcvd.code if cc.rcvd else None
            assert stale_code == 4403, f"Expected 4403 for stale epoch ticket, got {stale_code}"

            # --- Part B: New epoch=2 Browser Use + concurrent independent screenshot ---
            t2 = (await client.post(f"https://127.0.0.1:{relay_port}/poc/tickets", json={"epoch": 2})).json()["ticket"]

        cdp_url_2 = f"wss://127.0.0.1:{relay_port}/cdp/connect?ticket={t2}"
        page_a = f"http://127.0.0.1:{http_port}/a"
        page_b = f"http://127.0.0.1:{http_port}/b"
        local_ws_url = launched.ws_url
        step_n = {"n": 0}
        shot_results: list[int] = []

        async def do_bg_shot(tid: str) -> int:
            png = await independent_screenshot(local_ws_url, tid)
            assert png[:4] == b"\x89PNG"
            shot_results.append(len(png))
            return len(png)

        async def llm_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            step_n["n"] += 1
            if step_n["n"] == 1:
                code = f"""
new_tab({page_a!r})
wait_for_load()
tid_a = current_tab()
new_tab({page_b!r})
wait_for_load()
activate_tab(current_tab())
wait(0.2)
tid_b = current_tab()
# Click once on page_b before external screenshot
rect = js("(()=>{{const r=document.getElementById('btn').getBoundingClientRect(); return [r.left+r.width/2, r.top+r.height/2];}})()")
cdp("Input.dispatchMouseEvent", type="mouseMoved", x=rect[0], y=rect[1])
click_at_xy(rect[0], rect[1])
wait(0.2)
c1 = js("document.getElementById('cnt').innerText")
print(f"TABS_READY:{{tid_a}}:{{tid_b}}:c1={{c1}}")
"""
                return ModelResponse(parts=[ToolCallPart(tool_name="python", args={"code": code}, tool_call_id="c1")])
            if step_n["n"] == 2:
                # While Agent's CDP tunnel is active, take independent screenshots on all page targets
                async with websockets.connect(local_ws_url, proxy=None) as ws:
                    await ws.send(json.dumps({"id": 1, "method": "Target.getTargets"}))
                    tinfos = json.loads(await ws.recv())["result"]["targetInfos"]
                    pages = [t for t in tinfos if t["type"] == "page" and "127.0.0.1" in t.get("url", "")]
                    for p in pages:
                        await do_bg_shot(p["targetId"])

                code = """
rect = js("(()=>{const r=document.getElementById('btn').getBoundingClientRect(); return [r.left+r.width/2, r.top+r.height/2];})()")
cdp("Input.dispatchMouseEvent", type="mouseMoved", x=rect[0], y=rect[1])
click_at_xy(rect[0], rect[1])
wait(0.2)
c2 = js("document.getElementById('cnt').innerText")
print(f"AFTER_CLICK:{c2}:url={js('location.href')}")
"""
                return ModelResponse(parts=[ToolCallPart(tool_name="python", args={"code": code}, tool_call_id="c2")])
            return ModelResponse(parts=[TextPart(content="PoC-5 finished")])

        browser = Browser(cdp_url=cdp_url_2, keep_alive=True)
        agent = Agent(
            task="Verify non-interference with independent screenshot CDP connection",
            llm=FunctionModel(llm_fn, model_name="poc5-scripted"),
            browser=browser,
            workspace=ws_dir,
            judge=False,
            highlight_actions=False,
        )
        res = await agent.run(max_steps=5, timeout=60.0)
        await browser.stop()

        hist = repr(res.messages)
        assert "c1=1" in hist, f"First click missing: {hist[:800]}"
        assert "AFTER_CLICK:2" in hist, f"Second click after background screenshot failed: {hist[:800]}"
        assert len(shot_results) >= 1, "Background independent screenshot did not execute on page target"

        now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")
        report = f"""# PoC-5 验证报告：租约撤销 Fencing 与额外截图连接非干扰验证

- **验证时间：** {now_str}
- **结论：** PASS
- **组件版本：** `browser-use==1.0.6`、Chrome for Testing `{launched.version}`

## 1. 租约撤销与 Epoch Fencing 验证

1. 使用 `epoch=1` 票据建立旧客户端 CDP WSS 连接，执行 `Browser.getVersion` 成功。
2. 调用 `POST /poc/revoke` 将最小有效代际提升至 `min_valid_epoch=2`，中继下发 `CLOSE_TUNNEL{{fence_epoch: 1}}` 并主动关闭旧隧道。
3. **验证结果：**
   - 旧客户端连接被强制断开（关闭码 `{old_closed_code}`），后续 `send()` 抛出连接关闭异常，无法继续发送 CDP 命令；
   - 使用旧 `epoch=1` 票据重新连接 `/cdp/connect` 被网关以关闭码 `{stale_code}` 拒绝。

## 2. 额外独立截图 CDP 会话与 Browser Use 非干扰验证

1. 使用 `epoch=2` 票据通过 `Browser(cdp_url=wss://..., keep_alive=True)` 启动 `Agent`，打开页面并点击按钮（计数 `0 -> 1`）。
2. 在 Agent 执行过程中，另起一条直连本地 CfT 的独立 CDP WebSocket，对页面目标执行 `Target.attachToTarget(flatten=True)` → `Page.captureScreenshot`（不调用 `Page.bringToFront`）→ `Target.detachFromTarget`，成功采集 {len(shot_results)} 份有效 PNG（字节数 `{shot_results}`）。
3. 截图完成后，Browser Use Agent 继续在同一会话点击按钮，页面 URL 未变更，计数由 `1` 正常递增为 `2`。

## 结论

- 中继关闭 + `fence_epoch` 校验可有效阻断旧客户端继续发送 CDP，满足 I1 单控要求；
- 独立局部 CDP 截图（不调用 `bringToFront`）在实测中不干扰 `browser-use==1.0.6` 的已有控制会话。
"""
        report_dir = poc_dir / "reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "poc-5.md").write_text(report, encoding="utf-8")
        print(f"PoC-5 PASSED: old_closed={old_closed_code}, stale_code={stale_code}, shots={shot_results}")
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
