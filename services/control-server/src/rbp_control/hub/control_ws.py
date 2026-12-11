"""rbp-hub control WebSocket endpoint (/ws/v1/nodes/control) and internal RPC routes."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, timedelta
from typing import Any

import structlog
from fastapi import APIRouter, Depends, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from rbp_protocol import (
    CommandResultPayload,
    ErrorCode,
    ErrorPayload,
    HeartbeatAckPayload,
    HeartbeatPayload,
    InstanceEventPayload,
    LeaseState,
    MessageType,
    NodeHelloPayload,
    NodeSnapshotPayload,
    NodeWelcomePayload,
    ProtocolError,
    RotateCredentialPayload,
    StopBrowserPayload,
    build_envelope,
    decode_control_message,
    encode_control_message,
)
from sqlalchemy import select, update

from rbp_control.auth.keys import hash_secret
from rbp_control.config import ControlSettings
from rbp_control.db.models import BrowserInstance, Lease
from rbp_control.errors import AppError
from rbp_control.events import notify_event
from rbp_control.hub.registry import NodeConnectionRegistry
from rbp_control.internal_auth import require_internal_token
from rbp_control.metrics import (
    CONTROL_AUTH_FAILURES,
    CONTROL_HANDSHAKE_TIMEOUTS,
    CONTROL_TLS_ERRORS,
)
from rbp_control.nodes.service import (
    OrphanStopDirective,
    authenticate_node_credential,
    begin_node_connection,
    reconcile_node_snapshot,
    rotate_node_credential,
    update_node_heartbeat,
    verify_node_connection_active,
)

log = structlog.get_logger("rbp_control.hub.control_ws")

ws_router = APIRouter(tags=["hub-control"])
internal_nodes_router = APIRouter(
    prefix="/internal/v1",
    dependencies=[Depends(require_internal_token)],
    tags=["internal"],
)


def record_control_tls_error(*, reason: str, source_ip: str | None = None) -> None:
    """Record a control-channel TLS/transport handshake error."""
    CONTROL_TLS_ERRORS.inc()
    log.warning("control_tls_failure", reason=reason, source_ip=source_ip)


def _get_registry(request_or_ws: Request | WebSocket) -> NodeConnectionRegistry:
    reg: NodeConnectionRegistry = request_or_ws.app.state.hub_registry
    return reg


async def _send_error(
    websocket: WebSocket,
    *,
    node_id: str,
    connection_epoch: int,
    code: ErrorCode,
    message: str,
    request_id: str = "control",
) -> None:
    env = build_envelope(
        MessageType.ERROR,
        node_id=node_id,
        connection_epoch=connection_epoch,
        request_id=request_id,
        payload=ErrorPayload(code=code, message=message),
    )
    with contextlib.suppress(Exception):
        await websocket.send_text(encode_control_message(env))


async def _dispatch_orphan_stops(
    registry: NodeConnectionRegistry,
    *,
    node_id: str,
    orphans: list[OrphanStopDirective],
) -> None:
    for orphan in orphans:
        try:
            await registry.send_command(
                node_id=node_id,
                command_type=MessageType.STOP_BROWSER,
                payload=StopBrowserPayload(
                    instance_id=orphan.instance_id,
                    profile_id=orphan.profile_id,
                    generation=orphan.generation,
                    reason="orphan_reconciliation",
                    delete_profile_dir=orphan.delete_profile_dir,
                ),
                request_id=f"orphan-stop-{orphan.instance_id}",
                deadline_seconds=15.0,
            )
        except Exception as exc:
            log.warning(
                "orphan_stop_dispatch_failed",
                node_id=node_id,
                instance_id=orphan.instance_id,
                error=str(exc),
            )


@ws_router.websocket("/ws/v1/nodes/control")
async def node_control_websocket(websocket: WebSocket) -> None:
    """Worker control-plane WebSocket endpoint."""
    cfg: ControlSettings = websocket.app.state.settings
    factory = websocket.app.state.session_factory
    registry = _get_registry(websocket)

    auth_hdr = websocket.headers.get("authorization")
    if not auth_hdr or not auth_hdr.startswith("Bearer "):
        CONTROL_AUTH_FAILURES.labels(reason="missing_token").inc()
        log.warning("control_auth_rejected", reason="missing_token")
        await websocket.close(code=4401, reason="missing_token")
        return

    token = auth_hdr.removeprefix("Bearer ").strip()
    auth_cred_hash = hash_secret(cfg.auth.server_pepper, token)
    async with factory() as session:
        node, fail_reason = await authenticate_node_credential(
            session,
            token=token,
            pepper=cfg.auth.server_pepper,
            now=registry.clock(),
        )
    if node is None:
        reason = fail_reason or "invalid_token"
        CONTROL_AUTH_FAILURES.labels(reason=reason).inc()
        log.warning("control_auth_rejected", reason=reason)
        await websocket.close(code=4401, reason=reason)
        return

    node_id = node.id
    await websocket.accept()
    epoch = 0
    registered = False
    orphan_tasks: list[asyncio.Task[None]] = []
    bg_tasks: set[asyncio.Task[None]] = set()
    inst_locks: dict[str, asyncio.Lock] = {}
    rotate_lock = asyncio.Lock()
    active_cred_hash = auth_cred_hash

    def _spawn_bg(coro: Any, *, name: str) -> None:
        task = asyncio.create_task(coro, name=name)
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)

    try:
        # 1) Wait for NODE_HELLO within handshake timeout
        try:
            raw_hello = await asyncio.wait_for(
                websocket.receive_text(),
                timeout=registry.handshake_timeout_seconds,
            )
        except TimeoutError:
            CONTROL_HANDSHAKE_TIMEOUTS.inc()
            log.warning("control_handshake_timeout", node_id=node_id, stage="NODE_HELLO")
            await _send_error(
                websocket,
                node_id=node_id,
                connection_epoch=0,
                code=ErrorCode.HANDSHAKE_INCOMPLETE,
                message="Timed out waiting for NODE_HELLO",
            )
            await websocket.close(code=4408, reason="handshake_timeout")
            return

        try:
            hello_env, hello_payload = decode_control_message(raw_hello)
        except ProtocolError as exc:
            log.warning("control_protocol_error", node_id=node_id, code=exc.code.value, error=str(exc))
            await _send_error(
                websocket,
                node_id=node_id,
                connection_epoch=0,
                code=exc.code,
                message=str(exc),
            )
            await websocket.close(code=1008, reason=exc.code.value)
            return

        if hello_env.type != MessageType.NODE_HELLO or not isinstance(hello_payload, NodeHelloPayload):
            await _send_error(
                websocket,
                node_id=node_id,
                connection_epoch=0,
                code=ErrorCode.HANDSHAKE_INCOMPLETE,
                message=f"Expected NODE_HELLO first, got {hello_env.type.value}",
                request_id=hello_env.request_id,
            )
            await websocket.close(code=1008, reason="handshake_incomplete")
            return

        try:
            async with factory() as session:
                updated_node = await begin_node_connection(
                    session,
                    node_id=node_id,
                    hello=hello_payload,
                    credential_hash=auth_cred_hash,
                    now=registry.clock(),
                )
                epoch = updated_node.connection_epoch
                await session.commit()
        except AppError as exc:
            CONTROL_AUTH_FAILURES.labels(reason=exc.message).inc()
            log.warning("control_handshake_auth_rejected", node_id=node_id, reason=exc.message)
            await websocket.close(code=4401, reason=exc.message)
            return

        conn = await registry.register(
            node_id=node_id,
            connection_epoch=epoch,
            websocket=websocket,
        )
        registered = True

        # Re-verify epoch & credential AFTER registering in hub registry so a revocation
        # committed between begin_node_connection() and register() cannot slip through.
        try:
            async with factory() as session:
                await verify_node_connection_active(
                    session,
                    node_id=node_id,
                    expected_connection_epoch=epoch,
                    credential_hash=active_cred_hash,
                    now=registry.clock(),
                )
        except AppError as exc:
            CONTROL_AUTH_FAILURES.labels(reason=exc.message).inc()
            log.warning("control_post_register_auth_rejected", node_id=node_id, reason=exc.message)
            await websocket.close(code=4401, reason=exc.message)
            return

        # 2) Send NODE_WELCOME
        welcome = build_envelope(
            MessageType.NODE_WELCOME,
            node_id=node_id,
            connection_epoch=epoch,
            request_id=hello_env.request_id,
            payload=NodeWelcomePayload(
                assigned_node_id=node_id,
                connection_epoch=epoch,
                heartbeat_interval_seconds=cfg.node.heartbeat_interval_seconds,
                offline_after_seconds=cfg.node.offline_after_seconds,
                server_time=registry.clock(),
            ),
        )
        await conn.send_envelope(welcome)

        # 3) Wait for NODE_SNAPSHOT before accepting commands/heartbeats
        try:
            raw_snap = await asyncio.wait_for(
                websocket.receive_text(),
                timeout=registry.handshake_timeout_seconds,
            )
        except TimeoutError:
            CONTROL_HANDSHAKE_TIMEOUTS.inc()
            log.warning("control_handshake_timeout", node_id=node_id, stage="NODE_SNAPSHOT")
            await _send_error(
                websocket,
                node_id=node_id,
                connection_epoch=epoch,
                code=ErrorCode.HANDSHAKE_INCOMPLETE,
                message="Timed out waiting for NODE_SNAPSHOT",
            )
            await websocket.close(code=4408, reason="handshake_timeout")
            return

        try:
            snap_env, snap_payload = decode_control_message(raw_snap)
        except ProtocolError as exc:
            log.warning("control_protocol_error", node_id=node_id, code=exc.code.value, error=str(exc))
            await _send_error(
                websocket,
                node_id=node_id,
                connection_epoch=epoch,
                code=exc.code,
                message=str(exc),
            )
            await websocket.close(code=1008, reason=exc.code.value)
            return

        if snap_env.type != MessageType.NODE_SNAPSHOT or not isinstance(snap_payload, NodeSnapshotPayload):
            await _send_error(
                websocket,
                node_id=node_id,
                connection_epoch=epoch,
                code=ErrorCode.HANDSHAKE_INCOMPLETE,
                message=f"Expected NODE_SNAPSHOT, got {snap_env.type.value}",
                request_id=snap_env.request_id,
            )
            await websocket.close(code=1008, reason="handshake_incomplete")
            return

        try:
            async with factory() as session:
                ack_payload, orphans = await reconcile_node_snapshot(
                    session,
                    node_id=node_id,
                    snapshot=snap_payload,
                    request_id=snap_env.request_id,
                    expected_connection_epoch=epoch,
                    credential_hash=active_cred_hash,
                    now=registry.clock(),
                )
                await session.commit()
        except AppError as exc:
            CONTROL_AUTH_FAILURES.labels(reason=exc.message).inc()
            log.warning("control_snapshot_auth_rejected", node_id=node_id, reason=exc.message)
            await websocket.close(code=4401, reason=exc.message)
            return

        registry.touch_heartbeat(node_id, epoch)
        ack_env = build_envelope(
            MessageType.SNAPSHOT_ACK,
            node_id=node_id,
            connection_epoch=epoch,
            request_id=snap_env.request_id,
            payload=ack_payload,
        )
        await conn.send_envelope(ack_env)

        if orphans:
            orphan_tasks.append(
                asyncio.create_task(
                    _dispatch_orphan_stops(registry, node_id=node_id, orphans=orphans),
                    name=f"orphan-stop-{node_id}",
                )
            )

        # 4) Steady-state message loop
        while True:
            raw_msg = await websocket.receive_text()
            try:
                env, typed = decode_control_message(raw_msg)
            except ProtocolError as exc:
                log.warning("control_protocol_error", node_id=node_id, code=exc.code.value, error=str(exc))
                await _send_error(
                    websocket,
                    node_id=node_id,
                    connection_epoch=epoch,
                    code=exc.code,
                    message=str(exc),
                )
                continue

            if env.connection_epoch != epoch and env.connection_epoch != 0:
                # Discard stale-epoch messages
                continue

            if env.type == MessageType.HEARTBEAT and isinstance(typed, HeartbeatPayload):

                async def _handle_hb(
                    hb_payload: HeartbeatPayload = typed,
                    req_id: str | None = env.request_id,
                ) -> None:
                    try:
                        async with factory() as session:
                            hb_node = await update_node_heartbeat(
                                session,
                                node_id=node_id,
                                payload=hb_payload,
                                expected_connection_epoch=epoch,
                                credential_hash=active_cred_hash,
                                now=registry.clock(),
                            )
                            await session.commit()
                        if hb_node is None:
                            log.warning(
                                "control_heartbeat_rejected_stale_epoch",
                                node_id=node_id,
                                connection_epoch=epoch,
                            )
                            await registry.unregister(
                                node_id,
                                epoch,
                                mark_degraded=False,
                                reason="connection_epoch_superseded",
                            )
                            with contextlib.suppress(Exception):
                                await websocket.close(code=4401, reason="connection_epoch_superseded")
                            return
                        registry.touch_heartbeat(node_id, epoch)
                        hb_ack = build_envelope(
                            MessageType.HEARTBEAT_ACK,
                            node_id=node_id,
                            connection_epoch=epoch,
                            request_id=req_id,
                            payload=HeartbeatAckPayload(server_time=registry.clock()),
                        )
                        await conn.send_envelope(hb_ack)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log.warning("control_heartbeat_handler_failed", node_id=node_id, error=str(exc))

                _spawn_bg(_handle_hb(), name=f"hb-{node_id}")

            elif env.type == MessageType.COMMAND_RESULT and isinstance(typed, CommandResultPayload):

                async def _handle_cmd_result(
                    req_id: str = env.request_id,
                    res_payload: CommandResultPayload = typed,
                ) -> None:
                    try:
                        async with factory() as session:
                            await verify_node_connection_active(
                                session,
                                node_id=node_id,
                                expected_connection_epoch=epoch,
                                credential_hash=active_cred_hash,
                                now=registry.clock(),
                            )
                    except asyncio.CancelledError:
                        raise
                    except AppError as exc:
                        log.warning(
                            "control_command_result_rejected_stale_epoch",
                            node_id=node_id,
                            connection_epoch=epoch,
                            request_id=req_id,
                            reason=exc.message,
                        )
                        await registry.unregister(
                            node_id,
                            epoch,
                            mark_degraded=False,
                            reason=exc.message,
                        )
                        with contextlib.suppress(Exception):
                            await websocket.close(code=4401, reason=exc.message)
                        return
                    except Exception as exc:
                        log.warning(
                            "control_command_result_verify_failed",
                            node_id=node_id,
                            request_id=req_id,
                            error=str(exc),
                        )
                        return
                    registry.resolve_command(
                        node_id=node_id,
                        connection_epoch=epoch,
                        request_id=req_id,
                        result=res_payload,
                    )

                _spawn_bg(_handle_cmd_result(), name=f"cmd-res-{node_id}")

            elif env.type == MessageType.ROTATE_CREDENTIAL and isinstance(typed, RotateCredentialPayload):

                async def _handle_rotate(req_id: str | None = env.request_id) -> None:
                    nonlocal active_cred_hash
                    try:
                        async with rotate_lock:
                            async with factory() as session:
                                new_cred, new_plaintext, grace_until = await rotate_node_credential(
                                    session,
                                    node_id=node_id,
                                    pepper=cfg.auth.server_pepper,
                                    ttl_days=cfg.node.credential_ttl_days,
                                    grace_seconds=cfg.node.credential_rotation_grace_seconds,
                                    request_id=req_id or "rotate",
                                    initiating_credential_hash=active_cred_hash,
                                    expected_connection_epoch=epoch,
                                    now=registry.clock(),
                                )
                                expires_at = registry.clock() + timedelta(
                                    days=cfg.node.credential_ttl_days
                                )
                                await session.commit()
                            active_cred_hash = new_cred.secret_hash
                        rot_reply = build_envelope(
                            MessageType.COMMAND_RESULT,
                            node_id=node_id,
                            connection_epoch=epoch,
                            request_id=req_id,
                            payload=CommandResultPayload(
                                ok=True,
                                command_type=MessageType.ROTATE_CREDENTIAL,
                                data={
                                    "node_credential": new_plaintext,
                                    "expires_at": expires_at.astimezone(UTC).isoformat(),
                                    "grace_until": grace_until.astimezone(UTC).isoformat(),
                                },
                            ),
                        )
                        await conn.send_envelope(rot_reply)
                    except asyncio.CancelledError:
                        raise
                    except AppError as exc:
                        log.warning(
                            "control_rotate_rejected",
                            node_id=node_id,
                            code=exc.code.value,
                            error=exc.message,
                        )
                        await registry.unregister(
                            node_id,
                            epoch,
                            mark_degraded=False,
                            reason=exc.message,
                        )
                        with contextlib.suppress(Exception):
                            await websocket.close(code=4401, reason=exc.message)
                    except Exception as exc:
                        log.warning("control_rotate_handler_failed", node_id=node_id, error=str(exc))

                _spawn_bg(_handle_rotate(), name=f"rotate-{node_id}")

            elif env.type == MessageType.INSTANCE_EVENT and isinstance(typed, InstanceEventPayload):

                async def _handle_inst_event(ev_payload: InstanceEventPayload = typed) -> None:
                    lock = inst_locks.setdefault(ev_payload.instance_id, asyncio.Lock())
                    try:
                        async with lock:
                            cur_t = registry.clock()
                            async with factory() as session:
                                try:
                                    await verify_node_connection_active(
                                        session,
                                        node_id=node_id,
                                        expected_connection_epoch=epoch,
                                        credential_hash=active_cred_hash,
                                        now=cur_t,
                                    )
                                except AppError as exc:
                                    await session.rollback()
                                    log.warning(
                                        "control_instance_event_rejected_stale_epoch",
                                        node_id=node_id,
                                        connection_epoch=epoch,
                                        instance_id=ev_payload.instance_id,
                                        reason=exc.message,
                                    )
                                    await registry.unregister(
                                        node_id,
                                        epoch,
                                        mark_degraded=False,
                                        reason=exc.message,
                                    )
                                    with contextlib.suppress(Exception):
                                        await websocket.close(code=4401, reason=exc.message)
                                    return
                                values: dict[str, Any] = {
                                    "state": ev_payload.state.value,
                                    "updated_at": cur_t,
                                }
                                if ev_payload.state.value in ("FAILED", "STOPPED"):
                                    values["last_error"] = ev_payload.reason
                                if ev_payload.state.value == "FAILED":
                                    values["cleanup_pending"] = True
                                if ev_payload.state.value == "STOPPED":
                                    values["stopped_at"] = cur_t
                                    values["cleanup_pending"] = False
                                updated_inst_id = (
                                    await session.execute(
                                        update(BrowserInstance)
                                        .where(
                                            BrowserInstance.id == ev_payload.instance_id,
                                            BrowserInstance.node_id == node_id,
                                            BrowserInstance.generation == ev_payload.generation,
                                        )
                                        .values(**values)
                                        .returning(BrowserInstance.id)
                                    )
                                ).scalar_one_or_none()
                                if updated_inst_id is not None:
                                    if ev_payload.state.value in ("FAILED", "STOPPED"):
                                        active_leases = (
                                            await session.execute(
                                                select(Lease).where(
                                                    Lease.instance_id == ev_payload.instance_id,
                                                    Lease.instance_generation == ev_payload.generation,
                                                    Lease.state.in_(
                                                        [LeaseState.ACTIVE.value, LeaseState.GRACE.value]
                                                    ),
                                                )
                                            )
                                        ).scalars().all()
                                        for l_row in active_leases:
                                            l_row.state = LeaseState.FAILED.value
                                            l_row.revoke_reason = "instance_failed"
                                            l_row.released_at = cur_t
                                            l_row.updated_at = cur_t
                                            await notify_event(session, "lease_changed", l_row.id)
                                    await notify_event(session, "instance_changed", ev_payload.instance_id)
                                else:
                                    log.warning(
                                        "stale_or_unowned_instance_event_ignored",
                                        node_id=node_id,
                                        instance_id=ev_payload.instance_id,
                                        generation=ev_payload.generation,
                                        state=ev_payload.state.value,
                                    )
                                await session.commit()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log.warning(
                            "control_instance_event_failed",
                            node_id=node_id,
                            instance_id=ev_payload.instance_id,
                            error=str(exc),
                        )

                _spawn_bg(_handle_inst_event(), name=f"inst-ev-{typed.instance_id}")

            elif env.type == MessageType.ERROR and isinstance(typed, ErrorPayload):

                async def _handle_err_result(
                    req_id: str = env.request_id,
                    err_payload: ErrorPayload = typed,
                ) -> None:
                    try:
                        async with factory() as session:
                            await verify_node_connection_active(
                                session,
                                node_id=node_id,
                                expected_connection_epoch=epoch,
                                credential_hash=active_cred_hash,
                                now=registry.clock(),
                            )
                    except asyncio.CancelledError:
                        raise
                    except AppError as exc:
                        log.warning(
                            "control_error_rejected_stale_epoch",
                            node_id=node_id,
                            connection_epoch=epoch,
                            request_id=req_id,
                            reason=exc.message,
                        )
                        await registry.unregister(
                            node_id,
                            epoch,
                            mark_degraded=False,
                            reason=exc.message,
                        )
                        with contextlib.suppress(Exception):
                            await websocket.close(code=4401, reason=exc.message)
                        return
                    except Exception as exc:
                        log.warning(
                            "control_error_verify_failed",
                            node_id=node_id,
                            request_id=req_id,
                            error=str(exc),
                        )
                        return
                    registry.resolve_command(
                        node_id=node_id,
                        connection_epoch=epoch,
                        request_id=req_id,
                        result=CommandResultPayload(
                            ok=False,
                            command_type=MessageType.ERROR,
                            error_code=err_payload.code,
                            error_message=err_payload.message,
                        ),
                    )

                _spawn_bg(_handle_err_result(), name=f"cmd-err-{node_id}")

    except WebSocketDisconnect:
        pass
    finally:
        for task in orphan_tasks:
            if not task.done():
                task.cancel()
        for task in list(bg_tasks):
            if not task.done():
                task.cancel()
        if bg_tasks:
            await asyncio.gather(*list(bg_tasks), return_exceptions=True)
        if registered:
            await registry.unregister(node_id, epoch, mark_degraded=True)


class InternalCommandRequest(BaseModel):
    command_type: MessageType
    request_id: str
    deadline_seconds: float = Field(default=15.0, gt=0.0, le=120.0)
    payload: dict[str, Any]


class DisconnectRequest(BaseModel):
    reason: str = "credential_revoked"


class TlsErrorReport(BaseModel):
    reason: str = "tls_handshake_failed"
    source_ip: str | None = None


@internal_nodes_router.post("/nodes/{node_id}/commands")
async def internal_send_command(
    node_id: str,
    body: InternalCommandRequest,
    request: Request,
) -> dict[str, Any]:
    registry = _get_registry(request)
    res = await registry.send_command(
        node_id=node_id,
        command_type=body.command_type,
        payload=body.payload,
        request_id=body.request_id,
        deadline_seconds=body.deadline_seconds,
    )
    return res.model_dump(mode="json")


@internal_nodes_router.post("/nodes/{node_id}/disconnect")
async def internal_disconnect_node(
    node_id: str,
    body: DisconnectRequest,
    request: Request,
) -> dict[str, bool]:
    registry = _get_registry(request)
    disconnected = await registry.disconnect_node(node_id, code=4401, reason=body.reason)
    return {"disconnected": disconnected}


@internal_nodes_router.post("/metrics/tls-error")
async def internal_report_tls_error(body: TlsErrorReport) -> dict[str, bool]:
    record_control_tls_error(reason=body.reason, source_ip=body.source_ip)
    return {"recorded": True}
