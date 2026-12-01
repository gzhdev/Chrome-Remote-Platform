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
        return CommandResultPayload(ok=True, command_type=command_type, data={})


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
