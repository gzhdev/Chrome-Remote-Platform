"""Data tunnel manager for outbound /ws/v1/nodes/tunnel -> local loopback Chrome CDP."""

from __future__ import annotations

import asyncio
import contextlib
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
import websockets
from rbp_protocol import ErrorCode, OpenTunnelPayload
from websockets.exceptions import ConnectionClosed

from rbp_worker.instance_manager import InstanceError, InstanceManager
from rbp_worker.store import WorkerStore

log = structlog.get_logger("rbp_worker.tunnel_manager")

MAX_TUNNEL_FRAME_BYTES = 32 * 1024 * 1024  # 32 MiB
MAX_TUNNEL_BUFFER_BYTES = 64 * 1024 * 1024  # 64 MiB
MAX_WS_QUEUE_FRAMES = 1  # Bound protocol queue to 1 max frame so buffer stays inside 64 MiB budget


@dataclass
class ActiveTunnel:
    tunnel_id: str
    instance_id: str
    lease_epoch: int
    task: asyncio.Task[None]


class TunnelManager:
    """Manages active outbound data tunnels and lease-epoch fencing on the node."""

    def __init__(
        self,
        *,
        tunnel_ws_url: str,
        store: WorkerStore,
        instance_manager: InstanceManager,
        ssl_context: ssl.SSLContext | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._tunnel_ws_url = tunnel_ws_url
        self._store = store
        self._instances = instance_manager
        self._ssl_context = ssl_context
        self._clock = clock or (lambda: datetime.now(UTC))
        self._tunnels: dict[str, ActiveTunnel] = {}
        self._lock = asyncio.Lock()

    def active_count(self) -> int:
        return len(self._tunnels)

    async def open_tunnel(
        self,
        payload: OpenTunnelPayload,
        *,
        node_id: str,
        node_credential: str,
        connection_epoch: int,
        handshake_ready: bool,
    ) -> dict[str, Any]:
        """Validate fencing, generation, expiry, and launch background data tunnel relay."""
        if not handshake_ready:
            raise InstanceError(
                ErrorCode.HANDSHAKE_INCOMPLETE,
                "Cannot open tunnel before SNAPSHOT_ACK completes",
            )
        if payload.connection_epoch != connection_epoch:
            raise InstanceError(
                ErrorCode.STALE_EPOCH,
                f"Stale connection_epoch {payload.connection_epoch} != {connection_epoch}",
            )
        expires_at = payload.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at <= self._clock():
            raise InstanceError(ErrorCode.DEADLINE_EXCEEDED, "OPEN_TUNNEL ticket expired")

        fenced = self._store.get_fenced_epoch(payload.instance_id)
        cur_row = self._store.get_instance(payload.instance_id)
        if payload.lease_epoch <= fenced or (
            cur_row is not None and payload.lease_epoch < cur_row.lease_epoch
        ):
            raise InstanceError(
                ErrorCode.STALE_EPOCH,
                f"Lease epoch {payload.lease_epoch} fenced or superseded (fenced={fenced})",
            )

        cdp_port, browser_ws_path = self._instances.resolve_local_cdp_target(
            payload.instance_id,
            generation=payload.instance_generation,
        )
        self._store.advance_lease_epoch(payload.instance_id, payload.lease_epoch)
        local_ws_url = f"ws://127.0.0.1:{cdp_port}{browser_ws_path}"

        async with self._lock:
            # Close any existing tunnel for the same instance before opening a newer one
            for old_tid, old_tun in list(self._tunnels.items()):
                if old_tun.instance_id == payload.instance_id:
                    old_tun.task.cancel()
                    self._tunnels.pop(old_tid, None)

            task = asyncio.create_task(
                self._relay_loop(
                    tunnel_id=payload.tunnel_id,
                    tunnel_nonce=payload.tunnel_nonce,
                    instance_id=payload.instance_id,
                    node_id=node_id,
                    node_credential=node_credential,
                    connection_epoch=connection_epoch,
                    local_ws_url=local_ws_url,
                ),
                name=f"tunnel-{payload.tunnel_id}",
            )
            self._tunnels[payload.tunnel_id] = ActiveTunnel(
                tunnel_id=payload.tunnel_id,
                instance_id=payload.instance_id,
                lease_epoch=payload.lease_epoch,
                task=task,
            )

        return {"tunnel_id": payload.tunnel_id, "instance_id": payload.instance_id}

    async def _cancel_and_drain(self, tunnels: list[ActiveTunnel]) -> None:
        for tun in tunnels:
            tun.task.cancel()
        cur = asyncio.current_task()
        for tun in tunnels:
            try:
                await asyncio.wait_for(tun.task, timeout=2.0)
            except asyncio.CancelledError:
                if cur is not None and cur.cancelling() > 0:
                    raise
            except Exception:
                pass

    async def close_tunnel(
        self,
        *,
        instance_id: str,
        fence_epoch: int,
        tunnel_id: str | None = None,
        reason: str = "lease_ended",
    ) -> int:
        """Persist fence_epoch BEFORE closing matching tunnels."""
        self._store.set_fenced_epoch(instance_id, fence_epoch)
        to_cancel: list[ActiveTunnel] = []
        async with self._lock:
            for tid, tun in list(self._tunnels.items()):
                if tun.instance_id == instance_id and (tunnel_id is None or tid == tunnel_id):
                    to_cancel.append(self._tunnels.pop(tid))

        await self._cancel_and_drain(to_cancel)

        log.info(
            "tunnel_closed",
            instance_id=instance_id,
            fence_epoch=fence_epoch,
            closed_count=len(to_cancel),
            reason=reason,
        )
        return len(to_cancel)

    async def close_all(self, *, reason: str = "control_disconnected") -> int:
        """Close active relay tasks on control drop WITHOUT permanently fencing valid lease epochs."""
        async with self._lock:
            tunnels = list(self._tunnels.values())
            self._tunnels.clear()
        await self._cancel_and_drain(tunnels)
        if tunnels:
            log.warning("tunnels_self_fenced", closed_count=len(tunnels), reason=reason)
        return len(tunnels)

    async def _relay_loop(
        self,
        *,
        tunnel_id: str,
        tunnel_nonce: str,
        instance_id: str,
        node_id: str,
        node_credential: str,
        connection_epoch: int,
        local_ws_url: str,
    ) -> None:
        headers = {
            "Authorization": f"Bearer {node_credential}",
            "X-Tunnel-Id": tunnel_id,
            "X-Tunnel-Nonce": tunnel_nonce,
            "X-Node-Id": node_id,
            "X-Connection-Epoch": str(connection_epoch),
        }
        connect_kwargs: dict[str, Any] = {
            "additional_headers": headers,
            "proxy": None,
            "max_size": MAX_TUNNEL_FRAME_BYTES,
            "max_queue": MAX_WS_QUEUE_FRAMES,
            "ping_interval": 20.0,
            "ping_timeout": 20.0,
        }
        if self._tunnel_ws_url.startswith("wss://") and self._ssl_context is not None:
            connect_kwargs["ssl"] = self._ssl_context

        try:
            # Verify local Chrome CDP WebSocket is ready BEFORE dialing Hub so Hub never pairs a dead tunnel
            async with (
                websockets.connect(
                    local_ws_url,
                    proxy=None,
                    max_size=MAX_TUNNEL_FRAME_BYTES,
                    max_queue=MAX_WS_QUEUE_FRAMES,
                    open_timeout=5.0,
                ) as local_ws,
                websockets.connect(self._tunnel_ws_url, **connect_kwargs) as remote_ws,
            ):
                async def _pump(src: Any, dst: Any) -> None:
                    with contextlib.suppress(ConnectionClosed, OSError):
                        async for frame in src:
                            frame_len = len(frame.encode("utf-8")) if isinstance(frame, str) else len(frame)
                            if frame_len > MAX_TUNNEL_FRAME_BYTES:
                                await dst.close(code=1009, reason="frame_too_large")
                                await src.close(code=1009, reason="frame_too_large")
                                break
                            await dst.send(frame)

                t_r2l = asyncio.create_task(_pump(remote_ws, local_ws))
                t_l2r = asyncio.create_task(_pump(local_ws, remote_ws))
                done, pending = await asyncio.wait(
                    [t_r2l, t_l2r], return_when=asyncio.FIRST_COMPLETED
                )
                for p in pending:
                    p.cancel()
                    with contextlib.suppress(BaseException):
                        await p
                for d in done:
                    with contextlib.suppress(BaseException):
                        d.result()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("tunnel_relay_ended", tunnel_id=tunnel_id, instance_id=instance_id, error=str(exc))
        finally:
            async with self._lock:
                cur = self._tunnels.get(tunnel_id)
                if cur is not None and cur.task is asyncio.current_task():
                    self._tunnels.pop(tunnel_id, None)
