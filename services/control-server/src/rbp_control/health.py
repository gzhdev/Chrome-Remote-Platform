"""Health and readiness probe routes (/healthz and /readyz)."""

from __future__ import annotations

import asyncio
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from rbp_control import __version__

REQUIRED_ALEMBIC_HEAD = "a2f8c31e9012"


@lru_cache(maxsize=1)
def get_required_alembic_heads() -> frozenset[str]:
    """Return required Alembic head revision(s) for this application build."""
    try:
        from alembic.config import Config as AlembicConfig
        from alembic.script import ScriptDirectory

        pkg_root = Path(__file__).resolve().parents[2]
        alembic_dir = pkg_root / "alembic"
        if alembic_dir.is_dir():
            cfg = AlembicConfig()
            cfg.set_main_option("script_location", str(alembic_dir))
            script = ScriptDirectory.from_config(cfg)
            heads = tuple(script.get_heads())
            if heads:
                return frozenset(heads)
    except Exception:
        pass
    return frozenset({REQUIRED_ALEMBIC_HEAD})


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
            required_heads = get_required_alembic_heads()
            if rev not in required_heads:
                return JSONResponse(
                    status_code=503,
                    content={
                        "status": "unavailable",
                        "reason": "migration_outdated",
                        "migration": rev,
                        "required": sorted(required_heads),
                    },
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
