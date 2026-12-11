"""REST endpoints for instance targets, screenshot requests, uploads, and capture downloads."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, Field
from rbp_protocol import PrincipalRole
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.api.idempotency import execute_idempotent
from rbp_control.auth.authz import authorize_instance_access, get_administered_project_ids
from rbp_control.auth.dependencies import AuthContext, get_db_session, require_scopes
from rbp_control.captures.service import (
    create_screenshot_capture,
    delete_capture,
    fetch_capture_binary,
    fetch_capture_meta,
    handle_capture_upload,
    list_instance_targets,
)
from rbp_control.captures.storage import CaptureStore, LocalCaptureStore
from rbp_control.config import ControlSettings, get_settings
from rbp_control.db.models import Capture
from rbp_control.errors import get_request_id
from rbp_control.nodes.router import get_hub_client

router = APIRouter(tags=["captures"])


def get_capture_store(request: Request) -> CaptureStore:
    store: CaptureStore | None = getattr(request.app.state, "capture_store", None)
    if store is not None:
        return store
    cfg = get_settings()
    created = LocalCaptureStore(cfg.capture.storage_dir)
    request.app.state.capture_store = created
    return created


class TargetOut(BaseModel):
    target_id: str
    type: str
    title: str
    url: str
    attached: bool


class ScreenshotCreateRequest(BaseModel):
    format: str = "png"
    full_page: bool = False
    max_height_px: int = Field(default=16384, ge=1, le=16384)


class CaptureOut(BaseModel):
    id: str
    instance_id: str
    target_id: str
    lease_id: str | None
    requester_id: str
    format: str
    width: int | None
    height: int | None
    size_bytes: int | None
    sha256: str | None
    truncated: bool
    state: str
    error_code: str | None
    captured_at: datetime | None
    expires_at: datetime
    content_url: str | None = None


def _cap_to_out(cap: Capture) -> CaptureOut:
    return CaptureOut(
        id=cap.id,
        instance_id=cap.instance_id,
        target_id=cap.target_id,
        lease_id=cap.lease_id,
        requester_id=cap.requester_id,
        format=cap.format,
        width=cap.width,
        height=cap.height,
        size_bytes=cap.size_bytes,
        sha256=cap.sha256,
        truncated=cap.truncated,
        state=cap.state,
        error_code=cap.error_code,
        captured_at=cap.captured_at,
        expires_at=cap.expires_at,
        content_url=f"/api/v1/captures/{cap.id}/content" if cap.state == "COMPLETED" else None,
    )


@router.get("/api/v1/instances/{instance_id}/targets", response_model=list[TargetOut])
async def api_list_instance_targets(
    instance_id: str,
    ctx: AuthContext = Depends(require_scopes("browser:screenshot")),
    session: AsyncSession = Depends(get_db_session),
    request: Request = None,  # type: ignore[assignment]
) -> list[TargetOut]:
    items = await list_instance_targets(
        session,
        ctx,
        instance_id=instance_id,
        hub_client=get_hub_client(request),
    )
    return [TargetOut(**it) for it in items]


@router.get("/api/v1/instances/{instance_id}/captures", response_model=list[CaptureOut])
async def api_list_instance_captures(
    instance_id: str,
    ctx: AuthContext = Depends(require_scopes("browser:screenshot")),
    session: AsyncSession = Depends(get_db_session),
) -> list[CaptureOut]:
    await authorize_instance_access(session, ctx, instance_id, require_admin=False)
    stmt = select(Capture).where(Capture.instance_id == instance_id)
    if ctx.role == PrincipalRole.PLATFORM_ADMIN:
        pass
    elif ctx.role == PrincipalRole.PROJECT_ADMIN:
        admin_pids = await get_administered_project_ids(session, ctx.principal.id)
        if admin_pids:
            stmt = stmt.where(
                or_(
                    Capture.requester_id == ctx.principal.id,
                    Capture.project_id.in_(admin_pids),
                )
            )
        else:
            stmt = stmt.where(Capture.requester_id == ctx.principal.id)
    else:
        stmt = stmt.where(Capture.requester_id == ctx.principal.id)
    rows = (
        await session.execute(stmt.order_by(Capture.created_at.desc()).limit(100))
    ).scalars().all()
    return [_cap_to_out(c) for c in rows]


@router.post(
    "/api/v1/instances/{instance_id}/targets/{target_id}/screenshots",
    response_model=CaptureOut,
)
async def api_create_screenshot(
    instance_id: str,
    target_id: str,
    request: Request,
    response: Response,
    body: ScreenshotCreateRequest | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes("browser:screenshot")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> Any:
    req = body or ScreenshotCreateRequest()

    async def _run() -> tuple[int, dict[str, Any]]:
        status_code, cap = await create_screenshot_capture(
            session,
            ctx,
            instance_id=instance_id,
            target_id=target_id,
            full_page=req.full_page,
            max_height_px=req.max_height_px,
            fmt=req.format,
            settings=settings,
            hub_client=get_hub_client(request),
            db_engine=getattr(request.app.state, "db_engine", None),
            request_id=get_request_id(request),
            source_ip=request.client.host if request.client else None,
        )
        return status_code, _cap_to_out(cap).model_dump(mode="json")

    return await execute_idempotent(
        request,
        response,
        session=session,
        principal_id=ctx.principal.id,
        idempotency_key=idempotency_key,
        method="POST",
        path=f"/api/v1/instances/{instance_id}/targets/{target_id}/screenshots",
        body_obj=req.model_dump(mode="json"),
        retention_hours=settings.retention.idempotency_hours,
        now=None,
        fn=_run,
    )


@router.put("/api/v1/internal/captures/{capture_id}/upload", response_model=CaptureOut)
@router.put("/internal/captures/{capture_id}/upload", response_model=CaptureOut, include_in_schema=False)
async def api_upload_capture(
    capture_id: str,
    request: Request,
    x_upload_token: str | None = Header(default=None, alias="X-Upload-Token"),
    x_capture_sha256: str | None = Header(default=None, alias="X-Capture-Sha256"),
    x_capture_width: int | None = Header(default=None, alias="X-Capture-Width"),
    x_capture_height: int | None = Header(default=None, alias="X-Capture-Height"),
    x_capture_truncated: str | None = Header(default=None, alias="X-Capture-Truncated"),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> CaptureOut:
    raw_body = await request.body()
    cap = await handle_capture_upload(
        session,
        capture_id=capture_id,
        upload_token=x_upload_token,
        body=raw_body,
        declared_sha256=x_capture_sha256,
        width=x_capture_width,
        height=x_capture_height,
        truncated=(str(x_capture_truncated).lower() == "true"),
        max_upload_mb=settings.capture.max_upload_mb,
        capture_store=get_capture_store(request),
        pepper=settings.auth.server_pepper,
        reconnect_grace_seconds=settings.lease.reconnect_grace_seconds,
    )
    return _cap_to_out(cap)


@router.get("/api/v1/captures/{capture_id}", response_model=CaptureOut)
async def api_get_capture_meta(
    capture_id: str,
    ctx: AuthContext = Depends(require_scopes("browser:screenshot")),
    session: AsyncSession = Depends(get_db_session),
) -> CaptureOut:
    cap = await fetch_capture_meta(session, ctx, capture_id=capture_id)
    return _cap_to_out(cap)


@router.get("/api/v1/captures/{capture_id}/content")
async def api_download_capture(
    capture_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_scopes("browser:screenshot")),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    cap, data = await fetch_capture_binary(
        session,
        ctx,
        capture_id=capture_id,
        capture_store=get_capture_store(request),
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    return Response(
        content=data,
        media_type="image/png",
        headers={"X-Content-Sha256": cap.sha256 or ""},
    )


@router.delete("/api/v1/captures/{capture_id}", response_model=CaptureOut)
async def api_delete_capture(
    capture_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_scopes("browser:screenshot")),
    session: AsyncSession = Depends(get_db_session),
) -> CaptureOut:
    cap = await delete_capture(
        session,
        ctx,
        capture_id=capture_id,
        capture_store=get_capture_store(request),
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    return _cap_to_out(cap)
