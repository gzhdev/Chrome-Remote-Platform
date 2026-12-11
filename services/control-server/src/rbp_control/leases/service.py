"""Exclusive lease state machine, renew/grace/revocation scanner, and epoch fencing."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from rbp_protocol import (
    ACTIVE_LEASE_STATES,
    TERMINAL_LEASE_STATES,
    CloseTunnelPayload,
    CommandResultPayload,
    ErrorCode,
    GetBrowserPayload,
    InstanceState,
    InvalidStateTransitionError,
    LeaseState,
    MessageType,
    NodeState,
    PrincipalRole,
    ProfileMode,
    ProfileStatus,
    StopBrowserPayload,
    assert_transition,
    protocol_supports_stop_profile_id,
)
from sqlalchemy import delete, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.api.pagination import decode_ts_id_cursor, slice_ts_id_page, validate_limit
from rbp_control.audit.service import record_audit_event
from rbp_control.auth.authz import authorize_lease, get_administered_project_ids
from rbp_control.auth.dependencies import AuthContext
from rbp_control.auth.keys import derive_idempotent_connect_ticket, generate_opaque_token
from rbp_control.auth.service import set_lease_revocation_hook
from rbp_control.db.models import (
    AcquisitionRequest,
    BrowserInstance,
    BrowserProfile,
    CapacityReservation,
    Capture,
    ConnectTicket,
    Lease,
    Node,
    Tunnel,
)
from rbp_control.errors import AppError
from rbp_control.events import notify_event
from rbp_control.metrics import LEASE_TRANSITIONS_TOTAL
from rbp_control.nodes.hub_client import HubClient


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


async def dispatch_profile_dir_cleanup(
    send_command: Callable[..., Awaitable[CommandResultPayload]],
    *,
    node_id: str,
    node_protocol_version: str | None,
    last_instance_id: str | None,
    profile_id: str,
    reason: str,
    request_id: str,
    deadline_seconds: float = 10.0,
) -> bool:
    """Delete a profile directory safely only on Workers supporting protocol >= 1.1.

    Legacy 1.0 Workers ignore ``StopBrowserPayload.profile_id`` and do not check local profile
    locks when deleting by missing ``instance_id``; sending ``instance_id=profile_id`` to a 1.0
    Worker could delete a profile directory held by another live instance. Therefore, when
    ``node_protocol_version`` does not confirm >= 1.1 support, this skips directory deletion and
    returns ``False`` so the profile stays ``DELETING`` until the Worker upgrades.
    """
    if not protocol_supports_stop_profile_id(node_protocol_version):
        return False
    target_inst_id = last_instance_id or profile_id
    try:
        cmd_res = await send_command(
            node_id=node_id,
            command_type=MessageType.STOP_BROWSER,
            payload=StopBrowserPayload(
                instance_id=target_inst_id,
                profile_id=profile_id,
                reason=reason,
                delete_profile_dir=True,
            ),
            request_id=request_id,
            deadline_seconds=deadline_seconds,
        )
    except (AppError, Exception):
        return False
    return bool(cmd_res.ok and cmd_res.data.get("profile_dir_deleted") is True)


async def dispatch_stop_and_delete_profile_dir(
    send_command: Callable[..., Awaitable[CommandResultPayload]],
    *,
    node_id: str,
    node_protocol_version: str | None,
    instance_id: str,
    profile_id: str,
    generation: int | None = None,
    reason: str,
    request_id: str,
    deadline_seconds: float = 15.0,
) -> tuple[bool, bool]:
    """Stop an instance and delete its profile directory only when confirmed by a >= 1.1 Worker.

    Sends a single ``STOP_BROWSER`` command and returns ``(stop_ok, profile_dir_deleted_confirmed)``.
    On legacy 1.0 / unknown-version Workers, sends ``delete_profile_dir=False`` so the browser
    process still stops safely without risking an unlocked directory delete, and returns
    ``(True, False)`` so the profile remains ``DELETING`` until confirmed by a >= 1.1 Worker.
    """
    supports_profile_id = protocol_supports_stop_profile_id(node_protocol_version)
    try:
        stop_res = await send_command(
            node_id=node_id,
            command_type=MessageType.STOP_BROWSER,
            payload=StopBrowserPayload(
                instance_id=instance_id,
                profile_id=profile_id,
                generation=generation,
                reason=reason,
                delete_profile_dir=supports_profile_id,
            ),
            request_id=request_id,
            deadline_seconds=deadline_seconds,
        )
    except (AppError, Exception):
        return False, False
    if not stop_res.ok:
        return False, False
    dir_deleted_ok = bool(
        supports_profile_id and stop_res.data.get("profile_dir_deleted") is True
    )
    return True, dir_deleted_ok


ACTIVE_RESERVATION_STATUSES: tuple[str, ...] = ("ACTIVE", "RECONCILING")


async def grant_lease_for_instance(
    session: AsyncSession,
    *,
    instance: BrowserInstance,
    profile: BrowserProfile,
    principal_id: str,
    ttl_seconds: int,
    request_id: str,
    source_ip: str | None = None,
    now: datetime | None = None,
) -> Lease:
    """Atomically increment instance next_lease_epoch, set instance BUSY, and insert ACTIVE lease."""
    cur_now = now or datetime.now(UTC)
    epoch = int(instance.next_lease_epoch)
    instance.next_lease_epoch = epoch + 1
    instance.state = InstanceState.BUSY.value
    instance.last_used_at = cur_now
    instance.updated_at = cur_now

    lease = Lease(
        id=str(uuid.uuid4()),
        instance_id=instance.id,
        principal_id=principal_id,
        profile_id=profile.id,
        node_id=instance.node_id,
        instance_generation=instance.generation,
        lease_epoch=epoch,
        state=LeaseState.ACTIVE.value,
        expires_at=cur_now + timedelta(seconds=ttl_seconds),
    )
    session.add(lease)
    await session.flush()

    await notify_event(session, "instance_changed", instance.id)
    await notify_event(session, "lease_changed", lease.id)
    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=principal_id,
        action="lease.acquire",
        resource_type="lease",
        resource_id=lease.id,
        project_id=profile.project_id,
        result="success",
        request_id=request_id,
        source_ip=source_ip,
        metadata={
            "instance_id": instance.id,
            "node_id": instance.node_id,
            "profile_id": profile.id,
            "lease_epoch": epoch,
        },
    )
    return lease


async def _lock_lease_for_update(session: AsyncSession, lease_id: str) -> Lease:
    lease = (
        await session.execute(
            select(Lease)
            .where(Lease.id == lease_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if lease is None:
        raise AppError(ErrorCode.NOT_FOUND, "Lease not found")
    return lease


async def renew_lease(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    lease_id: str,
    ttl_seconds: int,
    reconnect_grace_seconds: int = 60,
    expected_epoch: int | None = None,
    now: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> Lease:
    """Renew an ACTIVE or unexpired GRACE lease atomically under row lock."""
    await authorize_lease(session, ctx, lease_id, allow_project_admin_view=False)
    lease = await _lock_lease_for_update(session, lease_id)

    cur_now = now if now is not None else (now_fn() if now_fn is not None else datetime.now(UTC))
    cur_state = LeaseState(lease.state)
    if cur_state in TERMINAL_LEASE_STATES or cur_state in {
        LeaseState.RELEASING,
        LeaseState.REVOKING,
    }:
        raise AppError(
            ErrorCode.LEASE_EXPIRED,
            f"Cannot renew lease in state {lease.state}",
        )
    if expected_epoch is not None and lease.lease_epoch != expected_epoch:
        raise AppError(
            ErrorCode.STALE_EPOCH,
            f"Expected lease_epoch {lease.lease_epoch}, got {expected_epoch}",
        )
    if cur_state == LeaseState.GRACE:
        if lease.grace_until is None or _aware(lease.grace_until) <= cur_now:
            raise AppError(ErrorCode.LEASE_EXPIRED, "Lease grace window has already elapsed")
        assert_transition(cur_state, LeaseState.ACTIVE)
    elif cur_state == LeaseState.ACTIVE and _aware(lease.expires_at) <= cur_now:
        effective_grace_until = (
            _aware(lease.grace_until)
            if lease.grace_until is not None
            else _aware(lease.expires_at) + timedelta(seconds=max(0, reconnect_grace_seconds))
        )
        if effective_grace_until <= cur_now:
            raise AppError(
                ErrorCode.LEASE_EXPIRED,
                "Lease TTL and grace window have already elapsed",
            )

    lease.state = LeaseState.ACTIVE.value
    lease.expires_at = cur_now + timedelta(seconds=ttl_seconds)
    lease.grace_until = None
    lease.updated_at = cur_now
    await session.flush()
    await notify_event(session, "lease_changed", lease.id)
    return lease


def is_lease_connectable(
    lease: Lease,
    *,
    now: datetime,
    reconnect_grace_seconds: int = 60,
) -> bool:
    """Return True iff lease is ACTIVE/GRACE and has not passed its actual grace deadline."""
    if lease.state not in {LeaseState.ACTIVE.value, LeaseState.GRACE.value}:
        return False
    cur_now = _aware(now)
    if lease.state == LeaseState.GRACE.value:
        return lease.grace_until is not None and _aware(lease.grace_until) > cur_now
    if _aware(lease.expires_at) > cur_now:
        return True
    effective_grace_until = (
        _aware(lease.grace_until)
        if lease.grace_until is not None
        else _aware(lease.expires_at) + timedelta(seconds=max(0, reconnect_grace_seconds))
    )
    return effective_grace_until > cur_now


async def complete_lease_fencing(
    session: AsyncSession,
    *,
    lease_id: str,
    hub_client: HubClient | None,
    ephemeral_stop_confirmed: bool = False,
    ephemeral_dir_deleted_confirmed: bool | None = None,
    now: datetime | None = None,
) -> Lease:
    """Attempt CLOSE_TUNNEL fencing on node; finalize lease to RELEASED only once node confirms."""
    cur_now = now or datetime.now(UTC)
    # Peek instance_id first so we lock BrowserInstance BEFORE Lease (matching reconcile_node_snapshot)
    peek_inst_id = (
        await session.execute(select(Lease.instance_id).where(Lease.id == lease_id))
    ).scalar_one_or_none()
    if peek_inst_id is None:
        raise AppError(ErrorCode.NOT_FOUND, "Lease not found")

    instance = (
        await session.execute(
            select(BrowserInstance)
            .where(BrowserInstance.id == peek_inst_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    lease = await _lock_lease_for_update(session, lease_id)
    cur_state = LeaseState(lease.state)
    if cur_state in TERMINAL_LEASE_STATES:
        return lease
    if cur_state not in {LeaseState.RELEASING, LeaseState.REVOKING}:
        return lease

    profile = await session.get(BrowserProfile, lease.profile_id, populate_existing=True)
    node = await session.get(Node, lease.node_id, populate_existing=True)
    expected_node_epoch = node.connection_epoch if node is not None else None

    # Check if node already confirmed stopped/reconciled past this fence epoch, else call CLOSE_TUNNEL
    fenced_ok = False
    if instance is None or instance.state == InstanceState.STOPPED.value:
        fenced_ok = True
    elif instance.fenced_epoch >= lease.lease_epoch:
        fenced_ok = True
    elif hub_client is not None and node is not None and node.status != NodeState.OFFLINE.value:
        close_code = 4403 if cur_state == LeaseState.REVOKING else 4410
        close_res = await hub_client.close_lease_tunnels(
            lease.id,
            close_code=close_code,
            reason=lease.revoke_reason or "lease_ended",
        )
        if close_res is not None:
            if close_res.get("fenced"):
                fenced_ok = True
        else:
            try:
                res = await hub_client.send_command(
                    lease.node_id,
                    command_type=MessageType.CLOSE_TUNNEL,
                    payload=CloseTunnelPayload(
                        instance_id=lease.instance_id,
                        fence_epoch=lease.lease_epoch,
                        reason=lease.revoke_reason or "lease_ended",
                    ),
                    request_id=f"fence-{lease.id}-{lease.lease_epoch}-{uuid.uuid4().hex[:8]}",
                    deadline_seconds=8.0,
                )
                if res.ok:
                    fenced_ok = True
            except AppError:
                fenced_ok = False
        if fenced_ok:
            # Re-verify node was not revoked / superseded in DB while CLOSE_TUNNEL was in-flight
            fresh_node = await session.get(Node, lease.node_id, populate_existing=True)
            if (
                fresh_node is None
                or fresh_node.status == NodeState.OFFLINE.value
                or (
                    expected_node_epoch is not None
                    and fresh_node.connection_epoch != expected_node_epoch
                )
            ):
                fenced_ok = False
            else:
                instance.fenced_epoch = max(instance.fenced_epoch, lease.lease_epoch)

    if not fenced_ok:
        # Leave lease in RELEASING/REVOKING so scanner/reconnect completes fencing before reallocation
        await session.flush()
        return lease

    assert_transition(cur_state, LeaseState.RELEASED)
    lease.state = LeaseState.RELEASED.value
    lease.released_at = cur_now
    lease.updated_at = cur_now

    if instance is not None and instance.state != InstanceState.STOPPED.value:
        if profile is not None and profile.mode == ProfileMode.EPHEMERAL.value:
            # Ephemeral profile + instance must be destroyed after lease ends; never assume
            # stopped merely because hub_client is None unless caller confirmed physical stop.
            stopped_ok = ephemeral_stop_confirmed
            dir_deleted_ok = (
                ephemeral_stop_confirmed
                if ephemeral_dir_deleted_confirmed is None
                else ephemeral_dir_deleted_confirmed
            )
            if (
                not stopped_ok
                and hub_client is not None
                and node is not None
                and node.status != NodeState.OFFLINE.value
            ):
                stopped_ok, dir_deleted_ok = await dispatch_stop_and_delete_profile_dir(
                    hub_client.send_command,
                    node_id=lease.node_id,
                    node_protocol_version=node.protocol_version,
                    instance_id=instance.id,
                    profile_id=lease.profile_id,
                    generation=instance.generation,
                    reason="ephemeral_lease_ended",
                    request_id=f"stop-eph-{lease.id}",
                    deadline_seconds=20.0,
                )
            if stopped_ok:
                instance.state = InstanceState.STOPPED.value
                instance.stopped_at = cur_now
                instance.cleanup_pending = False
                instance.updated_at = cur_now
                if dir_deleted_ok:
                    profile.status = ProfileStatus.DELETED.value
                    profile.deleted_at = cur_now
                    profile.updated_at = cur_now
                elif profile.status != ProfileStatus.DELETED.value:
                    profile.status = ProfileStatus.DELETING.value
                    profile.updated_at = cur_now
            else:
                if instance.state in {
                    InstanceState.READY.value,
                    InstanceState.BUSY.value,
                    InstanceState.UNHEALTHY.value,
                }:
                    instance.state = InstanceState.STOPPING.value
                instance.cleanup_pending = True
                instance.updated_at = cur_now
                if profile.status == ProfileStatus.ACTIVE.value:
                    profile.status = ProfileStatus.DELETING.value
                    profile.updated_at = cur_now
        else:
            # Persistent profile returns to READY (idle clock starts now)
            if instance.state == InstanceState.BUSY.value:
                assert_transition(InstanceState.BUSY, InstanceState.READY)
                instance.state = InstanceState.READY.value
            instance.last_used_at = cur_now
            instance.updated_at = cur_now
        await notify_event(session, "instance_changed", instance.id)
    elif (
        instance is not None
        and instance.state == InstanceState.STOPPED.value
        and profile is not None
        and profile.mode == ProfileMode.EPHEMERAL.value
        and profile.status != ProfileStatus.DELETED.value
    ):
        instance.cleanup_pending = False
        dir_deleted_ok = (
            True if ephemeral_dir_deleted_confirmed is None else ephemeral_dir_deleted_confirmed
        )
        if dir_deleted_ok:
            profile.status = ProfileStatus.DELETED.value
            profile.deleted_at = cur_now
            profile.updated_at = cur_now
        else:
            profile.status = ProfileStatus.DELETING.value
            profile.updated_at = cur_now
        await notify_event(session, "instance_changed", instance.id)

    await session.flush()
    await notify_event(session, "lease_changed", lease.id)
    return lease


async def release_lease(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    lease_id: str,
    hub_client: HubClient | None,
    request_id: str = "lease-release",
    source_ip: str | None = None,
    now: datetime | None = None,
    commit_final: bool = True,
) -> Lease:
    """Idempotent lease release: transition to RELEASING, then complete CLOSE_TUNNEL fencing."""
    await authorize_lease(session, ctx, lease_id)
    lease = await _lock_lease_for_update(session, lease_id)
    cur_state = LeaseState(lease.state)
    if cur_state in TERMINAL_LEASE_STATES:
        return lease

    cur_now = now or datetime.now(UTC)
    lease_id_val = lease.id
    if cur_state in {LeaseState.ACTIVE, LeaseState.GRACE}:
        assert_transition(cur_state, LeaseState.RELEASING)
        lease.state = LeaseState.RELEASING.value
        lease.updated_at = cur_now
        LEASE_TRANSITIONS_TOTAL.labels(outcome="released").inc()
        await notify_event(session, "lease_changed", lease_id_val)
        profile = await session.get(BrowserProfile, lease.profile_id)
        await record_audit_event(
            session,
            actor_type="principal",
            actor_id=ctx.principal.id,
            action="lease.release",
            resource_type="lease",
            resource_id=lease_id_val,
            project_id=profile.project_id if profile else None,
            result="success",
            request_id=request_id,
            source_ip=source_ip,
        )
        await session.commit()
    else:
        # Already RELEASING/REVOKING: release the Lease lock before complete_lease_fencing()
        # acquires BrowserInstance -> Lease so repeated releases cannot deadlock with snapshot reconcile.
        await session.rollback()

    updated = await complete_lease_fencing(session, lease_id=lease_id_val, hub_client=hub_client, now=cur_now)
    if commit_final:
        await session.commit()
    return updated


async def revoke_lease(
    session: AsyncSession,
    *,
    lease_id: str,
    reason: str,
    actor_type: str,
    actor_id: str,
    hub_client: HubClient | None,
    request_id: str = "lease-revoke",
    source_ip: str | None = None,
    now: datetime | None = None,
    commit_final: bool = True,
) -> Lease:
    """Force-revoke an active/grace lease and fence the node."""
    if not reason.strip():
        raise AppError(ErrorCode.VALIDATION_FAILED, "Revoke reason is required")
    lease = await _lock_lease_for_update(session, lease_id)

    cur_state = LeaseState(lease.state)
    if cur_state in TERMINAL_LEASE_STATES:
        return lease

    cur_now = now or datetime.now(UTC)
    lease_id_val = lease.id
    if cur_state in {LeaseState.ACTIVE, LeaseState.GRACE}:
        assert_transition(cur_state, LeaseState.REVOKING)
        lease.state = LeaseState.REVOKING.value
        lease.revoke_reason = reason
        lease.updated_at = cur_now
        LEASE_TRANSITIONS_TOTAL.labels(outcome="revoked").inc()
        await notify_event(session, "lease_changed", lease_id_val)
        profile = await session.get(BrowserProfile, lease.profile_id)
        await record_audit_event(
            session,
            actor_type=actor_type,
            actor_id=actor_id,
            action="lease.revoke",
            resource_type="lease",
            resource_id=lease_id_val,
            project_id=profile.project_id if profile else None,
            result="success",
            reason=reason,
            request_id=request_id,
            source_ip=source_ip,
        )
        await session.commit()
    else:
        # Already RELEASING/REVOKING: release the Lease lock before complete_lease_fencing()
        # acquires BrowserInstance -> Lease so repeated revokes cannot deadlock with snapshot reconcile.
        await session.rollback()

    updated = await complete_lease_fencing(session, lease_id=lease_id_val, hub_client=hub_client, now=cur_now)
    if commit_final:
        await session.commit()
    return updated


async def force_fence_lease(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    lease_id: str,
    reason: str,
    request_id: str = "lease-force-fence",
    source_ip: str | None = None,
    now: datetime | None = None,
) -> Lease:
    """Platform Admin emergency override to fence/release a lease on a permanently dead node."""
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        raise AppError(ErrorCode.FORBIDDEN, "Platform Admin required for force-fence")
    if not reason.strip():
        raise AppError(ErrorCode.VALIDATION_FAILED, "Reason is required for force-fence")
    peek_inst_id = (
        await session.execute(select(Lease.instance_id).where(Lease.id == lease_id))
    ).scalar_one_or_none()
    if peek_inst_id is None:
        raise AppError(ErrorCode.NOT_FOUND, "Lease not found")
    inst = (
        await session.execute(
            select(BrowserInstance)
            .where(BrowserInstance.id == peek_inst_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    lease = await _lock_lease_for_update(session, lease_id)
    cur_state = LeaseState(lease.state)
    if cur_state in TERMINAL_LEASE_STATES:
        return lease

    cur_now = now or datetime.now(UTC)
    try:
        if cur_state in {LeaseState.ACTIVE, LeaseState.GRACE}:
            assert_transition(cur_state, LeaseState.REVOKING)
            lease.state = LeaseState.REVOKING.value
        assert_transition(LeaseState(lease.state), LeaseState.RELEASED)
    except InvalidStateTransitionError as exc:
        raise AppError(ErrorCode.INVALID_STATE_TRANSITION, str(exc)) from exc

    lease.state = LeaseState.RELEASED.value
    lease.revoke_reason = reason
    lease.released_at = cur_now
    lease.updated_at = cur_now

    if inst is not None and inst.state != InstanceState.STOPPED.value:
        inst.fenced_epoch = max(inst.fenced_epoch, lease.lease_epoch)
        inst.state = InstanceState.STOPPED.value
        inst.last_error = f"force_fenced:{reason}"
        inst.stopped_at = cur_now
        inst.updated_at = cur_now
        await notify_event(session, "instance_changed", inst.id)

    profile = await session.get(BrowserProfile, lease.profile_id)
    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="lease.force_fence",
        resource_type="lease",
        resource_id=lease.id,
        project_id=profile.project_id if profile else None,
        result="success",
        reason=reason,
        request_id=request_id,
        source_ip=source_ip,
    )
    await notify_event(session, "lease_changed", lease.id)
    await session.flush()
    return lease


async def list_leases_filtered(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    principal_id: str | None = None,
    instance_id: str | None = None,
    node_id: str | None = None,
    state: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> tuple[list[Lease], str | None]:
    page_limit = validate_limit(limit)
    cur = decode_ts_id_cursor(cursor)

    stmt = select(Lease)
    if ctx.role == PrincipalRole.OPERATOR:
        stmt = stmt.where(Lease.principal_id == ctx.principal.id)
    elif ctx.role == PrincipalRole.PROJECT_ADMIN:
        admin_pids = await get_administered_project_ids(session, ctx.principal.id)
        if not admin_pids:
            return [], None
        stmt = stmt.join(BrowserProfile, BrowserProfile.id == Lease.profile_id).where(
            BrowserProfile.project_id.in_(admin_pids)
        )
    if principal_id:
        stmt = stmt.where(Lease.principal_id == principal_id)
    if instance_id:
        stmt = stmt.where(Lease.instance_id == instance_id)
    if node_id:
        stmt = stmt.where(Lease.node_id == node_id)
    if state:
        stmt = stmt.where(Lease.state == state)
    if cur is not None:
        stmt = stmt.where(tuple_(Lease.created_at, Lease.id) < cur)
    stmt = stmt.order_by(Lease.created_at.desc(), Lease.id.desc()).limit(page_limit + 1)
    rows = list((await session.execute(stmt)).scalars().all())
    return slice_ts_id_page(
        rows,
        page_limit,
        ts_getter=lambda r: r.created_at,
        id_getter=lambda r: r.id,
    )


async def scan_leases_once(
    session: AsyncSession,
    *,
    hub_client: HubClient | None,
    reconnect_grace_seconds: int = 60,
    now: datetime | None = None,
) -> dict[str, int]:
    """Scan ACTIVE -> GRACE, GRACE -> REVOKING, and complete pending RELEASING/REVOKING fencing."""
    cur_now = now or datetime.now(UTC)
    counts = {"entered_grace": 0, "entered_revoking": 0, "fenced_released": 0}

    # 1) ACTIVE past expires_at -> GRACE (locked per-row to avoid racing renew)
    expired_active_ids = list(
        (
            await session.execute(
                select(Lease.id).where(
                    Lease.state == LeaseState.ACTIVE.value,
                    Lease.expires_at <= cur_now,
                )
            )
        ).scalars().all()
    )
    for lid in expired_active_ids:
        lease = (
            await session.execute(
                select(Lease).where(Lease.id == lid).with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if (
            lease is None
            or lease.state != LeaseState.ACTIVE.value
            or _aware(lease.expires_at) > cur_now
        ):
            continue
        exp = _aware(lease.expires_at)
        assert_transition(LeaseState.ACTIVE, LeaseState.GRACE)
        lease.state = LeaseState.GRACE.value
        lease.grace_until = exp + timedelta(seconds=reconnect_grace_seconds)
        lease.updated_at = cur_now
        counts["entered_grace"] += 1
        await notify_event(session, "lease_changed", lease.id)
        await record_audit_event(
            session,
            actor_type="system",
            actor_id="lease_scanner",
            action="lease.grace_entered",
            resource_type="lease",
            resource_id=lease.id,
            result="success",
            request_id="lease-scanner",
            occurred_at=cur_now,
        )

    # 2) GRACE past grace_until -> REVOKING (locked per-row to avoid racing renew)
    expired_grace_ids = list(
        (
            await session.execute(
                select(Lease.id).where(
                    Lease.state == LeaseState.GRACE.value,
                    Lease.grace_until.is_not(None),
                    Lease.grace_until <= cur_now,
                )
            )
        ).scalars().all()
    )
    for lid in expired_grace_ids:
        lease = (
            await session.execute(
                select(Lease).where(Lease.id == lid).with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if (
            lease is None
            or lease.state != LeaseState.GRACE.value
            or lease.grace_until is None
            or _aware(lease.grace_until) > cur_now
        ):
            continue
        assert_transition(LeaseState.GRACE, LeaseState.REVOKING)
        lease.state = LeaseState.REVOKING.value
        lease.revoke_reason = "lease_expired"
        lease.updated_at = cur_now
        LEASE_TRANSITIONS_TOTAL.labels(outcome="expired").inc()
        counts["entered_revoking"] += 1
        await notify_event(session, "lease_changed", lease.id)
        await record_audit_event(
            session,
            actor_type="system",
            actor_id="lease_scanner",
            action="lease.revoke",
            resource_type="lease",
            resource_id=lease.id,
            result="success",
            reason="lease_expired",
            request_id="lease-scanner",
            occurred_at=cur_now,
        )

    await session.commit()

    # 3) Retry fencing completion on RELEASING / REVOKING leases
    pending_ids = list(
        (
            await session.execute(
                select(Lease.id).where(
                    Lease.state.in_([LeaseState.RELEASING.value, LeaseState.REVOKING.value])
                )
            )
        ).scalars().all()
    )
    for lid in pending_ids:
        res = await complete_lease_fencing(session, lease_id=lid, hub_client=hub_client, now=cur_now)
        if res.state == LeaseState.RELEASED.value:
            counts["fenced_released"] += 1
        await session.commit()

    # 4) Retry pending ephemeral instance cleanups & DELETING profiles
    await scan_pending_cleanups(session, hub_client=hub_client, now=cur_now)
    return counts


async def scan_pending_cleanups(
    session: AsyncSession,
    *,
    hub_client: HubClient | None,
    now: datetime | None = None,
) -> int:
    """Retry STOPPING instances marked cleanup_pending and DELETING profiles once home nodes are online."""
    if hub_client is None:
        return 0
    cur_now = now or datetime.now(UTC)
    cleaned = 0

    pending_inst_ids = list(
        (
            await session.execute(
                select(BrowserInstance.id).where(
                    BrowserInstance.cleanup_pending.is_(True),
                    BrowserInstance.state != InstanceState.STOPPED.value,
                )
            )
        )
        .scalars()
        .all()
    )
    touched_profile_ids: set[str] = set()
    for inst_id in pending_inst_ids:
        inst = await session.get(BrowserInstance, inst_id, populate_existing=True)
        if inst is None or not inst.cleanup_pending or inst.state == InstanceState.STOPPED.value:
            continue
        node = await session.get(Node, inst.node_id, populate_existing=True)
        if node is None or node.status == NodeState.OFFLINE.value:
            continue
        prof = await session.get(BrowserProfile, inst.profile_id, populate_existing=True)
        del_dir = prof is not None and (
            prof.mode == ProfileMode.EPHEMERAL.value or prof.status == ProfileStatus.DELETING.value
        )
        ok = False
        dir_deleted_ok = False
        if del_dir and prof is not None:
            touched_profile_ids.add(prof.id)
            ok, dir_deleted_ok = await dispatch_stop_and_delete_profile_dir(
                hub_client.send_command,
                node_id=inst.node_id,
                node_protocol_version=node.protocol_version,
                instance_id=inst.id,
                profile_id=inst.profile_id,
                generation=inst.generation,
                reason="pending_cleanup_retry",
                request_id=f"retry-cleanup-{inst.id}",
                deadline_seconds=15.0,
            )
        else:
            try:
                cmd_res = await hub_client.send_command(
                    inst.node_id,
                    command_type=MessageType.STOP_BROWSER,
                    payload=StopBrowserPayload(
                        instance_id=inst.id,
                        profile_id=inst.profile_id,
                        generation=inst.generation,
                        reason="pending_cleanup_retry",
                        delete_profile_dir=False,
                    ),
                    request_id=f"retry-cleanup-{inst.id}",
                    deadline_seconds=15.0,
                )
                ok = cmd_res.ok
            except AppError:
                ok = False
        if ok:
            inst.state = InstanceState.STOPPED.value
            inst.stopped_at = cur_now
            inst.cleanup_pending = False
            inst.updated_at = cur_now
            if del_dir and prof is not None and prof.status != ProfileStatus.DELETED.value:
                if dir_deleted_ok:
                    prof.status = ProfileStatus.DELETED.value
                    prof.deleted_at = cur_now
                    prof.updated_at = cur_now
                else:
                    prof.status = ProfileStatus.DELETING.value
                    prof.updated_at = cur_now
            await notify_event(session, "instance_changed", inst.id)
            await session.commit()
            cleaned += 1

    deleting_profile_ids = list(
        (
            await session.execute(
                select(BrowserProfile.id).where(BrowserProfile.status == ProfileStatus.DELETING.value)
            )
        )
        .scalars()
        .all()
    )
    for prof_id in deleting_profile_ids:
        if prof_id in touched_profile_ids:
            continue
        prof = await session.get(BrowserProfile, prof_id, populate_existing=True)
        if prof is None or prof.status != ProfileStatus.DELETING.value:
            continue
        # Never mark a DELETING profile (including ephemeral profiles with home_node_id=None)
        # as DELETED while any associated instance is still non-STOPPED or while an active
        # reservation still references it. Once all instances are STOPPED, allow profile
        # directory cleanup to proceed independently even if an old cleanup_pending flag was set.
        pending_inst = (
            await session.execute(
                select(BrowserInstance.id)
                .where(
                    BrowserInstance.profile_id == prof.id,
                    BrowserInstance.state != InstanceState.STOPPED.value,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if pending_inst is not None:
            continue
        pending_res = (
            await session.execute(
                select(CapacityReservation.id)
                .where(
                    CapacityReservation.profile_id == prof.id,
                    CapacityReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if pending_res is not None:
            continue

        last_inst = (
            await session.execute(
                select(BrowserInstance)
                .where(BrowserInstance.profile_id == prof.id)
                .order_by(BrowserInstance.updated_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        target_node_id = prof.home_node_id or (last_inst.node_id if last_inst is not None else None)
        if target_node_id is None:
            prof.status = ProfileStatus.DELETED.value
            prof.deleted_at = cur_now
            prof.updated_at = cur_now
            await session.commit()
            cleaned += 1
            continue
        node = await session.get(Node, target_node_id, populate_existing=True)
        if node is None or node.status == NodeState.OFFLINE.value:
            continue
        ok = await dispatch_profile_dir_cleanup(
            hub_client.send_command,
            node_id=target_node_id,
            node_protocol_version=node.protocol_version,
            last_instance_id=last_inst.id if last_inst is not None else None,
            profile_id=prof.id,
            reason="profile_deleted_retry",
            request_id=f"retry-del-prof-{prof.id}",
            deadline_seconds=10.0,
        )
        if ok:
            await session.execute(
                update(BrowserInstance)
                .where(
                    BrowserInstance.profile_id == prof.id,
                    BrowserInstance.state == InstanceState.STOPPED.value,
                    BrowserInstance.cleanup_pending.is_(True),
                )
                .values(cleanup_pending=False, updated_at=cur_now)
            )
            prof.status = ProfileStatus.DELETED.value
            prof.deleted_at = cur_now
            prof.updated_at = cur_now
            await session.commit()
            cleaned += 1

    # Reconcile expired ACTIVE (or stale RECONCILING) reservations whose CREATE_BROWSER never finalized
    # Scan plain IDs so rollback/commit inside per-reservation reconcile never expires sibling ORM objects.
    expired_res_ids = list(
        (
            await session.execute(
                select(CapacityReservation.id).where(
                    CapacityReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
                    CapacityReservation.expires_at <= cur_now,
                )
            )
        )
        .scalars()
        .all()
    )
    for res_id in expired_res_ids:
        res = await session.get(CapacityReservation, res_id, populate_existing=True)
        if res is None or res.status not in ACTIVE_RESERVATION_STATUSES:
            continue
        target_iid = res.instance_id or res.id
        node = await session.get(Node, res.node_id, populate_existing=True)
        if node is None or node.status == NodeState.OFFLINE.value:
            continue
        prof = await session.get(BrowserProfile, res.profile_id, populate_existing=True)
        pmode = prof.mode if prof is not None else ProfileMode.PERSISTENT.value
        reconciled = await reconcile_uncertain_create(
            session,
            hub_client=hub_client,
            reservation_id=res.id,
            instance_id=target_iid,
            node_id=res.node_id,
            profile_id=res.profile_id,
            profile_mode=pmode,
            reason="expired_reservation_reconcile",
            claim_unfinalized_only=True,
            now=cur_now,
        )
        if reconciled is not None:
            cleaned += 1

    return cleaned


async def reconcile_uncertain_create(
    session: AsyncSession,
    *,
    hub_client: HubClient,
    reservation_id: str,
    instance_id: str,
    node_id: str,
    profile_id: str,
    profile_mode: str,
    default_generation: int = 1,
    next_lease_epoch: int = 1,
    fenced_epoch: int = 0,
    reason: str = "create_reconcile",
    claim_unfinalized_only: bool = False,
    now: datetime | None = None,
) -> bool | None:
    """Reconcile an in-flight CREATE_BROWSER whose outcome is uncertain or superseded.

    Atomically claims the CapacityReservation into RECONCILING before sending GET_BROWSER RPC
    so concurrent completion and expiry cleanup serialize cleanly.
    Returns:
      - None if claim_unfinalized_only=True and another worker/completion already claimed/finished it
      - True when Worker positively confirms no live instance exists (NOT_FOUND or STOPPED)
      - False when instance exists or Worker is unreachable (persists cleanup_pending=True & CONSUMED)
    """
    cur_now = now or datetime.now(UTC)
    del_dir = profile_mode == ProfileMode.EPHEMERAL.value
    reconcile_claim = f"reconcile:{uuid.uuid4().hex}"

    locked_res = (
        await session.execute(
            select(CapacityReservation)
            .where(CapacityReservation.id == reservation_id)
            .with_for_update(skip_locked=claim_unfinalized_only)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked_res is None or locked_res.status not in ACTIVE_RESERVATION_STATUSES:
        await session.rollback()
        return None
    if locked_res.status == "RECONCILING" and _aware(locked_res.expires_at) > cur_now:
        await session.rollback()
        return None
    if claim_unfinalized_only:
        if _aware(locked_res.expires_at) > cur_now:
            await session.rollback()
            return None
        existing_inst = (
            await session.execute(
                select(BrowserInstance)
                .where(BrowserInstance.id == instance_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if existing_inst is not None:
            locked_res.status = "CONSUMED"
            locked_res.instance_id = existing_inst.id
            await session.commit()
            return None

    locked_res.status = "RECONCILING"
    locked_res.request_id = reconcile_claim
    locked_res.expires_at = cur_now + timedelta(seconds=30)
    await session.commit()

    confirmed_absent = False
    observed_gen = default_generation
    try:
        info_res = await hub_client.send_command(
            node_id,
            command_type=MessageType.GET_BROWSER,
            payload=GetBrowserPayload(instance_id=instance_id, include_targets=False),
            request_id=f"reconcile-get-{instance_id}",
            deadline_seconds=5.0,
        )
        if not info_res.ok and info_res.error_code == ErrorCode.NOT_FOUND:
            confirmed_absent = True
        elif info_res.ok:
            rep_state = str(info_res.data.get("state", ""))
            observed_gen = int(info_res.data.get("generation", default_generation))
            if rep_state == InstanceState.STOPPED.value:
                confirmed_absent = True
    except (AppError, Exception):
        confirmed_absent = False

    db_res = (
        await session.execute(
            select(CapacityReservation)
            .where(CapacityReservation.id == reservation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if (
        db_res is None
        or db_res.status != "RECONCILING"
        or db_res.request_id != reconcile_claim
    ):
        await session.rollback()
        return None
    db_profile = (
        await session.execute(
            select(BrowserProfile)
            .where(BrowserProfile.id == profile_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    if confirmed_absent:
        db_res.status = "RELEASED"
        if del_dir and db_profile is not None and db_profile.status != ProfileStatus.DELETED.value:
            db_profile.status = ProfileStatus.DELETED.value
            db_profile.deleted_at = cur_now
            db_profile.updated_at = cur_now
        await session.commit()
        return True

    inst = (
        await session.execute(
            select(BrowserInstance)
            .where(BrowserInstance.id == instance_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if inst is None:
        inst = BrowserInstance(
            id=instance_id,
            node_id=node_id,
            profile_id=profile_id,
            generation=observed_gen,
            state=InstanceState.STOPPING.value,
            next_lease_epoch=next_lease_epoch,
            fenced_epoch=fenced_epoch,
            cleanup_pending=True,
            last_used_at=cur_now,
            created_at=cur_now,
            updated_at=cur_now,
        )
        session.add(inst)
    else:
        inst.generation = observed_gen
        inst.state = InstanceState.STOPPING.value
        inst.cleanup_pending = True
        inst.updated_at = cur_now

    db_res.status = "CONSUMED"
    db_res.instance_id = instance_id
    if del_dir and db_profile is not None and db_profile.status != ProfileStatus.DELETED.value:
        db_profile.status = ProfileStatus.DELETING.value
        db_profile.updated_at = cur_now
    if not del_dir and db_profile is not None and db_profile.home_node_id is None:
        db_profile.home_node_id = node_id
        db_profile.updated_at = cur_now
    await notify_event(session, "instance_changed", instance_id)
    await session.commit()

    node_row = await session.get(Node, node_id, populate_existing=True)
    stop_ok = False
    dir_deleted_ok = False
    if del_dir:
        stop_ok, dir_deleted_ok = await dispatch_stop_and_delete_profile_dir(
            hub_client.send_command,
            node_id=node_id,
            node_protocol_version=node_row.protocol_version if node_row is not None else None,
            instance_id=instance_id,
            profile_id=profile_id,
            generation=observed_gen,
            reason=reason,
            request_id=f"reconcile-stop-{instance_id}",
            deadline_seconds=10.0,
        )
    else:
        try:
            stop_res = await hub_client.send_command(
                node_id,
                command_type=MessageType.STOP_BROWSER,
                payload=StopBrowserPayload(
                    instance_id=instance_id,
                    profile_id=profile_id,
                    generation=observed_gen,
                    reason=reason,
                    delete_profile_dir=False,
                ),
                request_id=f"reconcile-stop-{instance_id}",
                deadline_seconds=10.0,
            )
            stop_ok = stop_res.ok
        except (AppError, Exception):
            stop_ok = False

    if stop_ok:
        refreshed_inst = await session.get(BrowserInstance, instance_id)
        done_now = datetime.now(UTC)
        if refreshed_inst is not None:
            refreshed_inst.state = InstanceState.STOPPED.value
            refreshed_inst.stopped_at = done_now
            refreshed_inst.cleanup_pending = False
            refreshed_inst.updated_at = done_now
        if del_dir and dir_deleted_ok:
            refreshed_prof = await session.get(BrowserProfile, profile_id)
            if refreshed_prof is not None:
                refreshed_prof.status = ProfileStatus.DELETED.value
                refreshed_prof.deleted_at = done_now
                refreshed_prof.updated_at = done_now
        await notify_event(session, "instance_changed", instance_id)
        await session.commit()
    return False


async def reconcile_created_entries(
    session: AsyncSession,
    *,
    hub_client: HubClient,
    entries: list[dict[str, Any]],
    reason: str = "idempotency_superseded",
) -> None:
    """Reconcile any unfinalized pre-created instances after losing idempotency ownership."""
    for entry in entries:
        if entry.get("completed"):
            continue
        entry["completed"] = True
        await reconcile_uncertain_create(
            session,
            hub_client=hub_client,
            reservation_id=str(entry["reservation_id"]),
            instance_id=str(entry["instance_id"]),
            node_id=str(entry["node_id"]),
            profile_id=str(entry["profile_id"]),
            profile_mode=str(entry["profile_mode"]),
            default_generation=int(entry.get("generation", 1)),
            next_lease_epoch=int(entry.get("next_lease_epoch", 1)),
            fenced_epoch=int(entry.get("fenced_epoch", 0)),
            reason=reason,
        )


_bound_hub_client: HubClient | None = None


def bind_lease_hub_client(hub_client: HubClient | None) -> None:
    global _bound_hub_client
    _bound_hub_client = hub_client


def install_auth_lease_revocation_hook() -> None:
    """Wire Group 5 principal/key revocation hook into Lease REVOKING + fencing."""

    async def _revoke_principal_leases(
        session: AsyncSession, principal_id: str, reason: str
    ) -> list[str]:
        peek_rows = (
            await session.execute(
                select(Lease.id, Lease.instance_id).where(
                    Lease.principal_id == principal_id,
                    Lease.state.in_([LeaseState.ACTIVE.value, LeaseState.GRACE.value]),
                )
            )
        ).all()
        if not peek_rows:
            return []
        inst_ids = sorted({r[1] for r in peek_rows})
        await session.execute(
            select(BrowserInstance)
            .where(BrowserInstance.id.in_(inst_ids))
            .order_by(BrowserInstance.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        rows = (
            await session.execute(
                select(Lease)
                .where(
                    Lease.principal_id == principal_id,
                    Lease.state.in_([LeaseState.ACTIVE.value, LeaseState.GRACE.value]),
                )
                .order_by(Lease.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
        now = datetime.now(UTC)
        revoked_ids: list[str] = []
        for lease in rows:
            assert_transition(LeaseState(lease.state), LeaseState.REVOKING)
            lease.state = LeaseState.REVOKING.value
            lease.revoke_reason = reason
            lease.updated_at = now
            revoked_ids.append(lease.id)
            await notify_event(session, "lease_changed", lease.id)
            await record_audit_event(
                session,
                actor_type="system",
                actor_id="auth_revocation_hook",
                action="lease.revoke",
                resource_type="lease",
                resource_id=lease.id,
                result="success",
                reason=reason,
                request_id="auth-revoke",
                metadata={"principal_id": principal_id},
            )
        await session.flush()
        # Attempt immediate fencing for active leases when hub_client is bound
        if _bound_hub_client is not None:
            for lid in revoked_ids:
                await complete_lease_fencing(
                    session, lease_id=lid, hub_client=_bound_hub_client, now=now
                )
        return revoked_ids

    set_lease_revocation_hook(_revoke_principal_leases)


def active_lease_state_values() -> tuple[str, ...]:
    return tuple(s.value for s in ACTIVE_LEASE_STATES)


def get_lease_summary_dict(lease: Lease) -> dict[str, Any]:
    return {
        "id": lease.id,
        "instance_id": lease.instance_id,
        "principal_id": lease.principal_id,
        "profile_id": lease.profile_id,
        "node_id": lease.node_id,
        "instance_generation": lease.instance_generation,
        "lease_epoch": lease.lease_epoch,
        "state": lease.state,
        "expires_at": lease.expires_at,
        "grace_until": lease.grace_until,
        "released_at": lease.released_at,
        "revoke_reason": lease.revoke_reason,
    }


async def issue_connect_ticket(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    lease_id: str,
    gateway_id: str,
    public_base_url: str,
    ticket_ttl_seconds: int = 60,
    reconnect_grace_seconds: int = 60,
    pepper: str,
    idempotency_key: str | None = None,
    now: datetime | None = None,
) -> tuple[ConnectTicket, str]:
    """Issue a one-time short-lived CDP connect ticket (plaintext returned once, hash stored)."""
    lease = await session.get(Lease, lease_id)
    if lease is None or lease.principal_id != ctx.principal.id:
        raise AppError(ErrorCode.NOT_FOUND, "Lease not found")
    cur_now = now or datetime.now(UTC)
    if not is_lease_connectable(
        lease,
        now=cur_now,
        reconnect_grace_seconds=reconnect_grace_seconds,
    ):
        raise AppError(
            ErrorCode.LEASE_EXPIRED,
            f"Connect ticket denied: lease is {lease.state} or grace window elapsed",
        )
    ticket_id = str(uuid.uuid4())
    if idempotency_key:
        raw_ticket, ticket_hash = derive_idempotent_connect_ticket(
            pepper,
            ticket_id=ticket_id,
            principal_id=ctx.principal.id,
            lease_id=lease.id,
            idempotency_key=idempotency_key,
        )
    else:
        raw_ticket, ticket_hash = generate_opaque_token(pepper)
    rec = ConnectTicket(
        id=ticket_id,
        lease_id=lease.id,
        lease_epoch=lease.lease_epoch,
        instance_id=lease.instance_id,
        principal_id=ctx.principal.id,
        gateway_id=gateway_id,
        ticket_hash=ticket_hash,
        expires_at=cur_now + timedelta(seconds=ticket_ttl_seconds),
    )
    session.add(rec)
    await session.flush()

    base = public_base_url.rstrip("/")
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://") :]
    else:
        ws_base = "wss://" + base
    cdp_url = f"{ws_base}/cdp/connect?ticket={raw_ticket}"
    return rec, cdp_url


async def purge_expired_leases_and_tunnels(
    session: AsyncSession,
    *,
    retention_days: int = 30,
    now: datetime | None = None,
) -> dict[str, int]:
    """Delete closed tunnels and terminal leases older than retention_days (17.4)."""
    cur_now = now or datetime.now(UTC)
    cutoff = cur_now - timedelta(days=retention_days)

    del_tunnels = await session.execute(
        delete(Tunnel).where(
            Tunnel.state == "CLOSED",
            Tunnel.closed_at.is_not(None),
            Tunnel.closed_at < cutoff,
        )
    )
    tunnels_deleted = int(del_tunnels.rowcount or 0)

    old_lease_ids = list(
        (
            await session.execute(
                select(Lease.id).where(
                    Lease.state.in_([s.value for s in TERMINAL_LEASE_STATES]),
                    Lease.updated_at < cutoff,
                )
            )
        )
        .scalars()
        .all()
    )
    leases_deleted = 0
    if old_lease_ids:
        await session.execute(delete(ConnectTicket).where(ConnectTicket.lease_id.in_(old_lease_ids)))
        more_t = await session.execute(delete(Tunnel).where(Tunnel.lease_id.in_(old_lease_ids)))
        tunnels_deleted += int(more_t.rowcount or 0)
        await session.execute(
            update(AcquisitionRequest)
            .where(AcquisitionRequest.lease_id.in_(old_lease_ids))
            .values(lease_id=None)
        )
        await session.execute(
            update(Capture)
            .where(Capture.lease_id.in_(old_lease_ids))
            .values(lease_id=None)
        )
        del_leases = await session.execute(delete(Lease).where(Lease.id.in_(old_lease_ids)))
        leases_deleted = int(del_leases.rowcount or 0)

    if tunnels_deleted > 0 or leases_deleted > 0:
        await record_audit_event(
            session,
            actor_type="system",
            actor_id="retention_cleaner",
            action="lease_tunnel.purge",
            resource_type="leases",
            resource_id="retention",
            result="success",
            request_id="lease-tunnel-retention",
            metadata={"tunnels_deleted": tunnels_deleted, "leases_deleted": leases_deleted},
            occurred_at=cur_now,
        )
    return {"tunnels_deleted": tunnels_deleted, "leases_deleted": leases_deleted}
