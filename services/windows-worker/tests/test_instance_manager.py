"""Unit and real Chrome for Testing integration tests for Group 7 (Windows Worker InstanceManager)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psutil
import pytest
from rbp_protocol import ErrorCode, InstanceEventPayload, InstanceState, ProfileMode
from rbp_worker.chrome import (
    ChromeLaunchError,
    LaunchedChrome,
    RotatingBinaryLogWriter,
    cdp_browser_get_version,
    is_port_closed,
    launch_cft_browser,
)
from rbp_worker.config import RuntimeConfigWatcher, WorkerSettings
from rbp_worker.instance_manager import InstanceError, InstanceManager
from rbp_worker.local_api import create_local_diagnostic_app
from rbp_worker.logging_setup import cleanup_old_logs, configure_worker_logging
from rbp_worker.paths import UnsafePathError, resolve_safe_subdir
from rbp_worker.store import InstanceRow, WorkerStore
from rbp_worker.win32_utils import (
    SingleInstanceError,
    SingleInstanceLock,
    Win32JobObject,
    kill_process_tree,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_CFT_EXE = (
    REPO_ROOT
    / "poc"
    / ".cft"
    / "chrome-win64-157.0.8103.78"
    / "chrome-win64"
    / "chrome.exe"
)


def _uid() -> str:
    return str(uuid.uuid4())


def _healthy_resources() -> tuple[float, int]:
    return 10.0, 8192


def test_config_hot_reload_single_instance_lock_and_log_rotation(tmp_path: Path) -> None:
    """Tests 7.1, 7.2, 7.3, and 7.13."""
    yaml_path = tmp_path / "runtime.yaml"
    yaml_path.write_text(
        "max_instances: 3\ncpu_soft_limit_percent: 75.0\nmin_free_memory_mb: 1024\nlog_level: DEBUG\n",
        encoding="utf-8",
    )
    settings = WorkerSettings(data_dir=tmp_path, runtime_yaml_path=yaml_path)
    watcher = RuntimeConfigWatcher(settings, yaml_path)
    updated = watcher.reload_now()
    assert updated.max_instances == 3
    assert settings.max_instances == 3
    assert settings.cpu_soft_limit_percent == 75.0
    assert settings.min_free_memory_mb == 1024

    # 7.2 Single instance mutex + file lock prevents second Worker
    lock1 = SingleInstanceLock(f"TestLock-{_uid()}", tmp_path / "worker.lock")
    lock2 = SingleInstanceLock(lock1._lock_name, tmp_path / "worker.lock")
    lock1.acquire()
    try:
        with pytest.raises(SingleInstanceError):
            lock2.acquire()
    finally:
        lock1.release()

    # 7.3 SQLite schema & persistence
    store = WorkerStore(settings.db_path)
    assert store.get_metadata("schema_version") == "2"
    store.set_fenced_epoch("inst-1", 4)
    assert store.get_fenced_epoch("inst-1") == 4
    store.close()

    # 7.13 Log rotation + 14-day retention cleanup
    logger, handler = configure_worker_logging(settings.logs_dir, max_bytes=200, backup_count=3)
    for i in range(25):
        logger.info(f"worker log line {i} padding={'x' * 25}")
    handler.close()
    rotated = list(settings.logs_dir.glob("worker.log*"))
    assert len(rotated) >= 2

    old_log = settings.logs_dir / "chrome-old.log"
    old_log.write_text("old diagnostic", encoding="utf-8")
    old_ts = (datetime.now(UTC) - timedelta(days=15)).timestamp()
    os.utime(old_log, (old_ts, old_ts))
    removed = cleanup_old_logs(settings.logs_dir, retention_days=14)
    assert removed >= 1
    assert not old_log.exists()


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "../escape",
        "..\\escape",
        "C:\\Windows\\System32",
        "\\\\server\\share\\file",
        "CON",
        "NUL",
        "COM1",
        "not a uuid",
        "00000000-0000-0000-0000-00000000000G",  # non-hex G
        "a/b",
        "sub:stream",
    ],
)
def test_path_safety_rejects_traversal_devices_and_junctions(tmp_path: Path, bad_id: str) -> None:
    """7.4 Parameterized path validation + real Windows NTFS junction check."""
    root = tmp_path / "profiles"
    root.mkdir()
    with pytest.raises(UnsafePathError):
        resolve_safe_subdir(root, bad_id)

    valid_id = _uid()
    resolved = resolve_safe_subdir(root, valid_id)
    assert resolved == (root / valid_id).resolve()

    if sys.platform == "win32":
        from rbp_worker.win32_utils import dpapi_protect, dpapi_unprotect

        plain = b'{"node_credential":"rbpn_win32_dpapi_test"}'
        encrypted = dpapi_protect(plain)
        assert b"rbpn_" not in encrypted
        assert dpapi_unprotect(encrypted) == plain

        outside = tmp_path / "outside"
        outside.mkdir()
        junc_id = _uid()
        junc_path = root / junc_id
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junc_path), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and junc_path.exists():
            try:
                with pytest.raises(UnsafePathError):
                    resolve_safe_subdir(root, junc_id)
            finally:
                subprocess.run(["cmd", "/c", "rmdir", str(junc_path)], check=False)


@pytest.mark.asyncio
async def test_atomic_capacity_soft_limits_session0_and_state_machine(tmp_path: Path) -> None:
    """Tests 7.2 (Session 0), 7.5 (10 concurrent creates + low memory), 7.7 (state machine + gen++), 7.12."""
    settings = WorkerSettings(
        data_dir=tmp_path,
        max_instances=4,
        min_free_memory_mb=2048,
        cpu_soft_limit_percent=85.0,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    def _unused_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    async def fake_launcher(**_kwargs: Any) -> LaunchedChrome:
        await asyncio.sleep(0.05)
        return LaunchedChrome(
            pid=999999,
            create_time=1000.0,
            exe_path=str(settings.chrome_path),
            cdp_port=_unused_port(),
            browser_ws_path="/devtools/browser/fake",
            job=Win32JobObject(),
        )

    async def fake_close(*_args: Any, **_kwargs: Any) -> None:
        return None

    # 7.2 Non-interactive Session 0 refuses launch
    s0_mgr = InstanceManager(
        settings,
        store,
        resource_sampler=_healthy_resources,
        session_detector=lambda: (0, "SYSTEM", False),
        launcher=fake_launcher,
        cdp_close_fn=fake_close,
    )
    with pytest.raises(InstanceError) as exc_s0:
        await s0_mgr.create_instance(
            instance_id=_uid(),
            profile_id=_uid(),
            profile_mode=ProfileMode.EPHEMERAL,
        )
    assert exc_s0.value.code == ErrorCode.FORBIDDEN
    assert exc_s0.value.details["reason"] == "non_interactive_session"

    # 7.5 Resource soft threshold: low memory
    low_mem_mgr = InstanceManager(
        settings,
        store,
        resource_sampler=lambda: (20.0, 1024),
        session_detector=lambda: (1, "devman", True),
        launcher=fake_launcher,
        cdp_close_fn=fake_close,
    )
    with pytest.raises(InstanceError) as exc_mem:
        await low_mem_mgr.create_instance(
            instance_id=_uid(),
            profile_id=_uid(),
            profile_mode=ProfileMode.EPHEMERAL,
        )
    assert exc_mem.value.code == ErrorCode.RESOURCE_EXHAUSTED
    assert exc_mem.value.details["reason"] == "low_memory"

    # 7.5 10 concurrent creates on max_instances=4 -> <=4 created, rest NODE_CAPACITY_REACHED
    mgr = InstanceManager(
        settings,
        store,
        resource_sampler=_healthy_resources,
        session_detector=lambda: (1, "devman", True),
        launcher=fake_launcher,
        cdp_close_fn=fake_close,
    )
    req_ids = [(_uid(), _uid()) for _ in range(10)]
    results = await asyncio.gather(
        *[
            mgr.create_instance(
                instance_id=iid, profile_id=pid, profile_mode=ProfileMode.EPHEMERAL
            )
            for iid, pid in req_ids
        ],
        return_exceptions=True,
    )
    ok_rows = [r for r in results if isinstance(r, InstanceRow)]
    errs = [r for r in results if isinstance(r, InstanceError)]
    assert len(ok_rows) == 4
    assert len(errs) == 6
    assert all(e.code == ErrorCode.NODE_CAPACITY_REACHED for e in errs)
    assert mgr.occupied_count() == 4

    # 7.12 Local diagnostic API requires Bearer token
    local_app = create_local_diagnostic_app(settings, store, mgr)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_app), base_url="http://127.0.0.1"
    ) as lc:
        assert (await lc.get("/instances")).status_code == 401
        assert (await lc.get("/instances", headers={"Authorization": "Bearer wrong"})).status_code == 401
        r_ok = await lc.get(
            "/runtime", headers={"Authorization": f"Bearer {settings.local_api_token}"}
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["occupied_instances"] == 4

    # 7.7 State transitions & generation increment on persistent profile restart
    first = ok_rows[0]
    info = await mgr.get_browser_info(first.instance_id)
    assert info["state"] == "READY"
    assert info["generation"] == 1
    assert mgr.transition_instance(first.instance_id, InstanceState.BUSY).state == "BUSY"
    assert mgr.transition_instance(first.instance_id, InstanceState.READY).state == "READY"
    await mgr.stop_instance(first.instance_id, reason="test_stop")
    with pytest.raises(InstanceError) as exc_trans:
        mgr.transition_instance(first.instance_id, InstanceState.BUSY)
    assert exc_trans.value.code == ErrorCode.INVALID_STATE_TRANSITION

    # Recreate same instance_id -> generation increments to 2
    restarted = await mgr.create_instance(
        instance_id=first.instance_id,
        profile_id=first.profile_id,
        profile_mode=ProfileMode.PERSISTENT,
    )
    assert restarted.generation == 2

    # Clean up fake instances
    for row in store.list_instances(active_only=True):
        await mgr.stop_instance(row.instance_id, reason="cleanup")
    store.close()


def _spawn_unrelated_sleep() -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])


@pytest.mark.asyncio
async def test_health_monitor_and_pid_reuse_recovery_mocked(tmp_path: Path) -> None:
    """Tests 7.9 (UNHEALTHY on 2 CDP timeouts & recovery) and 7.11 (PID reuse never touched)."""
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=REAL_CFT_EXE,
        health_probe_timeout_seconds=0.5,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    # Spawn a harmless unrelated Python sleep child process to simulate a reused PID
    unrelated = _spawn_unrelated_sleep()
    try:
        events: list[InstanceEventPayload] = []

        async def _sink(ev: InstanceEventPayload) -> None:
            events.append(ev)

        cdp_should_fail = [True]

        async def fake_cdp_ver(_port: int, _ws: str, **_kw: Any) -> dict[str, Any]:
            if cdp_should_fail[0]:
                raise TimeoutError("CDP hung")
            return {"product": "Chrome/157"}

        fake_proc_pid = unrelated.pid

        async def fake_launcher(**_kw: Any) -> LaunchedChrome:
            p = psutil.Process(fake_proc_pid)
            return LaunchedChrome(
                pid=fake_proc_pid,
                create_time=p.create_time(),
                exe_path=str(REAL_CFT_EXE),
                cdp_port=39999,
                browser_ws_path="/devtools/browser/fake",
                job=Win32JobObject(),
            )

        mgr = InstanceManager(
            settings,
            store,
            resource_sampler=_healthy_resources,
            session_detector=lambda: (1, "devman", True),
            launcher=fake_launcher,
            cdp_version_fn=fake_cdp_ver,
            event_sink=_sink,
        )
        iid = _uid()
        pid = _uid()
        await mgr.create_instance(instance_id=iid, profile_id=pid, profile_mode=ProfileMode.PERSISTENT)

        # Probe 1 fails -> still READY (needs 2 consecutive failures)
        await mgr.probe_health_once()
        assert store.get_instance(iid).state == "READY"  # type: ignore[union-attr]

        # Probe 2 fails -> UNHEALTHY + INSTANCE_EVENT
        await mgr.probe_health_once()
        assert store.get_instance(iid).state == "UNHEALTHY"  # type: ignore[union-attr]
        assert any(e.state == InstanceState.UNHEALTHY for e in events)

        # CDP recovers -> READY + INSTANCE_EVENT
        cdp_should_fail[0] = False
        await mgr.probe_health_once()
        assert store.get_instance(iid).state == "READY"  # type: ignore[union-attr]
        assert any(e.state == InstanceState.READY and e.reason == "cdp_recovered" for e in events)

        # 7.11 Simulate PID reuse after Worker restart: mismatch create_time/exe must NOT kill unrelated PID
        mgr2 = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        recovered = await mgr2.recover_on_startup()
        assert recovered == []
        assert unrelated.poll() is None  # Unrelated reused PID was NOT touched or killed!
        row_after = store.get_instance(iid)
        assert row_after is not None and row_after.state == "STOPPED"
        assert row_after.last_error == "recovery_verification_failed"
    finally:
        unrelated.kill()
        unrelated.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_real_cft_four_instances_crash_and_worker_recovery(tmp_path: Path) -> None:
    """Tests 7.6 (4 real CfT + start timeout), 7.8 (clean stop + ephemeral delete), 7.10, 7.11."""
    if not REAL_CFT_EXE.exists():
        pytest.skip(f"CfT binary not present at {REAL_CFT_EXE}")

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=REAL_CFT_EXE,
        max_instances=4,
        start_timeout_seconds=20.0,
        stop_grace_seconds=5.0,
        min_free_memory_mb=256,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    events: list[InstanceEventPayload] = []

    async def _sink(ev: InstanceEventPayload) -> None:
        events.append(ev)

    mgr = InstanceManager(
        settings,
        store,
        resource_sampler=_healthy_resources,
        session_detector=lambda: (1, "devman", True),
        event_sink=_sink,
    )

    try:
        # 7.6 Start 4 real CfT instances and confirm distinct loopback ports & /json/version
        ids = [(_uid(), _uid()) for _ in range(4)]
        rows: list[InstanceRow] = []
        for idx, (iid, pid) in enumerate(ids):
            mode = ProfileMode.EPHEMERAL if idx < 2 else ProfileMode.PERSISTENT
            r = await mgr.create_instance(instance_id=iid, profile_id=pid, profile_mode=mode)
            rows.append(r)
            assert r.cdp_port is not None and r.browser_ws_path is not None
            ver = await cdp_browser_get_version(r.cdp_port, r.browser_ws_path, deadline_seconds=5.0)
            assert "product" in ver

        ports = {r.cdp_port for r in rows}
        assert len(ports) == 4  # All 4 instances got unique ports

        # 7.8 Stop ephemeral instance #0 -> process dead, port closed, user-data-dir deleted
        r0 = rows[0]
        await mgr.stop_instance(r0.instance_id, reason="clean_stop")
        assert r0.pid is not None and not psutil.pid_exists(r0.pid)
        assert r0.cdp_port is not None and is_port_closed(r0.cdp_port)
        assert not (await asyncio.to_thread(os.path.exists, r0.user_data_dir))
        assert not (await asyncio.to_thread(os.path.exists, r0.downloads_dir))

        # 7.10 Kill BUSY instance #1 -> FAILED (with log) -> STOPPED, no auto-restart
        r1 = rows[1]
        mgr.transition_instance(r1.instance_id, InstanceState.BUSY)
        assert r1.pid is not None
        kill_process_tree(r1.pid)
        await mgr.probe_health_once()
        r1_after = store.get_instance(r1.instance_id)
        assert r1_after is not None and r1_after.state == "STOPPED"
        assert any(e.instance_id == r1.instance_id and e.state == InstanceState.FAILED for e in events)

        # 7.11 Worker crash recovery on surviving persistent instances #2 & #3
        await mgr.stop_health_monitor()
        surviving_pids = {rows[2].pid, rows[3].pid}
        store.close()
        store = WorkerStore(settings.db_path)
        mgr_restarted = InstanceManager(
            settings,
            store,
            resource_sampler=_healthy_resources,
            session_detector=lambda: (1, "devman", True),
        )
        recovered = await mgr_restarted.recover_on_startup()
        recovered_ids = {r.instance_id for r in recovered}
        assert rows[2].instance_id in recovered_ids
        assert rows[3].instance_id in recovered_ids
        assert {r.pid for r in recovered} == surviving_pids  # Re-attached same PIDs, no new Chrome spawned!

        # Cleanly stop remaining recovered instances (persistent dir preserved)
        for r in recovered:
            await mgr_restarted.stop_instance(r.instance_id, reason="test_done")
            assert await asyncio.to_thread(os.path.exists, r.user_data_dir)

        # 7.6 Launch timeout test (unreachable 0.1s timeout with fake slow executable) -> CHROME_START_TIMEOUT
        fake_slow_dir = settings.data_dir / "slow_cft"
        fake_slow_dir.mkdir(exist_ok=True)
        with pytest.raises(ChromeLaunchError) as exc_to:
            await launch_cft_browser(
                chrome_path=Path(sys.executable),
                user_data_dir=settings.profiles_dir / _uid(),
                downloads_dir=settings.downloads_dir / _uid(),
                log_path=settings.logs_dir / "slow.log",
                start_timeout_seconds=0.4,
                extra_args=["-c", "import time; time.sleep(5)"],
            )
        assert exc_to.value.code == ErrorCode.CHROME_START_TIMEOUT
    finally:
        for row in store.list_instances(active_only=True):
            if row.pid is not None:
                kill_process_tree(row.pid)
        store.close()


@pytest.mark.asyncio
async def test_stop_instance_alive_pid_keeps_stopping_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stop_instance must verify PID termination; surviving PID leaves STOPPING and preserves dir."""
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        unused_port = int(s.getsockname()[1])
    proc = await asyncio.to_thread(
        subprocess.Popen,
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    iid = _uid()
    pid = _uid()
    udir = settings.profiles_dir / pid
    udir.mkdir(parents=True, exist_ok=True)
    (udir / "sentinel.txt").write_text("keep", encoding="utf-8")

    try:
        async def _fake_launch(**_kw: Any) -> LaunchedChrome:
            p = psutil.Process(proc.pid)
            return LaunchedChrome(
                pid=proc.pid,
                create_time=p.create_time(),
                exe_path=p.exe(),
                cdp_port=unused_port,
                browser_ws_path="/devtools/browser/test",
                job=Win32JobObject(),
            )

        mgr = InstanceManager(
            settings,
            store,
            resource_sampler=_healthy_resources,
            session_detector=lambda: (1, "devman", True),
            launcher=_fake_launch,
        )
        await mgr.create_instance(instance_id=iid, profile_id=pid, profile_mode=ProfileMode.EPHEMERAL)

        # Simulate process refusing to die during kill_process_tree
        monkeypatch.setattr("rbp_worker.instance_manager.kill_process_tree", lambda _pid: None)
        with pytest.raises(InstanceError, match="failed stop verification"):
            await mgr.stop_instance(iid, reason="test_fail")

        mid = store.get_instance(iid)
        assert mid is not None and mid.state == "STOPPING"
        assert (udir / "sentinel.txt").exists()

        # Restore kill behavior and retry stop -> completes cleanly and removes ephemeral dir
        monkeypatch.undo()
        await mgr.stop_instance(iid, reason="retry_stop")
        done = store.get_instance(iid)
        assert done is not None and done.state == "STOPPED"
        assert not udir.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
        store.close()


def test_rotating_binary_log_writer_rotates_on_max_bytes(tmp_path: Path) -> None:
    """Active Chrome stdout/stderr writer rotates cleanly without unbounded growth."""
    log_path = tmp_path / "chrome.log"
    writer = RotatingBinaryLogWriter(log_path, max_bytes=1024, backup_count=2)
    try:
        writer.write(b"A" * 700)
        writer.write(b"B" * 700)
        writer.write(b"C" * 700)
    finally:
        writer.close()

    assert log_path.exists() and log_path.stat().st_size == 700
    assert (tmp_path / "chrome.log.1").exists() and (tmp_path / "chrome.log.1").stat().st_size == 700
    assert (tmp_path / "chrome.log.2").exists() and (tmp_path / "chrome.log.2").stat().st_size == 700


@pytest.mark.asyncio
async def test_delete_dir_strict_raises_when_profile_dir_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round2 P2-3: Worker must NOT report success if delete_profile_dir cannot remove directory."""
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    pid = _uid()
    p_dir = settings.profiles_dir / pid
    p_dir.mkdir(parents=True, exist_ok=True)
    (p_dir / "Cookies").write_text("locked-state", encoding="utf-8")

    def _fail_rmtree(*_a: Any, **_kw: Any) -> None:
        raise PermissionError("file locked by antivirus")

    monkeypatch.setattr("rbp_worker.instance_manager.shutil.rmtree", _fail_rmtree)
    mgr = InstanceManager(
        settings,
        store,
        resource_sampler=_healthy_resources,
        session_detector=lambda: (1, "devman", True),
    )
    try:
        with pytest.raises(InstanceError, match="Failed deleting profile directory"):
            await mgr.stop_instance(pid, reason="profile_deleted", delete_profile_dir=True)
        assert p_dir.exists()
    finally:
        store.close()


@pytest.mark.asyncio
async def test_persistent_reuse_screenshot_accepts_new_lease_epoch_and_rejects_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round2 P1-5: Persistent reuse advances lease_epoch so legitimate lease 2 screenshots pass."""
    from rbp_protocol import MessageType, ScreenshotPayload, build_envelope
    from rbp_worker.control_client import ControlClient, StoredNodeCredential
    from rbp_worker.tunnel_manager import TunnelManager

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    iid = _uid()
    pid = _uid()
    store.upsert_instance(
        InstanceRow(
            instance_id=iid,
            profile_id=pid,
            profile_mode=ProfileMode.PERSISTENT.value,
            state=InstanceState.READY.value,
            generation=1,
            fenced_epoch=0,
            lease_epoch=1,
            pid=12345,
            process_create_time=100.0,
            exe_path="chrome.exe",
            user_data_dir=str(settings.profiles_dir / pid),
            downloads_dir=str(settings.downloads_dir / iid),
            cdp_port=9222,
            browser_ws_path="/devtools/browser/test",
            log_path=str(settings.logs_dir / "inst.log"),
            last_error=None,
            last_exit_code=None,
            created_at=datetime.now(UTC).isoformat(),
            updated_at=datetime.now(UTC).isoformat(),
            stopped_at=None,
        )
    )
    store.set_fenced_epoch(iid, 1)

    mgr = InstanceManager(
        settings,
        store,
        resource_sampler=_healthy_resources,
        session_detector=lambda: (1, "devman", True),
    )
    tunnels = TunnelManager(
        tunnel_ws_url=settings.tunnel_ws_url, store=store, instance_manager=mgr
    )
    client = ControlClient(
        settings=settings,
        store=store,
        instance_manager=mgr,
        tunnel_manager=tunnels,
        credential=StoredNodeCredential(
            node_id="node-w-1",
            node_credential="rbpn_node-w-1_secret",
            issued_at=datetime.now(UTC),
            expires_at=datetime.now(UTC) + timedelta(days=30),
        ),
    )

    async def _fake_cdp_shot(*_a: Any, **_kw: Any) -> tuple[bytes, int, int, bool]:
        return b"\x89PNG\r\n\x1a\nok", 800, 600, False

    class _FakeResp:
        status_code = 200
        text = "ok"

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"state": "COMPLETED"}

    class _FakeHttpx:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeHttpx:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def put(self, *_a: Any, **_kw: Any) -> _FakeResp:
            return _FakeResp()

    monkeypatch.setattr("rbp_worker.control_client.cdp_capture_target_screenshot", _fake_cdp_shot)
    monkeypatch.setattr("rbp_worker.control_client.httpx.AsyncClient", _FakeHttpx)

    try:
        # Epoch 1 is fenced -> rejected STALE_EPOCH
        res_stale = await client._execute_command(
            build_envelope(
                MessageType.SCREENSHOT,
                node_id="node-w-1",
                connection_epoch=1,
                deadline_at=datetime.now(UTC) + timedelta(seconds=15),
                payload=ScreenshotPayload(
                    capture_id="cap-1",
                    instance_id=iid,
                    target_id="page-1",
                    upload_token="tok-1",
                    upload_url="http://127.0.0.1:9/up",
                    lease_epoch=1,
                    instance_generation=1,
                ),
            ),
            ScreenshotPayload(
                capture_id="cap-1",
                instance_id=iid,
                target_id="page-1",
                upload_token="tok-1",
                upload_url="http://127.0.0.1:9/up",
                lease_epoch=1,
                instance_generation=1,
            ),
        )
        assert res_stale.ok is False and res_stale.error_code == ErrorCode.STALE_EPOCH

        # Reused lease epoch 2 -> accepted and advances store.lease_epoch to 2!
        pay_2 = ScreenshotPayload(
            capture_id="cap-2",
            instance_id=iid,
            target_id="page-1",
            upload_token="tok-2",
            upload_url="http://127.0.0.1:9/up",
            lease_epoch=2,
            instance_generation=1,
        )
        res_ok = await client._execute_command(
            build_envelope(
                MessageType.SCREENSHOT,
                node_id="node-w-1",
                connection_epoch=1,
                deadline_at=datetime.now(UTC) + timedelta(seconds=15),
                payload=pay_2,
            ),
            pay_2,
        )
        assert res_ok.ok is True
        updated = store.get_instance(iid)
        assert updated is not None and updated.lease_epoch == 2
    finally:
        store.close()


