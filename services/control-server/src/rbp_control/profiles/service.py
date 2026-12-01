"""Browser profile lifecycle, ACLs, home node binding, and deletion service."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from rbp_protocol import (
    ErrorCode,
    InstanceState,
    MessageType,
    PrincipalRole,
    ProfileAclRole,
    ProfileMode,
    ProfileStatus,
    StopBrowserPayload,
)
from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.audit.service import record_audit_event
from rbp_control.auth.authz import authorize_profile, get_administered_project_ids
from rbp_control.auth.dependencies import AuthContext
from rbp_control.db.models import (
    BrowserInstance,
    BrowserProfile,
    CapacityReservation,
    Node,
    Principal,
    ProfileAcl,
)
from rbp_control.errors import AppError
from rbp_control.leases.service import ACTIVE_RESERVATION_STATUSES
from rbp_control.nodes.hub_client import HubClient


async def create_persistent_profile(
    session: AsyncSession,
    *,
    ctx: AuthContext,
    name: str,
    project_id: str | None = None,
    request_id: str = "profile-create",
    source_ip: str | None = None,
) -> BrowserProfile:
    """Create a central persistent browser profile."""
    pid = str(uuid.uuid4())
    now = datetime.now(UTC)
    profile = BrowserProfile(
        id=pid,
        name=name,
        owner_id=ctx.principal.id,
        project_id=project_id,
        mode=ProfileMode.PERSISTENT.value,
        home_node_id=None,
        status=ProfileStatus.ACTIVE.value,
        created_at=now,
        updated_at=now,
    )
    session.add(profile)
    await session.flush()

    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="profile.create",
        resource_type="browser_profile",
        resource_id=pid,
        project_id=project_id,
        result="success",
        request_id=request_id,
        source_ip=source_ip,
        metadata={"name": name, "mode": profile.mode},
    )
    return profile


async def create_ephemeral_profile(
    session: AsyncSession,
    *,
    owner_id: str,
    project_id: str | None = None,
    now: datetime | None = None,
) -> BrowserProfile:
    """Create a single-lease ephemeral browser profile."""
    cur_now = now or datetime.now(UTC)
    pid = str(uuid.uuid4())
    profile = BrowserProfile(
        id=pid,
        name=f"ephemeral-{pid[:8]}",
        owner_id=owner_id,
        project_id=project_id,
        mode=ProfileMode.EPHEMERAL.value,
        home_node_id=None,
        status=ProfileStatus.ACTIVE.value,
        created_at=cur_now,
        updated_at=cur_now,
    )
    session.add(profile)
    await session.flush()
    return profile


async def list_visible_profiles(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    project_id: str | None = None,
) -> list[tuple[BrowserProfile, BrowserInstance | None]]:
    """List profiles visible to caller along with any active (non-STOPPED) instance summary."""
    stmt = select(BrowserProfile).where(BrowserProfile.status != ProfileStatus.DELETED.value)
    if project_id is not None:
        stmt = stmt.where(BrowserProfile.project_id == project_id)

    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        admin_pids = await get_administered_project_ids(session, ctx.principal.id)
        acl_exists = exists().where(
            and_(
                ProfileAcl.profile_id == BrowserProfile.id,
                ProfileAcl.principal_id == ctx.principal.id,
            )
        )
        filters: list[Any] = [BrowserProfile.owner_id == ctx.principal.id, acl_exists]
        if admin_pids:
            filters.append(BrowserProfile.project_id.in_(admin_pids))
        stmt = stmt.where(or_(*filters))

    profiles = list((await session.execute(stmt.order_by(BrowserProfile.created_at.desc()))).scalars().all())
    if not profiles:
        return []

    p_ids = [p.id for p in profiles]
    active_insts = (
        await session.execute(
            select(BrowserInstance).where(
                BrowserInstance.profile_id.in_(p_ids),
                BrowserInstance.state != InstanceState.STOPPED.value,
            )
        )
    ).scalars().all()
    inst_by_profile = {i.profile_id: i for i in active_insts}
    return [(p, inst_by_profile.get(p.id)) for p in profiles]


async def get_profile_with_instance(
    session: AsyncSession,
    ctx: AuthContext,
    profile_id: str,
) -> tuple[BrowserProfile, BrowserInstance | None, list[ProfileAcl]]:
    profile = await authorize_profile(session, ctx, profile_id, require_manage=False)
    inst = (
        await session.execute(
            select(BrowserInstance).where(
                BrowserInstance.profile_id == profile_id,
                BrowserInstance.state != InstanceState.STOPPED.value,
            )
        )
    ).scalar_one_or_none()
    acls = list(
        (
            await session.execute(
                select(ProfileAcl).where(ProfileAcl.profile_id == profile_id)
            )
        ).scalars().all()
    )
    return profile, inst, acls


async def grant_profile_acl(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    profile_id: str,
    target_principal_id: str,
    role: ProfileAclRole,
    request_id: str = "acl-grant",
    source_ip: str | None = None,
) -> ProfileAcl:
    profile = await authorize_profile(session, ctx, profile_id, require_manage=True)
    target = await session.get(Principal, target_principal_id)
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND, "Target principal not found")

    acl = await session.get(ProfileAcl, (profile.id, target_principal_id))
    if acl is None:
        acl = ProfileAcl(
            profile_id=profile.id,
            principal_id=target_principal_id,
            role=role.value,
        )
        session.add(acl)
    else:
        acl.role = role.value
    await session.flush()

    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="profile.acl.grant",
        resource_type="browser_profile",
        resource_id=profile.id,
        project_id=profile.project_id,
        result="success",
        request_id=request_id,
        source_ip=source_ip,
        metadata={"target_principal_id": target_principal_id, "role": role.value},
    )
    return acl


async def revoke_profile_acl(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    profile_id: str,
    target_principal_id: str,
    request_id: str = "acl-revoke",
    source_ip: str | None = None,
) -> None:
    profile = await authorize_profile(session, ctx, profile_id, require_manage=True)
    await session.execute(
        delete(ProfileAcl).where(
            ProfileAcl.profile_id == profile.id,
            ProfileAcl.principal_id == target_principal_id,
        )
    )
    await session.flush()
    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="profile.acl.revoke",
        resource_type="browser_profile",
        resource_id=profile.id,
        project_id=profile.project_id,
        result="success",
        request_id=request_id,
        source_ip=source_ip,
        metadata={"target_principal_id": target_principal_id},
    )


async def unbind_profile_home_node(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    profile_id: str,
    reason: str = "admin_unbind",
    request_id: str = "profile-unbind",
    source_ip: str | None = None,
) -> BrowserProfile:
    if ctx.role != PrincipalRole.PLATFORM_ADMIN:
        raise AppError(ErrorCode.FORBIDDEN, "Platform Admin required to unbind profile home node")
    profile = await authorize_profile(session, ctx, profile_id, require_manage=True)
    old_home = profile.home_node_id
    profile.home_node_id = None
    profile.updated_at = datetime.now(UTC)
    await session.flush()

    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="profile.unbind_home_node",
        resource_type="browser_profile",
        resource_id=profile.id,
        project_id=profile.project_id,
        result="success",
        reason=reason,
        request_id=request_id,
        source_ip=source_ip,
        metadata={"previous_home_node_id": old_home},
    )
    return profile


async def delete_profile(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    profile_id: str,
    confirm: str | None,
    hub_client: HubClient | None = None,
    request_id: str = "profile-delete",
    source_ip: str | None = None,
) -> BrowserProfile:
    """Confirm and delete a profile if unused, instructing home node to delete its directory."""
    profile = await authorize_profile(session, ctx, profile_id, require_manage=True)
    if confirm != profile.id:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "Profile deletion requires matching confirm=<profile_id>",
        )

    # Lock Profile row FOR UPDATE so concurrent scheduling cannot commit a reservation or grant
    locked_profile = (
        await session.execute(
            select(BrowserProfile)
            .where(BrowserProfile.id == profile.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked_profile is None or locked_profile.status == ProfileStatus.DELETED.value:
        raise AppError(ErrorCode.PROFILE_NOT_FOUND, "Profile not found")
    profile = locked_profile

    active_inst = (
        await session.execute(
            select(BrowserInstance).where(
                BrowserInstance.profile_id == profile.id,
                BrowserInstance.state != InstanceState.STOPPED.value,
            )
        )
    ).scalar_one_or_none()
    active_res = (
        await session.execute(
            select(CapacityReservation).where(
                CapacityReservation.profile_id == profile.id,
                CapacityReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
            )
        )
    ).scalar_one_or_none()
    if active_inst is not None or active_res is not None:
        raise AppError(
            ErrorCode.PROFILE_IN_USE,
            "Cannot delete profile while an instance or reservation is active",
        )

    last_inst = (
        await session.execute(
            select(BrowserInstance)
            .where(BrowserInstance.profile_id == profile.id)
            .order_by(BrowserInstance.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    now = datetime.now(UTC)
    home_node_id = profile.home_node_id
    target_inst_id = last_inst.id if last_inst is not None else profile.id

    if hub_client is None or home_node_id is None:
        profile.status = ProfileStatus.DELETED.value
        profile.deleted_at = now
        profile.updated_at = now
    else:
        profile.status = ProfileStatus.DELETING.value
        profile.updated_at = now

    await session.flush()

    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="profile.delete",
        resource_type="browser_profile",
        resource_id=profile.id,
        project_id=profile.project_id,
        result="success",
        request_id=request_id,
        source_ip=source_ip,
        metadata={"home_node_id": home_node_id, "status": profile.status},
    )
    await session.commit()

    if hub_client is not None and home_node_id is not None:
        node = await session.get(Node, home_node_id)
        if node is not None and node.status != "OFFLINE":
            deleted_ok = False
            try:
                res = await hub_client.send_command(
                    home_node_id,
                    command_type=MessageType.STOP_BROWSER,
                    payload=StopBrowserPayload(
                        instance_id=target_inst_id,
                        reason="profile_deleted",
                        delete_profile_dir=True,
                    ),
                    request_id=f"del-prof-{profile.id}",
                    deadline_seconds=10.0,
                )
                deleted_ok = res.ok
            except AppError:
                deleted_ok = False
            if deleted_ok:
                profile.status = ProfileStatus.DELETED.value
                profile.deleted_at = datetime.now(UTC)
                profile.updated_at = profile.deleted_at
                await session.commit()
    return profile
