"""Shared Prometheus metrics, DB snapshot collector, & protected /metrics route for rbp-api/hub."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Request, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from rbp_protocol import (
    OCCUPIED_INSTANCE_STATES,
    AcquisitionState,
    ErrorCode,
    InstanceState,
    LeaseState,
    NodeState,
    PrincipalRole,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.auth.keys import constant_time_equals
from rbp_control.auth.service import (
    ROLE_ALLOWED_SCOPES,
    authenticate_api_key,
    authenticate_console_session,
)
from rbp_control.config import ControlSettings
from rbp_control.db.models import AcquisitionRequest, BrowserInstance, Lease, Node, Tunnel
from rbp_control.errors import AppError
from rbp_control.nodes.validation import compute_effective_capacity

REGISTRY = CollectorRegistry(auto_describe=True)

# ---------------------------------------------------------------------------
# Control channel & node metrics (17.1, 17.2)
# ---------------------------------------------------------------------------

CONTROL_AUTH_FAILURES = Counter(
    "rbp_control_auth_failures_total",
    "Total control channel authentication rejections.",
    labelnames=("reason",),
    registry=REGISTRY,
)

CONTROL_HANDSHAKE_TIMEOUTS = Counter(
    "rbp_control_handshake_timeouts_total",
    "Total control channel handshake timeouts.",
    registry=REGISTRY,
)

CONTROL_HEARTBEAT_TIMEOUTS = Counter(
    "rbp_control_heartbeat_timeouts_total",
    "Total control channel heartbeat timeouts causing node OFFLINE.",
    registry=REGISTRY,
)

CONTROL_TLS_ERRORS = Counter(
    "rbp_control_tls_errors_total",
    "Total TLS / transport handshake failures reported on control channel.",
    registry=REGISTRY,
)

CONTROL_COMMANDS_TOTAL = Counter(
    "rbp_control_commands_total",
    "Total control commands dispatched from hub to nodes.",
    labelnames=("command_type", "outcome"),
    registry=REGISTRY,
)

NODE_CONNECTIONS_ACTIVE = Gauge(
    "rbp_node_connections_active",
    "Number of currently connected control WebSocket sessions.",
    registry=REGISTRY,
)

NODES_BY_STATE = Gauge(
    "rbp_nodes_by_state",
    "Number of registered nodes per NodeState.",
    labelnames=("state",),
    registry=REGISTRY,
)

NODE_HEARTBEAT_LAG_SECONDS = Gauge(
    "rbp_node_heartbeat_lag_seconds",
    "Seconds elapsed since the last heartbeat received from each node.",
    labelnames=("node_id",),
    registry=REGISTRY,
)

NODE_INSTANCES_USED = Gauge(
    "rbp_node_instances_used",
    "Active Chrome instances running on each node.",
    labelnames=("node_id",),
    registry=REGISTRY,
)

NODE_EFFECTIVE_MAX = Gauge(
    "rbp_node_effective_max",
    "Effective instance capacity limit for each node.",
    labelnames=("node_id",),
    registry=REGISTRY,
)

NODE_CPU_PERCENT = Gauge(
    "rbp_node_cpu_percent",
    "Last reported CPU utilization percentage per node.",
    labelnames=("node_id",),
    registry=REGISTRY,
)

NODE_MEMORY_AVAILABLE_MB = Gauge(
    "rbp_node_memory_available_mb",
    "Last reported available memory (MiB) per node.",
    labelnames=("node_id",),
    registry=REGISTRY,
)

NODE_DISK_FREE_PERCENT = Gauge(
    "rbp_node_disk_free_percent",
    "Last reported free disk percentage per node.",
    labelnames=("node_id",),
    registry=REGISTRY,
)

NODE_CONTROL_RECONNECTS_TOTAL = Counter(
    "rbp_node_control_reconnects_total",
    "Total node control WebSocket reconnections observed after initial connect.",
    labelnames=("node_id",),
    registry=REGISTRY,
)

# ---------------------------------------------------------------------------
# Instances, scheduling, & leases metrics
# ---------------------------------------------------------------------------

INSTANCES_BY_STATE = Gauge(
    "rbp_instances_by_state",
    "Number of browser instances per InstanceState.",
    labelnames=("state",),
    registry=REGISTRY,
)

INSTANCE_CREATE_TOTAL = Counter(
    "rbp_instance_create_total",
    "Total browser instance creations attempted.",
    labelnames=("outcome",),
    registry=REGISTRY,
)

INSTANCE_CREATE_SECONDS = Histogram(
    "rbp_instance_create_seconds",
    "Time taken to spawn and ready a new Chrome instance.",
    registry=REGISTRY,
)

ACQUISITION_QUEUE_LENGTH = Gauge(
    "rbp_acquisition_queue_length",
    "Current number of QUEUED acquisition requests.",
    registry=REGISTRY,
)

ACQUISITION_WAIT_SECONDS = Histogram(
    "rbp_acquisition_wait_seconds",
    "Time queued acquisition requests waited before fulfillment/termination.",
    registry=REGISTRY,
)

LEASE_ACQUIRE_LATENCY = Histogram(
    "rbp_lease_acquire_seconds",
    "Latency of lease acquisition requests.",
    registry=REGISTRY,
)

LEASES_BY_STATE = Gauge(
    "rbp_leases_by_state",
    "Number of leases per LeaseState.",
    labelnames=("state",),
    registry=REGISTRY,
)

LEASE_TRANSITIONS_TOTAL = Counter(
    "rbp_lease_transitions_total",
    "Total terminal or revoking lease outcome events.",
    labelnames=("outcome",),
    registry=REGISTRY,
)

PROFILE_LOCK_CONFLICTS_TOTAL = Counter(
    "rbp_profile_lock_conflicts_total",
    "Total acquire rejections due to a profile already being held by an active lease.",
    registry=REGISTRY,
)

# ---------------------------------------------------------------------------
# CDP gateway, tunnels, captures, HTTP & Internal RPC metrics
# ---------------------------------------------------------------------------

CDP_TUNNELS_ACTIVE = Gauge(
    "rbp_cdp_tunnels_active",
    "Current number of OPEN CDP data tunnels.",
    registry=REGISTRY,
)

TUNNEL_PAIR_SECONDS = Histogram(
    "rbp_tunnel_pair_seconds",
    "Time spent pairing client /cdp/connect WebSocket with worker data tunnel.",
    registry=REGISTRY,
)

TUNNEL_PAIR_FAILURES_TOTAL = Counter(
    "rbp_tunnel_pair_failures_total",
    "Total failed CDP tunnel pairings before traffic started.",
    labelnames=("reason",),
    registry=REGISTRY,
)

TUNNEL_BYTES_TOTAL = Counter(
    "rbp_tunnel_bytes_total",
    "Total bytes forwarded across CDP tunnels.",
    labelnames=("direction",),
    registry=REGISTRY,
)

CDP_ABNORMAL_DISCONNECTS_TOTAL = Counter(
    "rbp_cdp_abnormal_disconnects_total",
    "Total abnormal CDP WebSocket disconnects (close code != 1000).",
    labelnames=("reason",),
    registry=REGISTRY,
)

CAPTURE_TOTAL = Counter(
    "rbp_capture_total",
    "Total screenshot captures processed.",
    labelnames=("outcome",),
    registry=REGISTRY,
)

CAPTURE_SECONDS = Histogram(
    "rbp_capture_seconds",
    "End-to-end screenshot capture latency.",
    registry=REGISTRY,
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "rbp_http_request_duration_seconds",
    "HTTP request duration grouped by method, route template, and status code.",
    labelnames=("method", "route", "status_code"),
    registry=REGISTRY,
)

INTERNAL_RPC_DURATION_SECONDS = Histogram(
    "rbp_internal_rpc_duration_seconds",
    "Duration of internal HTTP RPC calls from rbp-api to rbp-hub.",
    labelnames=("operation", "outcome"),
    registry=REGISTRY,
)

INTERNAL_RPC_FAILURES_TOTAL = Counter(
    "rbp_internal_rpc_failures_total",
    "Total failed internal HTTP RPC calls from rbp-api to rbp-hub.",
    labelnames=("operation",),
    registry=REGISTRY,
)


def update_node_heartbeat_gauges(
    *,
    node_id: str,
    used_instances: int,
    effective_max: int,
    cpu_percent: float,
    memory_available_mb: int,
    disk_free_percent: float,
    lag_seconds: float = 0.0,
) -> None:
    """Update per-node Prometheus gauges immediately when a heartbeat arrives."""
    NODE_INSTANCES_USED.labels(node_id=node_id).set(used_instances)
    NODE_EFFECTIVE_MAX.labels(node_id=node_id).set(effective_max)
    NODE_CPU_PERCENT.labels(node_id=node_id).set(cpu_percent)
    NODE_MEMORY_AVAILABLE_MB.labels(node_id=node_id).set(memory_available_mb)
    NODE_DISK_FREE_PERCENT.labels(node_id=node_id).set(disk_free_percent)
    NODE_HEARTBEAT_LAG_SECONDS.labels(node_id=node_id).set(max(0.0, lag_seconds))


async def collect_db_metrics(session: AsyncSession, *, now: datetime | None = None) -> None:
    """Refresh state gauges across PostgreSQL tables prior to Prometheus scrape."""
    cur_now = now or datetime.now(UTC)

    # Node state counts + per-node capacity/resource gauges
    node_counts = {s.value: 0 for s in NodeState}
    used_rows = (
        await session.execute(
            select(BrowserInstance.node_id, func.count(BrowserInstance.id))
            .where(BrowserInstance.state.in_([s.value for s in OCCUPIED_INSTANCE_STATES]))
            .group_by(BrowserInstance.node_id)
        )
    ).all()
    used_map = {str(r[0]): int(r[1]) for r in used_rows}

    nodes = (await session.execute(select(Node))).scalars().all()
    for n in nodes:
        node_counts[n.status] = node_counts.get(n.status, 0) + 1
        eff_max = compute_effective_capacity(n.reported_max_instances, n.policy_max_instances)
        lag = 0.0
        if n.last_seen_at is not None:
            ls = n.last_seen_at if n.last_seen_at.tzinfo else n.last_seen_at.replace(tzinfo=UTC)
            lag = max(0.0, (cur_now - ls).total_seconds())
        update_node_heartbeat_gauges(
            node_id=n.id,
            used_instances=used_map.get(n.id, 0),
            effective_max=max(0, eff_max),
            cpu_percent=float(n.cpu_percent or 0.0),
            memory_available_mb=int(n.memory_available_mb or 0),
            disk_free_percent=float(n.disk_free_percent or 0.0),
            lag_seconds=lag,
        )
    for state_name, cnt in node_counts.items():
        NODES_BY_STATE.labels(state=state_name).set(cnt)

    # Instance states
    inst_counts = {s.value: 0 for s in InstanceState}
    inst_rows = (
        await session.execute(
            select(BrowserInstance.state, func.count(BrowserInstance.id)).group_by(BrowserInstance.state)
        )
    ).all()
    for st, cnt in inst_rows:
        inst_counts[str(st)] = int(cnt)
    for state_name, cnt in inst_counts.items():
        INSTANCES_BY_STATE.labels(state=state_name).set(cnt)

    # Lease states
    lease_counts = {s.value: 0 for s in LeaseState}
    lease_rows = (
        await session.execute(select(Lease.state, func.count(Lease.id)).group_by(Lease.state))
    ).all()
    for st, cnt in lease_rows:
        lease_counts[str(st)] = int(cnt)
    for state_name, cnt in lease_counts.items():
        LEASES_BY_STATE.labels(state=state_name).set(cnt)

    # Acquisition queue depth & active tunnels
    q_len = (
        await session.execute(
            select(func.count(AcquisitionRequest.id)).where(
                AcquisitionRequest.state == AcquisitionState.WAITING.value
            )
        )
    ).scalar_one()
    ACQUISITION_QUEUE_LENGTH.set(int(q_len or 0))

    open_tunnels = (
        await session.execute(select(func.count(Tunnel.id)).where(Tunnel.state == "OPEN"))
    ).scalar_one()
    CDP_TUNNELS_ACTIVE.set(int(open_tunnels or 0))


async def _authorize_metrics_scrape(request: Request) -> None:
    cfg: ControlSettings = request.app.state.settings
    auth_hdr = request.headers.get("authorization")
    bearer: str | None = None
    if auth_hdr and auth_hdr.startswith("Bearer "):
        bearer = auth_hdr.removeprefix("Bearer ").strip()

    if (
        bearer is not None
        and cfg.auth.metrics_scrape_token
        and constant_time_equals(bearer, cfg.auth.metrics_scrape_token)
    ):
        return

    factory = getattr(request.app.state, "session_factory", None)
    if factory is None:
        raise AppError(ErrorCode.UNAUTHENTICATED, "Authentication required for /metrics")

    async with factory() as session:
        if bearer is not None:
            if not bearer.startswith("rbp_"):
                raise AppError(ErrorCode.UNAUTHENTICATED, "Invalid metrics scrape credentials")
            matched = await authenticate_api_key(
                session,
                token=bearer,
                pepper=cfg.auth.server_pepper,
            )
            if matched is None:
                raise AppError(ErrorCode.UNAUTHENTICATED, "Invalid or revoked API key")
            principal, key_rec = matched
            role = PrincipalRole(principal.role)
            scopes = ROLE_ALLOWED_SCOPES[role] & frozenset(key_rec.scopes)
            await session.commit()
        else:
            cookie_val = request.cookies.get("rbp_session")
            if not cookie_val:
                raise AppError(ErrorCode.UNAUTHENTICATED, "Missing metrics scrape credentials")
            sess_auth = await authenticate_console_session(
                session,
                raw_session_id=cookie_val,
                idle_minutes=cfg.auth.console_session_idle_minutes,
            )
            if sess_auth is None:
                raise AppError(ErrorCode.UNAUTHENTICATED, "Invalid or expired console session")
            principal, console_sess = sess_auth
            role = PrincipalRole(principal.role)
            scopes = ROLE_ALLOWED_SCOPES[role] & frozenset(console_sess.scopes)
            await session.commit()

    if "admin:audit" not in scopes:
        raise AppError(ErrorCode.FORBIDDEN, "Missing required scope: admin:audit")


def create_metrics_router() -> APIRouter:
    router = APIRouter(tags=["observability"])

    @router.get("/metrics", include_in_schema=False)
    async def prometheus_metrics(request: Request) -> Response:
        await _authorize_metrics_scrape(request)
        factory = getattr(request.app.state, "session_factory", None)
        if factory is not None:
            async with factory() as session:
                await collect_db_metrics(session)
        return Response(content=generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)

    return router
