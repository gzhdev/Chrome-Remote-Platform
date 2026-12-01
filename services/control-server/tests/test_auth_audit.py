"""Integration and unit tests for Group 5: Auth, RBAC, Console Session, CLI, Audit Chain & Retention."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from rbp_control.api.app import create_api_app
from rbp_control.audit.service import (
    purge_expired_audit_events,
    record_audit_event,
    verify_audit_chain,
)
from rbp_control.auth.authz import (
    authorize_capture,
    authorize_instance_access,
    authorize_lease,
    authorize_profile,
)
from rbp_control.auth.dependencies import AuthContext
from rbp_control.auth.service import (
    ROLE_ALLOWED_SCOPES,
    create_api_key,
    create_principal,
    create_project,
    disable_principal,
    revoke_api_key,
    set_lease_revocation_hook,
)
from rbp_control.cli import main as cli_main
from rbp_control.config import ControlSettings
from rbp_control.db.models import (
    ApiKey,
    AuditEvent,
    BrowserInstance,
    BrowserProfile,
    Capture,
    ConsoleSession,
    Lease,
    Node,
    Principal,
    ProfileAcl,
    Project,
    ProjectMember,
)
from rbp_control.db.session import create_engine_and_factory
from rbp_control.errors import AppError
from rbp_protocol import ErrorCode, PrincipalRole, PrincipalType, ProfileAclRole
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession


async def _cleanup_db(session: AsyncSession) -> None:
    """Clear tables touched by Group 5 tests in FK-safe order."""
    for model in (
        AuditEvent,
        Capture,
        Lease,
        BrowserInstance,
        ProfileAcl,
        BrowserProfile,
        ConsoleSession,
        ApiKey,
        ProjectMember,
        Project,
        Node,
        Principal,
    ):
        await session.execute(model.__table__.delete())
    await session.commit()


@pytest.mark.asyncio
async def test_group5_api_keys_rbac_session_and_audit() -> None:
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    app = create_api_app(cfg, db_engine=engine)
    transport = httpx.ASGITransport(app=app)

    try:
        async with factory() as s:
            await _cleanup_db(s)

        # 5.3 CLI bootstrap-admin: succeeds once, refuses second time without --force, allows --force --reason
        rc1 = await asyncio.to_thread(cli_main, ["bootstrap-admin", "--name", "root-admin"])
        assert rc1 == 0
        rc2 = await asyncio.to_thread(cli_main, ["bootstrap-admin", "--name", "root-admin-2"])
        assert rc2 == 1
        rc3 = await asyncio.to_thread(cli_main, ["bootstrap-admin", "--name", "root-admin-2", "--force"])
        assert rc3 == 2  # --force requires --reason
        rc4 = await asyncio.to_thread(
            cli_main,
            ["bootstrap-admin", "--name", "root-admin-2", "--force", "--reason", "emergency"],
        )
        assert rc4 == 0

        # Obtain an admin key cleanly via DB service for HTTP API tests
        async with factory() as s:
            p_admin = (
                await s.execute(select(Principal).where(Principal.name == "root-admin"))
            ).scalar_one()
            admin_key_rec, admin_plaintext = await create_api_key(
                s,
                principal_id=p_admin.id,
                pepper=cfg.auth.server_pepper,
                scopes=sorted(ROLE_ALLOWED_SCOPES[PrincipalRole.PLATFORM_ADMIN]),
                name="test-admin-key",
            )
            await s.commit()

        # 5.1 Plaintext never stored in DB, only returned at creation; prefix lookup + revocation works
        assert admin_plaintext.startswith("rbp_")
        async with factory() as s:
            stored = await s.get(ApiKey, admin_key_rec.id)
            assert stored is not None
            assert stored.prefix == admin_plaintext.split("_", 2)[1]
            assert admin_plaintext not in stored.key_hash
            assert admin_plaintext.split("_", 2)[2] not in stored.key_hash

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers_admin = {"Authorization": f"Bearer {admin_plaintext}"}

            # Create Operator, Project Admin, two Projects, and project membership
            r_op = await client.post(
                "/api/v1/principals",
                headers=headers_admin,
                json={"name": "op-user", "type": "user", "role": "operator"},
            )
            assert r_op.status_code == 201
            op_id = r_op.json()["id"]

            r_pa = await client.post(
                "/api/v1/principals",
                headers=headers_admin,
                json={"name": "proj-admin", "type": "user", "role": "project_admin"},
            )
            assert r_pa.status_code == 201
            pa_id = r_pa.json()["id"]

            r_proj_a = await client.post(
                "/api/v1/projects",
                headers=headers_admin,
                json={"name": "project-a", "owner_id": pa_id},
            )
            assert r_proj_a.status_code == 201
            proj_a_id = r_proj_a.json()["id"]

            r_proj_b = await client.post(
                "/api/v1/projects",
                headers=headers_admin,
                json={"name": "project-b", "owner_id": p_admin.id},
            )
            assert r_proj_b.status_code == 201
            proj_b_id = r_proj_b.json()["id"]

            r_mem = await client.post(
                f"/api/v1/projects/{proj_a_id}/members",
                headers=headers_admin,
                json={"principal_id": pa_id, "role": "project_admin"},
            )
            assert r_mem.status_code == 201

            # 5.2 Scope intersection: Platform Admin key with browser:acquire lacks admin:*
            r_narrow_admin_key = await client.post(
                "/api/v1/api-keys",
                headers=headers_admin,
                json={
                    "principal_id": p_admin.id,
                    "name": "narrow-admin",
                    "scopes": ["browser:acquire"],
                },
            )
            assert r_narrow_admin_key.status_code == 201
            narrow_admin_token = r_narrow_admin_key.json()["api_key"]
            r_denied_scope = await client.get(
                "/api/v1/principals",
                headers={"Authorization": f"Bearer {narrow_admin_token}"},
            )
            assert r_denied_scope.status_code == 403
            assert r_denied_scope.json()["error"]["code"] == "FORBIDDEN"

            # Operator role intersected with admin:audit requested at key creation still yields no admin:audit
            r_op_key = await client.post(
                "/api/v1/api-keys",
                headers=headers_admin,
                json={
                    "principal_id": op_id,
                    "name": "op-key",
                    "scopes": ["browser:acquire", "profile:read", "admin:audit"],
                },
            )
            assert r_op_key.status_code == 201
            op_token = r_op_key.json()["api_key"]
            r_op_audit = await client.get(
                "/api/v1/audit-events",
                headers={"Authorization": f"Bearer {op_token}"},
            )
            assert r_op_audit.status_code == 403

            # Reject node credentials (domain separation)
            r_node_cred = await client.get(
                "/api/v1/auth/session",
                headers={"Authorization": "Bearer rbpn_node1_secret"},
            )
            assert r_node_cred.status_code == 401

            # Project Admin key with admin:audit + admin:principals
            r_pa_key = await client.post(
                "/api/v1/api-keys",
                headers=headers_admin,
                json={
                    "principal_id": pa_id,
                    "name": "pa-key",
                    "scopes": ["admin:audit", "admin:principals"],
                },
            )
            assert r_pa_key.status_code == 201
            pa_token = r_pa_key.json()["api_key"]

            # Project Admin cannot create principals (Platform Admin only) -> 403
            r_pa_create_p = await client.post(
                "/api/v1/principals",
                headers={"Authorization": f"Bearer {pa_token}"},
                json={"name": "nope", "type": "user", "role": "operator"},
            )
            assert r_pa_create_p.status_code == 403

            # 5.4 Console session: HttpOnly/SameSite cookie, CSRF enforcement, idle expiration
            r_login = await client.post(
                "/api/v1/auth/session",
                json={"api_key": admin_plaintext},
            )
            assert r_login.status_code == 200
            csrf_tok = r_login.json()["csrf_token"]
            assert csrf_tok
            set_cookie_headers = r_login.headers.get_list("set-cookie")
            sid_cookie_hdr = next(h for h in set_cookie_headers if h.startswith("rbp_session="))
            csrf_cookie_hdr = next(h for h in set_cookie_headers if h.startswith("rbp_csrf="))
            assert "HttpOnly" in sid_cookie_hdr
            assert "samesite=strict" in sid_cookie_hdr.lower()
            assert "HttpOnly" not in csrf_cookie_hdr
            assert "samesite=strict" in csrf_cookie_hdr.lower()

            # Read with session cookie succeeds without CSRF header
            r_me = await client.get("/api/v1/auth/session")
            assert r_me.status_code == 200
            assert r_me.json()["principal_id"] == p_admin.id

            # Write via session cookie WITHOUT CSRF header -> 403
            r_no_csrf = await client.post(
                "/api/v1/principals",
                json={"name": "via-cookie-no-csrf", "type": "user", "role": "operator"},
            )
            assert r_no_csrf.status_code == 403

            # Write via session cookie WITH mismatched CSRF header -> 403
            r_bad_csrf = await client.post(
                "/api/v1/principals",
                headers={"X-CSRF-Token": "wrong-csrf"},
                json={"name": "via-cookie-bad-csrf", "type": "user", "role": "operator"},
            )
            assert r_bad_csrf.status_code == 403

            # Write via session cookie WITH valid CSRF header -> 201
            r_ok_csrf = await client.post(
                "/api/v1/principals",
                headers={"X-CSRF-Token": csrf_tok},
                json={"name": "via-cookie-ok", "type": "user", "role": "operator"},
            )
            assert r_ok_csrf.status_code == 201

            # Idle expiration: backdate last_seen_at beyond console_session_idle_minutes
            async with factory() as s:
                await s.execute(
                    update(ConsoleSession).values(
                        last_seen_at=datetime.now(UTC)
                        - timedelta(minutes=cfg.auth.console_session_idle_minutes + 5)
                    )
                )
                await s.commit()

            r_expired_sess = await client.get("/api/v1/auth/session")
            assert r_expired_sess.status_code == 401

            # 5.5 Audit events scoping: Project Admin sees only project-a events
            async with factory() as s:
                await record_audit_event(
                    s,
                    actor_type="principal",
                    actor_id=p_admin.id,
                    action="profile.create",
                    resource_type="browser_profile",
                    resource_id="prof-a",
                    project_id=proj_a_id,
                    result="success",
                    request_id="req-a",
                )
                await record_audit_event(
                    s,
                    actor_type="principal",
                    actor_id=p_admin.id,
                    action="profile.create",
                    resource_type="browser_profile",
                    resource_id="prof-b",
                    project_id=proj_b_id,
                    result="success",
                    request_id="req-b",
                )
                await s.commit()

            r_all_audit = await client.get("/api/v1/audit-events", headers=headers_admin)
            assert r_all_audit.status_code == 200
            all_actions = {(e["project_id"], e["resource_id"]) for e in r_all_audit.json()["items"]}
            assert (proj_a_id, "prof-a") in all_actions
            assert (proj_b_id, "prof-b") in all_actions

            r_pa_audit = await client.get(
                "/api/v1/audit-events",
                headers={"Authorization": f"Bearer {pa_token}"},
            )
            assert r_pa_audit.status_code == 200
            pa_items = r_pa_audit.json()["items"]
            assert [e["project_id"] for e in pa_items] == [proj_a_id]
            assert pa_items[0]["resource_id"] == "prof-a"

            # Verify valid chain via CLI audit-verify
            assert (await asyncio.to_thread(cli_main, ["audit-verify"])) == 0

            # Revoke key and verify subsequent requests return 401
            key_to_revoke_id = r_narrow_admin_key.json()["id"]
            r_rev = await client.post(
                f"/api/v1/api-keys/{key_to_revoke_id}/revoke",
                headers=headers_admin,
            )
            assert r_rev.status_code == 200
            r_after_rev = await client.get(
                "/api/v1/auth/session",
                headers={"Authorization": f"Bearer {narrow_admin_token}"},
            )
            assert r_after_rev.status_code == 401

        # 5.5 Tamper detection: alter a stored audit_events field and verify broken chain
        async with factory() as s:
            ev_target = (
                await s.execute(select(AuditEvent).order_by(AuditEvent.seq.asc()).limit(1))
            ).scalar_one()
            await s.execute(
                update(AuditEvent).where(AuditEvent.id == ev_target.id).values(reason="tampered-by-attacker")
            )
            await s.commit()
            check_res = await verify_audit_chain(s)
            assert check_res.valid is False
            assert check_res.reason == "hash_tampered"
            assert check_res.broken_event_id == ev_target.id
        assert (await asyncio.to_thread(cli_main, ["audit-verify"])) == 1

    finally:
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_resource_authz_matrix_404_vs_403() -> None:
    """5.2 Resource-level default deny matrix: 404 to hide, 403 when visible without write role."""
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    try:
        async with factory() as s:
            await _cleanup_db(s)
            owner = await create_principal(
                s, name="owner", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            acl_user = await create_principal(
                s, name="acl-user", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            acl_mgr = await create_principal(
                s, name="acl-mgr", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            outsider = await create_principal(
                s, name="outsider", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            proj_admin = await create_principal(
                s, name="pa", principal_type=PrincipalType.USER, role=PrincipalRole.PROJECT_ADMIN
            )
            plat_admin = await create_principal(
                s, name="admin", principal_type=PrincipalType.USER, role=PrincipalRole.PLATFORM_ADMIN
            )
            proj = await create_project(s, name="p1", owner_id=proj_admin.id)
            node = Node(id="node-authz-1", name="node-authz-1", status="ONLINE")
            s.add(node)
            await s.flush()

            prof = BrowserProfile(
                id="prof-matrix-1",
                name="prof-matrix-1",
                owner_id=owner.id,
                project_id=proj.id,
                mode="persistent",
            )
            s.add(prof)
            await s.flush()
            s.add(ProfileAcl(profile_id=prof.id, principal_id=acl_user.id, role=ProfileAclRole.USER.value))
            s.add(
                ProfileAcl(profile_id=prof.id, principal_id=acl_mgr.id, role=ProfileAclRole.MANAGER.value)
            )

            inst = BrowserInstance(
                id="inst-matrix-1",
                node_id=node.id,
                profile_id=prof.id,
                state="BUSY",
            )
            s.add(inst)
            await s.flush()

            now = datetime.now(UTC)
            lease = Lease(
                id="lease-matrix-1",
                instance_id=inst.id,
                principal_id=acl_user.id,
                profile_id=prof.id,
                node_id=node.id,
                instance_generation=1,
                lease_epoch=1,
                state="ACTIVE",
                expires_at=now + timedelta(seconds=120),
            )
            cap = Capture(
                id="cap-matrix-1",
                instance_id=inst.id,
                lease_id=lease.id,
                requester_id=acl_user.id,
                project_id=proj.id,
                target_id="target-1",
                upload_token_hash="hash-placeholder",
                upload_token_expires_at=now + timedelta(seconds=120),
                format="png",
                state="READY",
                expires_at=now + timedelta(days=7),
            )
            s.add(lease)
            await s.flush()
            s.add(cap)
            await s.commit()

            def _ctx(p: Principal) -> AuthContext:
                r = PrincipalRole(p.role)
                return AuthContext(
                    principal=p,
                    role=r,
                    effective_scopes=ROLE_ALLOWED_SCOPES[r],
                    auth_method="api_key",
                )

            # Profile read & manage matrix
            for caller, can_read, can_manage, expected_err_on_manage in [
                (owner, True, True, None),
                (acl_mgr, True, True, None),
                (acl_user, True, False, ErrorCode.FORBIDDEN),  # visible -> 403
                (outsider, False, False, ErrorCode.PROFILE_NOT_FOUND),  # hidden -> 404
                (proj_admin, True, True, None),
                (plat_admin, True, True, None),
            ]:
                ctx = _ctx(caller)
                if can_read:
                    assert (await authorize_profile(s, ctx, prof.id, require_manage=False)).id == prof.id
                else:
                    with pytest.raises(AppError) as e_r:
                        await authorize_profile(s, ctx, prof.id, require_manage=False)
                    assert e_r.value.code == ErrorCode.PROFILE_NOT_FOUND
                if can_manage:
                    assert (await authorize_profile(s, ctx, prof.id, require_manage=True)).id == prof.id
                else:
                    with pytest.raises(AppError) as e_m:
                        await authorize_profile(s, ctx, prof.id, require_manage=True)
                    assert e_m.value.code == expected_err_on_manage

            # Lease, Instance, Capture hidden (404) for outsider & non-holder owner
            for holder_or_admin in (acl_user, proj_admin, plat_admin):
                assert (await authorize_lease(s, _ctx(holder_or_admin), lease.id)).id == lease.id
                assert (
                    await authorize_instance_access(s, _ctx(holder_or_admin), inst.id)
                ).id == inst.id
                assert (await authorize_capture(s, _ctx(holder_or_admin), cap.id)).id == cap.id

            for unauthorized in (outsider, owner):
                with pytest.raises(AppError) as e_l:
                    await authorize_lease(s, _ctx(unauthorized), lease.id)
                assert e_l.value.code == ErrorCode.NOT_FOUND
                with pytest.raises(AppError) as e_i:
                    await authorize_instance_access(s, _ctx(unauthorized), inst.id)
                assert e_i.value.code == ErrorCode.NOT_FOUND
                with pytest.raises(AppError) as e_c:
                    await authorize_capture(s, _ctx(unauthorized), cap.id)
                assert e_c.value.code == ErrorCode.NOT_FOUND

            # require_admin=True blocks operator lease holder but allows Project/Platform Admin
            with pytest.raises(AppError) as e_ia:
                await authorize_instance_access(s, _ctx(acl_user), inst.id, require_admin=True)
            assert e_ia.value.code == ErrorCode.NOT_FOUND
            pa_inst = await authorize_instance_access(s, _ctx(proj_admin), inst.id, require_admin=True)
            assert pa_inst.id == inst.id
    finally:
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_audit_retention_purge_and_chain_continuity() -> None:
    """5.6 Audit retention purge deletes old events, records audit.purge, and keeps chain verifiable."""
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    try:
        async with factory() as s:
            await _cleanup_db(s)
            t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
            t_old2 = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
            t_recent = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
            t_now = datetime(2026, 5, 15, 0, 0, tzinfo=UTC)

            await record_audit_event(
                s,
                actor_type="system",
                actor_id="seed",
                action="old.ev1",
                resource_type="node",
                resource_id="n1",
                result="success",
                request_id="r1",
                occurred_at=t0,
            )
            await record_audit_event(
                s,
                actor_type="system",
                actor_id="seed",
                action="old.ev2",
                resource_type="node",
                resource_id="n2",
                result="success",
                request_id="r2",
                occurred_at=t_old2,
            )
            await record_audit_event(
                s,
                actor_type="system",
                actor_id="seed",
                action="recent.ev3",
                resource_type="node",
                resource_id="n3",
                result="success",
                request_id="r3",
                occurred_at=t_recent,
            )
            await s.commit()

            deleted = await purge_expired_audit_events(s, retention_days=90, now=t_now)
            await s.commit()
            assert deleted == 2

            remaining = (
                await s.execute(select(AuditEvent).order_by(AuditEvent.seq.asc()))
            ).scalars().all()
            assert [ev.action for ev in remaining] == ["recent.ev3", "audit.purge"]
            assert json.loads(json.dumps(remaining[1].metadata_json))["deleted_count"] == 2

            verify = await verify_audit_chain(s)
            assert verify.valid is True
            assert verify.checked == 2
    finally:
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()


@pytest.mark.asyncio
async def test_lease_revocation_hook_on_key_revoke_and_principal_disable() -> None:
    """5.7 Revoking API key or disabling principal invokes lease revocation hook."""
    cfg = ControlSettings()
    engine, factory = create_engine_and_factory(cfg.database_url)
    calls: list[tuple[str, str]] = []

    async def fake_hook(_session: AsyncSession, principal_id: str, reason: str) -> list[str]:
        calls.append((principal_id, reason))
        return ["lease-1"]

    try:
        set_lease_revocation_hook(fake_hook)
        async with factory() as s:
            await _cleanup_db(s)
            p = await create_principal(
                s, name="hook-user", principal_type=PrincipalType.USER, role=PrincipalRole.OPERATOR
            )
            key_rec, _ = await create_api_key(
                s,
                principal_id=p.id,
                pepper=cfg.auth.server_pepper,
                scopes=["browser:acquire"],
            )
            await s.commit()

            await revoke_api_key(s, key_id=key_rec.id)
            await s.commit()
            assert calls == [(p.id, "api_key_revoked")]

            await disable_principal(s, principal_id=p.id)
            await s.commit()
            assert calls == [
                (p.id, "api_key_revoked"),
                (p.id, "principal_disabled"),
            ]
    finally:
        async def _noop(_s: AsyncSession, _pid: str, _r: str) -> list[str]:
            return []

        set_lease_revocation_hook(_noop)
        async with factory() as s:
            await _cleanup_db(s)
        await engine.dispose()
