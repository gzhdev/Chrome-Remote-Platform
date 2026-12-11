"""Secure CDP Gateway (/cdp/connect), Node Data Tunnel (/ws/v1/nodes/tunnel), & convergence."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from fastapi import APIRouter, Depends, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from rbp_protocol import (
    ACTIVE_LEASE_STATES,
    ErrorCode,
    InstanceState,
    LeaseState,
    MessageType,
    NodeState,
    OpenTunnelPayload,
    ProfileMode,
    build_envelope,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.auth.keys import hash_secret, sha256_hex
from rbp_control.config import ControlSettings
from rbp_control.db.models import (
    BrowserInstance,
    BrowserProfile,
    ConnectTicket,
    Lease,
    Node,
    Principal,
    Tunnel,
)
from rbp_control.errors import AppError
from rbp_control.events import PgEventListener
from rbp_control.hub.registry import NodeConnectionRegistry
from rbp_control.internal_auth import require_internal_token
from rbp_control.leases.service import (
    complete_lease_fencing,
    dispatch_stop_and_delete_profile_dir,
    is_lease_connectable,
)
from rbp_control.metrics import (
    CDP_ABNORMAL_DISCONNECTS_TOTAL,
    TUNNEL_BYTES_TOTAL,
    TUNNEL_PAIR_FAILURES_TOTAL,
    TUNNEL_PAIR_SECONDS,
)
from rbp_control.nodes.service import authenticate_node_credential

log = structlog.get_logger("rbp_control.hub.gateway")

gateway_ws_router = APIRouter(tags=["cdp-gateway"])
internal_leases_router = APIRouter(
    prefix="/internal/v1",
    dependencies=[Depends(require_internal_token)],
    tags=["internal"],
)


class LeaseCloseRpcRequest(BaseModel):
    close_code: int = 4410
    reason: str = "lease_ended"


class _BoundedFrameQueue:
    """Async FIFO frame buffer capping combined queued, in-flight, and incoming bytes."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max(1024, max_bytes)
        self._items: deque[tuple[str, str | bytes, int] | None] = deque()
        self._cur_bytes = 0
        self._cond = asyncio.Condition()
        self._closed = False

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    async def wait_for_receive(self, incoming_max_bytes: int) -> bool:
        """Pause reader before src.receive() if worst-case frame + active bytes exceed budget."""
        reserve = min(self._max_bytes, max(0, incoming_max_bytes))
        async with self._cond:
            while (self._cur_bytes + reserve) > self._max_bytes and not self._closed:
                await self._cond.wait()
            return not self._closed

    async def put(self, kind: str, data: str | bytes, size: int) -> bool:
        if size > self._max_bytes:
            return False
        async with self._cond:
            while (self._cur_bytes + size) > self._max_bytes and not self._closed:
                await self._cond.wait()
            if self._closed:
                return False
            self._items.append((kind, data, size))
            self._cur_bytes += size
            self._cond.notify_all()
            return True

    async def finish(self) -> None:
        async with self._cond:
            self._closed = True
            self._items.append(None)
            self._cond.notify_all()

    async def get(self) -> tuple[str, str | bytes, int] | None:
        async with self._cond:
            while not self._items:
                await self._cond.wait()
            return self._items.popleft()

    async def complete(self, size: int) -> None:
        async with self._cond:
            self._cur_bytes = max(0, self._cur_bytes - size)
            self._cond.notify_all()


@dataclass
class TunnelSession:
    tunnel_id: str
    lease_id: str
    lease_epoch: int
    instance_id: str
    node_id: str
    nonce_hash: str
    expires_at: datetime
    client_ws: WebSocket
    principal_id: str = ""
    connection_epoch: int = 0
    created_monotonic: float = field(default_factory=time.monotonic)
    pair_event: asyncio.Event = field(default_factory=asyncio.Event)
    node_ws: WebSocket | None = None
    nonce_consumed: bool = False
    pump_done: asyncio.Event = field(default_factory=asyncio.Event)
    bytes_c2n: int = 0
    bytes_n2c: int = 0
    frames_c2n: int = 0
    frames_n2c: int = 0
    close_code: int = 1000
    close_reason: str = "closed"

    async def force_close(self, *, code: int, reason: str) -> None:
        self.close_code = code
        self.close_reason = reason
        with contextlib.suppress(Exception):
            await self.client_ws.close(code=code, reason=reason)
        if self.node_ws is not None:
            with contextlib.suppress(Exception):
                await self.node_ws.close(code=code, reason=reason)
        self.pair_event.set()


