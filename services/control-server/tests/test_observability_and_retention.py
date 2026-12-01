"""Integration tests for Group 17 (Prometheus /metrics, heartbeats, /readyz, retention)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from rbp_control.api.app import create_api_app
from rbp_control.audit.service import purge_expired_audit_events, record_audit_event, verify_audit_chain
from rbp_control.auth.service import ROLE_ALLOWED_SCOPES, create_api_key, create_principal
from rbp_control.captures.service import purge_expired_captures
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
    Lease,
    Node,
    NodeCredential,
    NodeEnrollToken,
    Principal,
    Tunnel,
)
from rbp_control.db.session import create_engine_and_factory
from rbp_control.errors import AppError
from rbp_control.hub.app import create_hub_app
from rbp_control.hub.registry import NodeConnectionRegistry
from rbp_control.leases.service import purge_expired_leases_and_tunnels
from rbp_control.nodes.hub_client import HubClient
from rbp_control.nodes.service import update_node_heartbeat
from rbp_protocol import (
    HeartbeatPayload,
    InstanceState,
    LeaseState,
    MessageType,
    NodeState,
    PrincipalRole,
    PrincipalType,
    ProfileMode,
    ProfileStatus,
)
from sqlalchemy.ext.asyncio import AsyncSession


async def _cleanup_db(session: AsyncSession) -> None:
    for model in (
        AuditEvent,
        Capture,
        Tunnel,
        ConnectTicket,
        Lease,
        AcquisitionRequest,
        CapacityReservation,
        BrowserInstance,
        BrowserProfile,
        NodeCredential,
        NodeEnrollToken,
        Node,
        ApiKey,
        Principal,
    ):
        await session.execute(model.__table__.delete())
    await session.commit()


@pytest.mark.asyncio
async def test_metrics_auth_coverage_heartbeat_gauges_rpc_and_health(tmp_path: Path) -> None:
    cfg = ControlSettings()
    cfg.auth.metrics_scrape_token = "scrape-secret-tok-17"
    engine, factory = create_engine_and_factory(cfg.database_url)
    try:
        async with factory() as s:
            await _cleanup_db(s)
            admin = await create_principal(
                s, name="m-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            op = await create_principal(
                s, name="m-op", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=admin.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            _, tok_op = await create_api_key(
                s,
                principal_id=op.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
            )
            node = Node(
                id="node-m1",
                name="win-m1",
                status=NodeState.ONLINE.value,
                reported_max_instances=4,
                policy_max_instances=4,
            )
            s.add(node)
            for idx in range(3):
                p = BrowserProfile(
                    id=f"prof-m-{idx}",
                    name=f"prof-m-{idx}",
                    owner_id=admin.id,
                    mode=ProfileMode.PERSISTENT.value,
                    status=ProfileStatus.ACTIVE.value,
                )
                s.add(p)
                await s.flush()
                s.add(
                    BrowserInstance(
                        id=f"inst-m-{idx}",
                        node_id=node.id,
                        profile_id=p.id,
                        generation=1,
                        state=InstanceState.READY.value,
                        next_lease_epoch=1,
                    )
                )
            await update_node_heartbeat(
                s,
                node_id=node.id,
                payload=HeartbeatPayload(
                    cpu_percent=28.5,
                    memory_used_mb=4096,
                    memory_available_mb=12000,
                    disk_free_mb=60000,
                    disk_free_percent=55.0,
                    instance_count=3,
                    max_instances=4,
                    interactive_session=True,
                ),
            )
            await s.commit()

        # Deliberately point HubClient to a failing transport so RPC failure counter & latency record
        def _fail_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": {"code": "INTERNAL", "message": "down"}})

        hub_client = HubClient(
            hub_base_url="http://127.0.0.1:9",
            internal_token=cfg.internal.rpc_token,
            transport=httpx.MockTransport(_fail_handler),
        )
        with pytest.raises(AppError):
            await hub_client.send_command(
                "node-m1",
                command_type=MessageType.GET_BROWSER,
                payload={"instance_id": "inst-m-0"},
                request_id="rpc-fail-test",
            )

        api_app = create_api_app(cfg, db_engine=engine, enable_leader_tasks=False)
        hub_app = create_hub_app(
            cfg,
            db_engine=engine,
            registry=NodeConnectionRegistry(),
            enable_convergence_listener=False,
        )

        # Verify /readyz returns 503 while /healthz returns 200 when DB is absent
        bad_cfg = ControlSettings(database_url="postgresql+asyncpg://rbp:rbp@127.0.0.1:1/bad")
        unhealthy_engine, _ = create_engine_and_factory(bad_cfg.database_url)
        down_api = create_api_app(bad_cfg, db_engine=unhealthy_engine, enable_leader_tasks=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=down_api), base_url="http://testserver"
        ) as dc:
            assert (await dc.get("/healthz")).status_code == 200
            assert (await dc.get("/readyz")).status_code == 503
        await unhealthy_engine.dispose()

        for app_inst in (api_app, hub_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_inst), base_url="http://testserver"
            ) as c:
                assert (await c.get("/metrics")).status_code == 401
                assert (
                    await c.get("/metrics", headers={"Authorization": f"Bearer {tok_op}"})
                ).status_code == 403

                res = await c.get(
                    "/metrics",
                    headers={"Authorization": f"Bearer {cfg.auth.metrics_scrape_token}"},
                )
                assert res.status_code == 200
                body = res.text

                # Required metric names from platform-observability spec + Group 17
                for metric_name in (
                    "rbp_nodes_by_state",
                    "rbp_node_heartbeat_lag_seconds",
                    "rbp_node_instances_used",
                    "rbp_node_effective_max",
                    "rbp_node_disk_free_percent",
                    "rbp_node_control_reconnects_total",
                    "rbp_instances_by_state",
                    "rbp_instance_create_total",
                    "rbp_instance_create_seconds",
                    "rbp_acquisition_queue_length",
                    "rbp_acquisition_wait_seconds",
                    "rbp_leases_by_state",
                    "rbp_lease_transitions_total",
                    "rbp_cdp_tunnels_active",
                    "rbp_tunnel_pair_seconds",
                    "rbp_tunnel_bytes_total",
                    "rbp_cdp_abnormal_disconnects_total",
                    "rbp_capture_total",
                    "rbp_capture_seconds",
                    "rbp_profile_lock_conflicts_total",
                    "rbp_http_request_duration_seconds",
                    "rbp_internal_rpc_duration_seconds",
                    "rbp_internal_rpc_failures_total",
                ):
                    assert metric_name in body, f"Missing Prometheus metric {metric_name}"

                assert 'rbp_node_instances_used{node_id="node-m1"} 3.0' in body
                assert 'rbp_node_effective_max{node_id="node-m1"} 4.0' in body
                assert "scrape-secret-tok-17" not in body
                assert tok_adm not in body

                # Admin Bearer auth also permitted
                res_adm = await c.get("/metrics", headers={"Authorization": f"Bearer {tok_adm}"})
                assert res_adm.status_code == 200
    finally:
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_retention_cleanup_tasks_with_controllable_clock(tmp_path: Path) -> None:
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    base_now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    store = LocalCaptureStore(tmp_path / "captures")
    try:
        async with factory() as s:
            await _cleanup_db(s)
            admin = await create_principal(
                s, name="ret-adm", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            node = Node(id="ret-node", name="ret-node", status=NodeState.ONLINE.value)
            prof = BrowserProfile(
                id="ret-prof",
                name="ret-prof",
                owner_id=admin.id,
                mode=ProfileMode.PERSISTENT.value,
                status=ProfileStatus.ACTIVE.value,
            )
            s.add_all([node, prof])
            await s.flush()

            inst = BrowserInstance(
                id="ret-inst",
                node_id=node.id,
                profile_id=prof.id,
                generation=1,
                state=InstanceState.STOPPED.value,
                next_lease_epoch=3,
            )
            s.add(inst)
            await s.flush()

            old_time = base_now - timedelta(days=35)
            recent_time = base_now - timedelta(days=5)

            lease_old = Lease(
                id="lease-old",
                instance_id=inst.id,
                principal_id=admin.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state=LeaseState.RELEASED.value,
                expires_at=old_time,
                released_at=old_time,
                created_at=old_time,
                updated_at=old_time,
            )
            lease_recent = Lease(
                id="lease-recent",
                instance_id=inst.id,
                principal_id=admin.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=2,
                state=LeaseState.RELEASED.value,
                expires_at=recent_time,
                released_at=recent_time,
                created_at=recent_time,
                updated_at=recent_time,
            )
            s.add_all([lease_old, lease_recent])
            await s.flush()

            s.add_all(
                [
                    Tunnel(
                        id="tun-old",
                        lease_id=lease_old.id,
                        lease_epoch=1,
                        instance_id=inst.id,
                        node_id=node.id,
                        connection_epoch=1,
                        nonce_hash="h1",
                        state="CLOSED",
                        created_at=old_time,
                        closed_at=old_time,
                    ),
                    Tunnel(
                        id="tun-recent",
                        lease_id=lease_recent.id,
                        lease_epoch=2,
                        instance_id=inst.id,
                        node_id=node.id,
                        connection_epoch=1,
                        nonce_hash="h2",
                        state="CLOSED",
                        created_at=recent_time,
                        closed_at=recent_time,
                    ),
                ]
            )

            await store.save_bytes("old.png", b"PNGOLD")
            await store.save_bytes("new.png", b"PNGNEW")
            s.add_all(
                [
                    Capture(
                        id="cap-old",
                        instance_id=inst.id,
                        requester_id=admin.id,
                        target_id="t1",
                        format="png",
                        state="COMPLETED",
                        object_key="old.png",
                        upload_token_hash=str(uuid.uuid4()),
                        upload_token_expires_at=base_now,
                        expires_at=base_now - timedelta(days=1),
                    ),
                    Capture(
                        id="cap-new",
                        instance_id=inst.id,
                        requester_id=admin.id,
                        target_id="t1",
                        format="png",
                        state="COMPLETED",
                        object_key="new.png",
                        upload_token_hash=str(uuid.uuid4()),
                        upload_token_expires_at=base_now,
                        expires_at=base_now + timedelta(days=2),
                    ),
                ]
            )

            # Audit events: 1 older than 90d, 1 newer than 90d
            await record_audit_event(
                s,
                actor_type="system",
                actor_id="t",
                action="test.old",
                resource_type="test",
                resource_id="1",
                result="success",
                request_id="r1",
                occurred_at=base_now - timedelta(days=95),
            )
            await record_audit_event(
                s,
                actor_type="system",
                actor_id="t",
                action="test.recent",
                resource_type="test",
                resource_id="2",
                result="success",
                request_id="r2",
                occurred_at=base_now - timedelta(days=10),
            )
            await s.commit()

        async with factory() as s:
            lt_res = await purge_expired_leases_and_tunnels(s, retention_days=30, now=base_now)
            cap_cnt = await purge_expired_captures(s, capture_store=store, now=base_now)
            aud_cnt = await purge_expired_audit_events(s, retention_days=90, now=base_now)
            await s.commit()

            assert lt_res == {"tunnels_deleted": 1, "leases_deleted": 1}
            assert cap_cnt == 1
            assert aud_cnt == 1

            assert await s.get(Lease, "lease-old") is None
            assert await s.get(Lease, "lease-recent") is not None
            assert await s.get(Tunnel, "tun-old") is None
            assert await s.get(Tunnel, "tun-recent") is not None

            c_old = await s.get(Capture, "cap-old")
            c_new = await s.get(Capture, "cap-new")
            assert c_old is not None and c_old.state == "EXPIRED" and c_old.object_key is None
            assert c_new is not None and c_new.state == "COMPLETED" and c_new.object_key == "new.png"

            chain = await verify_audit_chain(s)
            assert chain.valid is True
            assert await store.read_bytes("old.png") is None
            assert await store.read_bytes("new.png") == b"PNGNEW"
    finally:
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()