@pytest.mark.asyncio
async def test_stop_instance_rejects_stale_generation_even_when_stopped(tmp_path: Path) -> None:
    """R3-P1-5: stop_instance must reject stale generation with STALE_EPOCH even if STOPPED."""
    from rbp_protocol import MessageType, StopBrowserPayload, build_envelope
    from rbp_worker.control_client import ControlClient, StoredNodeCredential
    from rbp_worker.tunnel_manager import TunnelManager

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    iid = "inst-stale-stop-1"
    pid = "prof-stale-stop-1"
    (settings.profiles_dir / pid).mkdir(parents=True, exist_ok=True)
    store.upsert_instance(
        InstanceRow(
            instance_id=iid,
            profile_id=pid,
            profile_mode=ProfileMode.PERSISTENT.value,
            state=InstanceState.STOPPED.value,
            generation=2,
            fenced_epoch=0,
            lease_epoch=1,
            pid=None,
            process_create_time=None,
            exe_path="chrome.exe",
            user_data_dir=str(settings.profiles_dir / pid),
            downloads_dir=str(settings.downloads_dir / iid),
            cdp_port=9223,
            browser_ws_path="/devtools/browser/test",
            log_path=str(settings.logs_dir / "inst2.log"),
            last_error=None,
            last_exit_code=0,
            created_at=datetime.now(UTC).isoformat(),
            updated_at=datetime.now(UTC).isoformat(),
            stopped_at=datetime.now(UTC).isoformat(),
        )
    )
    mgr = InstanceManager(
        settings,
        store,
        resource_sampler=_healthy_resources,
        session_detector=lambda: (1, "devman", True),
    )
    tunnels = TunnelManager(
        tunnel_ws_url=settings.tunnel_ws_url, store=store, instance_manager=mgr
    )
    client = ControlClient(
        settings=settings,
        store=store,
        instance_manager=mgr,
        tunnel_manager=tunnels,
        credential=StoredNodeCredential(
            node_id="node-w-1",
            node_credential="rbpn_node-w-1_secret",
            issued_at=datetime.now(UTC),
            expires_at=datetime.now(UTC) + timedelta(days=30),
        ),
    )
    try:
        with pytest.raises(InstanceError) as exc_stop:
            await mgr.stop_instance(iid, generation=1, reason="stale_cleanup")
        assert exc_stop.value.code == ErrorCode.STALE_EPOCH

        pay = StopBrowserPayload(
            instance_id=iid, generation=1, reason="stale_cmd", delete_profile_dir=False
        )
        res = await client._execute_command(
            build_envelope(
                MessageType.STOP_BROWSER,
                node_id="node-w-1",
                connection_epoch=1,
                deadline_at=datetime.now(UTC) + timedelta(seconds=15),
                payload=pay,
            ),
            pay,
        )
        assert res.ok is False
        assert res.error_code == ErrorCode.STALE_EPOCH

        # generation=None still allows unconditional cleanup on STOPPED row
        ok_row = await mgr.stop_instance(iid, generation=None, reason="delete_profile")
        assert ok_row.state == InstanceState.STOPPED.value
    finally:
        store.close()


@pytest.mark.asyncio
async def test_stop_instance_serializes_with_inflight_start_and_prevents_ready_overwrite(
    tmp_path: Path,
) -> None:
    """R5-P1-1: stop_instance during STARTING must abort launch cleanly and block READY overwrite."""
    from rbp_worker.win32_utils import Win32JobObject

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    launch_entered = asyncio.Event()
    allow_return = asyncio.Event()
    swallow_cancel = False

    async def slow_launcher(**_kw: Any) -> LaunchedChrome:
        launch_entered.set()
        while True:
            try:
                await allow_return.wait()
                break
            except asyncio.CancelledError:
                if not swallow_cancel:
                    raise
        return LaunchedChrome(
            pid=999998,
            create_time=100.0,
            exe_path=str(settings.chrome_path),
            cdp_port=39123,
            browser_ws_path="/devtools/browser/slow",
            job=Win32JobObject(),
        )

    mgr = InstanceManager(
        settings,
        store,
        resource_sampler=_healthy_resources,
        session_detector=lambda: (1, "devman", True),
        launcher=slow_launcher,
    )
    try:
        # Case 1: Normal cancellation during STARTING
        iid1 = _uid()
        pid1 = _uid()
        create_t1 = asyncio.create_task(
            mgr.create_instance(
                instance_id=iid1, profile_id=pid1, profile_mode=ProfileMode.PERSISTENT
            )
        )
        await launch_entered.wait()
        row_mid = store.get_instance(iid1)
        assert row_mid is not None and row_mid.state == InstanceState.STARTING.value

        stop_row1 = await mgr.stop_instance(iid1, reason="reconcile_stop", delete_profile_dir=True)
        assert stop_row1 is not None and stop_row1.state == InstanceState.STOPPED.value
        assert store.get_profile_lock(pid1) is None

        with pytest.raises(InstanceError):
            await create_t1
        final_row1 = store.get_instance(iid1)
        assert final_row1 is not None and final_row1.state == InstanceState.STOPPED.value

        # Case 2: Launcher finishes returning LaunchedChrome despite cancel -> stop_requested blocks READY
        launch_entered.clear()
        allow_return.clear()
        swallow_cancel = True
        iid2 = _uid()
        pid2 = _uid()
        create_t2 = asyncio.create_task(
            mgr.create_instance(
                instance_id=iid2, profile_id=pid2, profile_mode=ProfileMode.EPHEMERAL
            )
        )
        await launch_entered.wait()
        stop_t2 = asyncio.create_task(
            mgr.stop_instance(iid2, reason="reconcile_stop", delete_profile_dir=True)
        )
        await asyncio.sleep(0.03)
        # stop_instance must wait while launch_task hasn't exited yet
        assert not stop_t2.done()
        allow_return.set()
        stop_row2 = await stop_t2
        assert stop_row2 is not None and stop_row2.state == InstanceState.STOPPED.value
        assert store.get_profile_lock(pid2) is None
        with pytest.raises(InstanceError):
            await create_t2
        final_row2 = store.get_instance(iid2)
        assert final_row2 is not None and final_row2.state == InstanceState.STOPPED.value
    finally:
        store.close()


@pytest.mark.asyncio
async def test_launch_cancel_with_surviving_pid_never_confirms_stopped_or_releases_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-P1-1: Surviving spawned PID after launch cancel keeps STOPPING & profile lock, never STOPPED."""
    import rbp_worker.chrome as chrome_mod
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
        start_timeout_seconds=10.0,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    fake_pid = 888777
    spawned_evt = asyncio.Event()

    class _StubProc:
        pid = fake_pid
        returncode = None

        def poll(self) -> int | None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            raise subprocess.TimeoutExpired("chrome.exe", timeout or 0.5)

    def _fake_spawn(**_kw: Any) -> tuple[Any, Win32JobObject]:
        spawned_evt.set()
        return _StubProc(), Win32JobObject()

    monkeypatch.setattr(chrome_mod, "_prepare_and_spawn_chrome", _fake_spawn)
    monkeypatch.setattr(chrome_mod, "kill_process_tree", lambda _pid: None)
    monkeypatch.setattr(im_mod, "kill_process_tree", lambda _pid: None)
    orig_pid_exists = psutil.pid_exists
    monkeypatch.setattr(
        im_mod.psutil,
        "pid_exists",
        lambda pid: True if pid == fake_pid else orig_pid_exists(pid),
    )

    mgr = InstanceManager(
        settings,
        store,
        resource_sampler=_healthy_resources,
        session_detector=lambda: (1, "devman", True),
    )
    iid = _uid()
    pid = _uid()
    try:
        create_t = asyncio.create_task(
            mgr.create_instance(
                instance_id=iid, profile_id=pid, profile_mode=ProfileMode.PERSISTENT
            )
        )
        await spawned_evt.wait()

        with pytest.raises(InstanceError, match="failed stop verification"):
            await mgr.stop_instance(iid, reason="cancel_surviving_pid")

        with pytest.raises(InstanceError, match="failed startup abort verification"):
            await create_t

        row = store.get_instance(iid)
        assert row is not None
        assert row.pid == fake_pid
        assert row.state == InstanceState.STOPPING.value
        assert store.get_profile_lock(pid) == iid
    finally:
        store.close()


def _spawn_parent_with_child(job: Win32JobObject) -> tuple[subprocess.Popen[str], int]:
    parent_script = (
        "import subprocess, sys, time; "
        "sys.stdin.readline(); "
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "print(c.pid, flush=True); "
        "time.sleep(30)"
    )
    parent_proc = subprocess.Popen(
        [sys.executable, "-c", parent_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    job.assign_pid(parent_proc.pid)
    assert parent_proc.stdin is not None
    parent_proc.stdin.write("go\n")
    parent_proc.stdin.flush()
    assert parent_proc.stdout is not None
    child_pid = int(parent_proc.stdout.readline().strip())
    return parent_proc, child_pid


@pytest.mark.asyncio
async def test_stop_instance_tracks_surviving_child_process_after_parent_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    """R7-P1-2: Surviving descendant process keeps STOPPING & profile lock even after main PID exits."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject, kill_process_tree

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
        start_timeout_seconds=10.0,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    job = Win32JobObject()
    parent_proc, child_pid = _spawn_parent_with_child(job)
    child_proc = psutil.Process(child_pid)

    iid = _uid()
    pid = _uid()
    try:
        async def _fake_launch(**_kw: Any) -> LaunchedChrome:
            p = psutil.Process(parent_proc.pid)
            return LaunchedChrome(
                pid=parent_proc.pid,
                create_time=p.create_time(),
                exe_path=p.exe(),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/tree-test",
                job=job,
            )

        mgr = InstanceManager(
            settings,
            store,
            resource_sampler=_healthy_resources,
            session_detector=lambda: (1, "devman", True),
            launcher=_fake_launch,
        )
        await mgr.create_instance(instance_id=iid, profile_id=pid, profile_mode=ProfileMode.EPHEMERAL)

        # Simulate main Chrome process exiting while its child renderer/utility remains alive
        async def _kill_parent_only(_port: int, _ws_path: str, **_kw: Any) -> None:
            parent_proc.kill()
            parent_proc.wait(timeout=3)

        mgr._cdp_close_fn = _kill_parent_only  # type: ignore[assignment]
        # Prevent hard kill from killing the surviving child on the first stop attempt
        monkeypatch.setattr(job, "terminate", lambda exit_code=1: None)
        monkeypatch.setattr(im_mod, "kill_process_tree", lambda _pid: [])
        monkeypatch.setattr(im_mod, "kill_pid_map", lambda _pm, **_kw: [])

        with pytest.raises(InstanceError, match="failed stop verification"):
            await mgr.stop_instance(iid, reason="child_survives")

        mid = store.get_instance(iid)
        assert mid is not None and mid.state == InstanceState.STOPPING.value
        assert store.get_profile_lock(pid) == iid
        assert not psutil.pid_exists(parent_proc.pid)
        assert child_proc.is_running()
        if sys.platform == "win32":
            assert child_pid in job.active_pids()

        # Restore full cleanup and retry stop -> terminates child, confirms exit, releases lock & STOPPED
        monkeypatch.undo()
        await mgr.stop_instance(iid, reason="retry_child_cleanup")
        done = store.get_instance(iid)
        assert done is not None and done.state == InstanceState.STOPPED.value
        assert store.get_profile_lock(pid) is None
        assert not child_proc.is_running()
    finally:
        if parent_proc.poll() is None:
            kill_process_tree(parent_proc.pid)
        with contextlib.suppress(psutil.Error):
            if child_proc.is_running():
                child_proc.kill()
        job.close()
        store.close()


def _spawn_sleep_process(extra_args: list[str] | None = None) -> subprocess.Popen[bytes]:
    cmd = [sys.executable, "-c", "import time; time.sleep(30)", *(extra_args or [])]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.mark.asyncio
async def test_stop_retry_does_not_kill_unrelated_reused_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    """R8-P1-1: stop_instance & kill_process_tree must verify create_time before children/kill."""
    import rbp_worker.win32_utils as w32_mod

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    unrelated_proc = _spawn_sleep_process()
    iid = _uid()
    pid = _uid()
    try:
        real_ctime = psutil.Process(unrelated_proc.pid).create_time()
        stale_ctime = real_ctime - 5000.0

        # Direct kill_process_tree identity guard
        assert kill_process_tree(unrelated_proc.pid, expected_create_time=stale_ctime) == []
        assert unrelated_proc.poll() is None

        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=unrelated_proc.pid,
                process_create_time=stale_ctime,
                exe_path=str(sys.executable),
                user_data_dir=str(settings.profiles_dir / pid),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=unused_tcp_port,
                browser_ws_path=None,
                log_path=str(settings.logs_dir / "inst.log"),
                last_error="stop_verification_failed",
                last_exit_code=None,
                created_at=datetime.now(UTC).isoformat(),
                updated_at=datetime.now(UTC).isoformat(),
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(settings.profiles_dir / pid),
            lock_instance_id=iid,
        )

        killed_pids: list[int] = []
        enum_pids: list[int] = []
        orig_children = w32_mod.psutil.Process.children
        orig_kill = w32_mod.psutil.Process.kill

        def _spy_children(self_proc: psutil.Process, *args: Any, **kwargs: Any) -> Any:
            enum_pids.append(self_proc.pid)
            return orig_children(self_proc, *args, **kwargs)

        def _spy_kill(self_proc: psutil.Process) -> None:
            killed_pids.append(self_proc.pid)
            orig_kill(self_proc)

        monkeypatch.setattr(w32_mod.psutil.Process, "children", _spy_children)
        monkeypatch.setattr(w32_mod.psutil.Process, "kill", _spy_kill)

        mgr = InstanceManager(
            settings,
            store,
            resource_sampler=_healthy_resources,
            session_detector=lambda: (1, "devman", True),
        )
        res = await mgr.stop_instance(iid, reason="retry_reused_pid")
        assert res is not None and res.state == InstanceState.STOPPED.value
        assert unrelated_proc.poll() is None
        assert unrelated_proc.pid not in killed_pids
        assert unrelated_proc.pid not in enum_pids
    finally:
        if unrelated_proc.poll() is None:
            unrelated_proc.kill()
            unrelated_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_health_monitor_crash_cleanup_keeps_stopping_when_child_survives_in_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    """R8-P1-2: probe_health_once verifies full tree & Job exit before STOPPED / lock release."""
    import rbp_worker.instance_manager as im_mod

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
        start_timeout_seconds=10.0,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    job = Win32JobObject()
    parent_proc, child_pid = _spawn_parent_with_child(job)
    child_proc = psutil.Process(child_pid)

    iid = _uid()
    pid = _uid()
    udir = settings.profiles_dir / pid
    udir.mkdir(parents=True, exist_ok=True)
    (udir / "sentinel.txt").write_text("keep", encoding="utf-8")

    try:
        async def _fake_launch(**_kw: Any) -> LaunchedChrome:
            p = psutil.Process(parent_proc.pid)
            return LaunchedChrome(
                pid=parent_proc.pid,
                create_time=p.create_time(),
                exe_path=p.exe(),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/health-tree",
                job=job,
            )

        mgr = InstanceManager(
            settings,
            store,
            resource_sampler=_healthy_resources,
            session_detector=lambda: (1, "devman", True),
            launcher=_fake_launch,
        )
        await mgr.create_instance(instance_id=iid, profile_id=pid, profile_mode=ProfileMode.EPHEMERAL)

        # Crash main Chrome process while child in Job stays alive
        parent_proc.kill()
        parent_proc.wait(timeout=3)
        assert child_proc.is_running()
        if sys.platform == "win32":
            assert child_pid in job.active_pids()

        # Block hard termination on first crash cleanup pass
        monkeypatch.setattr(job, "terminate", lambda exit_code=1: None)
        monkeypatch.setattr(im_mod, "kill_process_tree", lambda *_a, **_kw: [])
        monkeypatch.setattr(im_mod, "kill_pid_map", lambda *_a, **_kw: [])

        await mgr.probe_health_once()
        mid = store.get_instance(iid)
        assert mid is not None and mid.state == InstanceState.STOPPING.value
        assert store.get_profile_lock(pid) == iid
        assert (udir / "sentinel.txt").exists()
        assert child_proc.is_running()

        # Restore cleanup & complete via explicit stop -> terminates child, cleans dir, releases lock
        monkeypatch.undo()
        await mgr.stop_instance(iid, reason="health_retry_cleanup")
        done = store.get_instance(iid)
        assert done is not None and done.state == InstanceState.STOPPED.value
        assert store.get_profile_lock(pid) is None
        assert not child_proc.is_running()
        assert not udir.exists()
    finally:
        if parent_proc.poll() is None:
            kill_process_tree(parent_proc.pid)
        with contextlib.suppress(psutil.Error):
            if child_proc.is_running():
                child_proc.kill()
        job.close()
        store.close()


