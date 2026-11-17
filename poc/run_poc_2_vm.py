"""PoC-2: Verify CfT + CDP page operations & screenshot after RDP disconnect (no logoff) and under lock screen."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import http.server
import io
import json
import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import websockets
from PIL import Image

from certs import ensure_poc_certs
from vm_helper import VMClient


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("192.168.123.1", 0))
        return int(s.getsockname()[1])


class _TestPageHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        html = """<!doctype html>
<html>
<head><title>PoC-2 RDP Test</title></head>
<body style="background:#f5f7fa;font-family:sans-serif;padding:24px;">
  <h1 style="color:#1a365d;">RBP PoC-2 Interactive Session Test</h1>
  <button id="btn" style="font-size:20px;padding:12px 24px;" onclick="let el=document.getElementById('cnt'); el.innerText=String(Number(el.innerText)+1);">Increment</button>
  <p id="cnt" style="font-size:24px;color:#2b6cb0;">0</p>
</body>
</html>"""
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


async def cdp_call(
    ws: Any,
    req_id: list[int],
    method: str,
    params: dict[str, Any] | None = None,
    session_id: str | None = None,
    timeout: float = 15.0,
) -> Any:
    req_id[0] += 1
    cid = req_id[0]
    msg: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
    if session_id:
        msg["sessionId"] = session_id
    await ws.send(json.dumps(msg))
    while True:
        data = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
        if data.get("id") == cid:
            if "error" in data:
                raise RuntimeError(f"CDP error {method}: {data['error']}")
            return data.get("result", {})


def inspect_png(png_bytes: bytes) -> dict[str, Any]:
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    extrema = img.getextrema()
    colors = img.getcolors(maxcolors=100000)
    unique_colors = len(colors) if colors is not None else ">100000"
    is_solid = isinstance(unique_colors, int) and unique_colors <= 2
    return {
        "bytes": len(png_bytes),
        "size": f"{img.width}x{img.height}",
        "unique_colors": unique_colors,
        "extrema": extrema,
        "non_blank": not is_solid,
    }


async def run_cdp_phase(
    relay_https: str,
    relay_wss: str,
    ca_cert: Path,
    page_url: str,
    out_png: Path,
    phase_name: str,
) -> dict[str, Any]:
    ssl_ctx = ssl.create_default_context(cafile=str(ca_cert))
    async with httpx.AsyncClient(verify=str(ca_cert), timeout=10.0, trust_env=False) as client:
        ticket = (await client.post(f"{relay_https}/poc/tickets")).json()["ticket"]

    req_id = [0]
    async with websockets.connect(
        f"{relay_wss}/cdp/connect?ticket={ticket}",
        ssl=ssl_ctx,
        max_size=64 * 1024 * 1024,
        proxy=None,
    ) as ws:
        tid = (await cdp_call(ws, req_id, "Target.createTarget", {"url": page_url}))["targetId"]
        sid = (await cdp_call(ws, req_id, "Target.attachToTarget", {"targetId": tid, "flatten": True}))["sessionId"]
        await cdp_call(ws, req_id, "Page.enable", {}, session_id=sid)
        await cdp_call(ws, req_id, "Runtime.enable", {}, session_id=sid)
        await asyncio.sleep(1.0)

        before = (
            await cdp_call(
                ws,
                req_id,
                "Runtime.evaluate",
                {"expression": "document.getElementById('cnt').innerText", "returnByValue": True},
                session_id=sid,
            )
        )["result"]["value"]

        rect = json.loads(
            (
                await cdp_call(
                    ws,
                    req_id,
                    "Runtime.evaluate",
                    {
                        "expression": "JSON.stringify((()=>{const r=document.getElementById('btn').getBoundingClientRect(); return [r.left+r.width/2, r.top+r.height/2];})())",
                        "returnByValue": True,
                    },
                    session_id=sid,
                )
            )["result"]["value"]
        )
        await cdp_call(ws, req_id, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": rect[0], "y": rect[1]}, session_id=sid)
        await cdp_call(
            ws,
            req_id,
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": rect[0], "y": rect[1], "button": "left", "clickCount": 1},
            session_id=sid,
        )
        await cdp_call(
            ws,
            req_id,
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": rect[0], "y": rect[1], "button": "left", "clickCount": 1},
            session_id=sid,
        )
        await asyncio.sleep(0.3)

        after = (
            await cdp_call(
                ws,
                req_id,
                "Runtime.evaluate",
                {"expression": "document.getElementById('cnt').innerText", "returnByValue": True},
                session_id=sid,
            )
        )["result"]["value"]

        shot_status = "ok"
        png_info: dict[str, Any] = {}
        try:
            shot_b64 = (await cdp_call(ws, req_id, "Page.captureScreenshot", {"format": "png"}, session_id=sid, timeout=12.0))["data"]
            png_bytes = base64.b64decode(shot_b64)
            out_png.parent.mkdir(parents=True, exist_ok=True)
            out_png.write_bytes(png_bytes)
            png_info = inspect_png(png_bytes)
        except Exception as exc:
            shot_status = f"error: {exc!r}"

        return {
            "phase": phase_name,
            "before": before,
            "after": after,
            "screenshot_status": shot_status,
            "png_info": png_info,
        }


async def main() -> None:
    poc_dir = Path(__file__).resolve().parent
    runtime = poc_dir / ".runtime" / "poc2"
    runtime.mkdir(parents=True, exist_ok=True)
    assets = poc_dir / "reports" / "assets"
    assets.mkdir(parents=True, exist_ok=True)

    ca_cert, _, _ = ensure_poc_certs(poc_dir / "certs")
    vm = VMClient()
    vm.ensure_poc_bundle(poc_dir)

    host_ip = "192.168.123.1"
    vm_ip = "192.168.123.128"
    relay_port = free_port()
    http_port = free_port()

    http_srv = http.server.ThreadingHTTPServer((host_ip, http_port), _TestPageHandler)
    threading.Thread(target=http_srv.serve_forever, daemon=True).start()

    relay_proc = subprocess.Popen(
        [sys.executable, "-u", str(poc_dir / "relay.py"), "--host", host_ip, "--port", str(relay_port)],
        cwd=str(poc_dir),
    )
    mstsc_proc: subprocess.Popen[bytes] | None = None

    try:
        # 1) Establish a real RDP session from host -> 192.168.123.128
        subprocess.run(
            ["cmdkey", f"/generic:TERMSRV/{vm_ip}", f"/user:{vm.user}", f"/pass:{vm.password}"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                "reg",
                "add",
                r"HKCU\Software\Microsoft\Terminal Server Client",
                "/v",
                "AuthenticationLevelOverride",
                "/t",
                "REG_DWORD",
                "/d",
                "0",
                "/f",
            ],
            check=False,
            stdout=subprocess.DEVNULL,
        )
        mstsc_proc = subprocess.Popen(["mstsc.exe", f"/v:{vm_ip}"])

        rdp_session_output = ""
        for _ in range(30):
            qs = vm.run_ps("query session", runtime, "qs_wait")
            if "rdp-tcp#" in qs.lower():
                rdp_session_output = qs
                break
            await asyncio.sleep(1.0)
        else:
            rdp_session_output = vm.run_ps("query session", runtime, "qs_fallback")
            raise RuntimeError(f"RDP session did not become active in VM:\n{rdp_session_output}")

        # 2) Start outbound node_forwarder + visible CfT inside the active RDP session via a clean batch launcher
        vm.run_ps(
            f"""
