"""Tamper-evident append-only audit log service with SHA-256 hash chain."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.db.models import AuditEvent

GENESIS_HASH = "0" * 64
AUDIT_CHAIN_LOCK_ID = 88442211


def compute_audit_hash(
    *,
    prev_hash: str,
    event_id: str,
    occurred_at: datetime,
    actor_type: str,
    actor_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    project_id: str | None,
    result: str,
    reason: str | None,
    request_id: str,
    source_ip: str | None,
    metadata_json: dict[str, Any],
) -> str:
    """Compute deterministic SHA-256 hash chaining this event to prev_hash."""
    canonical = json.dumps(
        {
            "prev_hash": prev_hash,
            "id": event_id,
            "occurred_at": occurred_at.astimezone(UTC).isoformat(),
            "actor_type": actor_type,
            "actor_id": actor_id,
            "action": action,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "project_id": project_id,
            "result": result,
            "reason": reason,
            "request_id": request_id,
            "source_ip": source_ip,
            "metadata": metadata_json,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def record_audit_event(
    session: AsyncSession,
    *,
    actor_type: str,
    actor_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    result: str,
    request_id: str,
    project_id: str | None = None,
    reason: str | None = None,
    source_ip: str | None = None,
    metadata: dict[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> AuditEvent:
    """Append an audit event linked into the SHA-256 hash chain."""
    # Serialize concurrent chain writers within the transaction
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:lock_id)"),
        {"lock_id": AUDIT_CHAIN_LOCK_ID},
    )
    last_hash = (
        await session.execute(
            select(AuditEvent.hash).order_by(AuditEvent.seq.desc()).limit(1)
        )
    ).scalar_one_or_none()
    prev_hash = last_hash or GENESIS_HASH

    ev_id = str(uuid.uuid4())
    ts = occurred_at or datetime.now(UTC)
    meta = metadata or {}
    ev_hash = compute_audit_hash(
        prev_hash=prev_hash,
        event_id=ev_id,
        occurred_at=ts,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        project_id=project_id,
        result=result,
        reason=reason,
        request_id=request_id,
        source_ip=source_ip,
        metadata_json=meta,
    )
    ev = AuditEvent(
        id=ev_id,
        occurred_at=ts,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        project_id=project_id,
        result=result,
        reason=reason,
        request_id=request_id,
        source_ip=source_ip,
        metadata_json=meta,
        prev_hash=prev_hash,
        hash=ev_hash,
    )
    session.add(ev)
    await session.flush()
    return ev


@dataclass
class AuditVerifyResult:
    valid: bool
    checked: int
    broken_seq: int | None = None
    broken_event_id: str | None = None
    reason: str | None = None


async def verify_audit_chain(session: AsyncSession) -> AuditVerifyResult:
    """Verify hash chain continuity and per-row hashes across all audit events."""
    rows = (
        await session.execute(select(AuditEvent).order_by(AuditEvent.seq.asc()))
    ).scalars().all()
    if not rows:
        return AuditVerifyResult(valid=True, checked=0)

    expected_prev: str | None = None
    for idx, ev in enumerate(rows):
        # First remaining row after a valid retention purge links to its stored prev_hash
        if idx > 0 and expected_prev is not None and ev.prev_hash != expected_prev:
            return AuditVerifyResult(
                valid=False,
                checked=idx + 1,
                broken_seq=ev.seq,
                broken_event_id=ev.id,
                reason="prev_hash_mismatch",
            )
        recomputed = compute_audit_hash(
            prev_hash=ev.prev_hash,
            event_id=ev.id,
            occurred_at=ev.occurred_at,
            actor_type=ev.actor_type,
            actor_id=ev.actor_id,
            action=ev.action,
            resource_type=ev.resource_type,
            resource_id=ev.resource_id,
            project_id=ev.project_id,
            result=ev.result,
            reason=ev.reason,
            request_id=ev.request_id,
            source_ip=ev.source_ip,
            metadata_json=ev.metadata_json,
        )
        if recomputed != ev.hash:
            return AuditVerifyResult(
                valid=False,
                checked=idx + 1,
                broken_seq=ev.seq,
                broken_event_id=ev.id,
                reason="hash_tampered",
            )
        expected_prev = ev.hash
    return AuditVerifyResult(valid=True, checked=len(rows))


async def purge_expired_audit_events(
    session: AsyncSession,
    *,
    retention_days: int,
    now: datetime | None = None,
    request_id: str = "system-retention",
) -> int:
    """Delete earliest contiguous audit prefix older than retention_days while preserving hash chain."""
    cur_now = now or datetime.now(UTC)
    cutoff = cur_now - timedelta(days=retention_days)
    # Serialize with record_audit_event so tail hashes and retention share one lock
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:lock_id)"),
        {"lock_id": AUDIT_CHAIN_LOCK_ID},
    )
    rows = (
        await session.execute(
            select(AuditEvent.seq, AuditEvent.occurred_at).order_by(AuditEvent.seq.asc())
        )
    ).all()
    max_contiguous_seq: int | None = None
    for seq_val, occ_at in rows:
        occ_aware = occ_at.replace(tzinfo=UTC) if occ_at.tzinfo is None else occ_at
        if occ_aware < cutoff:
            max_contiguous_seq = int(seq_val)
        else:
            break

    deleted = 0
    if max_contiguous_seq is not None:
        res = await session.execute(delete(AuditEvent).where(AuditEvent.seq <= max_contiguous_seq))
        deleted = int(res.rowcount or 0)

    if deleted > 0:
        await record_audit_event(
            session,
            actor_type="system",
            actor_id="retention_cleaner",
            action="audit.purge",
            resource_type="audit_events",
            resource_id="retention",
            result="success",
            request_id=request_id,
            reason=f"Purged {deleted} events older than {retention_days} days",
            metadata={"deleted_count": deleted, "cutoff": cutoff.isoformat()},
            occurred_at=cur_now,
        )
    await session.flush()
    return deleted
