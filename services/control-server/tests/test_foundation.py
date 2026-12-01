"""Unit and PostgreSQL integration tests for Group 4 control-server foundation."""

from __future__ import annotations

import asyncio
import json
import uuid

import httpx
import pytest
import structlog
from fastapi import APIRouter
from rbp_control.api.app import create_api_app
from rbp_control.api.idempotency import check_idempotency, hash_request_payload, store_idempotency
from rbp_control.api.pagination import decode_cursor, encode_cursor, validate_limit
from rbp_control.api.rate_limit import PrincipalRateLimiter
from rbp_control.api.tasks import LeaderTaskRunner
from rbp_control.config import ControlSettings
from rbp_control.db.models import IdempotencyRecord
from rbp_control.events import PgEventListener, notify_event
from rbp_control.hub.app import create_hub_app
from rbp_control.logging import configure_logging, redact_text
from rbp_protocol import ErrorCode
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


def test_settings_defaults_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = ControlSettings()
    assert defaults.node.offline_after_seconds == 35
    assert defaults.node.heartbeat_interval_seconds == 10
    assert defaults.scheduler.default_node_capacity == 4
    assert defaults.scheduler.queue_when_full is True
    assert defaults.scheduler.max_queue_wait_seconds == 300
    assert defaults.lease.ttl_seconds == 120
    assert defaults.lease.renew_every_seconds == 30
    assert defaults.lease.reconnect_grace_seconds == 60
    assert defaults.cdp_gateway.ticket_ttl_seconds == 60
    assert defaults.cdp_gateway.max_open_connections_per_lease == 1
    assert defaults.cdp_gateway.tunnel_connect_timeout_seconds == 8
    assert defaults.cdp_gateway.max_message_mb == 32

    monkeypatch.setenv("RBP_SERVICE__PUBLIC_BASE_URL", "https://rbp.internal")
    monkeypatch.setenv("RBP_LEASE__TTL_SECONDS", "240")
    monkeypatch.setenv("RBP_SCHEDULER__DEFAULT_NODE_CAPACITY", "6")
    overridden = ControlSettings()
    assert overridden.service.public_base_url == "https://rbp.internal"
    assert overridden.lease.ttl_seconds == 240
    assert overridden.scheduler.default_node_capacity == 6


def test_logging_redacts_secrets_and_outputs_json(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("rbp-api", "INFO")
    log = structlog.get_logger("test")
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id="req-xyz")
    log.info(
        "secret_check",
        authorization="Bearer rbp_prefix12_secretvalue",
        url="wss://host/cdp/connect?ticket=supersecretticket123",
        note="token rbpn_node1_verysecret",
    )
    out = capsys.readouterr().out.strip()
    assert "supersecretticket123" not in out
    assert "secretvalue" not in out
    assert "verysecret" not in out
    parsed = json.loads(out)
    assert parsed["request_id"] == "req-xyz"
    assert parsed["authorization"] == "[REDACTED]"
    assert "[REDACTED]" in parsed["url"]
    assert "[REDACTED_NODE_CRED]" in parsed["note"]
    assert "secret123" not in redact_text("https://h/cdp/connect?ticket=secret123")


def test_pagination_and_rate_limiter() -> None:
    assert validate_limit(None) == 50
    assert validate_limit(200) == 200
    with pytest.raises(Exception) as exc_info:
        validate_limit(201)
    assert getattr(exc_info.value, "code", None) == ErrorCode.VALIDATION_FAILED

    cur = encode_cursor({"id": "abc", "ts": "2026-11-18T00:00:00Z"})
    assert decode_cursor(cur) == {"id": "abc", "ts": "2026-11-18T00:00:00Z"}
    with pytest.raises(Exception) as exc_cur:
        decode_cursor("not-valid-base64!")
    assert getattr(exc_cur.value, "code", None) == ErrorCode.VALIDATION_FAILED


async def test_rate_limiter_enforces_per_principal() -> None:
    now = [100.0]
    limiter = PrincipalRateLimiter(rate_per_second=1.0, burst=2, clock=lambda: now[0])
    await limiter.check("p-a")
    await limiter.check("p-a")
    with pytest.raises(Exception) as exc_info:
        await limiter.check("p-a")
    assert getattr(exc_info.value, "code", None) == ErrorCode.RATE_LIMITED
    assert getattr(exc_info.value, "headers", {}).get("Retry-After") == "1"
    # Different principal is unaffected
    await limiter.check("p-b")


