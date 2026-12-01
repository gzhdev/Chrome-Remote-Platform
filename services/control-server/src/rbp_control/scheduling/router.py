"""Scheduling & async acquisition request REST API endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, Field
from rbp_protocol import AcquisitionState, ErrorCode, PrincipalRole
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.api.idempotency import execute_idempotent
from rbp_control.api.pagination import decode_ts_id_cursor, slice_ts_id_page, validate_limit
from rbp_control.audit.service import record_audit_event
from rbp_control.auth.authz import get_administered_project_ids
from rbp_control.auth.dependencies import (
    AuthContext,
    get_auth_context,
    get_db_session,
    require_scopes,
)
from rbp_control.config import ControlSettings, get_settings
from rbp_control.db.models import AcquisitionRequest, BrowserProfile, Lease
from rbp_control.errors import AppError, get_request_id
from rbp_control.leases.router import LeaseOut
from rbp_control.leases.service import reconcile_created_entries
from rbp_control.nodes.router import get_hub_client
from rbp_control.scheduling.service import acquire_browser_lease, authorize_acquisition_request

router = APIRouter(prefix="/api/v1", tags=["scheduling"])


class AcquireConstraints(BaseModel):
    node_tags: list[str] = Field(default_factory=list)
    browser: str = "chrome"


class LeaseAcquireRequest(BaseModel):
    profile_id: str | None = None
    reuse: bool = True
    wait_timeout_seconds: int = Field(default=0, ge=0)
    constraints: AcquireConstraints = Field(default_factory=AcquireConstraints)


class AcquireAcceptedResponse(BaseModel):
    acquisition_request_id: str
    state: str
    deadline_at: datetime


class AcquisitionStatusOut(BaseModel):
    id: str
    state: str
    lease: LeaseOut | None = None
    error_code: str | None = None
    error_details: dict[str, Any] | None = None
    deadline_at: datetime


class AcquisitionListResponse(BaseModel):
    items: list[AcquisitionStatusOut]
    next_cursor: str | None = None


def _lease_to_out(
    lease: Lease,
    renew_every_seconds: int,
    reconnect_grace_seconds: int = 60,
) -> LeaseOut:
    return LeaseOut(
        id=lease.id,
        instance_id=lease.instance_id,
        principal_id=lease.principal_id,
        profile_id=lease.profile_id,
        node_id=lease.node_id,
        instance_generation=lease.instance_generation,
        lease_epoch=lease.lease_epoch,
        state=lease.state,
        expires_at=lease.expires_at,
        grace_until=lease.grace_until,
        released_at=lease.released_at,
        revoke_reason=lease.revoke_reason,
        renew_after_seconds=renew_every_seconds,
        reconnect_grace_seconds=reconnect_grace_seconds,
    )


@router.post("/leases/acquire")
async def api_acquire_lease(
    request: Request,
    response: Response,
    body: LeaseAcquireRequest | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes("browser:acquire")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> Any:
    req = body or LeaseAcquireRequest()
    payload_dict = req.model_dump(mode="json")
    hub_client = get_hub_client(request)
    clock_fn = getattr(request.app.state, "clock", None)
    live_clock = clock_fn if callable(clock_fn) else None
    created_tracker: list[dict[str, Any]] = []

    async def _run() -> tuple[int, dict[str, Any]]:
        outcome = await acquire_browser_lease(
            session,
            ctx,
            profile_id=req.profile_id,
            reuse=req.reuse,
            wait_timeout_seconds=req.wait_timeout_seconds,
            node_tags=req.constraints.node_tags,
            browser=req.constraints.browser,
            settings=settings,
            hub_client=hub_client,
            request_id=get_request_id(request),
            source_ip=request.client.host if request.client else None,
            now=None,
            now_fn=live_clock,
            commit_final=(idempotency_key is None),
            created_tracker=created_tracker,
        )
        if outcome.lease is not None:
            resp_obj = _lease_to_out(
                outcome.lease,
                settings.lease.renew_every_seconds,
                settings.lease.reconnect_grace_seconds,
            ).model_dump(mode="json")
        else:
            assert outcome.acquisition_request is not None
            resp_obj = AcquireAcceptedResponse(
                acquisition_request_id=outcome.acquisition_request.id,
                state=outcome.acquisition_request.state,
                deadline_at=outcome.acquisition_request.deadline_at,
            ).model_dump(mode="json")
        return outcome.status_code, resp_obj

    return await execute_idempotent(
        request,
        response,
        session=session,
        principal_id=ctx.principal.id,
        idempotency_key=idempotency_key,
        method="POST",
        path="/api/v1/leases/acquire",
        body_obj=payload_dict,
        retention_hours=settings.retention.idempotency_hours,
        now=live_clock() if live_clock is not None else None,
        fn=_run,
        commit_in_caller_session=True,
        on_superseded=lambda s: reconcile_created_entries(
            s, hub_client=hub_client, entries=created_tracker, reason="acquire_idempotency_superseded"
        ),
    )


@router.get("/acquisition-requests/{acquisition_id}", response_model=AcquisitionStatusOut)
async def api_get_acquisition_request(
    acquisition_id: str,
    ctx: AuthContext = Depends(require_scopes("browser:acquire")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> AcquisitionStatusOut:
    acq = await authorize_acquisition_request(session, ctx, acquisition_id)
    lease_out: LeaseOut | None = None
    if acq.lease_id:
        lease = await session.get(Lease, acq.lease_id)
        if lease is not None:
            lease_out = _lease_to_out(
                lease,
                settings.lease.renew_every_seconds,
                settings.lease.reconnect_grace_seconds,
            )
    return AcquisitionStatusOut(
        id=acq.id,
        state=acq.state,
        lease=lease_out,
        error_code=acq.error_code,
        error_details=acq.error_details,
        deadline_at=acq.deadline_at,
    )


@router.get("/acquisition-requests", response_model=AcquisitionListResponse)
async def api_list_acquisition_requests(
    state: str | None = None,
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
    ctx: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db_session),
) -> AcquisitionListResponse:
    has_admin = "admin:leases" in ctx.effective_scopes
    if not has_admin and "browser:acquire" not in ctx.effective_scopes:
        raise AppError(ErrorCode.FORBIDDEN, "Missing browser:acquire or admin:leases scope")
    page_limit = validate_limit(limit)
    cur = decode_ts_id_cursor(cursor)

    stmt = select(AcquisitionRequest)
    if ctx.role == PrincipalRole.PLATFORM_ADMIN and has_admin:
        pass
    elif ctx.role == PrincipalRole.PROJECT_ADMIN and has_admin:
        admin_pids = await get_administered_project_ids(session, ctx.principal.id)
        if admin_pids:
            from sqlalchemy import or_

            stmt = stmt.outerjoin(
                BrowserProfile, BrowserProfile.id == AcquisitionRequest.profile_id
            ).where(
                or_(
                    AcquisitionRequest.principal_id == ctx.principal.id,
                    BrowserProfile.project_id.in_(admin_pids),
                )
            )
        else:
            stmt = stmt.where(AcquisitionRequest.principal_id == ctx.principal.id)
    else:
        stmt = stmt.where(AcquisitionRequest.principal_id == ctx.principal.id)
    if state:
        stmt = stmt.where(AcquisitionRequest.state == state)
    if cur is not None:
        stmt = stmt.where(tuple_(AcquisitionRequest.created_at, AcquisitionRequest.id) < cur)
    stmt = stmt.order_by(AcquisitionRequest.created_at.desc(), AcquisitionRequest.id.desc()).limit(
        page_limit + 1
    )
    rows = list((await session.execute(stmt)).scalars().all())
    rows, next_cursor = slice_ts_id_page(
        rows,
        page_limit,
        ts_getter=lambda r: r.created_at,
        id_getter=lambda r: r.id,
    )
    return AcquisitionListResponse(
        items=[
            AcquisitionStatusOut(
                id=r.id,
                state=r.state,
                lease=None,
                error_code=r.error_code,
                error_details=r.error_details,
                deadline_at=r.deadline_at,
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )


@router.delete("/acquisition-requests/{acquisition_id}", response_model=AcquisitionStatusOut)
@router.post("/acquisition-requests/{acquisition_id}/cancel", response_model=AcquisitionStatusOut)
async def api_cancel_acquisition_request(
    acquisition_id: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db_session),
) -> AcquisitionStatusOut:
    is_admin = ctx.role in {PrincipalRole.PLATFORM_ADMIN, PrincipalRole.PROJECT_ADMIN} and (
        "admin:leases" in ctx.effective_scopes
    )
    if not is_admin and "browser:acquire" not in ctx.effective_scopes:
        raise AppError(ErrorCode.FORBIDDEN, "Missing browser:acquire or admin:leases scope")
    await authorize_acquisition_request(session, ctx, acquisition_id, allow_admin=is_admin)
    acq = (
        await session.execute(
            select(AcquisitionRequest)
            .where(AcquisitionRequest.id == acquisition_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if acq is None:
        raise AppError(ErrorCode.NOT_FOUND, "Acquisition request not found")
    if acq.state == AcquisitionState.WAITING.value:
        acq.state = AcquisitionState.CANCELLED.value
        acq.updated_at = datetime.now(UTC)
        if acq.principal_id != ctx.principal.id:
            await record_audit_event(
                session,
                actor_type="principal",
                actor_id=ctx.principal.id,
                action="acquisition_request.admin_cancel",
                resource_type="acquisition_request",
                resource_id=acq.id,
                result="success",
                request_id=get_request_id(request),
                source_ip=request.client.host if request.client else None,
            )
        await session.commit()
    elif acq.state == AcquisitionState.FULFILLED.value:
        raise AppError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "Acquisition request already fulfilled; release the granted lease instead",
        )
    return AcquisitionStatusOut(
        id=acq.id,
        state=acq.state,
        lease=None,
        error_code=acq.error_code,
        error_details=acq.error_details,
        deadline_at=acq.deadline_at,
    )