@pytest.mark.asyncio
async def test_startup_record_saves_create_time_and_recovery_preserves_lock_when_exit_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R8-P1-3: Spawn persists create_time; recovery checks PID and preserves lock if exit unconfirmed."""
    import rbp_worker.chrome as chrome_mod
    import rbp_worker.instance_manager as im_mod

    spawn_proc = _spawn_sleep_process([f"--user-data-dir={tmp_path / 'boot-udir'}"])
    real_exe = Path(psutil.Process(spawn_proc.pid).exe())
    spawn_proc.kill()
    spawn_proc.wait(timeout=3)

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=real_exe,
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
        start_timeout_seconds=10.0,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    iid = _uid()
    pid = _uid()
    udir = settings.profiles_dir / pid
    spawn_proc = _spawn_sleep_process([f"--user-data-dir={udir}"])
    spawn_job = Win32JobObject()
    spawn_job.assign_pid(spawn_proc.pid)
    spawned_evt = asyncio.Event()
    release_evt = asyncio.Event()

    async def _slow_launcher(
        on_spawned: Any = None,
        **_kw: Any,
    ) -> LaunchedChrome:
        assert on_spawned is not None
        on_spawned(spawn_proc.pid, spawn_job)
        spawned_evt.set()
        await release_evt.wait()
        raise ChromeLaunchError(ErrorCode.CHROME_START_TIMEOUT, "aborted_test")

    mgr = InstanceManager(
        settings,
        store,
        resource_sampler=_healthy_resources,
        session_detector=lambda: (1, "devman", True),
        launcher=_slow_launcher,
    )

    try:
        create_task = asyncio.create_task(
            mgr.create_instance(instance_id=iid, profile_id=pid, profile_mode=ProfileMode.PERSISTENT)
        )
        await spawned_evt.wait()

        # Mid-startup row MUST already persist both pid AND process_create_time before CDP ready
        mid_row = store.get_instance(iid)
        assert mid_row is not None
        assert mid_row.state == InstanceState.STARTING.value
        assert mid_row.pid == spawn_proc.pid
        assert mid_row.process_create_time is not None

        # Simulate Worker crash before cleanup: inspect with fresh InstanceManager
        create_task.cancel()
        with contextlib.suppress(BaseException):
            await create_task
    finally:
        release_evt.set()

    # Recreate mid-crash STARTING row (with real live process matching Chrome metadata) + legacy no-ctime row
    try:
        if spawn_proc.poll() is not None:
            spawn_proc = _spawn_sleep_process([f"--user-data-dir={udir}"])
        ctime = psutil.Process(spawn_proc.pid).create_time()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STARTING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=spawn_proc.pid,
                process_create_time=ctime,
                exe_path=str(sys.executable),
                user_data_dir=str(udir),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=None,
                browser_ws_path=None,
                log_path=str(settings.logs_dir / "boot.log"),
                last_error=None,
                last_exit_code=None,
                created_at=datetime.now(UTC).isoformat(),
                updated_at=datetime.now(UTC).isoformat(),
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )

        # Case A: If termination fails during recovery, MUST keep STOPPING & profile lock
        monkeypatch.setattr(im_mod, "kill_process_tree", lambda *_a, **_kw: [])
        monkeypatch.setattr(chrome_mod, "kill_process_tree", lambda *_a, **_kw: [])
        mgr2 = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        await mgr2.recover_on_startup()
        r_held = store.get_instance(iid)
        assert r_held is not None and r_held.state == InstanceState.STOPPING.value
        assert store.get_profile_lock(pid) == iid

        # Restore kill -> recovery kills mid-start orphan Chrome and cleanly frees lock -> STOPPED
        monkeypatch.undo()
        await mgr2.recover_on_startup()
        r_done = store.get_instance(iid)
        assert r_done is not None and r_done.state == InstanceState.STOPPED.value
        assert store.get_profile_lock(pid) is None
        assert spawn_proc.poll() is not None

        # Case B: Row missing process_create_time while PID is still live -> MUST check PID & hold lock
        unverified_proc = _spawn_sleep_process()
        try:
            iid2 = _uid()
            pid2 = _uid()
            store.upsert_instance(
                InstanceRow(
                    instance_id=iid2,
                    profile_id=pid2,
                    profile_mode=ProfileMode.PERSISTENT.value,
                    state=InstanceState.STARTING.value,
                    generation=1,
                    fenced_epoch=0,
                    lease_epoch=1,
                    pid=unverified_proc.pid,
                    process_create_time=None,
                    exe_path=str(sys.executable),
                    user_data_dir=str(settings.profiles_dir / pid2),
                    downloads_dir=str(settings.downloads_dir / iid2),
                    cdp_port=None,
                    browser_ws_path=None,
                    log_path=str(settings.logs_dir / "legacy.log"),
                    last_error=None,
                    last_exit_code=None,
                    created_at=datetime.now(UTC).isoformat(),
                    updated_at=datetime.now(UTC).isoformat(),
                    stopped_at=None,
                )
            )
            store.upsert_profile_lock(
                profile_id=pid2,
                mode=ProfileMode.PERSISTENT.value,
                user_data_dir=str(settings.profiles_dir / pid2),
                lock_instance_id=iid2,
            )

            mgr3 = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
            await mgr3.recover_on_startup()
            r2_held = store.get_instance(iid2)
            assert r2_held is not None and r2_held.state == InstanceState.STOPPING.value
            assert store.get_profile_lock(pid2) == iid2
            assert unverified_proc.poll() is None

            # Once confirmed exited -> next recovery releases lock & marks STOPPED
            unverified_proc.kill()
            unverified_proc.wait(timeout=3)
            await mgr3.recover_on_startup()
            r2_done = store.get_instance(iid2)
            assert r2_done is not None and r2_done.state == InstanceState.STOPPED.value
            assert store.get_profile_lock(pid2) is None
        finally:
            if unverified_proc.poll() is None:
                unverified_proc.kill()
                unverified_proc.wait(timeout=3)
    finally:
        if spawn_proc.poll() is None:
            spawn_proc.kill()
            spawn_proc.wait(timeout=3)
        spawn_job.close()
        store.close()


@pytest.mark.asyncio
async def test_stop_does_not_kill_unverified_process_isolated_by_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9-P1-1: stop_instance re-verifies identity and never kills unverified non-Chrome PIDs."""
    import rbp_worker.win32_utils as w32_mod

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    unrelated_proc = _spawn_sleep_process()
    iid = _uid()
    pid = _uid()
    try:
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STARTING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=unrelated_proc.pid,
                process_create_time=None,
                exe_path=str(sys.executable),
                user_data_dir=str(settings.profiles_dir / pid),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=None,
                browser_ws_path=None,
                log_path=str(settings.logs_dir / "r9-p1-1.log"),
                last_error=None,
                last_exit_code=None,
                created_at=datetime.now(UTC).isoformat(),
                updated_at=datetime.now(UTC).isoformat(),
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(settings.profiles_dir / pid),
            lock_instance_id=iid,
        )

        mgr = InstanceManager(
            settings,
            store,
            resource_sampler=_healthy_resources,
            session_detector=lambda: (1, "devman", True),
        )
        await mgr.recover_on_startup()
        isolated = store.get_instance(iid)
        assert isolated is not None
        assert isolated.state == InstanceState.STOPPING.value
        assert isolated.cleanup_pending is True
        assert store.get_profile_lock(pid) == iid

        killed_pids: list[int] = []
        orig_kill = w32_mod.psutil.Process.kill

        def _spy_kill(self_proc: psutil.Process) -> None:
            killed_pids.append(self_proc.pid)
            orig_kill(self_proc)

        monkeypatch.setattr(w32_mod.psutil.Process, "kill", _spy_kill)

        with pytest.raises(InstanceError, match="failed stop verification"):
            await mgr.stop_instance(iid, reason="stop_unverified")

        assert unrelated_proc.poll() is None
        assert unrelated_proc.pid not in killed_pids
        still_held = store.get_instance(iid)
        assert still_held is not None and still_held.state == InstanceState.STOPPING.value
        assert store.get_profile_lock(pid) == iid

        # Once the unrelated PID exits independently, stop converges to STOPPED and unlocks profile
        unrelated_proc.kill()
        unrelated_proc.wait(timeout=3)
        monkeypatch.undo()
        done = await mgr.stop_instance(iid, reason="stop_after_exit")
        assert done is not None and done.state == InstanceState.STOPPED.value
        assert done.cleanup_pending is False
        assert store.get_profile_lock(pid) is None
    finally:
        if unrelated_proc.poll() is None:
            unrelated_proc.kill()
            unrelated_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_recovery_preserves_lock_on_access_denied_reading_process_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9-P1-2: AccessDenied reading exe/cmdline on matching create_time must NOT treat PID as exited."""
    import rbp_worker.instance_manager as im_mod

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    live_proc = _spawn_sleep_process()
    iid = _uid()
    pid = _uid()
    try:
        ctime = psutil.Process(live_proc.pid).create_time()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=live_proc.pid,
                process_create_time=ctime,
                exe_path=str(sys.executable),
                user_data_dir=str(settings.profiles_dir / pid),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=None,
                browser_ws_path=None,
                log_path=str(settings.logs_dir / "r9-p1-2.log"),
                last_error=None,
                last_exit_code=None,
                created_at=datetime.now(UTC).isoformat(),
                updated_at=datetime.now(UTC).isoformat(),
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(settings.profiles_dir / pid),
            lock_instance_id=iid,
        )

        orig_exe = im_mod.psutil.Process.exe

        def _deny_exe(self_proc: psutil.Process) -> str:
            if self_proc.pid == live_proc.pid:
                raise psutil.AccessDenied(pid=self_proc.pid)
            return orig_exe(self_proc)

        monkeypatch.setattr(im_mod.psutil.Process, "exe", _deny_exe)

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        row_held = store.get_instance(iid)
        assert row_held is not None
        assert row_held.state == InstanceState.STOPPING.value
        assert row_held.last_error == "recovery_identity_unverified"
        assert row_held.cleanup_pending is True
        assert store.get_profile_lock(pid) == iid
        assert live_proc.poll() is None

        # When process genuinely exits later, health retry releases profile lock -> STOPPED
        live_proc.kill()
        live_proc.wait(timeout=3)
        monkeypatch.undo()
        await mgr.probe_health_once()
        row_done = store.get_instance(iid)
        assert row_done is not None
        assert row_done.state == InstanceState.STOPPED.value
        assert row_done.cleanup_pending is False
        assert store.get_profile_lock(pid) is None
    finally:
        if live_proc.poll() is None:
            live_proc.kill()
            live_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_crash_cleanup_persists_cleanup_pending_and_retries_in_health_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    """R9-P2: Incomplete crash cleanup sets cleanup_pending=True and retries in probe_health_once()."""
    import rbp_worker.instance_manager as im_mod

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
        start_timeout_seconds=10.0,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    job = Win32JobObject()
    parent_proc, child_pid = _spawn_parent_with_child(job)
    child_proc = psutil.Process(child_pid)
    iid = _uid()
    pid = _uid()
    udir = settings.profiles_dir / pid
    udir.mkdir(parents=True, exist_ok=True)
    (udir / "sentinel.txt").write_text("keep", encoding="utf-8")
    events: list[InstanceEventPayload] = []

    async def _sink(ev: InstanceEventPayload) -> None:
        events.append(ev)

    try:
        async def _fake_launch(**_kw: Any) -> LaunchedChrome:
            p = psutil.Process(parent_proc.pid)
            return LaunchedChrome(
                pid=parent_proc.pid,
                create_time=p.create_time(),
                exe_path=p.exe(),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r9-retry",
                job=job,
            )

        mgr = InstanceManager(
            settings,
            store,
            resource_sampler=_healthy_resources,
            session_detector=lambda: (1, "devman", True),
            launcher=_fake_launch,
            event_sink=_sink,
        )
        await mgr.create_instance(instance_id=iid, profile_id=pid, profile_mode=ProfileMode.EPHEMERAL)

        # Crash main process while child stays alive; block first hard cleanup pass
        parent_proc.kill()
        parent_proc.wait(timeout=3)
        monkeypatch.setattr(job, "terminate", lambda exit_code=1: None)
        monkeypatch.setattr(im_mod, "kill_process_tree", lambda *_a, **_kw: [])
        monkeypatch.setattr(im_mod, "kill_pid_map", lambda *_a, **_kw: [])

        await mgr.probe_health_once()
        mid = store.get_instance(iid)
        assert mid is not None and mid.state == InstanceState.STOPPING.value
        assert mid.cleanup_pending is True
        assert store.get_profile_lock(pid) == iid
        assert any(e.state == InstanceState.FAILED for e in events)
        assert not any(e.state == InstanceState.STOPPED for e in events)

        # Unblock hard termination and retry probe -> converges STOPPING -> STOPPED
        monkeypatch.undo()
        await mgr.probe_health_once()
        done = store.get_instance(iid)
        assert done is not None and done.state == InstanceState.STOPPED.value
        assert done.cleanup_pending is False
        assert store.get_profile_lock(pid) is None
        assert not child_proc.is_running()
        assert not udir.exists()
        assert any(e.state == InstanceState.STOPPED for e in events)
    finally:
        if parent_proc.poll() is None:
            kill_process_tree(parent_proc.pid)
        with contextlib.suppress(psutil.Error):
            if child_proc.is_running():
                child_proc.kill()
        job.close()
        store.close()


@pytest.mark.asyncio
async def test_recovery_tracks_persisted_child_pids_and_cleans_ephemeral_dir_before_unlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    """R10-P1-1: Persisted child tree survives Worker restart; STOPPED only after child exit & dir del."""
    import rbp_worker.instance_manager as im_mod

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
        start_timeout_seconds=10.0,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    job = Win32JobObject()
    parent_proc, child_pid = _spawn_parent_with_child(job)
    child_proc = psutil.Process(child_pid)
    iid = _uid()
    pid = _uid()
    udir = settings.profiles_dir / pid
    udir.mkdir(parents=True, exist_ok=True)
    (udir / "sentinel.txt").write_text("keep", encoding="utf-8")

    try:
        async def _fake_launch(**_kw: Any) -> LaunchedChrome:
            p = psutil.Process(parent_proc.pid)
            return LaunchedChrome(
                pid=parent_proc.pid,
                create_time=p.create_time(),
                exe_path=p.exe(),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r10-restart",
                job=job,
            )

        mgr1 = InstanceManager(
            settings,
            store,
            resource_sampler=_healthy_resources,
            session_detector=lambda: (1, "devman", True),
            launcher=_fake_launch,
        )
        await mgr1.create_instance(instance_id=iid, profile_id=pid, profile_mode=ProfileMode.EPHEMERAL)
        persisted = store.get_instance(iid)
        assert persisted is not None and child_pid in persisted.tracked_pids

        # Simulate Worker process crash/restart: kill only parent while child survives; close store & job
        parent_proc.kill()
        parent_proc.wait(timeout=3)
        job.close()
        store.close()

        # Reopen fresh store & fresh InstanceManager (no in-memory _jobs or _tracked_pids!)
        store = WorkerStore(settings.db_path)
        mgr2 = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))

        # Block kill_pid_map on 1st recovery -> child stays alive, lock & ephemeral dir MUST remain intact
        monkeypatch.setattr(im_mod, "kill_pid_map", lambda *_a, **_kw: [])
        await mgr2.recover_on_startup()
        r_held = store.get_instance(iid)
        assert r_held is not None and r_held.state == InstanceState.STOPPING.value
        assert r_held.cleanup_pending is True
        assert store.get_profile_lock(pid) == iid
        assert (udir / "sentinel.txt").exists()
        assert child_proc.is_running()

        # Allow kill_pid_map on next recovery -> child killed, ephemeral dir removed, lock released, STOPPED
        monkeypatch.undo()
        await mgr2.recover_on_startup()
        r_done = store.get_instance(iid)
        assert r_done is not None and r_done.state == InstanceState.STOPPED.value
        assert r_done.cleanup_pending is False
        assert r_done.tracked_pids == {}
        assert store.get_profile_lock(pid) is None
        assert not child_proc.is_running()
        assert not udir.exists()
    finally:
        if parent_proc.poll() is None:
            kill_process_tree(parent_proc.pid)
        with contextlib.suppress(psutil.Error):
            if child_proc.is_running():
                child_proc.kill()
        job.close()
        store.close()


@pytest.mark.asyncio
async def test_orphan_cleanup_never_kills_pid_with_none_create_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-P1-2: Tracked PID missing create_time must NEVER be killed and keeps cleanup_pending."""
    import rbp_worker.win32_utils as w32_mod
    from rbp_worker.win32_utils import kill_pid_map

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    unverified_child = _spawn_sleep_process()
    killed_pids: list[int] = []
    orig_kill = w32_mod.psutil.Process.kill

    def _spy_kill(self_proc: psutil.Process) -> None:
        killed_pids.append(self_proc.pid)
        orig_kill(self_proc)

    monkeypatch.setattr(w32_mod.psutil.Process, "kill", _spy_kill)

    try:
        # Direct guard: kill_pid_map({pid: None}) MUST NOT kill unverified PID
        assert kill_pid_map({unverified_child.pid: None}) == []
        assert unverified_child.poll() is None
        assert unverified_child.pid not in killed_pids

        iid = _uid()
        pid = _uid()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=99999991,
                process_create_time=100.0,
                exe_path=str(sys.executable),
                user_data_dir=str(settings.profiles_dir / pid),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=None,
                browser_ws_path=None,
                log_path=str(settings.logs_dir / "r10-p1-2.log"),
                last_error="stop_verification_failed",
                last_exit_code=None,
                created_at=datetime.now(UTC).isoformat(),
                updated_at=datetime.now(UTC).isoformat(),
                stopped_at=None,
                cleanup_pending=True,
                tracked_pids={unverified_child.pid: None},
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(settings.profiles_dir / pid),
            lock_instance_id=iid,
        )

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        await mgr.recover_on_startup()
        held = store.get_instance(iid)
        assert held is not None and held.state == InstanceState.STOPPING.value
        assert held.cleanup_pending is True
        assert store.get_profile_lock(pid) == iid
        assert unverified_child.poll() is None
        assert unverified_child.pid not in killed_pids
    finally:
        monkeypatch.undo()
        if unverified_child.poll() is None:
            unverified_child.kill()
            unverified_child.wait(timeout=3)
        store.close()


def _spawn_late_child_after_signal(
    job: Win32JobObject, instance_id: str
) -> tuple[subprocess.Popen[str], Path]:
    script = (
        "import pathlib, subprocess, sys, time; "
        "sys.stdin.readline(); "
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "close_fds=(sys.platform != 'win32')); "
        "print(c.pid, flush=True); "
        "time.sleep(0.2)"
    )
    env = {**os.environ, "RBP_INSTANCE_ID": instance_id}
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        close_fds=(sys.platform != "win32"),
        text=True,
    )
    job.assign_pid(proc.pid)
    real_exe = Path(psutil.Process(proc.pid).exe())
    return proc, real_exe


