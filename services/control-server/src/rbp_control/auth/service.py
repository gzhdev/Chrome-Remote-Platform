"""Principal, project, API key, console session, and bootstrap-admin services."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from rbp_protocol import ErrorCode, PrincipalRole, PrincipalType
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.auth.keys import (
    constant_time_equals,
    generate_api_key,
    generate_opaque_token,
    hash_secret,
    parse_api_key,
    sha256_hex,
)
from rbp_control.db.models import ApiKey, ConsoleSession, Principal, Project, ProjectMember
from rbp_control.errors import AppError

ALL_SCOPES: tuple[str, ...] = (
    "browser:acquire",
    "browser:screenshot",
    "profile:read",
    "profile:create",
    "profile:admin",
    "admin:nodes",
    "admin:instances",
    "admin:leases",
    "admin:audit",
    "admin:principals",
)

ROLE_ALLOWED_SCOPES: dict[PrincipalRole, frozenset[str]] = {
    PrincipalRole.PLATFORM_ADMIN: frozenset(ALL_SCOPES),
    PrincipalRole.PROJECT_ADMIN: frozenset(
        {
            "browser:acquire",
            "browser:screenshot",
            "profile:read",
            "profile:create",
            "profile:admin",
            "admin:instances",
            "admin:leases",
            "admin:audit",
            "admin:principals",
        }
    ),
    PrincipalRole.OPERATOR: frozenset(
        {
            "browser:acquire",
            "browser:screenshot",
            "profile:read",
            "profile:create",
        }
    ),
}

LeaseRevocationHook = Callable[[AsyncSession, str, str], Awaitable[list[str]]]


async def _noop_lease_revocation_hook(
    _session: AsyncSession,
    _principal_id: str,
    _reason: str,
) -> list[str]:
    return []


_lease_revocation_hook: LeaseRevocationHook = _noop_lease_revocation_hook


def set_lease_revocation_hook(hook: LeaseRevocationHook) -> None:
    """Register callback invoked when an API key is revoked or principal is disabled."""
    global _lease_revocation_hook
    _lease_revocation_hook = hook


def get_lease_revocation_hook() -> LeaseRevocationHook:
    return _lease_revocation_hook


async def create_principal(
    session: AsyncSession,
    *,
    name: str,
    principal_type: PrincipalType,
    role: PrincipalRole,
    max_concurrent_leases: int | None = None,
) -> Principal:
    p = Principal(
        id=str(uuid.uuid4()),
        name=name,
        type=principal_type.value,
        role=role.value,
        status="ACTIVE",
        max_concurrent_leases=max_concurrent_leases,
    )
    session.add(p)
    await session.flush()
    return p


async def create_project(
    session: AsyncSession,
    *,
    name: str,
    owner_id: str,
    max_concurrent_leases: int | None = None,
) -> Project:
    proj = Project(
        id=str(uuid.uuid4()),
        name=name,
        owner_id=owner_id,
        max_concurrent_leases=max_concurrent_leases,
    )
    session.add(proj)
    await session.flush()
    session.add(
        ProjectMember(project_id=proj.id, principal_id=owner_id, role=PrincipalRole.PROJECT_ADMIN.value)
    )
    await session.flush()
    return proj


async def create_api_key(
    session: AsyncSession,
    *,
    principal_id: str,
    pepper: str,
    scopes: list[str],
    name: str = "default",
    expires_at: datetime | None = None,
) -> tuple[ApiKey, str]:
    invalid_scopes = [s for s in scopes if s not in ALL_SCOPES]
    if invalid_scopes:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"Unknown scopes: {invalid_scopes}",
            details={"invalid_scopes": invalid_scopes},
        )
    plaintext, prefix, key_hash = generate_api_key(pepper)
    rec = ApiKey(
        id=str(uuid.uuid4()),
        principal_id=principal_id,
        name=name,
        prefix=prefix,
        key_hash=key_hash,
        scopes=sorted(set(scopes)),
        expires_at=expires_at,
    )
    session.add(rec)
    await session.flush()
    return rec, plaintext


async def authenticate_api_key(
    session: AsyncSession,
    *,
    token: str,
    pepper: str,
    now: datetime | None = None,
) -> tuple[Principal, ApiKey] | None:
    parsed = parse_api_key(token)
    if parsed is None:
        return None
    prefix, secret = parsed
    stmt = select(ApiKey).where(ApiKey.prefix == prefix)
    key_rec = (await session.execute(stmt)).scalar_one_or_none()
    if key_rec is None:
        return None
    expected_hash = hash_secret(pepper, secret)
    if not constant_time_equals(key_rec.key_hash, expected_hash):
        return None
    cur_now = now or datetime.now(UTC)
    if key_rec.revoked_at is not None:
        return None
    if key_rec.expires_at is not None and key_rec.expires_at <= cur_now:
        return None

    principal = await session.get(Principal, key_rec.principal_id)
    if principal is None or principal.status != "ACTIVE":
        return None
    return principal, key_rec


async def revoke_api_key(
    session: AsyncSession,
    *,
    key_id: str,
    now: datetime | None = None,
) -> ApiKey:
    key_rec = await session.get(ApiKey, key_id)
    if key_rec is None:
        raise AppError(ErrorCode.NOT_FOUND, "API key not found")
    # Lock Principal first (same order as _verify_grant_auth) then ApiKey to serialize with grants
    await session.execute(
        select(Principal).where(Principal.id == key_rec.principal_id).with_for_update()
    )
    key_rec = (
        await session.execute(
            select(ApiKey)
            .where(ApiKey.id == key_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if key_rec is None:
        raise AppError(ErrorCode.NOT_FOUND, "API key not found")
    cur_now = now or datetime.now(UTC)
    if key_rec.revoked_at is None:
        key_rec.revoked_at = cur_now
        await session.flush()
    await _lease_revocation_hook(session, key_rec.principal_id, "api_key_revoked")
    return key_rec


async def disable_principal(
    session: AsyncSession,
    *,
    principal_id: str,
) -> Principal:
    principal = (
        await session.execute(
            select(Principal)
            .where(Principal.id == principal_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if principal is None:
        raise AppError(ErrorCode.NOT_FOUND, "Principal not found")
    principal.status = "DISABLED"
    await session.flush()
    await _lease_revocation_hook(session, principal_id, "principal_disabled")
    return principal


async def create_console_session(
    session: AsyncSession,
    *,
    principal: Principal,
    api_key_id: str | None = None,
    scopes: list[str],
    idle_minutes: int,
    now: datetime | None = None,
) -> tuple[ConsoleSession, str]:
    cur_now = now or datetime.now(UTC)
    raw_sid, sid_hash = generate_opaque_token()
    csrf_token, _ = generate_opaque_token()
    cs = ConsoleSession(
        id=str(uuid.uuid4()),
        principal_id=principal.id,
        api_key_id=api_key_id,
        session_hash=sid_hash,
        csrf_token=csrf_token,
        role=principal.role,
        scopes=sorted(set(scopes)),
        expires_at=cur_now + timedelta(minutes=idle_minutes),
        last_seen_at=cur_now,
    )
    session.add(cs)
    await session.flush()
    return cs, raw_sid


async def authenticate_console_session(
    session: AsyncSession,
    *,
    raw_session_id: str,
    idle_minutes: int,
    now: datetime | None = None,
) -> tuple[Principal, ConsoleSession] | None:
    cur_now = now or datetime.now(UTC)
    sid_hash = sha256_hex(raw_session_id)
    cs = (
        await session.execute(select(ConsoleSession).where(ConsoleSession.session_hash == sid_hash))
    ).scalar_one_or_none()
    if cs is None or cs.revoked_at is not None:
        return None
    if cs.expires_at <= cur_now or (cur_now - cs.last_seen_at) > timedelta(minutes=idle_minutes):
        cs.revoked_at = cur_now
        await session.flush()
        return None
    if cs.api_key_id is None:
        cs.revoked_at = cur_now
        await session.flush()
        return None
    key_rec = await session.get(ApiKey, cs.api_key_id)
    if (
        key_rec is None
        or key_rec.revoked_at is not None
        or (key_rec.expires_at is not None and key_rec.expires_at <= cur_now)
    ):
        cs.revoked_at = cur_now
        await session.flush()
        return None
    principal = await session.get(Principal, cs.principal_id)
    if principal is None or principal.status != "ACTIVE":
        cs.revoked_at = cur_now
        await session.flush()
        return None
    cs.last_seen_at = cur_now
    cs.expires_at = cur_now + timedelta(minutes=idle_minutes)
    await session.flush()
    return principal, cs


async def bootstrap_admin(
    session: AsyncSession,
    *,
    pepper: str,
    name: str = "bootstrap-admin",
    force: bool = False,
) -> tuple[Principal, ApiKey, str]:
    """Create initial Platform Admin and one-time API key; refuse if one already exists unless force=True."""
    existing_count = (
        await session.execute(
            select(func.count())
            .select_from(Principal)
            .where(Principal.role == PrincipalRole.PLATFORM_ADMIN.value)
        )
    ).scalar_one()
    if existing_count > 0 and not force:
        raise AppError(
            ErrorCode.FORBIDDEN,
            "Platform Admin already exists; pass --force to bootstrap another",
        )
    admin = await create_principal(
        session,
        name=name,
        principal_type=PrincipalType.USER,
        role=PrincipalRole.PLATFORM_ADMIN,
    )
    key_rec, plaintext = await create_api_key(
        session,
        principal_id=admin.id,
        pepper=pepper,
        scopes=list(ALL_SCOPES),
        name="bootstrap-admin-key",
    )
    return admin, key_rec, plaintext
