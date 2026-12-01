"""Node WebSocket connection registry, request/response correlation, and heartbeat watchdog."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from fastapi import WebSocket
from pydantic import BaseModel
from rbp_protocol import (
    CommandResultPayload,
    ControlEnvelope,
    ErrorCode,
    MessageType,
    build_envelope,
    encode_control_message,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from rbp_control.errors import AppError
from rbp_control.metrics import (
    CONTROL_COMMANDS_TOTAL,
    CONTROL_HEARTBEAT_TIMEOUTS,
    NODE_CONNECTIONS_ACTIVE,
)
from rbp_control.nodes.service import mark_node_degraded_on_disconnect, mark_stale_nodes_offline

log = structlog.get_logger("rbp_control.hub.registry")


@dataclass
class NodeConnection:
    node_id: str
    connection_epoch: int
    websocket: WebSocket
    connected_at: datetime
    last_heartbeat_at: datetime
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: dict[str, asyncio.Future[CommandResultPayload]] = field(default_factory=dict)

    async def send_envelope(self, envelope: ControlEnvelope) -> None:
        raw = encode_control_message(envelope)
        async with self.send_lock:
            await self.websocket.send_text(raw)


class NodeConnectionRegistry:
    """In-memory connection registry and heartbeat timeout watchdog for rbp-hub."""

    def __init__(
        self,
        *,
        offline_after_seconds: int = 35,
        handshake_timeout_seconds: float = 15.0,
        watchdog_interval_seconds: float = 1.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._connections: dict[str, NodeConnection] = {}
        self._lock = asyncio.Lock()
        self._offline_after_seconds = offline_after_seconds
        self._handshake_timeout_seconds = handshake_timeout_seconds
        self._watchdog_interval_seconds = watchdog_interval_seconds
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._watchdog_task: asyncio.Task[None] | None = None
        self._session_factory: async_sessionmaker[AsyncSession] | None = None

    @property
    def handshake_timeout_seconds(self) -> float:
        return self._handshake_timeout_seconds

    @property
    def clock(self) -> Callable[[], datetime]:
        return self._clock

    def bind_session_factory(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = factory

    def start_watchdog(self) -> None:
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop(), name="hub-heartbeat-watchdog")

    async def stop_watchdog(self) -> None:
        if self._watchdog_task is not None and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watchdog_task
        self._watchdog_task = None
        # Close all remaining connections gracefully
        async with self._lock:
            conns = list(self._connections.values())
            self._connections.clear()
            NODE_CONNECTIONS_ACTIVE.set(0)
        for conn in conns:
            self._fail_pending(conn, AppError(ErrorCode.NODE_OFFLINE, "Hub shutting down"))
            with contextlib.suppress(Exception):
                await conn.websocket.close(code=1001, reason="hub_shutdown")

    def get(self, node_id: str) -> NodeConnection | None:
        return self._connections.get(node_id)

    def _fail_pending(self, conn: NodeConnection, exc: Exception) -> None:
        for req_id, fut in list(conn.pending.items()):
            if not fut.done():
                fut.set_exception(exc)
            conn.pending.pop(req_id, None)

    async def register(
        self,
        *,
        node_id: str,
        connection_epoch: int,
        websocket: WebSocket,
    ) -> NodeConnection:
        now = self._clock()
        new_conn = NodeConnection(
            node_id=node_id,
            connection_epoch=connection_epoch,
            websocket=websocket,
            connected_at=now,
            last_heartbeat_at=now,
        )
        old_conn: NodeConnection | None = None
        async with self._lock:
            old_conn = self._connections.get(node_id)
            if old_conn is not None and old_conn.connection_epoch >= connection_epoch:
                raise AppError(
                    ErrorCode.STALE_EPOCH,
                    f"Rejecting stale connection epoch {connection_epoch} <= {old_conn.connection_epoch}",
                )
            self._connections[node_id] = new_conn
            NODE_CONNECTIONS_ACTIVE.set(len(self._connections))

        if old_conn is not None:
            self._fail_pending(old_conn, AppError(ErrorCode.NODE_OFFLINE, "Replaced by newer connection"))
            with contextlib.suppress(Exception):
                await old_conn.websocket.close(code=4409, reason="replaced_by_new_connection")
        return new_conn

    async def unregister(
        self,
        node_id: str,
        connection_epoch: int,
        *,
        mark_degraded: bool = True,
        reason: str = "control_disconnected",
    ) -> bool:
        removed: NodeConnection | None = None
        async with self._lock:
            cur = self._connections.get(node_id)
            if cur is not None and cur.connection_epoch == connection_epoch:
                removed = self._connections.pop(node_id)
                NODE_CONNECTIONS_ACTIVE.set(len(self._connections))
        if removed is None:
            return False
        self._fail_pending(removed, AppError(ErrorCode.NODE_OFFLINE, f"Node disconnected: {reason}"))
        if mark_degraded and self._session_factory is not None:
            async with self._session_factory() as session:
                await mark_node_degraded_on_disconnect(
                    session,
                    node_id=node_id,
                    connection_epoch=connection_epoch,
                    reason=reason,
                    now=self._clock(),
                )
                await session.commit()
        return True

    def touch_heartbeat(self, node_id: str, connection_epoch: int) -> None:
        conn = self._connections.get(node_id)
        if conn is not None and conn.connection_epoch == connection_epoch:
            conn.last_heartbeat_at = self._clock()

    def resolve_command(
        self,
        *,
        node_id: str,
        connection_epoch: int,
        request_id: str,
        result: CommandResultPayload,
    ) -> bool:
        conn = self._connections.get(node_id)
        if conn is None or conn.connection_epoch != connection_epoch:
            return False
        fut = conn.pending.get(request_id)
        if fut is not None and not fut.done():
            fut.set_result(result)
            return True
        return False

    async def send_command(
        self,
        *,
        node_id: str,
        command_type: MessageType,
        payload: BaseModel | dict[str, Any],
        request_id: str,
        deadline_seconds: float,
    ) -> CommandResultPayload:
        conn = self._connections.get(node_id)
        if conn is None:
            CONTROL_COMMANDS_TOTAL.labels(command_type=command_type.value, outcome="offline").inc()
            raise AppError(ErrorCode.NODE_OFFLINE, f"Node {node_id} is not connected to hub")

        existing = conn.pending.get(request_id)
        if existing is not None:
            return await asyncio.wait_for(asyncio.shield(existing), timeout=deadline_seconds)

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[CommandResultPayload] = loop.create_future()
        conn.pending[request_id] = fut
        deadline_at = self._clock() + timedelta(seconds=deadline_seconds)
        env = build_envelope(
            command_type,
            node_id=node_id,
            connection_epoch=conn.connection_epoch,
            payload=payload,
            request_id=request_id,
            deadline_at=deadline_at,
        )
        try:
            await conn.send_envelope(env)
            res = await asyncio.wait_for(fut, timeout=deadline_seconds)
            outcome = "ok" if res.ok else "error"
            CONTROL_COMMANDS_TOTAL.labels(command_type=command_type.value, outcome=outcome).inc()
            return res
        except TimeoutError as exc:
            CONTROL_COMMANDS_TOTAL.labels(command_type=command_type.value, outcome="timeout").inc()
            raise AppError(
                ErrorCode.DEADLINE_EXCEEDED,
                f"Command {command_type.value} timed out waiting for node {node_id}",
                details={"node_id": node_id, "request_id": request_id, "reconcile_required": True},
            ) from exc
        except AppError:
            CONTROL_COMMANDS_TOTAL.labels(command_type=command_type.value, outcome="offline").inc()
            raise
        except Exception as exc:
            CONTROL_COMMANDS_TOTAL.labels(command_type=command_type.value, outcome="offline").inc()
            raise AppError(
                ErrorCode.NODE_OFFLINE,
                f"Failed sending command to node {node_id}: {exc}",
            ) from exc
        finally:
            conn.pending.pop(request_id, None)

    async def disconnect_node(self, node_id: str, *, code: int = 4401, reason: str = "revoked") -> bool:
        async with self._lock:
            conn = self._connections.pop(node_id, None)
            NODE_CONNECTIONS_ACTIVE.set(len(self._connections))
        if conn is None:
            return False
        self._fail_pending(conn, AppError(ErrorCode.NODE_OFFLINE, f"Disconnected: {reason}"))
        with contextlib.suppress(Exception):
            await conn.websocket.close(code=code, reason=reason)
        return True

    async def check_heartbeat_timeouts_once(self) -> list[str]:
        """Run one heartbeat timeout sweep using injected clock; returns timed-out node IDs."""
        if self._session_factory is None:
            return []
        now = self._clock()
        cutoff = now - timedelta(seconds=self._offline_after_seconds)
        expired_conns: list[NodeConnection] = []
        async with self._lock:
            for conn in list(self._connections.values()):
                if conn.last_heartbeat_at < cutoff:
                    expired_conns.append(conn)
                    self._connections.pop(conn.node_id, None)
            NODE_CONNECTIONS_ACTIVE.set(len(self._connections))

        for conn in expired_conns:
            CONTROL_HEARTBEAT_TIMEOUTS.inc()
            log.warning(
                "control_heartbeat_timeout",
                node_id=conn.node_id,
                connection_epoch=conn.connection_epoch,
                last_heartbeat_at=conn.last_heartbeat_at.isoformat(),
            )
            self._fail_pending(conn, AppError(ErrorCode.NODE_OFFLINE, "heartbeat_timeout"))
            with contextlib.suppress(Exception):
                await conn.websocket.close(code=4408, reason="heartbeat_timeout")

        async with self._session_factory() as session:
            marked = await mark_stale_nodes_offline(
                session,
                offline_after_seconds=self._offline_after_seconds,
                now=now,
            )
            await session.commit()
        for node_id in marked:
            if not any(c.node_id == node_id for c in expired_conns):
                CONTROL_HEARTBEAT_TIMEOUTS.inc()
                log.warning("control_heartbeat_timeout", node_id=node_id)
        return marked

    async def _watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(self._watchdog_interval_seconds)
            with contextlib.suppress(Exception):
                await self.check_heartbeat_timeouts_once()