@pytest.mark.asyncio
async def test_recovery_handles_boot_time_jitter_and_verifies_process_across_session_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    """R11-P1-1: 0.25ms boot_time jitter must not reset; session change still verifies exit."""
    import rbp_worker.instance_manager as im_mod

    base_python = psutil.Process(os.getpid()).exe()
    real_exe = Path(base_python)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=real_exe,
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    iid = _uid()
    pid = _uid()
    udir = settings.profiles_dir / pid
    live_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)", f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        ctime = psutil.Process(live_proc.pid).create_time()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=live_proc.pid,
                process_create_time=ctime,
                exe_path=str(real_exe),
                user_data_dir=str(udir),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r11-boot",
                log_path=str(settings.logs_dir / "r11-boot.log"),
                last_error=None,
                last_exit_code=None,
                created_at=datetime.now(UTC).isoformat(),
                updated_at=datetime.now(UTC).isoformat(),
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )

        # Seed boot_time & simulate 0.25 ms boot_time jitter across restart
        base_boot = 1700000000.123000
        boot_vals = [base_boot, base_boot + 0.00025]
        boot_idx = 0

        def _jitter_boot_time() -> float:
            nonlocal boot_idx
            val = boot_vals[min(boot_idx, len(boot_vals) - 1)]
            boot_idx += 1
            return val

        monkeypatch.setattr(im_mod.psutil, "boot_time", _jitter_boot_time)
        monkeypatch.setattr(
            im_mod,
            "fetch_json_version",
            lambda _p, **_kw: asyncio.sleep(0, result={"webSocketDebuggerUrl": f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r11-boot"}),
        )

        async def _cdp_ok(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"product": "Chrome/157"}

        mgr1 = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        await mgr1.recover_on_startup()
        assert store.get_instance(iid) is not None
        assert store.get_instance(iid).state == InstanceState.READY.value  # type: ignore[union-attr]

        # 2nd restart with 0.25ms boot jitter STILL recovers READY without resetting to STOPPED
        mgr2 = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        rec = await mgr2.recover_on_startup()
        assert len(rec) == 1 and rec[0].instance_id == iid
        assert store.get_profile_lock(pid) == iid

        # Session ID change while live_proc still runs MUST NOT skip PID check or drop lock
        monkeypatch.setattr(im_mod, "kill_process_tree", lambda *_a, **_kw: [])
        monkeypatch.setattr(im_mod.Win32JobObject, "terminate", lambda *_a, **_kw: None)
        mgr3 = InstanceManager(
            settings,
            store,
            session_detector=lambda: (2, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        rec_sess = await mgr3.recover_on_startup()
        assert rec_sess == []
        held = store.get_instance(iid)
        assert held is not None and held.state == InstanceState.STOPPING.value
        assert store.get_profile_lock(pid) == iid
        assert live_proc.poll() is None

        # Restore kill -> terminates surviving Chrome from old session cleanly and frees lock
        monkeypatch.undo()
        await mgr3.recover_on_startup()
        done = store.get_instance(iid)
        assert done is not None and done.state == InstanceState.STOPPED.value
        assert store.get_profile_lock(pid) is None
        assert live_proc.poll() is not None
    finally:
        if live_proc.poll() is None:
            live_proc.kill()
            live_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_recovery_discovers_unsnapshotted_child_spawned_between_probes_via_job_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    """R11-P1-2: Child spawned between probes after main+worker die still blocks STOPPED/dir deletion."""
    import rbp_worker.instance_manager as im_mod

    iid = _uid()
    pid = _uid()
    job_name = f"Local\\rbp-job-{iid}"
    job = Win32JobObject(name=job_name, inheritable=True)
    parent_proc, real_exe = _spawn_late_child_after_signal(job, iid)

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=real_exe,
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
        start_timeout_seconds=10.0,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    udir = settings.profiles_dir / pid
    udir.mkdir(parents=True, exist_ok=True)
    (udir / "sentinel.txt").write_text("keep", encoding="utf-8")
    child_proc: psutil.Process | None = None

    try:
        async def _fake_launch(**_kw: Any) -> LaunchedChrome:
            p = psutil.Process(parent_proc.pid)
            return LaunchedChrome(
                pid=parent_proc.pid,
                create_time=p.create_time(),
                exe_path=str(real_exe),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r11-late",
                job=job,
            )

        mgr1 = InstanceManager(
            settings,
            store,
            resource_sampler=_healthy_resources,
            session_detector=lambda: (1, "devman", True),
            launcher=_fake_launch,
        )
        await mgr1.create_instance(instance_id=iid, profile_id=pid, profile_mode=ProfileMode.EPHEMERAL)
        snap = store.get_instance(iid)
        assert snap is not None

        # Spawn late child ONLY AFTER create_instance persisted tracked_pids; parent exits at once
        assert parent_proc.stdin is not None and parent_proc.stdout is not None
        parent_proc.stdin.write("go\n")
        parent_proc.stdin.flush()
        late_child_pid = int(parent_proc.stdout.readline().strip())
        assert late_child_pid not in snap.tracked_pids
        child_proc = psutil.Process(late_child_pid)
        parent_proc.wait(timeout=5)
        job.close()
        store.close()

        # Reopen fresh store & Worker with late_child_pid completely absent from tracked_pids
        store = WorkerStore(settings.db_path)
        mgr2 = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))

        # Block termination on 1st recovery -> cross-restart discovery finds late child & preserves dir+lock
        monkeypatch.setattr(im_mod, "kill_pid_map", lambda *_a, **_kw: [])
        monkeypatch.setattr(im_mod.Win32JobObject, "terminate", lambda *_a, **_kw: None)
        await mgr2.recover_on_startup()
        r_held = store.get_instance(iid)
        assert r_held is not None and r_held.state == InstanceState.STOPPING.value
        assert r_held.cleanup_pending is True
        assert store.get_profile_lock(pid) == iid
        assert (udir / "sentinel.txt").exists()
        assert child_proc.is_running()

        # Restore termination -> kills discovered child, deletes dir, releases lock, marks STOPPED
        monkeypatch.undo()
        await mgr2.recover_on_startup()
        r_done = store.get_instance(iid)
        assert r_done is not None and r_done.state == InstanceState.STOPPED.value
        assert r_done.cleanup_pending is False
        assert store.get_profile_lock(pid) is None
        assert not child_proc.is_running()
        assert not udir.exists()
    finally:
        if parent_proc.poll() is None:
            parent_proc.kill()
        with contextlib.suppress(psutil.Error):
            if child_proc is not None and child_proc.is_running():
                child_proc.kill()
        job.close()
        store.close()


@pytest.mark.asyncio
async def test_kill_pid_map_and_identity_guard_reject_025s_reused_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R11-P1-3: Replaced process differing by only 0.25s in create_time MUST NOT be killed."""
    import rbp_worker.win32_utils as w32_mod
    from rbp_worker.win32_utils import find_alive_pid_map, kill_pid_map

    reused_proc = _spawn_sleep_process()
    killed_pids: list[int] = []
    orig_kill = w32_mod.psutil.Process.kill

    def _spy_kill(self_proc: psutil.Process) -> None:
        killed_pids.append(self_proc.pid)
        orig_kill(self_proc)

    monkeypatch.setattr(w32_mod.psutil.Process, "kill", _spy_kill)
    try:
        real_ctime = psutil.Process(reused_proc.pid).create_time()
        reused_ctime = real_ctime - 0.25

        assert find_alive_pid_map({reused_proc.pid: reused_ctime}) == []
        assert kill_pid_map({reused_proc.pid: reused_ctime}) == []
        assert kill_process_tree(reused_proc.pid, expected_create_time=reused_ctime) == []
        assert reused_proc.poll() is None
        assert reused_proc.pid not in killed_pids
    finally:
        monkeypatch.undo()
        if reused_proc.poll() is None:
            reused_proc.kill()
            reused_proc.wait(timeout=3)


def test_r12_find_instance_related_pids_requires_exact_exe_and_exact_udd_path(
    tmp_path: Path,
) -> None:
    """R12-P1-1: Process discovery MUST verify exe and exact --user-data-dir path equality."""
    from rbp_worker.win32_utils import find_instance_related_pids

    udd_exact = tmp_path / "profile"
    udd_prefix = tmp_path / "profile-other"
    iid = _uid()

    p_exact_eq = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", f"--user-data-dir={udd_exact}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    p_exact_sep = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "--user-data-dir", str(udd_exact)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    p_prefix = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", f"--user-data-dir={udd_prefix}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    p_env = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        env={**os.environ, "RBP_INSTANCE_ID": iid},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        real_exe = str(Path(psutil.Process(p_exact_eq.pid).exe()).resolve())
        # Wrong expected_exe (e.g. REAL_CFT_EXE while processes run python.exe) must match NOTHING
        assert find_instance_related_pids(
            expected_exe=str(REAL_CFT_EXE),
            user_data_dir=str(udd_exact),
            instance_id=iid,
        ) == {}

        # Exact expected_exe matches exact --user-data-dir forms & env, NOT prefix sibling
        matched = find_instance_related_pids(
            expected_exe=real_exe,
            user_data_dir=str(udd_exact),
            instance_id=iid,
        )
        assert p_exact_eq.pid in matched
        assert p_exact_sep.pid in matched
        assert p_env.pid in matched
        assert p_prefix.pid not in matched
    finally:
        for proc in (p_exact_eq, p_exact_sep, p_prefix, p_env):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)


@pytest.mark.asyncio
async def test_r12_mismatch_recovery_verifies_persisted_tracked_pids_without_job_or_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R12-P1-2: identity=='MISMATCH' without job/scan MUST still check row.tracked_pids."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=REAL_CFT_EXE,
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    unrelated = _spawn_sleep_process()
    orphan_desc = _spawn_sleep_process()
    try:
        unrelated_ctime = psutil.Process(unrelated.pid).create_time()
        orphan_ctime = psutil.Process(orphan_desc.pid).create_time()
        iid = _uid()
        pid = _uid()
        udd = tmp_path / "profiles" / pid / iid
        udd.mkdir(parents=True, exist_ok=True)
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.EPHEMERAL.value,
            user_data_dir=str(udd),
            lock_instance_id=iid,
        )
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.EPHEMERAL.value,
                state="RUNNING",
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=unrelated.pid,
                process_create_time=unrelated_ctime - 10.0,
                exe_path=str(REAL_CFT_EXE),
                user_data_dir=str(udd),
                downloads_dir=str(tmp_path / "downloads" / iid),
                cdp_port=None,
                browser_ws_path=None,
                log_path=str(settings.logs_dir / "r12-mismatch.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
                tracked_pids={
                    unrelated.pid: unrelated_ctime - 10.0,
                    orphan_desc.pid: orphan_ctime,
                },
            )
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        # Simulate no named Job Object and empty process scan, AND first block kill_pid_map
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(im_mod, "find_instance_related_pids", lambda **kwargs: {})
        monkeypatch.setattr(im_mod, "kill_pid_map", lambda pid_map, timeout=2.0: [])

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        held_row = store.get_instance(iid)
        assert held_row is not None
        assert held_row.state == "STOPPING"
        assert held_row.last_error == "recovery_descendants_alive"
        assert store.get_profile_lock(pid) == iid
        assert orphan_desc.poll() is None
        assert unrelated.poll() is None

        # Restore kill_pid_map -> orphan cleaned, unrelated untouched, STOPPED + lock released
        monkeypatch.undo()
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(im_mod, "find_instance_related_pids", lambda **kwargs: {})

        mgr2 = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        await mgr2.recover_on_startup()
        done_row = store.get_instance(iid)
        assert done_row is not None
        assert done_row.state == "STOPPED"
        assert done_row.last_error == "recovery_verification_failed"
        assert store.get_profile_lock(pid) is None
        assert not psutil.pid_exists(orphan_desc.pid)
        assert unrelated.poll() is None
    finally:
        monkeypatch.undo()
        for proc in (unrelated, orphan_desc):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
        store.close()


def test_r12_prepare_and_spawn_chrome_kills_process_when_assign_pid_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R12-P1-3: assign_pid() returning False MUST raise ChromeLaunchError and kill spawned process."""
    from rbp_protocol import ErrorCode
    from rbp_worker.chrome import ChromeLaunchError, _prepare_and_spawn_chrome
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 Job assignment enforcement check is Windows-only")

    seen_pids: list[int] = []

    def _fail_assign(self: Win32JobObject, pid: int) -> bool:
        seen_pids.append(pid)
        return False

    monkeypatch.setattr(Win32JobObject, "assign_pid", _fail_assign)
    iid = _uid()
    with pytest.raises(ChromeLaunchError) as exc_info:
        _prepare_and_spawn_chrome(
            chrome_path=REAL_CFT_EXE,
            user_data_dir=tmp_path / "udd",
            downloads_dir=tmp_path / "dl",
            log_path=tmp_path / "chrome.log",
            extra_args=["--headless=new"],
            instance_id=iid,
        )
    assert exc_info.value.code == ErrorCode.INTERNAL
    assert len(seen_pids) == 1
    assert not psutil.pid_exists(seen_pids[0])


@pytest.mark.asyncio
async def test_r12_identity_guard_rejects_5ms_reused_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R12-P2-1: Replaced process differing by only 5ms in create_time MUST NOT be killed."""
    import rbp_worker.win32_utils as w32_mod
    from rbp_worker.win32_utils import find_alive_pid_map, kill_pid_map

    reused_proc = _spawn_sleep_process()
    killed_pids: list[int] = []
    orig_kill = w32_mod.psutil.Process.kill

    def _spy_kill(self_proc: psutil.Process) -> None:
        killed_pids.append(self_proc.pid)
        orig_kill(self_proc)

    monkeypatch.setattr(w32_mod.psutil.Process, "kill", _spy_kill)
    try:
        real_ctime = psutil.Process(reused_proc.pid).create_time()
        reused_ctime = real_ctime - 0.005

        assert find_alive_pid_map({reused_proc.pid: reused_ctime}) == []
        assert kill_pid_map({reused_proc.pid: reused_ctime}) == []
        assert kill_process_tree(reused_proc.pid, expected_create_time=reused_ctime) == []
        assert reused_proc.poll() is None
        assert reused_proc.pid not in killed_pids
    finally:
        monkeypatch.undo()
        if reused_proc.poll() is None:
            reused_proc.kill()
            reused_proc.wait(timeout=3)


def test_r12_prepare_and_spawn_chrome_does_not_inherit_other_instance_job_handle(
    tmp_path: Path,
) -> None:
    """R12-P2-2: Concurrent Chrome spawn MUST NOT inherit earlier instance's Job Object handle."""
    from rbp_worker.chrome import _prepare_and_spawn_chrome
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 handle inheritance check is Windows-only")

    iid_a = _uid()
    iid_b = _uid()
    proc_a, job_a = _prepare_and_spawn_chrome(
        chrome_path=REAL_CFT_EXE,
        user_data_dir=tmp_path / "udd-a",
        downloads_dir=tmp_path / "dl-a",
        log_path=tmp_path / "a.log",
        extra_args=["--headless=new"],
        instance_id=iid_a,
    )
    proc_b = None
    job_b = None
    try:
        proc_b, job_b = _prepare_and_spawn_chrome(
            chrome_path=REAL_CFT_EXE,
            user_data_dir=tmp_path / "udd-b",
            downloads_dir=tmp_path / "dl-b",
            log_path=tmp_path / "b.log",
            extra_args=["--headless=new"],
            instance_id=iid_b,
        )
        # Terminate instance A and close Worker's handle to job_a while proc_b stays running
        job_a.terminate()
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            proc_a.wait(timeout=3)
        job_a.close()
        if proc_a.stdout is not None:
            with contextlib.suppress(OSError):
                proc_a.stdout.close()

        # proc_b must NOT keep Local\rbp-job-{iid_a} alive by inherited handle
        reopened = Win32JobObject.open_existing(f"Local\\rbp-job-{iid_a}")
        if reopened is not None:
            reopened.close()
        assert reopened is None
        assert proc_b.poll() is None
    finally:
        if job_b is not None:
            job_b.terminate()
            job_b.close()
        if proc_b is not None:
            with contextlib.suppress(subprocess.SubprocessError, OSError):
                proc_b.wait(timeout=3)
            if proc_b.stdout is not None:
                with contextlib.suppress(OSError):
                    proc_b.stdout.close()
        job_a.close()
        if proc_a.poll() is None:
            proc_a.kill()
            proc_a.wait(timeout=3)
        if proc_a.stdout is not None:
            with contextlib.suppress(OSError):
                proc_a.stdout.close()


@pytest.mark.asyncio
async def test_r13_assign_pid_failure_with_surviving_process_holds_stopping_and_profile_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R13-P1-1: If assign_pid fails and process survives cleanup, MUST hold STOPPING & lock."""
    import rbp_worker.chrome as chrome_mod
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 Job assignment rollback check is Windows-only")

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=REAL_CFT_EXE,
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    seen_pids: list[int] = []

    def _fail_assign(self: Win32JobObject, pid: int) -> bool:
        seen_pids.append(pid)
        return False

    # Simulate Job assign failure + process surviving termination during launch rollback
    monkeypatch.setattr(Win32JobObject, "assign_pid", _fail_assign)
    monkeypatch.setattr(chrome_mod, "kill_process_tree", lambda *_a, **_kw: [])
    monkeypatch.setattr(im_mod, "kill_process_tree", lambda *_a, **_kw: [])
    monkeypatch.setattr(im_mod, "kill_pid_map", lambda *_a, **_kw: [])
    monkeypatch.setattr(chrome_mod.subprocess.Popen, "kill", lambda self: None)

    iid = _uid()
    pid = _uid()
    mgr = InstanceManager(
        settings,
        store,
        resource_sampler=_healthy_resources,
        session_detector=lambda: (1, "devman", True),
    )
    try:
        with pytest.raises(InstanceError, match="failed startup abort verification"):
            await mgr.create_instance(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.EPHEMERAL,
            )
        assert len(seen_pids) == 1
        spawned_pid = seen_pids[0]
        assert psutil.pid_exists(spawned_pid)

        row = store.get_instance(iid)
        assert row is not None
        assert row.pid == spawned_pid
        assert row.process_create_time is not None
        assert row.state == InstanceState.STOPPING.value
        assert row.cleanup_pending is True
        assert row.last_error == "stop_verification_failed"
        assert store.get_profile_lock(pid) == iid
    finally:
        monkeypatch.undo()
        for spid in seen_pids:
            kill_process_tree(spid)
        store.close()


def test_r13_prepare_and_spawn_chrome_assigns_job_before_process_can_spawn_children(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R13-P1-2: Process must remain suspended until Job Object assignment completes."""
    import time

    from rbp_worker.chrome import _prepare_and_spawn_chrome
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 CREATE_SUSPENDED ordering check is Windows-only")

    wrapper = tmp_path / "spawn_child.bat"
    wrapper.write_text(
        f'@"{sys.executable}" -c "import time; time.sleep(30)"\r\n',
        encoding="utf-8",
    )

    orig_assign = Win32JobObject.assign_pid
    child_seen_during_assign: list[int] = []

    def _delayed_assign(self: Win32JobObject, pid: int) -> bool:
        time.sleep(0.25)
        with contextlib.suppress(psutil.Error):
            children = psutil.Process(pid).children(recursive=True)
            child_seen_during_assign.extend(c.pid for c in children)
        return orig_assign(self, pid)

    monkeypatch.setattr(Win32JobObject, "assign_pid", _delayed_assign)
    proc, job = _prepare_and_spawn_chrome(
        chrome_path=wrapper,
        user_data_dir=tmp_path / "udd",
        downloads_dir=tmp_path / "dl",
        log_path=tmp_path / "wrap.log",
        extra_args=[],
        instance_id=_uid(),
    )
    try:
        # While paused inside assign_pid, suspended parent had NOT spawned child yet
        assert child_seen_during_assign == []

        # After resume, child starts and inherits the Job Object cleanly
        deadline = time.monotonic() + 5.0
        child_pids: list[int] = []
        while time.monotonic() < deadline:
            with contextlib.suppress(psutil.Error):
                child_pids = [c.pid for c in psutil.Process(proc.pid).children(recursive=True)]
            if child_pids:
                break
            time.sleep(0.05)
        assert len(child_pids) >= 1
        active = set(job.active_pids())
        assert proc.pid in active
        for cpid in child_pids:
            assert cpid in active
    finally:
        monkeypatch.undo()
        job.terminate()
        job.close()
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            proc.wait(timeout=3)
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()


@pytest.mark.asyncio
async def test_r13_cft_path_change_recovery_verifies_surviving_old_version_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R13-P1-3: Upgrading chrome_path must still verify old-version child per row.exe_path."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    base_python = psutil.Process(os.getpid()).exe()
    old_parent = await asyncio.to_thread(
        subprocess.Popen,
        [
            base_python,
            "-c",
            "import subprocess, sys, time; "
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            "time.sleep(30)",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    old_child_pid: int | None = None
    try:
        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            children = psutil.Process(old_parent.pid).children(recursive=False)
            if children:
                old_child_pid = children[0].pid
                break
            await asyncio.sleep(0.05)
        assert old_child_pid is not None

        old_exe = await asyncio.to_thread(
            lambda p: str(Path(p).resolve()), psutil.Process(old_parent.pid).exe()
        )
        parent_ctime = psutil.Process(old_parent.pid).create_time()
        child_ctime = psutil.Process(old_child_pid).create_time()

        # Worker now points chrome_path to REAL_CFT_EXE (upgraded CfT path != old_exe)
        settings = WorkerSettings(
            data_dir=tmp_path,
            chrome_path=REAL_CFT_EXE,
            max_instances=2,
            stop_grace_seconds=0.6,
            min_free_memory_mb=128,
            cpu_soft_limit_percent=99.0,
            allow_non_interactive=True,
        )
        settings.ensure_directories()
        store = WorkerStore(settings.db_path)
        iid = _uid()
        pid = _uid()
        udd = tmp_path / "profiles" / pid / iid
        udd.mkdir(parents=True, exist_ok=True)
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.EPHEMERAL.value,
            user_data_dir=str(udd),
            lock_instance_id=iid,
        )
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.EPHEMERAL.value,
                state="RUNNING",
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=old_parent.pid,
                process_create_time=parent_ctime,
                exe_path=old_exe,
                user_data_dir=str(udd),
                downloads_dir=str(tmp_path / "downloads" / iid),
                cdp_port=None,
                browser_ws_path=None,
                log_path=str(settings.logs_dir / "r13-cft-upgrade.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
                tracked_pids={
                    old_parent.pid: parent_ctime,
                    old_child_pid: child_ctime,
                },
            )
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        # OpenJobObjectW=None & kill_pid_map blocked -> surviving old_child_pid MUST hold STOPPING
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(im_mod, "kill_pid_map", lambda *_a, **_kw: [])

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        await mgr.recover_on_startup()
        held = store.get_instance(iid)
        assert held is not None
        assert held.state == "STOPPING"
        assert held.last_error == "recovery_descendants_alive"
        assert store.get_profile_lock(pid) == iid
        assert psutil.pid_exists(old_child_pid)

        # Unblock kill_pid_map -> old_child_pid terminated cleanly, then STOPPED & lock released
        monkeypatch.undo()
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))

        mgr2 = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        await mgr2.recover_on_startup()
        done = store.get_instance(iid)
        assert done is not None
        assert done.state == "STOPPED"
        assert store.get_profile_lock(pid) is None
        with contextlib.suppress(psutil.NoSuchProcess):
            assert not psutil.Process(old_child_pid).is_running()
        store.close()
    finally:
        monkeypatch.undo()
        if old_child_pid is not None and psutil.pid_exists(old_child_pid):
            kill_process_tree(old_child_pid)
        if old_parent.poll() is None:
            old_parent.kill()
            old_parent.wait(timeout=3)


@pytest.mark.asyncio
async def test_r13_reattach_failure_when_assign_pid_returns_false_refuses_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
) -> None:
    """R13-P1-4: Reattach must NOT recover instance if new Job assign_pid() returns False."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 Job reattach check is Windows-only")

    iid = _uid()
    pid = _uid()
    udir = tmp_path / "profiles" / pid
    live_proc = _spawn_sleep_process([f"--user-data-dir={udir}"])
    real_exe = Path(
        await asyncio.to_thread(lambda p: str(Path(p).resolve()), psutil.Process(live_proc.pid).exe())
    )
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=real_exe,
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        ctime = psutil.Process(live_proc.pid).create_time()
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=live_proc.pid,
                process_create_time=ctime,
                exe_path=str(real_exe),
                user_data_dir=str(udir),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r13-reattach",
                log_path=str(settings.logs_dir / "r13-reattach.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(Win32JobObject, "assign_pid", lambda self, p: False)
        ws_url = f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r13-reattach"
        monkeypatch.setattr(
            im_mod,
            "fetch_json_version",
            lambda _p, **_kw: asyncio.sleep(0, result={"webSocketDebuggerUrl": ws_url}),
        )

        async def _cdp_ok(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"product": "Chrome/157"}

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        row_after = store.get_instance(iid)
        assert row_after is not None
        assert row_after.state == InstanceState.STOPPED.value
        assert row_after.last_error == "recovery_verification_failed"
        assert store.get_profile_lock(pid) is None
        assert live_proc.poll() is not None
    finally:
        monkeypatch.undo()
        if live_proc.poll() is None:
            live_proc.kill()
            live_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r14_inspect_identity_uses_exact_udd_path_and_does_not_kill_prefix_sibling(
    tmp_path: Path,
) -> None:
    """R14-P1-1: Missing create_time record must NOT match another profile with overlapping UDD prefix."""
    base_python = psutil.Process(os.getpid()).exe()
    udd_target = tmp_path / "profiles" / "prof"
    udd_sibling = tmp_path / "profiles" / "prof-other"
    other_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)", f"--user-data-dir={udd_sibling}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        iid = _uid()
        pid = _uid()
        udd_target.mkdir(parents=True, exist_ok=True)
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udd_target),
            lock_instance_id=iid,
        )
        now = datetime.now(UTC).isoformat()
        row = InstanceRow(
            instance_id=iid,
            profile_id=pid,
            profile_mode=ProfileMode.PERSISTENT.value,
            state=InstanceState.STARTING.value,
            generation=1,
            fenced_epoch=0,
            lease_epoch=1,
            pid=other_proc.pid,
            process_create_time=None,
            exe_path=base_python,
            user_data_dir=str(udd_target),
            downloads_dir=str(settings.downloads_dir / iid),
            cdp_port=None,
            browser_ws_path=None,
            log_path=str(settings.logs_dir / "r14-prefix.log"),
            last_error=None,
            last_exit_code=None,
            created_at=now,
            updated_at=now,
            stopped_at=None,
        )
        store.upsert_instance(row)
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        expected_exe = (
            await asyncio.to_thread(lambda p: str(Path(p).resolve()), base_python)
        ).lower()
        assert InstanceManager._inspect_process_identity(row, expected_exe) == "MISMATCH"
        assert (
            InstanceManager._match_process_metadata(row, expected_exe, require_create_time=False)
            is False
        )

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        # Sibling profile process must NOT be killed; unverified record stays STOPPING + lock held
        assert other_proc.poll() is None
        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.last_error == "recovery_unverified_process_alive"
        assert store.get_profile_lock(pid) == iid
    finally:
        if other_proc.poll() is None:
            other_proc.kill()
            other_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r14_cft_path_change_recovery_terminates_and_verifies_old_version_main_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R14-P1-2: Upgrading chrome_path with closed port & no Job must verify/terminate old main PID."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    base_python = psutil.Process(os.getpid()).exe()
    iid = _uid()
    pid = _uid()
    udd = tmp_path / "profiles" / pid / iid
    udd.mkdir(parents=True, exist_ok=True)
    old_main = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)", f"--user-data-dir={udd}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=REAL_CFT_EXE,
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        old_ctime = psutil.Process(old_main.pid).create_time()
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.EPHEMERAL.value,
            user_data_dir=str(udd),
            lock_instance_id=iid,
        )
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.EPHEMERAL.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=old_main.pid,
                process_create_time=old_ctime,
                exe_path=base_python,
                user_data_dir=str(udd),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=None,
                browser_ws_path=None,
                log_path=str(settings.logs_dir / "r14-old-main.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        # Pass 1: Job unavailable and kill blocked -> old_main still alive => MUST hold STOPPING & lock
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(im_mod, "kill_process_tree", lambda *_a, **_kw: [])
        monkeypatch.setattr(im_mod, "kill_pid_map", lambda *_a, **_kw: [])

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        await mgr.recover_on_startup()
        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert store.get_profile_lock(pid) == iid
        assert old_main.poll() is None

        # Pass 2: Unblock kill -> old_main terminated cleanly, then STOPPED & lock released
        monkeypatch.undo()
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))

        mgr2 = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        await mgr2.recover_on_startup()
        done = store.get_instance(iid)
        assert done is not None
        assert done.state == InstanceState.STOPPED.value
        assert store.get_profile_lock(pid) is None
        assert old_main.poll() is not None
    finally:
        monkeypatch.undo()
        if old_main.poll() is None:
            old_main.kill()
            old_main.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r14_job_query_and_terminate_api_failure_holds_stopping_and_profile_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R14-P1-3: TerminateJobObject & QueryInformationJobObject failures must hold STOPPING & lock."""
    import rbp_worker.win32_utils as w32_mod
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 Job Object API failure check is Windows-only")

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    iid = _uid()
    pid = _uid()
    udd = tmp_path / "profiles" / pid / iid
    udd.mkdir(parents=True, exist_ok=True)
    job = Win32JobObject(name=f"Local\\rbp-job-{iid}", inheritable=False)
    try:
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.EPHEMERAL.value,
            user_data_dir=str(udd),
            lock_instance_id=iid,
        )
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.EPHEMERAL.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=None,
                process_create_time=None,
                exe_path=str(sys.executable),
                user_data_dir=str(udd),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=None,
                browser_ws_path=None,
                log_path=str(settings.logs_dir / "r14-job-fail.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )

        real_k32 = w32_mod._kernel32()

        class _FailingJobKernel32:
            def __getattr__(self, name: str) -> Any:
                return getattr(real_k32, name)

            def TerminateJobObject(self, _h: Any, _code: Any) -> int:
                return 0

            def QueryInformationJobObject(self, *_args: Any) -> int:
                return 0

            def GetLastError(self) -> int:
                return 5  # ERROR_ACCESS_DENIED

        monkeypatch.setattr(w32_mod, "_kernel32", lambda: _FailingJobKernel32())
        assert job.terminate() is False
        assert job.active_pids_verified() == ([], False)

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        mgr._jobs[iid] = job

        with pytest.raises(InstanceError, match="failed stop verification"):
            await mgr.stop_instance(iid, reason="test_job_api_failure")

        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.cleanup_pending is True
        assert store.get_profile_lock(pid) == iid
    finally:
        monkeypatch.undo()
        job.close()
        store.close()


@pytest.mark.asyncio
async def test_r14_reattach_assigns_children_and_crash_cleanup_kills_grandchildren(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
) -> None:
    """R14-P1-4: Reattach must assign existing children into new Job; crash cleanup kills grandchildren."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 Job child reattach check is Windows-only")

    base_python = psutil.Process(os.getpid()).exe()
    iid = _uid()
    pid = _uid()
    udir = tmp_path / "profiles" / pid
    udir.mkdir(parents=True, exist_ok=True)
    trigger_file = tmp_path / "spawn_gc.flag"
    gc_pid_file = tmp_path / "gc.pid"

    child_code = (
        f"import pathlib, subprocess, sys, time; "
        f"trig = pathlib.Path(r'{trigger_file}'); "
        f"out = pathlib.Path(r'{gc_pid_file}'); "
        f"gc = None; "
        f"end = time.monotonic() + 30; "
        f"exec('''while time.monotonic() < end:\n"
        f"    if gc is None and trig.exists():\n"
        f"        gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"        out.write_text(str(gc.pid), encoding='utf-8')\n"
        f"    time.sleep(0.05)\n''')"
    )
    parent_code = (
        f"import subprocess, sys, time; "
        f"c = subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        f"time.sleep(30)"
    )
    parent_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", parent_code, f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    child_pid: int | None = None
    gc_pid: int | None = None
    try:
        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            children = psutil.Process(parent_proc.pid).children(recursive=False)
            if children:
                child_pid = children[0].pid
                break
            await asyncio.sleep(0.05)
        assert child_pid is not None

        parent_ctime = psutil.Process(parent_proc.pid).create_time()
        child_ctime = psutil.Process(child_pid).create_time()
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=parent_proc.pid,
                process_create_time=parent_ctime,
                exe_path=base_python,
                user_data_dir=str(udir),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r14-reattach",
                log_path=str(settings.logs_dir / "r14-reattach.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
                tracked_pids={parent_proc.pid: parent_ctime, child_pid: child_ctime},
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        ws_url = f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r14-reattach"
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(
            im_mod,
            "fetch_json_version",
            lambda _p, **_kw: asyncio.sleep(0, result={"webSocketDebuggerUrl": ws_url}),
        )

        async def _cdp_ok(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"product": "Chrome/157"}

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        recovered = await mgr.recover_on_startup()
        assert len(recovered) == 1 and recovered[0].instance_id == iid

        # Both parent AND pre-existing child must be assigned into the newly created Job Object
        reattached_job = mgr._jobs.get(iid)
        assert reattached_job is not None
        active_set = set(reattached_job.active_pids())
        assert parent_proc.pid in active_set
        assert child_pid in active_set

        # Now child spawns a grandchild after recovery, then parent crashes
        await asyncio.to_thread(trigger_file.write_text, "go", "utf-8")
        gc_deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < gc_deadline:
            if await asyncio.to_thread(gc_pid_file.exists):
                txt = (await asyncio.to_thread(gc_pid_file.read_text, "utf-8")).strip()
                if txt.isdigit():
                    gc_pid = int(txt)
                    break
            await asyncio.sleep(0.05)
        assert gc_pid is not None
        assert gc_pid in set(reattached_job.active_pids())

        # Simulate main process crash -> health probe cleans up child AND grandchild before STOPPED
        parent_proc.kill()
        parent_proc.wait(timeout=3)
        await mgr.probe_health_once()

        done = store.get_instance(iid)
        assert done is not None
        assert done.state == InstanceState.STOPPED.value
        assert store.get_profile_lock(pid) is None
        with contextlib.suppress(psutil.NoSuchProcess):
            assert not psutil.Process(child_pid).is_running()
        with contextlib.suppress(psutil.NoSuchProcess):
            assert not psutil.Process(gc_pid).is_running()
    finally:
        monkeypatch.undo()
        for p_kill in (gc_pid, child_pid):
            if p_kill is not None:
                kill_process_tree(p_kill)
        if parent_proc.poll() is None:
            parent_proc.kill()
            parent_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r15_pid_reuse_during_cdp_probe_does_not_assign_or_recover(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
) -> None:
    """R15-P1-1: PID reused during CDP probe must not be assigned to Job Object or recovered."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 handle-verified Job assignment check is Windows-only")

    base_python = psutil.Process(os.getpid()).exe()
    iid = _uid()
    pid = _uid()
    udir = tmp_path / "profiles" / pid
    udir.mkdir(parents=True, exist_ok=True)
    orig_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)", f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    unrelated_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    direct_job = Win32JobObject(name=f"Local\\rbp-job-direct-{iid}", inheritable=False)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        orig_ctime = psutil.Process(orig_proc.pid).create_time()
        unrelated_ctime = psutil.Process(unrelated_proc.pid).create_time()
        assert abs(orig_ctime - unrelated_ctime) > 1e-4

        # 1) Direct handle-level check: wrong expected_create_time MUST reject assignment
        assert direct_job.assign_pid(unrelated_proc.pid, expected_create_time=orig_ctime - 5.0) is False
        assert unrelated_proc.pid not in direct_job.active_pids()

        # 2) Full recovery simulation: PID identity changes while awaiting CDP probe
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=orig_proc.pid,
                process_create_time=orig_ctime,
                exe_path=base_python,
                user_data_dir=str(udir),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r15-reuse",
                log_path=str(settings.logs_dir / "r15-reuse.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        reused_state = {"reused": False}
        orig_psutil_process = psutil.Process

        class _ReusedProcessProxy:
            def __init__(self, target_pid: int) -> None:
                self._inner = orig_psutil_process(
                    unrelated_proc.pid
                    if (reused_state["reused"] and target_pid == orig_proc.pid)
                    else target_pid
                )
                self.pid = target_pid

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        assigned_calls: list[int] = []
        orig_assign = Win32JobObject.assign_pid

        def _spy_assign(
            self_job: Win32JobObject, target_pid: int, *, expected_create_time: float | None = None
        ) -> bool:
            assigned_calls.append(target_pid)
            return orig_assign(self_job, target_pid, expected_create_time=expected_create_time)

        ws_url = f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r15-reuse"

        async def _fake_fetch_json(_port: int, **_kw: Any) -> dict[str, Any]:
            # Simulate orig_proc exiting and its PID being reused by unrelated_proc during CDP wait
            reused_state["reused"] = True
            return {"webSocketDebuggerUrl": ws_url}

        async def _cdp_ok(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"product": "Chrome/157"}

        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(Win32JobObject, "assign_pid", _spy_assign)
        monkeypatch.setattr(im_mod, "fetch_json_version", _fake_fetch_json)
        monkeypatch.setattr(im_mod.psutil, "Process", _ReusedProcessProxy)

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        assert assigned_calls == []
        assert unrelated_proc.poll() is None
    finally:
        monkeypatch.undo()
        direct_job.close()
        for p in (orig_proc, unrelated_proc):
            if p.poll() is None:
                p.kill()
                p.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r15_new_job_query_failure_preserves_handle_and_holds_stopping_and_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
) -> None:
    """R15-P1-2: Post-assign query failure on new Job Object must keep handle and hold STOPPING/lock."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 Job Object query failure check is Windows-only")

    base_python = psutil.Process(os.getpid()).exe()
    iid = _uid()
    pid = _uid()
    udir = tmp_path / "profiles" / pid
    udir.mkdir(parents=True, exist_ok=True)
    live_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)", f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    mgr: InstanceManager | None = None
    try:
        ctime = psutil.Process(live_proc.pid).create_time()
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=live_proc.pid,
                process_create_time=ctime,
                exe_path=base_python,
                user_data_dir=str(udir),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r15-job-query",
                log_path=str(settings.logs_dir / "r15-job-query.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        query_calls = {"n": 0}
        orig_verified = Win32JobObject.active_pids_verified

        def _flaky_verified(self_job: Win32JobObject) -> tuple[list[int], bool]:
            query_calls["n"] += 1
            if query_calls["n"] == 1:
                return orig_verified(self_job)
            # Fail post-assign query and subsequent cleanup queries
            self_job.last_query_ok = False
            return [], False

        ws_url = f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r15-job-query"
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(Win32JobObject, "active_pids_verified", _flaky_verified)
        monkeypatch.setattr(
            im_mod,
            "fetch_json_version",
            lambda _p, **_kw: asyncio.sleep(0, result={"webSocketDebuggerUrl": ws_url}),
        )

        async def _cdp_ok(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"product": "Chrome/157"}

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        # New Job handle MUST be retained for cleanup verification, not closed
        kept_job = mgr._jobs.get(iid)
        assert kept_job is not None
        assert kept_job.handle is not None
        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.cleanup_pending is True
        assert store.get_profile_lock(pid) == iid
    finally:
        monkeypatch.undo()
        if mgr is not None:
            mgr._close_job_tracking(iid)
        if live_proc.poll() is None:
            live_proc.kill()
            live_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r15_stale_create_time_updated_when_new_child_reuses_old_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R15-P1-3: Newly discovered verified child reusing an old PID must overwrite stale create_time."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    base_python = psutil.Process(os.getpid()).exe()
    iid = _uid()
    pid = _uid()
    udir = tmp_path / "profiles" / pid / iid
    udir.mkdir(parents=True, exist_ok=True)
    reused_child = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)", f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        real_child_ctime = psutil.Process(reused_child.pid).create_time()
        stale_ctime = real_child_ctime - 120.0
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.EPHEMERAL.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=999991,  # exited main PID
                process_create_time=stale_ctime - 10.0,
                exe_path=base_python,
                user_data_dir=str(udir),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=None,
                browser_ws_path=None,
                log_path=str(settings.logs_dir / "r15-stale-ctime.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
                tracked_pids={reused_child.pid: stale_ctime},
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.EPHEMERAL.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        # Pass 1: block kill -> recovery scan MUST update stale create_time and hold STOPPING + lock
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(im_mod, "kill_pid_map", lambda *_a, **_kw: [])
        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        await mgr.recover_on_startup()
        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.cleanup_pending is True
        assert store.get_profile_lock(pid) == iid
        assert abs((held.tracked_pids.get(reused_child.pid) or 0.0) - real_child_ctime) <= 1e-6
        assert reused_child.poll() is None

        # Pass 2: reset tracked_pids to stale again and test stop_instance (_expand_tracked_descendants)
        held.tracked_pids = {reused_child.pid: stale_ctime}
        store.upsert_instance(held)
        mgr._tracked_pids[iid] = {reused_child.pid: stale_ctime}
        with pytest.raises(InstanceError, match="failed stop verification"):
            await mgr.stop_instance(iid, reason="r15_stop_stale_ctime")
        assert reused_child.poll() is None
        assert abs((mgr._tracked_pids[iid].get(reused_child.pid) or 0.0) - real_child_ctime) <= 1e-6

        # Pass 3: unblock kill -> stop_instance kills reused_child and cleanly unlocks
        monkeypatch.undo()
        done = await mgr.stop_instance(iid, reason="r15_stop_final")
        assert done is not None
        assert done.state == InstanceState.STOPPED.value
        assert store.get_profile_lock(pid) is None
        assert reused_child.poll() is not None
    finally:
        monkeypatch.undo()
        if reused_child.poll() is None:
            reused_child.kill()
            reused_child.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r15_child_assign_failure_blocks_recovery_and_cleans_up_or_holds_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
) -> None:
    """R15-P1-4: If any discovered child fails Job Object assignment, instance must NOT be recovered."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 Job child assignment check is Windows-only")

    base_python = psutil.Process(os.getpid()).exe()
    iid = _uid()
    pid = _uid()
    udir = tmp_path / "profiles" / pid
    udir.mkdir(parents=True, exist_ok=True)
    parent_code = (
        "import subprocess, sys, time; "
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "time.sleep(30)"
    )
    parent_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", parent_code, f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    child_pid: int | None = None
    try:
        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            children = psutil.Process(parent_proc.pid).children(recursive=False)
            if children:
                child_pid = children[0].pid
                break
            await asyncio.sleep(0.05)
        assert child_pid is not None

        parent_ctime = psutil.Process(parent_proc.pid).create_time()
        child_ctime = psutil.Process(child_pid).create_time()
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=parent_proc.pid,
                process_create_time=parent_ctime,
                exe_path=base_python,
                user_data_dir=str(udir),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r15-child-assign",
                log_path=str(settings.logs_dir / "r15-child-assign.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
                tracked_pids={parent_proc.pid: parent_ctime, child_pid: child_ctime},
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        orig_assign = Win32JobObject.assign_pid

        def _fail_child_assign(
            self_job: Win32JobObject, target_pid: int, *, expected_create_time: float | None = None
        ) -> bool:
            if target_pid == child_pid:
                return False
            return orig_assign(self_job, target_pid, expected_create_time=expected_create_time)

        ws_url = f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r15-child-assign"
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(Win32JobObject, "assign_pid", _fail_child_assign)
        monkeypatch.setattr(
            im_mod,
            "fetch_json_version",
            lambda _p, **_kw: asyncio.sleep(0, result={"webSocketDebuggerUrl": ws_url}),
        )

        async def _cdp_ok(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"product": "Chrome/157"}

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        row_after = store.get_instance(iid)
        assert row_after is not None
        assert row_after.state == InstanceState.STOPPED.value
        assert row_after.last_error == "recovery_verification_failed"
        assert store.get_profile_lock(pid) is None
        assert parent_proc.poll() is not None
        with contextlib.suppress(psutil.NoSuchProcess):
            assert not psutil.Process(child_pid).is_running()
    finally:
        monkeypatch.undo()
        if child_pid is not None:
            kill_process_tree(child_pid)
        if parent_proc.poll() is None:
            parent_proc.kill()
            parent_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r16_backfill_create_time_uses_initial_verified_value_not_reused_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
) -> None:
    """R16-P1-1: Backfilling missing process_create_time must reuse initial verified create_time."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 handle-verified recovery check is Windows-only")

    base_python = psutil.Process(os.getpid()).exe()
    iid = _uid()
    pid = _uid()
    udir = tmp_path / "profiles" / pid
    udir.mkdir(parents=True, exist_ok=True)
    orig_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)", f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    unrelated_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        orig_ctime = psutil.Process(orig_proc.pid).create_time()
        unrelated_ctime = psutil.Process(unrelated_proc.pid).create_time()
        assert abs(orig_ctime - unrelated_ctime) > 1e-4

        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=orig_proc.pid,
                process_create_time=None,  # legacy record missing create_time
                exe_path=base_python,
                user_data_dir=str(udir),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r16-backfill",
                log_path=str(settings.logs_dir / "r16-backfill.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        # After initial identity inspection reads orig_proc's cmdline, simulate PID reuse by
        # unrelated_proc before create_time backfill / CDP probe / Job Object assignment.
        reused_state = {"reused": False}
        orig_psutil_process = psutil.Process

        class _ReuseAfterInspectProxy:
            def __init__(self, target_pid: int) -> None:
                actual_pid = (
                    unrelated_proc.pid
                    if (reused_state["reused"] and target_pid == orig_proc.pid)
                    else target_pid
                )
                self._inner = orig_psutil_process(actual_pid)
                self.pid = target_pid

            def cmdline(self) -> list[str]:
                res = self._inner.cmdline()
                if self.pid == orig_proc.pid and not reused_state["reused"]:
                    reused_state["reused"] = True
                return res

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        assigned_calls: list[int] = []
        orig_assign = Win32JobObject.assign_pid

        def _spy_assign(
            self_job: Win32JobObject, target_pid: int, *, expected_create_time: float | None = None
        ) -> bool:
            assigned_calls.append(target_pid)
            return orig_assign(self_job, target_pid, expected_create_time=expected_create_time)

        ws_url = f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r16-backfill"
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(Win32JobObject, "assign_pid", _spy_assign)
        monkeypatch.setattr(
            im_mod,
            "fetch_json_version",
            lambda _p, **_kw: asyncio.sleep(0, result={"webSocketDebuggerUrl": ws_url}),
        )
        monkeypatch.setattr(im_mod.psutil, "Process", _ReuseAfterInspectProxy)

        async def _cdp_ok(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"product": "Chrome/157"}

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        assert assigned_calls == []
        saved = store.get_instance(iid)
        assert saved is not None
        assert saved.process_create_time is not None
        assert abs(saved.process_create_time - orig_ctime) <= 1e-6
        assert unrelated_proc.poll() is None
    finally:
        monkeypatch.undo()
        for p in (orig_proc, unrelated_proc):
            if p.poll() is None:
                p.kill()
                p.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r16_job_member_pid_reuse_does_not_record_or_kill_unrelated_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R16-P1-2: active_pid_times must verify IsProcessInJob + GetProcessTimes on the same handle."""
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 IsProcessInJob check is Windows-only")

    base_python = psutil.Process(os.getpid()).exe()
    unrelated_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    iid = _uid()
    job = Win32JobObject(name=f"Local\\rbp-job-{iid}", inheritable=False)
    try:
        stale_ctime = psutil.Process(unrelated_proc.pid).create_time() - 99.0
        # Simulate stale Job Object snapshot containing a PID now reused by unrelated_proc
        monkeypatch.setattr(job, "active_pids", lambda: [unrelated_proc.pid])

        pid_times, query_ok = job.active_pid_times()
        assert query_ok is True
        assert unrelated_proc.pid not in pid_times

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        mgr._tracked_pids[iid] = {unrelated_proc.pid: stale_ctime}
        tracked = mgr._capture_tree_pids(iid, None, job, persist=False)
        # Stale create_time must NOT be overwritten with unrelated_proc's create_time
        assert tracked[unrelated_proc.pid] == stale_ctime
        assert unrelated_proc.poll() is None
    finally:
        monkeypatch.undo()
        job.close()
        if unrelated_proc.poll() is None:
            unrelated_proc.kill()
            unrelated_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r16_incomplete_child_enum_or_unverified_tracked_child_blocks_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
) -> None:
    """R16-P1-3: Incomplete child enumeration or live tracked child with ctime=None blocks recovery."""
    import rbp_worker.instance_manager as im_mod
    import rbp_worker.win32_utils as w32_mod
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 recovery tree verification check is Windows-only")

    base_python = psutil.Process(os.getpid()).exe()
    udir_a = tmp_path / "profiles" / "r16-a"
    udir_b = tmp_path / "profiles" / "r16-b"
    udir_a.mkdir(parents=True, exist_ok=True)
    udir_b.mkdir(parents=True, exist_ok=True)
    main_a = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)", f"--user-data-dir={udir_a}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    main_b = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)", f"--user-data-dir={udir_b}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    orphan_child_b = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=4,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        iid_a, pid_a = _uid(), _uid()
        iid_b, pid_b = _uid(), _uid()
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid_a,
                profile_id=pid_a,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=main_a.pid,
                process_create_time=psutil.Process(main_a.pid).create_time(),
                exe_path=base_python,
                user_data_dir=str(udir_a),
                downloads_dir=str(settings.downloads_dir / iid_a),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r16-enum-a",
                log_path=str(settings.logs_dir / "r16-a.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid_a,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir_a),
            lock_instance_id=iid_a,
        )
        store.upsert_instance(
            InstanceRow(
                instance_id=iid_b,
                profile_id=pid_b,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=main_b.pid,
                process_create_time=psutil.Process(main_b.pid).create_time(),
                exe_path=base_python,
                user_data_dir=str(udir_b),
                downloads_dir=str(settings.downloads_dir / iid_b),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r16-enum-b",
                log_path=str(settings.logs_dir / "r16-b.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
                tracked_pids={orphan_child_b.pid: None},
            )
        )
        store.upsert_profile_lock(
            profile_id=pid_b,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir_b),
            lock_instance_id=iid_b,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        orig_children = w32_mod.psutil.Process.children

        def _deny_children_for_a(self_proc: psutil.Process, recursive: bool = False) -> list[psutil.Process]:
            if self_proc.pid == main_a.pid:
                raise psutil.AccessDenied(pid=self_proc.pid)
            return orig_children(self_proc, recursive=recursive)

        ws_urls = [
            f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r16-enum-a",
            f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r16-enum-b",
        ]
        ws_idx = {"i": 0}

        async def _fake_fetch_json_seq(_port: int, **_kw: Any) -> dict[str, Any]:
            url = ws_urls[min(ws_idx["i"], len(ws_urls) - 1)]
            ws_idx["i"] += 1
            return {"webSocketDebuggerUrl": url}

        async def _cdp_ok(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"product": "Chrome/157"}

        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(w32_mod.psutil.Process, "children", _deny_children_for_a)
        monkeypatch.setattr(im_mod, "fetch_json_version", _fake_fetch_json_seq)

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        recovered = await mgr.recover_on_startup()
        assert recovered == []

        row_a = store.get_instance(iid_a)
        assert row_a is not None
        assert row_a.state == InstanceState.STOPPING.value
        assert row_a.last_error == "recovery_tree_unverified"
        assert row_a.cleanup_pending is True
        assert store.get_profile_lock(pid_a) == iid_a

        row_b = store.get_instance(iid_b)
        assert row_b is not None
        assert row_b.state == InstanceState.STOPPING.value
        assert row_b.last_error == "recovery_tree_unverified"
        assert row_b.cleanup_pending is True
        assert store.get_profile_lock(pid_b) == iid_b
    finally:
        monkeypatch.undo()
        for p in (main_a, main_b, orphan_child_b):
            if p.poll() is None:
                p.kill()
                p.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r16_open_job_access_denied_holds_stopping_and_profile_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R16-P1-4: OpenJobObjectW returning ERROR_ACCESS_DENIED must hold STOPPING & profile lock."""
    import rbp_worker.win32_utils as w32_mod
    from rbp_worker.win32_utils import Win32JobObject

    if sys.platform != "win32":
        pytest.skip("Win32 OpenJobObjectW access-denied check is Windows-only")

    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(sys.executable),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    iid = _uid()
    pid = _uid()
    udir = tmp_path / "profiles" / pid / iid
    udir.mkdir(parents=True, exist_ok=True)
    try:
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.EPHEMERAL.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=999993,  # exited main PID
                process_create_time=1700000000.0,
                exe_path=str(sys.executable),
                user_data_dir=str(udir),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=None,
                browser_ws_path=None,
                log_path=str(settings.logs_dir / "r16-open-denied.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.EPHEMERAL.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        real_k32 = w32_mod._kernel32()

        class _AccessDeniedOpenJobKernel32:
            def __getattr__(self, name: str) -> Any:
                return getattr(real_k32, name)

            def OpenJobObjectW(self, *_args: Any) -> int:
                return 0

            def GetLastError(self) -> int:
                return 5  # ERROR_ACCESS_DENIED

        monkeypatch.setattr(w32_mod, "_kernel32", lambda: _AccessDeniedOpenJobKernel32())
        job_obj, open_unverified = Win32JobObject.open_existing_verified(f"Local\\rbp-job-{iid}")
        assert job_obj is None
        assert open_unverified is True

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.cleanup_pending is True
        assert store.get_profile_lock(pid) == iid
    finally:
        monkeypatch.undo()
        store.close()


@pytest.mark.asyncio
async def test_r16_cft_path_switch_does_not_recover_old_version_chrome_as_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
) -> None:
    """R16-P2: After switching chrome_path, old-version Chrome must NOT recover as READY."""
    import rbp_worker.instance_manager as im_mod
    from rbp_worker.win32_utils import Win32JobObject

    base_python = psutil.Process(os.getpid()).exe()
    iid = _uid()
    pid = _uid()
    udir = tmp_path / "profiles" / pid
    udir.mkdir(parents=True, exist_ok=True)
    old_chrome = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(30)", f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=REAL_CFT_EXE,  # configured path switched away from base_python
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        old_ctime = psutil.Process(old_chrome.pid).create_time()
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=old_chrome.pid,
                process_create_time=old_ctime,
                exe_path=base_python,
                user_data_dir=str(udir),
                downloads_dir=str(settings.downloads_dir / iid),
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r16-cft-upgrade",
                log_path=str(settings.logs_dir / "r16-cft-upgrade.log"),
                last_error=None,
                last_exit_code=None,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        ws_url = f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r16-cft-upgrade"
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(
            im_mod,
            "fetch_json_version",
            lambda _p, **_kw: asyncio.sleep(0, result={"webSocketDebuggerUrl": ws_url}),
        )

        async def _cdp_ok(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"product": "Chrome/157"}

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        recovered = await mgr.recover_on_startup()
        # Old-version Chrome MUST NOT be recovered as READY; it must be terminated & finalized
        assert recovered == []
        done = store.get_instance(iid)
        assert done is not None
        assert done.state == InstanceState.STOPPED.value
        assert done.last_error == "recovery_verification_failed"
        assert store.get_profile_lock(pid) is None
        assert old_chrome.poll() is not None
    finally:
        monkeypatch.undo()
        if old_chrome.poll() is None:
            old_chrome.kill()
            old_chrome.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r17_missing_create_time_cleanup_passes_verified_ctime_and_spares_reused_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R17-P1-1: Cleanup of a legacy row without create_time must pass verified ctime to kill."""
    import rbp_worker.instance_manager as im_mod
    import rbp_worker.win32_utils as w32_mod

    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r17-ctime"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    orig_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(60)", f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    await asyncio.sleep(0.05)
    unrelated_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        orig_ctime = psutil.Process(orig_proc.pid).create_time()
        unrelated_ctime = psutil.Process(unrelated_proc.pid).create_time()
        assert abs(unrelated_ctime - orig_ctime) > 0.01

        iid = "i-r17-ctime"
        pid = "p-r17-ctime"
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=orig_proc.pid,
                process_create_time=None,
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error="legacy_cleanup",
                last_exit_code=None,
                cleanup_pending=True,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )

        real_process_cls = psutil.Process
        reused_state = {"reused": False}

        class _ReuseAfterCanTerminateProxy:
            def __init__(self, p: int) -> None:
                self._p = p
                self.pid = p
                target = unrelated_proc.pid if (p == orig_proc.pid and reused_state["reused"]) else p
                self._inner = real_process_cls(target)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            def is_running(self) -> bool:
                return True

            def cmdline(self) -> list[str]:
                res = self._inner.cmdline()
                if self._p == orig_proc.pid:
                    reused_state["reused"] = True
                return res

        monkeypatch.setattr(im_mod.psutil, "Process", _ReuseAfterCanTerminateProxy)
        monkeypatch.setattr(w32_mod.psutil, "Process", _ReuseAfterCanTerminateProxy)
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        await mgr.probe_health_once()

        # Unrelated process reusing the PID MUST NOT be killed
        assert unrelated_proc.poll() is None
        updated = store.get_instance(iid)
        assert updated is not None
        assert updated.process_create_time is not None
        assert abs(updated.process_create_time - orig_ctime) < 0.001
    finally:
        monkeypatch.undo()
        for proc in (orig_proc, unrelated_proc):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r17_cleanup_retry_preserves_tree_enum_failure_and_holds_profile_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    """R17-P1-2: Cleanup retry must preserve incomplete tree enumeration and keep Profile locked."""
    import rbp_worker.instance_manager as im_mod
    import rbp_worker.win32_utils as w32_mod

    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r17-enum"
    udir.mkdir(parents=True)
    child_pid_file = tmp_path / "r17_child.pid"
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    parent_code = (
        "import pathlib, subprocess, sys, time\n"
        f"c = subprocess.Popen([{base_python!r}, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    parent_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", parent_code, f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid: int | None = None
    try:
        for _ in range(100):
            if child_pid_file.exists():
                break
            await asyncio.sleep(0.05)
        assert child_pid_file.exists()
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert psutil.pid_exists(child_pid)

        parent_ctime = psutil.Process(parent_proc.pid).create_time()
        iid = "i-r17-enum"
        pid = "p-r17-enum"
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=parent_proc.pid,
                process_create_time=parent_ctime,
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r17-enum",
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error=None,
                last_exit_code=None,
                cleanup_pending=False,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        ws_url = f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r17-enum"
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(
            im_mod,
            "fetch_json_version",
            lambda _p, **_kw: asyncio.sleep(0, result={"webSocketDebuggerUrl": ws_url}),
        )

        async def _cdp_ok(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"product": "Chrome/157"}

        orig_children = psutil.Process.children

        def _deny_children(self_proc: psutil.Process, recursive: bool = False) -> list[Any]:
            if self_proc.pid == parent_proc.pid:
                raise psutil.AccessDenied(pid=self_proc.pid)
            return orig_children(self_proc, recursive=recursive)

        monkeypatch.setattr(w32_mod.psutil.Process, "children", _deny_children)

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.cleanup_pending is True
        assert held.last_error == "recovery_tree_unverified"
        assert store.get_profile_lock(pid) is not None

        # Retry #1: children() still fails -> MUST NOT mark STOPPED or release Profile lock
        await mgr.probe_health_once()
        after_retry1 = store.get_instance(iid)
        assert after_retry1 is not None
        assert after_retry1.state == InstanceState.STOPPING.value
        assert after_retry1.cleanup_pending is True
        assert store.get_profile_lock(pid) is not None
        assert psutil.pid_exists(child_pid)

        # Retry #2 (even after parent_proc has exited): MUST STILL hold STOPPING & Profile lock
        await mgr.probe_health_once()
        after_retry2 = store.get_instance(iid)
        assert after_retry2 is not None
        assert after_retry2.state == InstanceState.STOPPING.value
        assert after_retry2.cleanup_pending is True
        assert store.get_profile_lock(pid) is not None
        assert psutil.pid_exists(child_pid)
    finally:
        monkeypatch.undo()
        if child_pid is not None and psutil.pid_exists(child_pid):
            with contextlib.suppress(psutil.Error):
                psutil.Process(child_pid).kill()
        if parent_proc.poll() is None:
            parent_proc.kill()
            parent_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Object only")
async def test_r17_reopened_job_object_used_for_subsequent_exit_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R17-P1-3: Job Object reopened during cleanup loop must be used on subsequent checks."""
    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r17-reopen"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    iid = "i-r17-reopen"
    pid = "p-r17-reopen"
    member_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    job = Win32JobObject(name=f"Local\\rbp-job-{iid}", inheritable=False)
    try:
        assert job.assign_pid(member_proc.pid) is True
        assert member_proc.pid in job.active_pids()

        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=None,
                process_create_time=None,
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error="recovery_job_open_unverified",
                last_exit_code=None,
                cleanup_pending=True,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )

        # Simulate: first open_existing_verified returns AccessDenied (None, True),
        # second open_existing_verified (inside cleanup loop) succeeds and returns `job`,
        # while `job.terminate()` fails so `member_proc` stays alive in `job`.
        open_calls = {"count": 0}

        def _delayed_open(cls: type[Win32JobObject], name: str) -> tuple[Win32JobObject | None, bool]:
            open_calls["count"] += 1
            if open_calls["count"] == 1:
                return None, True
            return job, False

        monkeypatch.setattr(Win32JobObject, "open_existing_verified", classmethod(_delayed_open))
        monkeypatch.setattr(job, "terminate", lambda: False)
        import rbp_worker.instance_manager as im_mod

        monkeypatch.setattr(im_mod, "kill_pid_map", lambda pid_map, timeout=2.0: list(pid_map.keys()))

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        mgr._job_open_unverified.add(iid)
        await mgr.probe_health_once()

        assert open_calls["count"] >= 2
        assert mgr._jobs.get(iid) is job
        assert member_proc.poll() is None
        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.cleanup_pending is True
        assert store.get_profile_lock(pid) is not None
    finally:
        monkeypatch.undo()
        job.close()
        if member_proc.poll() is None:
            member_proc.kill()
            member_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Object only")
async def test_r17_late_child_spawned_during_reattach_binding_must_be_in_job_before_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    """R17-P1-4: Child spawned during reattach binding window must be verified in Job Object."""
    import time

    import rbp_worker.instance_manager as im_mod

    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r17-late-child"
    udir.mkdir(parents=True)
    trigger_file = tmp_path / "spawn_now.flag"
    child_pid_file = tmp_path / "r17_late_child.pid"
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    parent_code = (
        "import pathlib, subprocess, time\n"
        f"trig = pathlib.Path({str(trigger_file)!r})\n"
        "while not trig.exists():\n"
        "    time.sleep(0.02)\n"
        f"c = subprocess.Popen([{base_python!r}, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    parent_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", parent_code, f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    late_child_pid: int | None = None
    try:
        parent_ctime = psutil.Process(parent_proc.pid).create_time()
        iid = "i-r17-late-child"
        pid = "p-r17-late-child"
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=parent_proc.pid,
                process_create_time=parent_ctime,
                cdp_port=unused_tcp_port,
                browser_ws_path="/devtools/browser/r17-late-child",
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error=None,
                last_exit_code=None,
                cleanup_pending=False,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        ws_url = f"ws://127.0.0.1:{unused_tcp_port}/devtools/browser/r17-late-child"
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        monkeypatch.setattr(
            im_mod,
            "fetch_json_version",
            lambda _p, **_kw: asyncio.sleep(0, result={"webSocketDebuggerUrl": ws_url}),
        )

        async def _cdp_ok(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"product": "Chrome/157"}

        orig_assign = Win32JobObject.assign_pid
        spawned_late: dict[str, int | None] = {"pid": None}

        def _spawn_before_parent_assign(
            self_job: Win32JobObject, target_pid: int, *, expected_create_time: float | None = None
        ) -> bool:
            if target_pid == parent_proc.pid and not trigger_file.exists():
                # Spawn late child BEFORE parent enters the Job Object so child is outside Job
                trigger_file.write_text("go", encoding="utf-8")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not child_pid_file.exists():
                    time.sleep(0.02)
                if child_pid_file.exists():
                    spawned_late["pid"] = int(child_pid_file.read_text(encoding="utf-8").strip())
            # Refuse assigning the late child to simulate an unbindable late child
            if spawned_late["pid"] is not None and target_pid == spawned_late["pid"]:
                return False
            return orig_assign(self_job, target_pid, expected_create_time=expected_create_time)

        monkeypatch.setattr(Win32JobObject, "assign_pid", _spawn_before_parent_assign)

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            cdp_version_fn=_cdp_ok,
        )
        recovered = await mgr.recover_on_startup()
        late_child_pid = spawned_late["pid"]
        assert late_child_pid is not None
        # Recovery MUST NOT succeed when late child spawned during binding is outside Job Object
        assert recovered == []
        done = store.get_instance(iid)
        assert done is not None
        assert done.state == InstanceState.STOPPED.value
        assert parent_proc.poll() is not None
        assert not psutil.pid_exists(late_child_pid)
    finally:
        monkeypatch.undo()
        if late_child_pid is not None and psutil.pid_exists(late_child_pid):
            with contextlib.suppress(psutil.Error):
                psutil.Process(late_child_pid).kill()
        if parent_proc.poll() is None:
            parent_proc.kill()
            parent_proc.wait(timeout=3)
        store.close()



@pytest.mark.asyncio
async def test_r18_surviving_child_pid_reuse_does_not_record_or_kill_unrelated_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R18-P1-1: Surviving PIDs from kill_process_tree must carry verified create_time."""
    import rbp_worker.instance_manager as im_mod
    import rbp_worker.win32_utils as w32_mod

    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r18-surv"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    child_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    await asyncio.sleep(0.05)
    unrelated_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        orig_child_ctime = psutil.Process(child_proc.pid).create_time()
        unrelated_ctime = psutil.Process(unrelated_proc.pid).create_time()
        assert abs(unrelated_ctime - orig_child_ctime) > 0.01

        # Simulate child exiting right after kill_process_tree_verified returned its verified ctime,
        # and an unrelated process reusing child_proc.pid.
        child_proc.kill()
        child_proc.wait(timeout=3)

        real_process_cls = psutil.Process

        class _ReusedChildPidProxy:
            def __init__(self, p: int) -> None:
                self.pid = p
                target = unrelated_proc.pid if p == child_proc.pid else p
                self._inner = real_process_cls(target)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        monkeypatch.setattr(im_mod.psutil, "Process", _ReusedChildPidProxy)
        monkeypatch.setattr(w32_mod.psutil, "Process", _ReusedChildPidProxy)
        monkeypatch.setattr(
            im_mod.psutil,
            "pid_exists",
            lambda p: True if p == child_proc.pid else real_process_cls(p).is_running(),
        )

        iid = "i-r18-surv"
        pid = "p-r18-surv"
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=None,
                process_create_time=None,
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error=None,
                last_exit_code=None,
                cleanup_pending=True,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))

        # 1) Verified dict preserves original child create_time (never reads unrelated_ctime)
        mgr._record_surviving_pids(iid, {child_proc.pid: orig_child_ctime})
        assert mgr._tracked_pids[iid][child_proc.pid] == orig_child_ctime
        w32_mod.kill_pid_map(mgr._tracked_pids[iid], timeout=0.5)
        assert unrelated_proc.poll() is None

        # 2) Bare list fallback records None (never reads unrelated_proc.create_time())
        mgr._tracked_pids[iid].clear()
        mgr._record_surviving_pids(iid, [child_proc.pid])
        assert mgr._tracked_pids[iid][child_proc.pid] is None
        w32_mod.kill_pid_map(mgr._tracked_pids[iid], timeout=0.5)
        assert unrelated_proc.poll() is None
    finally:
        monkeypatch.undo()
        for proc in (child_proc, unrelated_proc):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r18_stop_tree_unverified_persists_across_worker_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R18-P1-2: tree_unverified from stop_instance must persist in SQLite across Worker restart."""
    import rbp_worker.win32_utils as w32_mod

    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r18-persist"
    udir.mkdir(parents=True)
    child_pid_file = tmp_path / "r18_child.pid"
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    parent_code = (
        "import pathlib, subprocess, time\n"
        f"c = subprocess.Popen([{base_python!r}, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    parent_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", parent_code, f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid: int | None = None
    try:
        for _ in range(100):
            if child_pid_file.exists():
                break
            await asyncio.sleep(0.05)
        assert child_pid_file.exists()
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert psutil.pid_exists(child_pid)

        parent_ctime = psutil.Process(parent_proc.pid).create_time()
        iid = "i-r18-persist"
        pid = "p-r18-persist"
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=parent_proc.pid,
                process_create_time=parent_ctime,
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error=None,
                last_exit_code=None,
                cleanup_pending=False,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        orig_children = psutil.Process.children

        def _deny_children(self_proc: psutil.Process, recursive: bool = False) -> list[Any]:
            if self_proc.pid == parent_proc.pid:
                raise psutil.AccessDenied(pid=self_proc.pid)
            return orig_children(self_proc, recursive=recursive)

        monkeypatch.setattr(w32_mod.psutil.Process, "children", _deny_children)
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))

        mgr1 = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        with pytest.raises(InstanceError):
            await mgr1.stop_instance(iid)

        after_stop = store.get_instance(iid)
        assert after_stop is not None
        assert after_stop.state == InstanceState.STOPPING.value
        assert after_stop.last_error == "stop_verification_failed"
        assert after_stop.cleanup_pending is True
        assert after_stop.tree_unverified is True
        assert store.get_profile_lock(pid) is not None

        # Simulate parent exiting while child is still alive, then Worker restarts on same OS boot
        if parent_proc.poll() is None:
            parent_proc.kill()
            parent_proc.wait(timeout=3)
        assert psutil.pid_exists(child_pid)

        mgr2 = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        await mgr2.recover_on_startup()

        after_restart = store.get_instance(iid)
        assert after_restart is not None
        assert after_restart.state == InstanceState.STOPPING.value
        assert after_restart.cleanup_pending is True
        assert after_restart.tree_unverified is True
        assert store.get_profile_lock(pid) is not None
        assert psutil.pid_exists(child_pid)
    finally:
        monkeypatch.undo()
        if child_pid is not None and psutil.pid_exists(child_pid):
            with contextlib.suppress(psutil.Error):
                psutil.Process(child_pid).kill()
        if parent_proc.poll() is None:
            parent_proc.kill()
            parent_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Object only")
async def test_r18_unknown_identity_quarantine_retains_job_object_for_later_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R18-P1-3: UNKNOWN identity quarantine must open/retain named Job Object for later cleanup."""
    import rbp_worker.instance_manager as im_mod

    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r18-unknown-job"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    iid = "i-r18-unknown-job"
    pid = "p-r18-unknown-job"
    parent_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(60)", f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    member_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    job = Win32JobObject(name=f"Local\\rbp-job-{iid}", inheritable=False)
    try:
        assert job.assign_pid(member_proc.pid) is True
        parent_ctime = psutil.Process(parent_proc.pid).create_time()
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=parent_proc.pid,
                process_create_time=parent_ctime,
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error=None,
                last_exit_code=None,
                cleanup_pending=False,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()):.6f}")

        orig_exe = psutil.Process.exe
        deny_state = {"deny": True}

        def _deny_parent_exe(self_proc: psutil.Process) -> str:
            if deny_state["deny"] and self_proc.pid == parent_proc.pid:
                raise psutil.AccessDenied(pid=self_proc.pid)
            return orig_exe(self_proc)

        monkeypatch.setattr(im_mod.psutil.Process, "exe", _deny_parent_exe)

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.last_error == "recovery_identity_unverified"
        assert mgr._jobs.get(iid) is not None

        # Main process exits later; member_proc remains alive inside the retained Job Object.
        deny_state["deny"] = False
        parent_proc.kill()
        parent_proc.wait(timeout=3)

        retained_job = mgr._jobs[iid]
        monkeypatch.setattr(retained_job, "terminate", lambda: False)
        monkeypatch.setattr(im_mod, "kill_pid_map", lambda pid_map, timeout=2.0: list(pid_map.keys()))

        await mgr.probe_health_once()
        after_probe = store.get_instance(iid)
        assert after_probe is not None
        assert after_probe.state == InstanceState.STOPPING.value
        assert after_probe.cleanup_pending is True
        assert store.get_profile_lock(pid) is not None
        assert member_proc.poll() is None
    finally:
        monkeypatch.undo()
        if iid in mgr._jobs:
            mgr._jobs.pop(iid).close()
        job.close()
        for proc in (parent_proc, member_proc):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r18_os_reboot_clears_stale_tree_unverified_and_releases_profile_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R18-P2: Confirmed OS reboot must clear stale tree_unverified flag and release Profile lock."""
    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r18-reboot"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        iid = "i-r18-reboot"
        pid = "p-r18-reboot"
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=999999,
                process_create_time=1000.0,
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error="recovery_tree_unverified",
                last_exit_code=None,
                cleanup_pending=True,
                tree_unverified=True,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        # Previous boot_id differs from current OS boot_id -> confirmed Windows reboot
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_id", "win-boot-id:old-boot")
        store.set_metadata("boot_time", f"{float(psutil.boot_time()) - 3600.0:.6f}")

        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            boot_id_detector=lambda: "win-boot-id:new-boot",
        )
        recovered = await mgr.recover_on_startup()
        assert recovered == []
        done = store.get_instance(iid)
        assert done is not None
        assert done.state == InstanceState.STOPPED.value
        assert done.cleanup_pending is False
        assert done.tree_unverified is False
        assert store.get_profile_lock(pid) is None
    finally:
        monkeypatch.undo()
        store.close()



@pytest.mark.asyncio
async def test_r19_main_exit_before_enum_or_kill_enum_error_preserves_tree_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R19-P1-1: Main exit before enum must not clear tree_unverified; kill enum error must set it."""
    import rbp_worker.instance_manager as im_mod
    import rbp_worker.win32_utils as w32_mod

    base_python = psutil.Process(os.getpid()).exe()
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=4,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    # Sub-case A: main process exits AFTER identity verification, BEFORE capture_process_tree_verified
    udir_a = tmp_path / "profiles" / "p-r19-exit-race"
    udir_a.mkdir(parents=True)
    child_a_file = tmp_path / "r19_child_a.pid"
    parent_a_code = (
        "import pathlib, subprocess, time\n"
        f"c = subprocess.Popen([{base_python!r}, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(child_a_file)!r}).write_text(str(c.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    parent_a = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", parent_a_code, f"--user-data-dir={udir_a}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    # Sub-case B: capture succeeds initially, then children() fails inside kill_process_tree_with_status
    udir_b = tmp_path / "profiles" / "p-r19-kill-enum"
    udir_b.mkdir(parents=True)
    child_b_file = tmp_path / "r19_child_b.pid"
    parent_b_code = (
        "import pathlib, subprocess, time\n"
        f"c = subprocess.Popen([{base_python!r}, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(child_b_file)!r}).write_text(str(c.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    parent_b = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", parent_b_code, f"--user-data-dir={udir_b}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_a_pid: int | None = None
    child_b_pid: int | None = None
    try:
        for _ in range(100):
            if child_a_file.exists() and child_b_file.exists():
                break
            await asyncio.sleep(0.05)
        assert child_a_file.exists() and child_b_file.exists()
        child_a_pid = int(child_a_file.read_text(encoding="utf-8").strip())
        child_b_pid = int(child_b_file.read_text(encoding="utf-8").strip())

        now = datetime.now(UTC).isoformat()
        # Seed Case A with persisted tree_unverified=True
        iid_a = "i-r19-exit-race"
        pid_a = "p-r19-exit-race"
        store.upsert_instance(
            InstanceRow(
                instance_id=iid_a,
                profile_id=pid_a,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=parent_a.pid,
                process_create_time=psutil.Process(parent_a.pid).create_time(),
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir_a),
                downloads_dir=str(tmp_path / "downloads" / iid_a),
                log_path=str(tmp_path / "logs" / f"{iid_a}.log"),
                exe_path=base_python,
                last_error="stop_verification_failed",
                last_exit_code=None,
                cleanup_pending=True,
                tree_unverified=True,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid_a,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir_a),
            lock_instance_id=iid_a,
        )

        # Seed Case B as READY (tree_unverified=False initially)
        iid_b = "i-r19-kill-enum"
        pid_b = "p-r19-kill-enum"
        store.upsert_instance(
            InstanceRow(
                instance_id=iid_b,
                profile_id=pid_b,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=parent_b.pid,
                process_create_time=psutil.Process(parent_b.pid).create_time(),
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir_b),
                downloads_dir=str(tmp_path / "downloads" / iid_b),
                log_path=str(tmp_path / "logs" / f"{iid_b}.log"),
                exe_path=base_python,
                last_error=None,
                last_exit_code=None,
                cleanup_pending=False,
                tree_unverified=False,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid_b,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir_b),
            lock_instance_id=iid_b,
        )

        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))

        # Case A: kill parent_a right before capture_process_tree_verified runs
        orig_cap = im_mod.capture_process_tree_verified

        def _kill_a_before_cap(
            target_pid: int, *, expected_create_time: float | None = None
        ) -> tuple[dict[int, float | None], bool]:
            if target_pid == parent_a.pid and parent_a.poll() is None:
                parent_a.kill()
                parent_a.wait(timeout=3)
            return orig_cap(target_pid, expected_create_time=expected_create_time)

        monkeypatch.setattr(im_mod, "capture_process_tree_verified", _kill_a_before_cap)

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        await mgr.probe_health_once()

        row_a = store.get_instance(iid_a)
        assert row_a is not None
        assert row_a.state == InstanceState.STOPPING.value
        assert row_a.cleanup_pending is True
        assert row_a.tree_unverified is True
        assert store.get_profile_lock(pid_a) is not None
        assert psutil.pid_exists(child_a_pid)

        # Case B: initial capture returns only parent_b (no child yet), then children() raises
        # AccessDenied inside kill_process_tree_with_status
        mgr_b = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        # Clear any tracked_pids from Case A's probe_health_once so child_b is unknown before kill
        row_b_reset = store.get_instance(iid_b)
        assert row_b_reset is not None
        row_b_reset.tracked_pids = {}
        store.upsert_instance(row_b_reset)
        monkeypatch.setattr(
            im_mod,
            "capture_process_tree_verified",
            lambda p, *, expected_create_time=None: (
                ({p: expected_create_time}, True) if p == parent_b.pid else orig_cap(p)
            ),
        )
        orig_children = psutil.Process.children

        def _deny_children_for_b(self_proc: psutil.Process, recursive: bool = False) -> list[Any]:
            if self_proc.pid == parent_b.pid:
                raise psutil.AccessDenied(pid=self_proc.pid)
            return orig_children(self_proc, recursive=recursive)

        monkeypatch.setattr(w32_mod.psutil.Process, "children", _deny_children_for_b)

        with pytest.raises(InstanceError):
            await mgr_b.stop_instance(iid_b)

        row_b = store.get_instance(iid_b)
        assert row_b is not None
        assert row_b.state == InstanceState.STOPPING.value
        assert row_b.cleanup_pending is True
        assert row_b.tree_unverified is True
        assert store.get_profile_lock(pid_b) is not None
        assert psutil.pid_exists(child_b_pid)
    finally:
        monkeypatch.undo()
        for cpid in (child_a_pid, child_b_pid):
            if cpid is not None and psutil.pid_exists(cpid):
                with contextlib.suppress(psutil.Error):
                    psutil.Process(cpid).kill()
        for proc in (parent_a, parent_b):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r19_clock_adjustment_not_treated_as_os_reboot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R19-P1-2: Wall-clock/NTP adjustment shifting boot_time() must NOT be treated as OS reboot."""
    import rbp_worker.instance_manager as im_mod

    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r19-ntp"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        iid = "i-r19-ntp"
        pid = "p-r19-ntp"
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=999998,
                process_create_time=1000.0,
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error="stop_verification_failed",
                last_exit_code=None,
                cleanup_pending=True,
                tree_unverified=True,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        orig_boot = float(psutil.boot_time())
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_id", "win-boot-id:same-boot")
        store.set_metadata("boot_time", f"{orig_boot:.6f}")

        # Simulate NTP clock step of +60s while OS boot_id is unchanged
        monkeypatch.setattr(im_mod.psutil, "boot_time", lambda: orig_boot + 60.0)
        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))

        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            boot_id_detector=lambda: "win-boot-id:same-boot",
        )
        await mgr.recover_on_startup()

        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.cleanup_pending is True
        assert held.tree_unverified is True
        assert store.get_profile_lock(pid) is not None
    finally:
        monkeypatch.undo()
        store.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Object only")
async def test_r19_job_open_denied_then_name_disappears_still_holds_stopping_and_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R19-P1-3: After AccessDenied on named Job, name vanishing must NOT clear unverified state."""
    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r19-job-vanish"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    iid = "i-r19-job-vanish"
    pid = "p-r19-job-vanish"
    member_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Create real named Job Object WITHOUT kill-on-close, assign member_proc
    job = Win32JobObject(name=f"Local\\rbp-job-{iid}", inheritable=False)
    try:
        assert job.assign_pid(member_proc.pid) is True

        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=None,
                process_create_time=None,
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error="recovery_job_open_unverified",
                last_exit_code=None,
                cleanup_pending=True,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )

        # Call 1: AccessDenied -> (None, True)
        # Then close last handle to `job` so its kernel name vanishes and real open_existing_verified
        # returns (None, False) (ERROR_FILE_NOT_FOUND) while member_proc is STILL ALIVE!
        orig_open_verified = Win32JobObject.open_existing_verified
        call_num = {"n": 0}

        def _denied_then_real_gone(
            cls: type[Win32JobObject], name: str
        ) -> tuple[Win32JobObject | None, bool]:
            call_num["n"] += 1
            if call_num["n"] == 1:
                return None, True
            return orig_open_verified(name)

        monkeypatch.setattr(
            Win32JobObject, "open_existing_verified", classmethod(_denied_then_real_gone)
        )

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        # First attempt sees AccessDenied and marks _job_open_unverified
        assert mgr._attach_existing_job_if_present(iid) is None
        assert iid in mgr._job_open_unverified

        # Close last handle -> name disappears in Windows Object Manager, member_proc stays alive
        job.close()
        assert member_proc.poll() is None

        # Cleanup retry MUST NOT clear _job_open_unverified on ERROR_FILE_NOT_FOUND
        await mgr.probe_health_once()
        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.cleanup_pending is True
        assert iid in mgr._job_open_unverified
        assert store.get_profile_lock(pid) is not None
        assert member_proc.poll() is None
    finally:
        monkeypatch.undo()
        job.close()
        if member_proc.poll() is None:
            member_proc.kill()
            member_proc.wait(timeout=3)
        store.close()


