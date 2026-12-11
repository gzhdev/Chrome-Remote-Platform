"""Authentication and admin principal/project/API key endpoints (/api/v1/auth/*, principals, projects)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, Field
from rbp_protocol import ErrorCode, PrincipalRole, PrincipalType
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.api.idempotency import execute_idempotent
from rbp_control.audit.service import record_audit_event
from rbp_control.auth.dependencies import AuthContext, get_auth_context, get_db_session, require_scopes
from rbp_control.auth.service import (
    ROLE_ALLOWED_SCOPES,
    authenticate_api_key,
    create_api_key,
    create_console_session,
    create_principal,
    create_project,
    disable_principal,
    revoke_api_key,
)
from rbp_control.config import ControlSettings, get_settings
from rbp_control.db.models import ApiKey, ConsoleSession, Principal, Project, ProjectMember
from rbp_control.errors import AppError, get_request_id

router = APIRouter(prefix="/api/v1", tags=["auth"])


class SessionLoginRequest(BaseModel):
    api_key: str | None = None


class SessionOut(BaseModel):
    principal_id: str
    name: str
    role: PrincipalRole
    scopes: list[str]
    csrf_token: str | None = None


class PrincipalCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    type: PrincipalType = PrincipalType.USER
    role: PrincipalRole = PrincipalRole.OPERATOR
    max_concurrent_leases: int | None = Field(default=None, ge=1)


class PrincipalOut(BaseModel):
    id: str
    name: str
    type: str
    role: str
    status: str
    max_concurrent_leases: int | None
    created_at: datetime


class ProjectCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    owner_id: str | None = None
    max_concurrent_leases: int | None = Field(default=None, ge=1)


class ProjectOut(BaseModel):
    id: str
    name: str
    owner_id: str
    max_concurrent_leases: int | None
    created_at: datetime


class ProjectMemberRequest(BaseModel):
    principal_id: str
    role: PrincipalRole = PrincipalRole.OPERATOR


class ApiKeyCreateRequest(BaseModel):
    principal_id: str
    name: str = Field(default="default", min_length=1, max_length=128)
    scopes: list[str]
    expires_at: datetime | None = None


class ApiKeyOut(BaseModel):
    id: str
    principal_id: str
    name: str
    prefix: str
    scopes: list[str]
    expires_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class ApiKeyCreatedOut(ApiKeyOut):
    api_key: str


@router.post("/auth/session", response_model=SessionOut)
async def login_console_session(
    request: Request,
    response: Response,
    body: SessionLoginRequest | None = None,
    authorization: str | None = Header(default=None, alias="Authorization"),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> SessionOut:
    token = body.api_key if body and body.api_key else None
    if not token and authorization and authorization.startswith("Bearer "):
        token = authorization.removeprefix("Bearer ").strip()

    req_id = get_request_id(request)
    src_ip = request.client.host if request.client else None

    matched = (
        await authenticate_api_key(session, token=token, pepper=settings.auth.server_pepper)
        if token
        else None
    )
    if matched is None:
        await record_audit_event(
            session,
            actor_type="principal",
            actor_id="anonymous",
            action="auth.login",
            resource_type="console_session",
            resource_id="none",
            result="denied",
            request_id=req_id,
            source_ip=src_ip,
            reason="invalid_api_key",
        )
        await session.commit()
        raise AppError(ErrorCode.UNAUTHENTICATED, "Invalid API key")

    principal, key_rec = matched
    role = PrincipalRole(principal.role)
    effective = sorted(ROLE_ALLOWED_SCOPES[role] & frozenset(key_rec.scopes))
    cs, raw_sid = await create_console_session(
        session,
        principal=principal,
        api_key_id=key_rec.id,
        scopes=effective,
        idle_minutes=settings.auth.console_session_idle_minutes,
    )
    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=principal.id,
        action="auth.login",
        resource_type="console_session",
        resource_id=cs.id,
        result="success",
        request_id=req_id,
        source_ip=src_ip,
    )
    await session.commit()

    is_prod = settings.service.environment == "production"
    max_age = settings.auth.console_session_idle_minutes * 60
    response.set_cookie(
        key="rbp_session",
        value=raw_sid,
        httponly=True,
        secure=is_prod,
        samesite="strict",
        max_age=max_age,
        path="/",
    )
    response.set_cookie(
        key="rbp_csrf",
        value=cs.csrf_token,
        httponly=False,
        secure=is_prod,
        samesite="strict",
        max_age=max_age,
        path="/",
    )
    return SessionOut(
        principal_id=principal.id,
        name=principal.name,
        role=role,
        scopes=effective,
        csrf_token=cs.csrf_token,
    )


@router.get("/auth/session", response_model=SessionOut)
async def get_current_session(ctx: AuthContext = Depends(get_auth_context)) -> SessionOut:
    return SessionOut(
        principal_id=ctx.principal.id,
        name=ctx.principal.name,
        role=ctx.role,
        scopes=sorted(ctx.effective_scopes),
        csrf_token=None,
    )


@router.delete("/auth/session", status_code=204)
async def logout_console_session(
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db_session),
) -> None:
    if ctx.session_id:
        cs = await session.get(ConsoleSession, ctx.session_id)
        if cs is not None:
            cs.revoked_at = datetime.now(UTC)
            await session.commit()
    request.state.session_logged_out = True
    response.delete_cookie("rbp_session", path="/")
    response.delete_cookie("rbp_csrf", path="/")


@router.post("/principals", status_code=201, response_model=PrincipalOut)
async def api_create_principal(
    request: Request,
    body: PrincipalCreateRequest,
    ctx: AuthContext = Depends(require_scopes("admin:principals")),
    session: AsyncSession = Depends(get_db_session),
) -> PrincipalOut:
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        raise AppError(ErrorCode.FORBIDDEN, "Platform Admin required to create principals")
    p = await create_principal(
        session,
        name=body.name,
        principal_type=body.type,
        role=body.role,
        max_concurrent_leases=body.max_concurrent_leases,
    )
    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="principal.create",
        resource_type="principal",
        resource_id=p.id,
        result="success",
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
        metadata={"role": p.role, "type": p.type},
    )
    await session.commit()
    return PrincipalOut(
        id=p.id,
        name=p.name,
        type=p.type,
        role=p.role,
        status=p.status,
        max_concurrent_leases=p.max_concurrent_leases,
        created_at=p.created_at,
    )


@router.get("/principals", response_model=list[PrincipalOut])
async def api_list_principals(
    ctx: AuthContext = Depends(require_scopes("admin:principals")),
    session: AsyncSession = Depends(get_db_session),
) -> list[PrincipalOut]:
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        raise AppError(ErrorCode.FORBIDDEN, "Platform Admin required")
    rows = (await session.execute(select(Principal).order_by(Principal.created_at.desc()))).scalars().all()
    return [
        PrincipalOut(
            id=p.id,
            name=p.name,
            type=p.type,
            role=p.role,
            status=p.status,
            max_concurrent_leases=p.max_concurrent_leases,
            created_at=p.created_at,
        )
        for p in rows
    ]


@router.post("/principals/{principal_id}/disable", response_model=PrincipalOut)
async def api_disable_principal(
    principal_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_scopes("admin:principals")),
    session: AsyncSession = Depends(get_db_session),
) -> PrincipalOut:
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        raise AppError(ErrorCode.FORBIDDEN, "Platform Admin required")
    p = await disable_principal(session, principal_id=principal_id)
    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="principal.disable",
        resource_type="principal",
        resource_id=p.id,
        result="success",
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
    )
    await session.commit()
    return PrincipalOut(
        id=p.id,
        name=p.name,
        type=p.type,
        role=p.role,
        status=p.status,
        max_concurrent_leases=p.max_concurrent_leases,
        created_at=p.created_at,
    )


@router.post("/projects", status_code=201, response_model=ProjectOut)
async def api_create_project(
    body: ProjectCreateRequest,
    ctx: AuthContext = Depends(require_scopes("admin:principals")),
    session: AsyncSession = Depends(get_db_session),
) -> ProjectOut:
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        raise AppError(ErrorCode.FORBIDDEN, "Platform Admin required")
    proj = await create_project(
        session,
        name=body.name,
        owner_id=body.owner_id or ctx.principal.id,
        max_concurrent_leases=body.max_concurrent_leases,
    )
    await session.commit()
    return ProjectOut(
        id=proj.id,
        name=proj.name,
        owner_id=proj.owner_id,
        max_concurrent_leases=proj.max_concurrent_leases,
        created_at=proj.created_at,
    )


@router.get("/projects", response_model=list[ProjectOut])
async def api_list_projects(
    ctx: AuthContext = Depends(require_scopes("admin:principals")),
    session: AsyncSession = Depends(get_db_session),
) -> list[ProjectOut]:
    stmt = select(Project).order_by(Project.created_at.desc())
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        stmt = stmt.join(ProjectMember, ProjectMember.project_id == Project.id).where(
            ProjectMember.principal_id == ctx.principal.id
        )
    rows = (await session.execute(stmt)).scalars().all()
    return [
        ProjectOut(
            id=p.id,
            name=p.name,
            owner_id=p.owner_id,
            max_concurrent_leases=p.max_concurrent_leases,
            created_at=p.created_at,
        )
        for p in rows
    ]


@router.post("/projects/{project_id}/members", status_code=201)
async def api_add_project_member(
    project_id: str,
    body: ProjectMemberRequest,
    ctx: AuthContext = Depends(require_scopes("admin:principals")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, str]:
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        raise AppError(ErrorCode.FORBIDDEN, "Platform Admin required")
    existing = await session.get(ProjectMember, (project_id, body.principal_id))
    if existing is None:
        session.add(
            ProjectMember(project_id=project_id, principal_id=body.principal_id, role=body.role.value)
        )
    else:
        existing.role = body.role.value
    await session.commit()
    return {"project_id": project_id, "principal_id": body.principal_id, "role": body.role.value}


@router.post("/api-keys", status_code=201, response_model=ApiKeyCreatedOut)
async def api_create_key(
    request: Request,
    response: Response,
    body: ApiKeyCreateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes("admin:principals")),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> Any:
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        raise AppError(ErrorCode.FORBIDDEN, "Platform Admin required")

    async def _run() -> tuple[int, dict[str, Any]]:
        rec, plaintext = await create_api_key(
            session,
            principal_id=body.principal_id,
            pepper=settings.auth.server_pepper,
            scopes=body.scopes,
            name=body.name,
            expires_at=body.expires_at,
        )
        await record_audit_event(
            session,
            actor_type="principal",
            actor_id=ctx.principal.id,
            action="api_key.create",
            resource_type="api_key",
            resource_id=rec.id,
            result="success",
            request_id=get_request_id(request),
            source_ip=request.client.host if request.client else None,
            metadata={
                "target_principal_id": rec.principal_id,
                "prefix": rec.prefix,
                "scopes": rec.scopes,
            },
        )
        if not idempotency_key:
            await session.commit()
        else:
            await session.flush()
        out = ApiKeyCreatedOut(
            id=rec.id,
            principal_id=rec.principal_id,
            name=rec.name,
            prefix=rec.prefix,
            scopes=rec.scopes,
            expires_at=rec.expires_at,
            revoked_at=rec.revoked_at,
            created_at=rec.created_at,
            api_key=plaintext,
        )
        return 201, out.model_dump(mode="json")

    return await execute_idempotent(
        request,
        response,
        session=session,
        principal_id=ctx.principal.id,
        idempotency_key=idempotency_key,
        method="POST",
        path="/api/v1/api-keys",
        body_obj=body.model_dump(mode="json"),
        retention_hours=settings.retention.idempotency_hours,
        now=None,
        fn=_run,
        commit_in_caller_session=True,
        redact_for_storage=lambda obj: {**obj, "api_key": "[REDACTED]"},
    )


@router.get("/api-keys", response_model=list[ApiKeyOut])
async def api_list_keys(
    principal_id: str | None = None,
    ctx: AuthContext = Depends(require_scopes("admin:principals")),
    session: AsyncSession = Depends(get_db_session),
) -> list[ApiKeyOut]:
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        raise AppError(ErrorCode.FORBIDDEN, "Platform Admin required")
    stmt = select(ApiKey).order_by(ApiKey.created_at.desc())
    if principal_id:
        stmt = stmt.where(ApiKey.principal_id == principal_id)
    rows = (await session.execute(stmt)).scalars().all()
    return [
        ApiKeyOut(
            id=k.id,
            principal_id=k.principal_id,
            name=k.name,
            prefix=k.prefix,
            scopes=k.scopes,
            expires_at=k.expires_at,
            revoked_at=k.revoked_at,
            created_at=k.created_at,
        )
        for k in rows
    ]


@router.post("/api-keys/{key_id}/revoke", response_model=ApiKeyOut)
async def api_revoke_key(
    key_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_scopes("admin:principals")),
    session: AsyncSession = Depends(get_db_session),
) -> ApiKeyOut:
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        raise AppError(ErrorCode.FORBIDDEN, "Platform Admin required")
    rec = await revoke_api_key(session, key_id=key_id)
    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="api_key.revoke",
        resource_type="api_key",
        resource_id=rec.id,
        result="success",
        request_id=get_request_id(request),
        source_ip=request.client.host if request.client else None,
        metadata={"target_principal_id": rec.principal_id},
    )
    await session.commit()
    return ApiKeyOut(
        id=rec.id,
        principal_id=rec.principal_id,
        name=rec.name,
        prefix=rec.prefix,
        scopes=rec.scopes,
        expires_at=rec.expires_at,
        revoked_at=rec.revoked_at,
        created_at=rec.created_at,
    )
