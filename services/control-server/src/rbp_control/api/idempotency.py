"""Atomic Idempotency-Key reservation, replay, and payload-mismatch enforcement."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Request, Response
from rbp_protocol import ErrorCode
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.db.models import IdempotencyRecord
from rbp_control.errors import AppError

IN_PROGRESS_HEARTBEAT_INTERVAL_SECONDS = 5.0
IN_PROGRESS_HEARTBEAT_STALE_SECONDS = 30.0


def hash_request_payload(method: str, path: str, body_obj: Any) -> str:
    """Compute canonical SHA-256 hash over HTTP method, path, and JSON body."""
    canonical = json.dumps(
        {"method": method.upper(), "path": path, "body": body_obj},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def check_idempotency(
    session: AsyncSession,
    *,
    principal_id: str,
    key: str,
    request_hash: str,
    now: datetime | None = None,
) -> tuple[int, dict[str, Any]] | None:
    """Return cached (status_code, response_json) on match, or raise 422 on payload mismatch."""
    cur_now = now or datetime.now(UTC)
    stmt = select(IdempotencyRecord).where(
        IdempotencyRecord.principal_id == principal_id,
        IdempotencyRecord.key == key,
    )
    rec = (await session.execute(stmt)).scalar_one_or_none()
    if rec is None:
        return None
    if rec.expires_at <= cur_now:
        await session.delete(rec)
        await session.flush()
        return None
    if rec.request_hash != request_hash:
        raise AppError(
            ErrorCode.IDEMPOTENCY_KEY_REUSED,
            "Idempotency-Key was already used with a different request payload",
            retryable=False,
        )
    if rec.status_code == 0:
        return None
    return rec.status_code, rec.response_json


async def store_idempotency(
    session: AsyncSession,
    *,
    principal_id: str,
    key: str,
    method: str,
    path: str,
    request_hash: str,
    status_code: int,
    response_json: dict[str, Any],
    retention_hours: int = 24,
    now: datetime | None = None,
) -> None:
    """Persist an idempotency record for retention_hours."""
    cur_now = now or datetime.now(UTC)
    stmt = (
        pg_insert(IdempotencyRecord)
        .values(
            principal_id=principal_id,
            key=key,
            method=method.upper(),
            path=path,
            request_hash=request_hash,
            status_code=status_code,
            response_json=response_json,
            created_at=cur_now,
            expires_at=cur_now + timedelta(hours=retention_hours),
        )
        .on_conflict_do_update(
            index_elements=["principal_id", "key"],
            set_={
                "status_code": status_code,
                "response_json": response_json,
                "expires_at": cur_now + timedelta(hours=retention_hours),
            },
        )
    )
    await session.execute(stmt)
    await session.flush()


def _is_stale_in_progress(existing: IdempotencyRecord, cur_now: datetime) -> bool:
    """Only treat status_code=0 as stale when heartbeat (or fallback clock) expired."""
    wall_now = datetime.now(UTC)
    hb_raw = (
        existing.response_json.get("heartbeat_at")
        if isinstance(existing.response_json, dict)
        else None
    )
    if isinstance(hb_raw, str):
        try:
            hb_dt = datetime.fromisoformat(hb_raw)
            if hb_dt.tzinfo is None:
                hb_dt = hb_dt.replace(tzinfo=UTC)
            return (wall_now - hb_dt).total_seconds() >= IN_PROGRESS_HEARTBEAT_STALE_SECONDS
        except ValueError:
            pass
    created = existing.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return (cur_now - created).total_seconds() >= 300.0


async def _try_reserve_slot(
    session: AsyncSession,
    *,
    principal_id: str,
    key: str,
    method: str,
    path: str,
    request_hash: str,
    claim_token: str,
    retention_hours: int,
    cur_now: datetime,
) -> tuple[bool, IdempotencyRecord | None]:
    # Clean completed expired records
    await session.execute(
        delete(IdempotencyRecord).where(
            IdempotencyRecord.principal_id == principal_id,
            IdempotencyRecord.key == key,
            IdempotencyRecord.status_code > 0,
            IdempotencyRecord.expires_at <= cur_now,
        )
    )
    ins = (
        pg_insert(IdempotencyRecord)
        .values(
            principal_id=principal_id,
            key=key,
            method=method.upper(),
            path=path,
            request_hash=request_hash,
            status_code=0,
            response_json={
                "_in_progress": True,
                "claim_token": claim_token,
                "heartbeat_at": datetime.now(UTC).isoformat(),
            },
            created_at=cur_now,
            expires_at=cur_now + timedelta(hours=retention_hours),
        )
        .on_conflict_do_nothing(index_elements=["principal_id", "key"])
        .returning(IdempotencyRecord.key)
    )
    inserted = (await session.execute(ins)).scalar_one_or_none()
    if inserted is not None:
        return True, None
    existing = (
        await session.execute(
            select(IdempotencyRecord).where(
                IdempotencyRecord.principal_id == principal_id,
                IdempotencyRecord.key == key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None and existing.status_code == 0 and _is_stale_in_progress(existing, cur_now):
        # Delete only if unchanged (nobody heartbeated or completed in the meantime)
        deleted = (
            await session.execute(
                delete(IdempotencyRecord)
                .where(
                    IdempotencyRecord.principal_id == principal_id,
                    IdempotencyRecord.key == key,
                    IdempotencyRecord.status_code == 0,
                    IdempotencyRecord.response_json == existing.response_json,
                )
                .returning(IdempotencyRecord.key)
            )
        ).scalar_one_or_none()
        if deleted is not None:
            return False, None
    return False, existing


async def _finalize_idempotency_commit(
    sess: AsyncSession,
    *,
    owner_match: tuple[Any, ...],
    principal_id: str,
    idempotency_key: str,
    req_hash: str,
    status_code: int,
    stored_obj: dict[str, Any],
    resp_obj: dict[str, Any],
    response: Response,
    on_replay: Callable[[int, dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]] | None,
    on_superseded: Callable[[AsyncSession], Awaitable[None]] | None,
) -> dict[str, Any]:
    claimed_key = (
        await sess.execute(
            update(IdempotencyRecord)
            .where(*owner_match)
            .values(status_code=status_code, response_json=stored_obj)
            .returning(IdempotencyRecord.key)
        )
    ).scalar_one_or_none()
    if claimed_key is None:
        await sess.rollback()
        if on_superseded is not None:
            await on_superseded(sess)
        superseded = (
            await sess.execute(
                select(IdempotencyRecord).where(
                    IdempotencyRecord.principal_id == principal_id,
                    IdempotencyRecord.key == idempotency_key,
                )
            )
        ).scalar_one_or_none()
        if (
            superseded is not None
            and superseded.request_hash == req_hash
            and superseded.status_code > 0
        ):
            if on_replay is not None:
                replay_code, replay_obj = await on_replay(
                    superseded.status_code, dict(superseded.response_json)
                )
                response.status_code = replay_code
                return replay_obj
            response.status_code = superseded.status_code
            return superseded.response_json
        raise AppError(
            ErrorCode.LEASE_CONFLICT,
            "Idempotency reservation was superseded before commit",
            retryable=True,
        )
    await sess.commit()
    response.status_code = status_code
    return resp_obj


async def execute_idempotent(
    request: Request,
    response: Response,
    *,
    session: AsyncSession,
    principal_id: str,
    idempotency_key: str | None,
    method: str,
    path: str,
    body_obj: Any,
    retention_hours: int,
    now: datetime | None,
    fn: Callable[[], Awaitable[tuple[int, dict[str, Any]]]],
    commit_in_caller_session: bool = False,
    redact_for_storage: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    on_replay: Callable[[int, dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]] | None = None,
    on_superseded: Callable[[AsyncSession], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Atomically reserve Idempotency-Key with a claim token, replay duplicates, reject mismatches."""
    if not idempotency_key:
        status_code, obj = await fn()
        response.status_code = status_code
        return obj

    cur_now = now or datetime.now(UTC)
    req_hash = hash_request_payload(method, path, body_obj)
    claim_token = str(uuid.uuid4())
    factory = getattr(request.app.state, "session_factory", None)

    wait_deadline = time.monotonic() + 35.0
    owned = False
    while True:
        if factory is not None:
            async with factory() as idemp_sess:
                reserved, existing = await _try_reserve_slot(
                    idemp_sess,
                    principal_id=principal_id,
                    key=idempotency_key,
                    method=method,
                    path=path,
                    request_hash=req_hash,
                    claim_token=claim_token,
                    retention_hours=retention_hours,
                    cur_now=cur_now,
                )
                await idemp_sess.commit()
        else:
            reserved, existing = await _try_reserve_slot(
                session,
                principal_id=principal_id,
                key=idempotency_key,
                method=method,
                path=path,
                request_hash=req_hash,
                claim_token=claim_token,
                retention_hours=retention_hours,
                cur_now=cur_now,
            )
            await session.commit()

        if reserved:
            owned = True
            break
        if existing is None:
            # Concurrent deleter removed expired/crashed placeholder; retry reserve immediately
            continue
        if existing.request_hash != req_hash:
            raise AppError(
                ErrorCode.IDEMPOTENCY_KEY_REUSED,
                "Idempotency-Key was already used with a different request payload",
                retryable=False,
            )
        if existing.status_code > 0:
            if on_replay is not None:
                replay_code, replay_obj = await on_replay(
                    existing.status_code, dict(existing.response_json)
                )
                response.status_code = replay_code
                return replay_obj
            response.status_code = existing.status_code
            return existing.response_json
        if time.monotonic() >= wait_deadline:
            raise AppError(
                ErrorCode.LEASE_CONFLICT,
                "Concurrent request with same Idempotency-Key still in progress",
                retryable=True,
            )
        await asyncio.sleep(0.05)

    assert owned
    owner_match = (
        IdempotencyRecord.principal_id == principal_id,
        IdempotencyRecord.key == idempotency_key,
        IdempotencyRecord.status_code == 0,
        IdempotencyRecord.response_json["claim_token"].as_string() == claim_token,
    )

    async def _heartbeat_loop() -> None:
        assert factory is not None
        while True:
            await asyncio.sleep(IN_PROGRESS_HEARTBEAT_INTERVAL_SECONDS)
            try:
                async with factory() as hb_sess:
                    kept = (
                        await hb_sess.execute(
                            update(IdempotencyRecord)
                            .where(*owner_match)
                            .values(
                                response_json={
                                    "_in_progress": True,
                                    "claim_token": claim_token,
                                    "heartbeat_at": datetime.now(UTC).isoformat(),
                                }
                            )
                            .returning(IdempotencyRecord.key)
                        )
                    ).scalar_one_or_none()
                    await hb_sess.commit()
                    if kept is None:
                        return
            except Exception:
                pass

    hb_task = (
        asyncio.create_task(_heartbeat_loop(), name=f"idemp-hb-{idempotency_key}")
        if factory is not None
        else None
    )
    try:
        status_code, resp_obj = await fn()
    except Exception:
        if hb_task is not None:
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task
        if factory is not None:
            with contextlib.suppress(Exception):
                await session.rollback()
            async with factory() as rel_sess:
                await rel_sess.execute(delete(IdempotencyRecord).where(*owner_match))
                await rel_sess.commit()
        else:
            await session.rollback()
            await session.execute(delete(IdempotencyRecord).where(*owner_match))
            await session.commit()
        raise
    finally:
        if hb_task is not None and not hb_task.done():
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task

    stored_obj = redact_for_storage(dict(resp_obj)) if redact_for_storage is not None else resp_obj
    target_sess = session if (commit_in_caller_session or factory is None) else None
    if target_sess is not None:
        return await _finalize_idempotency_commit(
            target_sess,
            owner_match=owner_match,
            principal_id=principal_id,
            idempotency_key=idempotency_key,
            req_hash=req_hash,
            status_code=status_code,
            stored_obj=stored_obj,
            resp_obj=resp_obj,
            response=response,
            on_replay=on_replay,
            on_superseded=on_superseded,
        )
    assert factory is not None
    async with factory() as done_sess:
        return await _finalize_idempotency_commit(
            done_sess,
            owner_match=owner_match,
            principal_id=principal_id,
            idempotency_key=idempotency_key,
            req_hash=req_hash,
            status_code=status_code,
            stored_obj=stored_obj,
            resp_obj=resp_obj,
            response=response,
            on_replay=on_replay,
            on_superseded=on_superseded,
        )
