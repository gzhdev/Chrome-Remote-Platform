"""Screenshot capture orchestration, single-use upload validation, authorized download, & retention."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from rbp_protocol import (
    ACTIVE_LEASE_STATES,
    CaptureState,
    ErrorCode,
    GetBrowserPayload,
    InstanceState,
    MessageType,
    PrincipalRole,
    ScreenshotPayload,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from rbp_control.audit.service import record_audit_event
from rbp_control.auth.authz import (
    authorize_capture,
    authorize_instance_access,
    get_administered_project_ids,
)
from rbp_control.auth.dependencies import AuthContext
from rbp_control.auth.keys import generate_opaque_token, hash_secret
from rbp_control.captures.storage import CaptureStore, generate_random_object_key
from rbp_control.config import ControlSettings
from rbp_control.db.models import BrowserInstance, BrowserProfile, Capture, Lease
from rbp_control.errors import AppError
from rbp_control.leases.service import is_lease_connectable
from rbp_control.metrics import CAPTURE_SECONDS, CAPTURE_TOTAL
from rbp_control.nodes.hub_client import HubClient

_background_capture_tasks: set[asyncio.Task[None]] = set()


async def list_instance_targets(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    instance_id: str,
    hub_client: HubClient,
) -> list[dict[str, Any]]:
    """Query active page targets on instance via GET_BROWSER(include_targets=True)."""
    inst = await authorize_instance_access(session, ctx, instance_id, require_admin=False)
    if inst.state not in {InstanceState.READY.value, InstanceState.BUSY.value}:
        raise AppError(
            ErrorCode.INVALID_STATE_TRANSITION,
            f"Cannot list targets for instance in state {inst.state}",
        )
    res = await hub_client.send_command(
        inst.node_id,
        command_type=MessageType.GET_BROWSER,
        payload=GetBrowserPayload(instance_id=inst.id, include_targets=True),
        request_id=f"targets-{inst.id}-{uuid.uuid4().hex[:8]}",
        deadline_seconds=8.0,
    )
    if not res.ok:
        raise AppError(
            res.error_code or ErrorCode.CDP_UNHEALTHY,
            res.error_message or "Failed retrieving browser targets",
        )
    raw_targets = res.data.get("targets") or []
    return [
        {
            "target_id": str(t.get("id", "")),
            "type": str(t.get("type", "page")),
            "title": str(t.get("title", "")),
            "url": str(t.get("url", "")),
            "attached": bool(t.get("attached", False)),
        }
        for t in raw_targets
        if isinstance(t, dict)
    ]


async def create_screenshot_capture(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    instance_id: str,
    target_id: str,
    full_page: bool,
    max_height_px: int,
    fmt: str,
    settings: ControlSettings,
    hub_client: HubClient,
    db_engine: AsyncEngine | None,
    request_id: str,
    source_ip: str | None = None,
    now: datetime | None = None,
) -> tuple[int, Capture]:
    """Create capture row, send SCREENSHOT command, and wait up to sync_wait_seconds."""
    if fmt.lower() != "png":
        raise AppError(ErrorCode.VALIDATION_FAILED, f"Unsupported format {fmt!r}; V1 supports 'png'")
    if max_height_px < 1 or max_height_px > 16384:
        raise AppError(ErrorCode.VALIDATION_FAILED, "max_height_px must be between 1 and 16384")

    inst = (
        await session.execute(
            select(BrowserInstance)
            .where(BrowserInstance.id == instance_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if inst is None:
        raise AppError(ErrorCode.NOT_FOUND, "Instance not found")

    cur_now = now or datetime.now(UTC)
    profile = await session.get(BrowserProfile, inst.profile_id)
    active_states = [s.value for s in ACTIVE_LEASE_STATES]
    active_lease = (
        await session.execute(
            select(Lease)
            .where(Lease.instance_id == inst.id, Lease.state.in_(active_states))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    # Authorize strictly against the SAME lease & instance generation snapshot written to Capture,
    # using the same grace-deadline check as the CDP gateway.
    # Only Platform Admin or Project Admin of THIS profile's project may skip the lease-owner check.
    lease_connectable = active_lease is not None and is_lease_connectable(
        active_lease,
        now=cur_now,
        reconnect_grace_seconds=settings.lease.reconnect_grace_seconds,
    )
    is_instance_admin = ctx.role == PrincipalRole.PLATFORM_ADMIN
    if (
        not is_instance_admin
        and ctx.role == PrincipalRole.PROJECT_ADMIN
        and profile is not None
        and profile.project_id is not None
    ):
        admin_pids = await get_administered_project_ids(session, ctx.principal.id)
        is_instance_admin = profile.project_id in admin_pids

    if not is_instance_admin and (
        not lease_connectable
        or active_lease is None
        or active_lease.principal_id != ctx.principal.id
    ):
        raise AppError(ErrorCode.NOT_FOUND, "Instance not found")

    if inst.state not in {InstanceState.READY.value, InstanceState.BUSY.value}:
        raise AppError(
            ErrorCode.INVALID_STATE_TRANSITION,
            f"Cannot screenshot instance in state {inst.state}",
        )

    bound_lease = active_lease if lease_connectable else None
    capture_id = str(uuid.uuid4())
    raw_token, token_hash = generate_opaque_token(settings.auth.server_pepper)
    upload_url = (
        f"{settings.service.public_base_url.rstrip('/')}/api/v1/internal/captures/{capture_id}/upload"
    )
    cap = Capture(
        id=capture_id,
        instance_id=inst.id,
        target_id=target_id,
        lease_id=bound_lease.id if bound_lease else None,
        lease_epoch=bound_lease.lease_epoch if bound_lease else None,
        instance_generation=inst.generation,
        requester_id=ctx.principal.id,
        project_id=profile.project_id if profile else None,
        upload_token_hash=token_hash,
        upload_token_expires_at=cur_now + timedelta(seconds=settings.capture.upload_token_ttl_seconds),
        format="png",
        state=CaptureState.PENDING.value,
        expires_at=cur_now + timedelta(days=settings.retention.capture_days),
        created_at=cur_now,
    )
    session.add(cap)
    await session.flush()

    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="capture.request",
        resource_type="capture",
        resource_id=capture_id,
        project_id=cap.project_id,
        result="success",
        request_id=request_id,
        source_ip=source_ip,
        metadata={"instance_id": inst.id, "target_id": target_id, "full_page": full_page},
    )
    await session.commit()

    payload = ScreenshotPayload(
        capture_id=capture_id,
        instance_id=inst.id,
        target_id=target_id,
        upload_token=raw_token,
        upload_url=upload_url,
        full_page=full_page,
        max_height_px=max_height_px,
        timeout_seconds=settings.capture.capture_timeout_seconds,
        lease_epoch=cap.lease_epoch,
        instance_generation=cap.instance_generation,
    )

    async def _send_screenshot_cmd() -> Any:
        try:
            res = await hub_client.send_command(
                inst.node_id,
                command_type=MessageType.SCREENSHOT,
                payload=payload,
                request_id=f"shot-{capture_id}",
                deadline_seconds=float(settings.capture.capture_timeout_seconds + 10),
            )
            if not res.ok:
                factory = (
                    async_sessionmaker(db_engine, expire_on_commit=False) if db_engine else None
                )
                if factory is not None:
                    async with factory() as bg_s:
                        await bg_s.execute(
                            update(Capture)
                            .where(
                                Capture.id == capture_id,
                                Capture.state == CaptureState.PENDING.value,
                            )
                            .values(
                                state=CaptureState.FAILED.value,
                                error_code=(res.error_code or ErrorCode.CDP_UNHEALTHY).value,
                            )
                        )
                        await bg_s.commit()
            return res
        except AppError as exc:
            if db_engine is not None:
                factory = async_sessionmaker(db_engine, expire_on_commit=False)
                async with factory() as bg_s:
                    await bg_s.execute(
                        update(Capture)
                        .where(Capture.id == capture_id, Capture.state == CaptureState.PENDING.value)
                        .values(state=CaptureState.FAILED.value, error_code=exc.code.value)
                    )
                    await bg_s.commit()
            return None

    cmd_task = asyncio.create_task(_send_screenshot_cmd(), name=f"cap-{capture_id}")
    _background_capture_tasks.add(cmd_task)
    cmd_task.add_done_callback(_background_capture_tasks.discard)

    sync_wait = float(settings.capture.sync_wait_seconds)
    try:
        await asyncio.wait_for(asyncio.shield(cmd_task), timeout=sync_wait)
    except TimeoutError:
        refreshed = await session.get(Capture, capture_id)
        return 202, refreshed or cap

    session.expire_all()
    refreshed = await session.get(Capture, capture_id)
    assert refreshed is not None
    if refreshed.state == CaptureState.PENDING.value:
        # Command completed cleanly; allow brief settle if upload commit is just finishing
        for _ in range(10):
            await asyncio.sleep(0.05)
            session.expire_all()
            refreshed = await session.get(Capture, capture_id)
            assert refreshed is not None
            if refreshed.state != CaptureState.PENDING.value:
                break
    return (200 if refreshed.state != CaptureState.PENDING.value else 202), refreshed


async def handle_capture_upload(
    session: AsyncSession,
    *,
    capture_id: str,
    upload_token: str | None,
    body: bytes,
    declared_sha256: str | None,
    width: int | None,
    height: int | None,
    truncated: bool,
    max_upload_mb: int,
    capture_store: CaptureStore,
    pepper: str,
    reconnect_grace_seconds: int = 60,
    now: datetime | None = None,
) -> Capture:
    """Validate single-use upload token, payload size, and SHA-256 integrity, then persist object."""
    if not upload_token:
        raise AppError(ErrorCode.UNAUTHENTICATED, "Missing X-Upload-Token")

    max_bytes = max_upload_mb * 1024 * 1024
    if len(body) > max_bytes:
        raise AppError(
            ErrorCode.MESSAGE_TOO_LARGE,
            f"Upload size {len(body)} exceeds max {max_bytes} bytes",
        )

    cur_now = now or datetime.now(UTC)
    token_hash = hash_secret(pepper, upload_token)
    cap = (
        await session.execute(
            update(Capture)
            .where(
                Capture.id == capture_id,
                Capture.state == CaptureState.PENDING.value,
                Capture.upload_token_hash == token_hash,
                Capture.upload_token_consumed_at.is_(None),
                Capture.upload_token_expires_at > cur_now,
            )
            .values(upload_token_consumed_at=cur_now)
            .returning(Capture)
        )
    ).scalar_one_or_none()
    if cap is None:
        raise AppError(
            ErrorCode.UNAUTHENTICATED,
            "Invalid, expired, or already-used capture upload token",
        )

    # Verify instance generation & lease epoch still match the authorized context
    inst = await session.get(BrowserInstance, cap.instance_id)
    terminal_states = {
        InstanceState.STOPPING.value,
        InstanceState.STOPPED.value,
        InstanceState.FAILED.value,
    }
    if cap.instance_generation is not None and (
        inst is None
        or inst.generation != cap.instance_generation
        or inst.state in terminal_states
    ):
        cap.state = CaptureState.FAILED.value
        cap.error_code = ErrorCode.STALE_EPOCH.value
        await session.commit()
        raise AppError(ErrorCode.STALE_EPOCH, "Capture instance generation changed before upload")

    if cap.lease_id is not None:
        lease = await session.get(Lease, cap.lease_id)
        if (
            lease is None
            or not is_lease_connectable(
                lease,
                now=cur_now,
                reconnect_grace_seconds=reconnect_grace_seconds,
            )
            or (cap.lease_epoch is not None and lease.lease_epoch != cap.lease_epoch)
            or (
                inst is not None
                and cap.lease_epoch is not None
                and inst.fenced_epoch >= cap.lease_epoch
            )
        ):
            cap.state = CaptureState.FAILED.value
            cap.error_code = ErrorCode.STALE_EPOCH.value
            await session.commit()
            raise AppError(ErrorCode.STALE_EPOCH, "Capture lease expired or fenced before upload")

    actual_sha = hashlib.sha256(body).hexdigest()
    if declared_sha256 and declared_sha256.lower() != actual_sha.lower():
        cap.state = CaptureState.FAILED.value
        cap.error_code = ErrorCode.VALIDATION_FAILED.value
        await session.commit()
        raise AppError(ErrorCode.VALIDATION_FAILED, "Capture SHA-256 checksum mismatch")

    object_key = generate_random_object_key()
    await capture_store.save_bytes(object_key, body)

    cap.object_key = object_key
    cap.sha256 = actual_sha
    cap.size_bytes = len(body)
    cap.width = width
    cap.height = height
    cap.truncated = truncated
    cap.state = CaptureState.COMPLETED.value
    cap.captured_at = cur_now
    CAPTURE_TOTAL.labels(outcome="completed").inc()
    created_aware = cap.created_at.replace(tzinfo=UTC) if cap.created_at.tzinfo is None else cap.created_at
    CAPTURE_SECONDS.observe(max(0.0, (cur_now - created_aware).total_seconds()))
    await session.commit()
    return cap


async def fetch_capture_meta(
    session: AsyncSession, ctx: AuthContext, *, capture_id: str
) -> Capture:
    cap = await authorize_capture(session, ctx, capture_id)
    if cap.state == CaptureState.EXPIRED.value:
        raise AppError(ErrorCode.NOT_FOUND, "Capture expired")
    if cap.state == CaptureState.PENDING.value and cap.upload_token_expires_at is not None:
        exp_aw = (
            cap.upload_token_expires_at.replace(tzinfo=UTC)
            if cap.upload_token_expires_at.tzinfo is None
            else cap.upload_token_expires_at.astimezone(UTC)
        )
        cur_now = datetime.now(UTC)
        if exp_aw <= cur_now:
            await session.execute(
                update(Capture)
                .where(
                    Capture.id == cap.id,
                    Capture.state == CaptureState.PENDING.value,
                    Capture.upload_token_expires_at <= cur_now,
                )
                .values(
                    state=CaptureState.FAILED.value,
                    error_code=ErrorCode.CAPTURE_TIMEOUT.value,
                )
            )
            await session.commit()
            fresh = (
                await session.execute(
                    select(Capture)
                    .where(Capture.id == cap.id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if fresh is None or fresh.state == CaptureState.EXPIRED.value:
                raise AppError(ErrorCode.NOT_FOUND, "Capture expired")
            cap = fresh
    return cap


async def fetch_capture_binary(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    capture_id: str,
    capture_store: CaptureStore,
    request_id: str,
    source_ip: str | None = None,
) -> tuple[Capture, bytes]:
    cap = await authorize_capture(session, ctx, capture_id)
    if cap.state != CaptureState.COMPLETED.value or not cap.object_key:
        raise AppError(ErrorCode.NOT_FOUND, "Capture binary not available")
    data = await capture_store.read_bytes(cap.object_key)
    if data is None:
        raise AppError(ErrorCode.NOT_FOUND, "Capture file missing or expired")

    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="capture.download",
        resource_type="capture",
        resource_id=cap.id,
        project_id=cap.project_id,
        result="success",
        request_id=request_id,
        source_ip=source_ip,
    )
    await session.commit()
    return cap, data


async def delete_capture(
    session: AsyncSession,
    ctx: AuthContext,
    *,
    capture_id: str,
    capture_store: CaptureStore,
    request_id: str,
    source_ip: str | None = None,
) -> Capture:
    await authorize_capture(session, ctx, capture_id)
    cap = (
        await session.execute(
            select(Capture)
            .where(Capture.id == capture_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if cap is None:
        raise AppError(ErrorCode.NOT_FOUND, "Capture not found")
    cur_now = datetime.now(UTC)
    if cap.upload_token_consumed_at is None:
        cap.upload_token_consumed_at = cur_now
    if cap.object_key:
        try:
            await capture_store.delete_object(cap.object_key)
            cap.object_key = None
        except Exception:
            # Preserve object_key so retention cleanup retries deletion once storage recovers
            pass
    cap.state = CaptureState.EXPIRED.value
    await record_audit_event(
        session,
        actor_type="principal",
        actor_id=ctx.principal.id,
        action="capture.delete",
        resource_type="capture",
        resource_id=cap.id,
        project_id=cap.project_id,
        result="success",
        request_id=request_id,
        source_ip=source_ip,
    )
    await session.commit()
    return cap


async def purge_expired_captures(
    session: AsyncSession,
    *,
    capture_store: CaptureStore,
    now: datetime | None = None,
) -> int:
    """Fail orphaned PENDING captures, delete files, and expire captures past expires_at."""
    cur_now = now or datetime.now(UTC)
    # 1) Atomically mark orphaned PENDING captures whose upload token has already expired as FAILED
    #    using a conditional UPDATE so concurrent COMPLETED/EXPIRED transitions are never overwritten.
    timed_out_ids = list(
        (
            await session.execute(
                update(Capture)
                .where(
                    Capture.state == CaptureState.PENDING.value,
                    Capture.upload_token_expires_at <= cur_now,
                )
                .values(
                    state=CaptureState.FAILED.value,
                    error_code=ErrorCode.CAPTURE_TIMEOUT.value,
                )
                .returning(Capture.id)
            )
        )
        .scalars()
        .all()
    )
    if timed_out_ids:
        await session.execute(
            select(Capture)
            .where(Capture.id.in_(timed_out_ids))
            .execution_options(populate_existing=True)
        )

    # 2) Expire captures past expires_at AND retry object deletion for EXPIRED rows with object_key
    rows = (
        await session.execute(
            select(Capture)
            .where(
                (
                    (Capture.state != CaptureState.EXPIRED.value)
                    & (Capture.expires_at <= cur_now)
                )
                | (
                    (Capture.state == CaptureState.EXPIRED.value)
                    & Capture.object_key.is_not(None)
                )
            )
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    count = 0
    for cap in rows:
        was_not_expired = cap.state != CaptureState.EXPIRED.value
        if cap.upload_token_consumed_at is None:
            cap.upload_token_consumed_at = cur_now
        if cap.object_key:
            try:
                await capture_store.delete_object(cap.object_key)
                cap.object_key = None
            except Exception:
                # Keep object_key intact so a later retention pass retries deletion
                pass
        cap.state = CaptureState.EXPIRED.value
        if was_not_expired or cap.object_key is None:
            count += 1
    if count > 0:
        await record_audit_event(
            session,
            actor_type="system",
            actor_id="retention_cleaner",
            action="capture.purge",
            resource_type="captures",
            resource_id="retention",
            result="success",
            request_id="capture-retention",
            metadata={"expired_count": count},
            occurred_at=cur_now,
        )
    await session.commit()
    return count
