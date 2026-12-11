"""Chrome for Testing process launch, DevToolsActivePort discovery, loopback verification, and local CDP."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import psutil
import websockets
from rbp_protocol import ErrorCode

from rbp_worker.win32_utils import (
    Win32JobObject,
    capture_process_tree,
    find_alive_pid_map,
    kill_process_tree,
    resume_process_threads,
)

_CREATE_SUSPENDED = 0x00000004


class ChromeLaunchError(RuntimeError):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        alive_pids: dict[int, float | None] | None = None,
    ) -> None:
        self.code = code
        self.alive_pids: dict[int, float | None] = dict(alive_pids) if alive_pids else {}
        super().__init__(message)


@dataclass
class LaunchedChrome:
    pid: int
    create_time: float
    exe_path: str
    cdp_port: int
    browser_ws_path: str
    job: Win32JobObject


def check_port_loopback_only(pid: int, cdp_port: int) -> bool:
    """Verify the Chrome process listens on cdp_port ONLY on loopback (127.0.0.1 / ::1)."""
    try:
        proc = psutil.Process(pid)
    except psutil.Error:
        return False
    procs = [proc, *proc.children(recursive=True)]
    found_loopback = False
    for p in procs:
        try:
            for conn in p.net_connections(kind="tcp"):
                if conn.status == "LISTEN" and conn.laddr.port == cdp_port:
                    if conn.laddr.ip not in ("127.0.0.1", "::1"):
                        return False
                    found_loopback = True
        except psutil.Error:
            continue
    return found_loopback


def is_port_closed(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) != 0


async def fetch_json_version(port: int, *, deadline_seconds: float = 5.0) -> dict[str, Any]:
    async with httpx.AsyncClient(trust_env=False, timeout=deadline_seconds) as client:
        resp = await client.get(f"http://127.0.0.1:{port}/json/version")
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        return data


async def fetch_targets(port: int, *, deadline_seconds: float = 5.0) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(trust_env=False, timeout=deadline_seconds) as client:
        resp = await client.get(f"http://127.0.0.1:{port}/json/list")
        resp.raise_for_status()
        raw: list[dict[str, Any]] = resp.json()
        return [t for t in raw if isinstance(t, dict)]


async def cdp_call(
    ws_url: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    deadline_seconds: float = 5.0,
) -> dict[str, Any]:
    """Execute one single-shot JSON-RPC command against local loopback Chrome CDP."""
    async with websockets.connect(ws_url, proxy=None, max_size=64 * 1024 * 1024) as ws:
        req = {"id": 1, "method": method, "params": params or {}}
        await ws.send(json.dumps(req))
        deadline = time.monotonic() + deadline_seconds
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"CDP call {method} timed out")
            raw = await asyncio.wait_for(ws.recv(), timeout=rem)
            msg = json.loads(raw)
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                res: dict[str, Any] = msg.get("result") or {}
                return res


async def cdp_browser_get_version(
    port: int,
    ws_path: str,
    *,
    deadline_seconds: float = 5.0,
) -> dict[str, Any]:
    return await cdp_call(
        f"ws://127.0.0.1:{port}{ws_path}",
        "Browser.getVersion",
        deadline_seconds=deadline_seconds,
    )


async def cdp_browser_close(
    port: int,
    ws_path: str,
    *,
    deadline_seconds: float = 5.0,
) -> None:
    await cdp_call(
        f"ws://127.0.0.1:{port}{ws_path}",
        "Browser.close",
        deadline_seconds=deadline_seconds,
    )


def _parse_png_dimensions(png_bytes: bytes) -> tuple[int, int] | None:
    """Extract actual (width, height) in pixels from a PNG IHDR chunk."""
    if len(png_bytes) < 24 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n" or png_bytes[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", png_bytes[16:24])
    return int(w), int(h)


async def cdp_capture_target_screenshot(
    port: int,
    target_id: str,
    *,
    full_page: bool = False,
    max_height_px: int = 16384,
    deadline_seconds: float = 10.0,
) -> tuple[bytes, int | None, int | None, bool]:
    """Capture target screenshot via independent local CDP session without bringing target to front."""
    page_ws_url = f"ws://127.0.0.1:{port}/devtools/page/{target_id}"
    truncated = False
    async with websockets.connect(page_ws_url, proxy=None, max_size=64 * 1024 * 1024) as ws:
        req_id = 0

        async def _send(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            nonlocal req_id
            req_id += 1
            cur_id = req_id
            await ws.send(json.dumps({"id": cur_id, "method": method, "params": params or {}}))
            end = time.monotonic() + deadline_seconds
            while True:
                rem = end - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"CDP {method} timed out")
                raw = await asyncio.wait_for(ws.recv(), timeout=rem)
                msg = json.loads(raw)
                if msg.get("id") == cur_id:
                    if "error" in msg:
                        raise RuntimeError(f"CDP {method} error: {msg['error']}")
                    res: dict[str, Any] = msg.get("result") or {}
                    return res

        metrics = await _send("Page.getLayoutMetrics")
        content_size = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
        width = int(content_size.get("width", 1280)) or 1280
        height = int(content_size.get("height", 800)) or 800

        params: dict[str, Any] = {"format": "png", "fromSurface": True}
        if full_page:
            clip_h = min(height, max_height_px)
            if height > max_height_px:
                truncated = True
            params["captureBeyondViewport"] = True
            params["clip"] = {
                "x": 0,
                "y": 0,
                "width": width,
                "height": clip_h,
                "scale": 1,
            }
            height = clip_h

        shot = await _send("Page.captureScreenshot", params)
        png_bytes = base64.b64decode(shot["data"])
        dims = _parse_png_dimensions(png_bytes)
        if dims is not None:
            width, height = dims
        return png_bytes, width, height, truncated


def _read_devtools_active_port(user_data_dir: Path) -> tuple[int, str] | None:
    port_file = user_data_dir / "DevToolsActivePort"
    if not port_file.exists():
        return None
    try:
        lines = [line.strip() for line in port_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return None
    if len(lines) < 2:
        return None
    try:
        port = int(lines[0])
    except ValueError:
        return None
    ws_path = lines[1]
    if port <= 0 or not ws_path.startswith("/devtools/browser/"):
        return None
    return port, ws_path


MAX_INSTANCE_LOG_BYTES = 50 * 1024 * 1024  # 50 MiB per instance log
INSTANCE_LOG_BACKUPS = 3


class RotatingBinaryLogWriter:
    """Size-bounded binary log writer rotating active Chrome logs at max_bytes."""

    def __init__(
        self,
        log_path: Path,
        *,
        max_bytes: int = MAX_INSTANCE_LOG_BYTES,
        backup_count: int = INSTANCE_LOG_BACKUPS,
    ) -> None:
        self._path = log_path
        self._max_bytes = max(1024, max_bytes)
        self._backup_count = max(1, backup_count)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self._path, "ab")
        self._size = int(self._path.stat().st_size) if self._path.exists() else 0

    def _rotate(self) -> None:
        self._fh.close()
        for idx in range(self._backup_count - 1, 0, -1):
            src = self._path.with_name(f"{self._path.name}.{idx}")
            dst = self._path.with_name(f"{self._path.name}.{idx + 1}")
            if src.exists():
                os.replace(src, dst)
        first_bak = self._path.with_name(f"{self._path.name}.1")
        if self._path.exists():
            os.replace(self._path, first_bak)
        self._fh = open(self._path, "wb")
        self._size = 0

    def write(self, data: bytes) -> None:
        if not data:
            return
        if self._size + len(data) > self._max_bytes and self._size > 0:
            self._rotate()
        self._fh.write(data)
        self._fh.flush()
        self._size += len(data)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._fh.close()


def _pump_pipe_to_rotating_log(
    pipe: Any,
    log_path: Path,
    *,
    max_bytes: int = MAX_INSTANCE_LOG_BYTES,
    backup_count: int = INSTANCE_LOG_BACKUPS,
) -> None:
    writer = RotatingBinaryLogWriter(log_path, max_bytes=max_bytes, backup_count=backup_count)
    try:
        while True:
            chunk = pipe.read(65536)
            if not chunk:
                break
            writer.write(chunk)
    except Exception:
        pass
    finally:
        with contextlib.suppress(Exception):
            pipe.close()
        writer.close()


def _prepare_and_spawn_chrome(
    *,
    chrome_path: Path,
    user_data_dir: Path,
    downloads_dir: Path,
    log_path: Path,
    extra_args: list[str] | None,
    max_log_bytes: int = MAX_INSTANCE_LOG_BYTES,
    instance_id: str | None = None,
    on_spawned: Callable[[int, Win32JobObject], None] | None = None,
) -> tuple[subprocess.Popen[bytes], Win32JobObject]:
    user_data_dir.mkdir(parents=True, exist_ok=True)
    downloads_dir.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    stale_port_file = user_data_dir / "DevToolsActivePort"
    if stale_port_file.exists():
        with contextlib.suppress(OSError):
            stale_port_file.unlink()

    prefs_dir = user_data_dir / "Default"
    prefs_dir.mkdir(parents=True, exist_ok=True)
    prefs_file = prefs_dir / "Preferences"
    if not prefs_file.exists():
        prefs_file.write_text(
            json.dumps({"download": {"default_directory": str(downloads_dir), "prompt_for_download": False}}),
            encoding="utf-8",
        )

    cmd = [
        str(chrome_path),
        f"--user-data-dir={user_data_dir}",
        "--remote-debugging-port=0",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-default-apps",
        "--disable-sync",
        "--metrics-recording-only",
        *(extra_args or []),
        "about:blank",
    ]
    creation_flags = (
        (subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED)
        if sys.platform == "win32"
        else 0
    )
    inheritable_job = bool(instance_id)
    job_name = f"Local\\rbp-job-{instance_id}" if instance_id else None
    job = Win32JobObject(name=job_name, inheritable=inheritable_job)
    proc_env: dict[str, str] | None = None
    if instance_id:
        proc_env = {**os.environ, "RBP_INSTANCE_ID": instance_id}
    startupinfo: Any = None
    if sys.platform == "win32":
        startupinfo = subprocess.STARTUPINFO()
        handle_list = [job.handle] if (inheritable_job and job.handle) else []
        # With close_fds=True, CPython inherits ONLY handle_list + redirected stdio pipes.
        startupinfo.lpAttributeList = {"handle_list": handle_list}
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=proc_env,
            close_fds=True,
            startupinfo=startupinfo,
            creationflags=creation_flags,
        )
    except Exception:
        job.close()
        raise
    spawned_ctime: float | None = None
    with contextlib.suppress(psutil.Error, OSError):
        spawned_ctime = psutil.Process(proc.pid).create_time()
    handed_off_job = False
    try:
        if on_spawned is not None:
            on_spawned(proc.pid, job)
            handed_off_job = True
        assigned = job.assign_pid(proc.pid)
        if sys.platform == "win32" and not assigned:
            raise ChromeLaunchError(
                ErrorCode.INTERNAL,
                f"Failed assigning Chrome PID {proc.pid} to Win32 Job Object",
            )
        if sys.platform == "win32" and not resume_process_threads(proc.pid):
            raise ChromeLaunchError(
                ErrorCode.INTERNAL,
                f"Failed resuming suspended Chrome PID {proc.pid}",
            )
    except BaseException as exc:
        snapshot = capture_process_tree(proc.pid)
        if proc.pid not in snapshot or snapshot[proc.pid] is None:
            snapshot[proc.pid] = spawned_ctime
        job.terminate()
        if spawned_ctime is not None:
            kill_process_tree(proc.pid, expected_create_time=spawned_ctime)
        else:
            with contextlib.suppress(psutil.Error, OSError):
                proc.kill()
        with contextlib.suppress(psutil.Error, OSError):
            proc.kill()
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            proc.wait(timeout=1.0)
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()
        surviving_list = find_alive_pid_map(snapshot, pid_exists_fn=psutil.pid_exists)
        if not surviving_list and psutil.pid_exists(proc.pid):
            surviving_list = [proc.pid]
        surviving_map: dict[int, float | None] = {
            spid: snapshot.get(spid) for spid in surviving_list
        }
        if not handed_off_job:
            job.close()
        if isinstance(exc, ChromeLaunchError):
            exc.alive_pids = surviving_map
            raise
        if surviving_map:
            raise ChromeLaunchError(
                ErrorCode.INTERNAL,
                f"Chrome startup cleanup incomplete (alive_pids={surviving_list}): {exc}",
                alive_pids=surviving_map,
            ) from exc
        raise
    if proc.stdout is not None:
        t = threading.Thread(
            target=_pump_pipe_to_rotating_log,
            args=(proc.stdout, log_path),
            kwargs={"max_bytes": max_log_bytes},
            daemon=True,
            name=f"chrome-log-{proc.pid}",
        )
        t.start()
    return proc, job


async def launch_cft_browser(
    *,
    chrome_path: Path,
    user_data_dir: Path,
    downloads_dir: Path,
    log_path: Path,
    start_timeout_seconds: float = 20.0,
    extra_args: list[str] | None = None,
    instance_id: str | None = None,
    on_spawned: Callable[[int, Win32JobObject], None] | None = None,
) -> LaunchedChrome:
    """Launch visible Chrome for Testing in a Job Object and verify loopback DevToolsActivePort."""
    spawn_kwargs: dict[str, Any] = {
        "chrome_path": chrome_path,
        "user_data_dir": user_data_dir,
        "downloads_dir": downloads_dir,
        "log_path": log_path,
        "extra_args": extra_args,
    }
    spawn_params = inspect.signature(_prepare_and_spawn_chrome).parameters
    if instance_id is not None and "instance_id" in spawn_params:
        spawn_kwargs["instance_id"] = instance_id
    passed_on_spawned = False
    if on_spawned is not None and "on_spawned" in spawn_params:
        spawn_kwargs["on_spawned"] = on_spawned
        passed_on_spawned = True
    proc, job = _prepare_and_spawn_chrome(**spawn_kwargs)
    if on_spawned is not None and not passed_on_spawned:
        on_spawned(proc.pid, job)
    try:

        deadline = time.monotonic() + start_timeout_seconds
        discovered: tuple[int, str] | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise ChromeLaunchError(
                    ErrorCode.CHROME_START_TIMEOUT,
                    f"Chrome exited early during startup with code {proc.returncode}",
                )
            discovered = _read_devtools_active_port(user_data_dir)
            if discovered is not None:
                break
            await asyncio.sleep(0.15)

        if discovered is None:
            raise ChromeLaunchError(
                ErrorCode.CHROME_START_TIMEOUT,
                f"Timed out waiting {start_timeout_seconds}s for DevToolsActivePort",
            )

        cdp_port, ws_path = discovered
        # Verify loopback-only listening socket
        if not check_port_loopback_only(proc.pid, cdp_port):
            raise ChromeLaunchError(
                ErrorCode.CDP_UNHEALTHY,
                f"Chrome CDP port {cdp_port} not bound strictly to loopback",
            )

        # Verify /json/version matches DevToolsActivePort
        version_info = await fetch_json_version(cdp_port, deadline_seconds=5.0)
        expected_ws = f"ws://127.0.0.1:{cdp_port}{ws_path}"
        got_ws = version_info.get("webSocketDebuggerUrl")
        if got_ws != expected_ws:
            raise ChromeLaunchError(
                ErrorCode.CDP_UNHEALTHY,
                f"/json/version mismatch: got {got_ws!r}, expected {expected_ws!r}",
            )

        ps_proc = psutil.Process(proc.pid)
        return LaunchedChrome(
            pid=proc.pid,
            create_time=ps_proc.create_time(),
            exe_path=str(chrome_path),
            cdp_port=cdp_port,
            browser_ws_path=ws_path,
            job=job,
        )
    except BaseException:
        tree = capture_process_tree(proc.pid)
        job.terminate()
        surviving = kill_process_tree(proc.pid) or []
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.wait(timeout=0.5)
        for spid in surviving:
            tree.setdefault(spid, None)
        job.tracked_pids.update(tree)
        if on_spawned is None:
            job.close()
        raise
