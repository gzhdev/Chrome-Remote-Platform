"""Admin browser instance API routes (/api/v1/instances*)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, Field
from rbp_protocol import (
    ACTIVE_LEASE_STATES,
    CreateBrowserPayload,
    ErrorCode,
    InstanceState,
    MessageType,
    NodeState,
    PrincipalRole,
    ProfileMode,
    ProfileStatus,
    StopBrowserPayload,
)
from sqlalchemy import func, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.api.idempotency import execute_idempotent
from rbp_control.api.pagination import decode_ts_id_cursor, slice_ts_id_page, validate_limit
from rbp_control.audit.service import record_audit_event
from rbp_control.auth.authz import authorize_instance_access, get_administered_project_ids
from rbp_control.auth.dependencies import AuthContext, get_db_session, require_scopes
from rbp_control.config import ControlSettings, get_settings
from rbp_control.db.models import (
    BrowserInstance,
    BrowserProfile,
    CapacityReservation,
    Lease,
    Node,
)
from rbp_control.errors import AppError, get_request_id
from rbp_control.events import notify_event
from rbp_control.leases.service import (
    ACTIVE_RESERVATION_STATUSES,
    reconcile_created_entries,
    reconcile_uncertain_create,
)
from rbp_control.nodes.router import get_hub_client
from rbp_control.nodes.validation import compute_effective_capacity

router = APIRouter(prefix="/api/v1/instances", tags=["instances"])


class InstanceOut(BaseModel):
    id: str
    node_id: str
    profile_id: str
    generation: int
    state: str
    next_lease_epoch: int
    fenced_epoch: int
    last_error: str | None
    last_used_at: datetime
    created_at: datetime
    updated_at: datetime
    stopped_at: datetime | None
    active_lease_id: str | None = None


class AdminReasonRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=256)


class InstanceListResponse(BaseModel):
    items: list[InstanceOut]
    next_cursor: str | None = None


def _inst_to_out(inst: BrowserInstance, active_lease_id: str | None = None) -> InstanceOut:
    return InstanceOut(
        id=inst.id,
        node_id=inst.node_id,
        profile_id=inst.profile_id,
        generation=inst.generation,
        state=inst.state,
        next_lease_epoch=inst.next_lease_epoch,
        fenced_epoch=inst.fenced_epoch,
        last_error=inst.last_error,
        last_used_at=inst.last_used_at,
        created_at=inst.created_at,
        updated_at=inst.updated_at,
        stopped_at=inst.stopped_at,
        active_lease_id=active_lease_id,
    )


async def _ensure_no_active_lease(session: AsyncSession, instance_id: str) -> None:
    active_states = [s.value for s in ACTIVE_LEASE_STATES]
    lease = (
        await session.execute(
            select(Lease).where(Lease.instance_id == instance_id, Lease.state.in_(active_states))
        )
    ).scalar_one_or_none()
    if lease is not None:
        raise AppError(
            ErrorCode.LEASE_CONFLICT,
            f"Instance {instance_id} holds active lease {lease.id} ({lease.state})",
            details={"lease_id": lease.id, "lease_state": lease.state},
        )


@router.get("", response_model=InstanceListResponse)
async def api_list_instances(
    node_id: str | None = None,
    profile_id: str | None = None,
    state: str | None = None,
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
    ctx: AuthContext = Depends(require_scopes("admin:instances")),
    session: AsyncSession = Depends(get_db_session),
) -> InstanceListResponse:
    if ctx.role == PrincipalRole.OPERATOR:
        raise AppError(ErrorCode.FORBIDDEN, "Admin role required to list all instances")
    page_limit = validate_limit(limit)
    cur = decode_ts_id_cursor(cursor)

    stmt = select(BrowserInstance)
    if ctx.role == PrincipalRole.PROJECT_ADMIN:
        admin_pids = await get_administered_project_ids(session, ctx.principal.id)
        if not admin_pids:
            return InstanceListResponse(items=[], next_cursor=None)
        stmt = stmt.join(BrowserProfile, BrowserProfile.id == BrowserInstance.profile_id).where(
            BrowserProfile.project_id.in_(admin_pids)
        )
    if node_id:
        stmt = stmt.where(BrowserInstance.node_id == node_id)
    if profile_id:
        stmt = stmt.where(BrowserInstance.profile_id == profile_id)
    if state:
        stmt = stmt.where(BrowserInstance.state == state)
    if cur is not None:
        stmt = stmt.where(tuple_(BrowserInstance.created_at, BrowserInstance.id) < cur)
    stmt = stmt.order_by(BrowserInstance.created_at.desc(), BrowserInstance.id.desc()).limit(
        page_limit + 1
    )
    rows = list((await session.execute(stmt)).scalars().all())
    rows, next_cursor = slice_ts_id_page(
        rows,
        page_limit,
        ts_getter=lambda r: r.created_at,
        id_getter=lambda r: r.id,
    )
    if not rows:
        return InstanceListResponse(items=[], next_cursor=None)

    active_states = [s.value for s in ACTIVE_LEASE_STATES]
    leases = (
        await session.execute(
            select(Lease).where(
                Lease.instance_id.in_([r.id for r in rows]),
                Lease.state.in_(active_states),
            )
        )
    ).scalars().all()
    lease_by_inst = {le.instance_id: le.id for le in leases}
    return InstanceListResponse(
        items=[_inst_to_out(r, lease_by_inst.get(r.id)) for r in rows],
        next_cursor=next_cursor,
    )


@router.get("/{instance_id}", response_model=InstanceOut)
async def api_get_instance(
    instance_id: str,
    ctx: AuthContext = Depends(require_scopes("admin:instances")),
    session: AsyncSession = Depends(get_db_session),
) -> InstanceOut:
    inst = await authorize_instance_access(session, ctx, instance_id, require_admin=True)
    active_states = [s.value for s in ACTIVE_LEASE_STATES]
    lease = (
        await session.execute(
            select(Lease).where(Lease.instance_id == inst.id, Lease.state.in_(active_states))
        )
    ).scalar_one_or_none()
    return _inst_to_out(inst, lease.id if lease else None)


@router.delete("/{instance_id}", response_model=InstanceOut)
async def api_stop_instance_admin(
    instance_id: str,
    request: Request,
    response: Response,
    reason: str | None = None,
    body: AdminReasonRequest | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes("admin:instances")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> Any:
    """Stop an idle/unhealthy instance; locks profile & instance so scheduling cannot race."""
    effective_reason = ((body.reason if body else None) or reason or "admin_stop").strip()
    if not effective_reason:
        raise AppError(ErrorCode.VALIDATION_FAILED, "Stop reason must be non-empty")

    async def _run() -> tuple[int, dict[str, Any]]:
        inst = await authorize_instance_access(session, ctx, instance_id, require_admin=True)
        profile = (
            await session.execute(
                select(BrowserProfile)
                .where(BrowserProfile.id == inst.profile_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        locked_inst = (
            await session.execute(
                select(BrowserInstance)
                .where(BrowserInstance.id == instance_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if locked_inst is None:
            raise AppError(ErrorCode.NOT_FOUND, "Instance not found")
        await _ensure_no_active_lease(session, locked_inst.id)

        now = datetime.now(UTC)
        if locked_inst.state == InstanceState.STOPPED.value:
            return 200, _inst_to_out(locked_inst).model_dump(mode="json")

        if locked_inst.state in {
            InstanceState.CREATING.value,
            InstanceState.STARTING.value,
            InstanceState.READY.value,
            InstanceState.BUSY.value,
            InstanceState.UNHEALTHY.value,
        }:
            locked_inst.state = InstanceState.STOPPING.value
            locked_inst.updated_at = now
            await notify_event(session, "instance_changed", locked_inst.id)
            await session.commit()

        hub_client = get_hub_client(request)
        node = await session.get(Node, locked_inst.node_id)
        if node is None or node.status == NodeState.OFFLINE.value:
            locked_inst.cleanup_pending = True
            locked_inst.updated_at = datetime.now(UTC)
            await session.commit()
            raise AppError(
                ErrorCode.NODE_OFFLINE,
                f"Node {locked_inst.node_id} is offline; instance marked STOPPING for reconciliation",
            )

        try:
            res = await hub_client.send_command(
                locked_inst.node_id,
                command_type=MessageType.STOP_BROWSER,
                payload=StopBrowserPayload(
                    instance_id=locked_inst.id,
                    generation=locked_inst.generation,
                    reason=effective_reason,
                    delete_profile_dir=False,
                ),
                request_id=f"admin-stop-{locked_inst.id}",
                deadline_seconds=15.0,
            )
        except AppError:
            err_inst = await session.get(BrowserInstance, instance_id, populate_existing=True)
            if err_inst is not None and err_inst.state != InstanceState.STOPPED.value:
                err_inst.cleanup_pending = True
                err_inst.updated_at = datetime.now(UTC)
                await session.commit()
            raise

        if not res.ok:
            err_inst = await session.get(BrowserInstance, instance_id, populate_existing=True)
            if err_inst is not None and err_inst.state != InstanceState.STOPPED.value:
                err_inst.cleanup_pending = True
                err_inst.updated_at = datetime.now(UTC)
                await session.commit()
            raise AppError(
                res.error_code or ErrorCode.INTERNAL,
                res.error_message or "Worker refused STOP_BROWSER",
            )

        end_now = datetime.now(UTC)
        locked_inst.state = InstanceState.STOPPED.value
        locked_inst.stopped_at = end_now
        locked_inst.cleanup_pending = False
        locked_inst.updated_at = end_now
        await notify_event(session, "instance_changed", locked_inst.id)
        await record_audit_event(
            session,
            actor_type="principal",
            actor_id=ctx.principal.id,
            action="instance.admin_stop",
            resource_type="browser_instance",
            resource_id=locked_inst.id,
            project_id=profile.project_id if profile else None,
            result="success",
            reason=effective_reason,
            request_id=get_request_id(request),
            source_ip=request.client.host if request.client else None,
        )
        if not idempotency_key:
            await session.commit()
        else:
            await session.flush()
        return 200, _inst_to_out(locked_inst).model_dump(mode="json")

    return await execute_idempotent(
        request,
        response,
        session=session,
        principal_id=ctx.principal.id,
        idempotency_key=idempotency_key,
        method="DELETE",
        path=f"/api/v1/instances/{instance_id}",
        body_obj={"reason": effective_reason},
        retention_hours=settings.retention.idempotency_hours,
        now=None,
        fn=_run,
        commit_in_caller_session=True,
    )


@router.post("/{instance_id}/restart", response_model=InstanceOut)
async def api_restart_instance_admin(
    instance_id: str,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes("admin:instances")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> Any:
    """Atomically lock and stop old instance, then recreate a fresh Chrome for its profile."""
    hub_client = get_hub_client(request)
    created_tracker: list[dict[str, Any]] = []

    async def _run() -> tuple[int, dict[str, Any]]:
        inst = await authorize_instance_access(session, ctx, instance_id, require_admin=True)
        profile_id_val = inst.profile_id
        peek_node_id = inst.node_id
        # Canonical lock order: BrowserProfile -> Node -> BrowserInstance (matching reconcile_node_snapshot)
        profile = (
            await session.execute(
                select(BrowserProfile)
                .where(BrowserProfile.id == profile_id_val)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if profile is None or profile.status in {
            ProfileStatus.DELETING.value,
            ProfileStatus.DELETED.value,
        }:
            raise AppError(ErrorCode.PROFILE_NOT_FOUND, "Profile not found")
        active_res = (
            await session.execute(
                select(CapacityReservation).where(
                    CapacityReservation.profile_id == profile.id,
                    CapacityReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
                )
            )
        ).scalar_one_or_none()
        if active_res is not None:
            raise AppError(
                ErrorCode.PROFILE_IN_USE,
                f"Profile {profile.id} has an in-flight capacity reservation",
            )

        node = (
            await session.execute(
                select(Node)
                .where(Node.id == peek_node_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        locked_inst = (
            await session.execute(
                select(BrowserInstance)
                .where(BrowserInstance.id == instance_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if locked_inst is None:
            raise AppError(ErrorCode.NOT_FOUND, "Instance not found")
        if locked_inst.node_id != peek_node_id:
            node = (
                await session.execute(
                    select(Node)
                    .where(Node.id == locked_inst.node_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
        await _ensure_no_active_lease(session, locked_inst.id)

        if node is None or node.status != NodeState.ONLINE.value:
            raise AppError(
                ErrorCode.NODE_OFFLINE,
                f"Node {locked_inst.node_id} must be ONLINE to restart",
            )

        locked_node_id = locked_inst.node_id
        locked_gen = locked_inst.generation
        hub_client = get_hub_client(request)
        if locked_inst.state != InstanceState.STOPPED.value:
            locked_inst.state = InstanceState.STOPPING.value
            locked_inst.updated_at = datetime.now(UTC)
            await notify_event(session, "instance_changed", locked_inst.id)
            await session.commit()
            try:
                stop_res = await hub_client.send_command(
                    locked_node_id,
                    command_type=MessageType.STOP_BROWSER,
                    payload=StopBrowserPayload(
                        instance_id=instance_id,
                        generation=locked_gen,
                        reason="admin_restart",
                        delete_profile_dir=False,
                    ),
                    request_id=f"restart-stop-{instance_id}",
                    deadline_seconds=15.0,
                )
            except AppError:
                err_inst = await session.get(BrowserInstance, instance_id, populate_existing=True)
                if err_inst is not None and err_inst.state != InstanceState.STOPPED.value:
                    err_inst.cleanup_pending = True
                    err_inst.updated_at = datetime.now(UTC)
                    await session.commit()
                raise
            if not stop_res.ok:
                err_inst = await session.get(BrowserInstance, instance_id, populate_existing=True)
                if err_inst is not None and err_inst.state != InstanceState.STOPPED.value:
                    err_inst.cleanup_pending = True
                    err_inst.updated_at = datetime.now(UTC)
                    await session.commit()
                raise AppError(
                    stop_res.error_code or ErrorCode.INTERNAL,
                    stop_res.error_message or "Worker failed stopping instance prior to restart",
                )
            # Re-lock BrowserProfile -> Node -> BrowserInstance in canonical order so STOPPED -> RESERVATION
            # has zero gap and never deadlocks with reconcile_node_snapshot.
            profile = (
                await session.execute(
                    select(BrowserProfile)
                    .where(BrowserProfile.id == profile_id_val)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            node = (
                await session.execute(
                    select(Node)
                    .where(Node.id == locked_node_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            locked_inst = (
                await session.execute(
                    select(BrowserInstance)
                    .where(BrowserInstance.id == instance_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if locked_inst is None:
                raise AppError(ErrorCode.NOT_FOUND, "Instance not found")
            stop_now = datetime.now(UTC)
            locked_inst.state = InstanceState.STOPPED.value
            locked_inst.stopped_at = stop_now
            locked_inst.cleanup_pending = False
            locked_inst.updated_at = stop_now
            if profile is None or profile.status in {
                ProfileStatus.DELETING.value,
                ProfileStatus.DELETED.value,
            }:
                await session.commit()
                raise AppError(ErrorCode.PROFILE_NOT_FOUND, "Profile not found")
            if node is None or node.status != NodeState.ONLINE.value:
                await session.commit()
                raise AppError(
                    ErrorCode.NODE_OFFLINE,
                    f"Node {locked_node_id} must be ONLINE to restart",
                )

        reserve_now = datetime.now(UTC)
        occupied = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(BrowserInstance)
                    .where(
                        BrowserInstance.node_id == node.id,
                        BrowserInstance.id != locked_inst.id,
                        BrowserInstance.state != InstanceState.STOPPED.value,
                    )
                )
            ).scalar_one()
        )
        reserved = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(CapacityReservation)
                    .where(
                        CapacityReservation.node_id == node.id,
                        CapacityReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
                    )
                )
            ).scalar_one()
        )
        eff_max = compute_effective_capacity(
            node.reported_max_instances, node.policy_max_instances
        )
        if occupied + reserved >= eff_max:
            await session.commit()
            raise AppError(
                ErrorCode.NODE_CAPACITY_REACHED,
                f"Node {node.id} has no remaining capacity to restart instance",
            )

        new_inst_id = str(uuid.uuid4())
        reservation = CapacityReservation(
            id=str(uuid.uuid4()),
            node_id=node.id,
            profile_id=profile.id,
            request_id=f"restart-{new_inst_id}",
            instance_id=new_inst_id,
            status="ACTIVE",
            expires_at=reserve_now + timedelta(seconds=45),
        )
        session.add(reservation)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AppError(
                ErrorCode.PROFILE_IN_USE,
                f"Profile {profile.id} already has an in-flight reservation",
            ) from exc

        entry: dict[str, Any] = {
            "reservation_id": reservation.id,
            "instance_id": new_inst_id,
            "node_id": locked_inst.node_id,
            "profile_id": profile.id,
            "profile_mode": profile.mode,
            "generation": 1,
            "next_lease_epoch": locked_inst.next_lease_epoch,
            "fenced_epoch": locked_inst.fenced_epoch,
            "completed": False,
        }
        created_tracker.append(entry)

        try:
            res = await hub_client.send_command(
                locked_inst.node_id,
                command_type=MessageType.CREATE_BROWSER,
                payload=CreateBrowserPayload(
                    instance_id=new_inst_id,
                    profile_id=profile.id,
                    profile_mode=ProfileMode(profile.mode),
                    lease_epoch=locked_inst.next_lease_epoch,
                ),
                request_id=f"restart-create-{new_inst_id}",
                deadline_seconds=30.0,
            )
        except BaseException:
            await session.rollback()
            entry["completed"] = True
            await reconcile_uncertain_create(
                session,
                hub_client=hub_client,
                reservation_id=reservation.id,
                instance_id=new_inst_id,
                node_id=locked_inst.node_id,
                profile_id=profile.id,
                profile_mode=profile.mode,
                next_lease_epoch=locked_inst.next_lease_epoch,
                fenced_epoch=locked_inst.fenced_epoch,
                reason="restart_create_uncertain",
            )
            raise
        if not res.ok:
            pre_launch_errors = {
                ErrorCode.NODE_CAPACITY_REACHED,
                ErrorCode.RESOURCE_EXHAUSTED,
                ErrorCode.PROFILE_IN_USE,
                ErrorCode.FORBIDDEN,
                ErrorCode.VALIDATION_FAILED,
            }
            entry["completed"] = True
            if res.error_code in pre_launch_errors:
                db_res = await session.get(CapacityReservation, reservation.id)
                if db_res is not None and db_res.status == "ACTIVE":
                    db_res.status = "RELEASED"
                    await session.commit()
            else:
                await reconcile_uncertain_create(
                    session,
                    hub_client=hub_client,
                    reservation_id=reservation.id,
                    instance_id=new_inst_id,
                    node_id=locked_inst.node_id,
                    profile_id=profile.id,
                    profile_mode=profile.mode,
                    next_lease_epoch=locked_inst.next_lease_epoch,
                    fenced_epoch=locked_inst.fenced_epoch,
                    reason="restart_create_failed",
                )
            raise AppError(
                res.error_code or ErrorCode.INTERNAL,
                res.error_message or "Failed restarting browser instance",
            )

        locked_res = (
            await session.execute(
                select(CapacityReservation)
                .where(CapacityReservation.id == reservation.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if locked_res is None or locked_res.status != "ACTIVE":
            await session.rollback()
            entry["completed"] = True
            raise AppError(
                ErrorCode.CHROME_START_TIMEOUT,
                "Instance restart reservation was reclaimed by expiry reconciler",
                retryable=True,
            )

        now = datetime.now(UTC)
        new_gen = int(res.data.get("generation", 1))
        entry["generation"] = new_gen
        new_inst = BrowserInstance(
            id=new_inst_id,
            node_id=locked_inst.node_id,
            profile_id=profile.id,
            generation=new_gen,
            state=InstanceState.READY.value,
            next_lease_epoch=locked_inst.next_lease_epoch,
            fenced_epoch=locked_inst.fenced_epoch,
            last_used_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(new_inst)
        locked_res.status = "CONSUMED"
        locked_res.instance_id = new_inst_id
        await notify_event(session, "instance_changed", new_inst.id)
        await record_audit_event(
            session,
            actor_type="principal",
            actor_id=ctx.principal.id,
            action="instance.admin_restart",
            resource_type="browser_instance",
            resource_id=new_inst.id,
            project_id=profile.project_id,
            result="success",
            request_id=get_request_id(request),
            source_ip=request.client.host if request.client else None,
            metadata={"previous_instance_id": inst.id},
        )
        if not idempotency_key:
            entry["completed"] = True
            await session.commit()
        else:
            await session.flush()
        return 200, _inst_to_out(new_inst).model_dump(mode="json")

    return await execute_idempotent(
        request,
        response,
        session=session,
        principal_id=ctx.principal.id,
        idempotency_key=idempotency_key,
        method="POST",
        path=f"/api/v1/instances/{instance_id}/restart",
        body_obj={},
        retention_hours=settings.retention.idempotency_hours,
        now=None,
        fn=_run,
        commit_in_caller_session=True,
        on_superseded=lambda s: reconcile_created_entries(
            s, hub_client=hub_client, entries=created_tracker, reason="restart_idempotency_superseded"
        ),
    )
