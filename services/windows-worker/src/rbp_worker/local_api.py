"""Loopback-only local diagnostic HTTP API (127.0.0.1:8765, token protected)."""

from __future__ import annotations

import hmac
import secrets
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException

from rbp_worker.config import WorkerSettings
from rbp_worker.instance_manager import InstanceManager
from rbp_worker.store import WorkerStore


def create_local_diagnostic_app(
    settings: WorkerSettings,
    store: WorkerStore,
    manager: InstanceManager,
) -> FastAPI:
    """Create loopback-only local FastAPI diagnostic app requiring Bearer local token."""
    token = settings.local_api_token or secrets.token_urlsafe(32)
    settings.local_api_token = token

    async def require_local_token(
        authorization: str | None = Header(default=None, alias="Authorization"),
    ) -> None:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing local worker token")
        supplied = authorization.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")):
            raise HTTPException(status_code=401, detail="Invalid local worker token")

    app = FastAPI(title="RBP Worker Local Diagnostics", version=settings.worker_version)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/runtime", dependencies=[Depends(require_local_token)])
    async def runtime_status() -> dict[str, Any]:
        return {
            "max_instances": settings.max_instances,
            "occupied_instances": manager.occupied_count(),
            "cpu_soft_limit_percent": settings.cpu_soft_limit_percent,
            "min_free_memory_mb": settings.min_free_memory_mb,
            "chrome_path": str(settings.chrome_path),
        }

    @app.get("/instances", dependencies=[Depends(require_local_token)])
    async def list_instances() -> list[dict[str, Any]]:
        return [
            {
                "instance_id": r.instance_id,
                "profile_id": r.profile_id,
                "profile_mode": r.profile_mode,
                "state": r.state,
                "generation": r.generation,
                "pid": r.pid,
                "last_error": r.last_error,
            }
            for r in store.list_instances()
        ]

    return app