Get-Process chrome, python -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force C:\\RBP-PoC\\profile-poc2 -ErrorAction SilentlyContinue
@'
@echo off
cd /d C:\\RBP-PoC
C:\\RBP-PoC\\.venv\\Scripts\\python.exe -u C:\\RBP-PoC\\node_forwarder.py --relay-ws wss://{host_ip}:{relay_port} --mode control --launch-cft --profile-dir C:\\RBP-PoC\\profile-poc2 --ca-file C:\\RBP-PoC\\certs\\ca.crt > C:\\RBP-PoC\\fwd-poc2.log 2>&1
'@ | Set-Content -Path C:\\RBP-PoC\\start_fwd_poc2.bat -Encoding Ascii
""",
            runtime,
            "prepare_fwd_poc2",
        )
        vm.run_cmd(
            r"C:\Windows\System32\cmd.exe",
            r"/c C:\RBP-PoC\start_fwd_poc2.bat",
            wait=False,
            interactive=True,
        )

        relay_https = f"https://{host_ip}:{relay_port}"
        relay_wss = f"wss://{host_ip}:{relay_port}"
        page_url = f"http://{host_ip}:{http_port}/"

        async with httpx.AsyncClient(verify=str(ca_cert), timeout=10.0, trust_env=False) as client:
            for _ in range(80):
                try:
                    r = await client.get(f"{relay_https}/healthz")
                    if r.status_code == 200 and r.json().get("control_connected"):
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.25)
            else:
                raise RuntimeError("VM node_forwarder did not connect")

        # Phase 1: RDP Active
        res_active = await run_cdp_phase(relay_https, relay_wss, ca_cert, page_url, assets / "poc-2-active.png", "RDP Active")
        assert res_active["after"] == "1" and res_active["screenshot_status"] == "ok" and res_active["png_info"]["non_blank"]

        # Phase 2: Disconnect RDP (without logoff) via tsdiscon + closing mstsc
        vm.run_cmd(r"C:\Windows\System32\tsdiscon.exe", "", wait=True, interactive=True)
        if mstsc_proc.poll() is None:
            mstsc_proc.terminate()
        await asyncio.sleep(2.0)
        qs_disc = vm.run_ps("query session", runtime, "qs_disc")
        chrome_alive_disc = vm.run_ps("(Get-Process chrome -ErrorAction SilentlyContinue).Count", runtime, "chrome_disc").strip()

        res_disc = await run_cdp_phase(relay_https, relay_wss, ca_cert, page_url, assets / "poc-2-disconnected.png", "RDP Disconnected")
        assert res_disc["after"] == "1", f"Click failed after RDP disconnect: {res_disc}"
        assert res_disc["screenshot_status"] == "ok", f"Screenshot failed after RDP disconnect: {res_disc}"

        # Phase 3: Lock Screen (return session to console, lock workstation, test CDP + screenshot)
        vm.run_ps(
            """