@pytest.mark.asyncio
async def test_r19_legacy_sqlite_migration_marks_pending_cleanup_as_tree_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R19-P1-4: Upgrading legacy SQLite DB without tree_unverified must mark pending rows unverified."""
    import sqlite3

    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r19-legacy-db"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()

    # Create a legacy SQLite DB WITHOUT the `tree_unverified` column
    iid = "i-r19-legacy-db"
    pid = "p-r19-legacy-db"
    now = datetime.now(UTC).isoformat()
    conn = sqlite3.connect(str(settings.db_path))
    with conn:
        conn.executescript(
            """
            CREATE TABLE runtime_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE profiles (
                profile_id TEXT PRIMARY KEY, mode TEXT NOT NULL,
                user_data_dir TEXT NOT NULL, lock_instance_id TEXT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE instances (
                instance_id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, profile_mode TEXT NOT NULL,
                state TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 1,
                fenced_epoch INTEGER NOT NULL DEFAULT 0, lease_epoch INTEGER NOT NULL DEFAULT 0,
                pid INTEGER NULL, process_create_time REAL NULL, exe_path TEXT NULL,
                user_data_dir TEXT NOT NULL, downloads_dir TEXT NOT NULL,
                cdp_port INTEGER NULL, browser_ws_path TEXT NULL, log_path TEXT NULL,
                last_error TEXT NULL, last_exit_code INTEGER NULL,
                cleanup_pending INTEGER NOT NULL DEFAULT 0,
                tracked_pids_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, stopped_at TEXT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO instances (
                instance_id, profile_id, profile_mode, state, generation, fenced_epoch, lease_epoch,
                pid, process_create_time, exe_path, user_data_dir, downloads_dir,
                cdp_port, browser_ws_path, log_path, last_error, last_exit_code,
                cleanup_pending, tracked_pids_json, created_at, updated_at, stopped_at
            ) VALUES (
                ?, ?, ?, ?, 1, 0, 1, 999997, 1000.0, ?, ?, ?,
                NULL, NULL, ?, ?, NULL, 1, '{}', ?, ?, NULL
            )
            """,
            (
                iid,
                pid,
                ProfileMode.PERSISTENT.value,
                InstanceState.STOPPING.value,
                base_python,
                str(udir),
                str(tmp_path / "downloads" / iid),
                str(tmp_path / "logs" / f"{iid}.log"),
                "stop_verification_failed",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO profiles (profile_id, mode, user_data_dir, lock_instance_id, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (pid, ProfileMode.PERSISTENT.value, str(udir), iid, now),
        )
        conn.execute(
            "INSERT INTO runtime_metadata (key, value) VALUES ('windows_session_id', '1')"
        )
        conn.execute(
            "INSERT INTO runtime_metadata (key, value) VALUES ('boot_id', 'win-boot-id:legacy-same')"
        )
    conn.close()

    # Opening WorkerStore runs migrate() on the legacy schema
    store = WorkerStore(settings.db_path)
    try:
        migrated = store.get_instance(iid)
        assert migrated is not None
        assert migrated.tree_unverified is True

        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            boot_id_detector=lambda: "win-boot-id:legacy-same",
        )
        await mgr.recover_on_startup()

        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.cleanup_pending is True
        assert held.tree_unverified is True
        assert store.get_profile_lock(pid) is not None
    finally:
        monkeypatch.undo()
        store.close()


@pytest.mark.asyncio
async def test_r19_reboot_recovery_interruption_still_finalizes_on_next_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R19-P2: Crash during reboot recovery after boot_id write must still finalize on next startup."""
    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r19-reboot-crash"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        iid = "i-r19-reboot-crash"
        pid = "p-r19-reboot-crash"
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=999996,
                process_create_time=1000.0,
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error="recovery_tree_unverified",
                last_exit_code=None,
                cleanup_pending=True,
                tree_unverified=True,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_id", "win-boot-id:before-reboot")

        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))

        # Startup #1 after reboot: simulate crash right after boot_transition commits,
        # before per-row cleanup completes.
        mgr1 = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            boot_id_detector=lambda: "win-boot-id:after-reboot",
        )

        async def _crash_mid_recovery(*_a: Any, **_kw: Any) -> None:
            raise RuntimeError("simulated worker crash mid-recovery")

        monkeypatch.setattr(mgr1, "_cleanup_and_finalize_dead_recovery", _crash_mid_recovery)
        with pytest.raises(RuntimeError, match="simulated worker crash"):
            await mgr1.recover_on_startup()

        # Boot transition already atomically cleared tree_unverified & stale last_error
        mid = store.get_instance(iid)
        assert mid is not None
        assert mid.state == InstanceState.STOPPING.value
        assert mid.tree_unverified is False

        # Startup #2 on the SAME new boot_id must finish finalizing to STOPPED and unlock Profile
        mgr2 = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            boot_id_detector=lambda: "win-boot-id:after-reboot",
        )
        await mgr2.recover_on_startup()

        done = store.get_instance(iid)
        assert done is not None
        assert done.state == InstanceState.STOPPED.value
        assert done.cleanup_pending is False
        assert done.tree_unverified is False
        assert store.get_profile_lock(pid) is None
    finally:
        monkeypatch.undo()
        store.close()