async def test_request_id_error_body_and_internal_auth() -> None:
    settings = ControlSettings(database_url="postgresql+asyncpg://rbp:rbp@127.0.0.1:1/bad")
    app = create_api_app(settings)
    router = APIRouter()

    @router.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret sql dump")

    app.include_router(router)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_health = await client.get("/healthz", headers={"X-Request-Id": "req-abc-1"})
            assert r_health.status_code == 200
            assert r_health.headers["X-Request-Id"] == "req-abc-1"

            r_ready = await client.get("/readyz")
            assert r_ready.status_code == 503

            r_boom = await client.get("/boom", headers={"X-Request-Id": "req-boom-9"})
            assert r_boom.status_code == 500
            assert r_boom.headers["X-Request-Id"] == "req-boom-9"
            body = r_boom.json()
            assert body["error"]["code"] == "INTERNAL"
            assert "secret sql dump" not in body["error"]["message"]
            assert body["request_id"] == "req-boom-9"

    hub = create_hub_app(settings)
    async with hub.router.lifespan_context(hub):
        transport_hub = httpx.ASGITransport(app=hub)
        async with httpx.AsyncClient(transport=transport_hub, base_url="http://test") as client:
            r_unauth = await client.get("/internal/v1/ping")
            assert r_unauth.status_code == 401
            assert r_unauth.json()["error"]["code"] == "UNAUTHENTICATED"

            r_ok = await client.get(
                "/internal/v1/ping",
                headers={"X-Internal-Token": settings.internal.rpc_token},
            )
            assert r_ok.status_code == 200
            assert r_ok.json() == {"status": "ok"}


def test_nginx_blocks_internal_routes() -> None:
    from pathlib import Path

    nginx_conf = Path(__file__).resolve().parents[3] / "deploy" / "nginx" / "rbp.conf"
    conf_text = nginx_conf.read_text(encoding="utf-8")
    assert "proxy_pass http://rbp-api:8000" in conf_text
    assert "proxy_pass http://rbp-hub:8001" in conf_text
    assert "location /internal/" in conf_text
    assert "return 404;" in conf_text


@pytest.mark.integration
async def test_pg_readyz_idempotency_leader_and_events() -> None:
    cfg = ControlSettings()
    engine = create_async_engine(cfg.database_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    try:
        # 1) /readyz returns 200 against live migrated PG
        app = create_api_app(cfg, db_engine=engine)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r = await client.get("/readyz")
                assert r.status_code == 200
                assert r.json()["status"] == "ready"

        # 2) Idempotency-Key: match, mismatch -> 422, cross-principal isolated
        key = f"idem-{uuid.uuid4()}"
        h1 = hash_request_payload("POST", "/api/v1/leases/acquire", {"profile_id": "p1"})
        h2 = hash_request_payload("POST", "/api/v1/leases/acquire", {"profile_id": "p2"})
        async with factory() as session:
            await session.execute(delete(IdempotencyRecord).where(IdempotencyRecord.key == key))
            await store_idempotency(
                session,
                principal_id="user-a",
                key=key,
                method="POST",
                path="/api/v1/leases/acquire",
                request_hash=h1,
                status_code=201,
                response_json={"lease_id": "L1"},
            )
            await session.commit()

            hit = await check_idempotency(session, principal_id="user-a", key=key, request_hash=h1)
            assert hit == (201, {"lease_id": "L1"})

            with pytest.raises(Exception) as exc_mismatch:
                await check_idempotency(session, principal_id="user-a", key=key, request_hash=h2)
            assert getattr(exc_mismatch.value, "code", None) == ErrorCode.IDEMPOTENCY_KEY_REUSED

            # Different principal can reuse same key with different payload
            miss_other = await check_idempotency(session, principal_id="user-b", key=key, request_hash=h2)
            assert miss_other is None
            await session.execute(delete(IdempotencyRecord).where(IdempotencyRecord.key == key))
            await session.commit()

        # 3) Advisory lock leader election: only one of two runners becomes leader
        runs_a = 0
        runs_b = 0

        async def task_a() -> None:
            nonlocal runs_a
            runs_a += 1

        async def task_b() -> None:
            nonlocal runs_b
            runs_b += 1

        lock_id = 918273645
        runner_a = LeaderTaskRunner(engine, lock_id=lock_id, acquire_retry_seconds=0.1)
        runner_b = LeaderTaskRunner(engine, lock_id=lock_id, acquire_retry_seconds=0.1)
        runner_a.register("tick", 0.05, task_a)
        runner_b.register("tick", 0.05, task_b)
        await runner_a.start()
        await runner_b.start()
        await asyncio.sleep(0.25)
        assert runner_a.is_leader ^ runner_b.is_leader
        assert (runs_a > 0) ^ (runs_b > 0)
        await runner_a.stop()
        await runner_b.stop()

        # 4) PG LISTEN/NOTIFY + reconnect resubscribe
        received: list[tuple[str, str]] = []
        got_second = asyncio.Event()

        async def on_ev(ch: str, payload: str) -> None:
            received.append((ch, payload))
            if payload == "id-2":
                got_second.set()

        listener = PgEventListener(
            cfg.database_url,
            ["instance_changed", "node_changed", "lease_changed"],
            on_ev,
            reconnect_delay_seconds=0.1,
        )
        await listener.start()
        await listener.wait_connected()

        async with factory() as session:
            await notify_event(session, "instance_changed", "id-1")
            await session.commit()
        await asyncio.sleep(0.15)
        assert ("instance_changed", "id-1") in received

        # Simulate dropped DB connection -> auto-reconnect & resubscribe
        await listener.drop_connection_for_test()
        await asyncio.sleep(0.35)
        await listener.wait_connected()

        async with factory() as session:
            await notify_event(session, "lease_changed", "id-2")
            await session.commit()
        await asyncio.wait_for(got_second.wait(), timeout=3.0)
        assert ("lease_changed", "id-2") in received
        await listener.stop()
    finally:
        await engine.dispose()
