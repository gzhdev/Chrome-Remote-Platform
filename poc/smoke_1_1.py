"""Smoke test for Task 1.1: minimal relay + Windows outbound forwarder + local CfT."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

import httpx
import websockets

from certs import ensure_poc_certs


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def main() -> None:
    poc_dir = Path(__file__).resolve().parent
    ca_cert, _, _ = ensure_poc_certs(poc_dir / "certs", force=True)
    port = free_port()
    profile_dir = poc_dir / ".runtime" / "smoke-1-1"
    shutil.rmtree(profile_dir, ignore_errors=True)

    py = sys.executable
    relay_proc = subprocess.Popen(
        [py, str(poc_dir / "relay.py"), "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(poc_dir),
    )
    fwd_proc = None
    try:
        # Wait for relay healthz
        last_err: Exception | None = None
        async with httpx.AsyncClient(verify=str(ca_cert), timeout=5.0, trust_env=False) as client:
            for _ in range(40):
                try:
                    r = await client.get(f"https://127.0.0.1:{port}/healthz")
                    if r.status_code == 200:
                        break
                    last_err = RuntimeError(f"HTTP {r.status_code}: {r.text}")
                except Exception as exc:
                    last_err = exc
                    await asyncio.sleep(0.25)
            else:
                raise RuntimeError(f"Relay did not become ready: {last_err!r}")

            fwd_proc = subprocess.Popen(
                [
                    py,
                    str(poc_dir / "node_forwarder.py"),
                    "--relay-ws",
                    f"wss://127.0.0.1:{port}",
                    "--mode",
                    "control",
                    "--launch-cft",
                    "--profile-dir",
                    str(profile_dir),
                ],
                cwd=str(poc_dir),
            )

            # Wait for control connection
            for _ in range(120):
                if fwd_proc.poll() is not None:
                    raise RuntimeError(f"node_forwarder exited early with code {fwd_proc.returncode}")
                r = await client.get(f"https://127.0.0.1:{port}/healthz")
                if r.json().get("control_connected"):
                    break
                await asyncio.sleep(0.25)
            else:
                raise RuntimeError("node_forwarder control WSS did not connect")

            t_resp = await client.post(f"https://127.0.0.1:{port}/poc/tickets")
            t_resp.raise_for_status()
            ticket = t_resp.json()["ticket"]

        ssl_ctx = ssl.create_default_context(cafile=str(ca_cert))
        cdp_url = f"wss://127.0.0.1:{port}/cdp/connect?ticket={ticket}"
        async with websockets.connect(cdp_url, ssl=ssl_ctx, proxy=None) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Browser.getVersion"}))
            reply = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
            print("CDP Browser.getVersion reply:", json.dumps(reply, ensure_ascii=False))
            assert reply["id"] == 1
            assert "Chrome/" in reply["result"]["product"]
        print("Task 1.1 smoke test PASSED")
    finally:
        if fwd_proc is not None:
            fwd_proc.terminate()
            try:
                fwd_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                fwd_proc.kill()
        relay_proc.terminate()
        try:
            relay_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            relay_proc.kill()
        # Clean up any leftover chrome from profile_dir if still running
        await asyncio.sleep(0.5)
        shutil.rmtree(profile_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