@pytest.mark.asyncio
async def test_r20_boot_id_read_failure_or_source_mismatch_not_treated_as_reboot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R20-P1-1: Unreadable BootId or different boot-id source must NOT be treated as OS reboot."""
    from rbp_worker.win32_utils import detect_windows_boot_id

    if sys.platform == "win32":
        import winreg

        orig_open_key = winreg.OpenKey

        def _fail_boot_id_key(key: Any, sub_key: str, *args: Any, **kwargs: Any) -> Any:
            if "PrefetchParameters" in sub_key:
                raise OSError("temporary registry read error")
            return orig_open_key(key, sub_key, *args, **kwargs)

        monkeypatch.setattr(winreg, "OpenKey", _fail_boot_id_key)
        assert detect_windows_boot_id() is None
        monkeypatch.undo()

    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r20-boot-src"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)
    try:
        iid = "i-r20-boot-src"
        pid = "p-r20-boot-src"
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=999995,
                process_create_time=1000.0,
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error="stop_verification_failed",
                last_exit_code=None,
                cleanup_pending=True,
                tree_unverified=True,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store.set_metadata("windows_session_id", "1")
        store.set_metadata("boot_id", "win-boot-id:44")

        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))

        # Case 1: BootId temporarily returns None -> must NOT treat as reboot
        mgr1 = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            boot_id_detector=lambda: None,
        )
        await mgr1.recover_on_startup()
        held1 = store.get_instance(iid)
        assert held1 is not None
        assert held1.state == InstanceState.STOPPING.value
        assert held1.tree_unverified is True
        assert store.get_profile_lock(pid) is not None
        assert store.get_metadata("boot_id") == "win-boot-id:44"

        # Case 2: Different source prefix -> must NOT treat as reboot or overwrite stored boot_id
        mgr2 = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            boot_id_detector=lambda: "win-shutdown:deadbeef",
        )
        await mgr2.recover_on_startup()
        held2 = store.get_instance(iid)
        assert held2 is not None
        assert held2.state == InstanceState.STOPPING.value
        assert held2.tree_unverified is True
        assert store.get_profile_lock(pid) is not None
        assert store.get_metadata("boot_id") == "win-boot-id:44"
    finally:
        monkeypatch.undo()
        store.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Object only")
async def test_r20_job_open_unverified_persists_across_worker_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R20-P1-2: job_open_unverified must persist in SQLite across Worker restart."""
    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r20-job-persist"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store1 = WorkerStore(settings.db_path)

    iid = "i-r20-job-persist"
    pid = "p-r20-job-persist"
    member_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    job = Win32JobObject(name=f"Local\\rbp-job-{iid}", inheritable=False)
    store2: WorkerStore | None = None
    try:
        assert job.assign_pid(member_proc.pid) is True
        now = datetime.now(UTC).isoformat()
        store1.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPING.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=None,
                process_create_time=None,
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error="stop_verification_failed",
                last_exit_code=None,
                cleanup_pending=True,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store1.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )
        store1.set_metadata("windows_session_id", "1")
        store1.set_metadata("boot_id", "win-boot-id:same-r20")

        # Worker 1 gets AccessDenied opening named Job -> persists job_open_unverified=True
        monkeypatch.setattr(
            Win32JobObject,
            "open_existing_verified",
            classmethod(lambda cls, name: (None, True)),
        )
        mgr1 = InstanceManager(
            settings,
            store1,
            session_detector=lambda: (1, "devman", True),
            boot_id_detector=lambda: "win-boot-id:same-r20",
        )
        await mgr1.probe_health_once()
        row1 = store1.get_instance(iid)
        assert row1 is not None
        assert row1.job_open_unverified is True
        store1.close()

        # Close last handle to Job Object so its kernel name disappears while member_proc stays alive
        job.close()
        assert member_proc.poll() is None

        # Worker 2 restarts with fresh SQLite connection and real open_existing_verified (NOT_FOUND)
        monkeypatch.undo()
        store2 = WorkerStore(settings.db_path)
        mgr2 = InstanceManager(
            settings,
            store2,
            session_detector=lambda: (1, "devman", True),
            boot_id_detector=lambda: "win-boot-id:same-r20",
        )
        await mgr2.recover_on_startup()
        row2 = store2.get_instance(iid)
        assert row2 is not None
        assert row2.state == InstanceState.STOPPING.value
        assert row2.cleanup_pending is True
        assert row2.job_open_unverified is True
        assert store2.get_profile_lock(pid) is not None
        assert member_proc.poll() is None
    finally:
        monkeypatch.undo()
        job.close()
        if member_proc.poll() is None:
            member_proc.kill()
            member_proc.wait(timeout=3)
        with contextlib.suppress(Exception):
            store1.close()
        if store2 is not None:
            store2.close()


