"""Background task framework with PostgreSQL advisory lock leader election."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

logger = structlog.get_logger("rbp.tasks")

LEADER_ADVISORY_LOCK_ID = 782910441


@dataclass
class ScheduledTask:
    name: str
    interval_seconds: float
    coro_fn: Callable[[], Awaitable[None]]
    wake_event: asyncio.Event | None = None


class LeaderTaskRunner:
    """Runs periodic background tasks only while holding a PG session advisory lock."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        lock_id: int = LEADER_ADVISORY_LOCK_ID,
        acquire_retry_seconds: float = 2.0,
    ) -> None:
        self.engine = engine
        self.lock_id = lock_id
        self.acquire_retry_seconds = acquire_retry_seconds
        self._tasks: list[ScheduledTask] = []
        self._stop_event = asyncio.Event()
        self._worker_tasks: list[asyncio.Task[None]] = []
        self._leader_conn: AsyncConnection | None = None
        self.is_leader = False

    def register(
        self,
        name: str,
        interval_seconds: float,
        coro_fn: Callable[[], Awaitable[None]],
        wake_event: asyncio.Event | None = None,
    ) -> None:
        self._tasks.append(
            ScheduledTask(
                name=name,
                interval_seconds=interval_seconds,
                coro_fn=coro_fn,
                wake_event=wake_event,
            )
        )

    async def _acquire_leader(self) -> bool:
        try:
            if self._leader_conn is None:
                self._leader_conn = await self.engine.connect()
            res = await self._leader_conn.execute(
                text("SELECT pg_try_advisory_lock(:lock_id)"),
                {"lock_id": self.lock_id},
            )
            acquired = bool(res.scalar())
            self.is_leader = acquired
            return acquired
        except Exception as exc:
            logger.warning("advisory_lock_error", error=type(exc).__name__)
            await self._release_leader_conn()
            self.is_leader = False
            return False

    async def _release_leader_conn(self) -> None:
        if self._leader_conn is not None:
            try:
                if self.is_leader:
                    await self._leader_conn.execute(
                        text("SELECT pg_advisory_unlock(:lock_id)"),
                        {"lock_id": self.lock_id},
                    )
            except Exception:
                pass
            try:
                await self._leader_conn.close()
            except Exception:
                pass
            self._leader_conn = None
        self.is_leader = False

    async def _run_loop(self, spec: ScheduledTask) -> None:
        while not self._stop_event.is_set():
            if self.is_leader:
                try:
                    await spec.coro_fn()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception("background_task_error", task=spec.name, error=type(exc).__name__)

            if spec.wake_event is not None:
                stop_wait = asyncio.create_task(self._stop_event.wait())
                wake_wait = asyncio.create_task(spec.wake_event.wait())
                try:
                    done, pending = await asyncio.wait(
                        {stop_wait, wake_wait},
                        timeout=spec.interval_seconds,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if wake_wait in done:
                        spec.wake_event.clear()
                except asyncio.CancelledError:
                    stop_wait.cancel()
                    wake_wait.cancel()
                    raise
            else:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=spec.interval_seconds)
                except TimeoutError:
                    pass

    async def _leader_loop(self) -> None:
        while not self._stop_event.is_set():
            if not self.is_leader:
                if await self._acquire_leader():
                    logger.info("leader_acquired", lock_id=self.lock_id)
            else:
                try:
                    assert self._leader_conn is not None
                    await self._leader_conn.execute(text("SELECT 1"))
                except Exception:
                    logger.warning("leader_connection_lost")
                    await self._release_leader_conn()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.acquire_retry_seconds)
            except TimeoutError:
                pass

    async def start(self) -> None:
        self._stop_event.clear()
        await self._acquire_leader()
        self._worker_tasks = [asyncio.create_task(self._leader_loop(), name="leader-election")]
        for spec in self._tasks:
            self._worker_tasks.append(asyncio.create_task(self._run_loop(spec), name=f"bg-{spec.name}"))

    async def stop(self) -> None:
        self._stop_event.set()
        for t in self._worker_tasks:
            t.cancel()
        if self._worker_tasks:
            await asyncio.gather(*self._worker_tasks, return_exceptions=True)
        self._worker_tasks.clear()
        await self._release_leader_conn()
