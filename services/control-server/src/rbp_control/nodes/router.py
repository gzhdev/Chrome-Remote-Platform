"""Node management and enrollment REST endpoints (/api/v1/nodes*)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from rbp_protocol import ErrorCode, PrincipalRole
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.auth.dependencies import AuthContext, get_db_session, require_scopes
from rbp_control.config import ControlSettings, get_settings
from rbp_control.db.models import Node
from rbp_control.errors import AppError, get_request_id
from rbp_control.nodes.hub_client import HubClient
from rbp_control.nodes.service import (
    create_enroll_token,
    enroll_node,
    revoke_node_credentials,
    set_node_draining,
    update_node_policy,
    update_node_tags,
)
from rbp_control.nodes.validation import compute_effective_capacity

router = APIRouter(prefix="/api/v1/nodes", tags=["nodes"])


def get_hub_client(request: Request) -> HubClient:
    hub_client: HubClient | None = getattr(request.app.state, "hub_client", None)
    if hub_client is not None:
        return hub_client
    cfg = get_settings()
    return HubClient(
        hub_base_url=cfg.internal.hub_base_url,
        internal_token=cfg.internal.rpc_token,
        default_timeout_seconds=cfg.internal.rpc_timeout_seconds,
    )


class EnrollTokenCreateRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=128)
    tags: list[str] = Field(default_factory=list)
    ttl_hours: int = Field(default=24, ge=1, le=24 * 30)


class EnrollTokenCreateResponse(BaseModel):
    id: str
    enroll_token: str
    display_name: str | None
    tags: list[str]
    expires_at: datetime


class EnrollRequest(BaseModel):
    """Worker enrollment request; self-reported node_id is ignored."""

    model_config = ConfigDict(extra="ignore")

    enroll_token: str = Field(min_length=8)
    name: str | None = Field(default=None, max_length=128)
    node_id: str | None = None


class EnrollResponse(BaseModel):
    node_id: str
    name: str
    node_credential: str
    credential_expires_at: datetime
    tags: list[str]


class NodeOut(BaseModel):
    id: str
    name: str
    status: str
    draining: bool
    version: str | None
    protocol_version: str | None
    os_version: str | None
    chrome_version: str | None
    windows_session_id: int | None
    windows_username: str | None
    interactive_session: bool
    reported_max_instances: int
    policy_max_instances: int | None
    effective_max_instances: int
    cpu_soft_limit_percent: float
    min_free_memory_mb: int
    cpu_percent: float
    memory_used_mb: int
    memory_available_mb: int
    disk_free_mb: int
    disk_free_percent: float
    tags: list[str]
    connection_epoch: int
    last_seen_at: datetime | None
    last_error: str | None
    created_at: datetime


class NodePolicyPatchRequest(BaseModel):
    policy_max_instances: int | None = Field(default=None, ge=1, le=64)
    clear_policy_max_instances: bool = False
    cpu_soft_limit_percent: float | None = Field(default=None, ge=10.0, le=100.0)
    min_free_memory_mb: int | None = Field(default=None, ge=256)


class NodeTagsPutRequest(BaseModel):
    tags: list[str]


class NodeDrainRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=256)


def _node_to_out(node: Node) -> NodeOut:
    return NodeOut(
        id=node.id,
        name=node.name,
        status=node.status,
        draining=node.draining,
        version=node.version,
        protocol_version=node.protocol_version,
        os_version=node.os_version,
        chrome_version=node.chrome_version,
        windows_session_id=node.windows_session_id,
        windows_username=node.windows_username,
        interactive_session=node.interactive_session,
        reported_max_instances=node.reported_max_instances,
        policy_max_instances=node.policy_max_instances,
        effective_max_instances=compute_effective_capacity(
            node.reported_max_instances, node.policy_max_instances
        ),
        cpu_soft_limit_percent=node.cpu_soft_limit_percent,
        min_free_memory_mb=node.min_free_memory_mb,
        cpu_percent=node.cpu_percent,
        memory_used_mb=node.memory_used_mb,
        memory_available_mb=node.memory_available_mb,
        disk_free_mb=node.disk_free_mb,
        disk_free_percent=node.disk_free_percent,
        tags=list(node.tags),
        connection_epoch=node.connection_epoch,
        last_seen_at=node.last_seen_at,
        last_error=node.last_error,
        created_at=node.created_at,
    )


def _require_platform_admin(ctx: AuthContext) -> None:
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        raise AppError(ErrorCode.FORBIDDEN, "Platform Admin role required for node management")


@router.post("/enroll-tokens", status_code=201, response_model=EnrollTokenCreateResponse)
async def api_create_enroll_token(
    body: EnrollTokenCreateRequest,
    ctx: AuthContext = Depends(require_scopes("admin:nodes")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> EnrollTokenCreateResponse:
    _require_platform_admin(ctx)
    rec, raw = await create_enroll_token(
        session,
        created_by=ctx.principal.id,
        pepper=settings.auth.server_pepper,
        display_name=body.display_name,
        tags=body.tags,
        ttl_hours=body.ttl_hours,
    )
    await session.commit()
    return EnrollTokenCreateResponse(
        id=rec.id,
        enroll_token=raw,
        display_name=rec.display_name,
        tags=list(rec.tags),
        expires_at=rec.expires_at,
    )


@router.post("/enroll", status_code=201, response_model=EnrollResponse)
async def api_enroll_node(
    request: Request,
    body: EnrollRequest,
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> EnrollResponse:
    now = datetime.now(UTC)
    src_ip = request.client.host if request.client else None
    node, cred, plaintext_cred = await enroll_node(
        session,
        enroll_token=body.enroll_token,
        pepper=settings.auth.server_pepper,
        credential_ttl_days=settings.node.credential_ttl_days,
        requested_name=body.name,
        request_id=get_request_id(request),
        source_ip=src_ip,
        now=now,
    )
    await session.commit()
    return EnrollResponse(
        node_id=node.id,
        name=node.name,
        node_credential=plaintext_cred,
        credential_expires_at=cred.expires_at or (now + timedelta(days=settings.node.credential_ttl_days)),
        tags=list(node.tags),
    )


@router.get("", response_model=list[NodeOut])
async def api_list_nodes(
    ctx: AuthContext = Depends(require_scopes("admin:nodes")),
    session: AsyncSession = Depends(get_db_session),
) -> list[NodeOut]:
    _require_platform_admin(ctx)
    rows = (await session.execute(select(Node).order_by(Node.created_at.desc()))).scalars().all()
    return [_node_to_out(n) for n in rows]


@router.get("/{node_id}", response_model=NodeOut)
async def api_get_node(
    node_id: str,
    ctx: AuthContext = Depends(require_scopes("admin:nodes")),
    session: AsyncSession = Depends(get_db_session),
) -> NodeOut:
    _require_platform_admin(ctx)
    node = await session.get(Node, node_id)
    if node is None:
        raise AppError(ErrorCode.NOT_FOUND, "Node not found")
    return _node_to_out(node)


@router.post("/{node_id}/drain", response_model=NodeOut)
async def api_drain_node(
    node_id: str,
    request: Request,
    reason: str | None = None,
    body: NodeDrainRequest | None = None,
    ctx: AuthContext = Depends(require_scopes("admin:nodes")),
    session: AsyncSession = Depends(get_db_session),
) -> NodeOut:
    _require_platform_admin(ctx)
    effective_reason = ((body.reason if body else None) or reason or "admin_drain").strip()
    if not effective_reason:
        raise AppError(ErrorCode.VALIDATION_FAILED, "Drain reason must be non-empty")
    node = await set_node_draining(
        session,
        node_id=node_id,
        draining=True,
        actor_id=ctx.principal.id,
        reason=effective_reason,
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    await session.commit()
    return _node_to_out(node)


@router.post("/{node_id}/resume", response_model=NodeOut)
async def api_resume_node(
    node_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_scopes("admin:nodes")),
    session: AsyncSession = Depends(get_db_session),
) -> NodeOut:
    _require_platform_admin(ctx)
    node = await set_node_draining(
        session,
        node_id=node_id,
        draining=False,
        actor_id=ctx.principal.id,
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    await session.commit()
    return _node_to_out(node)


@router.patch("/{node_id}/policy", response_model=NodeOut)
async def api_patch_node_policy(
    node_id: str,
    request: Request,
    body: NodePolicyPatchRequest,
    ctx: AuthContext = Depends(require_scopes("admin:nodes")),
    session: AsyncSession = Depends(get_db_session),
) -> NodeOut:
    _require_platform_admin(ctx)
    node = await update_node_policy(
        session,
        node_id=node_id,
        policy_max_instances=body.policy_max_instances,
        clear_policy_max_instances=body.clear_policy_max_instances,
        cpu_soft_limit_percent=body.cpu_soft_limit_percent,
        min_free_memory_mb=body.min_free_memory_mb,
        actor_id=ctx.principal.id,
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    await session.commit()
    return _node_to_out(node)


@router.put("/{node_id}/tags", response_model=NodeOut)
async def api_put_node_tags(
    node_id: str,
    request: Request,
    body: NodeTagsPutRequest,
    ctx: AuthContext = Depends(require_scopes("admin:nodes")),
    session: AsyncSession = Depends(get_db_session),
) -> NodeOut:
    _require_platform_admin(ctx)
    node = await update_node_tags(
        session,
        node_id=node_id,
        tags=body.tags,
        actor_id=ctx.principal.id,
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    await session.commit()
    return _node_to_out(node)


@router.post("/{node_id}/credentials/revoke", response_model=dict[str, Any])
async def api_revoke_node_credentials(
    node_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_scopes("admin:nodes")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    _require_platform_admin(ctx)
    node = await revoke_node_credentials(
        session,
        node_id=node_id,
        actor_id=ctx.principal.id,
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    await session.commit()
    hub = get_hub_client(request)
    disconnected = await hub.disconnect_node(node_id, reason="credential_revoked")
    return {"node_id": node.id, "status": node.status, "disconnected": disconnected}
