"""Integration tests for Groups 9 (Profiles), 10 (Scheduling/Queue/LRU), and 11 (Leases/Fencing)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from rbp_control.api.app import create_api_app
from rbp_control.auth.service import ROLE_ALLOWED_SCOPES, create_api_key, create_principal, create_project
from rbp_control.config import ControlSettings, LeaseSettings, SchedulerSettings
from rbp_control.db.models import (
    AcquisitionRequest,
    ApiKey,
    AuditEvent,
    BrowserInstance,
    BrowserProfile,
    CapacityReservation,
    IdempotencyRecord,
    Lease,
    Node,
    NodeCredential,
    NodeEnrollToken,
    Principal,
    ProfileAcl,
    Project,
    ProjectMember,
)
from rbp_control.db.session import create_engine_and_factory
from rbp_control.errors import AppError
from rbp_control.leases.service import scan_leases_once
from rbp_control.nodes.hub_client import HubClient
from rbp_control.scheduling.service import dispatch_waiting_acquisitions, reap_idle_instances
from rbp_protocol import (
    PROTOCOL_VERSION,
    CommandResultPayload,
    ErrorCode,
    InstanceState,
    MessageType,
    NodeState,
    PrincipalRole,
    PrincipalType,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


class MockHubClient(HubClient):
    """Programmable in-process HubClient stub simulating node commands, delays, rejections, & fencing."""

    def __init__(self) -> None:
        super().__init__(hub_base_url="http://mock-hub", internal_token="mock")
        self.calls: list[tuple[str, MessageType, dict[str, Any]]] = []
        self.reject_nodes: set[str] = set()
        self.offline_nodes: set[str] = set()
        self.timeout_once_instances: set[str] = set()
        self.node_instances: dict[tuple[str, str], dict[str, Any]] = {}
        self.fenced_epochs: dict[str, int] = {}
        self.on_create_hook: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None

    async def send_command(
        self,
        node_id: str,
        *,
        command_type: MessageType,
        payload: Any,
        request_id: str,
        deadline_seconds: float = 15.0,
    ) -> CommandResultPayload:
        p = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else dict(payload)
        self.calls.append((node_id, command_type, p))
        if node_id in self.offline_nodes:
            raise AppError(ErrorCode.NODE_OFFLINE, f"Node {node_id} offline")

        if command_type == MessageType.CREATE_BROWSER:
            if self.on_create_hook is not None:
                await self.on_create_hook(node_id, p)
            if node_id in self.reject_nodes:
                return CommandResultPayload(
                    ok=False,
                    command_type=command_type,
                    error_code=ErrorCode.NODE_CAPACITY_REACHED,
                    error_message="node full",
                )
            iid = str(p["instance_id"])
            self.node_instances[(node_id, iid)] = {
                "instance_id": iid,
                "state": InstanceState.READY.value,
                "generation": 1,
            }
            if iid in self.timeout_once_instances:
                self.timeout_once_instances.remove(iid)
                raise AppError(ErrorCode.DEADLINE_EXCEEDED, "simulated create timeout")
            return CommandResultPayload(ok=True, command_type=command_type, data={"generation": 1})

        if command_type == MessageType.GET_BROWSER:
            iid = str(p["instance_id"])
            rec = self.node_instances.get((node_id, iid))
            if rec is None:
                return CommandResultPayload(
                    ok=False,
                    command_type=command_type,
                    error_code=ErrorCode.NOT_FOUND,
                    error_message="missing",
                )
            return CommandResultPayload(ok=True, command_type=command_type, data=rec)

        if command_type == MessageType.STOP_BROWSER:
            iid = str(p["instance_id"])
            self.node_instances.pop((node_id, iid), None)
            return CommandResultPayload(
                ok=True,
                command_type=command_type,
                data={
                    "instance_id": iid,
                    "state": "STOPPED",
                    "profile_dir_deleted": bool(p.get("delete_profile_dir")),
                },
            )

        if command_type == MessageType.CLOSE_TUNNEL:
            iid = str(p["instance_id"])
            fe = int(p["fence_epoch"])
            self.fenced_epochs[iid] = max(self.fenced_epochs.get(iid, 0), fe)
            return CommandResultPayload(
                ok=True, command_type=command_type, data={"closed_tunnels": 1, "fence_epoch": fe}
            )

        return CommandResultPayload(ok=True, command_type=command_type)


async def _cleanup_db(session: AsyncSession) -> None:
    for model in (
        AuditEvent,
        IdempotencyRecord,
        AcquisitionRequest,
        Lease,
        CapacityReservation,
        BrowserInstance,
        ProfileAcl,
        BrowserProfile,
        NodeCredential,
        NodeEnrollToken,
        Node,
        ProjectMember,
        Project,
        ApiKey,
        Principal,
    ):
        await session.execute(model.__table__.delete())
    await session.commit()


def _make_node(
    node_id: str,
    *,
    status: str = "ONLINE",
    reported_max: int = 2,
    policy_max: int | None = None,
    tags: list[str] | None = None,
    cpu: float = 10.0,
) -> Node:
    return Node(
        id=node_id,
        name=node_id,
        status=status,
        protocol_version=PROTOCOL_VERSION,
        draining=False,
        reported_max_instances=reported_max,
        policy_max_instances=policy_max,
        cpu_percent=cpu,
        memory_available_mb=8192,
        tags=tags or ["win10"],
        last_seen_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_group9_profiles_acl_ephemeral_home_node_and_delete() -> None:
    """Tests 9.1–9.5: Profile CRUD, no paths, 404 hide, ACL grant/revoke, ephemeral, home_node, delete."""
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    hub = MockHubClient()
    app = create_api_app(cfg, db_engine=engine, hub_client=hub, enable_leader_tasks=False)

    try:
        async with factory() as s:
            await _cleanup_db(s)
            admin = await create_principal(
                s, name="p9-admin", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            user_a = await create_principal(
                s, name="user-a", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            user_b = await create_principal(
                s, name="user-b", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            _, tok_admin = await create_api_key(
                s,
                principal_id=admin.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            _, tok_a = await create_api_key(
                s,
                principal_id=user_a.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
            )
            _, tok_b = await create_api_key(
                s,
                principal_id=user_b.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
            )
            n1 = _make_node("node-p9-1", reported_max=2, tags=["win10"])
            n2 = _make_node("node-p9-2", reported_max=2, tags=["win10"], cpu=25.0)
            s.add_all([n1, n2])
            await s.commit()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as api:
            ha = {"Authorization": f"Bearer {tok_a}"}
            hb = {"Authorization": f"Bearer {tok_b}"}
            hadm = {"Authorization": f"Bearer {tok_admin}"}

            # 9.1 User A creates persistent profile; response contains zero disk paths
            r_prof = await api.post("/api/v1/profiles", headers=ha, json={"name": "test-a"})
            assert r_prof.status_code == 201
            prof_id = r_prof.json()["id"]
            assert r_prof.json()["owner_id"] == user_a.id
            assert r_prof.json()["home_node_id"] is None
            assert "C:\\" not in r_prof.text

            # 9.2 User B unauthorized -> 404 on GET & 404 on acquire
            assert (await api.get(f"/api/v1/profiles/{prof_id}", headers=hb)).status_code == 404
            r_b_acq_denied = await api.post(
                "/api/v1/leases/acquire", headers=hb, json={"profile_id": prof_id}
            )
            assert r_b_acq_denied.status_code == 404
            assert r_b_acq_denied.json()["error"]["code"] == "PROFILE_NOT_FOUND"

            # User A grants B 'user' role -> B can acquire, still 403 on ACL manage
            r_grant = await api.put(
                f"/api/v1/profiles/{prof_id}/acl",
                headers=ha,
                json={"principal_id": user_b.id, "role": "user"},
            )
            assert r_grant.status_code == 200
            assert (
                await api.put(
                    f"/api/v1/profiles/{prof_id}/acl",
                    headers=hb,
                    json={"principal_id": user_b.id, "role": "manager"},
                )
            ).status_code == 403

            # User B acquires persistent profile -> node-p9-1 (lower CPU) -> sets home_node
            r_b_acq = await api.post("/api/v1/leases/acquire", headers=hb, json={"profile_id": prof_id})
            assert r_b_acq.status_code == 201
            lease_b = r_b_acq.json()
            assert lease_b["node_id"] == "node-p9-1"
            p_detail = (await api.get(f"/api/v1/profiles/{prof_id}", headers=ha)).json()
            assert p_detail["home_node_id"] == "node-p9-1"
            assert "C:\\" not in str(p_detail)

            # 9.5 Cannot delete profile while active/in-use -> 409 PROFILE_IN_USE; wrong confirm -> 422
            assert (
                await api.request(
                    "DELETE",
                    f"/api/v1/profiles/{prof_id}",
                    headers=ha,
                    json={"confirm": "wrong"},
                )
            ).status_code == 422
            r_del_busy = await api.request(
                "DELETE",
                f"/api/v1/profiles/{prof_id}",
                headers=ha,
                json={"confirm": prof_id},
            )
            assert r_del_busy.status_code == 409
            assert r_del_busy.json()["error"]["code"] == "PROFILE_IN_USE"

            # B releases lease -> instance becomes READY
            assert (await api.delete(f"/api/v1/leases/{lease_b['id']}", headers=hb)).status_code == 200

            # 9.4 Home node-p9-1 OFFLINE -> 503 NODE_OFFLINE with home_node_id (does NOT failover)
            async with factory() as s:
                db_n1 = await s.get(Node, "node-p9-1")
                assert db_n1 is not None
                db_n1.status = NodeState.OFFLINE.value
                # Mark instance stopped since home node is offline for clean test of unbound failover
                db_inst = await s.get(BrowserInstance, lease_b["instance_id"])
                assert db_inst is not None
                db_inst.state = InstanceState.STOPPED.value
                await s.commit()

            r_home_off = await api.post("/api/v1/leases/acquire", headers=ha, json={"profile_id": prof_id})
            assert r_home_off.status_code == 503
            assert r_home_off.json()["error"]["code"] == "NODE_OFFLINE"
            assert r_home_off.json()["error"]["details"]["home_node_id"] == "node-p9-1"

            # Admin unbinds home node -> A acquires on node-p9-2!
            r_unbind = await api.post(
                f"/api/v1/profiles/{prof_id}/unbind-home-node",
                headers=hadm,
                json={"reason": "node_retired"},
            )
            assert r_unbind.status_code == 200
            assert r_unbind.json()["home_node_id"] is None

            r_a_acq2 = await api.post("/api/v1/leases/acquire", headers=ha, json={"profile_id": prof_id})
            assert r_a_acq2.status_code == 201
            assert r_a_acq2.json()["node_id"] == "node-p9-2"
            r_rel_a2 = await api.delete(f"/api/v1/leases/{r_a_acq2.json()['id']}", headers=ha)
            assert r_rel_a2.status_code == 200

            # Revoke B's ACL and stop READY instance cleanly before profile delete
            assert (
                await api.delete(f"/api/v1/profiles/{prof_id}/acl/{user_b.id}", headers=ha)
            ).status_code == 204
            async with factory() as s:
                inst2 = await s.get(BrowserInstance, r_a_acq2.json()["instance_id"])
                assert inst2 is not None
                inst2.state = InstanceState.STOPPED.value
                await s.commit()

            r_del_ok = await api.request(
                "DELETE",
                f"/api/v1/profiles/{prof_id}",
                headers=ha,
                json={"confirm": prof_id},
            )
            assert r_del_ok.status_code == 200
            assert r_del_ok.json()["status"] == "DELETED"
            assert any(
                c[1] == MessageType.STOP_BROWSER and c[2].get("delete_profile_dir") is True
                for c in hub.calls
            )

            # 9.3 Acquire without profile_id -> ephemeral profile, destroyed on release, never reused
            r_eph1 = await api.post("/api/v1/leases/acquire", headers=ha, json={})
            assert r_eph1.status_code == 201
            eph1 = r_eph1.json()
            assert (await api.delete(f"/api/v1/leases/{eph1['id']}", headers=ha)).status_code == 200

            r_eph2 = await api.post("/api/v1/leases/acquire", headers=hb, json={})
            assert r_eph2.status_code == 201
            eph2 = r_eph2.json()
            assert eph2["profile_id"] != eph1["profile_id"]
            assert eph2["instance_id"] != eph1["instance_id"]
            assert (await api.delete(f"/api/v1/leases/{eph2['id']}", headers=hb)).status_code == 200
    finally:
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_group10_scheduling_failover_lru_queue_quotas_and_concurrency() -> None:
    """Tests 10.1-10.9: reuse, failover, CREATE timeout, idle reap, LRU, queue, quota, race."""
    clock = FakeClock()
    cfg = ControlSettings(
        scheduler=SchedulerSettings(
            sync_wait_seconds=0,
            idle_instance_ttl_seconds=1800,
            min_idle_before_evict_seconds=60,
        ),
        lease=LeaseSettings(ttl_seconds=120, reconnect_grace_seconds=60),
    )
    engine, factory = create_engine_and_factory(cfg.database_url)
    hub = MockHubClient()
    app = create_api_app(
        cfg, db_engine=engine, hub_client=hub, enable_leader_tasks=False, clock=clock
    )

    try:
        async with factory() as s:
            await _cleanup_db(s)
            admin = await create_principal(
                s, name="s-admin", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            quota_user = await create_principal(
                s,
                name="quota-u",
                principal_type=PrincipalType.USER,
                role=PrincipalRole.OPERATOR,
                max_concurrent_leases=1,
            )
            proj = await create_project(s, name="proj-q", owner_id=admin.id, max_concurrent_leases=5)
            _, tok_adm = await create_api_key(
                s,
                principal_id=admin.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            _, tok_q = await create_api_key(
                s,
                principal_id=quota_user.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
            )
            # Three nodes: n1 rejects CREATE, n2 healthy, n3 healthy
            n1 = _make_node("n1", reported_max=2, tags=["win10", "corp"], cpu=5.0)
            n2 = _make_node("n2", reported_max=2, tags=["win10", "corp"], cpu=15.0)
            n3 = _make_node("n3", reported_max=1, tags=["win10"], cpu=20.0)
            s.add_all([n1, n2, n3])
            await s.commit()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as api:
            hadm = {"Authorization": f"Bearer {tok_adm}"}
            hq = {"Authorization": f"Bearer {tok_q}"}

            p1 = (
                await api.post(
                    "/api/v1/profiles", headers=hadm, json={"name": "p1", "project_id": proj.id}
                )
            ).json()["id"]

            # 10.2 n1 rejects CREATE -> failover selects n2 and returns 201!
            hub.reject_nodes.add("n1")
            r_failover = await api.post(
                "/api/v1/leases/acquire",
                headers=hadm,
                json={"profile_id": p1, "constraints": {"node_tags": ["win10", "corp"]}},
            )
            assert r_failover.status_code == 201
            l1 = r_failover.json()
            assert l1["node_id"] == "n2"
            assert (await api.delete(f"/api/v1/leases/{l1['id']}", headers=hadm)).status_code == 200
            hub.reject_nodes.clear()

            # 10.1 Reuse READY returns 200 without second CREATE_BROWSER; Idempotency-Key returns same lease
            creates_before = sum(1 for c in hub.calls if c[1] == MessageType.CREATE_BROWSER)
            r_reuse = await api.post(
                "/api/v1/leases/acquire",
                headers={**hadm, "Idempotency-Key": "idem-acq-1"},
                json={"profile_id": p1, "reuse": True},
            )
            assert r_reuse.status_code == 200
            assert r_reuse.json()["instance_id"] == l1["instance_id"]
            assert sum(1 for c in hub.calls if c[1] == MessageType.CREATE_BROWSER) == creates_before
            r_idem_retry = await api.post(
                "/api/v1/leases/acquire",
                headers={**hadm, "Idempotency-Key": "idem-acq-1"},
                json={"profile_id": p1, "reuse": True},
            )
            assert r_idem_retry.status_code == 200
            assert r_idem_retry.json()["id"] == r_reuse.json()["id"]

            # Release then acquire with reuse=False -> stops READY & creates fresh (201)
            assert (
                await api.delete(f"/api/v1/leases/{r_reuse.json()['id']}", headers=hadm)
            ).status_code == 200
            r_no_reuse = await api.post(
                "/api/v1/leases/acquire",
                headers=hadm,
                json={"profile_id": p1, "reuse": False},
            )
            assert r_no_reuse.status_code == 201
            assert r_no_reuse.json()["instance_id"] != l1["instance_id"]
            assert (
                await api.delete(f"/api/v1/leases/{r_no_reuse.json()['id']}", headers=hadm)
            ).status_code == 200

            # 10.7 Quota exceeded for quota_user (max_concurrent_leases=1), admin still works
            r_q1 = await api.post("/api/v1/leases/acquire", headers=hq, json={})
            assert r_q1.status_code == 201
            r_q2 = await api.post("/api/v1/leases/acquire", headers=hq, json={})
            assert r_q2.status_code == 429
            assert r_q2.json()["error"]["code"] == "QUOTA_EXCEEDED"
            assert r_q2.json()["error"]["details"]["reason"] == "quota_exceeded"
            assert (await api.delete(f"/api/v1/leases/{r_q1.json()['id']}", headers=hq)).status_code == 200

            # 10.8 Tag mismatch failure reason & profile_in_use
            r_no_tags = await api.post(
                "/api/v1/leases/acquire",
                headers=hadm,
                json={"constraints": {"node_tags": ["mac"]}},
            )
            assert r_no_tags.status_code == 503
            assert r_no_tags.json()["error"]["details"]["reason"] == "no_matching_tags"
            assert r_no_tags.json()["error"]["retryable"] is False

            # Hold p1 BUSY -> second request fails with profile_in_use
            r_hold = await api.post("/api/v1/leases/acquire", headers=hadm, json={"profile_id": p1})
            assert r_hold.status_code == 200
            r_in_use = await api.post("/api/v1/leases/acquire", headers=hadm, json={"profile_id": p1})
            assert r_in_use.status_code == 409
            assert r_in_use.json()["error"]["details"]["reason"] == "profile_in_use"
            r_rel_h = await api.delete(f"/api/v1/leases/{r_hold.json()['id']}", headers=hadm)
            assert r_rel_h.status_code == 200

            # 10.3 CREATE timeout triggers GET_BROWSER reconciliation (promotes existing READY)
            p_to = (await api.post("/api/v1/profiles", headers=hadm, json={"name": "p-timeout"})).json()[
                "id"
            ]
            # Intercept next pre-allocated instance_id to fail CREATE with timeout after creating on node
            orig_send = hub.send_command

            async def _timeout_first_create(node_id: str, **kw: Any) -> CommandResultPayload:
                if kw["command_type"] == MessageType.CREATE_BROWSER:
                    p = kw["payload"]
                    iid = p.instance_id if hasattr(p, "instance_id") else p["instance_id"]
                    hub.timeout_once_instances.add(iid)
                return await orig_send(node_id, **kw)

            hub.send_command = _timeout_first_create  # type: ignore[method-assign]
            r_rec = await api.post("/api/v1/leases/acquire", headers=hadm, json={"profile_id": p_to})
            hub.send_command = orig_send  # type: ignore[method-assign]
            assert r_rec.status_code == 201
            assert any(c[1] == MessageType.GET_BROWSER for c in hub.calls)
            assert (await api.delete(f"/api/v1/leases/{r_rec.json()['id']}", headers=hadm)).status_code == 200

            # 10.4 Idle timeout reaper
            async with factory() as s:
                reaped = await reap_idle_instances(
                    s,
                    idle_ttl_seconds=cfg.scheduler.idle_instance_ttl_seconds,
                    hub_client=hub,
                    now=clock() + timedelta(seconds=cfg.scheduler.idle_instance_ttl_seconds + 30),
                )
                assert reaped >= 2
                idle_aud = (
                    await s.execute(select(AuditEvent).where(AuditEvent.action == "instance.idle_stop"))
                ).scalars().all()
                assert len(idle_aud) >= 2

            # 10.5 LRU eviction vs non-evictable fresh READY instance (<60s)
            # Restrict n2 & n3 offline/draining; leave n1 with capacity 1, create READY p_lru (idle)
            async with factory() as s:
                (await s.get(Node, "n2")).status = NodeState.OFFLINE.value  # type: ignore[union-attr]
                (await s.get(Node, "n3")).status = NodeState.OFFLINE.value  # type: ignore[union-attr]
                db_n1 = await s.get(Node, "n1")
                assert db_n1 is not None
                db_n1.policy_max_instances = 1
                await s.commit()

            p_lru = (await api.post("/api/v1/profiles", headers=hadm, json={"name": "p-lru"})).json()["id"]
            r_lru = await api.post("/api/v1/leases/acquire", headers=hadm, json={"profile_id": p_lru})
            assert r_lru.status_code == 201
            assert (await api.delete(f"/api/v1/leases/{r_lru.json()['id']}", headers=hadm)).status_code == 200

            # Fresh READY (<60s) MUST NOT be evicted -> all_nodes_full (503)
            r_no_evict = await api.post("/api/v1/leases/acquire", headers=hadm, json={})
            assert r_no_evict.status_code == 503
            assert r_no_evict.json()["error"]["details"]["reason"] == "all_nodes_full"

            # Backdate last_used_at > 60s -> next acquire evicts p_lru cleanly and succeeds!
            async with factory() as s:
                inst_lru = await s.get(BrowserInstance, r_lru.json()["instance_id"])
                assert inst_lru is not None
                inst_lru.last_used_at = clock() - timedelta(seconds=120)
                await s.commit()
            r_evicted_ok = await api.post("/api/v1/leases/acquire", headers=hadm, json={})
            assert r_evicted_ok.status_code == 201
            assert r_evicted_ok.json()["node_id"] == "n1"

            # 10.8 node_resource_pressure failure reason when matching node is DEGRADED
            async with factory() as s:
                (await s.get(Node, "n1")).status = NodeState.DEGRADED.value  # type: ignore[union-attr]
                await s.commit()
            r_press = await api.post(
                "/api/v1/leases/acquire",
                headers=hadm,
                json={"constraints": {"node_tags": ["corp"]}},
            )
            assert r_press.status_code == 503
            assert r_press.json()["error"]["details"]["reason"] == "node_resource_pressure"

            # Restore n1 ONLINE (occupied 1/1 -> all_nodes_full), test 10.6 async queueing + FIFO + cancel!
            async with factory() as s:
                (await s.get(Node, "n1")).status = NodeState.ONLINE.value  # type: ignore[union-attr]
                await s.commit()

            r_q_req1 = await api.post(
                "/api/v1/leases/acquire", headers=hadm, json={"wait_timeout_seconds": 60}
            )
            assert r_q_req1.status_code == 202
            acq_id1 = r_q_req1.json()["acquisition_request_id"]
            r_q_req2 = await api.post(
                "/api/v1/leases/acquire", headers=hadm, json={"wait_timeout_seconds": 60}
            )
            assert r_q_req2.status_code == 202
            acq_id2 = r_q_req2.json()["acquisition_request_id"]

            # Cancel acq_id2, release r_evicted_ok -> dispatcher fulfills acq_id1 FIFO!
            r_del_q2 = await api.delete(f"/api/v1/acquisition-requests/{acq_id2}", headers=hadm)
            assert r_del_q2.status_code == 200
            assert (
                await api.delete(f"/api/v1/leases/{r_evicted_ok.json()['id']}", headers=hadm)
            ).status_code == 200

            async with factory() as s:
                disp = await dispatch_waiting_acquisitions(s, settings=cfg, hub_client=hub)
                assert disp["fulfilled"] == 1

            st1 = (await api.get(f"/api/v1/acquisition-requests/{acq_id1}", headers=hadm)).json()
            assert st1["state"] == "FULFILLED"
            assert st1["lease"] is not None
            assert (
                await api.delete(f"/api/v1/leases/{st1['lease']['id']}", headers=hadm)
            ).status_code == 200

            # 10.9 Concurrency test: 20 simultaneous acquires on n1 (cap=2) & n2 (cap=2) + shared profile race
            async with factory() as s:
                db_n1 = await s.get(Node, "n1")
                db_n2 = await s.get(Node, "n2")
                assert db_n1 and db_n2
                db_n1.policy_max_instances = None
                db_n1.reported_max_instances = 2
                db_n2.status = NodeState.ONLINE.value
                db_n2.reported_max_instances = 2
                await s.commit()

            shared_prof = (
                await api.post("/api/v1/profiles", headers=hadm, json={"name": "race-shared"})
            ).json()["id"]

            async def _one_acq(i: int) -> int:
                body = {"profile_id": shared_prof} if i < 5 else {}
                resp = await api.post("/api/v1/leases/acquire", headers=hadm, json=body)
                return resp.status_code

            codes = await asyncio.gather(*[_one_acq(i) for i in range(20)])
            granted_count = sum(1 for c in codes if c in (200, 201))
            assert 1 <= granted_count <= 4  # never over-allocated past 2+2=4 capacity!

            async with factory() as s:
                non_stopped_total = int(
                    (
                        await s.execute(
                            select(func.count())
                            .select_from(BrowserInstance)
                            .where(BrowserInstance.state != InstanceState.STOPPED.value)
                        )
                    ).scalar_one()
                )
                assert non_stopped_total <= 4
                shared_active = int(
                    (
                        await s.execute(
                            select(func.count())
                            .select_from(BrowserInstance)
                            .where(
                                BrowserInstance.profile_id == shared_prof,
                                BrowserInstance.state != InstanceState.STOPPED.value,
                            )
                        )
                    ).scalar_one()
                )
                assert shared_active <= 1
    finally:
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_group11_leases_ttl_grace_fencing_and_auth_hook() -> None:
    """Tests 11.1-11.8: epoch monotonicity, GRACE recovery, fencing, offline hold, auth hook."""
    clock = FakeClock()
    cfg = ControlSettings(
        lease=LeaseSettings(ttl_seconds=120, reconnect_grace_seconds=60),
    )
    engine, factory = create_engine_and_factory(cfg.database_url)
    hub = MockHubClient()
    app = create_api_app(
        cfg, db_engine=engine, hub_client=hub, enable_leader_tasks=False, clock=clock
    )

    try:
        async with factory() as s:
            await _cleanup_db(s)
            admin = await create_principal(
                s, name="l-admin", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            user_a = await create_principal(
                s, name="l-a", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            user_b = await create_principal(
                s, name="l-b", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            _, tok_adm = await create_api_key(
                s,
                principal_id=admin.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
            )
            key_a, tok_a = await create_api_key(
                s,
                principal_id=user_a.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
            )
            _, tok_b = await create_api_key(
                s,
                principal_id=user_b.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.OPERATOR]),
            )
            s.add(_make_node("node-l1", reported_max=4))
            await s.commit()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as api:
            hadm = {"Authorization": f"Bearer {tok_adm}"}
            ha = {"Authorization": f"Bearer {tok_a}"}
            hb = {"Authorization": f"Bearer {tok_b}"}

            prof = (await api.post("/api/v1/profiles", headers=ha, json={"name": "l-prof"})).json()["id"]

            # 11.2 Grant L1 -> epoch=1; user B gets 404 on renew/get
            r_l1 = await api.post("/api/v1/leases/acquire", headers=ha, json={"profile_id": prof})
            assert r_l1.status_code == 201
            l1 = r_l1.json()
            assert l1["lease_epoch"] == 1
            assert (await api.post(f"/api/v1/leases/{l1['id']}/renew", headers=hb)).status_code == 404

            # Wrong epoch on renew -> 409 STALE_EPOCH
            r_stale_ep = await api.post(
                f"/api/v1/leases/{l1['id']}/renew", headers=ha, json={"lease_epoch": 99}
            )
            assert r_stale_ep.status_code == 409
            assert r_stale_ep.json()["error"]["code"] == "STALE_EPOCH"

            # 11.4 Let L1 pass TTL -> scanner transitions ACTIVE -> GRACE; renew recovers back to ACTIVE!
            async with factory() as s:
                db_l1 = await s.get(Lease, l1["id"])
                assert db_l1 is not None
                db_l1.expires_at = clock() - timedelta(seconds=5)
                await s.commit()
                res_s1 = await scan_leases_once(s, hub_client=hub, reconnect_grace_seconds=60, now=clock())
                assert res_s1["entered_grace"] == 1

            l1_grace = (await api.get(f"/api/v1/leases/{l1['id']}", headers=ha)).json()
            assert l1_grace["state"] == "GRACE"
            assert l1_grace["grace_until"] is not None

            r_recover = await api.post(f"/api/v1/leases/{l1['id']}/renew", headers=ha)
            assert r_recover.status_code == 200
            assert r_recover.json()["state"] == "ACTIVE"
            assert r_recover.json()["lease_epoch"] == 1  # epoch unchanged on renew!

            # 11.6 Idempotent DELETE release -> CLOSE_TUNNEL sent -> RELEASED; second DELETE succeeds
            r_rel1 = await api.delete(f"/api/v1/leases/{l1['id']}", headers=ha)
            assert r_rel1.status_code == 200
            assert r_rel1.json()["state"] == "RELEASED"
            assert hub.fenced_epochs[l1["instance_id"]] == 1
            r_rel2 = await api.delete(f"/api/v1/leases/{l1['id']}", headers=ha)
            assert r_rel2.status_code == 200
            assert r_rel2.json()["state"] == "RELEASED"

            # Renewing terminal RELEASED lease -> 409 LEASE_EXPIRED
            r_term_renew = await api.post(f"/api/v1/leases/{l1['id']}/renew", headers=ha)
            assert r_term_renew.status_code == 409
            assert r_term_renew.json()["error"]["code"] == "LEASE_EXPIRED"

            # 11.2 Grant L2 on same READY instance -> lease_epoch == 2 > 1
            r_l2 = await api.post("/api/v1/leases/acquire", headers=ha, json={"profile_id": prof})
            assert r_l2.status_code == 200
            l2 = r_l2.json()
            assert l2["lease_epoch"] == 2

            # 11.5 Admin revoke while node OFFLINE -> lease stays REVOKING and instance stays unallocatable
            hub.offline_nodes.add("node-l1")
            r_rev_off = await api.post(
                f"/api/v1/leases/{l2['id']}/revoke",
                headers=hadm,
                json={"reason": "security_incident"},
            )
            assert r_rev_off.status_code == 200
            assert r_rev_off.json()["state"] == "REVOKING"

            # Cannot acquire same profile while REVOKING!
            r_blocked = await api.post("/api/v1/leases/acquire", headers=ha, json={"profile_id": prof})
            assert r_blocked.status_code == 409

            # Node reconnects -> scanner completes CLOSE_TUNNEL{fence_epoch=2} -> RELEASED!
            hub.offline_nodes.clear()
            async with factory() as s:
                res_s2 = await scan_leases_once(s, hub_client=hub, reconnect_grace_seconds=60, now=clock())
                assert res_s2["fenced_released"] == 1
            assert hub.fenced_epochs[l2["instance_id"]] == 2
            l2_after = (await api.get(f"/api/v1/leases/{l2['id']}", headers=hadm)).json()
            assert l2_after["state"] == "RELEASED"

            # 11.7 & 11.8 Principal API key revocation hook revokes & fences active lease automatically!
            r_l3 = await api.post("/api/v1/leases/acquire", headers=ha, json={"profile_id": prof})
            assert r_l3.status_code == 200
            l3 = r_l3.json()
            assert l3["lease_epoch"] == 3

            r_key_rev = await api.post(f"/api/v1/api-keys/{key_a.id}/revoke", headers=hadm)
            assert r_key_rev.status_code == 200
            l3_after = (await api.get(f"/api/v1/leases/{l3['id']}", headers=hadm)).json()
            assert l3_after["state"] == "RELEASED"
            assert hub.fenced_epochs[l3["instance_id"]] == 3
    finally:
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()
