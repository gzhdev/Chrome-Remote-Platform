"""FastAPI application factory for rbp-hub (Node Control WSS, Data Tunnels, CDP Gateway, Internal RPC)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from rbp_control.api.rate_limit import PrincipalRateLimiter
from rbp_control.config import ControlSettings, get_settings
from rbp_control.db.session import create_engine_and_factory
from rbp_control.errors import RequestIdAndHttpsMiddleware, register_exception_handlers
from rbp_control.health import create_health_router
from rbp_control.hub.control_ws import internal_nodes_router, ws_router
from rbp_control.hub.gateway import (
    TunnelCoordinator,
    create_hub_convergence_listener,
    gateway_ws_router,
    internal_leases_router,
    reconcile_hub_tunnels_once,
    reconcile_startup_tunnels,
)
from rbp_control.hub.registry import NodeConnectionRegistry
from rbp_control.internal_auth import require_internal_token
from rbp_control.logging import configure_logging
from rbp_control.metrics import create_metrics_router


def create_hub_app(
    settings: ControlSettings | None = None,
    *,
    db_engine: AsyncEngine | None = None,
    registry: NodeConnectionRegistry | None = None,
    coordinator: TunnelCoordinator | None = None,
    enable_convergence_listener: bool = True,
) -> FastAPI:
    cfg = settings or get_settings()
    configure_logging("rbp-hub", cfg.service.log_level)
    reg = registry or NodeConnectionRegistry(
        offline_after_seconds=cfg.node.offline_after_seconds,
    )
    coord = coordinator or TunnelCoordinator(
        buffer_limit_mb=cfg.cdp_gateway.buffer_limit_mb,
        max_message_mb=cfg.cdp_gateway.max_message_mb,
    )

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
        app.state.hub_registry = reg
        app.state.tunnel_coordinator = coord
        app.state.rate_limiter = PrincipalRateLimiter(
            rate_per_second=cfg.auth.rate_limit_rps,
            burst=cfg.auth.rate_limit_burst,
        )
        reg.bind_session_factory(factory)
        reg.start_watchdog()

        try:
            async with factory() as session:
                await reconcile_startup_tunnels(session)
                await session.commit()
        except Exception:
            # Allow rbp-hub process to start (/healthz=200, /readyz=503) even if PG is down
            pass

        listener = None
        reconcile_task: asyncio.Task[None] | None = None
        if enable_convergence_listener:
            listener = create_hub_convergence_listener(
                database_url=cfg.database_url,
                coord=coord,
                registry=reg,
                session_factory=factory,
            )
            await listener.start()

            async def _periodic_reconcile() -> None:
                while True:
                    await asyncio.sleep(30.0)
                    with contextlib.suppress(Exception):
                        await reconcile_hub_tunnels_once(
                            coord=coord,
                            registry=reg,
                            session_factory=factory,
                        )

            reconcile_task = asyncio.create_task(_periodic_reconcile(), name="hub-tunnel-reconcile")

        try:
            yield
        finally:
            if reconcile_task is not None and not reconcile_task.done():
                reconcile_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reconcile_task
            if listener is not None:
                await listener.stop()
            await coord.close_all(reason="hub_shutdown")
            await reg.stop_watchdog()
            if owns_engine:
                await engine.dispose()

    app = FastAPI(title="RBP Hub / CDP Gateway", version="0.1.0", lifespan=lifespan)
    if settings is not None:
        app.dependency_overrides[get_settings] = lambda: cfg
    app.state.settings = cfg
    app.state.hub_registry = reg
    app.state.tunnel_coordinator = coord
    if db_engine is not None:
        factory = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
        app.state.db_engine = db_engine
        app.state.session_factory = factory
        reg.bind_session_factory(factory)
    app.add_middleware(RequestIdAndHttpsMiddleware, environment=cfg.service.environment)
    register_exception_handlers(app)
    app.include_router(create_health_router("rbp-hub"))
    app.include_router(create_metrics_router())
    app.include_router(ws_router)
    app.include_router(gateway_ws_router)
    app.include_router(internal_nodes_router)
    app.include_router(internal_leases_router)

    internal_router = APIRouter(
        prefix="/internal/v1",
        dependencies=[Depends(require_internal_token)],
        tags=["internal"],
    )

    @internal_router.get("/ping")
    async def internal_ping() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(internal_router)
    return app