@pytest.mark.asyncio
async def test_r20_interrupted_sqlite_migration_resumes_and_backfills_tree_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R20-P1-3: Interrupted migration (column added, backfill missed, schema_version=1) must backfill."""
    import sqlite3

    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r20-partial-mig"
    udir.mkdir(parents=True)
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()

    iid = "i-r20-partial-mig"
    pid = "p-r20-partial-mig"
    now = datetime.now(UTC).isoformat()
    # Simulate an interrupted migration: `tree_unverified` column already exists with default 0,
    # while `schema_version` is still '1' because the backfill failed/was interrupted.
    conn = sqlite3.connect(str(settings.db_path))
    with conn:
        conn.executescript(
            """
            CREATE TABLE runtime_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE profiles (
                profile_id TEXT PRIMARY KEY, mode TEXT NOT NULL,
                user_data_dir TEXT NOT NULL, lock_instance_id TEXT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE instances (
                instance_id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, profile_mode TEXT NOT NULL,
                state TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 1,
                fenced_epoch INTEGER NOT NULL DEFAULT 0, lease_epoch INTEGER NOT NULL DEFAULT 0,
                pid INTEGER NULL, process_create_time REAL NULL, exe_path TEXT NULL,
                user_data_dir TEXT NOT NULL, downloads_dir TEXT NOT NULL,
                cdp_port INTEGER NULL, browser_ws_path TEXT NULL, log_path TEXT NULL,
                last_error TEXT NULL, last_exit_code INTEGER NULL,
                cleanup_pending INTEGER NOT NULL DEFAULT 0,
                tree_unverified INTEGER NOT NULL DEFAULT 0,
                tracked_pids_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, stopped_at TEXT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO instances (
                instance_id, profile_id, profile_mode, state, generation, fenced_epoch, lease_epoch,
                pid, process_create_time, exe_path, user_data_dir, downloads_dir,
                cdp_port, browser_ws_path, log_path, last_error, last_exit_code,
                cleanup_pending, tree_unverified, tracked_pids_json, created_at, updated_at, stopped_at
            ) VALUES (
                ?, ?, ?, ?, 1, 0, 1, 999994, 1000.0, ?, ?, ?,
                NULL, NULL, ?, ?, NULL, 1, 0, '{}', ?, ?, NULL
            )
            """,
            (
                iid,
                pid,
                ProfileMode.PERSISTENT.value,
                InstanceState.STOPPING.value,
                base_python,
                str(udir),
                str(tmp_path / "downloads" / iid),
                str(tmp_path / "logs" / f"{iid}.log"),
                "stop_verification_failed",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO profiles (profile_id, mode, user_data_dir, lock_instance_id, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (pid, ProfileMode.PERSISTENT.value, str(udir), iid, now),
        )
        conn.execute("INSERT INTO runtime_metadata (key, value) VALUES ('schema_version', '1')")
        conn.execute("INSERT INTO runtime_metadata (key, value) VALUES ('windows_session_id', '1')")
        conn.execute(
            "INSERT INTO runtime_metadata (key, value) VALUES ('boot_id', 'win-boot-id:same-mig')"
        )
    conn.close()

    store = WorkerStore(settings.db_path)
    try:
        assert store.get_metadata("schema_version") == "2"
        migrated = store.get_instance(iid)
        assert migrated is not None
        assert migrated.tree_unverified is True

        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))
        mgr = InstanceManager(
            settings,
            store,
            session_detector=lambda: (1, "devman", True),
            boot_id_detector=lambda: "win-boot-id:same-mig",
        )
        await mgr.recover_on_startup()
        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.tree_unverified is True
        assert store.get_profile_lock(pid) is not None
    finally:
        monkeypatch.undo()
        store.close()


@pytest.mark.asyncio
async def test_r20_first_stop_main_exit_before_enum_without_job_marks_tree_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R20-P1-4: On first stop without Job Object, main exiting before enum must set tree_unverified."""
    import rbp_worker.instance_manager as im_mod

    base_python = psutil.Process(os.getpid()).exe()
    udir = tmp_path / "profiles" / "p-r20-first-stop"
    udir.mkdir(parents=True)
    child_pid_file = tmp_path / "r20_child.pid"
    settings = WorkerSettings(
        data_dir=tmp_path,
        chrome_path=Path(base_python),
        max_instances=2,
        stop_grace_seconds=0.6,
        min_free_memory_mb=128,
        cpu_soft_limit_percent=99.0,
        allow_non_interactive=True,
    )
    settings.ensure_directories()
    store = WorkerStore(settings.db_path)

    parent_code = (
        "import pathlib, subprocess, time\n"
        f"c = subprocess.Popen([{base_python!r}, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    parent_proc = await asyncio.to_thread(
        subprocess.Popen,
        [base_python, "-c", parent_code, f"--user-data-dir={udir}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid: int | None = None
    try:
        for _ in range(100):
            if child_pid_file.exists():
                break
            await asyncio.sleep(0.05)
        assert child_pid_file.exists()
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert psutil.pid_exists(child_pid)

        iid = "i-r20-first-stop"
        pid = "p-r20-first-stop"
        now = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=iid,
                profile_id=pid,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.READY.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=1,
                pid=parent_proc.pid,
                process_create_time=psutil.Process(parent_proc.pid).create_time(),
                cdp_port=None,
                browser_ws_path=None,
                user_data_dir=str(udir),
                downloads_dir=str(tmp_path / "downloads" / iid),
                log_path=str(tmp_path / "logs" / f"{iid}.log"),
                exe_path=base_python,
                last_error=None,
                last_exit_code=None,
                cleanup_pending=False,
                tree_unverified=False,
                created_at=now,
                updated_at=now,
                stopped_at=None,
            )
        )
        store.upsert_profile_lock(
            profile_id=pid,
            mode=ProfileMode.PERSISTENT.value,
            user_data_dir=str(udir),
            lock_instance_id=iid,
        )

        monkeypatch.setattr(Win32JobObject, "open_existing", classmethod(lambda cls, name: None))

        orig_cap = im_mod.capture_process_tree_verified

        def _exit_parent_before_enum(
            target_pid: int, *, expected_create_time: float | None = None
        ) -> tuple[dict[int, float | None], bool]:
            if target_pid == parent_proc.pid and parent_proc.poll() is None:
                parent_proc.kill()
                parent_proc.wait(timeout=3)
            return orig_cap(target_pid, expected_create_time=expected_create_time)

        monkeypatch.setattr(im_mod, "capture_process_tree_verified", _exit_parent_before_enum)

        mgr = InstanceManager(settings, store, session_detector=lambda: (1, "devman", True))
        with pytest.raises(InstanceError):
            await mgr.stop_instance(iid)

        held = store.get_instance(iid)
        assert held is not None
        assert held.state == InstanceState.STOPPING.value
        assert held.cleanup_pending is True
        assert held.tree_unverified is True
        assert store.get_profile_lock(pid) is not None
        assert psutil.pid_exists(child_pid)
    finally:
        monkeypatch.undo()
        if child_pid is not None and psutil.pid_exists(child_pid):
            with contextlib.suppress(psutil.Error):
                psutil.Process(child_pid).kill()
        if parent_proc.poll() is None:
            parent_proc.kill()
            parent_proc.wait(timeout=3)
        store.close()



def test_r21_png_dimensions_and_periodic_log_cleanup_skips_active(tmp_path: Path) -> None:
    """Round 21 P2-6 & P2-13: PNG actual pixel dims from IHDR; log cleanup skips active logs."""
    import struct

    from rbp_worker.chrome import _parse_png_dimensions
    from rbp_worker.logging_setup import cleanup_old_logs

    # P2-6: Build a minimal PNG header with actual pixel dimensions 1440x900
    ihdr_png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 1440, 900)
    assert _parse_png_dimensions(ihdr_png) == (1440, 900)
    assert _parse_png_dimensions(b"not-a-png") is None

    # P2-13: cleanup_old_logs removes expired closed logs but skips worker.log & active instance logs
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)
    old_ts = (datetime.now(UTC) - timedelta(days=20)).timestamp()
    worker_log = logs_dir / "worker.log"
    active_inst_log = logs_dir / "chrome-active.log"
    stale_inst_log = logs_dir / "chrome-stale.log"
    for p in (worker_log, active_inst_log, stale_inst_log):
        p.write_text("log", encoding="utf-8")
        os.utime(p, (old_ts, old_ts))

    removed = cleanup_old_logs(logs_dir, retention_days=14, exclude_paths=[active_inst_log])
    assert removed == 1
    assert worker_log.exists()
    assert active_inst_log.exists()
    assert not stale_inst_log.exists()


