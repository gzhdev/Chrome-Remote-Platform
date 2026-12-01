"""FastAPI application factory for rbp-api (REST / Scheduling / Leases / Captures / Tasks)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from rbp_control.api.rate_limit import PrincipalRateLimiter
from rbp_control.api.tasks import LeaderTaskRunner
from rbp_control.audit.router import router as audit_router
from rbp_control.audit.service import purge_expired_audit_events
from rbp_control.auth.router import router as auth_router
from rbp_control.captures.router import router as captures_router
from rbp_control.captures.service import purge_expired_captures
from rbp_control.captures.storage import CaptureStore, LocalCaptureStore
from rbp_control.config import ControlSettings, get_settings
from rbp_control.db.session import create_engine_and_factory
from rbp_control.errors import RequestIdAndHttpsMiddleware, register_exception_handlers
from rbp_control.health import create_health_router
from rbp_control.instances.router import router as instances_router
from rbp_control.leases.router import router as leases_router
from rbp_control.leases.service import (
    bind_lease_hub_client,
    install_auth_lease_revocation_hook,
    purge_expired_leases_and_tunnels,
    scan_leases_once,
)
from rbp_control.logging import configure_logging
from rbp_control.metrics import create_metrics_router
from rbp_control.nodes.hub_client import HubClient
from rbp_control.nodes.router import router as nodes_router
from rbp_control.nodes.service import mark_stale_nodes_offline
from rbp_control.profiles.router import router as profiles_router
from rbp_control.scheduling.router import router as scheduling_router
from rbp_control.scheduling.service import dispatch_waiting_acquisitions, reap_idle_instances

API_LEADER_LOCK_ID = 77331100


def create_api_app(
    settings: ControlSettings | None = None,
    *,
    db_engine: AsyncEngine | None = None,
    hub_client: HubClient | None = None,
    capture_store: CaptureStore | None = None,
    enable_leader_tasks: bool = True,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    configure_logging("rbp-api", cfg.service.log_level)
    now_fn = clock or (lambda: datetime.now(UTC))
    effective_hub_client = hub_client or HubClient(
        hub_base_url=cfg.internal.hub_base_url,
        internal_token=cfg.internal.rpc_token,
        default_timeout_seconds=cfg.internal.rpc_timeout_seconds,
    )
    effective_capture_store: CaptureStore = capture_store or LocalCaptureStore(cfg.capture.storage_dir)
    bind_lease_hub_client(effective_hub_client)
    install_auth_lease_revocation_hook()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owns_engine = False
        engine = db_engine
        if engine is None:
            engine, factory = create_engine_and_factory(cfg.database_url)
            owns_engine = True
        else:
            factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        app.state.settings = cfg
        app.state.db_engine = engine
        app.state.session_factory = factory
        app.state.capture_store = effective_capture_store
        app.state.rate_limiter = PrincipalRateLimiter(
            rate_per_second=cfg.auth.rate_limit_rps,
            burst=cfg.auth.rate_limit_burst,
        )

        leader_runner: LeaderTaskRunner | None = None
        if enable_leader_tasks:
            leader_runner = LeaderTaskRunner(engine, lock_id=API_LEADER_LOCK_ID)

            async def _offline_fallback_sweep() -> None:
                async with factory() as session:
                    await mark_stale_nodes_offline(
                        session,
                        offline_after_seconds=cfg.node.offline_after_seconds,
                        now=now_fn(),
                    )
                    await session.commit()

            async def _lease_scanner_tick() -> None:
                async with factory() as session:
                    await scan_leases_once(
                        session,
                        hub_client=effective_hub_client,
                        reconnect_grace_seconds=cfg.lease.reconnect_grace_seconds,
                        now=now_fn(),
                    )

            async def _queue_dispatch_tick() -> None:
                async with factory() as session:
                    await dispatch_waiting_acquisitions(
                        session,
                        settings=cfg,
                        hub_client=effective_hub_client,
                        now_fn=now_fn,
                    )

            async def _idle_reaper_tick() -> None:
                async with factory() as session:
                    await reap_idle_instances(
                        session,
                        idle_ttl_seconds=cfg.scheduler.idle_instance_ttl_seconds,
                        hub_client=effective_hub_client,
                        now=now_fn(),
                    )

            async def _retention_cleanup_tick() -> None:
                async with factory() as session:
                    await purge_expired_captures(
                        session,
                        capture_store=effective_capture_store,
                        now=now_fn(),
                    )
                    await purge_expired_leases_and_tunnels(
                        session,
                        retention_days=cfg.retention.lease_tunnel_days,
                        now=now_fn(),
                    )
                    await purge_expired_audit_events(
                        session,
                        retention_days=cfg.retention.audit_days,
                        now=now_fn(),
                    )
                    await session.commit()

            leader_runner.register("stale_node_offline", 5.0, _offline_fallback_sweep)
            leader_runner.register(
                "lease_scanner", float(cfg.lease.scanner_interval_seconds), _lease_scanner_tick
            )
            leader_runner.register(
                "queue_dispatcher",
                float(cfg.scheduler.queue_poll_interval_seconds),
                _queue_dispatch_tick,
            )
            leader_runner.register(
                "idle_reaper",
                float(cfg.scheduler.idle_reap_interval_seconds),
                _idle_reaper_tick,
            )
            leader_runner.register(
                "retention_cleanup",
                float(cfg.retention.cleanup_interval_seconds),
                _retention_cleanup_tick,
            )
            await leader_runner.start()

        try:
            yield
        finally:
            if leader_runner is not None:
                await leader_runner.stop()
            if owns_engine:
                await engine.dispose()

    app = FastAPI(title="RBP Control API", version="0.1.0", lifespan=lifespan)
    if settings is not None:
        app.dependency_overrides[get_settings] = lambda: cfg
    app.state.settings = cfg
    app.state.clock = now_fn
    app.state.hub_client = effective_hub_client
    app.state.capture_store = effective_capture_store
    if db_engine is not None:
        app.state.db_engine = db_engine
        app.state.session_factory = async_sessionmaker(
            db_engine, expire_on_commit=False, class_=AsyncSession
        )
    app.add_middleware(RequestIdAndHttpsMiddleware, environment=cfg.service.environment)
    register_exception_handlers(app)
    app.include_router(create_health_router("rbp-api"))
    app.include_router(create_metrics_router())
    app.include_router(auth_router)
    app.include_router(audit_router)
    app.include_router(nodes_router)
    app.include_router(profiles_router)
    app.include_router(leases_router)
    app.include_router(scheduling_router)
    app.include_router(instances_router)
    app.include_router(captures_router)
    return app
