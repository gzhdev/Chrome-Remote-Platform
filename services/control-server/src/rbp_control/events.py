"""PostgreSQL LISTEN/NOTIFY event bus with reconnect and resubscribe."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

import asyncpg
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger("rbp.events")

VALID_CHANNELS = frozenset({"instance_changed", "node_changed", "lease_changed"})


def _to_asyncpg_dsn(sqlalchemy_url: str) -> str:
    if sqlalchemy_url.startswith("postgresql+asyncpg://"):
        return "postgresql://" + sqlalchemy_url.removeprefix("postgresql+asyncpg://")
    return sqlalchemy_url


async def notify_event(session: AsyncSession, channel: str, resource_id: str) -> None:
    """Emit a PG NOTIFY with only the resource ID as payload."""
    if channel not in VALID_CHANNELS:
        raise ValueError(f"Unsupported NOTIFY channel: {channel}")
    await session.execute(
        text("SELECT pg_notify(:channel, :payload)"),
        {"channel": channel, "payload": resource_id},
    )


class PgEventListener:
    """Resilient asyncpg LISTEN subscriber that reconnects and resubscribes on drop."""

    def __init__(
        self,
        database_url: str,
        channels: list[str],
        on_event: Callable[[str, str], Awaitable[None]],
        *,
        reconnect_delay_seconds: float = 1.0,
    ) -> None:
        for ch in channels:
            if ch not in VALID_CHANNELS:
                raise ValueError(f"Unsupported channel: {ch}")
        self.dsn = _to_asyncpg_dsn(database_url)
        self.channels = list(channels)
        self.on_event = on_event
        self.reconnect_delay_seconds = reconnect_delay_seconds
        self._stop_event = asyncio.Event()
        self._connected_event = asyncio.Event()
        self._conn: asyncpg.Connection | None = None
        self._task: asyncio.Task[None] | None = None
        self._dispatch_tasks: set[asyncio.Task[None]] = set()

    def _handle_notification(
        self,
        _conn: asyncpg.Connection,
        _pid: int,
        channel: str,
        payload: str,
    ) -> None:
        task = asyncio.create_task(self.on_event(channel, payload))
        self._dispatch_tasks.add(task)
        task.add_done_callback(self._dispatch_tasks.discard)

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            conn: asyncpg.Connection | None = None
            try:
                conn = await asyncpg.connect(self.dsn)
                self._conn = conn
                conn_closed = asyncio.Event()
                conn.add_termination_listener(lambda _c, ev=conn_closed: ev.set())
                for ch in self.channels:
                    await conn.add_listener(ch, self._handle_notification)
                self._connected_event.set()
                logger.info("pg_listen_subscribed", channels=self.channels)

                while not self._stop_event.is_set() and not conn_closed.is_set():
                    await conn.execute("SELECT 1")
                    stop_wait = asyncio.create_task(self._stop_event.wait())
                    drop_wait = asyncio.create_task(conn_closed.wait())
                    done, pending = await asyncio.wait(
                        {stop_wait, drop_wait},
                        timeout=5.0,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if drop_wait in done:
                        raise ConnectionError("PG LISTEN connection terminated")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._connected_event.clear()
                logger.warning("pg_listen_reconnecting", error=type(exc).__name__)
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self.reconnect_delay_seconds,
                    )
                except TimeoutError:
                    pass
            finally:
                self._connected_event.clear()
                self._conn = None
                if conn is not None:
                    try:
                        await conn.close()
                    except Exception:
                        pass

    async def start(self) -> None:
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run(), name="pg-event-listener")

    async def wait_connected(self, wait_seconds: float = 5.0) -> None:
        await asyncio.wait_for(self._connected_event.wait(), timeout=wait_seconds)

    async def drop_connection_for_test(self) -> None:
        """Close the underlying asyncpg connection to test automatic reconnect."""
        if self._conn is not None:
            self._connected_event.clear()
            await self._conn.close()

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._dispatch_tasks:
            for t in list(self._dispatch_tasks):
                if not t.done():
                    t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*self._dispatch_tasks, return_exceptions=True)
            self._dispatch_tasks.clear()
