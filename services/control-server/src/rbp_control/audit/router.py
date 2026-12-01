"""Audit event query REST endpoints (/api/v1/audit-events)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from rbp_protocol import PrincipalRole
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.api.pagination import decode_cursor, encode_cursor, validate_limit
from rbp_control.auth.authz import get_administered_project_ids
from rbp_control.auth.dependencies import AuthContext, get_db_session, require_scopes
from rbp_control.db.models import AuditEvent

router = APIRouter(prefix="/api/v1", tags=["audit"])


class AuditEventOut(BaseModel):
    id: str
    seq: int
    occurred_at: datetime
    actor_type: str
    actor_id: str
    action: str
    resource_type: str
    resource_id: str
    project_id: str | None
    result: str
    reason: str | None
    request_id: str
    source_ip: str | None
    metadata: dict[str, Any]
    prev_hash: str
    hash: str


class AuditEventListResponse(BaseModel):
    items: list[AuditEventOut]
    next_cursor: str | None = None


@router.get("/audit-events", response_model=AuditEventListResponse)
async def list_audit_events(
    start_at: datetime | None = Query(default=None),
    end_at: datetime | None = Query(default=None),
    actor_id: str | None = Query(default=None),
    action: str | None = Query(default=None),
    resource_type: str | None = Query(default=None),
    resource_id: str | None = Query(default=None),
    result: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    limit: int | None = Query(default=None),
    cursor: str | None = Query(default=None),
    ctx: AuthContext = Depends(require_scopes("admin:audit")),
    session: AsyncSession = Depends(get_db_session),
) -> AuditEventListResponse:
    page_limit = validate_limit(limit)
    stmt = select(AuditEvent)

    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        admin_pids = await get_administered_project_ids(session, ctx.principal.id)
        if not admin_pids:
            return AuditEventListResponse(items=[], next_cursor=None)
        stmt = stmt.where(AuditEvent.project_id.in_(admin_pids))

    if start_at is not None:
        stmt = stmt.where(AuditEvent.occurred_at >= start_at)
    if end_at is not None:
        stmt = stmt.where(AuditEvent.occurred_at <= end_at)
    if actor_id is not None:
        stmt = stmt.where(AuditEvent.actor_id == actor_id)
    if action is not None:
        stmt = stmt.where(AuditEvent.action == action)
    if resource_type is not None:
        stmt = stmt.where(AuditEvent.resource_type == resource_type)
    if resource_id is not None:
        stmt = stmt.where(AuditEvent.resource_id == resource_id)
    if result is not None:
        stmt = stmt.where(AuditEvent.result == result)
    if project_id is not None:
        stmt = stmt.where(AuditEvent.project_id == project_id)

    if cursor is not None:
        cur = decode_cursor(cursor)
        last_seq = cur.get("seq")
        if isinstance(last_seq, int):
            stmt = stmt.where(AuditEvent.seq < last_seq)

    stmt = stmt.order_by(AuditEvent.seq.desc()).limit(page_limit + 1)
    rows = list((await session.execute(stmt)).scalars().all())
    next_cursor: str | None = None
    if len(rows) > page_limit:
        rows = rows[:page_limit]
        next_cursor = encode_cursor({"seq": rows[-1].seq})

    items = [
        AuditEventOut(
            id=ev.id,
            seq=ev.seq,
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
            metadata=ev.metadata_json,
            prev_hash=ev.prev_hash,
            hash=ev.hash,
        )
        for ev in rows
    ]
    return AuditEventListResponse(items=items, next_cursor=next_cursor)