class TunnelCoordinator:
    """Coordinates client /cdp/connect sessions, node /ws/v1/nodes/tunnel pairing, & convergence."""

    def __init__(self, *, buffer_limit_mb: int = 64, max_message_mb: int = 32) -> None:
        if max_message_mb < 1:
            raise ValueError("max_message_mb must be >= 1")
        min_buffer_mb = 2 * max_message_mb
        if buffer_limit_mb < min_buffer_mb:
            raise ValueError(
                f"buffer_limit_mb ({buffer_limit_mb} MiB) must be at least "
                f"2 * max_message_mb ({min_buffer_mb} MiB) so 1-frame protocol "
                f"queue + app queue can accommodate a {max_message_mb} MiB frame"
            )
        total_budget = buffer_limit_mb * 1024 * 1024
        self._max_message_bytes = max_message_mb * 1024 * 1024
        # Reserve 1 max-frame for the WS receive queue (ws_max_queue=1) so protocol + app <= budget
        proto_queue_reserve = self._max_message_bytes
        self._buffer_limit_bytes = total_budget - proto_queue_reserve
        self._by_tunnel: dict[str, TunnelSession] = {}
        self._by_lease: dict[str, TunnelSession] = {}
        self._pending_slots: dict[str, tuple[str, str]] = {}
        self._lock = asyncio.Lock()
        self._reconcile_lock = asyncio.Lock()

    @property
    def buffer_limit_bytes(self) -> int:
        return self._buffer_limit_bytes

    @property
    def max_message_bytes(self) -> int:
        return self._max_message_bytes

    def active_count_for_lease(self, lease_id: str) -> int:
        return 1 if lease_id in self._by_lease else 0

    def active_sessions(self) -> list[TunnelSession]:
        return list(self._by_tunnel.values())

    async def try_reserve_principal_slot(
        self,
        *,
        tunnel_id: str,
        principal_id: str,
        lease_id: str,
        max_concurrent: int,
    ) -> bool:
        """Reserve a concurrent WSS slot per principal before accepting WebSocket handshake."""
        async with self._lock:
            active_leases = {
                s.lease_id
                for s in self._by_tunnel.values()
                if s.principal_id == principal_id and s.lease_id != lease_id
            }
            for p_id, l_id in self._pending_slots.values():
                if p_id == principal_id and l_id != lease_id:
                    active_leases.add(l_id)
            if max_concurrent > 0 and len(active_leases) >= max_concurrent:
                return False
            self._pending_slots[tunnel_id] = (principal_id, lease_id)
            return True

    async def release_reserved_slot(self, tunnel_id: str) -> None:
        async with self._lock:
            self._pending_slots.pop(tunnel_id, None)

    async def register_pending(self, sess: TunnelSession) -> None:
        old_sess: TunnelSession | None = None
        async with self._lock:
            self._pending_slots.pop(sess.tunnel_id, None)
            old_sess = self._by_lease.get(sess.lease_id)
            if old_sess is not None:
                self._by_lease.pop(sess.lease_id, None)
                self._by_tunnel.pop(old_sess.tunnel_id, None)
            self._by_tunnel[sess.tunnel_id] = sess
            self._by_lease[sess.lease_id] = sess

        if old_sess is not None:
            await old_sess.force_close(code=4409, reason="replaced_by_new_connection")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(old_sess.pump_done.wait(), timeout=2.0)

    async def accept_node_tunnel(
        self,
        *,
        tunnel_id: str,
        node_id: str,
        nonce: str,
        connection_epoch: int,
        node_ws: WebSocket,
        registry: NodeConnectionRegistry | None = None,
        now: datetime | None = None,
    ) -> TunnelSession | None:
        """Atomically verify pending tunnel ownership, live control epoch, expiry & one-time nonce."""
        nonce_h = sha256_hex(nonce)
        cur_now = now or datetime.now(UTC)
        async with self._lock:
            sess = self._by_tunnel.get(tunnel_id)
            if sess is None:
                return None
            exp = (
                sess.expires_at.replace(tzinfo=UTC)
                if sess.expires_at.tzinfo is None
                else sess.expires_at
            )
            cur_conn = registry.get(node_id) if registry is not None else None
            live_epoch_mismatch = (
                registry is not None
                and (cur_conn is None or cur_conn.connection_epoch != connection_epoch)
            )
            if (
                sess.node_id != node_id
                or sess.nonce_consumed
                or sess.nonce_hash != nonce_h
                or (sess.connection_epoch > 0 and sess.connection_epoch != connection_epoch)
                or live_epoch_mismatch
                or exp <= cur_now
            ):
                log.warning(
                    "tunnel_pair_rejected",
                    tunnel_id=tunnel_id,
                    got_node=node_id,
                    expected_node=sess.node_id,
                    got_epoch=connection_epoch,
                    expected_epoch=sess.connection_epoch,
                    live_epoch=cur_conn.connection_epoch if cur_conn else None,
                    expired=(exp <= cur_now),
                    nonce_consumed=sess.nonce_consumed,
                )
                return None
            sess.nonce_consumed = True
            sess.node_ws = node_ws
            sess.pair_event.set()
            return sess

    async def remove(self, tunnel_id: str) -> None:
        async with self._lock:
            self._pending_slots.pop(tunnel_id, None)
            sess = self._by_tunnel.pop(tunnel_id, None)
            if sess is not None and self._by_lease.get(sess.lease_id) is sess:
                self._by_lease.pop(sess.lease_id, None)

    async def close_lease(self, lease_id: str, *, code: int = 4403, reason: str = "lease_ended") -> int:
        async with self._lock:
            sess = self._by_lease.pop(lease_id, None)
            if sess is not None:
                self._by_tunnel.pop(sess.tunnel_id, None)
        if sess is None:
            return 0
        await sess.force_close(code=code, reason=reason)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(sess.pump_done.wait(), timeout=2.0)
        return 1

    async def close_all(self, *, code: int = 1001, reason: str = "server_shutdown") -> None:
        async with self._lock:
            sessions = list(self._by_tunnel.values())
            self._by_tunnel.clear()
            self._by_lease.clear()
        for sess in sessions:
            await sess.force_close(code=code, reason=reason)


