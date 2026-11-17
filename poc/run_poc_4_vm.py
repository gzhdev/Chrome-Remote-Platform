"""PoC-4: Verify node outbound control + data WSS when Windows VM firewall blocks all inbound traffic."""

from __future__ import annotations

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
import websockets

from certs import ensure_poc_certs
from vm_helper import VMClient, VMRUN


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("192.168.123.1", 0))
        return int(s.getsockname()[1])


def tcp_open(ip: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


class _PageHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        html = "<!doctype html><html><head><title>PoC-4 VM Test</title></head><body><h1 id='h'>PoC-4 Outbound OK</h1></body></html>"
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
) -> Any:
    req_id[0] += 1
    cid = req_id[0]
    msg: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
    if session_id:
        msg["sessionId"] = session_id
    await ws.send(json.dumps(msg))
    while True:
        data = json.loads(await asyncio.wait_for(ws.recv(), timeout=20.0))
        if data.get("id") == cid:
            if "error" in data:
                raise RuntimeError(f"CDP error {method}: {data['error']}")
            return data.get("result", {})


async def main() -> None:
    poc_dir = Path(__file__).resolve().parent
    runtime = poc_dir / ".runtime" / "poc4"
    runtime.mkdir(parents=True, exist_ok=True)
    assets_dir = poc_dir / "reports" / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    fw_png = assets_dir / "poc-4-firewall.png"

    ca_cert, _, _ = ensure_poc_certs(poc_dir / "certs", force=True, extra_ips=["192.168.123.1"])
    vm = VMClient()
    vm.ensure_poc_bundle(poc_dir)

    host_ip = "192.168.123.1"
    vm_ip = "192.168.123.128"
    relay_port = free_port()
    http_port = free_port()

    http_srv = http.server.ThreadingHTTPServer((host_ip, http_port), _PageHandler)
    threading.Thread(target=http_srv.serve_forever, daemon=True).start()

    relay_log_path = runtime / "relay.log"
    relay_log_f = relay_log_path.open("w", encoding="utf-8")
    relay_proc = subprocess.Popen(
        [sys.executable, "-u", str(poc_dir / "relay.py"), "--host", host_ip, "--port", str(relay_port)],
        cwd=str(poc_dir),
        stdout=relay_log_f,
        stderr=subprocess.STDOUT,
    )

    firewall_applied = False
    try:
        # 1) Block ALL inbound traffic on Windows VM (Domain/Private/Public) & capture firewall UI screenshot
        fw_out = vm.run_ps(
            """
Set-NetFirewallProfile -Profile Domain,Private,Public -Enabled True -DefaultInboundAction Block -AllowInboundRules False
Get-NetFirewallProfile | Select-Object Name, Enabled, DefaultInboundAction, AllowInboundRules, DefaultOutboundAction | Format-Table -AutoSize
""",
            runtime,
            "fw_block_all",
        )
        firewall_applied = True

        # Open Windows Defender Firewall UI in interactive desktop session and capture screenshot
        vm.run_ps(
            """
@'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
powercfg /change monitor-timeout-ac 0 | Out-Null
[System.Windows.Forms.SendKeys]::SendWait("{ESC}")
Start-Process -FilePath "control.exe" -ArgumentList "firewall.cpl"
Start-Sleep -Seconds 3
$bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$bmp = New-Object System.Drawing.Bitmap($bounds.Width, $bounds.Height)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
$bmp.Save("C:\\RBP-PoC\\poc-4-firewall.png", [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose()
$bmp.Dispose()
Write-Output "SAVED_PNG_SIZE=$($bounds.Width)x$($bounds.Height)"
'@ | Set-Content -Path C:\\RBP-PoC\\cap_fw.ps1 -Encoding Utf8
@'
@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File C:\\RBP-PoC\\cap_fw.ps1 > C:\\RBP-PoC\\cap_fw.log 2>&1
'@ | Set-Content -Path C:\\RBP-PoC\\cap_fw.bat -Encoding Ascii
""",
            runtime,
            "prep_fw_cap",
        )
        rc_cap = vm.run_cmd(
            r"C:\Windows\System32\cmd.exe",
            r"/c C:\RBP-PoC\cap_fw.bat",
            wait=True,
            interactive=True,
        )
        vm.copy_from_guest(r"C:\RBP-PoC\cap_fw.log", runtime / "cap_fw.log")
        cap_log = (runtime / "cap_fw.log").read_text(encoding="utf-8", errors="replace")
        if rc_cap != 0:
            raise RuntimeError(f"cap_fw.bat failed rc={rc_cap}: {cap_log}")
        vm.copy_from_guest(r"C:\RBP-PoC\poc-4-firewall.png", fw_png)

        # 2) Confirm from host that VM inbound port 3389 is now unreachable
        rdp_open_during_block = tcp_open(vm_ip, 3389, timeout=1.5)
        assert not rdp_open_during_block, "Expected 192.168.123.128:3389 to be blocked by inbound firewall"

        # 3) Wait for host relay healthz
        async with httpx.AsyncClient(verify=str(ca_cert), timeout=10.0, trust_env=False) as client:
            for _ in range(40):
                try:
                    r = await client.get(f"https://{host_ip}:{relay_port}/healthz")
                    if r.status_code == 200:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.25)
            else:
                raise RuntimeError("Host relay did not start")

            # 4) Start outbound node_forwarder inside VM interactive session via a clean batch launcher
            vm.run_ps(
                f"""
Get-Process chrome, python -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force C:\\RBP-PoC\\profile-poc4 -ErrorAction SilentlyContinue
@'
@echo off
cd /d C:\\RBP-PoC
C:\\RBP-PoC\\.venv\\Scripts\\python.exe -u C:\\RBP-PoC\\node_forwarder.py --relay-ws wss://{host_ip}:{relay_port} --mode control --launch-cft --profile-dir C:\\RBP-PoC\\profile-poc4 --ca-file C:\\RBP-PoC\\certs\\ca.crt > C:\\RBP-PoC\\fwd.log 2>&1
'@ | Set-Content -Path C:\\RBP-PoC\\start_fwd_poc4.bat -Encoding Ascii
""",
                runtime,
                "prepare_fwd_bat",
            )
            vm.run_cmd(
                r"C:\Windows\System32\cmd.exe",
                r"/c C:\RBP-PoC\start_fwd_poc4.bat",
                wait=False,
                interactive=True,
            )

            for _ in range(80):
                r = await client.get(f"https://{host_ip}:{relay_port}/healthz")
                if r.json().get("control_connected"):
                    break
                await asyncio.sleep(0.25)
            else:
                vm.copy_from_guest(r"C:\RBP-PoC\fwd.log", runtime / "fwd.log")
                err_log = (runtime / "fwd.log").read_text(encoding="utf-8", errors="replace") if (runtime / "fwd.log").exists() else ""
                raise RuntimeError(f"VM node_forwarder did not connect to {host_ip}:{relay_port}. fwd.log:\n{err_log}")

            ticket = (await client.post(f"https://{host_ip}:{relay_port}/poc/tickets")).json()["ticket"]

        # 5) Connect via /cdp/connect while VM firewall blocks ALL inbound; verify data tunnel + CDP + screenshot!
        ssl_ctx = ssl.create_default_context(cafile=str(ca_cert))
        req_id = [0]
        async with websockets.connect(
            f"wss://{host_ip}:{relay_port}/cdp/connect?ticket={ticket}",
            ssl=ssl_ctx,
            max_size=64 * 1024 * 1024,
            proxy=None,
        ) as ws:
            ver = await cdp_call(ws, req_id, "Browser.getVersion")
            tid = (await cdp_call(ws, req_id, "Target.createTarget", {"url": f"http://{host_ip}:{http_port}/"}))["targetId"]
            sid = (await cdp_call(ws, req_id, "Target.attachToTarget", {"targetId": tid, "flatten": True}))["sessionId"]
            await cdp_call(ws, req_id, "Page.enable", {}, session_id=sid)
            await asyncio.sleep(1.5)
            heading = (
                await cdp_call(
                    ws,
                    req_id,
                    "Runtime.evaluate",
                    {"expression": "document.getElementById('h').innerText", "returnByValue": True},
                    session_id=sid,
                )
            )["result"]["value"]
            assert heading == "PoC-4 Outbound OK", f"Unexpected heading: {heading}"
            shot = base64.b64decode(
                (await cdp_call(ws, req_id, "Page.captureScreenshot", {"format": "png"}, session_id=sid))["data"]
            )
            assert shot[:4] == b"\x89PNG"

            # Snapshot active outbound TCP connections from VM while BOTH control & data WSS are open!
            vm_netstat = vm.run_ps(
                f"Get-NetTCPConnection -RemoteAddress {host_ip} -RemotePort {relay_port} -State Established | Select-Object LocalAddress, LocalPort, RemoteAddress, RemotePort, State, OwningProcess | Format-Table -AutoSize",
                runtime,
                "vm_netstat",
            )

        vm.copy_from_guest(r"C:\RBP-PoC\fwd.log", runtime / "fwd.log")
        fwd_log = (runtime / "fwd.log").read_text(encoding="utf-8", errors="replace")
        relay_log_f.flush()
        relay_log = relay_log_path.read_text(encoding="utf-8", errors="replace")

        now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")
        report = f"""# PoC-4 验证报告：Windows 防火墙禁止全部入站下主动出站 WSS

- **验证时间：** {now_str}
- **结论：** PASS
- **节点 VM：** `Windows 10 IoT 企业版 LTSC`（`{vm_ip}`）
- **宿主机中继：** `https://{host_ip}:{relay_port}` / `wss://{host_ip}:{relay_port}`
- **Browser 版本：** `{ver.get('product')}`

## 1. 防火墙禁止全部入站配置与入站封堵验证

在 VM 内对 `Domain`、`Private`、`Public` 全部配置文件执行：
`Set-NetFirewallProfile -Profile Domain,Private,Public -Enabled True -DefaultInboundAction Block -AllowInboundRules False`

```text
{fw_out.strip()}
```

- **宿主机探测 VM `3389` 入站端口：** `tcp_open("{vm_ip}", 3389) == {rdp_open_during_block}`（全部入站已阻断）。
- **防火墙规则截图：**

![Windows Defender Firewall Inbound Blocked](assets/poc-4-firewall.png)

## 2. 控制与数据两条 WSS 主动出站建立验证

VM 端 `node_forwarder.py` 在无任何入站端口的条件下：
1. 主动出站建立控制通道 `wss://{host_ip}:{relay_port}/poc/control`；
2. 收到 `OPEN_TUNNEL` 后主动出站建立数据通道 `wss://{host_ip}:{relay_port}/poc/tunnel?tunnel_id=...`；
3. 宿主机经 `/cdp/connect?ticket=...` 成功执行 `Browser.getVersion`、访问页面并读取 `#h = "{heading}"`、完成 `Page.captureScreenshot`（`{len(shot)} bytes` PNG）。

### VM 侧出站 TCP 连接快照（两条 Established 出站连接至 `{host_ip}:{relay_port}`）

```text
{vm_netstat.strip()}
```

### VM 转发器连接日志（`fwd.log`）

```text
{fwd_log.strip()}
```

### 中继连接日志（`relay.log`）

```text
{relay_log.strip()}
```
"""
        (poc_dir / "reports" / "poc-4.md").write_text(report, encoding="utf-8")
        print(f"PoC-4 PASSED: heading={heading!r}, shot={len(shot)} bytes")
    finally:
        http_srv.shutdown()
        relay_proc.terminate()
        try:
            relay_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            relay_proc.kill()
        relay_log_f.close()
        try:
            vm.run_ps(
                "Get-Process chrome, python, mmc -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue",
                runtime,
                "cleanup_procs",
            )
        except Exception:
            pass
        if firewall_applied:
            try:
                vm.run_ps(
                    "Set-NetFirewallProfile -Profile Domain,Private,Public -Enabled True -DefaultInboundAction NotConfigured -AllowInboundRules NotConfigured",
                    runtime,
                    "fw_restore",
                )
            except Exception as exc:
                print("WARNING: failed to restore VM firewall:", exc)


if __name__ == "__main__":
    asyncio.run(main())
