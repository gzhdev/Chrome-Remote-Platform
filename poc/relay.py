"""Minimal PoC relay server providing /cdp/connect?ticket= and /poc/tunnel (plus /poc/control)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import secrets
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from starlette.websockets import WebSocketState

from certs import ensure_poc_certs

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [relay] %(message)s",
)
logger = logging.getLogger("poc.relay")

MAX_WS_FRAME_BYTES = 64 * 1024 * 1024  # 64 MiB for PoC >=20 MiB test


@dataclass
class TicketRecord:
    ticket: str
    epoch: int
    expires_at: float
    consumed: bool = False


@dataclass
class ActiveSession:
    tunnel_id: str
    epoch: int
    client_ws: WebSocket | None = None
    node_ws: WebSocket | None = None
    paired_event: asyncio.Event = field(default_factory=asyncio.Event)
    closed: bool = False


class TicketCreateRequest(BaseModel):
    epoch: int | None = None
    ttl_seconds: int = 60


class RevokeRequest(BaseModel):
    new_min_epoch: int | None = None


class RelayState:
    def __init__(self) -> None:
        self.current_epoch: int = 1
        self.min_valid_epoch: int = 1
        self.tickets: dict[str, TicketRecord] = {}
        self.control_ws: WebSocket | None = None
        self.waiting_node_tunnels: asyncio.Queue[tuple[str, WebSocket, asyncio.Future[None]]] = asyncio.Queue()
        self.pending_by_id: dict[str, ActiveSession] = {}
        self.active_sessions: dict[str, ActiveSession] = {}
        self.lock = asyncio.Lock()

    async def issue_ticket(self, epoch: int | None = None, ttl_seconds: int = 60) -> TicketRecord:
        async with self.lock:
            eff_epoch = epoch if epoch is not None else self.current_epoch
            t = secrets.token_urlsafe(24)
            rec = TicketRecord(
                ticket=t,
                epoch=eff_epoch,
                expires_at=time.monotonic() + ttl_seconds,
            )
            self.tickets[t] = rec
            return rec

    async def consume_ticket(self, ticket: str) -> tuple[bool, int, str]:
        async with self.lock:
            rec = self.tickets.get(ticket)
            if rec is None:
                return False, 0, "unknown_ticket"
            if rec.consumed:
                return False, rec.epoch, "ticket_replayed"
            if time.monotonic() > rec.expires_at:
                return False, rec.epoch, "ticket_expired"
            if rec.epoch < self.min_valid_epoch:
                return False, rec.epoch, "stale_epoch"
            rec.consumed = True
            return True, rec.epoch, "ok"


def create_app() -> FastAPI:
    app = FastAPI(title="RBP PoC Minimal Relay")
    state = RelayState()
    app.state.relay = state

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "min_valid_epoch": state.min_valid_epoch,
            "current_epoch": state.current_epoch,
            "control_connected": state.control_ws is not None,
            "active_sessions": len(state.active_sessions),
        }

    @app.post("/poc/tickets")
    async def create_ticket(req: TicketCreateRequest | None = None) -> dict[str, Any]:
        req = req or TicketCreateRequest()
        rec = await state.issue_ticket(epoch=req.epoch, ttl_seconds=req.ttl_seconds)
        return {"ticket": rec.ticket, "epoch": rec.epoch, "ttl_seconds": req.ttl_seconds}

    @app.post("/poc/revoke")
    async def revoke_epoch(req: RevokeRequest | None = None) -> dict[str, Any]:
        req = req or RevokeRequest()
        async with state.lock:
            if req.new_min_epoch is not None:
                state.min_valid_epoch = max(state.min_valid_epoch, req.new_min_epoch)
            else:
                state.min_valid_epoch += 1
            state.current_epoch = max(state.current_epoch, state.min_valid_epoch)
            min_ep = state.min_valid_epoch
            to_close = [s for s in state.active_sessions.values() if s.epoch < min_ep]

        closed_ids: list[str] = []
        for sess in to_close:
            sess.closed = True
            closed_ids.append(sess.tunnel_id)
            for ws in (sess.client_ws, sess.node_ws):
                if ws is not None and ws.client_state == WebSocketState.CONNECTED:
                    try:
                        await ws.close(code=4403, reason="LEASE_REVOKED")
                    except Exception:
                        pass
        if state.control_ws is not None:
            try:
                await state.control_ws.send_json({"type": "CLOSE_TUNNEL", "fence_epoch": min_ep - 1})
            except Exception:
                pass
        logger.info("Revoked epochs < %s, closed tunnels=%s", min_ep, closed_ids)
        return {"min_valid_epoch": min_ep, "closed_tunnels": closed_ids}

    @app.websocket("/poc/control")
    async def control_ws(websocket: WebSocket) -> None:
        await websocket.accept()
        state.control_ws = websocket
        logger.info("Node control WSS connected from %s", websocket.client)
        try:
            while True:
                msg = await websocket.receive_json()
                logger.info("Control msg from node: %s", msg)
                if msg.get("type") == "PING":
                    await websocket.send_json({"type": "PONG", "ts": time.time()})
        except WebSocketDisconnect:
            logger.info("Node control WSS disconnected")
        finally:
            if state.control_ws is websocket:
                state.control_ws = None

    async def _pump_ws(src: WebSocket, dst: WebSocket, label: str, sess: ActiveSession) -> None:
        try:
            while not sess.closed:
                message = await src.receive()
                msg_type = message.get("type")
                if msg_type == "websocket.disconnect":
                    break
                if "text" in message and message["text"] is not None:
                    await dst.send_text(message["text"])
                elif "bytes" in message and message["bytes"] is not None:
                    await dst.send_bytes(message["bytes"])
        except WebSocketDisconnect:
            logger.info("[%s] %s disconnected", sess.tunnel_id, label)
        except Exception as exc:
            logger.info("[%s] %s pump ended: %r", sess.tunnel_id, label, exc)

    async def _bridge(sess: ActiveSession) -> None:
        assert sess.client_ws is not None and sess.node_ws is not None
        t1 = asyncio.create_task(_pump_ws(sess.client_ws, sess.node_ws, "client->node", sess))
        t2 = asyncio.create_task(_pump_ws(sess.node_ws, sess.client_ws, "node->client", sess))
        _, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        sess.closed = True
        for task in pending:
            task.cancel()
        for ws in (sess.client_ws, sess.node_ws):
            if ws.client_state == WebSocketState.CONNECTED:
                try:
                    await ws.close()
                except Exception:
                    pass
        state.active_sessions.pop(sess.tunnel_id, None)
        state.pending_by_id.pop(sess.tunnel_id, None)
        logger.info("[%s] Tunnel closed", sess.tunnel_id)

    @app.websocket("/poc/tunnel")
    async def node_tunnel(
        websocket: WebSocket,
        tunnel_id: str | None = Query(default=None),
    ) -> None:
        await websocket.accept()
        logger.info("Node tunnel connected from %s (tunnel_id=%s)", websocket.client, tunnel_id)

        if tunnel_id and tunnel_id in state.pending_by_id:
            sess = state.pending_by_id[tunnel_id]
            sess.node_ws = websocket
            sess.paired_event.set()
            # Keep handler alive while client coroutine drives or drive from here:
            while not sess.closed and websocket.client_state == WebSocketState.CONNECTED:
                await asyncio.sleep(0.2)
            return

        # Pre-connected standby tunnel mode (Task 1.1 simplest flow)
        loop = asyncio.get_running_loop()
        done_fut: asyncio.Future[None] = loop.create_future()
        tid = tunnel_id or f"standby-{uuid.uuid4().hex[:8]}"
        await state.waiting_node_tunnels.put((tid, websocket, done_fut))
        try:
            await done_fut
        except WebSocketDisconnect:
            pass
        finally:
            if not done_fut.done():
                done_fut.set_result(None)

    @app.websocket("/cdp/connect")
    async def cdp_connect(
        websocket: WebSocket,
        ticket: str = Query(default=""),
    ) -> None:
        ok, epoch, reason = await state.consume_ticket(ticket)
        if not ok:
            logger.warning("Rejected /cdp/connect from %s reason=%s", websocket.client, reason)
            await websocket.accept()
            await websocket.close(code=4401 if reason != "stale_epoch" else 4403, reason=reason.upper())
            return

        await websocket.accept()
        tunnel_id = f"tun-{uuid.uuid4().hex[:8]}"
        sess = ActiveSession(tunnel_id=tunnel_id, epoch=epoch, client_ws=websocket)
        state.active_sessions[tunnel_id] = sess

        standby_done: asyncio.Future[None] | None = None
        # 1) Try pre-connected standby node tunnel if available and still connected
        while not state.waiting_node_tunnels.empty():
            _, node_ws, fut = await state.waiting_node_tunnels.get()
            if node_ws.client_state == WebSocketState.CONNECTED and not fut.done():
                sess.node_ws = node_ws
                standby_done = fut
                sess.paired_event.set()
                logger.info("[%s] Paired with standby /poc/tunnel (epoch=%s)", tunnel_id, epoch)
                break

        # 2) Otherwise ask control channel to open a fresh tunnel
        if sess.node_ws is None:
            if state.control_ws is None:
                logger.warning("[%s] No standby tunnel and no control_ws", tunnel_id)
                state.active_sessions.pop(tunnel_id, None)
                await websocket.close(code=4504, reason="NO_NODE_TUNNEL")
                return
            state.pending_by_id[tunnel_id] = sess
            await state.control_ws.send_json(
                {"type": "OPEN_TUNNEL", "tunnel_id": tunnel_id, "epoch": epoch}
            )
            try:
                await asyncio.wait_for(sess.paired_event.wait(), timeout=8.0)
            except asyncio.TimeoutError:
                state.pending_by_id.pop(tunnel_id, None)
                state.active_sessions.pop(tunnel_id, None)
                await websocket.close(code=4504, reason="TUNNEL_TIMEOUT")
                return

        try:
            await _bridge(sess)
        finally:
            if standby_done is not None and not standby_done.done():
                standby_done.set_result(None)

    return app


app = create_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="RBP PoC Minimal Relay")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--no-tls", action="store_true", help="Run plain HTTP/WS (behind Nginx TLS)")
    args = parser.parse_args()

    kwargs: dict[str, Any] = {
        "host": args.host,
        "port": args.port,
        "ws_max_size": MAX_WS_FRAME_BYTES,
        "ws_ping_interval": 20.0,
        "ws_ping_timeout": 20.0,
    }
    if not args.no_tls:
        _, cert, key = ensure_poc_certs(Path(__file__).resolve().parent / "certs")
        kwargs["ssl_certfile"] = str(cert)
        kwargs["ssl_keyfile"] = str(key)

    uvicorn.run(app, **kwargs)


if __name__ == "__main__":
    main()