async def reconcile_startup_tunnels(session: AsyncSession) -> int:
    """12.7 Mark any CONNECTING/OPEN tunnels lingering from a prior server run as server_restart."""
    now = datetime.now(UTC)
    res = await session.execute(
        update(Tunnel)
        .where(Tunnel.state.in_(["CONNECTING", "OPEN"]))
        .values(state="CLOSED", close_reason="server_restart", closed_at=now)
    )
    return int(res.rowcount or 0)


async def _pump_one_direction(
    *,
    src: WebSocket,
    dst: WebSocket,
    sess: TunnelSession,
    direction: str,
    max_frame_bytes: int,
    buffer_limit_bytes: int,
) -> None:
    queue = _BoundedFrameQueue(buffer_limit_bytes)

    async def _writer() -> None:
        while True:
            item = await queue.get()
            if item is None:
                break
            kind, payload, size = item
            try:
                if kind == "text":
                    assert isinstance(payload, str)
                    await dst.send_text(payload)
                else:
                    assert isinstance(payload, bytes)
                    await dst.send_bytes(payload)
            finally:
                await queue.complete(size)
            if direction == "c2n":
                sess.bytes_c2n += size
                sess.frames_c2n += 1
            else:
                sess.bytes_n2c += size
                sess.frames_n2c += 1

    writer_task = asyncio.create_task(_writer())
    try:
        while True:
            if not await queue.wait_for_receive(max_frame_bytes):
                break
            msg = await src.receive()
            mtype = msg.get("type")
            if mtype == "websocket.disconnect":
                code = int(msg.get("code") or 1000)
                sess.close_code = code
                sess.close_reason = f"{direction}_disconnect"
                break
            if mtype != "websocket.receive":
                continue

            if msg.get("text") is not None:
                txt = str(msg["text"])
                sz = len(txt.encode("utf-8"))
                if sz > max_frame_bytes or sz > queue.max_bytes:
                    await sess.force_close(code=1009, reason="frame_too_large")
                    break
                if not await queue.put("text", txt, sz):
                    break
            elif msg.get("bytes") is not None:
                raw_b = bytes(msg["bytes"])
                sz = len(raw_b)
                if sz > max_frame_bytes or sz > queue.max_bytes:
                    await sess.force_close(code=1009, reason="frame_too_large")
                    break
                if not await queue.put("bytes", raw_b, sz):
                    break
    except WebSocketDisconnect as exc:
        sess.close_code = exc.code or 1000
        sess.close_reason = f"{direction}_disconnect"
    except Exception:
        sess.close_reason = f"{direction}_error"
    finally:
        await queue.finish()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer_task, timeout=2.0)


