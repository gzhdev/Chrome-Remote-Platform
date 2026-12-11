"""Node enrollment, credential lifecycle, policy/tags, heartbeat, and snapshot reconciliation."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from rbp_protocol import (
    OCCUPIED_INSTANCE_STATES,
    ErrorCode,
    HeartbeatPayload,
    InstanceState,
    LeaseState,
    NodeHelloPayload,
    NodeSnapshotPayload,
    NodeState,
    ProfileMode,
    SnapshotAckPayload,
    protocol_supports_stop_profile_id,
)
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.audit.service import record_audit_event
from rbp_control.auth.keys import generate_node_credential, generate_opaque_token, hash_secret
from rbp_control.db.models import (
    BrowserInstance,
    BrowserProfile,
    Lease,
    Node,
    NodeCredential,
    NodeEnrollToken,
)
from rbp_control.errors import AppError
from rbp_control.events import notify_event
from rbp_control.metrics import NODE_CONTROL_RECONNECTS_TOTAL, update_node_heartbeat_gauges
from rbp_control.nodes.validation import compute_effective_capacity, validate_tags


def _ensure_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _node_soft_limits_exceeded(
    node: Node,
    *,
    cpu_percent: float,
    memory_available_mb: int,
) -> bool:
    return (
        cpu_percent >= node.cpu_soft_limit_percent
        or memory_available_mb < node.min_free_memory_mb
    )


async def create_enroll_token(
    session: AsyncSession,
    *,
    created_by: str,
    pepper: str,
    display_name: str | None = None,
    tags: list[str] | None = None,
    ttl_hours: int = 24,
    now: datetime | None = None,
) -> tuple[NodeEnrollToken, str]:
    """Create a one-time, expiring node enrollment token (plaintext returned once)."""
    cleaned_tags = validate_tags(tags or [])
    cur_now = now or datetime.now(UTC)
    raw_token, token_hash = generate_opaque_token(pepper)
    rec = NodeEnrollToken(
        id=str(uuid.uuid4()),
        token_hash=token_hash,
        display_name=display_name,
        tags=cleaned_tags,
        expires_at=cur_now + timedelta(hours=ttl_hours),
        created_by=created_by,
    )
    session.add(rec)
    await session.flush()
    return rec, raw_token


async def enroll_node(
    session: AsyncSession,
    *,
    enroll_token: str,
    pepper: str,
    credential_ttl_days: int,
    requested_name: str | None = None,
    request_id: str = "enroll",
    source_ip: str | None = None,
    now: datetime | None = None,
) -> tuple[Node, NodeCredential, str]:
    """Atomically consume a one-time enroll token and issue central node_id + rbpn_ credential."""
    cur_now = now or datetime.now(UTC)
    token_hash = hash_secret(pepper, enroll_token)
    stmt = (
        select(NodeEnrollToken)
        .where(NodeEnrollToken.token_hash == token_hash)
        .with_for_update()
    )
    tok = (await session.execute(stmt)).scalar_one_or_none()

    if tok is None or tok.consumed_at is not None:
        await record_audit_event(
            session,
            actor_type="node",
            actor_id="unauthenticated",
            action="node.enroll",
            resource_type="node_enroll_token",
            resource_id=tok.id if tok else "unknown",
            result="denied",
            reason="invalid_or_consumed_enroll_token",
            request_id=request_id,
            source_ip=source_ip,
        )
        await session.commit()
        raise AppError(ErrorCode.UNAUTHENTICATED, "Invalid or already consumed enrollment token")

    if _ensure_aware(tok.expires_at) <= cur_now:
        await record_audit_event(
            session,
            actor_type="node",
            actor_id="unauthenticated",
            action="node.enroll",
            resource_type="node_enroll_token",
            resource_id=tok.id,
            result="denied",
            reason="enroll_token_expired",
            request_id=request_id,
            source_ip=source_ip,
        )
        await session.commit()
        raise AppError(ErrorCode.UNAUTHENTICATED, "Enrollment token expired")

    node_id = f"node-{uuid.uuid4().hex[:12]}"
    node_name = tok.display_name or requested_name or node_id
    node = Node(
        id=node_id,
        name=node_name,
        status=NodeState.PENDING.value,
        tags=list(tok.tags),
        connection_epoch=0,
    )
    session.add(node)
    await session.flush()

    plaintext_cred, cred_hash = generate_node_credential(node_id, pepper)
    cred = NodeCredential(
        id=str(uuid.uuid4()),
        node_id=node_id,
        secret_hash=cred_hash,
        issued_at=cur_now,
        expires_at=cur_now + timedelta(days=credential_ttl_days),
    )
    session.add(cred)

    tok.consumed_at = cur_now
    tok.consumed_node_id = node_id
    await session.flush()

    await record_audit_event(
        session,
        actor_type="node",
        actor_id=node_id,
        action="node.enroll",
        resource_type="node",
        resource_id=node_id,
        result="success",
        request_id=request_id,
        source_ip=source_ip,
        metadata={"token_id": tok.id, "tags": node.tags},
    )
    await notify_event(session, "node_changed", node_id)
    return node, cred, plaintext_cred


async def authenticate_node_credential(
    session: AsyncSession,
    *,
    token: str,
    pepper: str,
    now: datetime | None = None,
) -> tuple[Node | None, str | None]:
    """Verify node Bearer credential. Returns (Node, None) or (None, failure_reason)."""
    if not token.startswith("rbpn_"):
        return None, "invalid_token"
    cur_now = now or datetime.now(UTC)
    secret_hash = hash_secret(pepper, token)
    row = (
        await session.execute(
            select(NodeCredential, Node)
            .join(Node, NodeCredential.node_id == Node.id)
            .where(NodeCredential.secret_hash == secret_hash)
        )
    ).first()
    if row is None:
        return None, "invalid_token"
    cred, node = row
    if cred.revoked_at is not None:
        return None, "revoked"
    if cred.grace_until is not None:
        if _ensure_aware(cred.grace_until) < cur_now:
            return None, "expired"
    elif _ensure_aware(cred.expires_at) <= cur_now:
        return None, "expired"
    return node, None


async def _verify_active_node_credential_locked(
    session: AsyncSession,
    *,
    node_id: str,
    credential_hash: str,
    now: datetime,
) -> NodeCredential:
    """Re-verify a specific node credential under the Node FOR UPDATE lock."""
    cred = (
        await session.execute(
            select(NodeCredential)
            .where(
                NodeCredential.node_id == node_id,
                NodeCredential.secret_hash == credential_hash,
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if cred is None or cred.revoked_at is not None:
        raise AppError(ErrorCode.UNAUTHENTICATED, "node_credential_revoked")
    if cred.grace_until is not None:
        if _ensure_aware(cred.grace_until) < now:
            raise AppError(ErrorCode.UNAUTHENTICATED, "node_credential_expired")
    elif _ensure_aware(cred.expires_at) <= now:
        raise AppError(ErrorCode.UNAUTHENTICATED, "node_credential_expired")
    return cred


async def rotate_node_credential(
    session: AsyncSession,
    *,
    node_id: str,
    pepper: str,
    ttl_days: int,
    grace_seconds: int,
    request_id: str = "rotate",
    initiating_credential_hash: str | None = None,
    expected_connection_epoch: int | None = None,
    now: datetime | None = None,
) -> tuple[NodeCredential, str, datetime]:
    """Issue a new credential for node_id under the Node lock, mutually exclusive with revoke."""
    cur_now = now or datetime.now(UTC)
    node = (
        await session.execute(
            select(Node)
            .where(Node.id == node_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if node is None:
        raise AppError(ErrorCode.NOT_FOUND, "Node not found")

    if expected_connection_epoch is not None and node.connection_epoch != expected_connection_epoch:
        raise AppError(ErrorCode.STALE_EPOCH, "connection_epoch_superseded")

    if initiating_credential_hash is not None:
        await _verify_active_node_credential_locked(
            session,
            node_id=node_id,
            credential_hash=initiating_credential_hash,
            now=cur_now,
        )
    else:
        active_creds = (
            await session.execute(
                select(NodeCredential).where(
                    NodeCredential.node_id == node_id,
                    NodeCredential.revoked_at.is_(None),
                )
            )
        ).scalars().all()
        has_valid = any(
            (
                _ensure_aware(c.grace_until) >= cur_now
                if c.grace_until is not None
                else _ensure_aware(c.expires_at) > cur_now
            )
            for c in active_creds
        )
        if not has_valid:
            raise AppError(ErrorCode.UNAUTHENTICATED, "node_credential_revoked")

    grace_until = cur_now + timedelta(seconds=grace_seconds)

    await session.execute(
        update(NodeCredential)
        .where(
            NodeCredential.node_id == node_id,
            NodeCredential.revoked_at.is_(None),
            NodeCredential.grace_until.is_(None),
        )
        .values(grace_until=grace_until)
    )

    plaintext, cred_hash = generate_node_credential(node_id, pepper)
    new_cred = NodeCredential(
        id=str(uuid.uuid4()),
        node_id=node_id,
        secret_hash=cred_hash,
        issued_at=cur_now,
        expires_at=cur_now + timedelta(days=ttl_days),
    )
    session.add(new_cred)
    await session.flush()

    await record_audit_event(
        session,
        actor_type="node",
        actor_id=node_id,
        action="node.credential_rotate",
        resource_type="node",
        resource_id=node_id,
        result="success",
        request_id=request_id,
        metadata={"credential_id": new_cred.id, "grace_until": grace_until.isoformat()},
    )
    return new_cred, plaintext, grace_until


async def revoke_node_credentials(
    session: AsyncSession,
    *,
    node_id: str,
    actor_id: str,
    request_id: str,
    reason: str = "admin_revoked",
    source_ip: str | None = None,
    now: datetime | None = None,
) -> Node:
    """Revoke all credentials for node_id, advance connection_epoch, and transition node to OFFLINE."""
    node = (
        await session.execute(
            select(Node)
            .where(Node.id == node_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if node is None:
        raise AppError(ErrorCode.NOT_FOUND, "Node not found")

    cur_now = now or datetime.now(UTC)
    await session.execute(
        update(NodeCredential)
        .where(NodeCredential.node_id == node_id, NodeCredential.revoked_at.is_(None))
        .values(revoked_at=cur_now)
    )
    node.connection_epoch += 1
    node.status = NodeState.OFFLINE.value
    node.last_error = reason
    node.updated_at = cur_now
    await session.flush()

    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=actor_id,
        action="node.credential_revoke",
        resource_type="node",
        resource_id=node_id,
        result="success",
        reason=reason,
        request_id=request_id,
        source_ip=source_ip,
    )
    await notify_event(session, "node_changed", node_id)
    return node


async def begin_node_connection(
    session: AsyncSession,
    *,
    node_id: str,
    hello: NodeHelloPayload,
    credential_hash: str | None = None,
    now: datetime | None = None,
) -> Node:
    """Increment connection_epoch and store NODE_HELLO capabilities; keep status PENDING until snapshot."""
    node = (
        await session.execute(
            select(Node)
            .where(Node.id == node_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if node is None:
        raise AppError(ErrorCode.NOT_FOUND, "Node not found")

    cur_now = now or datetime.now(UTC)
    if credential_hash is not None:
        await _verify_active_node_credential_locked(
            session,
            node_id=node_id,
            credential_hash=credential_hash,
            now=cur_now,
        )
    node.connection_epoch += 1
    if node.connection_epoch > 1:
        NODE_CONTROL_RECONNECTS_TOTAL.labels(node_id=node_id).inc()
    node.status = NodeState.PENDING.value
    node.version = hello.worker_version
    node.protocol_version = hello.protocol_version
    node.os_version = hello.os_version
    node.chrome_version = hello.chrome_version
    node.windows_session_id = hello.windows_session_id
    node.windows_username = hello.windows_username
    node.interactive_session = hello.interactive_session
    node.reported_max_instances = hello.max_instances
    node.last_seen_at = cur_now
    node.updated_at = cur_now
    await session.flush()
    await notify_event(session, "node_changed", node_id)
    return node


@dataclass
class OrphanStopDirective:
    instance_id: str
    generation: int
    delete_profile_dir: bool
    profile_id: str | None = None


async def verify_node_connection_active(
    session: AsyncSession,
    *,
    node_id: str,
    expected_connection_epoch: int,
    credential_hash: str | None = None,
    now: datetime | None = None,
) -> Node:
    """Verify under Node lock that connection_epoch has not been superseded and credential is active."""
    cur_now = now or datetime.now(UTC)
    node = (
        await session.execute(
            select(Node)
            .where(Node.id == node_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if node is None:
        raise AppError(ErrorCode.NOT_FOUND, "Node not found")
    if node.connection_epoch != expected_connection_epoch:
        raise AppError(ErrorCode.STALE_EPOCH, "connection_epoch_superseded")
    if credential_hash is not None:
        await _verify_active_node_credential_locked(
            session,
            node_id=node_id,
            credential_hash=credential_hash,
            now=cur_now,
        )
    return node


async def reconcile_node_snapshot(
    session: AsyncSession,
    *,
    node_id: str,
    snapshot: NodeSnapshotPayload,
    request_id: str,
    expected_connection_epoch: int | None = None,
    credential_hash: str | None = None,
    now: datetime | None = None,
) -> tuple[SnapshotAckPayload, list[OrphanStopDirective]]:
    """Reconcile NODE_SNAPSHOT against central DB and transition node to ONLINE (or DEGRADED)."""
    cur_now = now or datetime.now(UTC)
    node = (
        await session.execute(
            select(Node)
            .where(Node.id == node_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if node is None:
        raise AppError(ErrorCode.NOT_FOUND, "Node not found")
    if expected_connection_epoch is not None and node.connection_epoch != expected_connection_epoch:
        raise AppError(ErrorCode.STALE_EPOCH, "connection_epoch_superseded")
    if credential_hash is not None:
        await _verify_active_node_credential_locked(
            session,
            node_id=node_id,
            credential_hash=credential_hash,
            now=cur_now,
        )

    reported_by_id = {inst.instance_id: inst for inst in snapshot.instances}
    central_rows = (
        await session.execute(
            select(BrowserInstance)
            .where(
                BrowserInstance.node_id == node_id,
                BrowserInstance.state != InstanceState.STOPPED.value,
            )
            .order_by(BrowserInstance.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    central_by_id = {inst.id: inst for inst in central_rows}

    orphans: list[OrphanStopDirective] = []
    missing_count = 0
    gen_mismatch_count = 0

    # 1) Reported by node, missing or STOPPED in central DB -> orphan STOP_BROWSER
    for inst_id, rep in reported_by_id.items():
        if rep.state == InstanceState.STOPPED:
            continue
        if inst_id not in central_by_id:
            orphans.append(
                OrphanStopDirective(
                    instance_id=inst_id,
                    generation=rep.generation,
                    delete_profile_dir=False,
                )
            )
            await record_audit_event(
                session,
                actor_type="system",
                actor_id="reconciler",
                action="node.snapshot_reconcile",
                resource_type="browser_instance",
                resource_id=inst_id,
                result="success",
                reason="orphan_instance",
                request_id=request_id,
                metadata={"node_id": node_id, "generation": rep.generation},
            )

    # 2) Active in central DB, absent in node snapshot -> STOPPED + fail active/grace leases
    for inst_id, c_inst in central_by_id.items():
        rep = reported_by_id.get(inst_id)
        if rep is None or rep.state == InstanceState.STOPPED:
            missing_count += 1
            c_inst.state = InstanceState.STOPPED.value
            c_inst.stopped_at = cur_now
            c_inst.cleanup_pending = False
            c_inst.last_error = "missing_from_node_snapshot"
            c_inst.updated_at = cur_now

            leases = (
                await session.execute(
                    select(Lease)
                    .where(
                        Lease.instance_id == inst_id,
                        Lease.state.in_(
                            [
                                LeaseState.ACTIVE.value,
                                LeaseState.GRACE.value,
                                LeaseState.RELEASING.value,
                                LeaseState.REVOKING.value,
                            ]
                        ),
                    )
                    .order_by(Lease.id.asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars().all()
            for lease in leases:
                lease.state = LeaseState.FAILED.value
                lease.revoke_reason = "instance_missing_on_node"
                lease.released_at = cur_now
                lease.updated_at = cur_now
                await notify_event(session, "lease_changed", lease.id)

            await notify_event(session, "instance_changed", inst_id)
            await record_audit_event(
                session,
                actor_type="system",
                actor_id="reconciler",
                action="node.snapshot_reconcile",
                resource_type="browser_instance",
                resource_id=inst_id,
                result="success",
                reason="missing_instance_marked_stopped",
                request_id=request_id,
                metadata={"node_id": node_id, "failed_leases": [lease_row.id for lease_row in leases]},
            )
            continue

        # 3) Generation mismatch -> node truth wins, old-generation leases fail
        if rep.generation != c_inst.generation:
            gen_mismatch_count += 1
            old_gen = c_inst.generation
            c_inst.generation = rep.generation
            c_inst.state = rep.state.value
            c_inst.fenced_epoch = max(c_inst.fenced_epoch, rep.fenced_epoch)
            c_inst.updated_at = cur_now

            leases = (
                await session.execute(
                    select(Lease)
                    .where(
                        Lease.instance_id == inst_id,
                        Lease.instance_generation != rep.generation,
                        Lease.state.in_(
                            [LeaseState.ACTIVE.value, LeaseState.GRACE.value, LeaseState.REVOKING.value]
                        ),
                    )
                    .order_by(Lease.id.asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars().all()
            for lease in leases:
                lease.state = LeaseState.FAILED.value
                lease.revoke_reason = f"generation_mismatch:{old_gen}->{rep.generation}"
                lease.released_at = cur_now
                lease.updated_at = cur_now
                await notify_event(session, "lease_changed", lease.id)

            await notify_event(session, "instance_changed", inst_id)
            await record_audit_event(
                session,
                actor_type="system",
                actor_id="reconciler",
                action="node.snapshot_reconcile",
                resource_type="browser_instance",
                resource_id=inst_id,
                result="success",
                reason="generation_mismatch",
                request_id=request_id,
                metadata={
                    "node_id": node_id,
                    "old_generation": old_gen,
                    "node_generation": rep.generation,
                    "failed_leases": [lease_row.id for lease_row in leases],
                },
            )
            continue

        # 4) Same generation -> merge physical state & fencing epoch without dropping active BUSY leases
        c_inst.fenced_epoch = max(c_inst.fenced_epoch, rep.fenced_epoch)
        active_leases = (
            await session.execute(
                select(Lease)
                .where(
                    Lease.instance_id == inst_id,
                    Lease.state.in_(
                        [
                            LeaseState.ACTIVE.value,
                            LeaseState.GRACE.value,
                            LeaseState.RELEASING.value,
                            LeaseState.REVOKING.value,
                        ]
                    ),
                )
                .order_by(Lease.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
        if rep.state in {InstanceState.FAILED, InstanceState.STOPPED}:
            c_inst.state = rep.state.value
            if rep.state == InstanceState.FAILED:
                c_inst.cleanup_pending = True
            elif rep.state == InstanceState.STOPPED:
                c_inst.stopped_at = cur_now
                c_inst.cleanup_pending = False
            c_inst.updated_at = cur_now
            for lease in active_leases:
                if lease.state in {LeaseState.ACTIVE.value, LeaseState.GRACE.value}:
                    lease.state = LeaseState.FAILED.value
                    lease.revoke_reason = "instance_failed"
                    lease.released_at = cur_now
                    lease.updated_at = cur_now
                    await notify_event(session, "lease_changed", lease.id)
            await notify_event(session, "instance_changed", inst_id)
        elif c_inst.cleanup_pending:
            prof = await session.get(BrowserProfile, c_inst.profile_id)
            orphans.append(
                OrphanStopDirective(
                    instance_id=inst_id,
                    generation=rep.generation,
                    delete_profile_dir=(
                        protocol_supports_stop_profile_id(node.protocol_version)
                        and prof is not None
                        and prof.mode == ProfileMode.EPHEMERAL.value
                    ),
                    profile_id=c_inst.profile_id,
                )
            )
        elif not active_leases and c_inst.state != InstanceState.STOPPING.value:
            if c_inst.state != rep.state.value:
                c_inst.state = rep.state.value
                c_inst.updated_at = cur_now
                await notify_event(session, "instance_changed", inst_id)

    new_status = (
        NodeState.DEGRADED.value
        if _node_soft_limits_exceeded(
            node, cpu_percent=node.cpu_percent, memory_available_mb=node.memory_available_mb or 999999
        )
        and node.memory_available_mb > 0
        else NodeState.ONLINE.value
    )
    node.status = new_status
    node.last_seen_at = cur_now
    node.updated_at = cur_now
    await session.flush()
    await notify_event(session, "node_changed", node_id)

    ack = SnapshotAckPayload(
        accepted=True,
        reconciled_orphans=len(orphans),
        reconciled_missing=missing_count,
        reconciled_generation_mismatch=gen_mismatch_count,
    )
    return ack, orphans


async def update_node_heartbeat(
    session: AsyncSession,
    *,
    node_id: str,
    payload: HeartbeatPayload,
    expected_connection_epoch: int | None = None,
    credential_hash: str | None = None,
    now: datetime | None = None,
) -> Node | None:
    """Update node metrics and transition between ONLINE/DEGRADED (or recover heartbeat-timeout OFFLINE)."""
    cur_now = now or datetime.now(UTC)
    node = (
        await session.execute(
            select(Node)
            .where(Node.id == node_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if node is None:
        return None
    if expected_connection_epoch is not None and node.connection_epoch != expected_connection_epoch:
        return None
    if credential_hash is not None:
        try:
            await _verify_active_node_credential_locked(
                session,
                node_id=node_id,
                credential_hash=credential_hash,
                now=cur_now,
            )
        except AppError:
            return None
    if node.status == NodeState.OFFLINE.value and node.last_error != "heartbeat_timeout":
        return None
    old_status = node.status
    node.cpu_percent = payload.cpu_percent
    node.memory_used_mb = payload.memory_used_mb
    node.memory_available_mb = payload.memory_available_mb
    node.disk_free_mb = payload.disk_free_mb
    node.disk_free_percent = payload.disk_free_percent
    node.reported_max_instances = payload.max_instances
    node.interactive_session = payload.interactive_session
    node.last_seen_at = cur_now
    node.updated_at = cur_now
    if node.status != NodeState.PENDING.value:
        degraded = (
            _node_soft_limits_exceeded(
                node,
                cpu_percent=payload.cpu_percent,
                memory_available_mb=payload.memory_available_mb,
            )
            or not payload.interactive_session
        )
        node.status = NodeState.DEGRADED.value if degraded else NodeState.ONLINE.value
        if old_status == NodeState.OFFLINE.value and node.last_error == "heartbeat_timeout":
            node.last_error = None
    await session.flush()
    used_instances = int(
        (
            await session.execute(
                select(func.count(BrowserInstance.id)).where(
                    BrowserInstance.node_id == node_id,
                    BrowserInstance.state.in_([s.value for s in OCCUPIED_INSTANCE_STATES]),
                )
            )
        ).scalar_one()
        or 0
    )
    eff_max = compute_effective_capacity(node.reported_max_instances, node.policy_max_instances)
    update_node_heartbeat_gauges(
        node_id=node_id,
        used_instances=used_instances,
        effective_max=eff_max,
        cpu_percent=float(payload.cpu_percent),
        memory_available_mb=int(payload.memory_available_mb),
        disk_free_percent=float(payload.disk_free_percent),
        lag_seconds=0.0,
    )
    if node.status != old_status:
        await notify_event(session, "node_changed", node_id)
    return node


async def mark_node_degraded_on_disconnect(
    session: AsyncSession,
    *,
    node_id: str,
    connection_epoch: int,
    reason: str = "control_disconnected",
    now: datetime | None = None,
) -> bool:
    """Mark node DEGRADED when its active control connection drops (epoch-guarded)."""
    cur_now = now or datetime.now(UTC)
    res = await session.execute(
        update(Node)
        .where(
            Node.id == node_id,
            Node.connection_epoch == connection_epoch,
            Node.status != NodeState.OFFLINE.value,
        )
        .values(status=NodeState.DEGRADED.value, last_error=reason, updated_at=cur_now)
    )
    updated = (res.rowcount or 0) > 0
    if updated:
        await notify_event(session, "node_changed", node_id)
    return updated


async def mark_stale_nodes_offline(
    session: AsyncSession,
    *,
    offline_after_seconds: int,
    now: datetime | None = None,
) -> list[str]:
    """Fallback / watchdog transition to OFFLINE when last_seen_at exceeds threshold."""
    cur_now = now or datetime.now(UTC)
    cutoff = cur_now - timedelta(seconds=offline_after_seconds)
    # Use a conditional UPDATE so PostgreSQL re-checks last_seen_at < cutoff under row lock
    # and never clobbers a concurrent heartbeat that already updated last_seen_at.
    marked = list(
        (
            await session.execute(
                update(Node)
                .where(
                    Node.status.in_(
                        [NodeState.ONLINE.value, NodeState.DEGRADED.value, NodeState.PENDING.value]
                    ),
                    Node.last_seen_at.is_not(None),
                    Node.last_seen_at < cutoff,
                )
                .values(
                    status=NodeState.OFFLINE.value,
                    last_error="heartbeat_timeout",
                    updated_at=cur_now,
                )
                .returning(Node.id)
            )
        )
        .scalars()
        .all()
    )
    if marked:
        await session.execute(
            select(Node)
            .where(Node.id.in_(marked))
            .execution_options(populate_existing=True)
        )
        for nid in marked:
            await notify_event(session, "node_changed", nid)
        await session.flush()
    return marked


async def set_node_draining(
    session: AsyncSession,
    *,
    node_id: str,
    draining: bool,
    actor_id: str,
    reason: str | None = None,
    request_id: str,
    source_ip: str | None = None,
) -> Node:
    node = (
        await session.execute(select(Node).where(Node.id == node_id).with_for_update())
    ).scalar_one_or_none()
    if node is None:
        raise AppError(ErrorCode.NOT_FOUND, "Node not found")
    node.draining = draining
    node.updated_at = datetime.now(UTC)
    await session.flush()
    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=actor_id,
        action="node.drain" if draining else "node.resume",
        resource_type="node",
        resource_id=node_id,
        result="success",
        reason=reason,
        request_id=request_id,
        source_ip=source_ip,
    )
    await notify_event(session, "node_changed", node_id)
    return node


async def update_node_policy(
    session: AsyncSession,
    *,
    node_id: str,
    policy_max_instances: int | None,
    clear_policy_max_instances: bool = False,
    cpu_soft_limit_percent: float | None = None,
    min_free_memory_mb: int | None = None,
    actor_id: str,
    request_id: str,
    source_ip: str | None = None,
) -> Node:
    node = (
        await session.execute(select(Node).where(Node.id == node_id).with_for_update())
    ).scalar_one_or_none()
    if node is None:
        raise AppError(ErrorCode.NOT_FOUND, "Node not found")
    if clear_policy_max_instances:
        node.policy_max_instances = None
    elif policy_max_instances is not None:
        node.policy_max_instances = policy_max_instances
    if cpu_soft_limit_percent is not None:
        node.cpu_soft_limit_percent = cpu_soft_limit_percent
    if min_free_memory_mb is not None:
        node.min_free_memory_mb = min_free_memory_mb
    node.updated_at = datetime.now(UTC)
    await session.flush()
    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=actor_id,
        action="node.policy_update",
        resource_type="node",
        resource_id=node_id,
        result="success",
        request_id=request_id,
        source_ip=source_ip,
        metadata={
            "policy_max_instances": node.policy_max_instances,
            "cpu_soft_limit_percent": node.cpu_soft_limit_percent,
            "min_free_memory_mb": node.min_free_memory_mb,
        },
    )
    await notify_event(session, "node_changed", node_id)
    return node


async def update_node_tags(
    session: AsyncSession,
    *,
    node_id: str,
    tags: list[str],
    actor_id: str,
    request_id: str,
    source_ip: str | None = None,
) -> Node:
    cleaned = validate_tags(tags)
    node = (
        await session.execute(select(Node).where(Node.id == node_id).with_for_update())
    ).scalar_one_or_none()
    if node is None:
        raise AppError(ErrorCode.NOT_FOUND, "Node not found")
    node.tags = cleaned
    node.updated_at = datetime.now(UTC)
    await session.flush()
    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=actor_id,
        action="node.tags_update",
        resource_type="node",
        resource_id=node_id,
        result="success",
        request_id=request_id,
        source_ip=source_ip,
        metadata={"tags": cleaned},
    )
    await notify_event(session, "node_changed", node_id)
    return node
