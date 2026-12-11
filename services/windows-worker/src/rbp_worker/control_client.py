"""Outbound WSS ControlClient, command dedup/dispatch, heartbeat, and credential rotation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import platform
import random
import shutil
import ssl
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psutil
import structlog
import websockets
from pydantic import ValidationError
from rbp_protocol import (
    PROTOCOL_VERSION,
    CloseTunnelPayload,
    CommandResultPayload,
    ControlEnvelope,
    CreateBrowserPayload,
    ErrorCode,
    GetBrowserPayload,
    HeartbeatPayload,
    InstanceEventPayload,
    InstanceState,
    MessageType,
    NodeHelloPayload,
    NodeSnapshotPayload,
    OpenTunnelPayload,
    RotateCredentialPayload,
    ScreenshotPayload,
    StopBrowserPayload,
    build_envelope,
    decode_control_message,
    encode_control_message,
)

from rbp_worker.chrome import cdp_capture_target_screenshot
from rbp_worker.config import WorkerSettings
from rbp_worker.instance_manager import InstanceError, InstanceManager
from rbp_worker.store import WorkerStore
from rbp_worker.tunnel_manager import TunnelManager
from rbp_worker.win32_utils import detect_windows_session, dpapi_protect, dpapi_unprotect

log = structlog.get_logger("rbp_worker.control_client")


@dataclass
class StoredNodeCredential:
    node_id: str
    node_credential: str
    issued_at: datetime
    expires_at: datetime


def save_node_credential(path: Path, cred: StoredNodeCredential) -> None:
    """Encrypt and atomically write node credentials to disk via Windows DPAPI."""
    payload = json.dumps(
        {
            "node_id": cred.node_id,
            "node_credential": cred.node_credential,
            "issued_at": cred.issued_at.astimezone(UTC).isoformat(),
            "expires_at": cred.expires_at.astimezone(UTC).isoformat(),
        }
    ).encode("utf-8")
    encrypted = dpapi_protect(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_bytes(encrypted)
    os.replace(tmp_path, path)


def load_node_credential(path: Path) -> StoredNodeCredential:
    """Decrypt DPAPI-protected node credential file for the current Windows user."""
    blob = path.read_bytes()
    raw = json.loads(dpapi_unprotect(blob).decode("utf-8"))
    return StoredNodeCredential(
        node_id=str(raw["node_id"]),
        node_credential=str(raw["node_credential"]),
        issued_at=datetime.fromisoformat(str(raw["issued_at"])),
        expires_at=datetime.fromisoformat(str(raw["expires_at"])),
    )


async def enroll_with_control_plane(
    *,
    api_base_url: str,
    enroll_token: str,
    node_name: str | None,
    credential_path: Path,
    ca_bundle_path: Path | None = None,
) -> StoredNodeCredential:
    """Consume one-time enroll token and persist DPAPI-encrypted node credential."""
    verify: bool | str = str(ca_bundle_path) if ca_bundle_path else True
    async with httpx.AsyncClient(base_url=api_base_url.rstrip("/"), verify=verify, trust_env=False) as c:
        resp = await c.post(
            "/api/v1/nodes/enroll",
            json={"enroll_token": enroll_token, "name": node_name},
        )
        resp.raise_for_status()
        data = resp.json()

    now = datetime.now(UTC)
    stored = StoredNodeCredential(
        node_id=str(data["node_id"]),
        node_credential=str(data["node_credential"]),
        issued_at=now,
        expires_at=datetime.fromisoformat(str(data["credential_expires_at"])),
    )
    save_node_credential(credential_path, stored)
    return stored


def build_ssl_context(ca_bundle_path: Path | None) -> ssl.SSLContext | None:
    if ca_bundle_path is None:
        return None
    return ssl.create_default_context(cafile=str(ca_bundle_path))


class ControlClient:
    """Maintains outbound control WSS session with reconnect backoff, snapshot, heartbeat, & commands."""

    def __init__(
        self,
        *,
        settings: WorkerSettings,
        store: WorkerStore,
        instance_manager: InstanceManager,
        tunnel_manager: TunnelManager,
        credential: StoredNodeCredential,
        chrome_version: str = "157.0.8103.78",
        clock: Callable[[], datetime] | None = None,
        session_detector: Callable[[], tuple[int, str, bool]] | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._instances = instance_manager
        self._tunnels = tunnel_manager
        self._cred = credential
        self._chrome_version = chrome_version
        self._clock = clock or (lambda: datetime.now(UTC))
        self._session_detector = session_detector or detect_windows_session
        self._ssl_context = build_ssl_context(settings.ca_bundle_path)

        self._stop_event = asyncio.Event()
        self._runner_task: asyncio.Task[None] | None = None
        self._connected_once = asyncio.Event()
        self._ws: Any = None
        self._send_lock = asyncio.Lock()
        self._rotate_lock = asyncio.Lock()
        self._rotation_count = 0
        self._connection_epoch = 0
        self._handshake_ready = False
        self._pending_rotations: dict[str, asyncio.Future[CommandResultPayload]] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()

        # Hook InstanceManager events back over control channel
        self._instances.set_event_sink(self.send_instance_event)

    @property
    def rotation_count(self) -> int:
        return self._rotation_count

    @property
    def connection_epoch(self) -> int:
        return self._connection_epoch

    @property
    def handshake_ready(self) -> bool:
        return self._handshake_ready

    @property
    def current_credential(self) -> StoredNodeCredential:
        return self._cred

    def start(self) -> None:
        if self._runner_task is None or self._runner_task.done():
            self._stop_event.clear()
            self._runner_task = asyncio.create_task(self._run_forever(), name="worker-control-client")

    async def stop(self) -> None:
        self._stop_event.set()
        for t in list(self._bg_tasks):
            if not t.done():
                t.cancel()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._runner_task is not None:
            self._runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._runner_task
        self._runner_task = None

    async def wait_ready(self, timeout_seconds: float = 10.0) -> None:
        await asyncio.wait_for(self._connected_once.wait(), timeout=timeout_seconds)

    async def _send_envelope(self, env: ControlEnvelope) -> None:
        if self._ws is None:
            raise RuntimeError("Control WebSocket not connected")
        raw = encode_control_message(env)
        async with self._send_lock:
            await self._ws.send(raw)

    async def send_instance_event(self, payload: InstanceEventPayload) -> None:
        if not self._handshake_ready or self._ws is None:
            return
        env = build_envelope(
            MessageType.INSTANCE_EVENT,
            node_id=self._cred.node_id,
            connection_epoch=self._connection_epoch,
            payload=payload,
        )
        await self._send_envelope(env)

    async def maybe_rotate_credential_once(self) -> bool:
        """Check credential remaining TTL against threshold and rotate if expiring."""
        async with self._rotate_lock:
            if not self._handshake_ready or self._ws is None:
                return False
            total_ttl = (self._cred.expires_at - self._cred.issued_at).total_seconds()
            if total_ttl <= 0:
                return False
            remaining = (self._cred.expires_at - self._clock()).total_seconds()
            if remaining > total_ttl * self._settings.credential_rotate_threshold_fraction:
                return False

            req_id = f"rotate-{uuid.uuid4().hex[:12]}"
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[CommandResultPayload] = loop.create_future()
            self._pending_rotations[req_id] = fut
            try:
                env = build_envelope(
                    MessageType.ROTATE_CREDENTIAL,
                    node_id=self._cred.node_id,
                    connection_epoch=self._connection_epoch,
                    request_id=req_id,
                    payload=RotateCredentialPayload(reason="expiring"),
                )
                await self._send_envelope(env)
                res = await asyncio.wait_for(fut, timeout=10.0)
                if res.ok and "node_credential" in res.data:
                    new_cred = StoredNodeCredential(
                        node_id=self._cred.node_id,
                        node_credential=str(res.data["node_credential"]),
                        issued_at=self._clock(),
                        expires_at=datetime.fromisoformat(str(res.data["expires_at"])),
                    )
                    save_node_credential(self._settings.credential_path, new_cred)
                    self._cred = new_cred
                    self._rotation_count += 1
                    log.info("node_credential_rotated", node_id=self._cred.node_id)
                    return True
                return False
            finally:
                self._pending_rotations.pop(req_id, None)

    async def _run_forever(self) -> None:
        attempt = 0
        while not self._stop_event.is_set():
            try:
                await self._run_single_session()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                attempt += 1
                base = min(self._settings.reconnect_max_backoff_seconds, float(2 ** min(attempt, 6)))
                delay = base * (0.5 + random.random() * 0.5)
                log.warning(
                    "control_connection_lost",
                    attempt=attempt,
                    retry_in=round(delay, 2),
                    error=str(exc),
                )
                if self._stop_event.is_set():
                    break
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)

    async def _run_single_session(self) -> None:
        connect_kwargs: dict[str, Any] = {
            "additional_headers": {"Authorization": f"Bearer {self._cred.node_credential}"},
            "proxy": None,
            "max_size": 256 * 1024,
        }
        if self._settings.control_ws_url.startswith("wss://") and self._ssl_context is not None:
            connect_kwargs["ssl"] = self._ssl_context

        async with websockets.connect(self._settings.control_ws_url, **connect_kwargs) as ws:
            self._ws = ws
            self._handshake_ready = False
            sid, username, interactive = self._session_detector()
            vm = psutil.virtual_memory()
            hello = build_envelope(
                MessageType.NODE_HELLO,
                node_id=self._cred.node_id,
                connection_epoch=0,
                request_id="hello-1",
                payload=NodeHelloPayload(
                    worker_version=self._settings.worker_version,
                    protocol_version=PROTOCOL_VERSION,
                    os_version=platform.platform(),
                    windows_session_id=sid,
                    windows_username=username,
                    interactive_session=interactive or self._settings.allow_non_interactive,
                    chrome_version=self._chrome_version,
                    max_instances=self._settings.max_instances,
                    cpu_cores=psutil.cpu_count(logical=True) or 1,
                    total_memory_mb=max(1, int(vm.total // (1024 * 1024))),
                ),
            )
            await self._send_envelope(hello)

            # Await NODE_WELCOME
            raw_welcome = await asyncio.wait_for(ws.recv(), timeout=15.0)
            w_env, _ = decode_control_message(raw_welcome)
            if w_env.type != MessageType.NODE_WELCOME:
                raise RuntimeError(f"Expected NODE_WELCOME, got {w_env.type.value}")
            self._connection_epoch = w_env.connection_epoch

            # Send NODE_SNAPSHOT
            snap = build_envelope(
                MessageType.NODE_SNAPSHOT,
                node_id=self._cred.node_id,
                connection_epoch=self._connection_epoch,
                request_id="snap-1",
                payload=NodeSnapshotPayload(
                    instances=self._instances.snapshot_instances(),
                    profile_bindings=self._store.list_profile_ids(),
                ),
            )
            await self._send_envelope(snap)

            # Await SNAPSHOT_ACK (or commands only after SNAPSHOT_ACK!)
            while True:
                raw_next = await asyncio.wait_for(ws.recv(), timeout=15.0)
                n_env, _n_pay = decode_control_message(raw_next)
                if n_env.type == MessageType.SNAPSHOT_ACK:
                    self._handshake_ready = True
                    self._connected_once.set()
                    break
                if n_env.type == MessageType.OPEN_TUNNEL:
                    # Reject OPEN_TUNNEL sent prior to SNAPSHOT_ACK
                    err_reply = build_envelope(
                        MessageType.COMMAND_RESULT,
                        node_id=self._cred.node_id,
                        connection_epoch=self._connection_epoch,
                        request_id=n_env.request_id,
                        payload=CommandResultPayload(
                            ok=False,
                            command_type=MessageType.OPEN_TUNNEL,
                            error_code=ErrorCode.HANDSHAKE_INCOMPLETE,
                            error_message="OPEN_TUNNEL rejected prior to SNAPSHOT_ACK",
                        ),
                    )
                    await self._send_envelope(err_reply)

            hb_task = asyncio.create_task(self._heartbeat_loop(), name="worker-heartbeat")
            try:
                async for raw_msg in ws:
                    await self._handle_incoming(raw_msg)
            finally:
                hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb_task
                self._handshake_ready = False
                self._ws = None
                await self._tunnels.close_all(reason="control_disconnected")

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self._settings.heartbeat_interval_seconds)
            vm = psutil.virtual_memory()
            disk = shutil.disk_usage(self._settings.data_dir)
            states_count: dict[str, int] = {}
            active_rows = self._store.list_instances(active_only=True)
            for row in active_rows:
                states_count[row.state] = states_count.get(row.state, 0) + 1
            _, _, interactive = self._session_detector()
            hb_env = build_envelope(
                MessageType.HEARTBEAT,
                node_id=self._cred.node_id,
                connection_epoch=self._connection_epoch,
                payload=HeartbeatPayload(
                    cpu_percent=min(100.0, max(0.0, float(psutil.cpu_percent(interval=None)))),
                    memory_used_mb=int(vm.used // (1024 * 1024)),
                    memory_available_mb=int(vm.available // (1024 * 1024)),
                    disk_free_mb=int(disk.free // (1024 * 1024)),
                    disk_free_percent=round(100.0 * disk.free / max(1, disk.total), 2),
                    instance_count=self._instances.occupied_count(),
                    max_instances=self._settings.max_instances,
                    interactive_session=interactive or self._settings.allow_non_interactive,
                    instance_states=states_count,
                ),
            )
            await self._send_envelope(hb_env)
            with contextlib.suppress(Exception):
                await self.maybe_rotate_credential_once()

    async def _handle_incoming(self, raw_msg: str | bytes) -> None:
        try:
            env, typed = decode_control_message(raw_msg)
        except Exception as exc:
            log.warning("control_decode_failed", error=str(exc))
            try:
                raw_obj = json.loads(raw_msg.decode("utf-8") if isinstance(raw_msg, bytes) else raw_msg)
                req_id = raw_obj.get("request_id")
                raw_type = raw_obj.get("type")
                if (
                    isinstance(req_id, str)
                    and isinstance(raw_type, str)
                    and raw_type in MessageType.__members__
                ):
                    msg_type = MessageType(raw_type)
                    err_code = (
                        ErrorCode.VALIDATION_FAILED
                        if msg_type == MessageType.OPEN_TUNNEL
                        else ErrorCode.PROTOCOL_INVALID
                    )
                    err_reply = build_envelope(
                        MessageType.COMMAND_RESULT,
                        node_id=self._cred.node_id,
                        connection_epoch=self._connection_epoch,
                        request_id=req_id,
                        payload=CommandResultPayload(
                            ok=False,
                            command_type=msg_type,
                            error_code=err_code,
                            error_message=str(exc),
                        ),
                    )
                    await self._send_envelope(err_reply)
            except Exception:
                pass
            return

        if env.connection_epoch != 0 and env.connection_epoch != self._connection_epoch:
            return

        if env.type == MessageType.HEARTBEAT_ACK:
            return

        if env.type == MessageType.COMMAND_RESULT and isinstance(typed, CommandResultPayload):
            fut = self._pending_rotations.get(env.request_id)
            if fut is not None and not fut.done():
                fut.set_result(typed)
            return

        # Command handling with deadline check & persistent message_id deduplication
        if env.deadline_at is not None:
            dl = env.deadline_at if env.deadline_at.tzinfo else env.deadline_at.replace(tzinfo=UTC)
            if dl <= self._clock():
                expired = build_envelope(
                    MessageType.COMMAND_RESULT,
                    node_id=self._cred.node_id,
                    connection_epoch=self._connection_epoch,
                    request_id=env.request_id,
                    payload=CommandResultPayload(
                        ok=False,
                        command_type=env.type,
                        error_code=ErrorCode.DEADLINE_EXCEEDED,
                        error_message="Command deadline expired before execution",
                    ),
                )
                await self._send_envelope(expired)
                return

        cached = self._store.get_command_result(str(env.message_id))
        if cached is not None:
            replay_payload = CommandResultPayload.model_validate(cached)
            await self._send_envelope(
                build_envelope(
                    MessageType.COMMAND_RESULT,
                    node_id=self._cred.node_id,
                    connection_epoch=self._connection_epoch,
                    request_id=env.request_id,
                    payload=replay_payload,
                )
            )
            return

        cmd_task = asyncio.create_task(
            self._run_and_reply_command(env, typed),
            name=f"worker-cmd-{env.type.value}-{env.request_id}",
        )
        self._bg_tasks.add(cmd_task)
        cmd_task.add_done_callback(self._bg_tasks.discard)

    async def _run_and_reply_command(self, env: ControlEnvelope, typed: Any) -> None:
        result_payload = await self._execute_command(env, typed)
        self._store.save_command_result(
            message_id=str(env.message_id),
            command_type=env.type.value,
            request_id=env.request_id,
            result_json=result_payload.model_dump(mode="json"),
        )
        try:
            await self._send_envelope(
                build_envelope(
                    MessageType.COMMAND_RESULT,
                    node_id=self._cred.node_id,
                    connection_epoch=self._connection_epoch,
                    request_id=env.request_id,
                    payload=result_payload,
                )
            )
        except Exception as exc:
            log.warning(
                "command_reply_send_failed",
                request_id=env.request_id,
                command_type=env.type.value,
                error=str(exc),
            )

    async def _execute_command(self, env: ControlEnvelope, typed: Any) -> CommandResultPayload:
        try:
            if env.type == MessageType.CREATE_BROWSER and isinstance(typed, CreateBrowserPayload):
                row = await self._instances.create_instance(
                    instance_id=typed.instance_id,
                    profile_id=typed.profile_id,
                    profile_mode=typed.profile_mode,
                    lease_epoch=typed.lease_epoch,
                )
                return CommandResultPayload(
                    ok=True,
                    command_type=env.type,
                    data={
                        "instance_id": row.instance_id,
                        "state": row.state,
                        "generation": row.generation,
                    },
                )

            if env.type == MessageType.STOP_BROWSER and isinstance(typed, StopBrowserPayload):
                stopped = await self._instances.stop_instance(
                    typed.instance_id,
                    profile_id=typed.profile_id,
                    generation=typed.generation,
                    reason=typed.reason,
                    delete_profile_dir=typed.delete_profile_dir,
                )
                return CommandResultPayload(
                    ok=True,
                    command_type=env.type,
                    data={
                        "instance_id": typed.instance_id,
                        "state": stopped.state if stopped else InstanceState.STOPPED.value,
                        "profile_dir_deleted": bool(typed.delete_profile_dir),
                    },
                )

            if env.type == MessageType.GET_BROWSER and isinstance(typed, GetBrowserPayload):
                info = await self._instances.get_browser_info(
                    typed.instance_id, include_targets=typed.include_targets
                )
                return CommandResultPayload(ok=True, command_type=env.type, data=info)

            if env.type == MessageType.OPEN_TUNNEL and isinstance(typed, OpenTunnelPayload):
                tdata = await self._tunnels.open_tunnel(
                    typed,
                    node_id=self._cred.node_id,
                    node_credential=self._cred.node_credential,
                    connection_epoch=self._connection_epoch,
                    handshake_ready=self._handshake_ready,
                )
                return CommandResultPayload(ok=True, command_type=env.type, data=tdata)

            if env.type == MessageType.CLOSE_TUNNEL and isinstance(typed, CloseTunnelPayload):
                closed = await self._tunnels.close_tunnel(
                    instance_id=typed.instance_id,
                    fence_epoch=typed.fence_epoch,
                    tunnel_id=typed.tunnel_id,
                    reason=typed.reason,
                )
                return CommandResultPayload(
                    ok=True,
                    command_type=env.type,
                    data={"closed_tunnels": closed, "fence_epoch": typed.fence_epoch},
                )

            if env.type == MessageType.SCREENSHOT and isinstance(typed, ScreenshotPayload):
                import hashlib

                row = self._store.get_instance(typed.instance_id)
                if (
                    row is None
                    or not row.cdp_port
                    or row.state
                    in {
                        InstanceState.STOPPING.value,
                        InstanceState.STOPPED.value,
                        InstanceState.FAILED.value,
                    }
                ):
                    raise InstanceError(ErrorCode.NOT_FOUND, f"Instance {typed.instance_id} not running")
                if typed.instance_generation is not None and row.generation != typed.instance_generation:
                    raise InstanceError(
                        ErrorCode.STALE_EPOCH,
                        f"Screenshot generation mismatch: {typed.instance_generation} != {row.generation}",
                    )
                if typed.lease_epoch is not None:
                    fenced = self._store.get_fenced_epoch(typed.instance_id)
                    if (
                        typed.lease_epoch <= max(row.fenced_epoch, fenced)
                        or typed.lease_epoch < row.lease_epoch
                    ):
                        raise InstanceError(
                            ErrorCode.STALE_EPOCH,
                            f"Screenshot lease epoch {typed.lease_epoch} fenced or stale",
                        )
                    if typed.lease_epoch > row.lease_epoch:
                        self._store.advance_lease_epoch(typed.instance_id, typed.lease_epoch)
                try:
                    png_bytes, w, h, truncated = await cdp_capture_target_screenshot(
                        row.cdp_port,
                        typed.target_id,
                        full_page=typed.full_page,
                        max_height_px=typed.max_height_px,
                        deadline_seconds=float(typed.timeout_seconds),
                    )
                except TimeoutError as exc:
                    raise InstanceError(
                        ErrorCode.CAPTURE_TIMEOUT,
                        f"Screenshot timed out after {typed.timeout_seconds}s",
                    ) from exc
                row_after = self._store.get_instance(typed.instance_id)
                fenced_after = self._store.get_fenced_epoch(typed.instance_id)
                if row_after is None or (
                    typed.instance_generation is not None
                    and row_after.generation != typed.instance_generation
                ) or (
                    typed.lease_epoch is not None
                    and (
                        row_after.lease_epoch != typed.lease_epoch
                        or max(row_after.fenced_epoch, fenced_after) >= typed.lease_epoch
                    )
                ):
                    raise InstanceError(
                        ErrorCode.STALE_EPOCH,
                        "Lease or instance became stale during screenshot capture",
                    )
                digest = hashlib.sha256(png_bytes).hexdigest()
                verify: bool | str = (
                    str(self._settings.ca_bundle_path) if self._settings.ca_bundle_path else True
                )
                async with httpx.AsyncClient(verify=verify, trust_env=False, timeout=15.0) as client:
                    up_resp = await client.put(
                        typed.upload_url,
                        content=png_bytes,
                        headers={
                            "Content-Type": "image/png",
                            "X-Upload-Token": typed.upload_token,
                            "X-Capture-Sha256": digest,
                            "X-Capture-Width": str(w or 0),
                            "X-Capture-Height": str(h or 0),
                            "X-Capture-Truncated": "true" if truncated else "false",
                        },
                    )
                    up_resp.raise_for_status()
                return CommandResultPayload(
                    ok=True,
                    command_type=env.type,
                    data={
                        "capture_id": typed.capture_id,
                        "sha256": digest,
                        "width": w,
                        "height": h,
                        "size_bytes": len(png_bytes),
                        "truncated": truncated,
                    },
                )

            return CommandResultPayload(
                ok=False,
                command_type=env.type,
                error_code=ErrorCode.UNKNOWN_TYPE,
                error_message=f"Unsupported command {env.type.value}",
            )
        except InstanceError as exc:
            return CommandResultPayload(
                ok=False,
                command_type=env.type,
                error_code=exc.code,
                error_message=str(exc),
                data=exc.details,
            )
        except ValidationError as exc:
            return CommandResultPayload(
                ok=False,
                command_type=env.type,
                error_code=ErrorCode.VALIDATION_FAILED,
                error_message=str(exc),
            )
        except Exception as exc:
            return CommandResultPayload(
                ok=False,
                command_type=env.type,
                error_code=ErrorCode.INTERNAL,
                error_message=str(exc),
            )