async def _reject_ws_rate_limited(
    websocket: WebSocket,
    *,
    retry_after_seconds: int,
    message: str,
) -> None:
    """Reject WebSocket handshake with HTTP 429 + Retry-After when ASGI supports it."""
    extensions = websocket.scope.get("extensions") or {}
    if "websocket.http.response" in extensions:
        body = json.dumps(
            {
                "error": {
                    "code": ErrorCode.RATE_LIMITED.value,
                    "message": message,
                    "retryable": True,
                    "details": {"retry_after_seconds": retry_after_seconds},
                }
            }
        ).encode("utf-8")
        await websocket.send(
            {
                "type": "websocket.http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"retry-after", str(max(1, retry_after_seconds)).encode("ascii")),
                ],
            }
        )
        await websocket.send(
            {
                "type": "websocket.http.response.body",
                "body": body,
                "more_body": False,
            }
        )
        return
    await websocket.close(code=4429, reason="rate_limited")


@gateway_ws_router.websocket("/cdp/connect")
async def cdp_client_connect(websocket: WebSocket) -> None:
    """Browser-level Secure CDP WebSocket endpoint (/cdp/connect?ticket=...)."""
    cfg: ControlSettings = websocket.app.state.settings
    factory = websocket.app.state.session_factory
    registry: NodeConnectionRegistry = websocket.app.state.hub_registry
    coord: TunnelCoordinator = websocket.app.state.tunnel_coordinator

    origin = websocket.headers.get("origin")
    if origin and cfg.cdp_gateway.forbidden_origins and origin in cfg.cdp_gateway.forbidden_origins:
        await websocket.close(code=4403, reason="forbidden_origin")
        return

    raw_ticket = websocket.query_params.get("ticket")
    if not raw_ticket:
        await websocket.close(code=4401, reason="missing_ticket")
        return

    now = datetime.now(UTC)
    t_hash = hash_secret(cfg.auth.server_pepper, raw_ticket)

    async with factory() as session:
        consumed = (
            await session.execute(
                update(ConnectTicket)
                .where(
                    ConnectTicket.ticket_hash == t_hash,
                    ConnectTicket.consumed_at.is_(None),
                    ConnectTicket.expires_at > now,
                )
                .values(consumed_at=now)
                .returning(ConnectTicket)
            )
        ).scalar_one_or_none()
        if consumed is None:
            await session.commit()
            await websocket.close(code=4401, reason="invalid_or_expired_ticket")
            return

        lease = await session.get(Lease, consumed.lease_id)
        principal = await session.get(Principal, consumed.principal_id)
        inst = await session.get(BrowserInstance, consumed.instance_id)
        if (
            lease is None
            or not is_lease_connectable(
                lease,
                now=now,
                reconnect_grace_seconds=cfg.lease.reconnect_grace_seconds,
            )
            or lease.lease_epoch != consumed.lease_epoch
            or principal is None
            or principal.status != "ACTIVE"
        ):
            await session.commit()
            await websocket.close(code=4403, reason="lease_invalid_or_revoked")
            return

        limiter = getattr(websocket.app.state, "rate_limiter", None)
        if limiter is not None:
            try:
                await limiter.check(principal.id)
            except AppError as exc:
                await session.commit()
                retry_sec = int(exc.details.get("retry_after_seconds", 1))
                await _reject_ws_rate_limited(
                    websocket, retry_after_seconds=retry_sec, message=exc.message
                )
                return

        node = await session.get(Node, lease.node_id)
        if (
            inst is None
            or inst.state not in {InstanceState.READY.value, InstanceState.BUSY.value}
            or node is None
            or node.status == NodeState.OFFLINE.value
            or registry.get(lease.node_id) is None
        ):
            await session.commit()
            await websocket.close(code=4503, reason="node_or_instance_unavailable")
            return

        node_conn = registry.get(lease.node_id)
        assert node_conn is not None
        conn_epoch = node_conn.connection_epoch
        tunnel_id = str(uuid.uuid4())
        allowed_slot = await coord.try_reserve_principal_slot(
            tunnel_id=tunnel_id,
            principal_id=principal.id,
            lease_id=lease.id,
            max_concurrent=cfg.cdp_gateway.max_concurrent_wss_per_principal,
        )
        if not allowed_slot:
            await session.commit()
            await _reject_ws_rate_limited(
                websocket,
                retry_after_seconds=1,
                message="Too many concurrent WebSocket connections for principal",
            )
            return

        tunnel_nonce = str(uuid.uuid4())
        nonce_hash = sha256_hex(tunnel_nonce)
        pair_deadline = now + timedelta(seconds=cfg.cdp_gateway.tunnel_connect_timeout_seconds)

        tun_row = Tunnel(
            id=tunnel_id,
            lease_id=lease.id,
            lease_epoch=lease.lease_epoch,
            instance_id=inst.id,
            node_id=node.id,
            connection_epoch=conn_epoch,
            nonce_hash=nonce_hash,
            state="CONNECTING",
            created_at=now,
        )
        session.add(tun_row)
        await session.commit()

    try:
        await websocket.accept()
    except Exception:
        await coord.release_reserved_slot(tunnel_id)
        raise
    sess = TunnelSession(
        tunnel_id=tunnel_id,
        lease_id=lease.id,
        lease_epoch=lease.lease_epoch,
        instance_id=inst.id,
        node_id=node.id,
        nonce_hash=nonce_hash,
        expires_at=pair_deadline,
        client_ws=websocket,
        principal_id=principal.id,
        connection_epoch=conn_epoch,
    )
    await coord.register_pending(sess)

    # Dispatch OPEN_TUNNEL asynchronously so we pair immediately upon node /ws/v1/nodes/tunnel arrival
    open_failed_reason: str | None = None

    async def _send_open_tunnel() -> None:
        nonlocal open_failed_reason
        try:
            res = await registry.send_command(
                node_id=node.id,
                command_type=MessageType.OPEN_TUNNEL,
                payload=OpenTunnelPayload(
                    tunnel_id=tunnel_id,
                    tunnel_nonce=tunnel_nonce,
                    instance_id=inst.id,
                    lease_epoch=lease.lease_epoch,
                    instance_generation=inst.generation,
                    connection_epoch=conn_epoch,
                    expires_at=pair_deadline,
                ),
                request_id=f"open-tun-{tunnel_id}",
                deadline_seconds=float(cfg.cdp_gateway.tunnel_connect_timeout_seconds),
            )
            if not res.ok:
                open_failed_reason = res.error_message or (
                    res.error_code.value if res.error_code else "open_tunnel_rejected"
                )
                sess.pair_event.set()
        except Exception as exc:
            open_failed_reason = str(exc)
            sess.pair_event.set()

    open_task = asyncio.create_task(_send_open_tunnel(), name=f"open-tun-{tunnel_id}")

    try:
        try:
            await asyncio.wait_for(
                sess.pair_event.wait(),
                timeout=float(cfg.cdp_gateway.tunnel_connect_timeout_seconds),
            )
        except TimeoutError:
            open_failed_reason = "TUNNEL_TIMEOUT"

        if sess.node_ws is None:
            # Timed out or rejected before node paired
            close_code = 4504 if open_failed_reason == "TUNNEL_TIMEOUT" else 4403
            close_reason = open_failed_reason or "TUNNEL_TIMEOUT"
            TUNNEL_PAIR_FAILURES_TOTAL.labels(reason=close_reason).inc()
            CDP_ABNORMAL_DISCONNECTS_TOTAL.labels(reason=close_reason).inc()
            sess.close_code = close_code
            sess.close_reason = close_reason
            with contextlib.suppress(Exception):
                await websocket.close(code=close_code, reason=close_reason)
            # Send best-effort CLOSE_TUNNEL cleanup to node
            with contextlib.suppress(Exception):
                node_conn2 = registry.get(node.id)
                if node_conn2 is not None:
                    await node_conn2.send_envelope(
                        build_envelope(
                            MessageType.CLOSE_TUNNEL,
                            node_id=node.id,
                            connection_epoch=node_conn2.connection_epoch,
                            deadline_at=datetime.now(UTC) + timedelta(seconds=5),
                            payload={
                                "instance_id": inst.id,
                                "fence_epoch": 0,
                                "tunnel_id": tunnel_id,
                                "reason": close_reason,
                            },
                        )
                    )
            return

        # Paired! Record OPEN state & latency, then pump bidirectionally
        pair_elapsed = max(0.0, time.monotonic() - sess.created_monotonic)
        pair_ms = int(pair_elapsed * 1000)
        TUNNEL_PAIR_SECONDS.observe(pair_elapsed)
        async with factory() as session:
            await session.execute(
                update(Tunnel)
                .where(Tunnel.id == tunnel_id)
                .values(state="OPEN", paired_at=datetime.now(UTC), pair_latency_ms=pair_ms)
            )
            await session.commit()

        t_c2n = asyncio.create_task(
            _pump_one_direction(
                src=websocket,
                dst=sess.node_ws,
                sess=sess,
                direction="c2n",
                max_frame_bytes=coord.max_message_bytes,
                buffer_limit_bytes=coord.buffer_limit_bytes,
            )
        )
        t_n2c = asyncio.create_task(
            _pump_one_direction(
                src=sess.node_ws,
                dst=websocket,
                sess=sess,
                direction="n2c",
                max_frame_bytes=coord.max_message_bytes,
                buffer_limit_bytes=coord.buffer_limit_bytes,
            )
        )
        _done, pending = await asyncio.wait([t_c2n, t_n2c], return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await p
        with contextlib.suppress(Exception):
            await websocket.close(code=sess.close_code, reason=sess.close_reason)
        with contextlib.suppress(Exception):
            await sess.node_ws.close(code=sess.close_code, reason=sess.close_reason)
    finally:
        if not open_task.done():
            open_task.cancel()
        await coord.remove(tunnel_id)
        if sess.bytes_c2n > 0:
            TUNNEL_BYTES_TOTAL.labels(direction="client_to_node").inc(sess.bytes_c2n)
        if sess.bytes_n2c > 0:
            TUNNEL_BYTES_TOTAL.labels(direction="node_to_client").inc(sess.bytes_n2c)
        if sess.close_code != 1000 and sess.node_ws is not None:
            CDP_ABNORMAL_DISCONNECTS_TOTAL.labels(reason=sess.close_reason or "abnormal").inc()
        async with factory() as session:
            await session.execute(
                update(Tunnel)
                .where(Tunnel.id == tunnel_id)
                .values(
                    state="CLOSED",
                    close_code=sess.close_code,
                    close_reason=sess.close_reason,
                    bytes_client_to_node=sess.bytes_c2n,
                    bytes_node_to_client=sess.bytes_n2c,
                    frames_client_to_node=sess.frames_c2n,
                    frames_node_to_client=sess.frames_n2c,
                    closed_at=datetime.now(UTC),
                )
            )
            await session.commit()
        sess.pump_done.set()


@gateway_ws_router.websocket("/ws/v1/nodes/tunnel")
async def node_data_tunnel_websocket(websocket: WebSocket) -> None:
    """Node-initiated outbound data tunnel endpoint paired with pending /cdp/connect session."""
    cfg: ControlSettings = websocket.app.state.settings
    factory = websocket.app.state.session_factory
    coord: TunnelCoordinator = websocket.app.state.tunnel_coordinator
    registry: NodeConnectionRegistry = websocket.app.state.hub_registry

    auth_hdr = websocket.headers.get("authorization")
    if not auth_hdr or not auth_hdr.startswith("Bearer "):
        await websocket.close(code=4401, reason="missing_node_credential")
        return
    token = auth_hdr.removeprefix("Bearer ").strip()
    async with factory() as session:
        node, reason = await authenticate_node_credential(
            session, token=token, pepper=cfg.auth.server_pepper
        )
    if node is None:
        await websocket.close(code=4401, reason=reason or "invalid_credential")
        return

    tunnel_id = websocket.headers.get("x-tunnel-id") or ""
    nonce = websocket.headers.get("x-tunnel-nonce") or ""
    raw_conn_epoch = websocket.headers.get("x-connection-epoch") or ""
    try:
        conn_epoch_hdr = int(raw_conn_epoch)
    except ValueError:
        conn_epoch_hdr = -1
    if not tunnel_id or not nonce or conn_epoch_hdr <= 0:
        await websocket.close(code=4401, reason="missing_tunnel_headers")
        return

    cur_conn = registry.get(node.id)
    if cur_conn is None or cur_conn.connection_epoch != conn_epoch_hdr:
        await websocket.close(code=4403, reason="stale_connection_epoch")
        return

    # Validate lease, tunnel ownership & connection epoch in DB before accepting
    async with factory() as session:
        tun_row = await session.get(Tunnel, tunnel_id)
        if (
            tun_row is None
            or tun_row.node_id != node.id
            or tun_row.state != "CONNECTING"
            or tun_row.connection_epoch != conn_epoch_hdr
        ):
            await websocket.close(code=4403, reason="invalid_tunnel_node_or_epoch")
            return
        lease = await session.get(Lease, tun_row.lease_id)
        if (
            lease is None
            or not is_lease_connectable(
                lease,
                now=datetime.now(UTC),
                reconnect_grace_seconds=cfg.lease.reconnect_grace_seconds,
            )
            or lease.lease_epoch != tun_row.lease_epoch
        ):
            await websocket.close(code=4403, reason="stale_lease_or_epoch")
            return

    await websocket.accept()
    sess = await coord.accept_node_tunnel(
        tunnel_id=tunnel_id,
        node_id=node.id,
        nonce=nonce,
        connection_epoch=conn_epoch_hdr,
        node_ws=websocket,
        registry=registry,
    )
    if sess is None:
        await websocket.close(code=4403, reason="pair_validation_failed")
        return

    # Keep handler alive while cdp_client_connect pumps frames on this WebSocket
    await sess.pump_done.wait()


async def close_and_fence_lease_on_hub(
    *,
    lease_id: str,
    close_code: int,
    reason: str,
    coord: TunnelCoordinator,
    registry: NodeConnectionRegistry,
    session_factory: Any,
) -> dict[str, Any]:
    """Close open CDP client connections for lease_id and send CLOSE_TUNNEL{fence_epoch} to node."""
    closed_clients = await coord.close_lease(lease_id, code=close_code, reason=reason)
    fenced = False
    async with session_factory() as session:
        lease = await session.get(Lease, lease_id)
        if lease is None:
            return {"closed_client_connections": closed_clients, "fenced": True}
        inst = await session.get(BrowserInstance, lease.instance_id)
        if inst is not None and inst.fenced_epoch >= lease.lease_epoch:
            fenced = True
        elif registry.get(lease.node_id) is not None:
            try:
                res = await registry.send_command(
                    node_id=lease.node_id,
                    command_type=MessageType.CLOSE_TUNNEL,
                    payload={
                        "instance_id": lease.instance_id,
                        "fence_epoch": lease.lease_epoch,
                        "reason": reason,
                    },
                    request_id=f"hub-fence-{lease.id}-{lease.lease_epoch}-{uuid.uuid4().hex[:8]}",
                    deadline_seconds=8.0,
                )
                fenced = res.ok
            except Exception:
                fenced = False
    return {"closed_client_connections": closed_clients, "fenced": fenced}


@internal_leases_router.post("/leases/{lease_id}/close")
async def internal_close_lease_tunnel(
    lease_id: str,
    body: LeaseCloseRpcRequest,
    request: Request,
) -> dict[str, Any]:
    return await close_and_fence_lease_on_hub(
        lease_id=lease_id,
        close_code=body.close_code,
        reason=body.reason,
        coord=request.app.state.tunnel_coordinator,
        registry=request.app.state.hub_registry,
        session_factory=request.app.state.session_factory,
    )


async def reconcile_hub_tunnels_once(
    *,
    coord: TunnelCoordinator,
    registry: NodeConnectionRegistry,
    session_factory: Any,
) -> int:
    """11.4a & 11.7 Fallback convergence: close tunnels for inactive leases/instances/principals."""
    async with coord._reconcile_lock:
        return await _reconcile_hub_tunnels_locked(
            coord=coord,
            registry=registry,
            session_factory=session_factory,
        )


async def _reconcile_hub_tunnels_locked(
    *,
    coord: TunnelCoordinator,
    registry: NodeConnectionRegistry,
    session_factory: Any,
) -> int:
    closed_count = 0
    active_set = {
        s.value
        for s in ACTIVE_LEASE_STATES
        if s not in {LeaseState.RELEASING, LeaseState.REVOKING}
    }
    async with session_factory() as session:
        # 1) Check every in-memory active tunnel against DB truth
        for sess in list(coord.active_sessions()):
            lease = await session.get(Lease, sess.lease_id)
            inst = await session.get(BrowserInstance, sess.instance_id)
            principal = await session.get(Principal, lease.principal_id) if lease else None
            node = await session.get(Node, sess.node_id)
            invalid_lease = lease is None or lease.state not in active_set
            invalid_inst = inst is None or inst.state in {
                InstanceState.STOPPED.value,
                InstanceState.FAILED.value,
            }
            disabled_principal = principal is None or principal.status != "ACTIVE"
            offline_node = node is None or node.status == NodeState.OFFLINE.value
            if invalid_lease or invalid_inst or disabled_principal or offline_node:
                rel_states = {LeaseState.RELEASING.value, LeaseState.RELEASED.value}
                code = 4410 if (lease and lease.state in rel_states) else 4403
                closed_count += await coord.close_lease(
                    sess.lease_id,
                    code=code,
                    reason="reconciled_inactive",
                )

        # 2) Complete any pending RELEASING/REVOKING leases whose node IS connected on this hub!
        pending_ids = list(
            (
                await session.execute(
                    select(Lease.id).where(
                        Lease.state.in_([LeaseState.RELEASING.value, LeaseState.REVOKING.value])
                    )
                )
            ).scalars().all()
        )
    for lid in pending_ids:
        async with session_factory() as tx:
            peek_row = (
                await tx.execute(
                    select(Lease.instance_id, Lease.node_id, Lease.state).where(Lease.id == lid)
                )
            ).one_or_none()
            if (
                peek_row is None
                or peek_row[2] not in {LeaseState.RELEASING.value, LeaseState.REVOKING.value}
                or registry.get(peek_row[1]) is None
            ):
                continue
            # Lock BrowserInstance BEFORE Lease to match reconcile_node_snapshot lock order
            inst = (
                await tx.execute(
                    select(BrowserInstance)
                    .where(BrowserInstance.id == peek_row[0])
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if inst is None:
                continue
            lease = (
                await tx.execute(
                    select(Lease)
                    .where(Lease.id == lid)
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if (
                lease is None
                or lease.state not in {LeaseState.RELEASING.value, LeaseState.REVOKING.value}
                or registry.get(lease.node_id) is None
            ):
                continue
            code = 4410 if lease.state == LeaseState.RELEASING.value else 4403
            await coord.close_lease(lid, code=code, reason=lease.revoke_reason or "reconciled")
            res_f = await close_and_fence_lease_on_hub(
                lease_id=lid,
                close_code=code,
                reason=lease.revoke_reason or "reconciled",
                coord=coord,
                registry=registry,
                session_factory=session_factory,
            )
            if res_f["fenced"]:
                profile = await tx.get(BrowserProfile, lease.profile_id, populate_existing=True)
                node_row = await tx.get(Node, lease.node_id, populate_existing=True)
                stop_ok = False
                dir_deleted_ok = False
                inst.fenced_epoch = max(inst.fenced_epoch, lease.lease_epoch)
                if (
                    inst.state != InstanceState.STOPPED.value
                    and profile is not None
                    and profile.mode == ProfileMode.EPHEMERAL.value
                ):
                    stop_ok, dir_deleted_ok = await dispatch_stop_and_delete_profile_dir(
                        registry.send_command,
                        node_id=lease.node_id,
                        node_protocol_version=(
                            node_row.protocol_version if node_row is not None else None
                        ),
                        instance_id=inst.id,
                        profile_id=lease.profile_id,
                        generation=inst.generation,
                        reason="ephemeral_lease_ended",
                        request_id=f"hub-stop-eph-{lid}-{uuid.uuid4().hex[:8]}",
                        deadline_seconds=20.0,
                    )
                    if stop_ok:
                        now = datetime.now(UTC)
                        inst.state = InstanceState.STOPPED.value
                        inst.stopped_at = now
                        inst.cleanup_pending = False
                        inst.updated_at = now
                await complete_lease_fencing(
                    tx,
                    lease_id=lid,
                    hub_client=None,
                    ephemeral_stop_confirmed=stop_ok,
                    ephemeral_dir_deleted_confirmed=dir_deleted_ok,
                )
                await tx.commit()
    return closed_count


def create_hub_convergence_listener(
    *,
    database_url: str,
    coord: TunnelCoordinator,
    registry: NodeConnectionRegistry,
    session_factory: Any,
) -> PgEventListener:
    """Create PG LISTEN/NOTIFY listener reacting to lease/instance/node changes."""

    async def _on_event(_channel: str, _payload: str) -> None:
        with contextlib.suppress(Exception):
            await reconcile_hub_tunnels_once(
                coord=coord,
                registry=registry,
                session_factory=session_factory,
            )

    return PgEventListener(
        database_url,
        ["lease_changed", "instance_changed", "node_changed"],
        _on_event,
    )
