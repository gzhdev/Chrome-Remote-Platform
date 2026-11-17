"""Windows-side outbound forwarder connecting to /poc/tunnel (and optionally /poc/control) and local CfT browser WS."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import ssl
from pathlib import Path
from typing import Any

import websockets

from cft_launcher import LaunchedBrowser, launch_cft

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [node_forwarder] %(message)s",
)
logger = logging.getLogger("poc.node_forwarder")

MAX_WS_FRAME_BYTES = 64 * 1024 * 1024


def build_ssl_context(ca_file: Path | None) -> ssl.SSLContext | None:
    if ca_file is None:
        return None
    ctx = ssl.create_default_context(cafile=str(ca_file))
    return ctx


async def bridge_tunnel(
    tunnel_url: str,
    local_cdp_ws: str,
    ssl_ctx: ssl.SSLContext | None,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Connect outbound to relay tunnel_url and local_cdp_ws and forward frames 1:1."""
    logger.info("Connecting outbound to relay tunnel: %s", tunnel_url)
    async with (
        websockets.connect(
            tunnel_url,
            ssl=ssl_ctx if tunnel_url.startswith("wss://") else None,
            max_size=MAX_WS_FRAME_BYTES,
            ping_interval=20.0,
            ping_timeout=20.0,
            proxy=None,
        ) as remote_ws,
        websockets.connect(
            local_cdp_ws,
            max_size=MAX_WS_FRAME_BYTES,
            ping_interval=None,
            proxy=None,
        ) as chrome_ws,
    ):
        logger.info("Tunnel paired with local Chrome WS: %s", local_cdp_ws)

        async def fwd(src: Any, dst: Any, label: str) -> None:
            async for frame in src:
                await dst.send(frame)
            logger.info("%s ended", label)

        t1 = asyncio.create_task(fwd(remote_ws, chrome_ws, "relay->chrome"))
        t2 = asyncio.create_task(fwd(chrome_ws, remote_ws, "chrome->relay"))
        tasks = {t1, t2}
        if stop_event is not None:
            t_stop = asyncio.create_task(stop_event.wait())
            tasks.add(t_stop)
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
        for d in done:
            if not d.cancelled():
                exc = d.exception()
                if exc is not None:
                    logger.info("Bridge task finished with %r", exc)


async def run_control_mode(
    relay_base_ws: str,
    local_cdp_ws: str,
    ssl_ctx: ssl.SSLContext | None,
) -> None:
    """Maintain outbound /poc/control WSS and open /poc/tunnel?tunnel_id=... per OPEN_TUNNEL."""
    control_url = f"{relay_base_ws.rstrip('/')}/poc/control"
    fenced_epoch = 0
    active_tunnels: dict[str, tuple[int, asyncio.Event, asyncio.Task[None]]] = {}

    while True:
        try:
            logger.info("Connecting outbound control WSS: %s", control_url)
            async with websockets.connect(
                control_url,
                ssl=ssl_ctx if control_url.startswith("wss://") else None,
                ping_interval=20.0,
                ping_timeout=20.0,
                proxy=None,
            ) as ctrl_ws:
                logger.info("Control WSS connected")
                async for raw in ctrl_ws:
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "OPEN_TUNNEL":
                        tid = msg["tunnel_id"]
                        epoch = int(msg.get("epoch", 1))
                        if epoch <= fenced_epoch:
                            logger.warning("Rejected OPEN_TUNNEL %s: epoch %s <= fenced %s", tid, epoch, fenced_epoch)
                            continue
                        turl = f"{relay_base_ws.rstrip('/')}/poc/tunnel?tunnel_id={tid}"
                        stop_ev = asyncio.Event()
                        task = asyncio.create_task(bridge_tunnel(turl, local_cdp_ws, ssl_ctx, stop_ev))
                        active_tunnels[tid] = (epoch, stop_ev, task)
                    elif mtype == "CLOSE_TUNNEL":
                        fence = int(msg.get("fence_epoch", 0))
                        fenced_epoch = max(fenced_epoch, fence)
                        for tid, (ep, stop_ev, _) in list(active_tunnels.items()):
                            if ep <= fenced_epoch:
                                stop_ev.set()
                                active_tunnels.pop(tid, None)
                        logger.info("Applied CLOSE_TUNNEL fence_epoch=%s", fenced_epoch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Control WSS error (%r); self-fencing all tunnels and reconnecting in 2s", exc)
            for _, stop_ev, _ in active_tunnels.values():
                stop_ev.set()
            active_tunnels.clear()
            await asyncio.sleep(2.0)


async def run_standby_mode(
    relay_base_ws: str,
    local_cdp_ws: str,
    ssl_ctx: ssl.SSLContext | None,
) -> None:
    """Keep one outbound /poc/tunnel connection ready and reconnect after each session closes."""
    tunnel_url = f"{relay_base_ws.rstrip('/')}/poc/tunnel"
    while True:
        try:
            await bridge_tunnel(tunnel_url, local_cdp_ws, ssl_ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Standby tunnel ended with %r; reconnecting in 1s", exc)
            await asyncio.sleep(1.0)


async def async_main(args: argparse.Namespace) -> None:
    launched: LaunchedBrowser | None = None
    local_ws = args.local_ws

    if args.launch_cft:
        profile_dir = Path(args.profile_dir).resolve()
        launched = launch_cft(profile_dir, headless=args.headless)
        local_ws = launched.ws_url
        logger.info("Launched CfT %s (PID=%s) at %s", launched.version, launched.process.pid, local_ws)
    elif args.devtools_file:
        p = Path(args.devtools_file)
        lines = p.read_text(encoding="utf-8").splitlines()
        local_ws = f"ws://127.0.0.1:{lines[0].strip()}{lines[1].strip()}"

    if not local_ws:
        raise ValueError("Provide --launch-cft, --local-ws, or --devtools-file")

    ca_path = Path(args.ca_file) if args.ca_file else (Path(__file__).resolve().parent / "certs" / "ca.crt")
    ssl_ctx = build_ssl_context(ca_path if ca_path.exists() else None)

    try:
        if args.mode == "control":
            await run_control_mode(args.relay_ws, local_ws, ssl_ctx)
        else:
            await run_standby_mode(args.relay_ws, local_ws, ssl_ctx)
    finally:
        if launched is not None and not args.keep_chrome:
            launched.process.terminate()


def main() -> None:
    parser = argparse.ArgumentParser(description="RBP PoC Windows Outbound CDP Tunnel Forwarder")
    parser.add_argument("--relay-ws", default="wss://localhost:8443")
    parser.add_argument("--mode", choices=["standby", "control"], default="standby")
    parser.add_argument("--ca-file", default=None)
    parser.add_argument("--launch-cft", action="store_true")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--keep-chrome", action="store_true")
    parser.add_argument("--profile-dir", default="poc/.runtime/profile-default")
    parser.add_argument("--local-ws", default=None)
    parser.add_argument("--devtools-file", default=None)
    args = parser.parse_args()

    try:
        asyncio.run(async_main(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