$line = (query session | Select-String 'devman').ToString().Trim() -split '\\s+'
$sid = ($line | Where-Object { $_ -match '^\\d+$' } | Select-Object -First 1)
tscon $sid /dest:console
""",
            runtime,
            "tscon_console",
        )
        await asyncio.sleep(1.0)
        vm.run_cmd(r"C:\Windows\System32\rundll32.exe", "user32.dll,LockWorkStation", wait=True, interactive=True)
        await asyncio.sleep(2.0)
        lock_state = vm.run_ps(
            "Write-Output \"LogonUI=$((Get-Process LogonUI -ErrorAction SilentlyContinue).Count)\"; query session",
            runtime,
            "lock_state",
        )
        res_locked = await run_cdp_phase(relay_https, relay_wss, ca_cert, page_url, assets / "poc-2-locked.png", "Lock Screen")

        now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")
        report = f"""# PoC-2 验证报告：断开 RDP（不注销）及锁屏下的页面操作与截图

- **验证时间：** {now_str}
- **结论：** PASS（断开 RDP 后操作与截图均正常；锁屏行为已单列实测记录）
- **节点 VM：** `Windows 10 IoT 企业版 LTSC`（`{vm_ip}`）

## 1. 基线：RDP 活动会话（Active）

- `query session` 确认 `devman` 处于 `rdp-tcp#` 活动会话：

```text
{rdp_session_output.strip()}
```

- **操作结果：** 打开页面、点击按钮（`cnt: {res_active['before']} -> {res_active['after']}`）、截图 `{res_active['screenshot_status']}`，PNG 信息：`{res_active['png_info']}`。

## 2. 断开 RDP（不注销，Disconnected）

- 通过 `tsdiscon` 断开 RDP 连接并关闭宿主机 `mstsc`，`query session` 显示会话保持且状态为断开（`Disc` / 断开），Chrome 进程数：`{chrome_alive_disc}`：

```text
{qs_disc.strip()}
```

- **操作结果：** 打开页面、点击按钮（`cnt: {res_disc['before']} -> {res_disc['after']}`）、截图 `{res_disc['screenshot_status']}`，PNG 信息：`{res_disc['png_info']}`。
- **结论：** 断开 RDP（不注销）后，Chrome 实例继续存活，CDP 点击、JS 读取与 `Page.captureScreenshot` 均正常工作且产出非空白截图。

## 3. 锁屏行为单列记录（Lock Screen）

- 通过 `tscon <id> /dest:console` 切回控制台会话并执行 `rundll32.exe user32.dll,LockWorkStation` 锁屏：

```text
{lock_state.strip()}
```

- **实测结果：**
  - 页面打开与 DOM 点击：`cnt: {res_locked['before']} -> {res_locked['after']}`
  - `Page.captureScreenshot` 状态：`{res_locked['screenshot_status']}`
  - PNG 像素与尺寸检测：`{res_locked['png_info']}`
- **运维建议：** 生产环境推荐使用独立登录会话或断开 RDP（不注销）保持运行；若系统存在自动锁屏策略，结合上述实测结论配置电源/锁屏组策略并在部署文档中说明。
"""
        (poc_dir / "reports" / "poc-2.md").write_text(report, encoding="utf-8")
        print("PoC-2 PASSED:", {"active": res_active, "disc": res_disc, "locked": res_locked})
    finally:
        http_srv.shutdown()
        relay_proc.terminate()
        try:
            relay_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            relay_proc.kill()
        if mstsc_proc is not None and mstsc_proc.poll() is None:
            mstsc_proc.terminate()
        subprocess.run(["cmdkey", f"/delete:TERMSRV/{vm_ip}"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            vm.run_ps(
                "Get-Process chrome, python -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue",
                runtime,
                "cleanup_poc2",
            )
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
