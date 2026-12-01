"""Resource-level default-deny authorization helpers (404 to hide, 403 when visible)."""

from __future__ import annotations

from rbp_protocol import ErrorCode, PrincipalRole, ProfileAclRole
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.auth.dependencies import AuthContext
from rbp_control.db.models import (
    BrowserInstance,
    BrowserProfile,
    Capture,
    Lease,
    ProfileAcl,
    ProjectMember,
)
from rbp_control.errors import AppError


async def get_administered_project_ids(session: AsyncSession, principal_id: str) -> set[str]:
    rows = (
        await session.execute(
            select(ProjectMember.project_id).where(
                ProjectMember.principal_id == principal_id,
                ProjectMember.role == PrincipalRole.PROJECT_ADMIN.value,
            )
        )
    ).scalars().all()
    return set(rows)


async def is_project_admin_for(
    session: AsyncSession,
    ctx: AuthContext,
    project_id: str | None,
) -> bool:
    if ctx.role == PrincipalRole.PLATFORM_ADMIN:
        return True
    if ctx.role != PrincipalRole.PROJECT_ADMIN or not project_id:
        return False
    member = await session.get(ProjectMember, (project_id, ctx.principal.id))
    return member is not None and member.role == PrincipalRole.PROJECT_ADMIN.value


async def authorize_profile(
    session: AsyncSession,
    ctx: AuthContext,
    profile_id: str,
    *,
    require_manage: bool = False,
) -> BrowserProfile:
    """Ensure profile is visible (else 404 PROFILE_NOT_FOUND) and action is permitted (else 403)."""
    profile = await session.get(BrowserProfile, profile_id)
    if profile is None or profile.status == "DELETED":
        raise AppError(ErrorCode.PROFILE_NOT_FOUND, "Profile not found")

    if ctx.role == PrincipalRole.PLATFORM_ADMIN or await is_project_admin_for(
        session, ctx, profile.project_id
    ):
        if require_manage and profile.owner_id != ctx.principal.id:
            acl_admin = await session.get(ProfileAcl, (profile.id, ctx.principal.id))
            if (
                (acl_admin is None or acl_admin.role != ProfileAclRole.MANAGER.value)
                and "profile:admin" not in ctx.effective_scopes
            ):
                raise AppError(
                    ErrorCode.FORBIDDEN,
                    "Missing profile:admin scope for cross-owner profile management",
                )
        return profile
    if profile.owner_id == ctx.principal.id:
        return profile

    acl = await session.get(ProfileAcl, (profile.id, ctx.principal.id))
    if acl is None:
        raise AppError(ErrorCode.PROFILE_NOT_FOUND, "Profile not found")
    if require_manage and acl.role != ProfileAclRole.MANAGER.value:
        raise AppError(ErrorCode.FORBIDDEN, "Manager permission required for profile")
    return profile


async def authorize_lease(
    session: AsyncSession,
    ctx: AuthContext,
    lease_id: str,
    *,
    allow_project_admin_view: bool = True,
) -> Lease:
    """Return lease if caller owns it or is Platform/Project Admin; else 404."""
    lease = await session.get(Lease, lease_id)
    if lease is None:
        raise AppError(ErrorCode.NOT_FOUND, "Lease not found")
    if ctx.role == PrincipalRole.PLATFORM_ADMIN or lease.principal_id == ctx.principal.id:
        return lease
    if allow_project_admin_view:
        profile = await session.get(BrowserProfile, lease.profile_id)
        if profile and await is_project_admin_for(session, ctx, profile.project_id):
            return lease
    raise AppError(ErrorCode.NOT_FOUND, "Lease not found")


async def authorize_instance_access(
    session: AsyncSession,
    ctx: AuthContext,
    instance_id: str,
    *,
    require_admin: bool = False,
) -> BrowserInstance:
    """Authorize access to instance targets/screenshots/management."""
    inst = await session.get(BrowserInstance, instance_id)
    if inst is None:
        raise AppError(ErrorCode.NOT_FOUND, "Instance not found")
    if ctx.role == PrincipalRole.PLATFORM_ADMIN:
        return inst
    profile = await session.get(BrowserProfile, inst.profile_id)
    if profile and await is_project_admin_for(session, ctx, profile.project_id):
        return inst
    if require_admin:
        raise AppError(ErrorCode.NOT_FOUND, "Instance not found")
    # Otherwise caller must hold an ACTIVE/GRACE lease on this instance
    active_lease = (
        await session.execute(
            select(Lease).where(
                Lease.instance_id == instance_id,
                Lease.state.in_(["ACTIVE", "GRACE"]),
            )
        )
    ).scalar_one_or_none()
    if active_lease is not None and active_lease.principal_id == ctx.principal.id:
        return inst
    raise AppError(ErrorCode.NOT_FOUND, "Instance not found")


async def authorize_capture(
    session: AsyncSession,
    ctx: AuthContext,
    capture_id: str,
) -> Capture:
    cap = await session.get(Capture, capture_id)
    if cap is None:
        raise AppError(ErrorCode.NOT_FOUND, "Capture not found")
    if ctx.role == PrincipalRole.PLATFORM_ADMIN or cap.requester_id == ctx.principal.id:
        return cap
    if await is_project_admin_for(session, ctx, cap.project_id):
        return cap
    raise AppError(ErrorCode.NOT_FOUND, "Capture not found")
