"""Scheduling engine: sync acquire, reuse, reservation, failover, LRU eviction, queue, idle reaper."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from rbp_protocol import (
    ACTIVE_LEASE_STATES,
    AcquisitionState,
    CreateBrowserPayload,
    ErrorCode,
    GetBrowserPayload,
    InstanceState,
    MessageType,
    NodeState,
    PrincipalRole,
    ProfileMode,
    ProfileStatus,
    StopBrowserPayload,
)
from sqlalchemy import and_, func, not_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.audit.service import record_audit_event
from rbp_control.auth.authz import authorize_profile, is_project_admin_for
from rbp_control.auth.dependencies import AuthContext
from rbp_control.auth.service import ROLE_ALLOWED_SCOPES
from rbp_control.config import ControlSettings
from rbp_control.db.models import (
    AcquisitionRequest,
    ApiKey,
    BrowserInstance,
    BrowserProfile,
    CapacityReservation,
    ConsoleSession,
    Lease,
    Node,
    Principal,
    Project,
)
from rbp_control.errors import AppError
from rbp_control.events import notify_event
from rbp_control.leases.service import (
    ACTIVE_RESERVATION_STATUSES,
    dispatch_stop_and_delete_profile_dir,
    grant_lease_for_instance,
    reconcile_uncertain_create,
)
from rbp_control.metrics import (
    ACQUISITION_WAIT_SECONDS,
    INSTANCE_CREATE_SECONDS,
    INSTANCE_CREATE_TOTAL,
    LEASE_ACQUIRE_LATENCY,
    PROFILE_LOCK_CONFLICTS_TOTAL,
)
from rbp_control.nodes.hub_client import HubClient
from rbp_control.nodes.validation import compute_effective_capacity
from rbp_control.profiles.service import create_ephemeral_profile


@dataclass
class AcquireOutcome:
    status_code: int  # 200 (reuse) | 201 (new) | 202 (queued)
    lease: Lease | None = None
    acquisition_request: AcquisitionRequest | None = None
    reused: bool = False


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _node_eligible(node: Node | None, required_tags: list[str]) -> bool:
    return (
        node is not None
        and node.status == NodeState.ONLINE.value
        and not node.draining
        and all(t in (node.tags or []) for t in required_tags)
    )


async def _verify_grant_auth(
    session: AsyncSession,
    *,
    principal_id: str,
    profile_id: str | None,
    key_id: str | None,
    session_id: str | None,
    check_now: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
    lock: bool = True,
) -> datetime:
    p_stmt = (
        select(Principal)
        .where(Principal.id == principal_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        p_stmt = p_stmt.with_for_update()
    principal = (await session.execute(p_stmt)).scalar_one_or_none()

    k_rec: ApiKey | None = None
    if isinstance(key_id, str) and key_id:
        k_stmt = (
            select(ApiKey)
            .where(ApiKey.id == key_id)
            .execution_options(populate_existing=True)
        )
        if lock:
            k_stmt = k_stmt.with_for_update()
        k_rec = (await session.execute(k_stmt)).scalar_one_or_none()

    cs_rec: ConsoleSession | None = None
    if isinstance(session_id, str) and session_id:
        cs_stmt = (
            select(ConsoleSession)
            .where(ConsoleSession.id == session_id)
            .execution_options(populate_existing=True)
        )
        if lock:
            cs_stmt = cs_stmt.with_for_update()
        cs_rec = (await session.execute(cs_stmt)).scalar_one_or_none()

    # Re-read live clock AFTER acquiring principal & credential locks so credentials
    # that expired while waiting for a lock are never accepted.
    effective_now = now_fn() if now_fn is not None else (check_now or datetime.now(UTC))

    if principal is None or principal.status != "ACTIVE":
        raise AppError(ErrorCode.UNAUTHENTICATED, "principal_or_credential_revoked")
    if isinstance(key_id, str) and key_id:
        if (
            k_rec is None
            or k_rec.revoked_at is not None
            or (k_rec.expires_at is not None and _aware(k_rec.expires_at) <= effective_now)
        ):
            raise AppError(ErrorCode.UNAUTHENTICATED, "principal_or_credential_revoked")
    if isinstance(session_id, str) and session_id:
        if (
            cs_rec is None
            or cs_rec.revoked_at is not None
            or _aware(cs_rec.expires_at) <= effective_now
        ):
            raise AppError(ErrorCode.UNAUTHENTICATED, "principal_or_credential_revoked")
    if profile_id is not None:
        p_role = PrincipalRole(principal.role)
        synth_ctx = AuthContext(
            principal=principal,
            role=p_role,
            effective_scopes=ROLE_ALLOWED_SCOPES[p_role],
            auth_method="api_key",
            key_id=key_id,
            session_id=session_id,
        )
        await authorize_profile(session, synth_ctx, profile_id, require_manage=False)
    return effective_now


async def _has_waiting_request_for_profile(
    session: AsyncSession,
    *,
    profile_id: str,
    now: datetime,
) -> bool:
    waiting_id = (
        await session.execute(
            select(AcquisitionRequest.id)
            .where(
                AcquisitionRequest.state == AcquisitionState.WAITING.value,
                AcquisitionRequest.profile_id == profile_id,
                AcquisitionRequest.deadline_at > now,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return waiting_id is not None


async def _count_competing_waiting_for_node(
    session: AsyncSession,
    *,
    node: Node,
    now: datetime,
) -> int:
    waiting_rows = (
        await session.execute(
            select(AcquisitionRequest).where(
                AcquisitionRequest.state == AcquisitionState.WAITING.value,
                AcquisitionRequest.deadline_at > now,
            )
        )
    ).scalars().all()
    if not waiting_rows:
        return 0
    node_tag_set = set(node.tags or [])
    competing = 0
    for req in waiting_rows:
        req_tags = list((req.request_json or {}).get("node_tags") or [])
        if req_tags and not set(req_tags).issubset(node_tag_set):
            continue
        if req.profile_id is None:
            competing += 1
            continue
        prof = await session.get(BrowserProfile, req.profile_id)
        if prof is None or prof.status in {ProfileStatus.DELETED.value, ProfileStatus.DELETING.value}:
            continue
        if prof.home_node_id is not None and prof.home_node_id != node.id:
            continue
        existing_inst_id = (
            await session.execute(
                select(BrowserInstance.id)
                .where(
                    BrowserInstance.profile_id == prof.id,
                    BrowserInstance.state != InstanceState.STOPPED.value,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing_inst_id is None:
            competing += 1
    return competing


async def _check_quotas(
    session: AsyncSession,
    *,
    principal_id: str,
    project_id: str | None,
    lock: bool = False,
) -> None:
    if lock:
        if project_id:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                {"k": f"rbp-quota-proj-{project_id}"},
            )
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
            {"k": f"rbp-quota-prin-{principal_id}"},
        )
    active_states = [s.value for s in ACTIVE_LEASE_STATES]
    principal = (
        await session.execute(
            select(Principal)
            .where(Principal.id == principal_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if principal and principal.max_concurrent_leases is not None:
        used = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Lease)
                    .where(Lease.principal_id == principal_id, Lease.state.in_(active_states))
                )
            ).scalar_one()
        )
        if used >= principal.max_concurrent_leases:
            raise AppError(
                ErrorCode.QUOTA_EXCEEDED,
                "Principal concurrent lease quota exceeded",
                details={
                    "reason": "quota_exceeded",
                    "scope": "principal",
                    "limit": principal.max_concurrent_leases,
                    "current": used,
                },
            )

    if project_id:
        proj = (
            await session.execute(
                select(Project)
                .where(Project.id == project_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if proj and proj.max_concurrent_leases is not None:
            proj_used = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(Lease)
                        .join(BrowserProfile, BrowserProfile.id == Lease.profile_id)
                        .where(
                            BrowserProfile.project_id == project_id,
                            Lease.state.in_(active_states),
                        )
                    )
                ).scalar_one()
            )
            if proj_used >= proj.max_concurrent_leases:
                raise AppError(
                    ErrorCode.QUOTA_EXCEEDED,
                    "Project concurrent lease quota exceeded",
                    details={
                        "reason": "quota_exceeded",
                        "scope": "project",
                        "limit": proj.max_concurrent_leases,
                        "current": proj_used,
                    },
                )


async def _count_node_load(session: AsyncSession, node_id: str, now: datetime) -> tuple[int, int]:
    occupied = int(
        (
            await session.execute(
                select(func.count())
                .select_from(BrowserInstance)
                .where(
                    BrowserInstance.node_id == node_id,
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
                    CapacityReservation.node_id == node_id,
                    CapacityReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
                )
            )
        ).scalar_one()
    )
    return occupied, reserved


async def _evaluate_candidate_nodes(
    session: AsyncSession,
    *,
    home_node_id: str | None,
    required_tags: list[str],
    rejected_node_ids: set[str],
    now: datetime,
) -> tuple[list[tuple[Node, int]], str, int]:
    """Filter schedulable nodes & diagnose failure reason if none available."""
    all_nodes = list((await session.execute(select(Node))).scalars().all())
    if home_node_id is not None:
        home = next((n for n in all_nodes if n.id == home_node_id), None)
        if home is None or home.status != NodeState.ONLINE.value or home.draining:
            return [], "home_node_offline", 1
        candidates = [home]
    else:
        candidates = all_nodes

    tag_matched = [n for n in candidates if all(t in (n.tags or []) for t in required_tags)]
    if not tag_matched:
        return [], "no_matching_tags", len(candidates)

    degraded_matched = [
        n for n in tag_matched if n.status == NodeState.DEGRADED.value and not n.draining
    ]
    online = [
        n
        for n in tag_matched
        if n.status == NodeState.ONLINE.value and not n.draining and n.id not in rejected_node_ids
    ]
    if not online:
        if degraded_matched:
            return [], "node_resource_pressure", len(tag_matched)
        return [], "all_nodes_full", len(tag_matched)

    scored: list[tuple[Node, int]] = []
    for n in online:
        eff_cap = compute_effective_capacity(n.reported_max_instances, n.policy_max_instances)
        occ, res = await _count_node_load(session, n.id, now)
        free = eff_cap - occ - res
        scored.append((n, free))

    # Prefer largest remaining free capacity, tie-break by lowest cpu_percent
    scored.sort(key=lambda item: (-item[1], item[0].cpu_percent, item[0].id))
    return scored, "all_nodes_full", len(tag_matched)


async def _try_evict_lru_instance(
    session: AsyncSession,
    *,
    candidate_node_ids: list[str],
    min_idle_seconds: int,
    hub_client: HubClient,
    now: datetime,
) -> str | None:
    """Evict oldest READY idle persistent instance meeting min_idle_seconds; returns node_id freed."""
    cutoff = now - timedelta(seconds=min_idle_seconds)
    active_states = [s.value for s in ACTIVE_LEASE_STATES]
    has_active_lease = (
        select(Lease.id)
        .where(Lease.instance_id == BrowserInstance.id, Lease.state.in_(active_states))
        .exists()
    )
    stmt = (
        select(BrowserInstance)
        .where(
            BrowserInstance.node_id.in_(candidate_node_ids),
            BrowserInstance.state == InstanceState.READY.value,
            BrowserInstance.last_used_at <= cutoff,
            not_(has_active_lease),
        )
        .order_by(BrowserInstance.last_used_at.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    victim = (await session.execute(stmt)).scalar_one_or_none()
    if victim is None:
        return None

    victim.state = InstanceState.STOPPING.value
    victim.updated_at = now
    await notify_event(session, "instance_changed", victim.id)
    await session.commit()

    # Stop victim synchronously so node slot is truly freed before new allocation
    try:
        res = await hub_client.send_command(
            victim.node_id,
            command_type=MessageType.STOP_BROWSER,
            payload=StopBrowserPayload(
                instance_id=victim.id,
                generation=victim.generation,
                reason="lru_eviction",
                delete_profile_dir=False,
            ),
            request_id=f"lru-stop-{victim.id}",
            deadline_seconds=15.0,
        )
        stopped = res.ok
    except AppError:
        stopped = False

    db_victim = await session.get(BrowserInstance, victim.id)
    if db_victim is not None and stopped:
        db_victim.state = InstanceState.STOPPED.value
        db_victim.stopped_at = datetime.now(UTC)
        db_victim.updated_at = db_victim.stopped_at
        await notify_event(session, "instance_changed", db_victim.id)
        await record_audit_event(
            session,
            actor_type="system",
            actor_id="scheduler",
            action="instance.lru_evict",
            resource_type="browser_instance",
            resource_id=db_victim.id,
            result="success",
            request_id="scheduler-lru",
            metadata={"node_id": db_victim.node_id, "profile_id": db_victim.profile_id},
        )
        await session.commit()
        return db_victim.node_id
    if db_victim is not None:
        db_victim.cleanup_pending = True
        db_victim.updated_at = datetime.now(UTC)
        await session.commit()
    return None


async def _attempt_allocate_once(
    session: AsyncSession,
    *,
    principal_id: str,
    profile_id: str | None,
    project_id: str | None,
    reuse: bool,
    required_tags: list[str],
    settings: ControlSettings,
    hub_client: HubClient,
    request_id: str,
    source_ip: str | None = None,
    acquisition_request_id: str | None = None,
    key_id: str | None = None,
    session_id: str | None = None,
    now: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
    commit_final: bool = True,
    created_tracker: list[dict[str, Any]] | None = None,
) -> tuple[str, Lease | None, bool, str, dict[str, Any]]:
    """
    Single allocation pass.
    Returns (status, lease, reused, fail_code, fail_details):
      status in {"granted", "retryable_full", "fatal"}
    """
    _now: Callable[[], datetime] = (
        (lambda: now) if now is not None else (now_fn or (lambda: datetime.now(UTC)))
    )
    cur_now = _now()
    profile: BrowserProfile | None = None

    profile_lock_held = False
    if profile_id is not None:
        # Lock profile row cleanly with populate_existing to serialize against concurrent delete
        profile = (
            await session.execute(
                select(BrowserProfile)
                .where(BrowserProfile.id == profile_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if profile is None or profile.status in {
            ProfileStatus.DELETED.value,
            ProfileStatus.DELETING.value,
        }:
            return "fatal", None, False, ErrorCode.PROFILE_NOT_FOUND.value, {"reason": "not_found"}
        profile_lock_held = True

        # Do not let synchronous callers cut in front of earlier WAITING requests for this profile
        if acquisition_request_id is None and await _has_waiting_request_for_profile(
            session, profile_id=profile.id, now=cur_now
        ):
            await session.rollback()
            return (
                "retryable_full",
                None,
                False,
                ErrorCode.PROFILE_IN_USE.value,
                {"reason": "profile_in_use", "queued_behind_waiting": True},
            )

        # Check existing active instance or unreconciled reservation for this profile
        active_res = (
            await session.execute(
                select(CapacityReservation).where(
                    CapacityReservation.profile_id == profile.id,
                    CapacityReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
                )
            )
        ).scalar_one_or_none()
        if active_res is not None:
            await session.rollback()
            return (
                "retryable_full",
                None,
                False,
                ErrorCode.PROFILE_IN_USE.value,
                {"reason": "profile_in_use"},
            )

        # Peek existing non-stopped instance first so we can lock Node BEFORE BrowserInstance
        # (matching reconcile_node_snapshot's Node -> BrowserInstance lock order to prevent deadlocks).
        peek_row = (
            await session.execute(
                select(BrowserInstance.id, BrowserInstance.node_id).where(
                    BrowserInstance.profile_id == profile.id,
                    BrowserInstance.state != InstanceState.STOPPED.value,
                )
            )
        ).one_or_none()

        existing_inst: BrowserInstance | None = None
        node: Node | None = None
        if peek_row is not None:
            peek_inst_id, peek_node_id = peek_row
            node = (
                await session.execute(
                    select(Node)
                    .where(Node.id == peek_node_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            existing_inst = (
                await session.execute(
                    select(BrowserInstance)
                    .where(
                        BrowserInstance.id == peek_inst_id,
                        BrowserInstance.state != InstanceState.STOPPED.value,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if existing_inst is not None and existing_inst.node_id != peek_node_id:
                node = (
                    await session.execute(
                        select(Node)
                        .where(Node.id == existing_inst.node_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()

        if existing_inst is not None:
            active_states = [s.value for s in ACTIVE_LEASE_STATES]
            existing_lease = (
                await session.execute(
                    select(Lease).where(
                        Lease.instance_id == existing_inst.id,
                        Lease.state.in_(active_states),
                    )
                )
            ).scalar_one_or_none()
            if existing_lease is not None:
                PROFILE_LOCK_CONFLICTS_TOTAL.inc()
                await session.rollback()
                return (
                    "retryable_full",
                    None,
                    False,
                    ErrorCode.PROFILE_IN_USE.value,
                    {"reason": "profile_in_use"},
                )

            if (
                reuse
                and existing_inst.state == InstanceState.READY.value
                and _node_eligible(node, required_tags)
            ):
                acq_row: AcquisitionRequest | None = None
                if acquisition_request_id is not None:
                    acq_row = (
                        await session.execute(
                            select(AcquisitionRequest)
                            .where(AcquisitionRequest.id == acquisition_request_id)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                    ).scalar_one_or_none()
                    if acq_row is None or acq_row.state != AcquisitionState.WAITING.value:
                        await session.rollback()
                        return "fatal", None, False, ErrorCode.INTERNAL.value, {"reason": "cancelled"}
                try:
                    await _check_quotas(
                        session,
                        principal_id=principal_id,
                        project_id=project_id,
                        lock=True,
                    )
                    # Acquire principal/credential locks FIRST, then read live clock under lock
                    grant_now = await _verify_grant_auth(
                        session,
                        principal_id=principal_id,
                        profile_id=profile.id,
                        key_id=key_id,
                        session_id=session_id,
                        now_fn=_now,
                        lock=True,
                    )
                    if acq_row is not None and _aware(acq_row.deadline_at) <= grant_now:
                        acq_row.state = AcquisitionState.EXPIRED.value
                        acq_row.error_code = ErrorCode.RESOURCE_EXHAUSTED.value
                        acq_row.error_details = {"reason": "wait_timeout_expired"}
                        acq_row.updated_at = grant_now
                        await session.commit()
                        return "fatal", None, False, ErrorCode.RESOURCE_EXHAUSTED.value, {"reason": "expired"}
                except AppError as q_exc:
                    await session.rollback()
                    return (
                        "fatal",
                        None,
                        False,
                        q_exc.code.value,
                        q_exc.details or {"reason": q_exc.message},
                    )
                lease = await grant_lease_for_instance(
                    session,
                    instance=existing_inst,
                    profile=profile,
                    principal_id=principal_id,
                    ttl_seconds=settings.lease.ttl_seconds,
                    request_id=request_id,
                    source_ip=source_ip,
                    now=grant_now,
                )
                if acquisition_request_id is not None and acq_row is not None:
                    created_aw = _aware(acq_row.created_at)
                    ACQUISITION_WAIT_SECONDS.observe(max(0.0, (grant_now - created_aw).total_seconds()))
                    acq_row.state = AcquisitionState.FULFILLED.value
                    acq_row.lease_id = lease.id
                    acq_row.updated_at = grant_now
                if commit_final:
                    await session.commit()
                else:
                    await session.flush()
                return "granted", lease, True, "", {}

            if not reuse and existing_inst.state == InstanceState.READY.value:
                # Stop idle instance first when caller specifically wants reuse=false
                existing_inst.state = InstanceState.STOPPING.value
                existing_inst.updated_at = cur_now
                await session.commit()
                stop_ok = False
                stop_err_code = ErrorCode.NODE_OFFLINE
                try:
                    stop_res = await hub_client.send_command(
                        existing_inst.node_id,
                        command_type=MessageType.STOP_BROWSER,
                        payload=StopBrowserPayload(
                            instance_id=existing_inst.id,
                            generation=existing_inst.generation,
                            reason="reuse_false_recreate",
                            delete_profile_dir=False,
                        ),
                        request_id=f"stop-recreate-{existing_inst.id}",
                        deadline_seconds=15.0,
                    )
                    stop_ok = stop_res.ok
                    if not stop_ok and stop_res.error_code is not None:
                        stop_err_code = stop_res.error_code
                except AppError as exc:
                    stop_err_code = exc.code
                    stop_ok = False
                db_old = await session.get(BrowserInstance, existing_inst.id)
                if not stop_ok:
                    if db_old is not None and db_old.state != InstanceState.STOPPED.value:
                        db_old.cleanup_pending = True
                        db_old.updated_at = datetime.now(UTC)
                        await session.commit()
                    return (
                        "fatal",
                        None,
                        False,
                        stop_err_code.value,
                        {"reason": "home_node_offline", "home_node_id": existing_inst.node_id},
                    )
                if db_old is not None:
                    db_old.state = InstanceState.STOPPED.value
                    db_old.stopped_at = datetime.now(UTC)
                    db_old.cleanup_pending = False
                    db_old.updated_at = db_old.stopped_at
                    await session.commit()
                profile_lock_held = False
            else:
                # CREATING, STARTING, UNHEALTHY, STOPPING -> profile currently busy
                await session.rollback()
                return (
                    "retryable_full",
                    None,
                    False,
                    ErrorCode.PROFILE_IN_USE.value,
                    {"reason": "profile_in_use"},
                )

    # Create new instance path (handle node failover if node rejects)
    rejected_node_ids: set[str] = set()
    queued_behind_node_waiting = False
    for _attempt in range(5):
        if profile_id is not None and not profile_lock_held:
            # Reload & re-lock BrowserProfile in a fresh transaction after any rollback/commit
            profile = (
                await session.execute(
                    select(BrowserProfile)
                    .where(BrowserProfile.id == profile_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if profile is None or profile.status in {
                ProfileStatus.DELETED.value,
                ProfileStatus.DELETING.value,
            }:
                return "fatal", None, False, ErrorCode.PROFILE_NOT_FOUND.value, {"reason": "not_found"}
            profile_lock_held = True
            if acquisition_request_id is None and await _has_waiting_request_for_profile(
                session, profile_id=profile.id, now=_now()
            ):
                return (
                    "retryable_full",
                    None,
                    False,
                    ErrorCode.PROFILE_IN_USE.value,
                    {"reason": "profile_in_use", "queued_behind_waiting": True},
                )
            active_res = (
                await session.execute(
                    select(CapacityReservation).where(
                        CapacityReservation.profile_id == profile.id,
                        CapacityReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
                    )
                )
            ).scalar_one_or_none()
            if active_res is not None:
                return (
                    "retryable_full",
                    None,
                    False,
                    ErrorCode.PROFILE_IN_USE.value,
                    {"reason": "profile_in_use"},
                )
            concurrent_inst = (
                await session.execute(
                    select(BrowserInstance.id)
                    .where(
                        BrowserInstance.profile_id == profile.id,
                        BrowserInstance.state != InstanceState.STOPPED.value,
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if concurrent_inst is not None:
                return (
                    "retryable_full",
                    None,
                    False,
                    ErrorCode.PROFILE_IN_USE.value,
                    {"reason": "profile_in_use"},
                )
        elif profile_id is None:
            profile = None

        profile_home_node_id = profile.home_node_id if profile is not None else None
        scored, reason, evaluated_count = await _evaluate_candidate_nodes(
            session,
            home_node_id=profile_home_node_id,
            required_tags=required_tags,
            rejected_node_ids=rejected_node_ids,
            now=cur_now,
        )
        if not scored:
            if queued_behind_node_waiting:
                return (
                    "retryable_full",
                    None,
                    False,
                    ErrorCode.RESOURCE_EXHAUSTED.value,
                    {
                        "reason": "all_nodes_full",
                        "evaluated_nodes": evaluated_count,
                        "queued_behind_waiting": True,
                    },
                )
            if reason == "home_node_offline":
                return (
                    "retryable_full",
                    None,
                    False,
                    ErrorCode.NODE_OFFLINE.value,
                    {
                        "reason": "home_node_offline",
                        "home_node_id": profile_home_node_id,
                        "evaluated_nodes": evaluated_count,
                    },
                )
            if reason == "no_matching_tags":
                return (
                    "fatal",
                    None,
                    False,
                    ErrorCode.RESOURCE_EXHAUSTED.value,
                    {
                        "reason": "no_matching_tags",
                        "evaluated_nodes": evaluated_count,
                        "retryable": False,
                    },
                )
            return (
                "retryable_full",
                None,
                False,
                ErrorCode.RESOURCE_EXHAUSTED.value,
                {"reason": reason, "evaluated_nodes": evaluated_count},
            )

        nodes_with_slot = [(n, free) for n, free in scored if free > 0]
        if not nodes_with_slot:
            # Try LRU eviction across eligible online non-draining nodes
            evicted_node = await _try_evict_lru_instance(
                session,
                candidate_node_ids=[n.id for n, _free in scored],
                min_idle_seconds=settings.scheduler.min_idle_before_evict_seconds,
                hub_client=hub_client,
                now=cur_now,
            )
            if evicted_node is None:
                return (
                    "retryable_full",
                    None,
                    False,
                    ErrorCode.RESOURCE_EXHAUSTED.value,
                    {"reason": "all_nodes_full", "evaluated_nodes": evaluated_count},
                )
            profile_lock_held = False
            continue

        target_node = nodes_with_slot[0][0]
        # Lock candidate Node row FOR UPDATE (with populate_existing) and re-verify eligibility + capacity
        locked_node = (
            await session.execute(
                select(Node)
                .where(Node.id == target_node.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        if not _node_eligible(locked_node, required_tags):
            rejected_id = locked_node.id
            await session.rollback()
            profile_lock_held = False
            rejected_node_ids.add(rejected_id)
            continue
        eff_cap = compute_effective_capacity(
            locked_node.reported_max_instances, locked_node.policy_max_instances
        )
        occ, res_cnt = await _count_node_load(session, locked_node.id, cur_now)
        free_slots = eff_cap - occ - res_cnt
        if free_slots <= 0:
            await session.rollback()
            profile_lock_held = False
            continue
        if acquisition_request_id is None:
            competing_waiting = await _count_competing_waiting_for_node(
                session, node=locked_node, now=_now()
            )
            if free_slots <= competing_waiting:
                rejected_id = locked_node.id
                await session.rollback()
                profile_lock_held = False
                rejected_node_ids.add(rejected_id)
                queued_behind_node_waiting = True
                continue

        # Create ephemeral profile inside reservation if none supplied
        if profile is None:
            profile = await create_ephemeral_profile(
                session,
                owner_id=principal_id,
                project_id=project_id,
                now=cur_now,
            )

        locked_node_id = locked_node.id
        profile_id_val = profile.id
        profile_mode_val = profile.mode
        pre_instance_id = str(uuid.uuid4())
        create_deadline = float(settings.scheduler.create_command_deadline_seconds)
        reservation = CapacityReservation(
            id=str(uuid.uuid4()),
            node_id=locked_node_id,
            profile_id=profile_id_val,
            request_id=request_id,
            instance_id=pre_instance_id,
            status="ACTIVE",
            expires_at=cur_now + timedelta(seconds=create_deadline + 10.0),
        )
        reservation_id = reservation.id
        session.add(reservation)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            profile_lock_held = False
            return (
                "retryable_full",
                None,
                False,
                ErrorCode.PROFILE_IN_USE.value,
                {"reason": "profile_in_use"},
            )
        profile_lock_held = False

        entry: dict[str, Any] = {
            "reservation_id": reservation_id,
            "instance_id": pre_instance_id,
            "node_id": locked_node_id,
            "profile_id": profile_id_val,
            "profile_mode": profile_mode_val,
            "generation": 1,
            "next_lease_epoch": 1,
            "fenced_epoch": 0,
            "completed": False,
        }
        if created_tracker is not None:
            created_tracker.append(entry)

        # Issue CREATE_BROWSER to chosen node outside DB lock
        create_t0 = time.monotonic()
        cmd_ok = False
        cmd_gen = 1
        cmd_err_code: ErrorCode | None = None
        cmd_err_msg = ""
        try:
            cmd_res = await hub_client.send_command(
                locked_node_id,
                command_type=MessageType.CREATE_BROWSER,
                payload=CreateBrowserPayload(
                    instance_id=pre_instance_id,
                    profile_id=profile_id_val,
                    profile_mode=ProfileMode(profile_mode_val),
                    lease_epoch=1,
                ),
                request_id=f"create-{pre_instance_id}",
                deadline_seconds=create_deadline,
            )
            cmd_ok = cmd_res.ok
            cmd_gen = int(cmd_res.data.get("generation", 1))
            cmd_err_code = cmd_res.error_code
            cmd_err_msg = cmd_res.error_message or ""
        except AppError as exc:
            if exc.code == ErrorCode.DEADLINE_EXCEEDED:
                # 10.3 On CREATE timeout, reconcile via GET_BROWSER before deciding cleanup/promote
                try:
                    rec_res = await hub_client.send_command(
                        locked_node_id,
                        command_type=MessageType.GET_BROWSER,
                        payload=GetBrowserPayload(instance_id=pre_instance_id, include_targets=False),
                        request_id=f"reconcile-create-{pre_instance_id}",
                        deadline_seconds=8.0,
                    )
                    if rec_res.ok and rec_res.data.get("state") == InstanceState.READY.value:
                        cmd_ok = True
                        cmd_gen = int(rec_res.data.get("generation", 1))
                except AppError:
                    pass
            cmd_err_code = exc.code
            cmd_err_msg = exc.message
        except BaseException:
            await session.rollback()
            entry["completed"] = True
            await reconcile_uncertain_create(
                session,
                hub_client=hub_client,
                reservation_id=reservation_id,
                instance_id=pre_instance_id,
                node_id=locked_node_id,
                profile_id=profile_id_val,
                profile_mode=profile_mode_val,
                reason="create_cancelled_reconcile",
            )
            raise

        # Release reservation on confirmed pre-launch failure, reconcile uncertain errors, or promote
        INSTANCE_CREATE_SECONDS.observe(max(0.0, time.monotonic() - create_t0))
        INSTANCE_CREATE_TOTAL.labels(outcome="ok" if cmd_ok else "failed").inc()
        db_res = await session.get(CapacityReservation, reservation_id)
        db_profile = await session.get(BrowserProfile, profile_id_val)
        if not cmd_ok or db_profile is None:
            entry["completed"] = True
            pre_launch_errors = {
                ErrorCode.NODE_CAPACITY_REACHED,
                ErrorCode.RESOURCE_EXHAUSTED,
                ErrorCode.PROFILE_IN_USE,
                ErrorCode.FORBIDDEN,
                ErrorCode.VALIDATION_FAILED,
            }
            if cmd_err_code in pre_launch_errors and db_profile is not None:
                if db_res is not None:
                    db_res.status = "RELEASED"
                if profile_id is None:
                    db_profile.status = ProfileStatus.DELETED.value
                await session.commit()
            else:
                await reconcile_uncertain_create(
                    session,
                    hub_client=hub_client,
                    reservation_id=reservation_id,
                    instance_id=pre_instance_id,
                    node_id=locked_node_id,
                    profile_id=profile_id_val,
                    profile_mode=profile_mode_val,
                    reason="create_failed_reconcile",
                )

            # 10.2 Failover to another node on capacity/pressure rejection if NOT pinned to home_node
            if cmd_err_code in {ErrorCode.NODE_CAPACITY_REACHED, ErrorCode.RESOURCE_EXHAUSTED}:
                rejected_node_ids.add(locked_node_id)
                if profile_home_node_id is None and profile_id is not None:
                    profile_lock_held = False
                    continue
                if profile_id is None:
                    profile = None
                    continue
                return (
                    "retryable_full",
                    None,
                    False,
                    ErrorCode.RESOURCE_EXHAUSTED.value,
                    {"reason": "node_resource_pressure", "evaluated_nodes": evaluated_count},
                )
            return (
                "fatal",
                None,
                False,
                (cmd_err_code or ErrorCode.INTERNAL).value,
                {"reason": cmd_err_msg or "create_browser_failed"},
            )

        # Atomically claim reservation before finalizing instance/lease so expiry reconciler cannot race
        locked_res = (
            await session.execute(
                select(CapacityReservation)
                .where(CapacityReservation.id == reservation_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if locked_res is None or locked_res.status != "ACTIVE":
            await session.rollback()
            entry["completed"] = True
            return (
                "retryable_full",
                None,
                False,
                ErrorCode.CHROME_START_TIMEOUT.value,
                {"reason": "reservation_reclaimed"},
            )

        entry["generation"] = cmd_gen
        # Canonical lock order: Reservation -> Node -> AcquisitionRequest -> Quotas -> Principal/Creds
        cancelled_or_expired = False
        expired_midflight = False
        quota_err: AppError | None = None
        acq_row: AcquisitionRequest | None = None
        node_ineligible_midflight = False

        fresh_node = (
            await session.execute(
                select(Node)
                .where(Node.id == locked_node_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if fresh_node is None or not _node_eligible(fresh_node, required_tags):
            node_ineligible_midflight = True

        if acquisition_request_id is not None:
            acq_row = (
                await session.execute(
                    select(AcquisitionRequest)
                    .where(AcquisitionRequest.id == acquisition_request_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if acq_row is None or acq_row.state != AcquisitionState.WAITING.value:
                cancelled_or_expired = True

        grant_now = _now()
        if not cancelled_or_expired and not node_ineligible_midflight:
            try:
                await _check_quotas(
                    session,
                    principal_id=principal_id,
                    project_id=project_id,
                    lock=True,
                )
                # Acquire principal/credential locks FIRST, then read live clock under lock
                grant_now = await _verify_grant_auth(
                    session,
                    principal_id=principal_id,
                    profile_id=profile_id,
                    key_id=key_id,
                    session_id=session_id,
                    now_fn=_now,
                    lock=True,
                )
                if acq_row is not None and _aware(acq_row.deadline_at) <= grant_now:
                    cancelled_or_expired = True
                    expired_midflight = True
            except AppError as q_exc:
                grant_now = _now()
                quota_err = q_exc

        inst = BrowserInstance(
            id=pre_instance_id,
            node_id=locked_node_id,
            profile_id=db_profile.id,
            generation=cmd_gen,
            state=InstanceState.READY.value,
            next_lease_epoch=1,
            last_used_at=grant_now,
        )
        session.add(inst)
        if db_profile.mode == ProfileMode.PERSISTENT.value and db_profile.home_node_id is None:
            db_profile.home_node_id = locked_node_id
            db_profile.updated_at = grant_now
        if db_res is not None:
            db_res.status = "CONSUMED"
            db_res.instance_id = inst.id
        await session.flush()

        if cancelled_or_expired or quota_err is not None or node_ineligible_midflight:
            # Do NOT grant orphan/over-quota/unauthorized/draining lease; clean up ephemeral or leave READY.
            # Commit pending cleanup state FIRST so Node FOR UPDATE lock is released BEFORE awaiting
            # STOP_BROWSER (otherwise Hub's COMMAND_RESULT epoch check blocks on our Node lock).
            is_ephemeral = db_profile.mode == ProfileMode.EPHEMERAL.value
            cleanup_inst_id = inst.id
            cleanup_inst_gen = inst.generation
            cleanup_prof_id = db_profile.id
            if is_ephemeral:
                inst.state = InstanceState.STOPPING.value
                inst.cleanup_pending = True
                db_profile.status = ProfileStatus.DELETING.value
                db_profile.updated_at = grant_now
            if expired_midflight and acq_row is not None:
                acq_row.state = AcquisitionState.EXPIRED.value
                acq_row.error_code = ErrorCode.RESOURCE_EXHAUSTED.value
                acq_row.error_details = {"reason": "wait_timeout_expired"}
                acq_row.updated_at = grant_now
            entry["completed"] = True
            await notify_event(session, "instance_changed", cleanup_inst_id)
            await session.commit()

            if is_ephemeral:
                node_cleanup = await session.get(Node, locked_node_id, populate_existing=True)
                stop_ok, dir_deleted_ok = await dispatch_stop_and_delete_profile_dir(
                    hub_client.send_command,
                    node_id=locked_node_id,
                    node_protocol_version=(
                        node_cleanup.protocol_version if node_cleanup is not None else None
                    ),
                    instance_id=cleanup_inst_id,
                    profile_id=cleanup_prof_id,
                    generation=cleanup_inst_gen,
                    reason=(
                        "node_draining_during_create"
                        if node_ineligible_midflight
                        else "cancelled_during_create"
                    ),
                    request_id=f"cancel-stop-{cleanup_inst_id}",
                    deadline_seconds=10.0,
                )
                if stop_ok:
                    done_now = datetime.now(UTC)
                    done_inst = await session.get(
                        BrowserInstance, cleanup_inst_id, populate_existing=True
                    )
                    done_prof = await session.get(
                        BrowserProfile, cleanup_prof_id, populate_existing=True
                    )
                    if done_inst is not None:
                        done_inst.state = InstanceState.STOPPED.value
                        done_inst.stopped_at = done_now
                        done_inst.cleanup_pending = False
                        done_inst.updated_at = done_now
                    if done_prof is not None and dir_deleted_ok:
                        done_prof.status = ProfileStatus.DELETED.value
                        done_prof.deleted_at = done_now
                        done_prof.updated_at = done_now
                    await notify_event(session, "instance_changed", cleanup_inst_id)
                    await session.commit()

            if node_ineligible_midflight:
                return (
                    "retryable_full",
                    None,
                    False,
                    ErrorCode.RESOURCE_EXHAUSTED.value,
                    {"reason": "node_draining_during_create"},
                )
            if quota_err is not None:
                return (
                    "fatal",
                    None,
                    False,
                    quota_err.code.value,
                    quota_err.details or {"reason": quota_err.message},
                )
            return (
                "fatal",
                None,
                False,
                ErrorCode.RESOURCE_EXHAUSTED.value if expired_midflight else ErrorCode.INTERNAL.value,
                {"reason": "expired" if expired_midflight else "cancelled"},
            )

        lease = await grant_lease_for_instance(
            session,
            instance=inst,
            profile=db_profile,
            principal_id=principal_id,
            ttl_seconds=settings.lease.ttl_seconds,
            request_id=request_id,
            source_ip=source_ip,
            now=grant_now,
        )
        if acq_row is not None:
            created_aw = _aware(acq_row.created_at)
            ACQUISITION_WAIT_SECONDS.observe(max(0.0, (grant_now - created_aw).total_seconds()))
            acq_row.state = AcquisitionState.FULFILLED.value
            acq_row.lease_id = lease.id
            acq_row.updated_at = grant_now
        if commit_final:
            entry["completed"] = True
            await session.commit()
        else:
            await session.flush()
        return "granted", lease, False, "", {}

    return (
        "retryable_full",
        None,
        False,
        ErrorCode.RESOURCE_EXHAUSTED.value,
        {"reason": "all_nodes_full", "evaluated_nodes": 0},
    )


async def acquire_browser_lease(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    profile_id: str | None,
    reuse: bool,
    wait_timeout_seconds: int,
    node_tags: list[str],
    browser: str,
    settings: ControlSettings,
    hub_client: HubClient,
    request_id: str,
    source_ip: str | None = None,
    now: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
    commit_final: bool = True,
    created_tracker: list[dict[str, Any]] | None = None,
) -> AcquireOutcome:
    """Main entry for POST /api/v1/leases/acquire (sync, reuse, or async queue)."""
    start_t = asyncio.get_running_loop().time()
    try:
        if browser != "chrome":
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"Unsupported browser {browser!r}; V1 supports 'chrome'",
            )
        if wait_timeout_seconds < 0 or wait_timeout_seconds > settings.scheduler.max_queue_wait_seconds:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"wait_timeout_seconds must be between 0 and {settings.scheduler.max_queue_wait_seconds}",
            )

        # Capture scalar auth identifiers upfront so any session.rollback() inside
        # _attempt_allocate_once() never triggers MissingGreenlet on expired ORM objects.
        principal_id = ctx.principal.id
        key_id = ctx.key_id
        session_id = ctx.session_id

        project_id: str | None = None
        if profile_id is not None:
            prof = await authorize_profile(session, ctx, profile_id, require_manage=False)
            if prof.mode == ProfileMode.EPHEMERAL.value:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "Ephemeral profiles cannot be explicitly acquired",
                )
            project_id = prof.project_id

        await _check_quotas(session, principal_id=principal_id, project_id=project_id)

        cur_now = now or datetime.now(UTC)
        status, lease, reused, fail_code, fail_details = await _attempt_allocate_once(
            session,
            principal_id=principal_id,
            profile_id=profile_id,
            project_id=project_id,
            reuse=reuse,
            required_tags=node_tags,
            settings=settings,
            hub_client=hub_client,
            request_id=request_id,
            source_ip=source_ip,
            key_id=key_id,
            session_id=session_id,
            now=now,
            now_fn=now_fn,
            commit_final=commit_final,
            created_tracker=created_tracker,
        )
        if status == "granted" and lease is not None:
            return AcquireOutcome(
                status_code=200 if reused else 201,
                lease=lease,
                reused=reused,
            )

        sync_window = min(float(wait_timeout_seconds), float(settings.scheduler.sync_wait_seconds))
        queued_behind = bool(fail_details.pop("queued_behind_waiting", False))
        if (
            status == "retryable_full"
            and sync_window > 0
            and not (queued_behind and settings.scheduler.queue_when_full)
        ):
            sync_deadline = asyncio.get_running_loop().time() + sync_window
            while asyncio.get_running_loop().time() < sync_deadline:
                # End any active DB transaction before sleeping so concurrent release_lease can proceed
                await session.rollback()
                await asyncio.sleep(min(0.25, sync_deadline - asyncio.get_running_loop().time()))
                status, lease, reused, fail_code, fail_details = await _attempt_allocate_once(
                    session,
                    principal_id=principal_id,
                    profile_id=profile_id,
                    project_id=project_id,
                    reuse=reuse,
                    required_tags=node_tags,
                    settings=settings,
                    hub_client=hub_client,
                    request_id=request_id,
                    source_ip=source_ip,
                    key_id=key_id,
                    session_id=session_id,
                    now=now,
                    now_fn=now_fn,
                    commit_final=commit_final,
                    created_tracker=created_tracker,
                )
                queued_behind = bool(fail_details.pop("queued_behind_waiting", False))
                if status == "granted" and lease is not None:
                    return AcquireOutcome(
                        status_code=200 if reused else 201,
                        lease=lease,
                        reused=reused,
                    )
                if status == "fatal" or (queued_behind and settings.scheduler.queue_when_full):
                    break

        if status == "fatal" or wait_timeout_seconds == 0 or not settings.scheduler.queue_when_full:
            err_enum = (
                ErrorCode(fail_code)
                if fail_code in ErrorCode.__members__
                else ErrorCode.RESOURCE_EXHAUSTED
            )
            headers = {"Retry-After": "2"} if err_enum == ErrorCode.RESOURCE_EXHAUSTED else None
            explicit_retry = (
                fail_details["retryable"] if isinstance(fail_details.get("retryable"), bool) else None
            )
            raise AppError(
                err_enum,
                f"Acquire failed: {fail_details.get('reason', err_enum.value)}",
                retryable=explicit_retry,
                details=fail_details,
                headers=headers,
            )

        # Queue asynchronous acquisition request (202 Accepted)
        acq = AcquisitionRequest(
            id=str(uuid.uuid4()),
            principal_id=principal_id,
            profile_id=profile_id,
            request_json={
                "profile_id": profile_id,
                "project_id": project_id,
                "reuse": reuse,
                "node_tags": node_tags,
                "browser": browser,
                "request_id": request_id,
                "key_id": key_id,
                "session_id": session_id,
            },
            state=AcquisitionState.WAITING.value,
            deadline_at=cur_now + timedelta(seconds=wait_timeout_seconds),
        )
        session.add(acq)
        if commit_final:
            await session.commit()
        else:
            await session.flush()
        return AcquireOutcome(status_code=202, acquisition_request=acq)
    finally:
        LEASE_ACQUIRE_LATENCY.observe(max(0.0, asyncio.get_running_loop().time() - start_t))


async def dispatch_waiting_acquisitions(
    session: AsyncSession,
    *,
    settings: ControlSettings,
    hub_client: HubClient,
    now: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, int]:
    """Process WAITING AcquisitionRequests in strict FIFO order and expire overdue ones."""
    _now: Callable[[], datetime] = (
        (lambda: now) if now is not None else (now_fn or (lambda: datetime.now(UTC)))
    )
    cur_now = _now()
    stats = {"expired": 0, "fulfilled": 0, "failed": 0}

    # 1) Mark expired WAITING requests
    exp_res = await session.execute(
        update(AcquisitionRequest)
        .where(
            AcquisitionRequest.state == AcquisitionState.WAITING.value,
            AcquisitionRequest.deadline_at <= cur_now,
        )
        .values(
            state=AcquisitionState.EXPIRED.value,
            error_code=ErrorCode.RESOURCE_EXHAUSTED.value,
            error_details={"reason": "wait_timeout_expired"},
            updated_at=cur_now,
        )
    )
    stats["expired"] = int(exp_res.rowcount or 0)
    await session.commit()

    # 2) FIFO dispatch remaining WAITING requests (fetch scalar IDs so rollbacks never expire them)
    waiting_ids = list(
        (
            await session.execute(
                select(AcquisitionRequest.id)
                .where(AcquisitionRequest.state == AcquisitionState.WAITING.value)
                .order_by(AcquisitionRequest.created_at.asc())
            )
        )
        .scalars()
        .all()
    )

    for req_id in waiting_ids:
        # Refresh to confirm not concurrently cancelled, using live clock per request
        loop_now = _now()
        req_row = await session.get(AcquisitionRequest, req_id, populate_existing=True)
        if req_row is None or req_row.state != AcquisitionState.WAITING.value:
            continue
        if _aware(req_row.deadline_at) <= loop_now:
            req_row.state = AcquisitionState.EXPIRED.value
            req_row.error_code = ErrorCode.RESOURCE_EXHAUSTED.value
            req_row.error_details = {"reason": "wait_timeout_expired"}
            req_row.updated_at = loop_now
            stats["expired"] += 1
            await session.commit()
            continue

        req_principal_id = req_row.principal_id
        req_profile_id = req_row.profile_id
        req_data = dict(req_row.request_json or {})
        req_project_id = req_data.get("project_id")
        key_id_val = req_data.get("key_id") if isinstance(req_data.get("key_id"), str) else None
        session_id_val = (
            req_data.get("session_id") if isinstance(req_data.get("session_id"), str) else None
        )

        # Pre-check principal status, originating credential, and profile ACL WITHOUT holding
        # FOR UPDATE locks so queued dispatch never inverts lock order against sync scheduling.
        try:
            await _verify_grant_auth(
                session,
                principal_id=req_principal_id,
                profile_id=req_profile_id,
                key_id=key_id_val,
                session_id=session_id_val,
                check_now=loop_now,
                lock=False,
            )
            await _check_quotas(
                session,
                principal_id=req_principal_id,
                project_id=req_project_id,
            )
        except AppError as auth_or_q_exc:
            req_row.state = AcquisitionState.FAILED.value
            req_row.error_code = auth_or_q_exc.code.value
            req_row.error_details = auth_or_q_exc.details or {"reason": auth_or_q_exc.message}
            req_row.updated_at = loop_now
            stats["failed"] += 1
            await session.commit()
            continue

        status, lease, _reused, fail_code, fail_details = await _attempt_allocate_once(
            session,
            principal_id=req_principal_id,
            profile_id=req_profile_id,
            project_id=req_project_id,
            reuse=bool(req_data.get("reuse", True)),
            required_tags=list(req_data.get("node_tags") or []),
            settings=settings,
            hub_client=hub_client,
            request_id=str(req_data.get("request_id") or req_id),
            acquisition_request_id=req_id,
            key_id=key_id_val,
            session_id=session_id_val,
            now=now,
            now_fn=(None if now is not None else _now),
        )
        refreshed = await session.get(AcquisitionRequest, req_id, populate_existing=True)
        if refreshed is None or refreshed.state == AcquisitionState.CANCELLED.value:
            continue
        if refreshed.state == AcquisitionState.FULFILLED.value:
            stats["fulfilled"] += 1
        elif refreshed.state == AcquisitionState.EXPIRED.value:
            stats["expired"] += 1
        elif status == "fatal":
            refreshed.state = AcquisitionState.FAILED.value
            refreshed.error_code = fail_code
            refreshed.error_details = fail_details
            refreshed.updated_at = _now()
            stats["failed"] += 1
            await session.commit()
    return stats


async def reap_idle_instances(
    session: AsyncSession,
    *,
    idle_ttl_seconds: int,
    hub_client: HubClient,
    now: datetime | None = None,
) -> int:
    """Stop READY persistent instances idle longer than idle_ttl_seconds and audit instance.idle_stop."""
    cur_now = now or datetime.now(UTC)
    cutoff = cur_now - timedelta(seconds=idle_ttl_seconds)
    active_states = [s.value for s in ACTIVE_LEASE_STATES]
    has_active_lease = (
        select(Lease.id)
        .where(Lease.instance_id == BrowserInstance.id, Lease.state.in_(active_states))
        .exists()
    )
    idle_ids = list(
        (
            await session.execute(
                select(BrowserInstance.id).where(
                    and_(
                        BrowserInstance.state == InstanceState.READY.value,
                        BrowserInstance.last_used_at <= cutoff,
                        not_(has_active_lease),
                    )
                )
            )
        )
        .scalars()
        .all()
    )

    stopped_count = 0
    for iid in idle_ids:
        inst = (
            await session.execute(
                select(BrowserInstance)
                .where(BrowserInstance.id == iid)
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if inst is None or inst.state != InstanceState.READY.value or _aware(inst.last_used_at) > cutoff:
            await session.rollback()
            continue
        lease_exists = (
            await session.execute(
                select(Lease.id).where(
                    Lease.instance_id == inst.id,
                    Lease.state.in_(active_states),
                )
            )
        ).scalar_one_or_none()
        if lease_exists is not None:
            await session.rollback()
            continue
        inst.state = InstanceState.STOPPING.value
        inst.updated_at = cur_now
        await session.commit()
        ok = False
        node = await session.get(Node, inst.node_id)
        if node is not None and node.status != NodeState.OFFLINE.value:
            try:
                res = await hub_client.send_command(
                    inst.node_id,
                    command_type=MessageType.STOP_BROWSER,
                    payload=StopBrowserPayload(
                        instance_id=inst.id,
                        generation=inst.generation,
                        reason="idle_timeout",
                        delete_profile_dir=False,
                    ),
                    request_id=f"idle-stop-{inst.id}",
                    deadline_seconds=15.0,
                )
                ok = res.ok
            except AppError:
                ok = False
        db_inst = await session.get(BrowserInstance, inst.id)
        if db_inst is None:
            continue
        if ok:
            db_inst.state = InstanceState.STOPPED.value
            db_inst.stopped_at = cur_now
            db_inst.cleanup_pending = False
            db_inst.updated_at = cur_now
            prof = await session.get(BrowserProfile, db_inst.profile_id)
            await notify_event(session, "instance_changed", db_inst.id)
            await record_audit_event(
                session,
                actor_type="system",
                actor_id="idle_reaper",
                action="instance.idle_stop",
                resource_type="browser_instance",
                resource_id=db_inst.id,
                project_id=prof.project_id if prof else None,
                result="success",
                reason="idle_ttl_expired",
                request_id="idle-reaper",
                metadata={"profile_id": db_inst.profile_id, "node_id": db_inst.node_id},
                occurred_at=cur_now,
            )
            await session.commit()
            stopped_count += 1
        else:
            db_inst.cleanup_pending = True
            db_inst.updated_at = cur_now
            await session.commit()
    return stopped_count


async def authorize_acquisition_request(
    session: AsyncSession,
    ctx: AuthContext,
    acq_id: str,
    *,
    allow_admin: bool = True,
) -> AcquisitionRequest:
    acq = await session.get(AcquisitionRequest, acq_id)
    if acq is None:
        raise AppError(ErrorCode.NOT_FOUND, "Acquisition request not found")
    if acq.principal_id == ctx.principal.id:
        return acq
    if allow_admin and "admin:leases" in ctx.effective_scopes:
        if ctx.role == PrincipalRole.PLATFORM_ADMIN:
            return acq
        if ctx.role == PrincipalRole.PROJECT_ADMIN and acq.profile_id:
            profile = await session.get(BrowserProfile, acq.profile_id)
            if profile and await is_project_admin_for(session, ctx, profile.project_id):
                return acq
    raise AppError(ErrorCode.NOT_FOUND, "Acquisition request not found")
