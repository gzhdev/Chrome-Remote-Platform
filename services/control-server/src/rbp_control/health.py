"""Health and readiness probe routes (/healthz and /readyz)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from rbp_control import __version__


def create_health_router(component: str) -> APIRouter:
    router = APIRouter(tags=["health"])

    @router.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "component": component, "version": __version__}

    @router.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        engine: AsyncEngine | None = getattr(request.app.state, "db_engine", None)
        if engine is None:
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "reason": "database_not_configured"},
            )
        try:

            async def _probe() -> str | None:
                async with engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))
                    res = await conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
                    return res.scalar_one_or_none()

            rev = await asyncio.wait_for(_probe(), timeout=2.0)
            if not rev:
                return JSONResponse(
                    status_code=503,
                    content={"status": "unavailable", "reason": "migrations_not_applied"},
                )
        except Exception as exc:
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "reason": type(exc).__name__},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ready", "component": component, "migration": rev, "version": __version__},
        )

    return router