@pytest.mark.asyncio
async def test_round29_p1_stop_does_not_delete_locked_profile_and_serializes_with_create(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 29 P1: Stale STOP_BROWSER never deletes an active profile dir & serializes with create."""
    cfg = WorkerSettings(data_dir=tmp_path / "worker-r29")
    cfg.ensure_directories()
    store = WorkerStore(cfg.db_path)

    def _seed_profile_dir(u_dir: Path) -> None:
        u_dir.mkdir(parents=True, exist_ok=True)
        (u_dir / "Preferences").write_text('{"live": true}', encoding="utf-8")

    async def _fake_launch(**kwargs: Any) -> LaunchedChrome:
        u_dir = Path(kwargs["user_data_dir"])
        await asyncio.to_thread(_seed_profile_dir, u_dir)
        return LaunchedChrome(
            pid=os.getpid(),
            create_time=psutil.Process(os.getpid()).create_time(),
            exe_path=str(cfg.chrome_path),
            cdp_port=59999,
            browser_ws_path="/devtools/browser/fake",
            job=None,  # type: ignore[arg-type]
        )

    async def _fake_version(_port: int, _ws_path: str, **_kw: Any) -> dict[str, Any]:
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:59999/devtools/browser/fake"}

    mgr = InstanceManager(
        cfg,
        store,
        resource_sampler=_healthy_resources,
        session_detector=lambda: (1, "testuser", True),
        launcher=_fake_launch,
        cdp_version_fn=_fake_version,
    )

    try:
        prof_id = _uid()
        active_inst_id = _uid()
        stale_missing_id = _uid()
        stale_stopped_id = _uid()

        # 1) Active READY instance owns profile_lock for prof_id
        row = await mgr.create_instance(
            instance_id=active_inst_id,
            profile_id=prof_id,
            profile_mode=ProfileMode.PERSISTENT,
        )
        assert row.state == InstanceState.READY.value
        prof_dir = cfg.profiles_dir / prof_id
        assert (prof_dir / "Preferences").exists()

        # 2) Stale STOP_BROWSER with missing instance_id + matching profile_id MUST fail PROFILE_IN_USE
        with pytest.raises(InstanceError) as exc_missing:
            await mgr.stop_instance(
                stale_missing_id,
                profile_id=prof_id,
                delete_profile_dir=True,
            )
        assert exc_missing.value.code == ErrorCode.PROFILE_IN_USE
        assert (prof_dir / "Preferences").exists()
        cur = store.get_instance(active_inst_id)
        assert cur is not None and cur.state == InstanceState.READY.value

        # 3) Stale STOP_BROWSER for a historical STOPPED instance MUST also refuse while active owns lock
        now_iso = datetime.now(UTC).isoformat()
        store.upsert_instance(
            InstanceRow(
                instance_id=stale_stopped_id,
                profile_id=prof_id,
                profile_mode=ProfileMode.PERSISTENT.value,
                state=InstanceState.STOPPED.value,
                generation=1,
                fenced_epoch=0,
                lease_epoch=0,
                pid=None,
                process_create_time=None,
                exe_path=str(cfg.chrome_path),
                user_data_dir=str(prof_dir),
                downloads_dir=str(cfg.downloads_dir / stale_stopped_id),
                cdp_port=None,
                browser_ws_path=None,
                log_path=str(cfg.logs_dir / f"chrome-{stale_stopped_id}.log"),
                last_error=None,
                last_exit_code=0,
                created_at=now_iso,
                updated_at=now_iso,
                stopped_at=now_iso,
            )
        )
        with pytest.raises(InstanceError) as exc_stopped:
            await mgr.stop_instance(
                stale_stopped_id,
                profile_id=prof_id,
                delete_profile_dir=True,
            )
        assert exc_stopped.value.code == ErrorCode.PROFILE_IN_USE
        assert (prof_dir / "Preferences").exists()

        # 4) Concurrent dir deletion and create_instance on the same profile must serialize cleanly
        prof2_id = _uid()
        prof2_dir = cfg.profiles_dir / prof2_id
        prof2_dir.mkdir(parents=True, exist_ok=True)
        (prof2_dir / "old.txt").write_text("stale", encoding="utf-8")

        delete_entered = asyncio.Event()
        allow_delete_finish = asyncio.Event()
        orig_delete = mgr._delete_dir_strict
        events: list[str] = []

        async def _gated_delete(path: Path) -> None:
            events.append("delete_start")
            delete_entered.set()
            await allow_delete_finish.wait()
            await orig_delete(path)
            events.append("delete_done")

        async def _recording_launch(**kwargs: Any) -> LaunchedChrome:
            events.append("create_launch")
            return await _fake_launch(**kwargs)

        monkeypatch.setattr(mgr, "_delete_dir_strict", _gated_delete)
        monkeypatch.setattr(mgr, "_launcher", _recording_launch)

        del_task = asyncio.create_task(
            mgr.stop_instance(_uid(), profile_id=prof2_id, delete_profile_dir=True)
        )
        await delete_entered.wait()
        create_task = asyncio.create_task(
            mgr.create_instance(
                instance_id=_uid(),
                profile_id=prof2_id,
                profile_mode=ProfileMode.PERSISTENT,
            )
        )
        await asyncio.sleep(0.05)
        # create_instance must wait for profile dir deletion to finish before launching!
        assert events == ["delete_start"]
        allow_delete_finish.set()
        await del_task
        created = await create_task
        assert created.state == InstanceState.READY.value
        assert events == ["delete_start", "delete_done", "create_launch"]
        assert not (prof2_dir / "old.txt").exists()
        assert (prof2_dir / "Preferences").exists()
    finally:
        store.close()
