"""Targeted regression tests verifying review.md P1 and P2 fixes."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import websockets
from fastapi import Response
from rbp_control.api.app import create_api_app
from rbp_control.api.idempotency import execute_idempotent
from rbp_control.api.rate_limit import PrincipalRateLimiter
from rbp_control.audit.service import (
    purge_expired_audit_events,
    record_audit_event,
    verify_audit_chain,
)
from rbp_control.auth.dependencies import AuthContext
from rbp_control.auth.keys import generate_node_credential, hash_secret, sha256_hex
from rbp_control.auth.service import (
    ROLE_ALLOWED_SCOPES,
    create_api_key,
    create_principal,
    revoke_api_key,
)
from rbp_control.captures.service import create_screenshot_capture, handle_capture_upload
from rbp_control.captures.storage import LocalCaptureStore
from rbp_control.config import ControlSettings
from rbp_control.db.models import (
    AcquisitionRequest,
    ApiKey,
    AuditEvent,
    BrowserInstance,
    BrowserProfile,
    CapacityReservation,
    Capture,
    ConnectTicket,
    ConsoleSession,
    IdempotencyRecord,
    Lease,
    Node,
    NodeCredential,
    NodeEnrollToken,
    Principal,
    ProfileAcl,
    Project,
    ProjectMember,
    Tunnel,
)
from rbp_control.db.session import create_engine_and_factory
from rbp_control.errors import AppError
from rbp_control.hub.app import create_hub_app
from rbp_control.hub.gateway import TunnelCoordinator, TunnelSession, _BoundedFrameQueue
from rbp_control.hub.registry import NodeConnectionRegistry
from rbp_control.leases.service import (
    purge_expired_leases_and_tunnels,
    renew_lease,
    scan_pending_cleanups,
)
from rbp_control.logging import SecretRedactingLoggingFilter
from rbp_control.nodes.hub_client import HubClient
from rbp_control.scheduling.service import dispatch_waiting_acquisitions
from rbp_protocol import (
    AcquisitionState,
    CommandResultPayload,
    ErrorCode,
    InstanceEventPayload,
    InstanceState,
    InstanceSummary,
    LeaseState,
    MessageType,
    NodeHelloPayload,
    NodeSnapshotPayload,
    NodeState,
    PrincipalRole,
    PrincipalType,
    ProfileMode,
    ProfileStatus,
    build_envelope,
    decode_control_message,
    encode_control_message,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


async def _cleanup_all(session: AsyncSession) -> None:
    for model in (
        AuditEvent,
        IdempotencyRecord,
        ConnectTicket,
        Tunnel,
        Capture,
        CapacityReservation,
        AcquisitionRequest,
        Lease,
        BrowserInstance,
        ProfileAcl,
        BrowserProfile,
        ConsoleSession,
        ApiKey,
        NodeEnrollToken,
        NodeCredential,
        Node,
        ProjectMember,
        Project,
        Principal,
    ):
        await session.execute(model.__table__.delete())
    await session.commit()


class _OfflineHubStub(HubClient):
    def __init__(self, *, should_fail: bool = True) -> None:
        super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")
        self.should_fail = should_fail
        self.calls: list[dict[str, Any]] = []

    async def send_command(
        self,
        node_id: str,
        *,
        command_type: MessageType,
        payload: Any,
        request_id: str,
        deadline_seconds: float = 15.0,
    ) -> CommandResultPayload:
        self.calls.append({"node_id": node_id, "type": command_type.value, "payload": payload})
        if self.should_fail:
            raise AppError(ErrorCode.NODE_OFFLINE, "Node disconnected", retryable=True)
        data: dict[str, Any] = {}
        if command_type == MessageType.STOP_BROWSER and getattr(
            payload, "delete_profile_dir", False
        ):
            data["profile_dir_deleted"] = True
        return CommandResultPayload(ok=True, command_type=command_type, data=data)


@pytest.mark.asyncio
async def test_console_session_invalidated_on_key_revocation_and_expiry() -> None:
    """P1 #2: Console session stops working as soon as backing API key is revoked or expired."""
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    app = create_api_app(cfg, db_engine=engine)
    transport = httpx.ASGITransport(app=app)
    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="cs-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            key_row, raw_key = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            await s.commit()

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            r_login = await api.post("/api/v1/auth/session", json={"api_key": raw_key})
            assert r_login.status_code == 200
            r_ok = await api.get("/api/v1/auth/session")
            assert r_ok.status_code == 200

            async with factory() as s:
                await revoke_api_key(s, key_id=key_row.id)
                await s.commit()

            r_after_revoke = await api.get("/api/v1/auth/session")
            assert r_after_revoke.status_code == 401
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_scopes_ownership_idempotency_and_rate_limit(tmp_path: Path) -> None:
    """Verifies P1 #4/#15 (idempotency race & 422), #17 (profile:read), #22 (connect-ticket), #33 (429)."""
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    app = create_api_app(cfg, db_engine=engine)
    transport = httpx.ASGITransport(app=app)
    now = datetime.now(UTC)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="reg-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            op = await create_principal(
                s, name="reg-op", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            _, tok_op_read = await create_api_key(
                s,
                principal_id=op.id,
                pepper=cfg.auth.server_pepper,
                scopes=["profile:read"],
            )
            proj = Project(
                id="proj-reg-1", name="proj-reg-1", owner_id=adm.id, max_concurrent_leases=4
            )
            node = Node(
                id="node-reg-1",
                name="node-reg-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
            )
            prof = BrowserProfile(
                id="prof-reg-1",
                name="prof-reg-1",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=op.id,
                project_id=proj.id,
                home_node_id=node.id,
            )
            inst = BrowserInstance(
                id="inst-reg-1",
                node_id=node.id,
                profile_id=prof.id,
                generation=1,
                state=InstanceState.BUSY.value,
            )
            lease = Lease(
                id="lease-reg-1",
                instance_id=inst.id,
                principal_id=op.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.ACTIVE.value,
                expires_at=now + timedelta(seconds=60),
            )
            s.add_all([proj, node])
            await s.flush()
            s.add(prof)
            await s.flush()
            s.add(inst)
            await s.flush()
            s.add(lease)
            await s.commit()

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            # #17: profile:read cannot modify ACL or delete profile
            h_ro = {"Authorization": f"Bearer {tok_op_read}"}
            assert (
                await api.put(
                    "/api/v1/profiles/prof-reg-1/acl",
                    headers=h_ro,
                    json={"principal_id": adm.id, "role": "user"},
                )
            ).status_code == 403
            assert (
                await api.delete("/api/v1/profiles/prof-reg-1?confirm=prof-reg-1", headers=h_ro)
            ).status_code == 403

            # #22: connect-ticket strictly lease owner only (Platform Admin cannot hijack operator's CDP)
            h_adm = {"Authorization": f"Bearer {tok_adm}"}
            r_tkt = await api.post("/api/v1/leases/lease-reg-1/connect-ticket", headers=h_adm)
            assert r_tkt.status_code in (403, 404)

            # #4 & #15: concurrent identical Idempotency-Key deduplicated + mismatch -> 422
            h_idem = {**h_adm, "Idempotency-Key": "idem-prof-race-1"}
            r1, r2 = await asyncio.gather(
                api.post("/api/v1/profiles", headers=h_idem, json={"name": "idem-prof"}),
                api.post("/api/v1/profiles", headers=h_idem, json={"name": "idem-prof"}),
            )
            assert r1.status_code == 201 and r2.status_code == 201
            assert r1.json()["id"] == r2.json()["id"]

            r_mismatch = await api.post(
                "/api/v1/profiles", headers=h_idem, json={"name": "different-name"}
            )
            assert r_mismatch.status_code == 422
            assert r_mismatch.json()["error"]["code"] == ErrorCode.IDEMPOTENCY_KEY_REUSED.value

            # #33: PrincipalRateLimiter wired into HTTP dependencies -> 429 + Retry-After
            app.state.rate_limiter = PrincipalRateLimiter(rate_per_second=0.01, burst=1)
            r_rl_1 = await api.get("/api/v1/nodes", headers=h_adm)
            assert r_rl_1.status_code == 200
            r_rl_2 = await api.get("/api/v1/nodes", headers=h_adm)
            assert r_rl_2.status_code == 429
            assert r_rl_2.json()["error"]["code"] == ErrorCode.RATE_LIMITED.value
            assert int(r_rl_2.headers["Retry-After"]) >= 1
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_lease_grace_expiry_fencing_captures_and_audit_purge(tmp_path: Path) -> None:
    """Verifies P1 #5 (GRACE renew past grace_until), #8 (capture epoch), #27/#29/#31 (retention/audit)."""
    cfg = ControlSettings()
    cfg.capture.storage_dir = str(tmp_path / "caps")
    cfg.retention.capture_days = 3
    engine, factory = create_engine_and_factory(cfg.database_url)
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    store = LocalCaptureStore(cfg.capture.storage_dir)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            op = await create_principal(
                s, name="l-op", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            node = Node(
                id="node-l-1",
                name="node-l-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
            )
            prof = BrowserProfile(
                id="prof-l-1",
                name="prof-l-1",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=op.id,
                home_node_id=node.id,
            )
            inst = BrowserInstance(
                id="inst-l-1",
                node_id=node.id,
                profile_id=prof.id,
                generation=2,
                state=InstanceState.BUSY.value,
            )
            grace_expired_lease = Lease(
                id="lease-grace-exp",
                instance_id=inst.id,
                principal_id=op.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=2,
                lease_epoch=1,
                state=LeaseState.GRACE.value,
                expires_at=now - timedelta(minutes=2),
                grace_until=now - timedelta(seconds=1),
            )
            old_released_lease = Lease(
                id="lease-old-rel",
                instance_id=inst.id,
                principal_id=op.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.RELEASED.value,
                expires_at=now - timedelta(days=40),
                released_at=now - timedelta(days=40),
                updated_at=now - timedelta(days=40),
            )
            s.add(node)
            await s.flush()
            s.add(prof)
            await s.flush()
            s.add(inst)
            await s.flush()
            s.add_all([grace_expired_lease, old_released_lease])
            await s.commit()
            op_id = op.id
            inst_id = inst.id
            grace_lease_id = grace_expired_lease.id
            old_lease_id = old_released_lease.id

            # #5: renew past grace_until must fail cleanly
            ctx = AuthContext(
                principal=op,
                role=PrincipalRole.OPERATOR,
                effective_scopes=frozenset({"browser:acquire"}),
                auth_method="api_key",
                key_id="k",
            )
            with pytest.raises(AppError) as exc_grace:
                await renew_lease(s, ctx, lease_id=grace_lease_id, ttl_seconds=90, now=now)
            assert exc_grace.value.code == ErrorCode.LEASE_EXPIRED
            await s.rollback()
            op_fresh = await s.get(Principal, op_id)
            assert op_fresh is not None
            ctx.principal = op_fresh
            # Transition lease to valid ACTIVE before testing capture generation/epoch/retention
            lease_for_cap = await s.get(Lease, grace_lease_id)
            assert lease_for_cap is not None
            lease_for_cap.state = LeaseState.ACTIVE.value
            lease_for_cap.expires_at = now + timedelta(minutes=5)
            lease_for_cap.grace_until = None
            await s.commit()

            # #8 & #29: Capture binds generation/epoch, uses retention.capture_days, rejects stale upload
            stub_hub_ok = _OfflineHubStub(should_fail=False)
            cfg.capture.sync_wait_seconds = 1
            _, cap = await create_screenshot_capture(
                s,
                ctx,
                instance_id=inst_id,
                target_id="t-1",
                full_page=False,
                max_height_px=4096,
                fmt="png",
                settings=cfg,
                hub_client=stub_hub_ok,
                db_engine=engine,
                request_id="req-cap-1",
                now=now,
            )
            sent_payload = stub_hub_ok.calls[0]["payload"]
            assert sent_payload.instance_generation == 2
            assert sent_payload.lease_epoch == 1
            assert cap.instance_generation == 2
            assert cap.expires_at == now + timedelta(days=3)
            # Re-bind capture lease_id to old_released_lease to also verify #27 FK nulling on purge
            cap_row = await s.get(Capture, cap.id)
            inst_row = await s.get(BrowserInstance, inst_id)
            assert cap_row is not None and inst_row is not None
            cap_row.lease_id = old_lease_id
            # Advance instance generation -> upload must reject STALE_EPOCH
            inst_row.generation = 3
            await s.commit()

            png_bytes = b"\x89PNG\r\n\x1a\nstale"
            with pytest.raises(AppError) as exc_stale:
                await handle_capture_upload(
                    s,
                    capture_id=cap.id,
                    upload_token=sent_payload.upload_token,
                    body=png_bytes,
                    declared_sha256=hashlib.sha256(png_bytes).hexdigest(),
                    width=100,
                    height=100,
                    truncated=False,
                    max_upload_mb=10,
                    capture_store=store,
                    pepper=cfg.auth.server_pepper,
                    now=now,
                )
            assert exc_stale.value.code == ErrorCode.STALE_EPOCH
            await s.commit()

            # #27: purging expired leases nulls Capture.lease_id instead of failing FK RESTRICT
            purge_stats = await purge_expired_leases_and_tunnels(
                s, retention_days=30, now=now
            )
            assert purge_stats["leases_deleted"] == 1
            await s.refresh(cap_row)
            assert cap_row.lease_id is None

            # #31: audit purge deletes only contiguous expired prefix so chain stays verifiable
            # Clear the retention purge audit event first so prefix order starts at e1
            await s.execute(AuditEvent.__table__.delete())
            e1 = await record_audit_event(
                s,
                actor_type="system",
                actor_id="sys",
                action="old.1",
                resource_type="test",
                resource_id="1",
                result="success",
                request_id="req-aud-1",
                occurred_at=now - timedelta(days=200),
            )
            e2 = await record_audit_event(
                s,
                actor_type="system",
                actor_id="sys",
                action="fresh.2",
                resource_type="test",
                resource_id="2",
                result="success",
                request_id="req-aud-2",
                occurred_at=now - timedelta(days=5),
            )
            await record_audit_event(
                s,
                actor_type="system",
                actor_id="sys",
                action="old.3_out_of_order",
                resource_type="test",
                resource_id="3",
                result="success",
                request_id="req-aud-3",
                occurred_at=now - timedelta(days=200),
            )
            await s.commit()
            deleted = await purge_expired_audit_events(s, retention_days=90, now=now)
            assert deleted == 1
            remaining_ids = list(
                (await s.execute(select(AuditEvent.id).order_by(AuditEvent.seq.asc()))).scalars().all()
            )
            assert remaining_ids[0] == e2.id and e1.id not in remaining_ids
            assert len(remaining_ids) == 3
            await verify_audit_chain(s)
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_stale_instance_event_and_queue_acl_and_admin_stop_recovery() -> None:
    """Verifies P1 #3 (stale INSTANCE_EVENT), #9 (queue ACL), #12/#26 (admin stop STOPPING)."""
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(offline_after_seconds=35)
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)
    stub_hub = _OfflineHubStub(should_fail=True)
    app = create_api_app(cfg, db_engine=engine, hub_client=stub_hub)
    transport = httpx.ASGITransport(app=app)
    now = datetime.now(UTC)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    hub_port = sock.getsockname()[1]
    sock.close()

    import uvicorn

    server = uvicorn.Server(uvicorn.Config(hub_app, host="127.0.0.1", port=hub_port, log_level="warning"))
    hub_task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="st-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            op = await create_principal(
                s, name="st-op", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            raw_node_cred, cred_hash = generate_node_credential(
                "node-st-1", cfg.auth.server_pepper
            )
            node = Node(
                id="node-st-1",
                name="node-st-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
            )
            cred = NodeCredential(
                id="cred-st-1",
                node_id=node.id,
                secret_hash=cred_hash,
                expires_at=now + timedelta(days=30),
            )
            prof = BrowserProfile(
                id="prof-st-1",
                name="prof-st-1",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            inst = BrowserInstance(
                id="inst-st-1",
                node_id=node.id,
                profile_id=prof.id,
                generation=2,
                state=InstanceState.READY.value,
            )
            acq = AcquisitionRequest(
                id="acq-acl-revoked",
                principal_id=op.id,
                profile_id=prof.id,
                request_json={"reuse": True, "node_tags": [], "browser": "chrome"},
                state=AcquisitionState.WAITING.value,
                deadline_at=now + timedelta(minutes=5),
            )
            s.add(node)
            await s.flush()
            s.add_all([cred, prof])
            await s.flush()
            s.add_all([inst, acq])
            await s.commit()

        # #3: Send INSTANCE_EVENT with stale generation=1 over real control WS -> must be ignored!
        ws_url = f"ws://127.0.0.1:{hub_port}/ws/v1/nodes/control"
        async with websockets.connect(
            ws_url, additional_headers={"Authorization": f"Bearer {raw_node_cred}"}
        ) as ws:
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_HELLO,
                        node_id="node-st-1",
                        connection_epoch=0,
                        payload=NodeHelloPayload(
                            worker_version="0.1.0",
                            os_version="Windows-10",
                            windows_session_id=1,
                            windows_username="devman",
                            interactive_session=True,
                            chrome_version="157.0.0.0",
                            max_instances=4,
                            cpu_cores=4,
                            total_memory_mb=16384,
                        ),
                    )
                )
            )
            welcome_env, welcome_pay = decode_control_message(await ws.recv())
            assert welcome_env.type == MessageType.NODE_WELCOME
            epoch = welcome_pay.connection_epoch  # type: ignore[attr-defined]
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_SNAPSHOT,
                        node_id="node-st-1",
                        connection_epoch=epoch,
                        payload=NodeSnapshotPayload(
                            instances=[
                                InstanceSummary(
                                    instance_id="inst-st-1",
                                    profile_id="prof-st-1",
                                    profile_mode=ProfileMode.PERSISTENT,
                                    state=InstanceState.READY,
                                    generation=2,
                                )
                            ]
                        ),
                    )
                )
            )
            ack_env, _ = decode_control_message(await ws.recv())
            assert ack_env.type == MessageType.SNAPSHOT_ACK

            stale_ev = build_envelope(
                MessageType.INSTANCE_EVENT,
                node_id="node-st-1",
                connection_epoch=epoch,
                payload=InstanceEventPayload(
                    instance_id="inst-st-1",
                    generation=1,
                    state=InstanceState.FAILED,
                    reason="old_crash",
                ),
            )
            await ws.send(encode_control_message(stale_ev))
            await asyncio.sleep(0.25)

        async with factory() as s:
            inst_after_stale = await s.get(BrowserInstance, "inst-st-1")
            assert inst_after_stale is not None
            assert inst_after_stale.state == InstanceState.READY.value
            assert inst_after_stale.generation == 2

            # #9: Operator has no ACL on prof-st-1 -> dispatch_waiting_acquisitions fails acq
            stats = await dispatch_waiting_acquisitions(s, settings=cfg, hub_client=stub_hub, now=now)
            assert stats["failed"] == 1
            acq_after = await s.get(AcquisitionRequest, "acq-acl-revoked")
            assert acq_after is not None and acq_after.state == AcquisitionState.FAILED.value
            assert acq_after.error_code == ErrorCode.PROFILE_NOT_FOUND.value

        # #12 & #26: Admin stop failure leaves STOPPING + cleanup_pending=True; cleanup scanner completes it
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            h_adm = {"Authorization": f"Bearer {tok_adm}"}
            r_stop_fail = await api.delete(
                "/api/v1/instances/inst-st-1?reason=test_offline", headers=h_adm
            )
            assert r_stop_fail.status_code == 503

        async with factory() as s:
            inst_stopping = await s.get(BrowserInstance, "inst-st-1")
            assert inst_stopping is not None
            assert inst_stopping.state == InstanceState.STOPPING.value
            assert inst_stopping.cleanup_pending is True

            stub_hub.should_fail = False
            cleaned = await scan_pending_cleanups(s, hub_client=stub_hub, now=now)
            assert cleaned == 1
            await s.refresh(inst_stopping)
            assert inst_stopping.state == InstanceState.STOPPED.value
            assert inst_stopping.cleanup_pending is False
    finally:
        server.should_exit = True
        await hub_task
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_cursor_pagination_filter_redaction_and_tunnel_epoch_guard() -> None:
    """Verifies P2 #34 (cursor pagination), #18 (log redaction), #19 (tunnel epoch/expiry)."""
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    app = create_api_app(cfg, db_engine=engine)
    transport = httpx.ASGITransport(app=app)
    base_t = datetime(2026, 5, 1, 10, 0, tzinfo=UTC)

    # #18: Uvicorn log redaction filter sanitizes ?ticket= in log args
    flt = SecretRedactingLoggingFilter()
    rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s" %s',
        ("127.0.0.1", "GET", "/cdp/connect?ticket=rbpt_supersecret", 101),
        None,
    )
    assert flt.filter(rec) is True
    assert "rbpt_supersecret" not in rec.getMessage()
    assert "[REDACTED]" in rec.getMessage()

    # #19: TunnelCoordinator rejects mismatched X-Connection-Epoch and expired pending tunnels
    coord = TunnelCoordinator()

    class _DummyWs:
        async def close(self, **_kw: Any) -> None:
            return None

    sess = TunnelSession(
        tunnel_id="tun-ep-1",
        lease_id="lease-ep-1",
        lease_epoch=1,
        instance_id="inst-ep-1",
        node_id="node-ep-1",
        nonce_hash=sha256_hex("good-nonce"),
        expires_at=base_t + timedelta(seconds=60),
        client_ws=_DummyWs(),  # type: ignore[arg-type]
        connection_epoch=5,
    )
    await coord.register_pending(sess)
    assert (
        await coord.accept_node_tunnel(
            tunnel_id="tun-ep-1",
            node_id="node-ep-1",
            nonce="good-nonce",
            connection_epoch=4,
            node_ws=_DummyWs(),  # type: ignore[arg-type]
            now=base_t,
        )
        is None
    )
    assert (
        await coord.accept_node_tunnel(
            tunnel_id="tun-ep-1",
            node_id="node-ep-1",
            nonce="good-nonce",
            connection_epoch=5,
            node_ws=_DummyWs(),  # type: ignore[arg-type]
            now=base_t + timedelta(seconds=61),
        )
        is None
    )

    # #34: Cursor pagination across /api/v1/instances, /leases, /acquisition-requests
    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="pg-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            node = Node(
                id="node-pg-1",
                name="node-pg-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
            )
            prof = BrowserProfile(
                id="prof-pg-1",
                name="prof-pg-1",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            s.add(node)
            await s.flush()
            s.add(prof)
            await s.flush()
            for idx in range(3):
                ts = base_t + timedelta(seconds=idx)
                inst_row = BrowserInstance(
                    id=f"inst-pg-{idx}",
                    node_id=node.id,
                    profile_id=prof.id,
                    generation=1,
                    state=InstanceState.STOPPED.value,
                    created_at=ts,
                    updated_at=ts,
                )
                s.add(inst_row)
                await s.flush()
                s.add(
                    Lease(
                        id=f"lease-pg-{idx}",
                        instance_id=inst_row.id,
                        principal_id=adm.id,
                        profile_id=prof.id,
                        node_id=node.id,
                        instance_generation=1,
                        lease_epoch=1,
                        state=LeaseState.RELEASED.value,
                        expires_at=ts,
                        created_at=ts,
                        updated_at=ts,
                    )
                )
                s.add(
                    AcquisitionRequest(
                        id=f"acq-pg-{idx}",
                        principal_id=adm.id,
                        profile_id=prof.id,
                        request_json={"reuse": True, "node_tags": [], "browser": "chrome"},
                        state=AcquisitionState.CANCELLED.value,
                        deadline_at=ts,
                        created_at=ts,
                        updated_at=ts,
                    )
                )
            await s.commit()

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            h_adm = {"Authorization": f"Bearer {tok_adm}"}
            for ep in ("/api/v1/instances", "/api/v1/leases", "/api/v1/acquisition-requests"):
                p1 = (await api.get(f"{ep}?limit=2", headers=h_adm)).json()
                assert len(p1["items"]) == 2
                assert p1["next_cursor"]
                p2 = (await api.get(f"{ep}?limit=2&cursor={p1['next_cursor']}", headers=h_adm)).json()
                assert len(p2["items"]) == 1
                assert p2["next_cursor"] is None
                ids = [x["id"] for x in p1["items"]] + [x["id"] for x in p2["items"]]
                assert len(set(ids)) == 3
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round2_p1_idempotency_heartbeat_renew_past_grace_and_midflight_auth() -> None:
    """Round2 P1-1..4 & P2-2/3: placeholder liveness, ACTIVE expired grace, midflight ACL, LRU cleanup."""
    from rbp_control.api.idempotency import _is_stale_in_progress
    from rbp_control.scheduling.service import _attempt_allocate_once, _try_evict_lru_instance

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    app = create_api_app(cfg, db_engine=engine)
    transport = httpx.ASGITransport(app=app)
    now = datetime.now(UTC)

    # P1-3: Fresh heartbeat prevents stealing an in-progress slot even if created_at > 60s ago
    live_rec = IdempotencyRecord(
        principal_id="p1",
        key="k1",
        method="POST",
        path="/api/v1/leases/acquire",
        request_hash="abc",
        status_code=0,
        response_json={"_in_progress": True, "heartbeat_at": (now - timedelta(seconds=5)).isoformat()},
        created_at=now - timedelta(seconds=90),
        expires_at=now + timedelta(hours=24),
    )
    dead_rec = IdempotencyRecord(
        principal_id="p1",
        key="k2",
        method="POST",
        path="/api/v1/leases/acquire",
        request_hash="abc",
        status_code=0,
        response_json={"_in_progress": True, "heartbeat_at": (now - timedelta(seconds=45)).isoformat()},
        created_at=now - timedelta(seconds=90),
        expires_at=now + timedelta(hours=24),
    )
    assert _is_stale_in_progress(live_rec, now) is False
    assert _is_stale_in_progress(dead_rec, now) is True

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r2-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            op = await create_principal(
                s, name="r2-op", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            key_op, _ = await create_api_key(
                s,
                principal_id=op.id,
                pepper=cfg.auth.server_pepper,
                scopes=["browser:acquire", "profile:read"],
            )
            node = Node(
                id="node-r2-1",
                name="node-r2-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=1,
                tags=["gpu"],
            )
            await s.flush()
            prof = BrowserProfile(
                id="prof-r2-1",
                name="prof-r2-1",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=op.id,
                home_node_id=node.id,
            )
            prof_victim = BrowserProfile(
                id="prof-r2-vic",
                name="prof-r2-vic",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            s.add(node)
            await s.flush()
            s.add_all([prof, prof_victim])
            await s.flush()

            # P1-4: Lease still ACTIVE in DB whose expires_at + reconnect_grace_seconds already passed
            stale_active_lease = Lease(
                id="lease-stale-active",
                instance_id="inst-r2-vic",
                principal_id=op.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.ACTIVE.value,
                expires_at=now - timedelta(seconds=120),
            )
            victim_inst = BrowserInstance(
                id="inst-r2-vic",
                node_id=node.id,
                profile_id=prof_victim.id,
                generation=1,
                state=InstanceState.READY.value,
                last_used_at=now - timedelta(minutes=10),
            )
            s.add(victim_inst)
            await s.flush()
            s.add(stale_active_lease)
            await s.commit()
            node_id_val = node.id
            op_id_val = op.id
            prof_id_val = prof.id
            key_op_id = key_op.id

            ctx_op = AuthContext(
                principal=op,
                role=PrincipalRole.OPERATOR,
                effective_scopes=frozenset({"browser:acquire"}),
                auth_method="api_key",
                key_id=key_op_id,
            )
            with pytest.raises(AppError) as exc_past:
                await renew_lease(
                    s,
                    ctx_op,
                    lease_id="lease-stale-active",
                    ttl_seconds=120,
                    reconnect_grace_seconds=60,
                    now=now,
                )
            assert exc_past.value.code == ErrorCode.LEASE_EXPIRED
            await s.rollback()

            # P2-3: Failed LRU stop marks victim cleanup_pending=True
            await s.execute(Lease.__table__.delete())
            await s.commit()
            fail_hub = _OfflineHubStub(should_fail=True)
            ev_res = await _try_evict_lru_instance(
                s,
                candidate_node_ids=[node_id_val],
                min_idle_seconds=60,
                hub_client=fail_hub,
                now=now,
            )
            assert ev_res is None
            vic_row = await s.get(BrowserInstance, "inst-r2-vic")
            assert vic_row is not None and vic_row.state == InstanceState.STOPPING.value
            assert vic_row.cleanup_pending is True
            # Mark victim stopped so node slot opens for mid-flight CREATE_BROWSER auth/deadline check
            vic_row.state = InstanceState.STOPPED.value
            vic_row.cleanup_pending = False
            await s.commit()

            # P1-2: Revoke key mid-flight DURING CREATE_BROWSER -> final grant rejects UNAUTHENTICATED
            class _RevokeDuringCreateHub(HubClient):
                def __init__(self) -> None:
                    super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="t")

                async def send_command(
                    self,
                    node_id: str,
                    *,
                    command_type: MessageType,
                    payload: Any,
                    request_id: str,
                    deadline_seconds: float = 15.0,
                ) -> CommandResultPayload:
                    if command_type == MessageType.CREATE_BROWSER:
                        async with factory() as rev_s:
                            await revoke_api_key(rev_s, key_id=key_op_id, now=now)
                            await rev_s.commit()
                    return CommandResultPayload(ok=True, command_type=command_type, data={"generation": 1})

            status, lease, _, f_code, _ = await _attempt_allocate_once(
                s,
                principal_id=op_id_val,
                profile_id=prof_id_val,
                project_id=None,
                reuse=True,
                required_tags=["gpu"],
                settings=cfg,
                hub_client=_RevokeDuringCreateHub(),
                request_id="req-mid-revoke",
                key_id=key_op_id,
                now=None,
            )
            assert status == "fatal" and lease is None
            assert f_code == ErrorCode.UNAUTHENTICATED.value
            assert len(list((await s.execute(select(Lease))).scalars().all())) == 0

            # P2-2: Preload Node in session with old tags, mutate DB outside -> populate_existing rejects
            await s.get(Node, node_id_val)  # cache Node with tags=["gpu"] in identity map
            async with factory() as mut_s:
                n_mut = await mut_s.get(Node, node_id_val)
                assert n_mut is not None
                n_mut.tags = []
                await mut_s.commit()
            # Preloading stale tags causes lock inside _attempt_allocate_once to re-evaluate!
            status_tag, _, _, f_tag_code, f_tag_details = await _attempt_allocate_once(
                s,
                principal_id=op_id_val,
                profile_id=None,
                project_id=None,
                reuse=True,
                required_tags=["gpu"],
                settings=cfg,
                hub_client=_OfflineHubStub(should_fail=False),
                request_id="req-tag-mut",
            )
            assert status_tag in ("fatal", "retryable_full")
            assert f_tag_code == ErrorCode.RESOURCE_EXHAUSTED.value
            active_res = list(
                (
                    await s.execute(
                        select(CapacityReservation).where(CapacityReservation.status == "ACTIVE")
                    )
                )
                .scalars()
                .all()
            )
            assert active_res == []
    finally:
        await transport.aclose()
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round2_p2_secret_redaction_idempotency_and_hub_429() -> None:
    """Round2 P2-1 (connect-ticket/api-keys redaction + restart idempotency), P2-4 (epoch), P2-5 (429)."""
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(offline_after_seconds=35)
    coord = TunnelCoordinator()
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry, coordinator=coord)
    hub_stub = _OfflineHubStub(should_fail=False)
    app = create_api_app(cfg, db_engine=engine, hub_client=hub_stub)
    transport = httpx.ASGITransport(app=app)
    now = datetime.now(UTC)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    hub_port = sock.getsockname()[1]
    sock.close()
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(hub_app, host="127.0.0.1", port=hub_port, log_level="warning"))
    hub_task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r2p2-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            node = Node(
                id="node-r2p2-1",
                name="node-r2p2-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
                connection_epoch=2,
            )
            await s.flush()
            prof = BrowserProfile(
                id="prof-r2p2-1",
                name="prof-r2p2-1",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            prof_idle = BrowserProfile(
                id="prof-r2p2-idle",
                name="prof-r2p2-idle",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            await s.flush()
            inst = BrowserInstance(
                id="inst-r2p2-1",
                node_id=node.id,
                profile_id=prof.id,
                generation=1,
                state=InstanceState.BUSY.value,
            )
            inst_idle = BrowserInstance(
                id="inst-r2p2-idle",
                node_id=node.id,
                profile_id=prof_idle.id,
                generation=1,
                state=InstanceState.READY.value,
            )
            lease = Lease(
                id="lease-r2p2-1",
                instance_id=inst.id,
                principal_id=adm.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.ACTIVE.value,
                expires_at=now + timedelta(minutes=5),
            )
            s.add(node)
            await s.flush()
            s.add_all([prof, prof_idle])
            await s.flush()
            s.add_all([inst, inst_idle])
            await s.flush()
            s.add(lease)
            await s.commit()

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            h_adm = {"Authorization": f"Bearer {tok_adm}"}

            # P2-1 (connect-ticket): plaintext ticket NEVER stored in idempotency_records
            r_tkt_1 = await api.post(
                "/api/v1/leases/lease-r2p2-1/connect-ticket",
                headers={**h_adm, "Idempotency-Key": "idem-tkt-1"},
            )
            assert r_tkt_1.status_code == 200
            url1 = r_tkt_1.json()["cdp_url"]
            secret1 = url1.split("ticket=")[1]
            r_tkt_2 = await api.post(
                "/api/v1/leases/lease-r2p2-1/connect-ticket",
                headers={**h_adm, "Idempotency-Key": "idem-tkt-1"},
            )
            assert r_tkt_2.status_code == 200
            url2 = r_tkt_2.json()["cdp_url"]
            secret2 = url2.split("ticket=")[1]
            assert url2 == url1 and secret2 == secret1

            async with factory() as s:
                tkt_rows = list((await s.execute(select(ConnectTicket))).scalars().all())
                assert len(tkt_rows) == 1
                assert tkt_rows[0].ticket_hash == hash_secret(cfg.auth.server_pepper, secret1)
                idemp_tkt = (
                    await s.execute(
                        select(IdempotencyRecord).where(IdempotencyRecord.key == "idem-tkt-1")
                    )
                ).scalar_one()
                assert secret1 not in str(idemp_tkt.response_json)
                assert idemp_tkt.response_json["cdp_url"] == "[REDACTED]"

            # P2-1 (api-keys): idempotent + plaintext redacted in DB + 422 on payload mismatch
            k_body = {"principal_id": adm.id, "scopes": ["browser:acquire"], "name": "k-idem"}
            r_k1 = await api.post(
                "/api/v1/api-keys",
                headers={**h_adm, "Idempotency-Key": "idem-key-1"},
                json=k_body,
            )
            assert r_k1.status_code == 201 and r_k1.json()["api_key"].startswith("rbp_")
            r_k2 = await api.post(
                "/api/v1/api-keys",
                headers={**h_adm, "Idempotency-Key": "idem-key-1"},
                json=k_body,
            )
            assert r_k2.status_code == 201
            assert r_k2.json()["id"] == r_k1.json()["id"]
            assert r_k2.json()["api_key"] == "[REDACTED]"
            assert (
                await api.post(
                    "/api/v1/api-keys",
                    headers={**h_adm, "Idempotency-Key": "idem-key-1"},
                    json={**k_body, "name": "different"},
                )
            ).status_code == 422

            # P2-1 (instance restart): idempotent replay returns same recreated instance
            r_rst_1 = await api.post(
                "/api/v1/instances/inst-r2p2-idle/restart",
                headers={**h_adm, "Idempotency-Key": "idem-rst-1"},
            )
            r_rst_2 = await api.post(
                "/api/v1/instances/inst-r2p2-idle/restart",
                headers={**h_adm, "Idempotency-Key": "idem-rst-1"},
            )
            assert r_rst_1.status_code == 200 and r_rst_2.status_code == 200
            assert r_rst_1.json()["id"] == r_rst_2.json()["id"]

        # P2-4: accept_node_tunnel rejects stale connection_epoch against live NodeConnectionRegistry
        class _FakeWs:
            async def send_text(self, _d: str) -> None:
                return None

            async def close(self, **_kw: Any) -> None:
                return None

        await registry.register(node_id="node-r2p2-1", connection_epoch=2, websocket=_FakeWs())  # type: ignore[arg-type]
        pending_stale = TunnelSession(
            tunnel_id="tun-live-ep",
            lease_id="lease-r2p2-1",
            lease_epoch=1,
            instance_id="inst-r2p2-1",
            node_id="node-r2p2-1",
            nonce_hash=sha256_hex("nonce-live"),
            expires_at=now + timedelta(minutes=5),
            client_ws=_FakeWs(),  # type: ignore[arg-type]
            connection_epoch=1,
        )
        await coord.register_pending(pending_stale)
        assert (
            await coord.accept_node_tunnel(
                tunnel_id="tun-live-ep",
                node_id="node-r2p2-1",
                nonce="nonce-live",
                connection_epoch=1,
                node_ws=_FakeWs(),  # type: ignore[arg-type]
                registry=registry,
                now=now,
            )
            is None
        )
        await coord.remove("tun-live-ep")

        # P2-5: Hub /cdp/connect handshake returns HTTP 429 + Retry-After when rate-limited
        hub_app.state.rate_limiter = PrincipalRateLimiter(rate_per_second=0.001, burst=0)
        ws_url = f"ws://127.0.0.1:{hub_port}/cdp/connect?ticket={secret2}"
        with pytest.raises(websockets.exceptions.InvalidStatus) as exc_ws:
            async with websockets.connect(ws_url):
                pass
        assert exc_ws.value.response.status_code == 429
        assert int(exc_ws.value.response.headers["retry-after"]) >= 1
    finally:
        server.should_exit = True
        await hub_task
        await transport.aclose()
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round3_p1_p2_fixes() -> None:
    """Round3 regressions: live lock clocks, idempotency claim_token, restart reservation, BoundedQueue."""
    # R3-P2-2 & R4-P2-2: BoundedFrameQueue strict accounting + in-flight tracking until complete()
    coord = TunnelCoordinator(buffer_limit_mb=64, max_message_mb=32)
    assert coord.buffer_limit_bytes == 32 * 1024 * 1024
    q = _BoundedFrameQueue(max_bytes=1024)
    assert await q.put("bytes", b"a" * 700, 700) is True
    second_put = asyncio.create_task(q.put("bytes", b"b" * 700, 700))
    await asyncio.sleep(0.03)
    assert not second_put.done()
    item1 = await q.get()
    assert item1 is not None and item1[2] == 700
    await asyncio.sleep(0.03)
    # Still blocked while item1 is in-flight sending (before complete())!
    assert not second_put.done()
    await q.complete(700)
    assert await second_put is True
    await q.finish()

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    cur_now = datetime.now(UTC)

    create_entered = asyncio.Event()
    create_release = asyncio.Event()
    advance_clock_on_dispatch = False
    hold_restart_create = False

    class _PausingHub(HubClient):
        def __init__(self) -> None:
            super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")

        async def send_command(
            self,
            node_id: str,
            *,
            command_type: MessageType,
            payload: Any,
            request_id: str,
            deadline_seconds: float = 15.0,
        ) -> CommandResultPayload:
            nonlocal cur_now
            if command_type == MessageType.CREATE_BROWSER and advance_clock_on_dispatch:
                cur_now = cur_now + timedelta(seconds=60)
            if command_type == MessageType.CREATE_BROWSER and hold_restart_create:
                create_entered.set()
                await create_release.wait()
            return CommandResultPayload(ok=True, command_type=command_type, data={"generation": 2})

    hub = _PausingHub()
    app = create_api_app(cfg, db_engine=engine, hub_client=hub)
    app.state.clock = lambda: cur_now
    transport = httpx.ASGITransport(app=app)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r3-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            node = Node(
                id="node-r3-1",
                name="node-r3-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
                connection_epoch=1,
            )
            prof_del = BrowserProfile(
                id="prof-r3-del",
                name="prof-r3-del",
                mode=ProfileMode.PERSISTENT.value,
                status=ProfileStatus.DELETING.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            prof_rst = BrowserProfile(
                id="prof-r3-rst",
                name="prof-r3-rst",
                mode=ProfileMode.PERSISTENT.value,
                status=ProfileStatus.ACTIVE.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            prof_disp = BrowserProfile(
                id="prof-r3-disp",
                name="prof-r3-disp",
                mode=ProfileMode.PERSISTENT.value,
                status=ProfileStatus.ACTIVE.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            await s.flush()
            inst_del = BrowserInstance(
                id="inst-r3-del",
                node_id=node.id,
                profile_id=prof_del.id,
                generation=1,
                state=InstanceState.STOPPED.value,
            )
            inst_rst = BrowserInstance(
                id="inst-r3-rst",
                node_id=node.id,
                profile_id=prof_rst.id,
                generation=1,
                state=InstanceState.STOPPED.value,
            )
            inst_ren = BrowserInstance(
                id="inst-r3-ren",
                node_id=node.id,
                profile_id=prof_disp.id,
                generation=1,
                state=InstanceState.BUSY.value,
            )
            lease_ren = Lease(
                id="lease-r3-ren",
                instance_id=inst_ren.id,
                principal_id=adm.id,
                profile_id=prof_disp.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.ACTIVE.value,
                expires_at=cur_now + timedelta(seconds=10),
                grace_until=cur_now + timedelta(seconds=20),
            )
            acq = AcquisitionRequest(
                id="acq-r3-timeout",
                principal_id=adm.id,
                profile_id=None,
                request_json={
                    "profile_id": None,
                    "project_id": None,
                    "reuse": False,
                    "node_tags": [],
                    "browser": {},
                    "request_id": "req-acq-r3-timeout",
                    "key_id": None,
                    "session_id": None,
                },
                state=AcquisitionState.WAITING.value,
                deadline_at=cur_now + timedelta(seconds=30),
            )
            s.add(node)
            await s.flush()
            s.add_all([prof_del, prof_rst, prof_disp])
            await s.flush()
            s.add_all([inst_del, inst_rst, inst_ren])
            await s.flush()
            s.add_all([lease_ren, acq])
            await s.commit()

        # R3-P1-2 (dispatch): clock advances past deadline during CREATE_BROWSER -> no lease granted
        advance_clock_on_dispatch = True
        async with factory() as s:
            stats = await dispatch_waiting_acquisitions(
                s, settings=cfg, hub_client=hub, now_fn=lambda: cur_now
            )
            assert stats["fulfilled"] == 0
        async with factory() as s:
            acq_after = await s.get(AcquisitionRequest, "acq-r3-timeout")
            assert acq_after is not None and acq_after.state == AcquisitionState.EXPIRED.value
        advance_clock_on_dispatch = False

        # R3-P1-2 (renew): advance app.state.clock past grace_until -> API rejects renewal using live clock
        cur_now = cur_now + timedelta(seconds=60)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            h_adm = {"Authorization": f"Bearer {tok_adm}"}
            r_ren = await api.post(
                "/api/v1/leases/lease-r3-ren/renew",
                headers=h_adm,
                json={"ttl_seconds": 60},
            )
            assert r_ren.status_code == 409
            assert r_ren.json()["error"]["code"] == ErrorCode.LEASE_EXPIRED.value

            # R3-P1-4 (DELETING profile rejected on restart + reservation blocks concurrent profile delete)
            r_del_rst = await api.post("/api/v1/instances/inst-r3-del/restart", headers=h_adm)
            assert r_del_rst.status_code == 404

            hold_restart_create = True
            rst_task = asyncio.create_task(
                api.post("/api/v1/instances/inst-r3-rst/restart", headers=h_adm)
            )
            await create_entered.wait()
            async with factory() as check_s:
                res_row = (
                    await check_s.execute(
                        select(CapacityReservation).where(
                            CapacityReservation.profile_id == "prof-r3-rst",
                            CapacityReservation.status == "ACTIVE",
                        )
                    )
                ).scalar_one_or_none()
                assert res_row is not None
            r_prof_del = await api.delete(
                "/api/v1/profiles/prof-r3-rst",
                headers=h_adm,
                params={"confirm": "prof-r3-rst"},
            )
            assert r_prof_del.status_code == 409
            create_release.set()
            r_rst_ok = await rst_task
            assert r_rst_ok.status_code == 200
            hold_restart_create = False

        # R3-P1-3: Superseded claim_token rolls back caller writes & never overwrites winner record
        entered_fn = asyncio.Event()
        release_fn = asyncio.Event()
        fake_req = SimpleNamespace(app=app, client=None)

        async def _fn_superseded(sess: AsyncSession, pid_str: str) -> tuple[int, dict[str, Any]]:
            sess.add(
                BrowserProfile(
                    id=pid_str,
                    name=pid_str,
                    mode=ProfileMode.EPHEMERAL.value,
                    owner_id=adm.id,
                )
            )
            await sess.flush()
            entered_fn.set()
            await release_fn.wait()
            return 201, {"profile_id": pid_str, "stale": True}

        async with factory() as s1:
            t1 = asyncio.create_task(
                execute_idempotent(
                    fake_req,  # type: ignore[arg-type]
                    Response(),
                    session=s1,
                    principal_id=adm.id,
                    idempotency_key="r3-claim-completed",
                    method="POST",
                    path="/api/v1/profiles",
                    body_obj={"n": 1},
                    retention_hours=24,
                    now=cur_now,
                    fn=lambda: _fn_superseded(s1, "prof-r3-rollback-1"),
                    commit_in_caller_session=True,
                )
            )
            await entered_fn.wait()
            async with factory() as s2:
                rec = (
                    await s2.execute(
                        select(IdempotencyRecord).where(
                            IdempotencyRecord.principal_id == adm.id,
                            IdempotencyRecord.key == "r3-claim-completed",
                        )
                    )
                ).scalar_one()
                rec.status_code = 201
                rec.response_json = {"winner": True, "claim_token": "winner-token"}
                await s2.commit()
            release_fn.set()
            res_sup = await t1
            assert res_sup == {"winner": True, "claim_token": "winner-token"}

        async with factory() as s_chk:
            assert await s_chk.get(BrowserProfile, "prof-r3-rollback-1") is None
            rec_chk = (
                await s_chk.execute(
                    select(IdempotencyRecord).where(
                        IdempotencyRecord.principal_id == adm.id,
                        IdempotencyRecord.key == "r3-claim-completed",
                    )
                )
            ).scalar_one()
            assert rec_chk.response_json["winner"] is True

        entered_fn.clear()
        release_fn.clear()
        async with factory() as s3:
            t2 = asyncio.create_task(
                execute_idempotent(
                    fake_req,  # type: ignore[arg-type]
                    Response(),
                    session=s3,
                    principal_id=adm.id,
                    idempotency_key="r3-claim-inflight",
                    method="POST",
                    path="/api/v1/profiles",
                    body_obj={"n": 2},
                    retention_hours=24,
                    now=cur_now,
                    fn=lambda: _fn_superseded(s3, "prof-r3-rollback-2"),
                    commit_in_caller_session=True,
                )
            )
            await entered_fn.wait()
            async with factory() as s4:
                rec2 = (
                    await s4.execute(
                        select(IdempotencyRecord).where(
                            IdempotencyRecord.principal_id == adm.id,
                            IdempotencyRecord.key == "r3-claim-inflight",
                        )
                    )
                ).scalar_one()
                rec2.response_json = {"_in_progress": True, "claim_token": "other-worker"}
                await s4.commit()
            release_fn.set()
            with pytest.raises(AppError) as err_sup:
                await t2
            assert err_sup.value.code == ErrorCode.LEASE_CONFLICT

        async with factory() as s_chk2:
            assert await s_chk2.get(BrowserProfile, "prof-r3-rollback-2") is None
    finally:
        await transport.aclose()
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round4_p1_p2_fixes() -> None:
    """Round4 regressions: quota cleanup, superseded CREATE, restart reconcile, ticket replay, 64M queue."""
    # R4-P2-2: Strict empty-queue max_bytes enforcement & wait_for_receive backpressure
    q = _BoundedFrameQueue(max_bytes=1024)
    assert await q.put("bytes", b"x" * 1025, 1025) is False
    assert await q.put("bytes", b"y" * 700, 700) is True
    recv_wait = asyncio.create_task(q.wait_for_receive(700))
    await asyncio.sleep(0.03)
    assert not recv_wait.done()
    assert await q.get() is not None
    await asyncio.sleep(0.03)
    # In-flight bytes remain budgeted until complete() runs after send finishes
    assert not recv_wait.done()
    await q.complete(700)
    assert await recv_wait is True
    await q.finish()

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    now = datetime.now(UTC)
    mode_state: dict[str, Any] = {
        "create_entered": asyncio.Event(),
        "create_release": asyncio.Event(),
        "hold_create": False,
        "fail_create_timeout": False,
        "get_browser_state": "READY",
        "stop_fails": False,
        "stopped_ids": [],
    }

    class _R4Hub(HubClient):
        def __init__(self) -> None:
            super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")

        async def send_command(
            self,
            node_id: str,
            *,
            command_type: MessageType,
            payload: Any,
            request_id: str,
            deadline_seconds: float = 15.0,
        ) -> CommandResultPayload:
            if command_type == MessageType.CREATE_BROWSER:
                if mode_state["hold_create"]:
                    mode_state["create_entered"].set()
                    await mode_state["create_release"].wait()
                if mode_state["fail_create_timeout"]:
                    raise AppError(
                        ErrorCode.CHROME_START_TIMEOUT, "Timed out awaiting Chrome", retryable=True
                    )
                return CommandResultPayload(ok=True, command_type=command_type, data={"generation": 1})
            if command_type == MessageType.GET_BROWSER:
                if mode_state["get_browser_state"] == "NOT_FOUND":
                    return CommandResultPayload(
                        ok=False,
                        command_type=command_type,
                        error_code=ErrorCode.NOT_FOUND,
                        error_message="Not found",
                    )
                return CommandResultPayload(
                    ok=True,
                    command_type=command_type,
                    data={"state": mode_state["get_browser_state"], "generation": 1},
                )
            if command_type == MessageType.STOP_BROWSER:
                if mode_state["stop_fails"]:
                    raise AppError(ErrorCode.NODE_OFFLINE, "Node disconnected", retryable=True)
                mode_state["stopped_ids"].append(payload.instance_id)
                return CommandResultPayload(ok=True, command_type=command_type, data={})
            return CommandResultPayload(ok=True, command_type=command_type, data={})

    hub = _R4Hub()
    app1 = create_api_app(cfg, db_engine=engine, hub_client=hub)
    app2 = create_api_app(cfg, db_engine=engine, hub_client=hub)
    t1 = httpx.ASGITransport(app=app1)
    t2 = httpx.ASGITransport(app=app2)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s,
                name="r4-adm",
                principal_type=PrincipalType.USER,
                role=PrincipalRole.PLATFORM_ADMIN,
                max_concurrent_leases=2,
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            node = Node(
                id="node-r4-1",
                name="node-r4-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
                connection_epoch=1,
            )
            prof = BrowserProfile(
                id="prof-r4-rst",
                name="prof-r4-rst",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            prof2 = BrowserProfile(
                id="prof-r4-tkt",
                name="prof-r4-tkt",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            inst_rst = BrowserInstance(
                id="inst-r4-rst",
                node_id=node.id,
                profile_id=prof.id,
                generation=1,
                state=InstanceState.STOPPED.value,
            )
            inst_tkt = BrowserInstance(
                id="inst-r4-tkt",
                node_id=node.id,
                profile_id=prof2.id,
                generation=1,
                state=InstanceState.BUSY.value,
            )
            lease_tkt = Lease(
                id="lease-r4-tkt",
                instance_id=inst_tkt.id,
                principal_id=adm.id,
                profile_id=prof2.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.ACTIVE.value,
                expires_at=now + timedelta(minutes=5),
            )
            s.add(node)
            await s.flush()
            s.add_all([prof, prof2])
            await s.flush()
            s.add_all([inst_rst, inst_tkt])
            await s.flush()
            s.add(lease_tkt)
            await s.commit()

        h_adm = {"Authorization": f"Bearer {tok_adm}"}
        async with (
            httpx.AsyncClient(transport=t1, base_url="http://app1") as api1,
            httpx.AsyncClient(transport=t2, base_url="http://app2") as api2,
        ):
            # R4-P2-1: Cross-process connect-ticket idempotency replay without RAM cache
            r_ct1 = await api1.post(
                "/api/v1/leases/lease-r4-tkt/connect-ticket",
                headers={**h_adm, "Idempotency-Key": "r4-cross-proc-tkt"},
            )
            assert r_ct1.status_code == 200
            r_ct2 = await api2.post(
                "/api/v1/leases/lease-r4-tkt/connect-ticket",
                headers={**h_adm, "Idempotency-Key": "r4-cross-proc-tkt"},
            )
            assert r_ct2.status_code == 200
            assert r_ct2.json()["cdp_url"] == r_ct1.json()["cdp_url"]
            secret_ct = r_ct1.json()["cdp_url"].split("ticket=")[1]
            async with factory() as s:
                ct_row = (
                    await s.execute(select(ConnectTicket).where(ConnectTicket.lease_id == "lease-r4-tkt"))
                ).scalar_one()
                assert ct_row.ticket_hash == hash_secret(cfg.auth.server_pepper, secret_ct)

            # R4-P1-1: Quota check fails AFTER CREATE_BROWSER -> no UnboundLocalError, ephemeral stopped
            mode_state["hold_create"] = True
            mode_state["stopped_ids"].clear()
            acq_q_task = asyncio.create_task(
                api1.post(
                    "/api/v1/leases/acquire",
                    headers=h_adm,
                    json={"wait_timeout_seconds": 0},
                )
            )
            await mode_state["create_entered"].wait()
            async with factory() as s:
                p_upd = await s.get(Principal, adm.id)
                assert p_upd is not None
                p_upd.max_concurrent_leases = 1  # Already holds lease-r4-tkt
                await s.commit()
            mode_state["create_release"].set()
            r_q_fail = await acq_q_task
            assert r_q_fail.status_code == 429
            assert len(mode_state["stopped_ids"]) == 1
            stopped_iid = mode_state["stopped_ids"][0]
            async with factory() as s:
                inst_q = await s.get(BrowserInstance, stopped_iid)
                assert inst_q is not None and inst_q.state == InstanceState.STOPPED.value
                p_restore = await s.get(Principal, adm.id)
                assert p_restore is not None
                p_restore.max_concurrent_leases = 5
                await s.commit()

            # R4-P1-2: Superseded acquire idempotency cleans up Worker instance & persists when offline
            mode_state["create_entered"].clear()
            mode_state["create_release"].clear()
            mode_state["hold_create"] = True
            mode_state["stop_fails"] = True
            acq_sup_task = asyncio.create_task(
                api1.post(
                    "/api/v1/leases/acquire",
                    headers={**h_adm, "Idempotency-Key": "r4-acq-superseded"},
                    json={"wait_timeout_seconds": 0},
                )
            )
            await mode_state["create_entered"].wait()
            async with factory() as s:
                rec = (
                    await s.execute(
                        select(IdempotencyRecord).where(
                            IdempotencyRecord.principal_id == adm.id,
                            IdempotencyRecord.key == "r4-acq-superseded",
                        )
                    )
                ).scalar_one()
                rec.status_code = 201
                rec.response_json = {"winner": True, "claim_token": "winner-acq"}
                await s.commit()
            mode_state["create_release"].set()
            r_sup = await acq_sup_task
            assert r_sup.status_code == 201 and r_sup.json() == {"winner": True, "claim_token": "winner-acq"}
            mode_state["hold_create"] = False
            mode_state["stop_fails"] = False

            async with factory() as s:
                # Pending cleanup must be persisted for the rolled-back acquire (STOPPING + cleanup_pending)
                pending = (
                    await s.execute(
                        select(BrowserInstance).where(BrowserInstance.cleanup_pending.is_(True))
                    )
                ).scalars().all()
                assert len(pending) == 1
                assert len((await s.execute(select(Lease))).scalars().all()) == 1  # Only lease-r4-tkt!
                # Once node recovers, scan_pending_cleanups finishes stopping it cleanly
                cleaned = await scan_pending_cleanups(s, hub_client=hub, now=now)
                assert cleaned >= 1

            # R4-P1-3: Admin restart reconciles GET_BROWSER when CREATE_BROWSER times out
            # Case A: Worker created instance & stop fails -> CONSUMED + cleanup_pending + blocks delete
            mode_state["fail_create_timeout"] = True
            mode_state["get_browser_state"] = "READY"
            mode_state["stop_fails"] = True
            r_rst_unc = await api1.post("/api/v1/instances/inst-r4-rst/restart", headers=h_adm)
            assert r_rst_unc.status_code == 504
            async with factory() as s:
                pending_rst = (
                    await s.execute(
                        select(BrowserInstance).where(
                            BrowserInstance.profile_id == "prof-r4-rst",
                            BrowserInstance.cleanup_pending.is_(True),
                        )
                    )
                ).scalar_one_or_none()
                assert pending_rst is not None
                res_rst = (
                    await s.execute(
                        select(CapacityReservation).where(
                            CapacityReservation.profile_id == "prof-r4-rst",
                        )
                    )
                ).scalar_one()
                assert res_rst.status == "CONSUMED"
            r_del_blk = await api1.delete(
                "/api/v1/profiles/prof-r4-rst",
                headers=h_adm,
                params={"confirm": "prof-r4-rst"},
            )
            assert r_del_blk.status_code == 409

            # Clear pending restart via scan_pending_cleanups, then verify NOT_FOUND -> RELEASED
            mode_state["stop_fails"] = False
            async with factory() as s:
                await scan_pending_cleanups(s, hub_client=hub, now=now)
            mode_state["get_browser_state"] = "NOT_FOUND"
            r_rst_nf = await api1.post("/api/v1/instances/inst-r4-rst/restart", headers=h_adm)
            assert r_rst_nf.status_code == 504
            async with factory() as s:
                res_list = (
                    await s.execute(
                        select(CapacityReservation).where(
                            CapacityReservation.profile_id == "prof-r4-rst"
                        )
                    )
                ).scalars().all()
                assert any(r.status == "RELEASED" for r in res_list)
    finally:
        await t1.aclose()
        await t2.aclose()
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round5_p1_p2_fixes() -> None:
    """Round5 regressions: reservation claim/reconcile vs finish, ws=websockets, consumed ticket 200."""
    import uvicorn
    from rbp_control.hub.cli import build_hub_uvicorn_kwargs

    # R5-P2-1 & R6-P2-1: Hub CLI forces BoundedWebSocketProtocol so at most 1 frame buffers in WS layer
    opts = build_hub_uvicorn_kwargs(host="127.0.0.1", port=8001)
    assert opts["ws"] == "rbp_control.hub.ws_protocol:BoundedWebSocketProtocol"
    assert opts["ws_max_queue"] == 1
    assert opts["ws_max_size"] == ControlSettings().cdp_gateway.max_message_mb * 1024 * 1024
    uv_cfg = uvicorn.Config(lambda *_a: None, **opts)
    uv_cfg.load()
    assert uv_cfg.ws_protocol_class is not None
    assert uv_cfg.ws_protocol_class.__name__ == "BoundedWebSocketProtocol"

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    registry = NodeConnectionRegistry(offline_after_seconds=35)
    coord = TunnelCoordinator()
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry, coordinator=coord)
    now = datetime.now(UTC)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    hub_port = sock.getsockname()[1]
    sock.close()
    hub_srv = uvicorn.Server(
        uvicorn.Config(
            hub_app, host="127.0.0.1", port=hub_port, ws="websockets", ws_max_queue=1, log_level="warning"
        )
    )
    hub_task = asyncio.create_task(hub_srv.serve())
    for _ in range(100):
        if hub_srv.started:
            break
        await asyncio.sleep(0.05)

    r5_state: dict[str, Any] = {
        "create_entered": asyncio.Event(),
        "create_release": asyncio.Event(),
        "get_entered": asyncio.Event(),
        "get_release": asyncio.Event(),
        "hold_create": False,
        "hold_get": False,
    }

    class _RaceHub(HubClient):
        def __init__(self) -> None:
            super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")

        async def send_command(
            self,
            node_id: str,
            *,
            command_type: MessageType,
            payload: Any,
            request_id: str,
            deadline_seconds: float = 15.0,
        ) -> CommandResultPayload:
            if command_type == MessageType.CREATE_BROWSER:
                if r5_state["hold_create"]:
                    r5_state["create_entered"].set()
                    await r5_state["create_release"].wait()
                return CommandResultPayload(ok=True, command_type=command_type, data={"generation": 1})
            if command_type == MessageType.GET_BROWSER:
                if r5_state["hold_get"]:
                    r5_state["get_entered"].set()
                    await r5_state["get_release"].wait()
                return CommandResultPayload(
                    ok=True,
                    command_type=command_type,
                    data={"state": "READY", "generation": 1},
                )
            return CommandResultPayload(ok=True, command_type=command_type, data={})

    hub = _RaceHub()
    app = create_api_app(cfg, db_engine=engine, hub_client=hub)
    transport = httpx.ASGITransport(app=app)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r5-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            node = Node(
                id="node-r5-1",
                name="node-r5-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
                connection_epoch=1,
            )
            prof_exp = BrowserProfile(
                id="prof-r5-exp",
                name="prof-r5-exp",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            prof_tkt = BrowserProfile(
                id="prof-r5-tkt",
                name="prof-r5-tkt",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            inst_exp = BrowserInstance(
                id="inst-r5-exp",
                node_id=node.id,
                profile_id=prof_exp.id,
                generation=1,
                state=InstanceState.STOPPED.value,
            )
            inst_tkt = BrowserInstance(
                id="inst-r5-tkt",
                node_id=node.id,
                profile_id=prof_tkt.id,
                generation=1,
                state=InstanceState.BUSY.value,
            )
            lease_tkt = Lease(
                id="lease-r5-tkt",
                instance_id=inst_tkt.id,
                principal_id=adm.id,
                profile_id=prof_tkt.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.ACTIVE.value,
                expires_at=now + timedelta(minutes=5),
            )
            exp_res = CapacityReservation(
                id="res-r5-expired-unreconciled",
                node_id=node.id,
                profile_id=prof_exp.id,
                request_id="req-r5-exp",
                instance_id="inst-r5-unc",
                status="ACTIVE",
                expires_at=now - timedelta(minutes=2),
            )
            s.add(node)
            await s.flush()
            s.add_all([prof_exp, prof_tkt])
            await s.flush()
            s.add_all([inst_exp, inst_tkt])
            await s.flush()
            s.add_all([lease_tkt, exp_res])
            await s.commit()

        h_adm = {"Authorization": f"Bearer {tok_adm}"}
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            # R5-P2-2: Consumed / expired connect-ticket STILL replays original 200 idempotently
            r_ct1 = await api.post(
                "/api/v1/leases/lease-r5-tkt/connect-ticket",
                headers={**h_adm, "Idempotency-Key": "r5-consumed-exp-idem"},
            )
            assert r_ct1.status_code == 200
            url1 = r_ct1.json()["cdp_url"]
            secret1 = url1.split("ticket=")[1]
            async with factory() as s:
                ct_row = (
                    await s.execute(
                        select(ConnectTicket).where(ConnectTicket.lease_id == "lease-r5-tkt")
                    )
                ).scalar_one()
                ct_row.consumed_at = now
                ct_row.expires_at = now - timedelta(minutes=1)
                await s.commit()
            r_ct2 = await api.post(
                "/api/v1/leases/lease-r5-tkt/connect-ticket",
                headers={**h_adm, "Idempotency-Key": "r5-consumed-exp-idem"},
            )
            assert r_ct2.status_code == 200
            assert r_ct2.json()["cdp_url"] == url1
            with pytest.raises((websockets.exceptions.WebSocketException, OSError)):
                async with websockets.connect(f"ws://127.0.0.1:{hub_port}/cdp/connect?ticket={secret1}"):
                    pass

            # R5-P1-2 (a): Expired-but-unreconciled ACTIVE reservation still blocks delete & restart!
            r_del = await api.delete(
                "/api/v1/profiles/prof-r5-exp",
                headers=h_adm,
                params={"confirm": "prof-r5-exp"},
            )
            assert r_del.status_code == 409
            r_rst = await api.post("/api/v1/instances/inst-r5-exp/restart", headers=h_adm)
            assert r_rst.status_code == 409
            async with factory() as s:
                still_active = await s.get(CapacityReservation, "res-r5-expired-unreconciled")
                assert still_active is not None and still_active.status == "ACTIVE"

            # Reconcile res-r5-expired-unreconciled first
            async with factory() as s:
                await scan_pending_cleanups(s, hub_client=hub, now=now)
                s_inst = await s.get(BrowserInstance, "inst-r5-unc")
                assert s_inst is not None and s_inst.state == InstanceState.STOPPED.value

            # R5-P1-2 (b): Reconciler claims RECONCILING before GET_BROWSER -> slow acquire cannot finish
            r5_state["hold_create"] = True
            r5_state["hold_get"] = True
            acq_task = asyncio.create_task(
                api.post(
                    "/api/v1/leases/acquire",
                    headers=h_adm,
                    json={"wait_timeout_seconds": 0},
                )
            )
            await r5_state["create_entered"].wait()

            async def _run_scanner() -> int:
                async with factory() as ss:
                    return await scan_pending_cleanups(
                        ss, hub_client=hub, now=now + timedelta(minutes=10)
                    )

            scan_task = asyncio.create_task(_run_scanner())
            await r5_state["get_entered"].wait()
            async with factory() as s:
                rec_claim = (
                    await s.execute(
                        select(CapacityReservation).where(CapacityReservation.status == "RECONCILING")
                    )
                ).scalar_one_or_none()
                assert rec_claim is not None

            # Now CREATE_BROWSER completes while reconciler holds RECONCILING -> acquire refuses grant!
            r5_state["create_release"].set()
            r_acq = await acq_task
            assert r_acq.status_code != 201 and r_acq.status_code != 200
            r5_state["get_release"].set()
            assert await scan_task >= 1
            async with factory() as s:
                all_leases = (await s.execute(select(Lease))).scalars().all()
                assert [lease_r.id for lease_r in all_leases] == ["lease-r5-tkt"]
    finally:
        hub_srv.should_exit = True
        await hub_task
        await transport.aclose()
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round6_p1_p2_fixes() -> None:
    """Round6 regressions: reconcile claim-token/terminal guard & BoundedWebSocketProtocol."""
    from collections import deque

    from rbp_control.hub.ws_protocol import BoundedWebSocketProtocol
    from rbp_control.leases.service import reconcile_uncertain_create

    # R6-P2-1: BoundedWebSocketProtocol must wait for queue room BEFORE calling read_message()
    proto = BoundedWebSocketProtocol.__new__(BoundedWebSocketProtocol)
    proto.loop = asyncio.get_running_loop()
    proto.max_queue = 1
    proto.messages = deque()
    proto._put_message_waiter = None
    proto._pop_message_waiter = None

    read_calls = 0

    async def _fake_read_message() -> bytes | None:
        nonlocal read_calls
        read_calls += 1
        if read_calls == 1:
            return b"msg-1"
        if read_calls == 2:
            return b"msg-2"
        return None

    proto.read_message = _fake_read_message  # type: ignore[method-assign]
    td_task = asyncio.create_task(proto.transfer_data())
    await asyncio.sleep(0.03)
    assert read_calls == 1
    assert list(proto.messages) == [b"msg-1"]
    # Drain queued msg-1 and unblock _put_message_waiter -> only then read_message() runs again
    proto.messages.popleft()
    if proto._put_message_waiter is not None:
        proto._put_message_waiter.set_result(None)
    await asyncio.sleep(0.03)
    assert read_calls >= 2
    if not td_task.done():
        td_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await td_task

    # R6-P1-2: reconcile_uncertain_create checks active claim_token & protects RELEASED/CONSUMED
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    now = datetime.now(UTC)
    get_entered = asyncio.Event()
    get_release = asyncio.Event()

    class _SlowGetHub(HubClient):
        def __init__(self) -> None:
            super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")

        async def send_command(
            self,
            node_id: str,
            *,
            command_type: MessageType,
            payload: Any,
            request_id: str,
            deadline_seconds: float = 15.0,
        ) -> CommandResultPayload:
            if command_type == MessageType.GET_BROWSER:
                get_entered.set()
                await get_release.wait()
                raise AppError(ErrorCode.NODE_OFFLINE, "timeout/offline", retryable=True)
            return CommandResultPayload(ok=True, command_type=command_type, data={})

    hub = _SlowGetHub()
    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r6-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            node = Node(
                id="node-r6-1",
                name="node-r6-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
                connection_epoch=1,
            )
            prof = BrowserProfile(
                id="prof-r6-1",
                name="prof-r6-1",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            res = CapacityReservation(
                id="res-r6-1",
                node_id=node.id,
                profile_id=prof.id,
                request_id="req-r6-init",
                instance_id="inst-r6-1",
                status="ACTIVE",
                expires_at=now + timedelta(seconds=30),
            )
            s.add(node)
            await s.flush()
            s.add(prof)
            await s.flush()
            s.add(res)
            await s.commit()

        # Worker A claims RECONCILING and pauses inside GET_BROWSER
        async def _reconcile_a() -> bool | None:
            async with factory() as sa:
                return await reconcile_uncertain_create(
                    sa,
                    hub_client=hub,
                    reservation_id="res-r6-1",
                    instance_id="inst-r6-1",
                    node_id="node-r6-1",
                    profile_id="prof-r6-1",
                    profile_mode=ProfileMode.PERSISTENT.value,
                    claim_unfinalized_only=False,
                    now=now,
                )

        task_a = asyncio.create_task(_reconcile_a())
        await get_entered.wait()

        # Sync error handler (claim_unfinalized_only=False) CANNOT steal active RECONCILING claim
        async with factory() as sb:
            res_b = await reconcile_uncertain_create(
                sb,
                hub_client=hub,
                reservation_id="res-r6-1",
                instance_id="inst-r6-1",
                node_id="node-r6-1",
                profile_id="prof-r6-1",
                profile_mode=ProfileMode.PERSISTENT.value,
                claim_unfinalized_only=False,
                now=now,
            )
            assert res_b is None

        # Simulate another task having already completed cleanup -> RELEASED while Task A stalled
        async with factory() as sc:
            row_c = await sc.get(CapacityReservation, "res-r6-1")
            assert row_c is not None and row_c.status == "RECONCILING"
            row_c.status = "RELEASED"
            await sc.commit()

        # Now Task A's slow GET_BROWSER fails -> MUST NOT create STOPPING or flip RELEASED -> CONSUMED
        get_release.set()
        res_a = await task_a
        assert res_a is None
        async with factory() as sd:
            row_d = await sd.get(CapacityReservation, "res-r6-1")
            assert row_d is not None and row_d.status == "RELEASED"
            assert await sd.get(BrowserInstance, "inst-r6-1") is None
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round7_p1_p2_fixes() -> None:
    """R7-P1-1: scan_pending_cleanups continues batch after rollback. R7-P2-1: hub buffer validation."""
    from pydantic import ValidationError
    from rbp_control.config import CdpGatewaySettings
    from rbp_control.hub.gateway import TunnelCoordinator
    from rbp_control.leases.service import scan_pending_cleanups
    from rbp_protocol import CommandResultPayload, ErrorCode, PrincipalRole, PrincipalType

    # R7-P2-1: Buffer budget < 2 * max_message_mb fails loudly instead of silently shrinking cap
    with pytest.raises(ValidationError, match="buffer_limit_mb"):
        CdpGatewaySettings(max_message_mb=32, buffer_limit_mb=48)
    with pytest.raises(ValueError, match="buffer_limit_mb"):
        TunnelCoordinator(max_message_mb=32, buffer_limit_mb=48)

    valid_cfg = CdpGatewaySettings(max_message_mb=24, buffer_limit_mb=48)
    coord = TunnelCoordinator(
        buffer_limit_mb=valid_cfg.buffer_limit_mb,
        max_message_mb=valid_cfg.max_message_mb,
    )
    assert coord.max_message_bytes == 24 * 1024 * 1024
    assert coord.buffer_limit_bytes >= coord.max_message_bytes

    # R7-P1-1: Real PostgreSQL batch scan across rollback in reconcile_uncertain_create
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    now = datetime.now(UTC)
    node_id = "node-r7-1"

    class _RollThenReleaseHub(HubClient):
        def __init__(self) -> None:
            super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")

        async def send_command(
            self,
            node_id: str,
            *,
            command_type: MessageType,
            payload: Any,
            request_id: str,
            deadline_seconds: float = 15.0,
        ) -> CommandResultPayload:
            return CommandResultPayload(
                ok=False,
                command_type=command_type,
                error_code=ErrorCode.NOT_FOUND,
                error_message="absent",
            )

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r7-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            node = Node(
                id=node_id,
                name=node_id,
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
                connection_epoch=1,
            )
            p1 = BrowserProfile(
                id="prof-r7-1",
                name="prof-r7-1",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node_id,
            )
            p2 = BrowserProfile(
                id="prof-r7-2",
                name="prof-r7-2",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node_id,
            )
            p3 = BrowserProfile(
                id="prof-r7-3",
                name="prof-r7-3",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node_id,
            )
            s.add(node)
            await s.flush()
            s.add_all([p1, p2, p3])
            await s.flush()
            r1 = CapacityReservation(
                id="res-r7-1",
                node_id=node_id,
                profile_id=p1.id,
                request_id="req-r7-1",
                instance_id="inst-r7-1",
                status="ACTIVE",
                expires_at=now - timedelta(seconds=10),
            )
            r2 = CapacityReservation(
                id="res-r7-2",
                node_id=node_id,
                profile_id=p2.id,
                request_id="req-r7-2",
                instance_id="inst-r7-2",
                status="ACTIVE",
                expires_at=now - timedelta(seconds=10),
            )
            r3 = CapacityReservation(
                id="res-r7-3",
                node_id=node_id,
                profile_id=p3.id,
                request_id="req-r7-3",
                instance_id="inst-r7-3",
                status="ACTIVE",
                expires_at=now - timedelta(seconds=10),
            )
            s.add_all([r1, r2, r3])
            await s.commit()

        # Lock r1 FOR UPDATE in another session so skip_locked=True skips it and triggers
        # rollback() in reconcile_uncertain_create; sibling reservations r2 & r3 still complete.
        async with factory() as blocker:
            locked = (
                await blocker.execute(
                    select(CapacityReservation)
                    .where(CapacityReservation.id == "res-r7-1")
                    .with_for_update()
                )
            ).scalar_one()
            assert locked.status == "ACTIVE"

            async with factory() as scan_session:
                cleaned = await scan_pending_cleanups(
                    scan_session, hub_client=_RollThenReleaseHub(), now=now
                )
                assert cleaned == 2

            await blocker.commit()

        async with factory() as verify_s:
            v1 = await verify_s.get(CapacityReservation, "res-r7-1")
            v2 = await verify_s.get(CapacityReservation, "res-r7-2")
            v3 = await verify_s.get(CapacityReservation, "res-r7-3")
            assert v1 is not None and v1.status == "ACTIVE"
            assert v2 is not None and v2.status == "RELEASED"
            assert v3 is not None and v3.status == "RELEASED"
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round9_p2_failed_instance_event_sets_cleanup_pending_and_scanner_retries() -> None:
    """R9-P2: INSTANCE_EVENT(FAILED) marks cleanup_pending=True so scan_pending_cleanups retries STOP."""
    import uvicorn
    from rbp_control.hub.app import create_hub_app
    from rbp_control.leases.service import scan_pending_cleanups
    from rbp_protocol import CommandResultPayload, PrincipalRole, PrincipalType

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    now = datetime.now(UTC)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_sock:
        s_sock.bind(("127.0.0.1", 0))
        hub_port = int(s_sock.getsockname()[1])

    hub_app = create_hub_app(settings=cfg)
    config = uvicorn.Config(hub_app, host="127.0.0.1", port=hub_port, log_level="warning")
    server = uvicorn.Server(config)
    srv_task = asyncio.create_task(server.serve())
    raw_node_cred, cred_hash = generate_node_credential("node-r9-1", cfg.auth.server_pepper)

    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)

        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r9-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            node = Node(
                id="node-r9-1",
                name="node-r9-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
                connection_epoch=1,
            )
            s.add(node)
            await s.flush()
            s.add(
                NodeCredential(
                    id="nc-r9-1",
                    node_id="node-r9-1",
                    secret_hash=cred_hash,
                    expires_at=now + timedelta(days=30),
                )
            )
            s.add(
                BrowserProfile(
                    id="prof-r9-1",
                    name="prof-r9-1",
                    mode=ProfileMode.EPHEMERAL.value,
                    owner_id=adm.id,
                    home_node_id="node-r9-1",
                    status=ProfileStatus.ACTIVE.value,
                )
            )
            await s.flush()
            s.add(
                BrowserInstance(
                    id="inst-r9-1",
                    profile_id="prof-r9-1",
                    node_id="node-r9-1",
                    state=InstanceState.BUSY.value,
                    generation=1,
                    cleanup_pending=False,
                )
            )
            await s.commit()

        ws_url = f"ws://127.0.0.1:{hub_port}/ws/v1/nodes/control"
        async with websockets.connect(
            ws_url, additional_headers={"Authorization": f"Bearer {raw_node_cred}"}
        ) as ws:
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_HELLO,
                        node_id="node-r9-1",
                        connection_epoch=0,
                        payload=NodeHelloPayload(
                            worker_version="0.1.0",
                            os_version="Windows-10",
                            windows_session_id=1,
                            windows_username="devman",
                            interactive_session=True,
                            chrome_version="157.0.0.0",
                            max_instances=4,
                            cpu_cores=4,
                            total_memory_mb=16384,
                        ),
                    )
                )
            )
            _, welcome_pay = decode_control_message(await ws.recv())
            epoch = welcome_pay.connection_epoch  # type: ignore[attr-defined]
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_SNAPSHOT,
                        node_id="node-r9-1",
                        connection_epoch=epoch,
                        payload=NodeSnapshotPayload(
                            instances=[
                                InstanceSummary(
                                    instance_id="inst-r9-1",
                                    profile_id="prof-r9-1",
                                    profile_mode=ProfileMode.EPHEMERAL,
                                    state=InstanceState.BUSY,
                                    generation=1,
                                )
                            ]
                        ),
                    )
                )
            )
            ack_env, _ = decode_control_message(await ws.recv())
            assert ack_env.type == MessageType.SNAPSHOT_ACK

            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.INSTANCE_EVENT,
                        node_id="node-r9-1",
                        connection_epoch=epoch,
                        payload=InstanceEventPayload(
                            instance_id="inst-r9-1",
                            generation=1,
                            state=InstanceState.FAILED,
                            reason="chrome_crashed",
                        ),
                    )
                )
            )
            await asyncio.sleep(0.25)

        async with factory() as s:
            inst_failed = await s.get(BrowserInstance, "inst-r9-1")
            assert inst_failed is not None
            assert inst_failed.state == InstanceState.FAILED.value
            assert inst_failed.cleanup_pending is True

        class _StubStopHub(HubClient):
            def __init__(self) -> None:
                super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")
                self.stop_calls = 0

            async def send_command(
                self,
                node_id: str,
                *,
                command_type: MessageType,
                payload: Any,
                request_id: str,
                deadline_seconds: float = 15.0,
            ) -> CommandResultPayload:
                self.stop_calls += 1
                return CommandResultPayload(ok=True, command_type=command_type, data={})

        stub_hub = _StubStopHub()
        async with factory() as s:
            cleaned = await scan_pending_cleanups(s, hub_client=stub_hub, now=now)
            assert cleaned >= 1
            assert stub_hub.stop_calls == 1

        async with factory() as s:
            inst_done = await s.get(BrowserInstance, "inst-r9-1")
            assert inst_done is not None
            assert inst_done.state == InstanceState.STOPPED.value
            assert inst_done.cleanup_pending is False
    finally:
        server.should_exit = True
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(srv_task, timeout=3.0)
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


