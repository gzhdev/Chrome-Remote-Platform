"""Lease management REST API endpoints (/api/v1/leases*)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, Field
from rbp_protocol import ErrorCode, PrincipalRole
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.api.idempotency import execute_idempotent
from rbp_control.auth.authz import authorize_lease
from rbp_control.auth.dependencies import AuthContext, get_auth_context, get_db_session, require_scopes
from rbp_control.auth.keys import constant_time_equals, derive_idempotent_connect_ticket
from rbp_control.config import ControlSettings, get_settings
from rbp_control.db.models import ConnectTicket, Tunnel
from rbp_control.errors import AppError, get_request_id
from rbp_control.leases.service import (
    force_fence_lease,
    issue_connect_ticket,
    list_leases_filtered,
    release_lease,
    renew_lease,
    revoke_lease,
)
from rbp_control.nodes.router import get_hub_client

router = APIRouter(prefix="/api/v1/leases", tags=["leases"])


class TunnelSummaryOut(BaseModel):
    id: str
    state: str
    close_reason: str | None
    close_code: int | None
    paired_at: datetime | None


class LeaseOut(BaseModel):
    id: str
    instance_id: str
    principal_id: str
    profile_id: str
    node_id: str
    instance_generation: int
    lease_epoch: int
    state: str
    expires_at: datetime
    grace_until: datetime | None = None
    released_at: datetime | None = None
    revoke_reason: str | None = None
    renew_after_seconds: int = 30
    reconnect_grace_seconds: int = 60
    active_tunnel: TunnelSummaryOut | None = None


class LeaseRenewRequest(BaseModel):
    lease_epoch: int | None = Field(default=None, ge=1)


class LeaseRevokeRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=256)


class ConnectTicketResponse(BaseModel):
    lease_id: str
    cdp_url: str
    expires_in_seconds: int
    expires_at: datetime


class LeaseListResponse(BaseModel):
    items: list[LeaseOut]
    next_cursor: str | None = None


async def _build_lease_out(
    session: AsyncSession,
    lease_id: str,
    settings: ControlSettings,
) -> LeaseOut:
    from rbp_control.db.models import Lease

    lease = await session.get(Lease, lease_id)
    if lease is None:
        raise AppError(ErrorCode.NOT_FOUND, "Lease not found")
    tun = (
        await session.execute(
            select(Tunnel)
            .where(Tunnel.lease_id == lease.id, Tunnel.state.in_(["CONNECTING", "OPEN"]))
            .order_by(Tunnel.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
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
        renew_after_seconds=settings.lease.renew_every_seconds,
        reconnect_grace_seconds=settings.lease.reconnect_grace_seconds,
        active_tunnel=(
            TunnelSummaryOut(
                id=tun.id,
                state=tun.state,
                close_reason=tun.close_reason,
                close_code=tun.close_code,
                paired_at=tun.paired_at,
            )
            if tun is not None
            else None
        ),
    )


@router.get("", response_model=LeaseListResponse)
async def api_list_leases(
    principal_id: str | None = None,
    instance_id: str | None = None,
    node_id: str | None = None,
    state: str | None = None,
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
    ctx: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> LeaseListResponse:
    if (
        "admin:leases" not in ctx.effective_scopes
        and "browser:acquire" not in ctx.effective_scopes
    ):
        raise AppError(ErrorCode.FORBIDDEN, "Missing browser:acquire or admin:leases scope")
    rows, next_cursor = await list_leases_filtered(
        session,
        ctx,
        principal_id=principal_id,
        instance_id=instance_id,
        node_id=node_id,
        state=state,
        limit=limit,
        cursor=cursor,
    )
    return LeaseListResponse(
        items=[
            LeaseOut(
                id=r.id,
                instance_id=r.instance_id,
                principal_id=r.principal_id,
                profile_id=r.profile_id,
                node_id=r.node_id,
                instance_generation=r.instance_generation,
                lease_epoch=r.lease_epoch,
                state=r.state,
                expires_at=r.expires_at,
                grace_until=r.grace_until,
                released_at=r.released_at,
                revoke_reason=r.revoke_reason,
                renew_after_seconds=settings.lease.renew_every_seconds,
                reconnect_grace_seconds=settings.lease.reconnect_grace_seconds,
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )


@router.get("/{lease_id}", response_model=LeaseOut)
async def api_get_lease(
    lease_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> LeaseOut:
    lease = await authorize_lease(session, ctx, lease_id)
    return await _build_lease_out(session, lease.id, settings)


@router.post("/{lease_id}/renew", response_model=LeaseOut)
async def api_renew_lease(
    lease_id: str,
    request: Request,
    response: Response,
    body: LeaseRenewRequest | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes("browser:acquire")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> Any:
    clock_fn = getattr(request.app.state, "clock", None)
    live_clock = clock_fn if callable(clock_fn) else None

    async def _run() -> tuple[int, dict[str, Any]]:
        lease = await renew_lease(
            session,
            ctx,
            lease_id=lease_id,
            ttl_seconds=settings.lease.ttl_seconds,
            reconnect_grace_seconds=settings.lease.reconnect_grace_seconds,
            expected_epoch=body.lease_epoch if body else None,
            now=None,
            now_fn=live_clock,
        )
        if not idempotency_key:
            await session.commit()
        else:
            await session.flush()
        out = await _build_lease_out(session, lease.id, settings)
        return 200, out.model_dump(mode="json")

    return await execute_idempotent(
        request,
        response,
        session=session,
        principal_id=ctx.principal.id,
        idempotency_key=idempotency_key,
        method="POST",
        path=f"/api/v1/leases/{lease_id}/renew",
        body_obj=body.model_dump(mode="json") if body else {},
        retention_hours=settings.retention.idempotency_hours,
        now=live_clock() if live_clock is not None else None,
        fn=_run,
        commit_in_caller_session=True,
    )


@router.delete("/{lease_id}", response_model=LeaseOut)
async def api_release_lease(
    lease_id: str,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> Any:
    hub_client = get_hub_client(request)
    clock_fn = getattr(request.app.state, "clock", None)
    cur_now = clock_fn() if callable(clock_fn) else datetime.now(UTC)

    async def _run() -> tuple[int, dict[str, Any]]:
        lease = await release_lease(
            session,
            ctx,
            lease_id=lease_id,
            hub_client=hub_client,
            request_id=get_request_id(request),
            source_ip=request.client.host if request.client else None,
            now=cur_now,
            commit_final=(idempotency_key is None),
        )
        out = await _build_lease_out(session, lease.id, settings)
        return 200, out.model_dump(mode="json")

    return await execute_idempotent(
        request,
        response,
        session=session,
        principal_id=ctx.principal.id,
        idempotency_key=idempotency_key,
        method="DELETE",
        path=f"/api/v1/leases/{lease_id}",
        body_obj={},
        retention_hours=settings.retention.idempotency_hours,
        now=cur_now,
        fn=_run,
        commit_in_caller_session=True,
    )


@router.post("/{lease_id}/revoke", response_model=LeaseOut)
async def api_revoke_lease(
    lease_id: str,
    request: Request,
    response: Response,
    body: LeaseRevokeRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes("admin:leases")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> Any:
    await authorize_lease(session, ctx, lease_id, allow_project_admin_view=True)
    if ctx.role == PrincipalRole.OPERATOR:
        raise AppError(ErrorCode.FORBIDDEN, "Admin role required to revoke lease")
    hub_client = get_hub_client(request)
    clock_fn = getattr(request.app.state, "clock", None)
    cur_now = clock_fn() if callable(clock_fn) else datetime.now(UTC)

    async def _run() -> tuple[int, dict[str, Any]]:
        lease = await revoke_lease(
            session,
            lease_id=lease_id,
            reason=body.reason,
            actor_type="principal",
            actor_id=ctx.principal.id,
            hub_client=hub_client,
            request_id=get_request_id(request),
            source_ip=request.client.host if request.client else None,
            now=cur_now,
            commit_final=(idempotency_key is None),
        )
        out = await _build_lease_out(session, lease.id, settings)
        return 200, out.model_dump(mode="json")

    return await execute_idempotent(
        request,
        response,
        session=session,
        principal_id=ctx.principal.id,
        idempotency_key=idempotency_key,
        method="POST",
        path=f"/api/v1/leases/{lease_id}/revoke",
        body_obj=body.model_dump(mode="json"),
        retention_hours=settings.retention.idempotency_hours,
        now=cur_now,
        fn=_run,
        commit_in_caller_session=True,
    )


@router.post("/{lease_id}/force-fence", response_model=LeaseOut)
async def api_force_fence_lease(
    lease_id: str,
    request: Request,
    response: Response,
    body: LeaseRevokeRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes("admin:leases")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> Any:
    clock_fn = getattr(request.app.state, "clock", None)
    cur_now = clock_fn() if callable(clock_fn) else datetime.now(UTC)

    async def _run() -> tuple[int, dict[str, Any]]:
        lease = await force_fence_lease(
            session,
            ctx,
            lease_id=lease_id,
            reason=body.reason,
            request_id=get_request_id(request),
            source_ip=request.client.host if request.client else None,
            now=cur_now,
        )
        if not idempotency_key:
            await session.commit()
        else:
            await session.flush()
        out = await _build_lease_out(session, lease.id, settings)
        return 200, out.model_dump(mode="json")

    return await execute_idempotent(
        request,
        response,
        session=session,
        principal_id=ctx.principal.id,
        idempotency_key=idempotency_key,
        method="POST",
        path=f"/api/v1/leases/{lease_id}/force-fence",
        body_obj=body.model_dump(mode="json"),
        retention_hours=settings.retention.idempotency_hours,
        now=cur_now,
        fn=_run,
        commit_in_caller_session=True,
    )


@router.post("/{lease_id}/connect-ticket", response_model=ConnectTicketResponse)
async def api_create_connect_ticket(
    lease_id: str,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes("browser:acquire")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> Any:
    clock_fn = getattr(request.app.state, "clock", None)
    cur_now = clock_fn() if callable(clock_fn) else datetime.now(UTC)
    issued_ticket_id: str | None = None

    def _ws_base() -> str:
        base = settings.service.public_base_url.rstrip("/")
        if base.startswith("https://"):
            return "wss://" + base[len("https://") :]
        if base.startswith("http://"):
            return "ws://" + base[len("http://") :]
        return "wss://" + base

    async def _run() -> tuple[int, dict[str, Any]]:
        nonlocal issued_ticket_id
        rec, cdp_url = await issue_connect_ticket(
            session,
            ctx,
            lease_id=lease_id,
            gateway_id=settings.service.gateway_id,
            public_base_url=settings.service.public_base_url,
            ticket_ttl_seconds=settings.cdp_gateway.ticket_ttl_seconds,
            reconnect_grace_seconds=settings.lease.reconnect_grace_seconds,
            pepper=settings.auth.server_pepper,
            idempotency_key=idempotency_key,
            now=cur_now,
        )
        issued_ticket_id = rec.id
        if not idempotency_key:
            await session.commit()
        else:
            await session.flush()
        out = ConnectTicketResponse(
            lease_id=rec.lease_id,
            cdp_url=cdp_url,
            expires_in_seconds=settings.cdp_gateway.ticket_ttl_seconds,
            expires_at=rec.expires_at,
        )
        return 200, out.model_dump(mode="json")

    def _redact_ticket_for_storage(obj: dict[str, Any]) -> dict[str, Any]:
        # Never persist plaintext or reversible ciphertext in Postgres
        return {**obj, "cdp_url": "[REDACTED]", "_ticket_id": issued_ticket_id}

    async def _replay_connect_ticket(
        status_code: int, stored: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        ticket_id = stored.get("_ticket_id")
        if not isinstance(ticket_id, str) or not ticket_id or not idempotency_key:
            raise AppError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "Idempotent connect ticket cannot be replayed",
            )
        rec = (
            await session.execute(
                select(ConnectTicket).where(ConnectTicket.id == ticket_id)
            )
        ).scalar_one_or_none()
        if rec is not None and (rec.principal_id != ctx.principal.id or rec.lease_id != lease_id):
            raise AppError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "Idempotent connect ticket cannot be replayed",
            )
        raw_ticket, expected_hash = derive_idempotent_connect_ticket(
            settings.auth.server_pepper,
            ticket_id=ticket_id,
            principal_id=ctx.principal.id,
            lease_id=lease_id,
            idempotency_key=idempotency_key,
        )
        if rec is not None and not constant_time_equals(expected_hash, rec.ticket_hash):
            raise AppError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "Idempotent connect ticket could not be verified across server configuration",
            )
        clean = {k: v for k, v in stored.items() if k != "_ticket_id"}
        clean["cdp_url"] = f"{_ws_base()}/cdp/connect?ticket={raw_ticket}"
        return status_code, clean

    return await execute_idempotent(
        request,
        response,
        session=session,
        principal_id=ctx.principal.id,
        idempotency_key=idempotency_key,
        method="POST",
        path=f"/api/v1/leases/{lease_id}/connect-ticket",
        body_obj={},
        retention_hours=settings.retention.idempotency_hours,
        now=cur_now,
        fn=_run,
        commit_in_caller_session=True,
        redact_for_storage=_redact_ticket_for_storage,
        on_replay=_replay_connect_ticket,
    )
