"""REST API endpoints for Browser Profiles & ACLs (/api/v1/profiles*)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, Field
from rbp_protocol import ProfileAclRole
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.api.idempotency import execute_idempotent
from rbp_control.auth.dependencies import (
    AuthContext,
    get_db_session,
    require_any_scope,
    require_scopes,
)
from rbp_control.config import ControlSettings, get_settings
from rbp_control.db.models import BrowserInstance, BrowserProfile, ProfileAcl
from rbp_control.errors import get_request_id
from rbp_control.nodes.router import get_hub_client
from rbp_control.profiles.service import (
    create_persistent_profile,
    delete_profile,
    get_profile_with_instance,
    grant_profile_acl,
    list_visible_profiles,
    revoke_profile_acl,
    unbind_profile_home_node,
)

router = APIRouter(prefix="/api/v1/profiles", tags=["profiles"])


class ProfileCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    project_id: str | None = None


class InstanceBriefOut(BaseModel):
    instance_id: str
    node_id: str
    state: str
    generation: int


class ProfileAclEntryOut(BaseModel):
    principal_id: str
    role: str
    created_at: datetime


class ProfileOut(BaseModel):
    id: str
    name: str
    owner_id: str
    project_id: str | None
    mode: str
    home_node_id: str | None
    status: str
    created_at: datetime
    active_instance: InstanceBriefOut | None = None


class ProfileDetailOut(ProfileOut):
    acls: list[ProfileAclEntryOut] = Field(default_factory=list)


class ProfileAclPutRequest(BaseModel):
    principal_id: str
    role: ProfileAclRole = ProfileAclRole.USER


class UnbindHomeNodeRequest(BaseModel):
    reason: str = Field(default="admin_unbind", min_length=1, max_length=256)


class ProfileDeleteRequest(BaseModel):
    confirm: str | None = None


def _profile_to_out(p: BrowserProfile, inst: BrowserInstance | None) -> ProfileOut:
    return ProfileOut(
        id=p.id,
        name=p.name,
        owner_id=p.owner_id,
        project_id=p.project_id,
        mode=p.mode,
        home_node_id=p.home_node_id,
        status=p.status,
        created_at=p.created_at,
        active_instance=(
            InstanceBriefOut(
                instance_id=inst.id,
                node_id=inst.node_id,
                state=inst.state,
                generation=inst.generation,
            )
            if inst is not None
            else None
        ),
    )


@router.post("", status_code=201, response_model=ProfileOut)
async def api_create_profile(
    request: Request,
    response: Response,
    body: ProfileCreateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes("profile:create")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> Any:
    async def _run() -> tuple[int, dict[str, Any]]:
        p = await create_persistent_profile(
            session,
            ctx=ctx,
            name=body.name,
            project_id=body.project_id,
            request_id=get_request_id(request),
            source_ip=request.client.host if request.client else None,
        )
        if not idempotency_key:
            await session.commit()
        else:
            await session.flush()
        return 201, _profile_to_out(p, None).model_dump(mode="json")

    return await execute_idempotent(
        request,
        response,
        session=session,
        principal_id=ctx.principal.id,
        idempotency_key=idempotency_key,
        method="POST",
        path="/api/v1/profiles",
        body_obj=body.model_dump(mode="json"),
        retention_hours=settings.retention.idempotency_hours,
        now=None,
        fn=_run,
        commit_in_caller_session=True,
    )


@router.get("", response_model=list[ProfileOut])
async def api_list_profiles(
    project_id: str | None = None,
    ctx: AuthContext = Depends(require_scopes("profile:read")),
    session: AsyncSession = Depends(get_db_session),
) -> list[ProfileOut]:
    rows = await list_visible_profiles(session, ctx, project_id=project_id)
    return [_profile_to_out(p, inst) for p, inst in rows]


@router.get("/{profile_id}", response_model=ProfileDetailOut)
async def api_get_profile(
    profile_id: str,
    ctx: AuthContext = Depends(require_scopes("profile:read")),
    session: AsyncSession = Depends(get_db_session),
) -> ProfileDetailOut:
    p, inst, acls = await get_profile_with_instance(session, ctx, profile_id)
    base = _profile_to_out(p, inst)
    return ProfileDetailOut(
        **base.model_dump(),
        acls=[
            ProfileAclEntryOut(
                principal_id=a.principal_id,
                role=a.role,
                created_at=a.created_at,
            )
            for a in acls
        ],
    )


@router.put("/{profile_id}/acl", response_model=ProfileAclEntryOut)
async def api_put_profile_acl(
    profile_id: str,
    request: Request,
    body: ProfileAclPutRequest,
    ctx: AuthContext = Depends(require_any_scope("profile:admin", "profile:create")),
    session: AsyncSession = Depends(get_db_session),
) -> ProfileAclEntryOut:
    acl: ProfileAcl = await grant_profile_acl(
        session,
        ctx,
        profile_id=profile_id,
        target_principal_id=body.principal_id,
        role=body.role,
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    await session.commit()
    return ProfileAclEntryOut(
        principal_id=acl.principal_id,
        role=acl.role,
        created_at=acl.created_at,
    )


@router.delete("/{profile_id}/acl/{principal_id}", status_code=204)
async def api_delete_profile_acl(
    profile_id: str,
    principal_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_any_scope("profile:admin", "profile:create")),
    session: AsyncSession = Depends(get_db_session),
) -> None:
    await revoke_profile_acl(
        session,
        ctx,
        profile_id=profile_id,
        target_principal_id=principal_id,
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    await session.commit()


@router.post("/{profile_id}/unbind-home-node", response_model=ProfileOut)
async def api_unbind_home_node(
    profile_id: str,
    request: Request,
    body: UnbindHomeNodeRequest | None = None,
    ctx: AuthContext = Depends(require_scopes("profile:admin")),
    session: AsyncSession = Depends(get_db_session),
) -> ProfileOut:
    p = await unbind_profile_home_node(
        session,
        ctx,
        profile_id=profile_id,
        reason=body.reason if body else "admin_unbind",
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    await session.commit()
    return _profile_to_out(p, None)


@router.delete("/{profile_id}", response_model=ProfileOut)
async def api_delete_profile(
    profile_id: str,
    request: Request,
    confirm: str | None = None,
    body: ProfileDeleteRequest | None = None,
    ctx: AuthContext = Depends(require_any_scope("profile:admin", "profile:create")),
    session: AsyncSession = Depends(get_db_session),
) -> ProfileOut:
    hub_client = get_hub_client(request)
    effective_confirm = (body.confirm if body and body.confirm is not None else confirm)
    p = await delete_profile(
        session,
        ctx,
        profile_id=profile_id,
        confirm=effective_confirm,
        hub_client=hub_client,
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    return _profile_to_out(p, None)