def _read_ci_workflow_text() -> str:
    return (Path(__file__).resolve().parents[3] / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8"
    )


@pytest.mark.asyncio
async def test_round10_metrics_cookie_auth_and_mypy_ci_scope() -> None:
    """R10-P2-1: /metrics console cookie auth works cleanly. R10-P2-2: CI mypy matches package srcs."""
    from rbp_control.auth.service import create_console_session
    from rbp_control.db.session import create_engine_and_factory
    from rbp_protocol import PrincipalRole, PrincipalType

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    api_app = create_api_app(settings=cfg)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r10-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            adm_key, _ = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            _, adm_cookie = await create_console_session(
                s,
                principal=adm,
                api_key_id=adm_key.id,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
                idle_minutes=cfg.auth.console_session_idle_minutes,
            )
            op = await create_principal(
                s, name="r10-op", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            op_key, _ = await create_api_key(
                s,
                principal_id=op.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
            )
            _, op_cookie = await create_console_session(
                s,
                principal=op,
                api_key_id=op_key.id,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
                idle_minutes=cfg.auth.console_session_idle_minutes,
            )
            await s.commit()

        async with api_app.router.lifespan_context(api_app):
            transport = httpx.ASGITransport(app=api_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r_ok = await client.get("/metrics", cookies={"rbp_session": adm_cookie})
                assert r_ok.status_code == 200
                assert "rbp_" in r_ok.text

                r_forbid = await client.get("/metrics", cookies={"rbp_session": op_cookie})
                assert r_forbid.status_code == 403

        ci_text = await asyncio.to_thread(_read_ci_workflow_text)
        assert "uv run mypy packages/rbp-protocol/src packages/rbp-sdk/src" in ci_text
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round11_metrics_requires_admin_audit_scope_even_for_platform_admin() -> None:
    """R11-P2-1: /metrics must enforce admin:audit scope even for PLATFORM_ADMIN keys and cookies."""
    from rbp_control.auth.service import create_console_session
    from rbp_control.db.session import create_engine_and_factory
    from rbp_protocol import PrincipalRole, PrincipalType

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    api_app = create_api_app(settings=cfg)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s,
                name="r11-adm",
                principal_type=PrincipalType.USER,
                role=PrincipalRole.PLATFORM_ADMIN,
            )
            _, narrow_api_tok = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=["profile:read"],
            )
            narrow_sess_key, _ = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=["profile:read"],
            )
            _, narrow_cookie = await create_console_session(
                s,
                principal=adm,
                api_key_id=narrow_sess_key.id,
                scopes=["profile:read"],
                idle_minutes=cfg.auth.console_session_idle_minutes,
            )
            _, full_api_tok = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=["admin:audit"],
            )
            _, full_cookie = await create_console_session(
                s,
                principal=adm,
                api_key_id=narrow_sess_key.id,
                scopes=["admin:audit"],
                idle_minutes=cfg.auth.console_session_idle_minutes,
            )
            await s.commit()

        async with api_app.router.lifespan_context(api_app):
            transport = httpx.ASGITransport(app=api_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
                r_key_403 = await c.get(
                    "/metrics", headers={"Authorization": f"Bearer {narrow_api_tok}"}
                )
                assert r_key_403.status_code == 403

                r_cookie_403 = await c.get("/metrics", cookies={"rbp_session": narrow_cookie})
                assert r_cookie_403.status_code == 403

                r_key_200 = await c.get(
                    "/metrics", headers={"Authorization": f"Bearer {full_api_tok}"}
                )
                assert r_key_200.status_code == 200

                r_cookie_200 = await c.get("/metrics", cookies={"rbp_session": full_cookie})
                assert r_cookie_200.status_code == 200
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()



@pytest.mark.asyncio
async def test_round21_p1_fencing_node_creds_grant_lock_capture_auth_and_grace_deadline() -> None:
    """Round 21 P1-1..P1-6: ephemeral stop, node cred revoke vs handshake/rotate, capture auth, grace."""
    import uuid

    from rbp_control.auth.keys import hash_secret
    from rbp_control.captures.service import create_screenshot_capture
    from rbp_control.leases.service import (
        complete_lease_fencing,
        is_lease_connectable,
        issue_connect_ticket,
    )
    from rbp_control.nodes.service import (
        begin_node_connection,
        create_enroll_token,
        enroll_node,
        revoke_node_credentials,
        rotate_node_credential,
    )

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    now = datetime.now(UTC)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r21-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            p_admin_b = await create_principal(
                s, name="r21-pa-b", principal_type=PrincipalType.USER, role=PrincipalRole.PROJECT_ADMIN
            )
            op_a = await create_principal(
                s, name="r21-op-a", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            proj_a = Project(id=str(uuid.uuid4()), name="r21-proj-a", owner_id=adm.id)
            proj_b = Project(id=str(uuid.uuid4()), name="r21-proj-b", owner_id=adm.id)
            s.add_all([proj_a, proj_b])
            await s.flush()
            s.add(
                ProjectMember(
                    project_id=proj_b.id,
                    principal_id=p_admin_b.id,
                    role=PrincipalRole.PROJECT_ADMIN.value,
                )
            )

            # Enroll node for P1-2 & P1-3
            _tok_rec, raw_enroll = await create_enroll_token(
                s,
                created_by=adm.id,
                pepper=cfg.auth.server_pepper,
                display_name="r21-node",
                ttl_hours=24,
            )
            node, _cred_rec, raw_node_cred = await enroll_node(
                s,
                enroll_token=raw_enroll,
                pepper=cfg.auth.server_pepper,
                credential_ttl_days=30,
                requested_name="r21-node",
            )
            node_cred_hash = hash_secret(cfg.auth.server_pepper, raw_node_cred)
            await s.commit()

            # P1-2 & P1-3: Revoke node credentials, then verify begin_node_connection & rotate fail
            await revoke_node_credentials(
                s,
                node_id=node.id,
                actor_id=adm.id,
                request_id="r21-revoke-node",
            )
            await s.commit()

            from rbp_protocol import NodeHelloPayload

            hello = NodeHelloPayload(
                worker_version="0.1.0",
                protocol_version="1.0",
                os_version="Windows-11",
                chrome_version="135.0",
                windows_session_id=1,
                windows_username="worker",
                interactive_session=True,
                cpu_cores=8,
                total_memory_mb=16384,
                max_instances=4,
            )
            with pytest.raises(AppError) as exc_hello:
                await begin_node_connection(
                    s,
                    node_id=node.id,
                    hello=hello,
                    credential_hash=node_cred_hash,
                    now=now,
                )
            assert exc_hello.value.code == ErrorCode.UNAUTHENTICATED

            with pytest.raises(AppError) as exc_rot:
                await rotate_node_credential(
                    s,
                    node_id=node.id,
                    pepper=cfg.auth.server_pepper,
                    ttl_days=30,
                    grace_seconds=60,
                    initiating_credential_hash=node_cred_hash,
                    now=now,
                )
            assert exc_rot.value.code == ErrorCode.UNAUTHENTICATED
            node_id = node.id
            op_a_id = op_a.id
            proj_a_id = proj_a.id
            p_admin_b_id = p_admin_b.id
            await s.rollback()
            p_admin_b = await s.get(Principal, p_admin_b_id)
            op_a = await s.get(Principal, op_a_id)
            assert p_admin_b is not None and op_a is not None

            # P1-1: complete_lease_fencing(hub_client=None) without ephemeral_stop_confirmed
            # MUST keep ephemeral instance STOPPING + cleanup_pending=True (not STOPPED/DELETED)
            eph_prof = BrowserProfile(
                id=str(uuid.uuid4()),
                name="r21-eph",
                mode=ProfileMode.EPHEMERAL.value,
                status=ProfileStatus.ACTIVE.value,
                owner_id=op_a_id,
                project_id=proj_a_id,
                home_node_id=node_id,
            )
            eph_inst = BrowserInstance(
                id=str(uuid.uuid4()),
                node_id=node_id,
                profile_id=eph_prof.id,
                generation=1,
                state=InstanceState.BUSY.value,
                fenced_epoch=1,
                next_lease_epoch=2,
            )
            eph_lease = Lease(
                id=str(uuid.uuid4()),
                instance_id=eph_inst.id,
                principal_id=op_a_id,
                profile_id=eph_prof.id,
                node_id=node_id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.RELEASING.value,
                expires_at=now + timedelta(minutes=5),
            )
            s.add(eph_prof)
            await s.flush()
            s.add(eph_inst)
            await s.flush()
            s.add(eph_lease)
            await s.commit()

            await complete_lease_fencing(
                s,
                lease_id=eph_lease.id,
                hub_client=None,
                ephemeral_stop_confirmed=False,
                now=now,
            )
            await s.commit()
            refreshed_inst = await s.get(BrowserInstance, eph_inst.id)
            refreshed_prof = await s.get(BrowserProfile, eph_prof.id)
            assert refreshed_inst is not None
            assert refreshed_inst.state == InstanceState.STOPPING.value
            assert refreshed_inst.cleanup_pending is True
            assert refreshed_prof is not None
            assert refreshed_prof.status == ProfileStatus.DELETING.value

            # P1-5: PROJECT_ADMIN of proj_b MUST NOT screenshot an instance in proj_a leased to op_a
            pers_prof = BrowserProfile(
                id=str(uuid.uuid4()),
                name="r21-pers-a",
                mode=ProfileMode.PERSISTENT.value,
                status=ProfileStatus.ACTIVE.value,
                owner_id=op_a_id,
                project_id=proj_a_id,
                home_node_id=node_id,
            )
            pers_inst = BrowserInstance(
                id=str(uuid.uuid4()),
                node_id=node_id,
                profile_id=pers_prof.id,
                generation=1,
                state=InstanceState.BUSY.value,
                next_lease_epoch=2,
            )
            pers_lease = Lease(
                id=str(uuid.uuid4()),
                instance_id=pers_inst.id,
                principal_id=op_a_id,
                profile_id=pers_prof.id,
                node_id=node_id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.ACTIVE.value,
                expires_at=now + timedelta(minutes=5),
            )
            s.add(pers_prof)
            await s.flush()
            s.add(pers_inst)
            await s.flush()
            s.add(pers_lease)
            await s.commit()

            pa_b_ctx = AuthContext(
                principal=p_admin_b,
                role=PrincipalRole.PROJECT_ADMIN,
                effective_scopes=frozenset({"browser:screenshot"}),
                auth_method="api_key",
            )
            with pytest.raises(AppError) as exc_cap:
                await create_screenshot_capture(
                    s,
                    pa_b_ctx,
                    instance_id=pers_inst.id,
                    target_id="t1",
                    full_page=False,
                    max_height_px=2000,
                    fmt="png",
                    settings=cfg,
                    hub_client=None,  # type: ignore[arg-type]
                    db_engine=engine,
                    request_id="r21-cap-deny",
                    now=now,
                )
            assert exc_cap.value.code == ErrorCode.NOT_FOUND

            # P1-6: ACTIVE lease past actual grace window MUST be rejected by is_lease_connectable
            # and issue_connect_ticket even if scanner hasn't transitioned its state yet.
            pers_lease.expires_at = now - timedelta(seconds=120)
            pers_lease.grace_until = None
            await s.commit()
            assert is_lease_connectable(pers_lease, now=now, reconnect_grace_seconds=60) is False
            op_a_ctx = AuthContext(
                principal=op_a,
                role=PrincipalRole.OPERATOR,
                effective_scopes=frozenset({"browser:acquire"}),
                auth_method="api_key",
            )
            with pytest.raises(AppError) as exc_tkt:
                await issue_connect_ticket(
                    s,
                    op_a_ctx,
                    lease_id=pers_lease.id,
                    gateway_id="gw-1",
                    public_base_url="https://rbp.local",
                    reconnect_grace_seconds=60,
                    pepper=cfg.auth.server_pepper,
                    now=now,
                )
            assert exc_tkt.value.code == ErrorCode.LEASE_EXPIRED
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round21_p2_captures_config_readyz_and_cookie_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 21 P2-3, P2-4, P2-5, P2-7(server), P2-9, P2-11, P2-12."""
    import uuid

    from rbp_control.auth.keys import generate_opaque_token
    from rbp_control.captures.service import (
        delete_capture,
        fetch_capture_meta,
        handle_capture_upload,
        purge_expired_captures,
    )
    from rbp_control.captures.storage import LocalCaptureStore
    from rbp_control.health import get_required_alembic_heads
    from rbp_protocol import CaptureState

    # P2-11: Nested env var MUST override YAML config
    yaml_file = tmp_path / "control.yaml"
    yaml_file.write_text("service:\n  log_level: INFO\n  gateway_id: yaml-gw\n", encoding="utf-8")
    monkeypatch.setenv("RBP_SERVICE__LOG_LEVEL", "DEBUG")
    loaded_cfg = ControlSettings.from_yaml_and_env(yaml_file)
    assert loaded_cfg.service.log_level == "DEBUG"
    assert loaded_cfg.service.gateway_id == "yaml-gw"
    monkeypatch.delenv("RBP_SERVICE__LOG_LEVEL", raising=False)

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    app = create_api_app(cfg, db_engine=engine)
    transport = httpx.ASGITransport(app=app)
    now = datetime.now(UTC)

    try:
        # P2-12: /readyz returns 503 when alembic_version is behind required head
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            r_ok = await api.get("/readyz")
            assert r_ok.status_code == 200
            monkeypatch.setattr(
                "rbp_control.health.get_required_alembic_heads",
                lambda: frozenset({"deadbeef9999"}),
            )
            r_old = await api.get("/readyz")
            assert r_old.status_code == 503
            assert r_old.json()["reason"] == "migration_outdated"
            monkeypatch.setattr(
                "rbp_control.health.get_required_alembic_heads", get_required_alembic_heads
            )

        async with factory() as s:
            await _cleanup_all(s)
            op1 = await create_principal(
                s, name="r21-op1", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            op2 = await create_principal(
                s, name="r21-op2", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            _, tok1 = await create_api_key(
                s,
                principal_id=op1.id,
                pepper=cfg.auth.server_pepper,
                scopes=["browser:screenshot", "browser:acquire"],
            )
            _, tok2 = await create_api_key(
                s,
                principal_id=op2.id,
                pepper=cfg.auth.server_pepper,
                scopes=["browser:screenshot", "browser:acquire"],
            )
            node = Node(
                id="r21-node-2",
                name="r21-node-2",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
            )
            prof = BrowserProfile(
                id=str(uuid.uuid4()),
                name="r21-prof-2",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=op2.id,
                home_node_id=node.id,
            )
            inst = BrowserInstance(
                id=str(uuid.uuid4()),
                node_id=node.id,
                profile_id=prof.id,
                generation=1,
                state=InstanceState.BUSY.value,
                next_lease_epoch=2,
            )
            lease2 = Lease(
                id=str(uuid.uuid4()),
                instance_id=inst.id,
                principal_id=op2.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.ACTIVE.value,
                expires_at=now + timedelta(minutes=5),
            )
            raw_up_tok, up_hash = generate_opaque_token(cfg.auth.server_pepper)
            cap_op1 = Capture(
                id=str(uuid.uuid4()),
                instance_id=inst.id,
                target_id="t1",
                requester_id=op1.id,
                upload_token_hash="h1",
                upload_token_expires_at=now + timedelta(seconds=60),
                format="png",
                state=CaptureState.COMPLETED.value,
                expires_at=now + timedelta(days=7),
                created_at=now,
            )
            cap_op2_pending = Capture(
                id=str(uuid.uuid4()),
                instance_id=inst.id,
                target_id="t2",
                lease_id=lease2.id,
                lease_epoch=1,
                instance_generation=1,
                requester_id=op2.id,
                upload_token_hash=up_hash,
                upload_token_expires_at=now + timedelta(seconds=60),
                format="png",
                state=CaptureState.PENDING.value,
                expires_at=now + timedelta(days=7),
                created_at=now,
            )
            cap_stale_pending = Capture(
                id=str(uuid.uuid4()),
                instance_id=inst.id,
                target_id="t3",
                requester_id=op2.id,
                upload_token_hash="h3",
                upload_token_expires_at=now - timedelta(seconds=10),
                format="png",
                state=CaptureState.PENDING.value,
                expires_at=now + timedelta(days=7),
                created_at=now - timedelta(minutes=5),
            )
            s.add(node)
            await s.flush()
            s.add(prof)
            await s.flush()
            s.add(inst)
            await s.flush()
            s.add(lease2)
            await s.flush()
            s.add_all([cap_op1, cap_op2_pending, cap_stale_pending])
            await s.commit()

            # P2-3: op2 listing captures on inst MUST NOT see op1's capture
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
                r_list = await api.get(
                    f"/api/v1/instances/{inst.id}/captures",
                    headers={"Authorization": f"Bearer {tok2}"},
                )
                assert r_list.status_code == 200
                returned_ids = {c["id"] for c in r_list.json()}
                assert cap_op1.id not in returned_ids
                assert cap_op2_pending.id in returned_ids

                # P2-9: Console session cookie Max-Age is refreshed on subsequent requests
                r_login = await api.post("/api/v1/auth/session", json={"api_key": tok1})
                assert r_login.status_code == 200
                r_sess = await api.get("/api/v1/auth/session")
                assert r_sess.status_code == 200
                set_cookies = r_sess.headers.get_list("set-cookie")
                assert any("rbp_session=" in c and "Max-Age=" in c for c in set_cookies)
                assert any("rbp_csrf=" in c and "Max-Age=" in c for c in set_cookies)

            # P2-4: Deleting a PENDING capture prevents late upload from resurrecting it
            store = LocalCaptureStore(tmp_path / "caps")
            op2_ctx = AuthContext(
                principal=op2,
                role=PrincipalRole.OPERATOR,
                effective_scopes=frozenset({"browser:screenshot"}),
                auth_method="api_key",
            )
            await delete_capture(
                s, op2_ctx, capture_id=cap_op2_pending.id, capture_store=store, request_id="r21-del"
            )
            with pytest.raises(AppError) as exc_up:
                await handle_capture_upload(
                    s,
                    capture_id=cap_op2_pending.id,
                    upload_token=raw_up_tok,
                    body=b"\x89PNG\r\n\x1a\n" + b"\x00" * 32,
                    declared_sha256=None,
                    width=10,
                    height=10,
                    truncated=False,
                    max_upload_mb=10,
                    capture_store=store,
                    pepper=cfg.auth.server_pepper,
                    now=now,
                )
            assert exc_up.value.code == ErrorCode.UNAUTHENTICATED

            # P2-5: delete_object failure preserves object_key so purge_expired_captures retries
            obj_key = "r21/test-retry.png"
            await store.save_bytes(obj_key, b"pngdata")
            cap_fail_del = Capture(
                id=str(uuid.uuid4()),
                instance_id=inst.id,
                target_id="t4",
                requester_id=op2.id,
                upload_token_hash="h4",
                upload_token_expires_at=now + timedelta(seconds=60),
                format="png",
                object_key=obj_key,
                state=CaptureState.COMPLETED.value,
                expires_at=now + timedelta(days=7),
                created_at=now,
            )
            s.add(cap_fail_del)
            await s.commit()

            orig_del = store.delete_object
            fail_flag = {"fail": True}

            async def _flaky_del(k: str) -> None:
                if fail_flag["fail"]:
                    raise OSError("disk read-only")
                await orig_del(k)

            monkeypatch.setattr(store, "delete_object", _flaky_del)
            await delete_capture(
                s, op2_ctx, capture_id=cap_fail_del.id, capture_store=store, request_id="r21-del2"
            )
            reloaded = await s.get(Capture, cap_fail_del.id)
            assert reloaded is not None
            assert reloaded.state == CaptureState.EXPIRED.value
            assert reloaded.object_key == obj_key  # preserved for retry!

            fail_flag["fail"] = False
            await purge_expired_captures(s, capture_store=store, now=now)
            reloaded2 = await s.get(Capture, cap_fail_del.id)
            assert reloaded2 is not None
            assert reloaded2.object_key is None
            assert await store.read_bytes(obj_key) is None

            # P2-7 (server): Stale PENDING capture past upload_token_expires_at becomes FAILED
            stale_meta = await fetch_capture_meta(s, op2_ctx, capture_id=cap_stale_pending.id)
            assert stale_meta.state == CaptureState.FAILED.value
            assert stale_meta.error_code == ErrorCode.CAPTURE_TIMEOUT.value
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round22_p1_node_revoke_epoch_and_rotation_handoff() -> None:
    """Round 22 P1-1 (revoke epoch + post-register/snapshot check) & P2-4 (consecutive WS rotations)."""
    from rbp_control.nodes.service import (
        begin_node_connection,
        create_enroll_token,
        enroll_node,
        reconcile_node_snapshot,
        revoke_node_credentials,
        update_node_heartbeat,
        verify_node_connection_active,
    )
    from rbp_protocol import HeartbeatPayload, RotateCredentialPayload

    cfg = ControlSettings()
    cfg.node.credential_rotation_grace_seconds = 30
    engine, factory = create_engine_and_factory(cfg.database_url)
    clock_box = {"now": datetime.now(UTC)}
    registry = NodeConnectionRegistry(
        offline_after_seconds=35,
        clock=lambda: clock_box["now"],
    )
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    hub_port = sock.getsockname()[1]
    sock.close()
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(hub_app, host="127.0.0.1", port=hub_port, log_level="warning"))
    hub_task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r22-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, raw_enroll_1 = await create_enroll_token(
                s, created_by=adm.id, pepper=cfg.auth.server_pepper, display_name="r22-node-rev"
            )
            node1, _, cred1 = await enroll_node(
                s,
                enroll_token=raw_enroll_1,
                requested_name="r22-node-rev",
                pepper=cfg.auth.server_pepper,
                credential_ttl_days=30,
                request_id="r22-enr1",
                now=clock_box["now"],
            )
            _, raw_enroll_2 = await create_enroll_token(
                s, created_by=adm.id, pepper=cfg.auth.server_pepper, display_name="r22-node-rot"
            )
            node2, _, cred2 = await enroll_node(
                s,
                enroll_token=raw_enroll_2,
                requested_name="r22-node-rot",
                pepper=cfg.auth.server_pepper,
                credential_ttl_days=30,
                request_id="r22-enr2",
                now=clock_box["now"],
            )
            await s.commit()
            node1_id = node1.id
            node2_id = node2.id
            cred1_hash = hash_secret(cfg.auth.server_pepper, cred1)

            # P1-1: begin_node_connection succeeds, then admin revokes before register/snapshot
            hello = NodeHelloPayload(
                worker_version="1.0.0",
                protocol_version="1.0",
                os_version="Windows 11",
                chrome_version="135.0.0.0",
                windows_session_id=1,
                windows_username="rbp",
                interactive_session=True,
                max_instances=4,
                cpu_cores=8,
                total_memory_mb=16384,
            )
            b_node = await begin_node_connection(
                s, node_id=node1_id, hello=hello, credential_hash=cred1_hash, now=clock_box["now"]
            )
            old_epoch = b_node.connection_epoch
            await s.commit()

            rev_node = await revoke_node_credentials(
                s,
                node_id=node1_id,
                actor_id=adm.id,
                request_id="r22-rev",
                now=clock_box["now"],
            )
            assert rev_node.connection_epoch == old_epoch + 1
            assert rev_node.status == NodeState.OFFLINE.value
            await s.commit()

            # Post-register verification must reject stale epoch
            with pytest.raises(AppError) as exc_verify:
                await verify_node_connection_active(
                    s,
                    node_id=node1_id,
                    expected_connection_epoch=old_epoch,
                    credential_hash=cred1_hash,
                    now=clock_box["now"],
                )
            assert exc_verify.value.code == ErrorCode.STALE_EPOCH

            # Snapshot from revoked handshake must be rejected and NEVER flip OFFLINE -> ONLINE
            with pytest.raises(AppError) as exc_snap:
                await reconcile_node_snapshot(
                    s,
                    node_id=node1_id,
                    snapshot=NodeSnapshotPayload(instances=[], active_tunnels=[]),
                    request_id="r22-snap",
                    expected_connection_epoch=old_epoch,
                    credential_hash=cred1_hash,
                    now=clock_box["now"],
                )
            assert exc_snap.value.code == ErrorCode.STALE_EPOCH
            await s.rollback()

            # Stale heartbeat must be ignored and keep node OFFLINE
            hb_res = await update_node_heartbeat(
                s,
                node_id=node1_id,
                payload=HeartbeatPayload(
                    cpu_percent=10.0,
                    memory_used_mb=1024,
                    memory_available_mb=8192,
                    disk_free_mb=100000,
                    disk_free_percent=80.0,
                    max_instances=4,
                    instance_count=0,
                    interactive_session=True,
                ),
                expected_connection_epoch=old_epoch,
                now=clock_box["now"],
            )
            assert hb_res is None
            refreshed_n1 = await s.get(Node, node1_id)
            assert refreshed_n1 is not None and refreshed_n1.status == NodeState.OFFLINE.value

        # P2-4: Long-lived control WS rotates credential TWICE, with 2nd rotation after cred1 grace expires
        ws_url = f"ws://127.0.0.1:{hub_port}/ws/v1/nodes/control"
        async with websockets.connect(
            ws_url,
            additional_headers={"Authorization": f"Bearer {cred2}"},
        ) as ws:
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_HELLO,
                        node_id=node2_id,
                        connection_epoch=0,
                        payload=NodeHelloPayload(
                            worker_version="1.0.0",
                            protocol_version="1.1",
                            os_version="Windows 11",
                            chrome_version="135.0.0.0",
                            windows_session_id=1,
                            windows_username="rbp",
                            interactive_session=True,
                            max_instances=4,
                            cpu_cores=8,
                            total_memory_mb=16384,
                        ),
                    )
                )
            )
            wel_env, _ = decode_control_message(await ws.recv())
            assert wel_env.type == MessageType.NODE_WELCOME
            ep2 = wel_env.connection_epoch

            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_SNAPSHOT,
                        node_id=node2_id,
                        connection_epoch=ep2,
                        payload=NodeSnapshotPayload(instances=[], active_tunnels=[]),
                    )
                )
            )
            ack_env, _ = decode_control_message(await ws.recv())
            assert ack_env.type == MessageType.SNAPSHOT_ACK

            # First rotation
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.ROTATE_CREDENTIAL,
                        node_id=node2_id,
                        connection_epoch=ep2,
                        request_id="rot-1",
                        payload=RotateCredentialPayload(reason="scheduled_1"),
                    )
                )
            )
            rot1_env, rot1_payload = decode_control_message(await ws.recv())
            assert rot1_env.type == MessageType.COMMAND_RESULT
            assert isinstance(rot1_payload, CommandResultPayload) and rot1_payload.ok is True
            rotated_cred_1 = str(rot1_payload.data["node_credential"])
            assert rotated_cred_1 != cred2

            # Advance clock well beyond cred2's 30s grace window!
            clock_box["now"] = clock_box["now"] + timedelta(seconds=120)

            # Second rotation on the SAME persistent WS must use rotated_cred_1 and succeed!
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.ROTATE_CREDENTIAL,
                        node_id=node2_id,
                        connection_epoch=ep2,
                        request_id="rot-2",
                        payload=RotateCredentialPayload(reason="scheduled_2"),
                    )
                )
            )
            rot2_env, rot2_payload = decode_control_message(await ws.recv())
            assert rot2_env.type == MessageType.COMMAND_RESULT
            assert isinstance(rot2_payload, CommandResultPayload) and rot2_payload.ok is True
            assert str(rot2_payload.data["node_credential"]) != rotated_cred_1
    finally:
        server.should_exit = True
        await hub_task
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round22_p1_p2_scheduling_clock_profile_reload_and_fifo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 22 P1-2 (lock order), P2-1 (post-lock clock), P2-2 (profile reload), P2-3 (FIFO)."""
    from rbp_control.scheduling import service as sched_mod
    from rbp_control.scheduling.service import (
        _attempt_allocate_once,
        _verify_grant_auth,
        acquire_browser_lease,
        dispatch_waiting_acquisitions,
    )

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    base_now = datetime.now(UTC)
    hub_stub = _OfflineHubStub(should_fail=False)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            op = await create_principal(
                s, name="r22-op", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            k_exp, _ = await create_api_key(
                s,
                principal_id=op.id,
                pepper=cfg.auth.server_pepper,
                scopes=["browser:acquire", "profile:read"],
                expires_at=base_now + timedelta(seconds=5),
            )
            k_good, _ = await create_api_key(
                s,
                principal_id=op.id,
                pepper=cfg.auth.server_pepper,
                scopes=["browser:acquire", "profile:read"],
            )
            node_a = Node(
                id="node-r22-a",
                name="node-r22-a",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
            )
            node_b = Node(
                id="node-r22-b",
                name="node-r22-b",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
            )
            prof_failover = BrowserProfile(
                id="prof-r22-fo",
                name="prof-r22-fo",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=op.id,
                home_node_id=None,
            )
            prof_fifo = BrowserProfile(
                id="prof-r22-fifo",
                name="prof-r22-fifo",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=op.id,
                home_node_id=node_b.id,
            )
            s.add_all([node_a, node_b])
            await s.flush()
            s.add_all([prof_failover, prof_fifo])
            await s.flush()
            inst_fifo = BrowserInstance(
                id="inst-r22-fifo",
                node_id=node_b.id,
                profile_id=prof_fifo.id,
                generation=1,
                state=InstanceState.READY.value,
            )
            s.add(inst_fifo)
            await s.commit()
            op_id = op.id
            k_exp_id = k_exp.id
            k_good_id = k_good.id
            node_a_id = node_a.id
            node_b_id = node_b.id
            prof_failover_id = prof_failover.id
            prof_fifo_id = prof_fifo.id

            # P2-1: _verify_grant_auth reads live clock AFTER acquiring locks
            clock_calls = {"n": 0}

            def _advancing_clock() -> datetime:
                clock_calls["n"] += 1
                # Key expires at base_now + 5s; by the time lock is acquired, clock is +10s
                return base_now + timedelta(seconds=10)

            with pytest.raises(AppError) as exc_exp:
                await _verify_grant_auth(
                    s,
                    principal_id=op_id,
                    profile_id=None,
                    key_id=k_exp_id,
                    session_id=None,
                    now_fn=_advancing_clock,
                    lock=True,
                )
            assert exc_exp.value.code == ErrorCode.UNAUTHENTICATED
            assert clock_calls["n"] == 1
            await s.rollback()

            # P2-2: Candidate node becomes draining right before FOR UPDATE -> rollback() happens,
            # next attempt MUST reload BrowserProfile without MissingGreenlet and succeed on node_b!
            orig_eval = sched_mod._evaluate_candidate_nodes
            flipped = {"done": False}

            async def _eval_then_drain_a(
                sess: Any, **kwargs: Any
            ) -> tuple[list[tuple[Node, int]], str, int]:
                scored, reason, cnt = await orig_eval(sess, **kwargs)
                if not flipped["done"] and scored:
                    flipped["done"] = True
                    # Put node_a first, then flip node_a draining in a separate committed tx
                    scored.sort(key=lambda pair: 0 if pair[0].id == node_a_id else 1)
                    async with factory() as mut_s:
                        na = await mut_s.get(Node, node_a_id)
                        assert na is not None
                        na.draining = True
                        await mut_s.commit()
                return scored, reason, cnt

            monkeypatch.setattr(sched_mod, "_evaluate_candidate_nodes", _eval_then_drain_a)
            st_fo, lease_fo, _, fc_fo, _ = await _attempt_allocate_once(
                s,
                principal_id=op_id,
                profile_id=prof_failover_id,
                project_id=None,
                reuse=True,
                required_tags=[],
                settings=cfg,
                hub_client=hub_stub,
                request_id="r22-fo-1",
                key_id=k_good_id,
                now=base_now,
            )
            monkeypatch.setattr(sched_mod, "_evaluate_candidate_nodes", orig_eval)
            assert st_fo == "granted" and lease_fo is not None, f"got {st_fo} {fc_fo}"
            assert lease_fo.node_id == node_b_id

            # P2-3 & P1-2: Earlier WAITING request on prof_fifo must NOT be cut in front of by sync acquire!
            acq_r1 = AcquisitionRequest(
                id="acq-r22-r1",
                principal_id=op_id,
                profile_id=prof_fifo_id,
                request_json={
                    "profile_id": prof_fifo_id,
                    "project_id": None,
                    "reuse": True,
                    "node_tags": [],
                    "browser": "chrome",
                    "request_id": "r22-r1",
                    "key_id": k_good_id,
                    "session_id": None,
                },
                state=AcquisitionState.WAITING.value,
                deadline_at=base_now + timedelta(seconds=60),
                created_at=base_now - timedelta(seconds=5),
            )
            s.add(acq_r1)
            await s.commit()

            op_loaded = await s.get(Principal, op_id)
            assert op_loaded is not None
            ctx_op = AuthContext(
                principal=op_loaded,
                role=PrincipalRole.OPERATOR,
                effective_scopes=frozenset({"browser:acquire", "profile:read"}),
                auth_method="api_key",
                key_id=k_good_id,
            )
            # Sync acquire with wait_timeout=0 must NOT steal prof_fifo
            with pytest.raises(AppError) as exc_cut:
                await acquire_browser_lease(
                    s,
                    ctx_op,
                    profile_id=prof_fifo_id,
                    reuse=True,
                    wait_timeout_seconds=0,
                    node_tags=[],
                    browser="chrome",
                    settings=cfg,
                    hub_client=hub_stub,
                    request_id="r22-sync-cut",
                    now=base_now,
                )
            assert exc_cut.value.code == ErrorCode.PROFILE_IN_USE
            await s.rollback()

            op_loaded2 = await s.get(Principal, op_id)
            assert op_loaded2 is not None
            ctx_op2 = AuthContext(
                principal=op_loaded2,
                role=PrincipalRole.OPERATOR,
                effective_scopes=frozenset({"browser:acquire", "profile:read"}),
                auth_method="api_key",
                key_id=k_good_id,
            )
            # Sync acquire with wait_timeout>0 queues behind R1 (202 Accepted) instead of cutting in line
            outcome_r2 = await acquire_browser_lease(
                s,
                ctx_op2,
                profile_id=prof_fifo_id,
                reuse=True,
                wait_timeout_seconds=30,
                node_tags=[],
                browser="chrome",
                settings=cfg,
                hub_client=hub_stub,
                request_id="r22-sync-q",
                now=base_now,
            )
            assert outcome_r2.status_code == 202 and outcome_r2.acquisition_request is not None
            r2_id = outcome_r2.acquisition_request.id

            # Verify dispatch_waiting_acquisitions fulfills R1 first and pre-checks without FOR UPDATE lock
            lock_flags: list[bool] = []
            orig_verify = sched_mod._verify_grant_auth

            async def _spy_verify(*args: Any, **kwargs: Any) -> datetime:
                lock_flags.append(bool(kwargs.get("lock", True)))
                return await orig_verify(*args, **kwargs)

            monkeypatch.setattr(sched_mod, "_verify_grant_auth", _spy_verify)
            stats = await dispatch_waiting_acquisitions(
                s, settings=cfg, hub_client=hub_stub, now=base_now
            )
            monkeypatch.setattr(sched_mod, "_verify_grant_auth", orig_verify)
            assert stats["fulfilled"] == 1
            # First call (pre-check) MUST have lock=False; second call (final grant) MUST have lock=True
            assert lock_flags[0] is False and lock_flags[1] is True

            r1_after = await s.get(AcquisitionRequest, "acq-r22-r1")
            r2_after = await s.get(AcquisitionRequest, r2_id)
            assert r1_after is not None and r1_after.state == AcquisitionState.FULFILLED.value
            assert r2_after is not None and r2_after.state == AcquisitionState.WAITING.value
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round22_p2_captures_grace_conditional_timeout_and_cookie_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 22 P2-5 (conditional timeout), P2-6 (grace deadline), P2-8 (direct Response cookies)."""
    import uuid

    from rbp_control.captures import service as cap_mod
    from rbp_control.captures.service import (
        create_screenshot_capture,
        fetch_capture_meta,
        handle_capture_upload,
    )
    from rbp_control.captures.storage import LocalCaptureStore
    from rbp_protocol import CaptureState

    cfg = ControlSettings()
    cfg.capture.storage_dir = str(tmp_path / "caps")
    cfg.lease.reconnect_grace_seconds = 60
    engine, factory = create_engine_and_factory(cfg.database_url)
    app = create_api_app(cfg, db_engine=engine, hub_client=_OfflineHubStub(should_fail=False))
    transport = httpx.ASGITransport(app=app)
    now = datetime.now(UTC)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r22-cap-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            op = await create_principal(
                s, name="r22-cap-op", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            _, tok_op = await create_api_key(
                s,
                principal_id=op.id,
                pepper=cfg.auth.server_pepper,
                scopes=["browser:acquire", "browser:screenshot"],
            )
            node = Node(
                id="node-r22-cap",
                name="node-r22-cap",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
            )
            prof = BrowserProfile(
                id="prof-r22-cap",
                name="prof-r22-cap",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=op.id,
                home_node_id=node.id,
            )
            inst = BrowserInstance(
                id="inst-r22-cap",
                node_id=node.id,
                profile_id=prof.id,
                generation=1,
                state=InstanceState.BUSY.value,
            )
            # Lease still marked ACTIVE in DB, but expires_at + 60s grace already elapsed!
            stale_lease = Lease(
                id="lease-r22-stale",
                instance_id=inst.id,
                principal_id=op.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.ACTIVE.value,
                expires_at=now - timedelta(seconds=120),
            )
            s.add(node)
            await s.flush()
            s.add(prof)
            await s.flush()
            s.add(inst)
            await s.flush()
            s.add(stale_lease)
            await s.commit()
            inst_id = inst.id
            stale_lease_id = stale_lease.id
            op_id = op.id

            op_ctx = AuthContext(
                principal=op,
                role=PrincipalRole.OPERATOR,
                effective_scopes=frozenset({"browser:screenshot"}),
                auth_method="api_key",
            )
            adm_ctx = AuthContext(
                principal=adm,
                role=PrincipalRole.PLATFORM_ADMIN,
                effective_scopes=frozenset({"browser:screenshot"}),
                auth_method="api_key",
            )

            # P2-6 (create): Operator rejected when lease is past grace deadline
            with pytest.raises(AppError) as exc_create:
                await create_screenshot_capture(
                    s,
                    op_ctx,
                    instance_id=inst_id,
                    target_id="t1",
                    full_page=False,
                    max_height_px=1000,
                    fmt="png",
                    settings=cfg,
                    hub_client=_OfflineHubStub(should_fail=False),
                    db_engine=engine,
                    request_id="r22-op-shot",
                    now=now,
                )
            assert exc_create.value.code == ErrorCode.NOT_FOUND

            # P2-6 (create admin exception): Platform Admin can still screenshot even with un-swept lease
            _, adm_cap = await create_screenshot_capture(
                s,
                adm_ctx,
                instance_id=inst_id,
                target_id="t1",
                full_page=False,
                max_height_px=1000,
                fmt="png",
                settings=cfg,
                hub_client=_OfflineHubStub(should_fail=False),
                db_engine=engine,
                request_id="r22-adm-shot",
                now=now,
            )
            assert adm_cap.lease_id is None

            # P2-6 (upload): Upload bound to a lease whose grace deadline passed before upload -> STALE_EPOCH
            raw_tok = "r22-up-tok-stale"
            cap_bound = Capture(
                id=str(uuid.uuid4()),
                instance_id=inst_id,
                target_id="t2",
                lease_id=stale_lease_id,
                lease_epoch=1,
                instance_generation=1,
                requester_id=op_id,
                upload_token_hash=hash_secret(cfg.auth.server_pepper, raw_tok),
                upload_token_expires_at=now + timedelta(seconds=60),
                format="png",
                state=CaptureState.PENDING.value,
                expires_at=now + timedelta(days=7),
                created_at=now,
            )
            s.add(cap_bound)
            await s.commit()

            store = LocalCaptureStore(tmp_path / "caps")
            with pytest.raises(AppError) as exc_up_stale:
                await handle_capture_upload(
                    s,
                    capture_id=cap_bound.id,
                    upload_token=raw_tok,
                    body=b"\x89PNG\r\n\x1a\n" + b"\x00" * 32,
                    declared_sha256=None,
                    width=10,
                    height=10,
                    truncated=False,
                    max_upload_mb=10,
                    capture_store=store,
                    pepper=cfg.auth.server_pepper,
                    reconnect_grace_seconds=60,
                    now=now,
                )
            assert exc_up_stale.value.code == ErrorCode.STALE_EPOCH

            # P2-5: Concurrent COMPLETED commit after fetch_capture_meta reads PENDING must NOT be overwritten
            obj_key = "r22/concurrent-win.png"
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x01" * 24
            await store.save_bytes(obj_key, png_bytes)
            cap_race = Capture(
                id=str(uuid.uuid4()),
                instance_id=inst_id,
                target_id="t3",
                requester_id=op_id,
                upload_token_hash="h-race",
                upload_token_expires_at=now - timedelta(seconds=5),
                format="png",
                state=CaptureState.PENDING.value,
                expires_at=now + timedelta(days=7),
                created_at=now - timedelta(seconds=30),
            )
            s.add(cap_race)
            await s.commit()
            op_fresh = await s.get(Principal, op_id)
            assert op_fresh is not None
            op_ctx_fresh = AuthContext(
                principal=op_fresh,
                role=PrincipalRole.OPERATOR,
                effective_scopes=frozenset({"browser:screenshot"}),
                auth_method="api_key",
            )

            orig_auth_cap = cap_mod.authorize_capture

            async def _auth_then_complete(sess: Any, ctx: Any, capture_id: str) -> Capture:
                c = await orig_auth_cap(sess, ctx, capture_id)
                # Simulate concurrent upload committing COMPLETED in another DB session right after read!
                async with factory() as s2:
                    c2 = await s2.get(Capture, capture_id)
                    assert c2 is not None
                    c2.state = CaptureState.COMPLETED.value
                    c2.object_key = obj_key
                    c2.size_bytes = len(png_bytes)
                    await s2.commit()
                return c

            monkeypatch.setattr(cap_mod, "authorize_capture", _auth_then_complete)
            meta_after = await fetch_capture_meta(s, op_ctx_fresh, capture_id=cap_race.id)
            monkeypatch.setattr(cap_mod, "authorize_capture", orig_auth_cap)
            assert meta_after.state == CaptureState.COMPLETED.value
            assert meta_after.error_code is None

            # P2-8: Direct Response (GET /captures/{id}/content) refreshes session cookies
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
                r_login = await api.post("/api/v1/auth/session", json={"api_key": tok_op})
                assert r_login.status_code == 200
                csrf_tok = r_login.json()["csrf_token"]

                r_dl = await api.get(f"/api/v1/captures/{cap_race.id}/content")
                assert r_dl.status_code == 200
                assert r_dl.content == png_bytes
                dl_cookies = r_dl.headers.get_list("set-cookie")
                assert any("rbp_session=" in c and "Max-Age=" in c for c in dl_cookies)
                assert any("rbp_csrf=" in c and "Max-Age=" in c for c in dl_cookies)

                r_logout = await api.delete(
                    "/api/v1/auth/session",
                    headers={"X-CSRF-Token": csrf_tok},
                )
                assert r_logout.status_code == 204
                out_cookies = r_logout.headers.get_list("set-cookie")
                assert any("rbp_session=" in c and "Max-Age=0" in c for c in out_cookies)
                assert not any(
                    "rbp_session=" in c and "Max-Age=0" not in c and "Max-Age=" in c
                    for c in out_cookies
                )
    finally:
        await transport.aclose()
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round23_p1_rollback_safe_sync_queue_and_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 23 P1-1: Post-rollback scalar IDs prevent MissingGreenlet in sync acquire & queue dispatch."""
    from rbp_control.scheduling import service as sched_mod
    from rbp_control.scheduling.service import acquire_browser_lease, dispatch_waiting_acquisitions

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    base_now = datetime.now(UTC)
    hub_stub = _OfflineHubStub(should_fail=False)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            op = await create_principal(
                s, name="r23-p1-op", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            k_op, _ = await create_api_key(
                s,
                principal_id=op.id,
                pepper=cfg.auth.server_pepper,
                scopes=["browser:acquire", "profile:read"],
            )
            node = Node(
                id="node-r23-1",
                name="node-r23-1",
                status=NodeState.ONLINE.value,
                reported_max_instances=1,
            )
            s.add(node)
            await s.flush()
            # Existing WAITING ephemeral request while node has 1 free slot triggers rollback()
            acq_existing = AcquisitionRequest(
                id="acq-r23-wait-1",
                principal_id=op.id,
                profile_id=None,
                request_json={
                    "profile_id": None,
                    "project_id": None,
                    "reuse": True,
                    "node_tags": [],
                    "browser": "chrome",
                    "request_id": "r23-w1",
                    "key_id": k_op.id,
                    "session_id": None,
                },
                state=AcquisitionState.WAITING.value,
                deadline_at=base_now + timedelta(seconds=60),
                created_at=base_now - timedelta(seconds=5),
            )
            s.add(acq_existing)
            await s.commit()

            ctx_op = AuthContext(
                principal=op,
                role=PrincipalRole.OPERATOR,
                effective_scopes=frozenset({"browser:acquire", "profile:read"}),
                auth_method="api_key",
                key_id=k_op.id,
            )
            # 1) Sync acquire with wait_timeout_seconds > 0 hits rollback and MUST enqueue 202
            outcome = await acquire_browser_lease(
                s,
                ctx_op,
                profile_id=None,
                reuse=True,
                wait_timeout_seconds=30,
                node_tags=[],
                browser="chrome",
                settings=cfg,
                hub_client=hub_stub,
                request_id="r23-sync-202",
                now=base_now,
            )
            assert outcome.status_code == 202
            assert outcome.acquisition_request is not None
            queued_id = outcome.acquisition_request.id

            # 2) Queue dispatch when node drains mid-lock triggers rollback() in _attempt_allocate_once;
            #    dispatch_waiting_acquisitions MUST NOT raise MissingGreenlet on req_row.id or next item!
            orig_eval = sched_mod._evaluate_candidate_nodes
            flipped = {"done": False}

            async def _eval_then_drain(
                sess: Any, **kwargs: Any
            ) -> tuple[list[tuple[Node, int]], str, int]:
                scored, reason, cnt = await orig_eval(sess, **kwargs)
                if not flipped["done"] and scored:
                    flipped["done"] = True
                    async with factory() as mut_s:
                        n_row = await mut_s.get(Node, "node-r23-1")
                        assert n_row is not None
                        n_row.draining = True
                        await mut_s.commit()
                return scored, reason, cnt

            monkeypatch.setattr(sched_mod, "_evaluate_candidate_nodes", _eval_then_drain)
            stats = await dispatch_waiting_acquisitions(
                s, settings=cfg, hub_client=hub_stub, now=base_now
            )
            monkeypatch.setattr(sched_mod, "_evaluate_candidate_nodes", orig_eval)
            assert stats["fulfilled"] == 0
            # Both requests remain cleanly WAITING (no unhandled exception aborted the loop)
            r1 = await s.get(AcquisitionRequest, "acq-r23-wait-1", populate_existing=True)
            r2 = await s.get(AcquisitionRequest, queued_id, populate_existing=True)
            assert r1 is not None and r1.state == AcquisitionState.WAITING.value
            assert r2 is not None and r2.state == AcquisitionState.WAITING.value
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round23_p1_p2_revoked_ws_event_guard_heartbeat_recovery_and_lock_order() -> None:
    """Round 23 P1-2 (stale WS reject + unregister), P2-1 (OFFLINE recovery), P2-2 (lock order)."""
    from rbp_control.nodes.service import (
        create_enroll_token,
        enroll_node,
        mark_stale_nodes_offline,
        reconcile_node_snapshot,
        revoke_node_credentials,
        update_node_heartbeat,
    )
    from rbp_control.scheduling.service import _attempt_allocate_once
    from rbp_protocol import HeartbeatPayload, InstanceEventPayload

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    clock_box = {"now": datetime.now(UTC)}
    registry = NodeConnectionRegistry(
        offline_after_seconds=35,
        clock=lambda: clock_box["now"],
    )
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    hub_port = sock.getsockname()[1]
    sock.close()
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(hub_app, host="127.0.0.1", port=hub_port, log_level="warning"))
    hub_task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r23-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_enr1 = await create_enroll_token(
                s, created_by=adm.id, pepper=cfg.auth.server_pepper, display_name="r23-ev-node"
            )
            node1, _, cred1 = await enroll_node(
                s,
                enroll_token=tok_enr1,
                requested_name="r23-ev-node",
                pepper=cfg.auth.server_pepper,
                credential_ttl_days=30,
                request_id="r23-enr1",
                now=clock_box["now"],
            )
            _, tok_enr2 = await create_enroll_token(
                s, created_by=adm.id, pepper=cfg.auth.server_pepper, display_name="r23-hb-node"
            )
            node2, _, cred2 = await enroll_node(
                s,
                enroll_token=tok_enr2,
                requested_name="r23-hb-node",
                pepper=cfg.auth.server_pepper,
                credential_ttl_days=30,
                request_id="r23-enr2",
                now=clock_box["now"],
            )
            prof1 = BrowserProfile(
                id="prof-r23-1",
                name="prof-r23-1",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node1.id,
            )
            prof2 = BrowserProfile(
                id="prof-r23-2",
                name="prof-r23-2",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node2.id,
            )
            s.add_all([prof1, prof2])
            await s.flush()
            inst1 = BrowserInstance(
                id="inst-r23-1",
                node_id=node1.id,
                profile_id=prof1.id,
                generation=1,
                state=InstanceState.BUSY.value,
            )
            inst2 = BrowserInstance(
                id="inst-r23-2",
                node_id=node2.id,
                profile_id=prof2.id,
                generation=1,
                state=InstanceState.READY.value,
            )
            s.add_all([inst1, inst2])
            await s.flush()
            lease1 = Lease(
                id="lease-r23-1",
                instance_id=inst1.id,
                principal_id=adm.id,
                profile_id=prof1.id,
                node_id=node1.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.ACTIVE.value,
                expires_at=clock_box["now"] + timedelta(minutes=5),
            )
            s.add(lease1)
            await s.commit()
            adm_id = adm.id
            node1_id = node1.id
            node2_id = node2.id
            cred2_hash = hash_secret(cfg.auth.server_pepper, cred2)

        ws_url = f"ws://127.0.0.1:{hub_port}/ws/v1/nodes/control"

        # 1) P1-2 (INSTANCE_EVENT): Revoke node1 in DB WITHOUT disconnect RPC -> event rejected & WS closed!
        async with websockets.connect(
            ws_url, additional_headers={"Authorization": f"Bearer {cred1}"}
        ) as ws1:
            await ws1.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_HELLO,
                        node_id=node1_id,
                        connection_epoch=0,
                        payload=NodeHelloPayload(
                            worker_version="1.0.0",
                            protocol_version="1.1",
                            os_version="Windows 11",
                            chrome_version="135.0.0.0",
                            windows_session_id=1,
                            windows_username="rbp",
                            interactive_session=True,
                            max_instances=4,
                            cpu_cores=8,
                            total_memory_mb=16384,
                        ),
                    )
                )
            )
            wel1, _ = decode_control_message(await ws1.recv())
            ep1 = wel1.connection_epoch
            await ws1.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_SNAPSHOT,
                        node_id=node1_id,
                        connection_epoch=ep1,
                        payload=NodeSnapshotPayload(instances=[], active_tunnels=[]),
                    )
                )
            )
            await ws1.recv()  # SNAPSHOT_ACK

            # Restore inst1/lease1 ACTIVE and revoke node1 WITHOUT disconnect RPC
            async with factory() as s:
                i1 = await s.get(BrowserInstance, "inst-r23-1")
                l1 = await s.get(Lease, "lease-r23-1")
                assert i1 is not None and l1 is not None
                i1.state = InstanceState.BUSY.value
                l1.state = LeaseState.ACTIVE.value
                await revoke_node_credentials(
                    s,
                    node_id=node1_id,
                    actor_id=adm_id,
                    request_id="r23-rev-nodisc",
                    now=clock_box["now"],
                )
                await s.commit()

            # Old WS sends INSTANCE_EVENT(FAILED) -> MUST be rejected, inst1/lease1 untouched, WS closed 4401!
            await ws1.send(
                encode_control_message(
                    build_envelope(
                        MessageType.INSTANCE_EVENT,
                        node_id=node1_id,
                        connection_epoch=ep1,
                        payload=InstanceEventPayload(
                            instance_id="inst-r23-1",
                            generation=1,
                            state=InstanceState.FAILED,
                            reason="spoofed_after_revoke",
                        ),
                    )
                )
            )
            with pytest.raises(websockets.exceptions.ConnectionClosed) as exc_c1:
                await asyncio.wait_for(ws1.recv(), timeout=5.0)
            assert exc_c1.value.rcvd is not None and exc_c1.value.rcvd.code == 4401

        assert registry.get(node1_id) is None
        async with factory() as s:
            i1_after = await s.get(BrowserInstance, "inst-r23-1")
            l1_after = await s.get(Lease, "lease-r23-1")
            assert i1_after is not None and i1_after.state == InstanceState.BUSY.value
            assert l1_after is not None and l1_after.state == LeaseState.ACTIVE.value

        # 2) P2-1 (heartbeat_timeout OFFLINE recovery) + P1-2 (HEARTBEAT rejected & unregistered after revoke)
        async with websockets.connect(
            ws_url, additional_headers={"Authorization": f"Bearer {cred2}"}
        ) as ws2:
            await ws2.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_HELLO,
                        node_id=node2_id,
                        connection_epoch=0,
                        payload=NodeHelloPayload(
                            worker_version="1.0.0",
                            protocol_version="1.1",
                            os_version="Windows 11",
                            chrome_version="135.0.0.0",
                            windows_session_id=1,
                            windows_username="rbp",
                            interactive_session=True,
                            max_instances=4,
                            cpu_cores=8,
                            total_memory_mb=16384,
                        ),
                    )
                )
            )
            wel2, _ = decode_control_message(await ws2.recv())
            ep2 = wel2.connection_epoch
            await ws2.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_SNAPSHOT,
                        node_id=node2_id,
                        connection_epoch=ep2,
                        payload=NodeSnapshotPayload(instances=[], active_tunnels=[]),
                    )
                )
            )
            await ws2.recv()  # SNAPSHOT_ACK

            # Watchdog marks node2 OFFLINE (heartbeat_timeout) due to DB lag while WS stays alive
            async with factory() as s:
                marked = await mark_stale_nodes_offline(
                    s,
                    offline_after_seconds=35,
                    now=clock_box["now"] + timedelta(seconds=60),
                )
                await s.commit()
                assert node2_id in marked
                n2_off = await s.get(Node, node2_id, populate_existing=True)
                assert n2_off is not None and n2_off.status == NodeState.OFFLINE.value

            # Next valid HEARTBEAT on same WS recovers node2 from heartbeat_timeout OFFLINE -> ONLINE!
            clock_box["now"] = clock_box["now"] + timedelta(seconds=65)
            hb_payload = HeartbeatPayload(
                cpu_percent=12.0,
                memory_used_mb=1024,
                memory_available_mb=8192,
                disk_free_mb=100000,
                disk_free_percent=80.0,
                max_instances=4,
                instance_count=0,
                interactive_session=True,
            )
            await ws2.send(
                encode_control_message(
                    build_envelope(
                        MessageType.HEARTBEAT,
                        node_id=node2_id,
                        connection_epoch=ep2,
                        request_id="hb-recover",
                        payload=hb_payload,
                    )
                )
            )
            ack_hb_env, _ = decode_control_message(await asyncio.wait_for(ws2.recv(), timeout=5.0))
            assert ack_hb_env.type == MessageType.HEARTBEAT_ACK
            async with factory() as s:
                n2_rec = await s.get(Node, node2_id, populate_existing=True)
                assert n2_rec is not None and n2_rec.status == NodeState.ONLINE.value
                assert n2_rec.last_error is None

            # P2-2: Concurrent snapshot reconcile and instance reuse share Node -> BrowserInstance lock order
            async with factory() as s:
                i2 = await s.get(BrowserInstance, "inst-r23-2")
                assert i2 is not None
                i2.state = InstanceState.READY.value
                await s.commit()

            async def _do_reconcile() -> None:
                async with factory() as s_rec:
                    await reconcile_node_snapshot(
                        s_rec,
                        node_id=node2_id,
                        snapshot=NodeSnapshotPayload(instances=[], active_tunnels=[]),
                        request_id="r23-rec-race",
                        expected_connection_epoch=ep2,
                        credential_hash=cred2_hash,
                        now=clock_box["now"],
                    )
                    await s_rec.commit()

            async def _do_reuse() -> tuple[str, Any, bool, str, dict[str, Any]]:
                async with factory() as s_use:
                    return await _attempt_allocate_once(
                        s_use,
                        principal_id=adm_id,
                        profile_id="prof-r23-2",
                        project_id=None,
                        reuse=True,
                        required_tags=[],
                        settings=cfg,
                        hub_client=_OfflineHubStub(should_fail=False),
                        request_id="r23-use-race",
                        now=clock_box["now"],
                    )

            # Both complete cleanly without PostgreSQL deadlock abort
            await asyncio.gather(_do_reconcile(), _do_reuse())

            # Now revoke node2 in DB WITHOUT disconnect RPC -> HEARTBEAT must unregister & close WS 4401!
            async with factory() as s:
                await revoke_node_credentials(
                    s,
                    node_id=node2_id,
                    actor_id=adm_id,
                    request_id="r23-rev-hb",
                    now=clock_box["now"],
                )
                await s.commit()
            prev_conn = registry.get(node2_id)
            assert prev_conn is not None
            prev_hb_ts = prev_conn.last_heartbeat_at
            clock_box["now"] = clock_box["now"] + timedelta(seconds=10)
            await ws2.send(
                encode_control_message(
                    build_envelope(
                        MessageType.HEARTBEAT,
                        node_id=node2_id,
                        connection_epoch=ep2,
                        request_id="hb-after-rev",
                        payload=hb_payload,
                    )
                )
            )
            with pytest.raises(websockets.exceptions.ConnectionClosed) as exc_c2:
                await asyncio.wait_for(ws2.recv(), timeout=5.0)
            assert exc_c2.value.rcvd is not None and exc_c2.value.rcvd.code == 4401
            assert prev_conn.last_heartbeat_at == prev_hb_ts
            assert registry.get(node2_id) is None

            # Direct update_node_heartbeat with revoked credential also returns None
            async with factory() as s:
                assert (
                    await update_node_heartbeat(
                        s,
                        node_id=node2_id,
                        payload=hb_payload,
                        expected_connection_epoch=ep2,
                        credential_hash=cred2_hash,
                        now=clock_box["now"],
                    )
                    is None
                )
    finally:
        server.should_exit = True
        await hub_task
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round24_p1_snapshot_fencing_lock_order_command_result_epoch_and_sync_sleep_locks() -> None:
    """Round 24 P1-1 (snapshot vs fencing lock order), P1-2 (COMMAND_RESULT epoch), P2-1 (sync sleep lock)."""
    from rbp_control.leases.service import complete_lease_fencing, release_lease
    from rbp_control.nodes.service import (
        create_enroll_token,
        enroll_node,
        reconcile_node_snapshot,
        revoke_node_credentials,
    )
    from rbp_control.scheduling.service import acquire_browser_lease

    cfg = ControlSettings()
    cfg.scheduler.sync_wait_seconds = 2
    engine, factory = create_engine_and_factory(cfg.database_url)
    clock_box = {"now": datetime.now(UTC)}
    registry = NodeConnectionRegistry(
        offline_after_seconds=35,
        clock=lambda: clock_box["now"],
    )
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    hub_port = sock.getsockname()[1]
    sock.close()
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(hub_app, host="127.0.0.1", port=hub_port, log_level="warning"))
    hub_task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)

    real_hub_client = HubClient(
        hub_base_url=f"http://127.0.0.1:{hub_port}",
        internal_token=cfg.internal.rpc_token,
    )

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r24-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_enr = await create_enroll_token(
                s, created_by=adm.id, pepper=cfg.auth.server_pepper, display_name="r24-node"
            )
            node, _, node_cred = await enroll_node(
                s,
                enroll_token=tok_enr,
                requested_name="r24-node",
                pepper=cfg.auth.server_pepper,
                credential_ttl_days=30,
                request_id="r24-enr",
                now=clock_box["now"],
            )
            prof_dl = BrowserProfile(
                id="prof-r24-dl",
                name="prof-r24-dl",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            prof_sync = BrowserProfile(
                id="prof-r24-sync",
                name="prof-r24-sync",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            s.add_all([prof_dl, prof_sync])
            await s.flush()
            inst_dl = BrowserInstance(
                id="inst-r24-dl",
                node_id=node.id,
                profile_id=prof_dl.id,
                generation=1,
                state=InstanceState.BUSY.value,
            )
            inst_sync = BrowserInstance(
                id="inst-r24-sync",
                node_id=node.id,
                profile_id=prof_sync.id,
                generation=1,
                state=InstanceState.BUSY.value,
            )
            s.add_all([inst_dl, inst_sync])
            await s.flush()
            lease_dl = Lease(
                id="lease-r24-dl",
                instance_id=inst_dl.id,
                principal_id=adm.id,
                profile_id=prof_dl.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.RELEASING.value,
                expires_at=clock_box["now"] + timedelta(minutes=5),
            )
            lease_sync = Lease(
                id="lease-r24-sync",
                instance_id=inst_sync.id,
                principal_id=adm.id,
                profile_id=prof_sync.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.ACTIVE.value,
                expires_at=clock_box["now"] + timedelta(minutes=5),
            )
            s.add_all([lease_dl, lease_sync])
            await s.commit()
            adm_id = adm.id
            node_id = node.id
            cred_hash = hash_secret(cfg.auth.server_pepper, node_cred)

        # 1) P1-1: Concurrent reconcile_node_snapshot and complete_lease_fencing MUST NOT deadlock (40P01)
        for idx in range(3):
            async with factory() as s:
                i_row = await s.get(BrowserInstance, "inst-r24-dl")
                l_row = await s.get(Lease, "lease-r24-dl")
                n_row = await s.get(Node, node_id)
                assert i_row is not None and l_row is not None and n_row is not None
                i_row.state = InstanceState.BUSY.value
                i_row.fenced_epoch = 0
                l_row.state = LeaseState.RELEASING.value
                l_row.lease_epoch = idx + 1
                n_row.status = NodeState.ONLINE.value
                cur_ep = n_row.connection_epoch
                await s.commit()

            async def _run_snap(ep: int = cur_ep, i: int = idx) -> None:
                async with factory() as s_snap:
                    await reconcile_node_snapshot(
                        s_snap,
                        node_id=node_id,
                        snapshot=NodeSnapshotPayload(instances=[], active_tunnels=[]),
                        request_id=f"r24-snap-{i}",
                        expected_connection_epoch=ep,
                        credential_hash=cred_hash,
                        now=clock_box["now"],
                    )
                    await s_snap.commit()

            async def _run_fence() -> None:
                async with factory() as s_fen:
                    await complete_lease_fencing(
                        s_fen,
                        lease_id="lease-r24-dl",
                        hub_client=_OfflineHubStub(should_fail=False),
                        now=clock_box["now"],
                    )
                    await s_fen.commit()

            await asyncio.gather(_run_snap(), _run_fence())

        # 2) P2-1: Sync acquire retry sleep MUST release BrowserInstance/Node locks so release_lease succeeds
        async with factory() as s:
            n_row = await s.get(Node, node_id)
            i_sync = await s.get(BrowserInstance, "inst-r24-sync")
            l_sync = await s.get(Lease, "lease-r24-sync")
            assert n_row is not None and i_sync is not None and l_sync is not None
            n_row.status = NodeState.ONLINE.value
            i_sync.state = InstanceState.BUSY.value
            i_sync.fenced_epoch = 0
            l_sync.state = LeaseState.ACTIVE.value
            l_sync.lease_epoch = 1
            await s.commit()

        async def _sync_waiter() -> Any:
            async with factory() as s_wait:
                adm_w = await s_wait.get(Principal, adm_id)
                assert adm_w is not None
                ctx_w = AuthContext(
                    principal=adm_w,
                    role=PrincipalRole.PLATFORM_ADMIN,
                    effective_scopes=frozenset({"browser:acquire", "profile:read"}),
                    auth_method="api_key",
                )
                return await acquire_browser_lease(
                    s_wait,
                    ctx_w,
                    profile_id="prof-r24-sync",
                    reuse=True,
                    wait_timeout_seconds=2,
                    node_tags=[],
                    browser="chrome",
                    settings=cfg,
                    hub_client=_OfflineHubStub(should_fail=False),
                    request_id="r24-sync-wait",
                    now=clock_box["now"],
                )

        wait_task = asyncio.create_task(_sync_waiter())
        await asyncio.sleep(0.1)

        # While waiter is sleeping in retry loop, NOWAIT lock on BrowserInstance MUST succeed immediately!
        async with factory() as s_rel:
            locked_id = (
                await s_rel.execute(
                    select(BrowserInstance.id)
                    .where(BrowserInstance.id == "inst-r24-sync")
                    .with_for_update(nowait=True)
                )
            ).scalar_one()
            assert locked_id == "inst-r24-sync"
            await s_rel.rollback()

            adm_r = await s_rel.get(Principal, adm_id)
            assert adm_r is not None
            ctx_r = AuthContext(
                principal=adm_r,
                role=PrincipalRole.PLATFORM_ADMIN,
                effective_scopes=frozenset({"browser:acquire"}),
                auth_method="api_key",
            )
            rel_out = await release_lease(
                s_rel,
                ctx_r,
                lease_id="lease-r24-sync",
                hub_client=_OfflineHubStub(should_fail=False),
                request_id="r24-rel-sync",
                now=clock_box["now"],
            )
            assert rel_out.state == LeaseState.RELEASED.value

        sync_outcome = await asyncio.wait_for(wait_task, timeout=4.0)
        assert sync_outcome.status_code == 200 and sync_outcome.lease is not None

        # 3) P1-2: Revoke node while CLOSE_TUNNEL is in-flight (no disconnect RPC) -> COMMAND_RESULT rejected!
        ws_url = f"ws://127.0.0.1:{hub_port}/ws/v1/nodes/control"
        async with websockets.connect(
            ws_url, additional_headers={"Authorization": f"Bearer {node_cred}"}
        ) as ws:
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_HELLO,
                        node_id=node_id,
                        connection_epoch=0,
                        payload=NodeHelloPayload(
                            worker_version="1.0.0",
                            protocol_version="1.1",
                            os_version="Windows 11",
                            chrome_version="135.0.0.0",
                            windows_session_id=1,
                            windows_username="rbp",
                            interactive_session=True,
                            max_instances=4,
                            cpu_cores=8,
                            total_memory_mb=16384,
                        ),
                    )
                )
            )
            wel_env, _ = decode_control_message(await ws.recv())
            ep = wel_env.connection_epoch
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_SNAPSHOT,
                        node_id=node_id,
                        connection_epoch=ep,
                        payload=NodeSnapshotPayload(instances=[], active_tunnels=[]),
                    )
                )
            )
            await ws.recv()  # SNAPSHOT_ACK

            # Prepare BUSY instance + RELEASING lease that needs CLOSE_TUNNEL confirmation
            async with factory() as s:
                i_row = await s.get(BrowserInstance, "inst-r24-dl")
                l_row = await s.get(Lease, "lease-r24-dl")
                assert i_row is not None and l_row is not None
                i_row.state = InstanceState.BUSY.value
                i_row.fenced_epoch = 0
                l_row.state = LeaseState.RELEASING.value
                l_row.lease_epoch = 10
                await s.commit()

            async def _fence_via_real_hub() -> Lease:
                async with factory() as s_f:
                    res_l = await complete_lease_fencing(
                        s_f,
                        lease_id="lease-r24-dl",
                        hub_client=real_hub_client,
                        now=clock_box["now"],
                    )
                    await s_f.commit()
                    return res_l

            fence_task = asyncio.create_task(_fence_via_real_hub())
            # Wait for Hub to send CLOSE_TUNNEL to the node WS
            raw_cmd = await asyncio.wait_for(ws.recv(), timeout=5.0)
            cmd_env, _ = decode_control_message(raw_cmd)
            assert cmd_env.type == MessageType.CLOSE_TUNNEL

            # Revoke credentials in DB WITHOUT calling hub.disconnect_node()!
            async with factory() as s:
                await revoke_node_credentials(
                    s,
                    node_id=node_id,
                    actor_id=adm_id,
                    request_id="r24-rev-inflight",
                    now=clock_box["now"],
                )
                await s.commit()

            # Old WS replies COMMAND_RESULT(ok=True) -> Hub MUST reject & close WS 4401!
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.COMMAND_RESULT,
                        node_id=node_id,
                        connection_epoch=ep,
                        request_id=cmd_env.request_id,
                        payload=CommandResultPayload(
                            ok=True,
                            command_type=MessageType.CLOSE_TUNNEL,
                            data={"fenced": True},
                        ),
                    )
                )
            )
            with pytest.raises(websockets.exceptions.ConnectionClosed) as exc_closed:
                await asyncio.wait_for(ws.recv(), timeout=5.0)
            assert exc_closed.value.rcvd is not None and exc_closed.value.rcvd.code == 4401

            fenced_lease = await asyncio.wait_for(fence_task, timeout=5.0)
            assert fenced_lease.state == LeaseState.RELEASING.value
            assert registry.get(node_id) is None
            async with factory() as s:
                i_after = await s.get(BrowserInstance, "inst-r24-dl")
                assert i_after is not None and i_after.fenced_epoch == 0
    finally:
        server.should_exit = True
        await hub_task
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round25_p1_repeated_release_lock_order_and_midflight_drain_ephemeral_cleanup() -> None:
    """Round 25 P1-1 (repeated release/revoke vs snapshot lock order) & P1-2 (drain cleanup unlock)."""
    from rbp_control.leases.service import release_lease, revoke_lease
    from rbp_control.nodes.service import (
        create_enroll_token,
        enroll_node,
        reconcile_node_snapshot,
    )
    from rbp_control.scheduling.service import _attempt_allocate_once

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    clock_box = {"now": datetime.now(UTC)}
    registry = NodeConnectionRegistry(
        offline_after_seconds=35,
        clock=lambda: clock_box["now"],
    )
    hub_app = create_hub_app(cfg, db_engine=engine, registry=registry)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    hub_port = sock.getsockname()[1]
    sock.close()
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(hub_app, host="127.0.0.1", port=hub_port, log_level="warning"))
    hub_task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)

    real_hub_client = HubClient(
        hub_base_url=f"http://127.0.0.1:{hub_port}",
        internal_token=cfg.internal.rpc_token,
    )

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r25-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_enr = await create_enroll_token(
                s, created_by=adm.id, pepper=cfg.auth.server_pepper, display_name="r25-node"
            )
            node, _, node_cred = await enroll_node(
                s,
                enroll_token=tok_enr,
                requested_name="r25-node",
                pepper=cfg.auth.server_pepper,
                credential_ttl_days=30,
                request_id="r25-enr",
                now=clock_box["now"],
            )
            prof = BrowserProfile(
                id="prof-r25-1",
                name="prof-r25-1",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            s.add(prof)
            await s.flush()
            inst = BrowserInstance(
                id="inst-r25-1",
                node_id=node.id,
                profile_id=prof.id,
                generation=1,
                state=InstanceState.BUSY.value,
            )
            s.add(inst)
            await s.flush()
            lease = Lease(
                id="lease-r25-1",
                instance_id=inst.id,
                principal_id=adm.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.RELEASING.value,
                expires_at=clock_box["now"] + timedelta(minutes=5),
            )
            s.add(lease)
            await s.commit()
            adm_id = adm.id
            node_id = node.id
            cred_hash = hash_secret(cfg.auth.server_pepper, node_cred)

        # 1) P1-1: Repeated release_lease / revoke_lease on RELEASING / REVOKING lease vs snapshot reconcile
        for idx, state_val in enumerate([LeaseState.RELEASING.value, LeaseState.REVOKING.value]):
            async with factory() as s:
                i_row = await s.get(BrowserInstance, "inst-r25-1")
                l_row = await s.get(Lease, "lease-r25-1")
                n_row = await s.get(Node, node_id)
                assert i_row is not None and l_row is not None and n_row is not None
                i_row.state = InstanceState.BUSY.value
                i_row.fenced_epoch = 0
                l_row.state = state_val
                l_row.lease_epoch = idx + 1
                n_row.status = NodeState.ONLINE.value
                cur_ep = n_row.connection_epoch
                await s.commit()

            async def _run_snap(ep: int = cur_ep, i: int = idx) -> None:
                async with factory() as s_snap:
                    await reconcile_node_snapshot(
                        s_snap,
                        node_id=node_id,
                        snapshot=NodeSnapshotPayload(instances=[], active_tunnels=[]),
                        request_id=f"r25-snap-{i}",
                        expected_connection_epoch=ep,
                        credential_hash=cred_hash,
                        now=clock_box["now"],
                    )
                    await s_snap.commit()

            async def _run_repeat_entry(use_revoke: bool = (state_val == LeaseState.REVOKING.value)) -> None:
                async with factory() as s_op:
                    if use_revoke:
                        await revoke_lease(
                            s_op,
                            lease_id="lease-r25-1",
                            reason="repeat_revoke",
                            actor_type="principal",
                            actor_id=adm_id,
                            hub_client=_OfflineHubStub(should_fail=False),
                            request_id="r25-rep-rev",
                            now=clock_box["now"],
                        )
                    else:
                        adm_p = await s_op.get(Principal, adm_id)
                        assert adm_p is not None
                        ctx_p = AuthContext(
                            principal=adm_p,
                            role=PrincipalRole.PLATFORM_ADMIN,
                            effective_scopes=frozenset({"browser:acquire"}),
                            auth_method="api_key",
                        )
                        await release_lease(
                            s_op,
                            ctx_p,
                            lease_id="lease-r25-1",
                            hub_client=_OfflineHubStub(should_fail=False),
                            request_id="r25-rep-rel",
                            now=clock_box["now"],
                        )

            await asyncio.gather(_run_snap(), _run_repeat_entry())

        # 2) P1-2: Mid-flight Drain during ephemeral CREATE_BROWSER releases Node lock BEFORE STOP_BROWSER
        ws_url = f"ws://127.0.0.1:{hub_port}/ws/v1/nodes/control"
        async with websockets.connect(
            ws_url, additional_headers={"Authorization": f"Bearer {node_cred}"}
        ) as ws:
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_HELLO,
                        node_id=node_id,
                        connection_epoch=0,
                        payload=NodeHelloPayload(
                            worker_version="1.0.0",
                            protocol_version="1.1",
                            os_version="Windows 11",
                            chrome_version="135.0.0.0",
                            windows_session_id=1,
                            windows_username="rbp",
                            interactive_session=True,
                            max_instances=4,
                            cpu_cores=8,
                            total_memory_mb=16384,
                        ),
                    )
                )
            )
            wel_env, _ = decode_control_message(await ws.recv())
            ep = wel_env.connection_epoch
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.NODE_SNAPSHOT,
                        node_id=node_id,
                        connection_epoch=ep,
                        payload=NodeSnapshotPayload(instances=[], active_tunnels=[]),
                    )
                )
            )
            await ws.recv()  # SNAPSHOT_ACK

            async def _alloc_ephemeral() -> tuple[str, Any, bool, str, dict[str, Any]]:
                async with factory() as s_alloc:
                    return await _attempt_allocate_once(
                        s_alloc,
                        principal_id=adm_id,
                        profile_id=None,
                        project_id=None,
                        reuse=False,
                        required_tags=[],
                        settings=cfg,
                        hub_client=real_hub_client,
                        request_id="r25-eph-drain",
                        now=clock_box["now"],
                    )

            alloc_task = asyncio.create_task(_alloc_ephemeral())

            # Receive CREATE_BROWSER, flip node draining=True mid-flight, then ACK CREATE_BROWSER
            raw_create = await asyncio.wait_for(ws.recv(), timeout=5.0)
            create_env, create_payload = decode_control_message(raw_create)
            assert create_env.type == MessageType.CREATE_BROWSER
            created_inst_id = create_payload.instance_id  # type: ignore[union-attr]
            created_prof_id = create_payload.profile_id  # type: ignore[union-attr]

            async with factory() as s_drain:
                n_d = await s_drain.get(Node, node_id)
                assert n_d is not None
                n_d.draining = True
                await s_drain.commit()

            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.COMMAND_RESULT,
                        node_id=node_id,
                        connection_epoch=ep,
                        request_id=create_env.request_id,
                        payload=CommandResultPayload(
                            ok=True,
                            command_type=MessageType.CREATE_BROWSER,
                            data={"generation": 1},
                        ),
                    )
                )
            )

            # Receive STOP_BROWSER and ACK it; Hub's COMMAND_RESULT handler MUST NOT block on Node lock!
            raw_stop = await asyncio.wait_for(ws.recv(), timeout=5.0)
            stop_env, _ = decode_control_message(raw_stop)
            assert stop_env.type == MessageType.STOP_BROWSER
            await ws.send(
                encode_control_message(
                    build_envelope(
                        MessageType.COMMAND_RESULT,
                        node_id=node_id,
                        connection_epoch=ep,
                        request_id=stop_env.request_id,
                        payload=CommandResultPayload(
                            ok=True,
                            command_type=MessageType.STOP_BROWSER,
                            data={"profile_dir_deleted": True},
                        ),
                    )
                )
            )

            # Must complete promptly (< 3s, never hanging for 10s STOP_BROWSER timeout)
            st_val, lease_val, _, _, details = await asyncio.wait_for(alloc_task, timeout=3.0)
            assert st_val == "retryable_full" and lease_val is None
            assert details.get("reason") == "node_draining_during_create"

            async with factory() as s_chk:
                i_chk = await s_chk.get(BrowserInstance, created_inst_id)
                p_chk = await s_chk.get(BrowserProfile, created_prof_id)
                assert i_chk is not None
                assert i_chk.state == InstanceState.STOPPED.value
                assert i_chk.cleanup_pending is False
                assert p_chk is not None
                assert p_chk.status == ProfileStatus.DELETED.value
    finally:
        server.should_exit = True
        await hub_task
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round26_p1_restart_vs_snapshot_lock_order_and_offline_ephemeral_cleanup_guard() -> None:
    """Round 26 P1-1 (restart vs snapshot lock order) & P2-1 (offline ephemeral profile stays DELETING)."""
    from rbp_control.leases.service import scan_pending_cleanups
    from rbp_control.nodes.service import (
        create_enroll_token,
        enroll_node,
        reconcile_node_snapshot,
    )

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    now = datetime.now(UTC)
    hub_stub = _OfflineHubStub(should_fail=False)
    app = create_api_app(cfg, db_engine=engine, hub_client=hub_stub)
    transport = httpx.ASGITransport(app=app)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r26-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            _, tok_enr = await create_enroll_token(
                s, created_by=adm.id, pepper=cfg.auth.server_pepper, display_name="r26-node"
            )
            node, _, node_cred = await enroll_node(
                s,
                enroll_token=tok_enr,
                requested_name="r26-node",
                pepper=cfg.auth.server_pepper,
                credential_ttl_days=30,
                request_id="r26-enr",
                now=now,
            )
            node.status = NodeState.ONLINE.value
            node.protocol_version = "1.1"
            node.reported_max_instances = 4
            prof_rst = BrowserProfile(
                id="prof-r26-rst",
                name="prof-r26-rst",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            # Ephemeral profile (home_node_id=None) in DELETING with STOPPING instance
            prof_eph = BrowserProfile(
                id="prof-r26-eph",
                name="prof-r26-eph",
                mode=ProfileMode.EPHEMERAL.value,
                status=ProfileStatus.DELETING.value,
                owner_id=adm.id,
                home_node_id=None,
            )
            s.add_all([prof_rst, prof_eph])
            await s.flush()
            inst_rst = BrowserInstance(
                id="inst-r26-rst",
                node_id=node.id,
                profile_id=prof_rst.id,
                generation=1,
                state=InstanceState.READY.value,
            )
            inst_eph = BrowserInstance(
                id="inst-r26-eph",
                node_id=node.id,
                profile_id=prof_eph.id,
                generation=1,
                state=InstanceState.STOPPING.value,
                cleanup_pending=True,
            )
            s.add_all([inst_rst, inst_eph])
            await s.commit()
            node_id = node.id
            node_ep = node.connection_epoch
            cred_hash = hash_secret(cfg.auth.server_pepper, node_cred)

        # 1) P1-1: Concurrent POST /instances/{id}/restart and reconcile_node_snapshot must NOT deadlock
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            h_adm = {"Authorization": f"Bearer {tok_adm}"}
            cur_inst_id = "inst-r26-rst"
            for idx in range(3):
                async with factory() as s:
                    n_r = await s.get(Node, node_id)
                    assert n_r is not None
                    n_r.status = NodeState.ONLINE.value
                    await s.commit()

                async def _call_restart(iid: str = cur_inst_id) -> httpx.Response:
                    return await api.post(f"/api/v1/instances/{iid}/restart", headers=h_adm)

                async def _call_snap(i: int = idx) -> None:
                    async with factory() as s_snap:
                        await reconcile_node_snapshot(
                            s_snap,
                            node_id=node_id,
                            snapshot=NodeSnapshotPayload(instances=[], active_tunnels=[]),
                            request_id=f"r26-snap-{i}",
                            expected_connection_epoch=node_ep,
                            credential_hash=cred_hash,
                            now=now,
                        )
                        await s_snap.commit()

                resp_rst, _ = await asyncio.gather(_call_restart(), _call_snap())
                # Never 500 DeadlockDetectedError
                assert resp_rst.status_code == 200, resp_rst.text
                cur_inst_id = resp_rst.json()["id"]

        # 2) P2-1: Offline node -> scan_pending_cleanups MUST keep ephemeral profile DELETING (NOT DELETED)
        async with factory() as s:
            n_off = await s.get(Node, node_id)
            i_eph = await s.get(BrowserInstance, "inst-r26-eph")
            p_eph = await s.get(BrowserProfile, "prof-r26-eph")
            assert n_off is not None and i_eph is not None and p_eph is not None
            n_off.status = NodeState.OFFLINE.value
            i_eph.state = InstanceState.STOPPING.value
            i_eph.cleanup_pending = True
            p_eph.status = ProfileStatus.DELETING.value
            await s.commit()

            cleaned_offline = await scan_pending_cleanups(s, hub_client=hub_stub, now=now)
            assert cleaned_offline == 0
            i_chk1 = await s.get(BrowserInstance, "inst-r26-eph", populate_existing=True)
            p_chk1 = await s.get(BrowserProfile, "prof-r26-eph", populate_existing=True)
            assert i_chk1 is not None and i_chk1.state == InstanceState.STOPPING.value
            assert i_chk1.cleanup_pending is True
            assert p_chk1 is not None and p_chk1.status == ProfileStatus.DELETING.value

            # Once node comes back ONLINE and Worker confirms STOP_BROWSER, BOTH transition cleanly!
            n_on = await s.get(Node, node_id, populate_existing=True)
            assert n_on is not None
            n_on.status = NodeState.ONLINE.value
            await s.commit()

            cleaned_online = await scan_pending_cleanups(s, hub_client=hub_stub, now=now)
            assert cleaned_online == 1
            i_chk2 = await s.get(BrowserInstance, "inst-r26-eph", populate_existing=True)
            p_chk2 = await s.get(BrowserProfile, "prof-r26-eph", populate_existing=True)
            assert i_chk2 is not None and i_chk2.state == InstanceState.STOPPED.value
            assert i_chk2.cleanup_pending is False
            assert p_chk2 is not None and p_chk2.status == ProfileStatus.DELETED.value
    finally:
        await transport.aclose()
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round27_p2_restart_error_preserves_stopped_and_profile_dir_cleanup_retries() -> None:
    """Round 27 P2-1: Restart error keeps STOPPED clean & scan_pending_cleanups retries DELETING profile."""
    from rbp_control.leases.service import scan_pending_cleanups

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    now = datetime.now(UTC)

    class _TimeoutAfterStoppedHub(HubClient):
        def __init__(self) -> None:
            super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")

        async def send_command(
            self,
            node_id: str,
            *,
            command_type: MessageType,
            payload: Any,
            request_id: str,
            deadline_seconds: float = 15.0,
        ) -> CommandResultPayload:
            if command_type == MessageType.STOP_BROWSER:
                # Worker reports STOPPED via INSTANCE_EVENT, but command reply times out
                async with factory() as s_ev:
                    inst_ev = await s_ev.get(BrowserInstance, "inst-r27-1")
                    assert inst_ev is not None
                    inst_ev.state = InstanceState.STOPPED.value
                    inst_ev.stopped_at = now
                    inst_ev.cleanup_pending = False
                    await s_ev.commit()
                raise AppError(ErrorCode.DEADLINE_EXCEEDED, "stop_browser_reply_lost")
            return CommandResultPayload(ok=True, command_type=command_type, data={})

    app = create_api_app(cfg, db_engine=engine, hub_client=_TimeoutAfterStoppedHub())
    transport = httpx.ASGITransport(app=app)

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r27-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=adm.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            node = Node(
                id="node-r27-1",
                name="node-r27-1",
                status=NodeState.ONLINE.value,
                protocol_version="1.1",
                reported_max_instances=4,
            )
            prof = BrowserProfile(
                id="prof-r27-1",
                name="prof-r27-1",
                mode=ProfileMode.PERSISTENT.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            s.add(node)
            await s.flush()
            s.add(prof)
            await s.flush()
            inst = BrowserInstance(
                id="inst-r27-1",
                node_id=node.id,
                profile_id=prof.id,
                generation=1,
                state=InstanceState.READY.value,
            )
            s.add(inst)
            await s.commit()

        # 1) Restart times out after Worker already reported STOPPED -> cleanup_pending MUST stay False!
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            r_rst = await api.post(
                "/api/v1/instances/inst-r27-1/restart",
                headers={"Authorization": f"Bearer {tok_adm}"},
            )
            assert r_rst.status_code == 504

        async with factory() as s:
            inst_after = await s.get(BrowserInstance, "inst-r27-1", populate_existing=True)
            assert inst_after is not None
            assert inst_after.state == InstanceState.STOPPED.value
            assert inst_after.cleanup_pending is False

            # 2) Even if a STOPPED instance had cleanup_pending=True, DELETING profile dir still retries
            inst_after.cleanup_pending = True
            prof_row = await s.get(BrowserProfile, "prof-r27-1", populate_existing=True)
            assert prof_row is not None
            prof_row.status = ProfileStatus.DELETING.value
            await s.commit()

            hub_ok = _OfflineHubStub(should_fail=False)
            cleaned = await scan_pending_cleanups(s, hub_client=hub_ok, now=now)
            assert cleaned == 1
            assert any(
                c["type"] == MessageType.STOP_BROWSER.value and c["payload"].delete_profile_dir is True
                for c in hub_ok.calls
            )
            prof_done = await s.get(BrowserProfile, "prof-r27-1", populate_existing=True)
            inst_done = await s.get(BrowserInstance, "inst-r27-1", populate_existing=True)
            assert prof_done is not None and prof_done.status == ProfileStatus.DELETED.value
            assert inst_done is not None and inst_done.cleanup_pending is False
    finally:
        await transport.aclose()
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round28_p2_profile_dir_cleanup_passes_profile_id_and_deletes_dir_on_worker(
    tmp_path: Path,
) -> None:
    """Round 28 P2-1: Cleanup passes profile_id so real Worker deletes dir even without instance row."""
    import uuid

    from rbp_control.auth.dependencies import AuthContext
    from rbp_control.leases.service import scan_pending_cleanups
    from rbp_control.profiles.service import delete_profile
    from rbp_protocol import PROTOCOL_VERSION, StopBrowserPayload
    from rbp_worker.config import WorkerSettings
    from rbp_worker.instance_manager import InstanceManager
    from rbp_worker.store import WorkerStore

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    now = datetime.now(UTC)

    worker_cfg = WorkerSettings(data_dir=tmp_path / "worker-data")
    worker_cfg.ensure_directories()
    worker_store = WorkerStore(worker_cfg.db_path)
    worker_mgr = InstanceManager(worker_cfg, worker_store)

    prof1_id = str(uuid.uuid4())
    prof2_id = str(uuid.uuid4())
    inst1_id = str(uuid.uuid4())
    inst2_id = str(uuid.uuid4())

    prof1_dir = worker_cfg.profiles_dir / prof1_id
    prof1_dir.mkdir(parents=True, exist_ok=True)
    (prof1_dir / "Preferences").write_text("{}", encoding="utf-8")

    prof2_dir = worker_cfg.profiles_dir / prof2_id
    prof2_dir.mkdir(parents=True, exist_ok=True)
    (prof2_dir / "Preferences").write_text("{}", encoding="utf-8")

    sent_payloads: list[StopBrowserPayload] = []

    class _RealWorkerStopHub(HubClient):
        def __init__(self) -> None:
            super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")

        async def send_command(
            self,
            node_id: str,
            *,
            command_type: MessageType,
            payload: Any,
            request_id: str,
            deadline_seconds: float = 15.0,
        ) -> CommandResultPayload:
            if command_type == MessageType.STOP_BROWSER:
                assert isinstance(payload, StopBrowserPayload)
                sent_payloads.append(payload)
                await worker_mgr.stop_instance(
                    payload.instance_id,
                    profile_id=payload.profile_id,
                    generation=payload.generation,
                    reason=payload.reason,
                    delete_profile_dir=payload.delete_profile_dir,
                )
                return CommandResultPayload(
                    ok=True,
                    command_type=command_type,
                    data={
                        "instance_id": payload.instance_id,
                        "state": InstanceState.STOPPED.value,
                        "profile_dir_deleted": bool(payload.delete_profile_dir),
                    },
                )
            return CommandResultPayload(ok=True, command_type=command_type, data={})

    worker_hub = _RealWorkerStopHub()

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r28-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            node = Node(
                id="node-r28-1",
                name="node-r28-1",
                status=NodeState.ONLINE.value,
                protocol_version=PROTOCOL_VERSION,
                reported_max_instances=4,
            )
            prof1 = BrowserProfile(
                id=prof1_id,
                name="prof-r28-scan",
                mode=ProfileMode.PERSISTENT.value,
                status=ProfileStatus.DELETING.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            prof2 = BrowserProfile(
                id=prof2_id,
                name="prof-r28-del",
                mode=ProfileMode.PERSISTENT.value,
                status=ProfileStatus.ACTIVE.value,
                owner_id=adm.id,
                home_node_id=node.id,
            )
            s.add(node)
            await s.flush()
            s.add(prof1)
            s.add(prof2)
            await s.flush()
            s.add(
                BrowserInstance(
                    id=inst1_id,
                    node_id=node.id,
                    profile_id=prof1.id,
                    generation=1,
                    state=InstanceState.STOPPED.value,
                )
            )
            s.add(
                BrowserInstance(
                    id=inst2_id,
                    node_id=node.id,
                    profile_id=prof2.id,
                    generation=1,
                    state=InstanceState.STOPPED.value,
                )
            )
            await s.commit()

            # 1) Cleanup scan sends explicit profile_id -> real Worker deletes profiles/<prof1_id>
            cleaned = await scan_pending_cleanups(s, hub_client=worker_hub, now=now)
            assert cleaned == 1
            assert not prof1_dir.exists()
            p1_done = await s.get(BrowserProfile, prof1.id, populate_existing=True)
            assert p1_done is not None and p1_done.status == ProfileStatus.DELETED.value

            # 2) Direct delete_profile also sends explicit profile_id -> deletes profiles/<prof2_id>
            adm_ctx = AuthContext(
                principal=adm,
                role=PrincipalRole.PLATFORM_ADMIN,
                effective_scopes=ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN],
                auth_method="api_key",
            )
            deleted = await delete_profile(
                s,
                adm_ctx,
                profile_id=prof2.id,
                confirm=prof2.id,
                hub_client=worker_hub,
                request_id="req-r28-del",
            )
            assert deleted.status == ProfileStatus.DELETED.value
            assert not prof2_dir.exists()
            assert [p.profile_id for p in sent_payloads] == [prof1_id, prof2_id]
            assert all(p.delete_profile_dir is True for p in sent_payloads)
    finally:
        worker_store.close()
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round29_p2_legacy_1_0_worker_compat_cleanup_and_unconfirmed_keeps_deleting(
    tmp_path: Path,
) -> None:
    """Round 29 P2-1: Legacy 1.0 Worker cleanup targets profile_id & unconfirmed replies stay DELETING."""
    import uuid

    from rbp_control.leases.service import scan_pending_cleanups
    from rbp_protocol import StopBrowserPayload
    from rbp_worker.config import WorkerSettings
    from rbp_worker.instance_manager import InstanceManager
    from rbp_worker.store import WorkerStore

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    now = datetime.now(UTC)

    worker_cfg = WorkerSettings(data_dir=tmp_path / "worker-legacy")
    worker_cfg.ensure_directories()
    worker_store = WorkerStore(worker_cfg.db_path)
    worker_mgr = InstanceManager(worker_cfg, worker_store)

    prof1_id = str(uuid.uuid4())
    prof2_id = str(uuid.uuid4())
    prof3_id = str(uuid.uuid4())
    inst1_id = str(uuid.uuid4())
    inst2_id = str(uuid.uuid4())
    inst3_id = str(uuid.uuid4())

    for pid in (prof1_id, prof2_id, prof3_id):
        pdir = worker_cfg.profiles_dir / pid
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "Preferences").write_text("{}", encoding="utf-8")

    fail_compat_dir = {"enabled": False}
    legacy_calls: list[StopBrowserPayload] = []

    class _Legacy10WorkerHub(HubClient):
        """Simulates commit 5e8a212 Worker: ignores profile_id, returns no profile_dir_deleted."""

        def __init__(self) -> None:
            super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")

        async def send_command(
            self,
            node_id: str,
            *,
            command_type: MessageType,
            payload: Any,
            request_id: str,
            deadline_seconds: float = 15.0,
        ) -> CommandResultPayload:
            if command_type == MessageType.STOP_BROWSER:
                assert isinstance(payload, StopBrowserPayload)
                legacy_calls.append(payload)
                if fail_compat_dir["enabled"] and payload.instance_id == prof2_id:
                    raise AppError(ErrorCode.INTERNAL, "dir_locked_retry_later")
                # Legacy 1.0 Worker ignores payload.profile_id (passes profile_id=None)
                await worker_mgr.stop_instance(
                    payload.instance_id,
                    profile_id=None,
                    generation=payload.generation,
                    reason=payload.reason,
                    delete_profile_dir=payload.delete_profile_dir,
                )
                return CommandResultPayload(
                    ok=True,
                    command_type=command_type,
                    data={"instance_id": payload.instance_id, "state": InstanceState.STOPPED.value},
                )
            return CommandResultPayload(ok=True, command_type=command_type, data={})

    class _Unconfirmed11WorkerHub(HubClient):
        """Simulates a 1.1 Worker reply that omits profile_dir_deleted confirmation."""

        def __init__(self) -> None:
            super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")

        async def send_command(
            self,
            node_id: str,
            *,
            command_type: MessageType,
            payload: Any,
            request_id: str,
            deadline_seconds: float = 15.0,
        ) -> CommandResultPayload:
            return CommandResultPayload(
                ok=True,
                command_type=command_type,
                data={"instance_id": payload.instance_id, "state": InstanceState.STOPPED.value},
            )

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r29-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            legacy_node = Node(
                id="node-r29-legacy",
                name="node-r29-legacy",
                status=NodeState.ONLINE.value,
                protocol_version="1.0",
                reported_max_instances=4,
            )
            v11_node = Node(
                id="node-r29-v11",
                name="node-r29-v11",
                status=NodeState.ONLINE.value,
                protocol_version="1.1",
                reported_max_instances=4,
            )
            s.add(legacy_node)
            s.add(v11_node)
            await s.flush()

            # 1) Legacy 1.0 Worker + DELETING profile with STOPPED historical instance missing on Worker
            p1 = BrowserProfile(
                id=prof1_id,
                name="r29-legacy-prof1",
                mode=ProfileMode.PERSISTENT.value,
                status=ProfileStatus.DELETING.value,
                owner_id=adm.id,
                home_node_id=legacy_node.id,
            )
            # 2) Legacy 1.0 Worker + STOPPING ephemeral instance (instance_id != profile_id) missing on Worker
            p2 = BrowserProfile(
                id=prof2_id,
                name="r29-legacy-eph2",
                mode=ProfileMode.EPHEMERAL.value,
                status=ProfileStatus.DELETING.value,
                owner_id=adm.id,
                home_node_id=None,
            )
            s.add(p1)
            s.add(p2)
            await s.flush()
            s.add(
                BrowserInstance(
                    id=inst1_id,
                    node_id=legacy_node.id,
                    profile_id=prof1_id,
                    generation=1,
                    state=InstanceState.STOPPED.value,
                )
            )
            s.add(
                BrowserInstance(
                    id=inst2_id,
                    node_id=legacy_node.id,
                    profile_id=prof2_id,
                    generation=1,
                    state=InstanceState.STOPPING.value,
                    cleanup_pending=True,
                )
            )
            await s.commit()

            # Scan 1 (Round 30 P1): Legacy 1.0 Worker MUST NOT receive unsafe delete_profile_dir=True
            # or instance_id=profile_id; inst2 stops with delete_profile_dir=False, and BOTH p1 & p2
            # stay DELETING with their directories untouched until the Worker upgrades to >= 1.1!
            legacy_hub = _Legacy10WorkerHub()
            await scan_pending_cleanups(s, hub_client=legacy_hub, now=now)

            p1_after = await s.get(BrowserProfile, prof1_id, populate_existing=True)
            p2_after = await s.get(BrowserProfile, prof2_id, populate_existing=True)
            i2_after = await s.get(BrowserInstance, inst2_id, populate_existing=True)
            assert p1_after is not None and p1_after.status == ProfileStatus.DELETING.value
            assert (worker_cfg.profiles_dir / prof1_id).exists()
            assert i2_after is not None and i2_after.state == InstanceState.STOPPED.value
            assert p2_after is not None and p2_after.status == ProfileStatus.DELETING.value
            assert (worker_cfg.profiles_dir / prof2_id).exists()
            assert all(c.delete_profile_dir is False for c in legacy_calls)
            assert all(c.instance_id != prof1_id for c in legacy_calls)

            # Once legacy_node upgrades to protocol 1.1 and confirms profile_dir_deleted=True,
            # BOTH p1 & p2 are safely deleted on Worker (with lock check) and marked DELETED!
            n_upg = await s.get(Node, legacy_node.id, populate_existing=True)
            assert n_upg is not None
            n_upg.protocol_version = "1.1"
            await s.commit()

            class _Upgraded11WorkerHub(HubClient):
                def __init__(self) -> None:
                    super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")

                async def send_command(
                    self,
                    node_id: str,
                    *,
                    command_type: MessageType,
                    payload: Any,
                    request_id: str,
                    deadline_seconds: float = 15.0,
                ) -> CommandResultPayload:
                    if command_type == MessageType.STOP_BROWSER:
                        assert isinstance(payload, StopBrowserPayload)
                        await worker_mgr.stop_instance(
                            payload.instance_id,
                            profile_id=payload.profile_id,
                            generation=payload.generation,
                            reason=payload.reason,
                            delete_profile_dir=payload.delete_profile_dir,
                        )
                        return CommandResultPayload(
                            ok=True,
                            command_type=command_type,
                            data={
                                "instance_id": payload.instance_id,
                                "state": InstanceState.STOPPED.value,
                                "profile_dir_deleted": bool(payload.delete_profile_dir),
                            },
                        )
                    return CommandResultPayload(ok=True, command_type=command_type, data={})

            cleaned_upg = await scan_pending_cleanups(
                s, hub_client=_Upgraded11WorkerHub(), now=now
            )
            assert cleaned_upg == 2
            p1_done = await s.get(BrowserProfile, prof1_id, populate_existing=True)
            p2_done = await s.get(BrowserProfile, prof2_id, populate_existing=True)
            assert p1_done is not None and p1_done.status == ProfileStatus.DELETED.value
            assert p2_done is not None and p2_done.status == ProfileStatus.DELETED.value
            assert not (worker_cfg.profiles_dir / prof1_id).exists()
            assert not (worker_cfg.profiles_dir / prof2_id).exists()

            # 3) >=1.1 Worker returning ok=True WITHOUT profile_dir_deleted=True MUST keep DELETING!
            p3 = BrowserProfile(
                id=prof3_id,
                name="r29-v11-unconfirmed",
                mode=ProfileMode.PERSISTENT.value,
                status=ProfileStatus.DELETING.value,
                owner_id=adm.id,
                home_node_id=v11_node.id,
            )
            s.add(p3)
            await s.flush()
            s.add(
                BrowserInstance(
                    id=inst3_id,
                    node_id=v11_node.id,
                    profile_id=prof3_id,
                    generation=1,
                    state=InstanceState.STOPPED.value,
                )
            )
            await s.commit()

            cleaned3 = await scan_pending_cleanups(
                s, hub_client=_Unconfirmed11WorkerHub(), now=now
            )
            assert cleaned3 == 0
            p3_after = await s.get(BrowserProfile, prof3_id, populate_existing=True)
            assert p3_after is not None and p3_after.status == ProfileStatus.DELETING.value
            assert (worker_cfg.profiles_dir / prof3_id).exists()
    finally:
        worker_store.close()
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_round30_p1_p2_cancel_create_on_legacy_1_0_worker_keeps_deleting(
    tmp_path: Path,
) -> None:
    """Round 30 P2-1: Mid-flight cancelled CREATE_BROWSER on 1.0 Worker stops inst & keeps DELETING."""
    from rbp_control.scheduling.service import _attempt_allocate_once
    from rbp_protocol import StopBrowserPayload

    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    now = datetime.now(UTC)

    created_ids: dict[str, str] = {}
    stop_payloads: list[StopBrowserPayload] = []

    class _DrainLegacy10Hub(HubClient):
        def __init__(self) -> None:
            super().__init__(hub_base_url="http://127.0.0.1:9", internal_token="tok")

        async def send_command(
            self,
            node_id: str,
            *,
            command_type: MessageType,
            payload: Any,
            request_id: str,
            deadline_seconds: float = 15.0,
        ) -> CommandResultPayload:
            if command_type == MessageType.CREATE_BROWSER:
                created_ids["instance_id"] = payload.instance_id
                created_ids["profile_id"] = payload.profile_id
                # Flip node draining mid-flight so allocator cancels the newly created ephemeral
                async with factory() as s_d:
                    nd = await s_d.get(Node, node_id)
                    assert nd is not None
                    nd.draining = True
                    await s_d.commit()
                return CommandResultPayload(
                    ok=True, command_type=command_type, data={"generation": 1}
                )
            if command_type == MessageType.STOP_BROWSER:
                assert isinstance(payload, StopBrowserPayload)
                stop_payloads.append(payload)
                # Legacy 1.0 Worker returns ok=True WITHOUT profile_dir_deleted confirmation
                return CommandResultPayload(
                    ok=True,
                    command_type=command_type,
                    data={"instance_id": payload.instance_id, "state": InstanceState.STOPPED.value},
                )
            return CommandResultPayload(ok=True, command_type=command_type, data={})

    try:
        async with factory() as s:
            await _cleanup_all(s)
            adm = await create_principal(
                s, name="r30-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            node = Node(
                id="node-r30-10",
                name="node-r30-10",
                status=NodeState.ONLINE.value,
                protocol_version="1.0",
                reported_max_instances=4,
                memory_available_mb=8192,
                cpu_percent=10.0,
            )
            s.add(node)
            await s.commit()

            st_val, lease_val, _, _, details = await _attempt_allocate_once(
                s,
                principal_id=adm.id,
                profile_id=None,
                project_id=None,
                reuse=False,
                required_tags=[],
                settings=cfg,
                hub_client=_DrainLegacy10Hub(),
                request_id="r30-drain-10",
                now=now,
            )
            assert st_val == "retryable_full" and lease_val is None
            assert details.get("reason") == "node_draining_during_create"
            assert len(stop_payloads) == 1
            assert stop_payloads[0].delete_profile_dir is False

            inst_chk = await s.get(
                BrowserInstance, created_ids["instance_id"], populate_existing=True
            )
            prof_chk = await s.get(
                BrowserProfile, created_ids["profile_id"], populate_existing=True
            )
            assert inst_chk is not None and inst_chk.state == InstanceState.STOPPED.value
            assert inst_chk.cleanup_pending is False
            # Profile MUST remain DELETING (NOT DELETED!) because 1.0 Worker cannot confirm dir delete
            assert prof_chk is not None and prof_chk.status == ProfileStatus.DELETING.value
    finally:
        async with factory() as s:
            await _cleanup_all(s)
        await engine.dispose()
