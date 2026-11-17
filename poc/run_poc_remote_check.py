"""Helper script for PoC-2 / PoC-4: issue a ticket on local relay and run CDP page action + screenshot against remote Windows VM node."""

from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as dt
import json
import ssl
from pathlib import Path
from typing import Any

import httpx
import websockets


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
    parser = argparse.ArgumentParser(description="Drive remote Windows node via PoC relay for PoC-2 / PoC-4")
    parser.add_argument("--relay-https", default="https://127.0.0.1:8443")
    parser.add_argument("--relay-wss", default="wss://127.0.0.1:8443")
    parser.add_argument("--ca-file", default="poc/certs/ca.crt")
    parser.add_argument("--url", default="https://example.com")
    parser.add_argument("--out-png", default="poc/.runtime/remote-check.png")
    args = parser.parse_args()

    ca_path = Path(args.ca_file)
    ssl_ctx = ssl.create_default_context(cafile=str(ca_path)) if ca_path.exists() else None

    async with httpx.AsyncClient(verify=str(ca_path) if ca_path.exists() else True, timeout=10.0, trust_env=False) as client:
        health = (await client.get(f"{args.relay_https.rstrip('/')}/healthz")).json()
        print("Relay health:", health)
        if not health.get("control_connected"):
            raise RuntimeError("No remote Windows node connected on /poc/control")
        ticket = (await client.post(f"{args.relay_https.rstrip('/')}/poc/tickets")).json()["ticket"]

    req_id = [0]
    ws_url = f"{args.relay_wss.rstrip('/')}/cdp/connect?ticket={ticket}"
    async with websockets.connect(ws_url, ssl=ssl_ctx, max_size=64 * 1024 * 1024, proxy=None) as ws:
        ver = await cdp_call(ws, req_id, "Browser.getVersion")
        tid = (await cdp_call(ws, req_id, "Target.createTarget", {"url": args.url}))["targetId"]
        sid = (await cdp_call(ws, req_id, "Target.attachToTarget", {"targetId": tid, "flatten": True}))["sessionId"]
        await cdp_call(ws, req_id, "Page.enable", {}, session_id=sid)
        await cdp_call(ws, req_id, "Runtime.enable", {}, session_id=sid)
        await asyncio.sleep(2.0)
        title = await cdp_call(
            ws,
            req_id,
            "Runtime.evaluate",
            {"expression": "document.title + ' | ' + (document.body ? document.body.innerText.slice(0, 80) : '')", "returnByValue": True},
            session_id=sid,
        )
        shot_b64 = (await cdp_call(ws, req_id, "Page.captureScreenshot", {"format": "png"}, session_id=sid))["data"]
        png_bytes = base64.b64decode(shot_b64)
        out_path = Path(args.out_png)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(png_bytes)
        print(
            f"[{dt.datetime.now().isoformat(timespec='seconds')}] OK "
            f"browser={ver.get('product')} page={title.get('result', {}).get('value')!r} "
            f"png_bytes={len(png_bytes)} saved={out_path}"
        )


if __name__ == "__main__":
    asyncio.run(main())
