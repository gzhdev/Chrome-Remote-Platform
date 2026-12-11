"""Windows Worker InstanceManager, HealthMonitor, crash recovery, and resource admission."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import shutil
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psutil
import structlog
from rbp_protocol import (
    ErrorCode,
    InstanceEventPayload,
    InstanceState,
    InstanceSummary,
    InvalidStateTransitionError,
    ProfileMode,
    assert_transition,
)

from rbp_worker.chrome import (
    ChromeLaunchError,
    LaunchedChrome,
    cdp_browser_close,
    cdp_browser_get_version,
    fetch_json_version,
    fetch_targets,
    is_port_closed,
    launch_cft_browser,
)
from rbp_worker.config import WorkerSettings
from rbp_worker.logging_setup import cleanup_old_logs, get_instance_log_path
from rbp_worker.paths import UnsafePathError, resolve_safe_subdir
from rbp_worker.store import InstanceRow, WorkerStore
from rbp_worker.win32_utils import (
    PROCESS_CREATE_TIME_TOLERANCE_SECONDS,
    Win32JobObject,
    capture_process_tree,
    capture_process_tree_verified,
    cmdline_matches_user_data_dir,
    detect_windows_boot_id,
    detect_windows_session,
    find_alive_pid_map,
    find_instance_related_pids,
    kill_pid_map,
    kill_process_tree,
    kill_process_tree_with_status,
)

_DEFAULT_KILL_PROCESS_TREE = kill_process_tree

log = structlog.get_logger("rbp_worker.instance_manager")


class InstanceError(RuntimeError):
    """Typed operational error returned to control commands."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.details = details or {}
        super().__init__(message)


def default_resource_sampler() -> tuple[float, int]:
    """Return (cpu_percent, available_memory_mb) from psutil."""
    cpu = float(psutil.cpu_percent(interval=None))
    avail_mb = int(psutil.virtual_memory().available // (1024 * 1024))
    return cpu, avail_mb


def _occupied_states_set() -> frozenset[str]:
    return frozenset(
        {
            InstanceState.CREATING.value,
            InstanceState.STARTING.value,
            InstanceState.READY.value,
            InstanceState.BUSY.value,
            InstanceState.UNHEALTHY.value,
            InstanceState.STOPPING.value,
        }
    )


class InstanceManager:
    """Manages isolated Chrome for Testing instances on a Windows Worker node."""

    def __init__(
        self,
        settings: WorkerSettings,
        store: WorkerStore,
        *,
        resource_sampler: Callable[[], tuple[float, int]] | None = None,
        session_detector: Callable[[], tuple[int, str, bool]] | None = None,
        boot_id_detector: Callable[[], str | None] | None = None,
        launcher: Callable[..., Awaitable[LaunchedChrome]] | None = None,
        cdp_version_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        cdp_close_fn: Callable[..., Awaitable[None]] | None = None,
        event_sink: Callable[[InstanceEventPayload], Awaitable[None]] | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._reserve_lock = asyncio.Lock()
        self._instance_locks: dict[str, asyncio.Lock] = {}
        self._profile_dir_locks: dict[str, asyncio.Lock] = {}
        self._inflight_starts: dict[str, asyncio.Task[LaunchedChrome]] = {}
        self._stop_requested: set[str] = set()
        self._jobs: dict[str, Win32JobObject] = {}
        self._job_open_unverified: set[str] = set()
        self._tree_unverified: set[str] = set()
        self._tracked_pids: dict[str, dict[int, float | None]] = {}
        self._cdp_fail_streaks: dict[str, int] = {}
        self._resource_sampler = resource_sampler or default_resource_sampler
        self._session_detector = session_detector or detect_windows_session
        self._boot_id_detector = boot_id_detector or detect_windows_boot_id
        self._launcher = launcher or launch_cft_browser
        self._cdp_version_fn = cdp_version_fn or cdp_browser_get_version
        self._cdp_close_fn = cdp_close_fn or cdp_browser_close
        self._event_sink = event_sink
        self._health_task: asyncio.Task[None] | None = None

    def set_event_sink(self, sink: Callable[[InstanceEventPayload], Awaitable[None]] | None) -> None:
        self._event_sink = sink

    def _get_instance_lock(self, instance_id: str) -> asyncio.Lock:
        lock = self._instance_locks.get(instance_id)
        if lock is None:
            lock = asyncio.Lock()
            self._instance_locks[instance_id] = lock
        return lock

    def _get_profile_dir_lock(self, profile_id: str) -> asyncio.Lock:
        lock = self._profile_dir_locks.get(profile_id)
        if lock is None:
            lock = asyncio.Lock()
            self._profile_dir_locks[profile_id] = lock
        return lock

    def _persist_tracked_pids(
        self,
        instance_id: str,
        tracked: dict[int, float | None],
        *,
        row: InstanceRow | None = None,
    ) -> None:
        target = row if row is not None else self._store.get_instance(instance_id)
        if target is None or target.tracked_pids == tracked:
            return
        target.tracked_pids = dict(tracked)
        self._store.upsert_instance(target)

    def _set_tree_unverified(
        self,
        instance_id: str,
        value: bool,
        *,
        row: InstanceRow | None = None,
    ) -> None:
        if value:
            self._tree_unverified.add(instance_id)
        else:
            self._tree_unverified.discard(instance_id)
        target = row if row is not None else self._store.get_instance(instance_id)
        if target is None or target.tree_unverified == value:
            return
        target.tree_unverified = value
        self._store.upsert_instance(target)

    def _set_job_open_unverified(
        self,
        instance_id: str,
        value: bool,
        *,
        row: InstanceRow | None = None,
    ) -> None:
        if value:
            self._job_open_unverified.add(instance_id)
        else:
            self._job_open_unverified.discard(instance_id)
        target = row if row is not None else self._store.get_instance(instance_id)
        if target is None or target.job_open_unverified == value:
            return
        target.job_open_unverified = value
        self._store.upsert_instance(target)

    def _attach_existing_job_if_present(
        self, instance_id: str, *, row: InstanceRow | None = None
    ) -> Win32JobObject | None:
        """Open and retain existing named Job Object if present; record open failures for retry."""
        job = self._jobs.get(instance_id)
        if job is not None:
            return job
        reopened, open_unverified = Win32JobObject.open_existing_verified(
            f"Local\\rbp-job-{instance_id}"
        )
        if reopened is not None:
            self._jobs[instance_id] = reopened
            self._set_job_open_unverified(instance_id, False, row=row)
            return reopened
        if open_unverified:
            self._set_job_open_unverified(instance_id, True, row=row)
        # Never discard an existing _job_open_unverified entry on ERROR_FILE_NOT_FOUND:
        # closing the last handle removes the kernel object name even if members are still alive.
        return None

    @classmethod
    def _merge_verified_pid(
        cls,
        tracked: dict[int, float | None],
        pid_k: int,
        ctime_v: float | None,
    ) -> bool:
        """Merge a verified live PID+create_time into tracked, replacing stale reused-PID records."""
        if ctime_v is not None:
            prev = tracked.get(pid_k)
            if (
                pid_k not in tracked
                or prev is None
                or abs(prev - ctime_v) > PROCESS_CREATE_TIME_TOLERANCE_SECONDS
            ):
                tracked[pid_k] = ctime_v
                return True
            return False
        if pid_k not in tracked:
            tracked[pid_k] = None
            return True
        prev = tracked[pid_k]
        if prev is not None and not cls._pid_identity_matches(pid_k, prev):
            tracked[pid_k] = None
            return True
        return False

    @classmethod
    def _call_job_assign_pid(
        cls,
        job: Win32JobObject,
        pid: int,
        *,
        expected_create_time: float | None = None,
    ) -> bool:
        if expected_create_time is not None and not cls._pid_identity_matches(
            pid, expected_create_time
        ):
            return False
        if "expected_create_time" in inspect.signature(job.assign_pid).parameters:
            return bool(job.assign_pid(pid, expected_create_time=expected_create_time))
        return bool(job.assign_pid(pid))

    def _capture_tree_pids_verified(
        self,
        instance_id: str,
        pid: int | None,
        job: Win32JobObject | None,
        *,
        expected_create_time: float | None = None,
        persist: bool = True,
        row: InstanceRow | None = None,
    ) -> tuple[dict[int, float | None], bool]:
        tracked = self._tracked_pids.setdefault(instance_id, {})
        enum_complete = True
        if row is not None and row.tracked_pids:
            for k, ct in row.tracked_pids.items():
                if k not in tracked or tracked[k] is None:
                    tracked[k] = ct
        if pid is not None:
            tree, main_enum_ok = self._call_capture_process_tree_verified(
                pid, expected_create_time=expected_create_time
            )
            if not main_enum_ok:
                enum_complete = False
            for k, ctime in tree.items():
                self._merge_verified_pid(tracked, k, ctime)
            # Only fall back to None for synthetic test PIDs when expected_create_time is unknown
            if expected_create_time is not None:
                tracked.setdefault(pid, expected_create_time)
            else:
                tracked.setdefault(pid, None)
        if job is not None:
            for k, ctime in job.tracked_pids.items():
                if k not in tracked or tracked[k] is None:
                    tracked[k] = ctime
            if hasattr(job, "active_pid_times"):
                verified_job_pids, _query_ok = job.active_pid_times()
                for jpid, jctime in verified_job_pids.items():
                    self._merge_verified_pid(tracked, jpid, jctime)
            else:
                for jpid in job.active_pids():
                    jctime_opt: float | None = None
                    with contextlib.suppress(psutil.Error):
                        jctime_opt = psutil.Process(jpid).create_time()
                    self._merge_verified_pid(tracked, jpid, jctime_opt)
        if persist:
            self._persist_tracked_pids(instance_id, tracked, row=row)
        return tracked, enum_complete

    def _capture_tree_pids(
        self,
        instance_id: str,
        pid: int | None,
        job: Win32JobObject | None,
        *,
        expected_create_time: float | None = None,
        persist: bool = True,
        row: InstanceRow | None = None,
    ) -> dict[int, float | None]:
        tracked, _complete = self._capture_tree_pids_verified(
            instance_id,
            pid,
            job,
            expected_create_time=expected_create_time,
            persist=persist,
            row=row,
        )
        return tracked

    @staticmethod
    def _call_capture_process_tree(
        pid: int, *, expected_create_time: float | None = None
    ) -> dict[int, float | None]:
        if "expected_create_time" in inspect.signature(capture_process_tree).parameters:
            return capture_process_tree(pid, expected_create_time=expected_create_time)
        return capture_process_tree(pid)

    @staticmethod
    def _call_capture_process_tree_verified(
        pid: int, *, expected_create_time: float | None = None
    ) -> tuple[dict[int, float | None], bool]:
        if "expected_create_time" in inspect.signature(capture_process_tree_verified).parameters:
            return capture_process_tree_verified(pid, expected_create_time=expected_create_time)
        return capture_process_tree_verified(pid)

    @staticmethod
    def _inspect_process_identity_with_meta(
        row: InstanceRow, expected_exe: str
    ) -> tuple[str, float | None, bool]:
        """Classify row.pid ownership -> (identity, verified_ctime, matches_configured_exe).

        Returns identity in:
          - 'EXITED': process is absent and PID no longer exists
          - 'SYNTHETIC_ALIVE': Process() missing but pid_exists() is True (test mock)
          - 'REUSED': PID exists with a different create_time than recorded
          - 'MISMATCH': PID exists and exe/cmdline cleanly read as non-Chrome
          - 'UNKNOWN': process cannot be read reliably (e.g. AccessDenied)
          - 'MATCH': create_time (if recorded), exe, and --user-data-dir all match
        """
        if row.pid is None:
            return "EXITED", None, False
        try:
            proc = psutil.Process(row.pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return "EXITED", None, False
        except psutil.NoSuchProcess:
            return ("SYNTHETIC_ALIVE" if psutil.pid_exists(row.pid) else "EXITED"), None, False
        except (psutil.Error, OSError):
            return "UNKNOWN", None, False

        try:
            cur_ctime = proc.create_time()
        except psutil.NoSuchProcess:
            return ("SYNTHETIC_ALIVE" if psutil.pid_exists(row.pid) else "EXITED"), None, False
        except (psutil.Error, OSError):
            return "UNKNOWN", None, False

        if (
            row.process_create_time is not None
            and abs(cur_ctime - row.process_create_time) > PROCESS_CREATE_TIME_TOLERANCE_SECONDS
        ):
            return "REUSED", None, False

        try:
            exe = str(Path(proc.exe()).resolve()).lower()
            cmdline_list = proc.cmdline()
        except psutil.NoSuchProcess:
            return ("SYNTHETIC_ALIVE" if psutil.pid_exists(row.pid) else "EXITED"), None, False
        except (psutil.Error, OSError):
            return "UNKNOWN", None, False

        allowed_exes = InstanceManager._allowed_instance_exes(row, expected_exe)
        norm_exe = os.path.normcase(os.path.normpath(exe))
        if norm_exe not in allowed_exes:
            return "MISMATCH", None, False
        if not cmdline_matches_user_data_dir(cmdline_list, row.user_data_dir):
            return "MISMATCH", None, False
        try:
            norm_configured = os.path.normcase(os.path.normpath(str(Path(expected_exe).resolve())))
        except (OSError, ValueError):
            norm_configured = os.path.normcase(os.path.normpath(expected_exe))
        return "MATCH", cur_ctime, (norm_exe == norm_configured)

    @staticmethod
    def _inspect_process_identity(row: InstanceRow, expected_exe: str) -> str:
        identity, _ctime, _matches_cfg = InstanceManager._inspect_process_identity_with_meta(
            row, expected_exe
        )
        return identity

    def _can_terminate_main_pid_with_ctime(
        self, row: InstanceRow
    ) -> tuple[bool, bool, float | None]:
        """Return (can_kill_main_pid, unverified_live_pid, verified_create_time)."""
        if row.pid is None:
            return False, False, None
        if row.process_create_time is not None:
            try:
                proc = psutil.Process(row.pid)
                if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                    return False, False, None
                if (
                    abs(proc.create_time() - row.process_create_time)
                    > PROCESS_CREATE_TIME_TOLERANCE_SECONDS
                ):
                    return False, False, None  # REUSED
                return True, False, row.process_create_time
            except psutil.NoSuchProcess:
                if psutil.pid_exists(row.pid):
                    return False, True, None
                return False, False, None
            except (psutil.Error, OSError):
                return False, True, None

        # No create_time recorded: must verify full Chrome identity and capture its create_time
        expected_exe = str(self._settings.chrome_path.resolve()).lower()
        identity, verified_ctime, _matches_cfg = self._inspect_process_identity_with_meta(
            row, expected_exe
        )
        if identity == "MATCH" and verified_ctime is not None:
            return True, False, verified_ctime
        if identity == "EXITED":
            return False, False, None
        return False, True, None

    def _can_terminate_main_pid(self, row: InstanceRow) -> tuple[bool, bool]:
        """Determine (can_kill_main_pid, unverified_live_pid) before enumerating/killing."""
        can_kill, unverified, _ctime = self._can_terminate_main_pid_with_ctime(row)
        return can_kill, unverified

    @staticmethod
    def _pid_identity_matches(pid: int, expected_create_time: float | None) -> bool:
        if expected_create_time is None:
            return False
        try:
            return (
                abs(psutil.Process(pid).create_time() - expected_create_time)
                <= PROCESS_CREATE_TIME_TOLERANCE_SECONDS
            )
        except (psutil.Error, OSError):
            return False

    def _call_kill_process_tree_with_status(
        self, pid: int, *, expected_create_time: float | None = None
    ) -> tuple[dict[int, float | None], bool]:
        if kill_process_tree is _DEFAULT_KILL_PROCESS_TREE:
            return kill_process_tree_with_status(pid, expected_create_time=expected_create_time)
        if "expected_create_time" in inspect.signature(kill_process_tree).parameters:
            res = kill_process_tree(pid, expected_create_time=expected_create_time) or []
        else:
            if not self._pid_identity_matches(pid, expected_create_time):
                return {}, True
            res = kill_process_tree(pid) or []
        if isinstance(res, dict):
            return {int(k): v for k, v in res.items()}, True
        return {int(p): None for p in res}, True

    def _call_kill_process_tree_verified(
        self, pid: int, *, expected_create_time: float | None = None
    ) -> dict[int, float | None]:
        surv, _complete = self._call_kill_process_tree_with_status(
            pid, expected_create_time=expected_create_time
        )
        return surv

    def _call_kill_process_tree(
        self, pid: int, *, expected_create_time: float | None = None
    ) -> list[int]:
        return list(
            self._call_kill_process_tree_verified(
                pid, expected_create_time=expected_create_time
            ).keys()
        )

    def _record_surviving_pids(
        self,
        instance_id: str,
        pids: dict[int, float | None] | list[int],
        *,
        row: InstanceRow | None = None,
    ) -> None:
        tracked = self._tracked_pids.setdefault(instance_id, {})
        if isinstance(pids, dict):
            for spid, sctime in pids.items():
                self._merge_verified_pid(tracked, spid, sctime)
        else:
            for spid in pids:
                tracked.setdefault(spid, None)
        if pids:
            self._persist_tracked_pids(instance_id, tracked, row=row)

    def _collect_alive_status(
        self,
        instance_id: str,
        main_pid: int | None,
        main_ctime: float | None,
        job: Win32JobObject | None,
    ) -> tuple[list[int], bool]:
        alive: set[int] = set()
        job_unverified = False
        tracked = self._tracked_pids.get(instance_id)
        if tracked:
            alive.update(find_alive_pid_map(tracked, pid_exists_fn=psutil.pid_exists))
        if main_pid is not None and psutil.pid_exists(main_pid):
            if main_ctime is None:
                alive.add(main_pid)
            else:
                try:
                    if (
                        abs(psutil.Process(main_pid).create_time() - main_ctime)
                        <= PROCESS_CREATE_TIME_TOLERANCE_SECONDS
                    ):
                        alive.add(main_pid)
                except psutil.NoSuchProcess:
                    pass
                except psutil.Error:
                    alive.add(main_pid)
        if job is None:
            job = self._jobs.get(instance_id)
        if job is None and instance_id in self._job_open_unverified:
            reopened, _open_unverified = Win32JobObject.open_existing_verified(
                f"Local\\rbp-job-{instance_id}"
            )
            if reopened is not None:
                self._jobs[instance_id] = reopened
                self._set_job_open_unverified(instance_id, False)
                job = reopened
            else:
                # Keep unverified even if the name later disappeared (ERROR_FILE_NOT_FOUND):
                # closing the last handle removes the name without confirming member exit.
                job_unverified = True
        if job is not None:
            if job.tracked_pids:
                alive.update(find_alive_pid_map(job.tracked_pids, pid_exists_fn=psutil.pid_exists))
            job_pids, query_ok = job.active_pids_verified()
            alive.update(job_pids)
            if not query_ok:
                job_unverified = True
        return sorted(alive), job_unverified

    def _collect_alive_pids(
        self,
        instance_id: str,
        main_pid: int | None,
        main_ctime: float | None,
        job: Win32JobObject | None,
    ) -> list[int]:
        alive, _unverified = self._collect_alive_status(instance_id, main_pid, main_ctime, job)
        return alive

    def _expand_tracked_descendants(
        self,
        instance_id: str,
        tracked: dict[int, float | None],
        *,
        row: InstanceRow | None = None,
        main_pid: int | None = None,
        can_kill_main: bool = False,
    ) -> bool:
        """Iteratively discover live descendants; return False if enumeration was incomplete."""
        visited: set[tuple[int, float]] = set()
        changed = False
        enum_complete = True
        while True:
            pending = [
                (spid, sctime)
                for spid, sctime in list(tracked.items())
                if sctime is not None
                and (spid, sctime) not in visited
                and (can_kill_main or spid != main_pid)
            ]
            if not pending:
                break
            for spid, sctime in pending:
                visited.add((spid, sctime))
                sub_tree, sub_complete = self._call_capture_process_tree_verified(
                    spid, expected_create_time=sctime
                )
                if not sub_complete:
                    enum_complete = False
                for k, ct in sub_tree.items():
                    if self._merge_verified_pid(tracked, k, ct):
                        changed = True
        for spid, sctime in list(tracked.items()):
            if (
                sctime is None
                and (can_kill_main or spid != main_pid)
                and psutil.pid_exists(spid)
            ):
                enum_complete = False
        if row is not None:
            expected_exe = str(self._settings.chrome_path.resolve()).lower()
            seen_scan: set[str] = set()
            for raw_exe in (row.exe_path, expected_exe):
                if not raw_exe:
                    continue
                try:
                    norm_scan = os.path.normcase(os.path.normpath(str(Path(raw_exe).resolve())))
                except (OSError, ValueError):
                    norm_scan = os.path.normcase(os.path.normpath(raw_exe))
                if norm_scan in seen_scan:
                    continue
                seen_scan.add(norm_scan)
                found = find_instance_related_pids(
                    expected_exe=raw_exe,
                    user_data_dir=row.user_data_dir,
                    instance_id=row.instance_id,
                )
                for pid_k, ctime_v in found.items():
                    if self._merge_verified_pid(tracked, pid_k, ctime_v):
                        changed = True
        if changed:
            self._persist_tracked_pids(instance_id, tracked, row=row)
        return enum_complete

    async def _terminate_and_verify_tree(
        self,
        instance_id: str,
        *,
        row: InstanceRow | None = None,
        main_pid: int | None,
        main_ctime: float | None,
        cdp_port: int | None,
    ) -> tuple[list[int], bool]:
        """Terminate job + verified process tree + orphaned children and wait for full exit."""
        if row is not None and (
            row.job_open_unverified
            or (row.last_error == "recovery_job_open_unverified" and row.cleanup_pending)
        ):
            self._job_open_unverified.add(instance_id)

        job = self._jobs.get(instance_id)
        if job is None:
            job = self._attach_existing_job_if_present(instance_id, row=row)

        if row is not None and (
            row.tree_unverified
            or (row.last_error == "recovery_tree_unverified" and row.cleanup_pending)
        ):
            self._tree_unverified.add(instance_id)

        can_kill_main = False
        unverified_live = False
        effective_main_ctime = main_ctime
        if row is not None:
            can_kill_main, unverified_live, verified_ctime = (
                self._can_terminate_main_pid_with_ctime(row)
            )
            if can_kill_main and effective_main_ctime is None and verified_ctime is not None:
                effective_main_ctime = verified_ctime
                if row.process_create_time is None:
                    row.process_create_time = verified_ctime
                    self._store.upsert_instance(row)
        elif main_pid is not None and main_ctime is not None:
            can_kill_main = self._pid_identity_matches(main_pid, main_ctime)

        main_pid_enumerated = main_pid is None
        if main_pid is not None and can_kill_main:
            main_tree, main_cap_ok = self._call_capture_process_tree_verified(
                main_pid, expected_create_time=effective_main_ctime
            )
            main_pid_enumerated = main_cap_ok and (main_pid in main_tree)
        else:
            main_tree = {}
            main_cap_ok = True

        tracked, cap_complete = self._capture_tree_pids_verified(
            instance_id,
            None,
            job,
            expected_create_time=effective_main_ctime,
            row=row,
        )
        if main_pid is not None and can_kill_main:
            for k, ct in main_tree.items():
                self._merge_verified_pid(tracked, k, ct)
            if effective_main_ctime is not None:
                tracked.setdefault(main_pid, effective_main_ctime)
            else:
                tracked.setdefault(main_pid, None)
            self._persist_tracked_pids(instance_id, tracked, row=row)
            if job is None and main_pid not in main_tree:
                # Without a Job Object, main_pid exiting before child enumeration leaves
                # any surviving children unverified.
                main_cap_ok = False
        cap_complete = cap_complete and main_cap_ok

        expand_complete = self._expand_tracked_descendants(
            instance_id,
            tracked,
            row=row,
            main_pid=main_pid,
            can_kill_main=can_kill_main,
        )
        if not (cap_complete and expand_complete):
            self._set_tree_unverified(instance_id, True, row=row)
        elif (main_pid is None or (can_kill_main and main_pid_enumerated)) and not unverified_live:
            self._set_tree_unverified(instance_id, False, row=row)

        job_terminate_failed = False
        if job is not None:
            term_res = job.terminate()
            if term_res is False:
                job_terminate_failed = True
        if main_pid is not None and can_kill_main and effective_main_ctime is not None:
            surv, kill_enum_ok = self._call_kill_process_tree_with_status(
                main_pid, expected_create_time=effective_main_ctime
            )
            if not kill_enum_ok:
                self._set_tree_unverified(instance_id, True, row=row)
            self._record_surviving_pids(instance_id, surv, row=row)
        orphan_tracked = {p: ct for p, ct in tracked.items() if p != main_pid}
        main_still_ours = (
            main_pid is not None
            and can_kill_main
            and self._pid_identity_matches(main_pid, effective_main_ctime)
        )
        if orphan_tracked and not main_still_ours:
            kill_pid_map(orphan_tracked, timeout=2.0)

        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            loop_expand_ok = self._expand_tracked_descendants(
                instance_id,
                tracked,
                row=row,
                main_pid=main_pid,
                can_kill_main=can_kill_main,
            )
            if not loop_expand_ok:
                self._set_tree_unverified(instance_id, True, row=row)
            prev_job = job
            alive_pids, job_unverified = self._collect_alive_status(
                instance_id, main_pid, effective_main_ctime, job
            )
            if prev_job is None:
                reopened_job = self._jobs.get(instance_id)
                if reopened_job is not None:
                    job = reopened_job
                    self._capture_tree_pids_verified(
                        instance_id, None, job, persist=True, row=row
                    )
                    if job.terminate() is False:
                        job_terminate_failed = True
            if unverified_live and main_pid is not None and main_pid not in alive_pids:
                alive_pids = sorted([*alive_pids, main_pid])
            tree_unverified = instance_id in self._tree_unverified
            port_ok = cdp_port is None or is_port_closed(cdp_port)
            if not alive_pids and not job_unverified and not tree_unverified and port_ok:
                break
            main_still_ours = (
                main_pid is not None
                and can_kill_main
                and self._pid_identity_matches(main_pid, effective_main_ctime)
            )
            if alive_pids and not main_still_ours:
                extra_orphans = {
                    p: tracked[p]
                    for p in alive_pids
                    if p != main_pid and p in tracked and tracked[p] is not None
                }
                if extra_orphans:
                    kill_pid_map(extra_orphans, timeout=0.5)
            if row is not None and unverified_live:
                can_kill_main, unverified_live, verified_ctime = (
                    self._can_terminate_main_pid_with_ctime(row)
                )
                if can_kill_main and effective_main_ctime is None and verified_ctime is not None:
                    effective_main_ctime = verified_ctime
                    if row.process_create_time is None:
                        row.process_create_time = verified_ctime
                        self._store.upsert_instance(row)
            await asyncio.sleep(0.1)

        final_expand_ok = self._expand_tracked_descendants(
            instance_id,
            tracked,
            row=row,
            main_pid=main_pid,
            can_kill_main=can_kill_main,
        )
        if not final_expand_ok:
            self._set_tree_unverified(instance_id, True, row=row)
        if job is None:
            job = self._jobs.get(instance_id)
        alive_pids, job_unverified = self._collect_alive_status(
            instance_id, main_pid, effective_main_ctime, job
        )
        if job is None:
            reopened_job = self._jobs.get(instance_id)
            if reopened_job is not None:
                job = reopened_job
                if job.terminate() is False:
                    job_terminate_failed = True
        if unverified_live and main_pid is not None and main_pid not in alive_pids:
            alive_pids = sorted([*alive_pids, main_pid])
        tree_unverified = instance_id in self._tree_unverified
        if (
            job_unverified or tree_unverified or (job_terminate_failed and job_unverified)
        ) and not alive_pids:
            alive_pids = [main_pid if main_pid is not None else -1]
        port_open = cdp_port is not None and not is_port_closed(cdp_port)
        return alive_pids, port_open

    def _close_job_tracking(self, instance_id: str) -> None:
        job = self._jobs.pop(instance_id, None)
        if job is not None:
            job.close()
        self._set_job_open_unverified(instance_id, False)
        self._set_tree_unverified(instance_id, False)
        self._tracked_pids.pop(instance_id, None)

    async def _emit_event(
        self,
        *,
        instance_id: str,
        generation: int,
        state: InstanceState,
        reason: str,
        exit_code: int | None = None,
        diagnostic_log_path: str | None = None,
    ) -> None:
        log.info(
            "instance_event",
            instance_id=instance_id,
            generation=generation,
            state=state.value,
            reason=reason,
            exit_code=exit_code,
        )
        if self._event_sink is not None:
            ev = InstanceEventPayload(
                instance_id=instance_id,
                generation=generation,
                state=state,
                reason=reason,
                exit_code=exit_code,
                diagnostic_log_path=diagnostic_log_path,
            )
            with contextlib.suppress(Exception):
                await self._event_sink(ev)

    def start_health_monitor(self) -> None:
        if self._health_task is None or self._health_task.done():
            self._health_task = asyncio.create_task(
                self._health_loop(), name="worker-health-monitor"
            )

    async def stop_health_monitor(self) -> None:
        if self._health_task is not None and not self._health_task.done():
            self._health_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._health_task
        self._health_task = None

    def cleanup_expired_logs(self, *, now: datetime | None = None) -> int:
        """Delete expired log files while skipping logs of active instances and worker.log."""
        active_logs = [
            row.log_path
            for row in self._store.list_instances(active_only=True)
            if row.log_path
        ]
        return cleanup_old_logs(
            self._settings.logs_dir,
            now=now,
            exclude_paths=active_logs,
        )

    async def _health_loop(self) -> None:
        loop = asyncio.get_running_loop()
        last_log_cleanup = loop.time()
        log_cleanup_interval = 3600.0
        while True:
            await asyncio.sleep(self._settings.health_probe_interval_seconds)
            with contextlib.suppress(Exception):
                await self.probe_health_once()
            now_mono = loop.time()
            if now_mono - last_log_cleanup >= log_cleanup_interval:
                last_log_cleanup = now_mono
                with contextlib.suppress(Exception):
                    self.cleanup_expired_logs()

    def occupied_count(self) -> int:
        occupied = _occupied_states_set()
        return sum(1 for row in self._store.list_instances() if row.state in occupied)

    def snapshot_instances(self) -> list[InstanceSummary]:
        out: list[InstanceSummary] = []
        for row in self._store.list_instances(active_only=True):
            out.append(
                InstanceSummary(
                    instance_id=row.instance_id,
                    profile_id=row.profile_id,
                    profile_mode=ProfileMode(row.profile_mode),
                    state=InstanceState(row.state),
                    generation=row.generation,
                    fenced_epoch=row.fenced_epoch,
                    last_error=row.last_error,
                )
            )
        return out

    def transition_instance(self, instance_id: str, target: InstanceState) -> InstanceRow:
        """Strictly validate and apply an instance state transition."""
        row = self._store.get_instance(instance_id)
        if row is None:
            raise InstanceError(ErrorCode.NOT_FOUND, f"Instance {instance_id} not found")
        cur = InstanceState(row.state)
        try:
            assert_transition(cur, target)
        except InvalidStateTransitionError as exc:
            raise InstanceError(ErrorCode.INVALID_STATE_TRANSITION, str(exc)) from exc
        row.state = target.value
        row.updated_at = datetime.now(UTC).isoformat()
        if target == InstanceState.STOPPED:
            row.stopped_at = row.updated_at
            row.cleanup_pending = False
            row.tracked_pids = {}
        self._store.upsert_instance(row)
        return row

    async def create_instance(
        self,
        *,
        instance_id: str,
        profile_id: str,
        profile_mode: ProfileMode,
        lease_epoch: int = 0,
    ) -> InstanceRow:
        """Atomically check session/capacity/soft-limits/locks, launch CfT, and transition to READY."""
        self._settings.ensure_directories()

        try:
            user_data_dir = resolve_safe_subdir(self._settings.profiles_dir, profile_id)
            downloads_dir = resolve_safe_subdir(self._settings.downloads_dir, instance_id)
        except UnsafePathError as exc:
            raise InstanceError(ErrorCode.VALIDATION_FAILED, str(exc)) from exc

        _sid, _user, interactive = self._session_detector()
        if not interactive and not self._settings.allow_non_interactive:
            raise InstanceError(
                ErrorCode.FORBIDDEN,
                "Cannot start visible Chrome browser inside non-interactive Session 0",
                details={"reason": "non_interactive_session"},
            )

        log_path = get_instance_log_path(self._settings.logs_dir, instance_id)
        now_iso = datetime.now(UTC).isoformat()

        async with self._get_instance_lock(instance_id):
            # Critical section: serialize with profile dir cleanup, check capacity & acquire profile lock
            async with self._get_profile_dir_lock(profile_id), self._reserve_lock:
                self._stop_requested.discard(instance_id)
                existing = self._store.get_instance(instance_id)
                if existing is not None and existing.state != InstanceState.STOPPED.value:
                    # Idempotent CREATE_BROWSER by instance_id
                    return existing

                if self.occupied_count() >= self._settings.max_instances:
                    raise InstanceError(
                        ErrorCode.NODE_CAPACITY_REACHED,
                        f"Worker reached max_instances={self._settings.max_instances}",
                    )

                cpu_pct, avail_mb = self._resource_sampler()
                if avail_mb < self._settings.min_free_memory_mb:
                    raise InstanceError(
                        ErrorCode.RESOURCE_EXHAUSTED,
                        f"Available memory {avail_mb} MB < minimum {self._settings.min_free_memory_mb} MB",
                        details={"reason": "low_memory", "memory_available_mb": avail_mb},
                    )
                if cpu_pct >= self._settings.cpu_soft_limit_percent:
                    raise InstanceError(
                        ErrorCode.RESOURCE_EXHAUSTED,
                        f"CPU usage {cpu_pct:.1f}% >= soft limit "
                        f"{self._settings.cpu_soft_limit_percent:.1f}%",
                        details={"reason": "high_cpu", "cpu_percent": cpu_pct},
                    )

                lock_holder = self._store.get_profile_lock(profile_id)
                if lock_holder is not None and lock_holder != instance_id:
                    raise InstanceError(
                        ErrorCode.PROFILE_IN_USE,
                        f"Profile {profile_id} is locked by instance {lock_holder}",
                    )

                next_gen = (existing.generation + 1) if existing is not None else 1
                fenced = self._store.get_fenced_epoch(instance_id)
                row = InstanceRow(
                    instance_id=instance_id,
                    profile_id=profile_id,
                    profile_mode=profile_mode.value,
                    state=InstanceState.CREATING.value,
                    generation=next_gen,
                    fenced_epoch=fenced,
                    lease_epoch=lease_epoch,
                    pid=None,
                    process_create_time=None,
                    exe_path=str(self._settings.chrome_path),
                    user_data_dir=str(user_data_dir),
                    downloads_dir=str(downloads_dir),
                    cdp_port=None,
                    browser_ws_path=None,
                    log_path=str(log_path),
                    last_error=None,
                    last_exit_code=None,
                    created_at=now_iso,
                    updated_at=now_iso,
                    stopped_at=None,
                )
                self._store.upsert_instance(row)
                self._store.upsert_profile_lock(
                    profile_id=profile_id,
                    mode=profile_mode.value,
                    user_data_dir=str(user_data_dir),
                    lock_instance_id=instance_id,
                )

            # Transition CREATING -> STARTING and launch CfT under per-instance lock
            launched: LaunchedChrome | None = None
            try:
                row = self.transition_instance(instance_id, InstanceState.STARTING)

                def _record_spawned(pid: int, job: Win32JobObject) -> None:
                    self._jobs[instance_id] = job
                    row.pid = pid
                    try:
                        proc_info = psutil.Process(pid)
                        row.process_create_time = proc_info.create_time()
                        with contextlib.suppress(psutil.Error):
                            row.exe_path = proc_info.exe()
                    except psutil.Error:
                        pass
                    row.updated_at = datetime.now(UTC).isoformat()
                    self._store.upsert_instance(row)
                    self._capture_tree_pids(
                        instance_id,
                        pid,
                        job,
                        expected_create_time=row.process_create_time,
                    )

                launcher_kwargs: dict[str, Any] = {
                    "chrome_path": self._settings.chrome_path,
                    "user_data_dir": user_data_dir,
                    "downloads_dir": downloads_dir,
                    "log_path": log_path,
                    "start_timeout_seconds": self._settings.start_timeout_seconds,
                }
                launcher_params = inspect.signature(self._launcher).parameters
                if "on_spawned" in launcher_params:
                    launcher_kwargs["on_spawned"] = _record_spawned
                if "instance_id" in launcher_params:
                    launcher_kwargs["instance_id"] = instance_id

                launch_task = asyncio.create_task(self._launcher(**launcher_kwargs))
                self._inflight_starts[instance_id] = launch_task
                try:
                    launched = await launch_task
                finally:
                    self._inflight_starts.pop(instance_id, None)

                self._jobs[instance_id] = launched.job
                row.pid = launched.pid
                row.process_create_time = launched.create_time
                row.exe_path = launched.exe_path
                row.cdp_port = launched.cdp_port
                row.browser_ws_path = launched.browser_ws_path
                row.updated_at = datetime.now(UTC).isoformat()
                self._store.upsert_instance(row)
                self._capture_tree_pids(
                    instance_id,
                    launched.pid,
                    launched.job,
                    expected_create_time=launched.create_time,
                )

                if instance_id in self._stop_requested:
                    raise InstanceError(
                        ErrorCode.INTERNAL,
                        f"Instance {instance_id} aborted by concurrent stop during startup",
                    )

                row = self.transition_instance(instance_id, InstanceState.READY)
                await self._emit_event(
                    instance_id=instance_id,
                    generation=row.generation,
                    state=InstanceState.READY,
                    reason="started",
                )
                return row
            except BaseException as exc:
                self._inflight_starts.pop(instance_id, None)
                err_code = exc.code if isinstance(exc, ChromeLaunchError) else ErrorCode.INTERNAL
                cur_row = self._store.get_instance(instance_id)
                if isinstance(exc, ChromeLaunchError) and exc.alive_pids:
                    tracked = self._tracked_pids.setdefault(instance_id, {})
                    for apid, actime in exc.alive_pids.items():
                        if apid not in tracked or tracked[apid] is None:
                            tracked[apid] = actime
                    if cur_row is not None:
                        if cur_row.pid is None:
                            first_pid = next(iter(exc.alive_pids))
                            cur_row.pid = first_pid
                            cur_row.process_create_time = exc.alive_pids[first_pid]
                        cur_row.tracked_pids = dict(tracked)
                        self._store.upsert_instance(cur_row)
                cur_pid = cur_row.pid if cur_row is not None else None
                cur_ctime = cur_row.process_create_time if cur_row is not None else None
                cur_cdp_port = cur_row.cdp_port if cur_row is not None else None
                alive_pids, port_open = await self._terminate_and_verify_tree(
                    instance_id,
                    row=cur_row,
                    main_pid=cur_pid,
                    main_ctime=cur_ctime,
                    cdp_port=cur_cdp_port,
                )
                pid_alive = bool(alive_pids)
                if pid_alive or port_open:
                    async with self._reserve_lock:
                        fail_row = self._store.get_instance(instance_id)
                        if fail_row is not None:
                            fail_row.state = InstanceState.STOPPING.value
                            fail_row.last_error = "stop_verification_failed"
                            fail_row.cleanup_pending = True
                            fail_row.updated_at = datetime.now(UTC).isoformat()
                            self._store.upsert_instance(fail_row)
                    raise InstanceError(
                        ErrorCode.INTERNAL,
                        f"Instance {instance_id} failed startup abort verification "
                        f"(pid_alive={pid_alive}, alive_pids={alive_pids}, port_open={port_open})",
                    ) from exc

                self._close_job_tracking(instance_id)
                async with self._reserve_lock:
                    cur_row = self._store.get_instance(instance_id)
                    if cur_row is not None and cur_row.state != InstanceState.STOPPED.value:
                        cur_row.state = InstanceState.FAILED.value
                        cur_row.last_error = str(exc)
                        cur_row.updated_at = datetime.now(UTC).isoformat()
                        self._store.upsert_instance(cur_row)
                        cur_row.state = InstanceState.STOPPED.value
                        cur_row.stopped_at = cur_row.updated_at
                        self._store.upsert_instance(cur_row)
                    self._store.release_profile_lock(profile_id, instance_id)
                if isinstance(exc, ChromeLaunchError):
                    raise InstanceError(err_code, str(exc)) from exc
                if isinstance(exc, InstanceError):
                    raise
                if isinstance(exc, asyncio.CancelledError):
                    raise InstanceError(
                        ErrorCode.INTERNAL, f"Instance {instance_id} launch stopped"
                    ) from exc
                raise InstanceError(ErrorCode.INTERNAL, f"Failed creating browser: {exc}") from exc

    async def _delete_dir_strict(self, path: Path) -> None:
        """Delete a profile directory strictly, raising InstanceError if removal fails."""
        if not await asyncio.to_thread(path.exists):
            return
        try:
            await asyncio.to_thread(shutil.rmtree, path, ignore_errors=False)
        except OSError as exc:
            raise InstanceError(
                ErrorCode.INTERNAL,
                f"Failed deleting profile directory {path}: {exc}",
            ) from exc
        if await asyncio.to_thread(path.exists):
            raise InstanceError(
                ErrorCode.INTERNAL,
                f"Profile directory still present after deletion: {path}",
            )

    async def _delete_profile_dir_if_unlocked(
        self,
        profile_id: str,
        path: Path,
        *,
        allowed_holder: str | None = None,
    ) -> None:
        """Delete a profile dir while holding its per-profile lock and verifying no active holder."""
        async with self._get_profile_dir_lock(profile_id):
            async with self._reserve_lock:
                lock_holder = self._store.get_profile_lock(profile_id)
                if lock_holder is not None and lock_holder != allowed_holder:
                    raise InstanceError(
                        ErrorCode.PROFILE_IN_USE,
                        f"Profile {profile_id} is locked by instance {lock_holder}",
                    )
                for other in self._store.list_instances():
                    if (
                        other.profile_id == profile_id
                        and other.instance_id != allowed_holder
                        and other.state != InstanceState.STOPPED.value
                    ):
                        raise InstanceError(
                            ErrorCode.PROFILE_IN_USE,
                            f"Profile {profile_id} is in use by instance {other.instance_id}",
                        )
            await self._delete_dir_strict(path)

    async def stop_instance(
        self,
        instance_id: str,
        *,
        profile_id: str | None = None,
        generation: int | None = None,
        reason: str = "requested",
        delete_profile_dir: bool = False,
    ) -> InstanceRow | None:
        """Stop Chrome gracefully via Browser.close, then force kill process tree and clean up."""
        peek = self._store.get_instance(instance_id)
        if peek is not None and generation is not None and peek.generation != generation:
            raise InstanceError(
                ErrorCode.STALE_EPOCH,
                f"Generation mismatch for {instance_id}: expected {peek.generation}, "
                f"got {generation}",
            )
        self._stop_requested.add(instance_id)
        inflight = self._inflight_starts.get(instance_id)
        if inflight is not None and not inflight.done():
            inflight.cancel()
        try:
            async with self._get_instance_lock(instance_id):
                return await self._stop_instance_locked(
                    instance_id,
                    profile_id=profile_id,
                    generation=generation,
                    reason=reason,
                    delete_profile_dir=delete_profile_dir,
                )
        finally:
            self._stop_requested.discard(instance_id)

    async def _stop_instance_locked(
        self,
        instance_id: str,
        *,
        profile_id: str | None = None,
        generation: int | None = None,
        reason: str = "requested",
        delete_profile_dir: bool = False,
    ) -> InstanceRow | None:
        row = self._store.get_instance(instance_id)
        if row is None:
            if delete_profile_dir:
                target_dir_id = profile_id or instance_id
                try:
                    p_dir = resolve_safe_subdir(self._settings.profiles_dir, target_dir_id)
                except UnsafePathError as exc:
                    raise InstanceError(ErrorCode.VALIDATION_FAILED, str(exc)) from exc
                await self._delete_profile_dir_if_unlocked(
                    target_dir_id, p_dir, allowed_holder=None
                )
            return None
        if generation is not None and row.generation != generation:
            raise InstanceError(
                ErrorCode.STALE_EPOCH,
                f"Generation mismatch for {instance_id}: expected {row.generation}, "
                f"got {generation}",
            )
        if row.state == InstanceState.STOPPED.value:
            if delete_profile_dir:
                await self._delete_profile_dir_if_unlocked(
                    row.profile_id, Path(row.user_data_dir), allowed_holder=None
                )
            return row

        cur_state = InstanceState(row.state)
        if cur_state in {InstanceState.READY, InstanceState.BUSY, InstanceState.UNHEALTHY}:
            row = self.transition_instance(instance_id, InstanceState.STOPPING)

        # Snapshot full process tree & job members BEFORE graceful close in case parent exits first
        job = self._jobs.get(instance_id)
        if job is None:
            job = self._attach_existing_job_if_present(instance_id, row=row)
        can_kill_main, _unverified_stop, verified_stop_ctime = (
            self._can_terminate_main_pid_with_ctime(row)
        )
        if can_kill_main and row.process_create_time is None and verified_stop_ctime is not None:
            row.process_create_time = verified_stop_ctime
            self._store.upsert_instance(row)
        effective_stop_ctime = (
            row.process_create_time if row.process_create_time is not None else verified_stop_ctime
        )
        stop_main_tree: dict[int, float | None] = {}
        stop_main_cap_ok = True
        if can_kill_main and row.pid is not None:
            stop_main_tree, stop_main_cap_ok = self._call_capture_process_tree_verified(
                row.pid, expected_create_time=effective_stop_ctime
            )
            if job is None and row.pid not in stop_main_tree:
                # Without a Job Object, main_pid exiting before child enumeration leaves
                # any surviving children unverified.
                stop_main_cap_ok = False
        tracked_stop, stop_cap_ok = self._capture_tree_pids_verified(
            instance_id,
            None,
            job,
            expected_create_time=effective_stop_ctime,
            row=row,
        )
        if can_kill_main and row.pid is not None:
            for k, ct in stop_main_tree.items():
                self._merge_verified_pid(tracked_stop, k, ct)
            if effective_stop_ctime is not None:
                tracked_stop.setdefault(row.pid, effective_stop_ctime)
            else:
                tracked_stop.setdefault(row.pid, None)
            self._persist_tracked_pids(instance_id, tracked_stop, row=row)
        if not (stop_cap_ok and stop_main_cap_ok):
            self._set_tree_unverified(instance_id, True, row=row)

        # 1) Graceful Browser.close over CDP if reachable
        if row.cdp_port and row.browser_ws_path and (row.pid is None or can_kill_main):
            with contextlib.suppress(Exception):
                await self._cdp_close_fn(
                    row.cdp_port,
                    row.browser_ws_path,
                    deadline_seconds=min(3.0, self._settings.stop_grace_seconds),
                )

        # 2) Wait briefly for graceful exit of entire process tree before hard termination
        if (row.pid is not None and can_kill_main) or self._tracked_pids.get(instance_id):
            deadline = asyncio.get_running_loop().time() + min(2.0, self._settings.stop_grace_seconds)
            while asyncio.get_running_loop().time() < deadline:
                graceful_alive, graceful_unverified = self._collect_alive_status(
                    instance_id, row.pid, effective_stop_ctime, self._jobs.get(instance_id)
                )
                if (
                    not graceful_alive
                    and not graceful_unverified
                    and instance_id not in self._tree_unverified
                ):
                    break
                await asyncio.sleep(0.1)

        # 3 & 4) Force terminate Job Object + verified process tree + orphans and verify full exit
        alive_pids, port_open = await self._terminate_and_verify_tree(
            instance_id,
            row=row,
            main_pid=row.pid,
            main_ctime=effective_stop_ctime,
            cdp_port=row.cdp_port,
        )
        pid_alive = bool(alive_pids)
        if pid_alive or port_open:
            row.state = InstanceState.STOPPING.value
            row.last_error = "stop_verification_failed"
            row.cleanup_pending = True
            row.tree_unverified = instance_id in self._tree_unverified
            row.job_open_unverified = instance_id in self._job_open_unverified
            row.updated_at = datetime.now(UTC).isoformat()
            self._store.upsert_instance(row)
            raise InstanceError(
                ErrorCode.INTERNAL,
                f"Instance {instance_id} failed stop verification "
                f"(pid_alive={pid_alive}, alive_pids={alive_pids}, port_open={port_open})",
            )

        self._close_job_tracking(instance_id)

        # 5) Clean up ephemeral / deleted profile dir (strictly verified) & download dir
        is_ephemeral = row.profile_mode == ProfileMode.EPHEMERAL.value or delete_profile_dir
        if is_ephemeral:
            await self._delete_profile_dir_if_unlocked(
                row.profile_id, Path(row.user_data_dir), allowed_holder=instance_id
            )
        with contextlib.suppress(OSError):
            await asyncio.to_thread(shutil.rmtree, row.downloads_dir, True)

        async with self._reserve_lock:
            self._store.release_profile_lock(row.profile_id, instance_id)
            row.last_error = reason if reason != "requested" else row.last_error
            row.cleanup_pending = False
            row.tree_unverified = False
            row.job_open_unverified = False
            row.state = InstanceState.STOPPED.value
            row.stopped_at = datetime.now(UTC).isoformat()
            row.updated_at = row.stopped_at
            self._store.upsert_instance(row)
        self._cdp_fail_streaks.pop(instance_id, None)
        await self._emit_event(
            instance_id=instance_id,
            generation=row.generation,
            state=InstanceState.STOPPED,
            reason=reason,
        )
        return row

    async def get_browser_info(self, instance_id: str, *, include_targets: bool = False) -> dict[str, Any]:
        row = self._store.get_instance(instance_id)
        if row is None:
            raise InstanceError(ErrorCode.NOT_FOUND, f"Instance {instance_id} not found")
        info: dict[str, Any] = {
            "instance_id": row.instance_id,
            "profile_id": row.profile_id,
            "profile_mode": row.profile_mode,
            "state": row.state,
            "generation": row.generation,
            "fenced_epoch": row.fenced_epoch,
            "updated_at": row.updated_at,
            "last_error": row.last_error,
        }
        if include_targets and row.cdp_port and row.state in (
            InstanceState.READY.value,
            InstanceState.BUSY.value,
        ):
            raw_targets = await fetch_targets(row.cdp_port, deadline_seconds=5.0)
            info["targets"] = [
                {
                    "id": t.get("id", ""),
                    "type": t.get("type", ""),
                    "title": t.get("title", ""),
                    "url": t.get("url", ""),
                }
                for t in raw_targets
                if t.get("type") == "page"
            ]
        return info

    def resolve_local_cdp_target(self, instance_id: str, *, generation: int) -> tuple[int, str]:
        """Resolve local loopback CDP port and browser WS path solely from local store."""
        row = self._store.get_instance(instance_id)
        if row is None or row.cdp_port is None or row.browser_ws_path is None:
            raise InstanceError(ErrorCode.NOT_FOUND, f"Instance {instance_id} has no active CDP endpoint")
        if row.state not in {InstanceState.READY.value, InstanceState.BUSY.value}:
            raise InstanceError(
                ErrorCode.INVALID_STATE_TRANSITION,
                f"Instance {instance_id} is in state {row.state}",
            )
        if row.generation != generation:
            raise InstanceError(
                ErrorCode.STALE_EPOCH,
                f"Generation mismatch: expected {row.generation}, got {generation}",
            )
        return row.cdp_port, row.browser_ws_path

    async def _finish_crash_or_pending_cleanup(self, row: InstanceRow) -> None:
        """Terminate & verify tree exit for crashed/pending-cleanup instance; retry safely if still live."""
        alive_pids, port_open = await self._terminate_and_verify_tree(
            row.instance_id,
            row=row,
            main_pid=row.pid,
            main_ctime=row.process_create_time,
            cdp_port=row.cdp_port,
        )
        if alive_pids or port_open:
            row.state = InstanceState.STOPPING.value
            row.cleanup_pending = True
            row.tree_unverified = row.instance_id in self._tree_unverified
            row.job_open_unverified = row.instance_id in self._job_open_unverified
            if not row.last_error:
                row.last_error = "stop_verification_failed"
            row.updated_at = datetime.now(UTC).isoformat()
            self._store.upsert_instance(row)
            log.warning(
                "health_crash_cleanup_incomplete",
                instance_id=row.instance_id,
                alive_pids=alive_pids,
                port_open=port_open,
            )
            return

        self._close_job_tracking(row.instance_id)
        if row.profile_mode == ProfileMode.EPHEMERAL.value:
            try:
                await self._delete_dir_strict(Path(row.user_data_dir))
            except InstanceError as exc:
                row.state = InstanceState.STOPPING.value
                row.cleanup_pending = True
                row.last_error = str(exc)
                row.updated_at = datetime.now(UTC).isoformat()
                self._store.upsert_instance(row)
                return
        with contextlib.suppress(OSError):
            await asyncio.to_thread(shutil.rmtree, row.downloads_dir, True)
        async with self._reserve_lock:
            self._store.release_profile_lock(row.profile_id, row.instance_id)
        row.cleanup_pending = False
        row = self.transition_instance(row.instance_id, InstanceState.STOPPED)
        await self._emit_event(
            instance_id=row.instance_id,
            generation=row.generation,
            state=InstanceState.STOPPED,
            reason="crash_cleanup_complete",
            diagnostic_log_path=row.log_path,
        )

    async def probe_health_once(self) -> None:
        """Probe process liveness, retry incomplete cleanups, and monitor CDP readiness."""
        for snapshot in self._store.list_instances(active_only=True):
            if snapshot.state == InstanceState.STOPPING.value:
                if not snapshot.cleanup_pending:
                    continue
                async with self._get_instance_lock(snapshot.instance_id):
                    row = self._store.get_instance(snapshot.instance_id)
                    if (
                        row is not None
                        and row.state == InstanceState.STOPPING.value
                        and row.cleanup_pending
                    ):
                        await self._finish_crash_or_pending_cleanup(row)
                continue

            if snapshot.state not in {
                InstanceState.READY.value,
                InstanceState.BUSY.value,
                InstanceState.UNHEALTHY.value,
            }:
                continue
            async with self._get_instance_lock(snapshot.instance_id):
                row = self._store.get_instance(snapshot.instance_id)
                if row is None or row.state not in {
                    InstanceState.READY.value,
                    InstanceState.BUSY.value,
                    InstanceState.UNHEALTHY.value,
                }:
                    continue
                if row.pid is None:
                    continue

                alive = False
                exit_code: int | None = None
                try:
                    proc = psutil.Process(row.pid)
                    ctime_ok = row.process_create_time is None or (
                        abs(proc.create_time() - row.process_create_time)
                        <= PROCESS_CREATE_TIME_TOLERANCE_SECONDS
                    )
                    alive = ctime_ok and proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
                except psutil.NoSuchProcess:
                    alive = False
                except (psutil.Error, OSError):
                    alive = True

                if not alive:
                    # Chrome exited unexpectedly -> record FAILED, then reuse full tree exit verification
                    was_busy = row.state == InstanceState.BUSY.value
                    self._cdp_fail_streaks.pop(row.instance_id, None)
                    if row.state != InstanceState.UNHEALTHY.value:
                        row = self.transition_instance(row.instance_id, InstanceState.UNHEALTHY)
                    row = self.transition_instance(row.instance_id, InstanceState.FAILED)
                    row.last_error = f"chrome_exited_unexpectedly:was_busy={was_busy}"
                    row.last_exit_code = exit_code
                    row.cleanup_pending = True
                    self._store.upsert_instance(row)
                    await self._emit_event(
                        instance_id=row.instance_id,
                        generation=row.generation,
                        state=InstanceState.FAILED,
                        reason="chrome_crashed",
                        exit_code=exit_code,
                        diagnostic_log_path=row.log_path,
                    )
                    await self._finish_crash_or_pending_cleanup(row)
                    continue

                # Process alive: refresh persisted child tree snapshot & check CDP responsiveness
                self._capture_tree_pids(
                    row.instance_id,
                    row.pid,
                    self._jobs.get(row.instance_id),
                    expected_create_time=row.process_create_time,
                    row=row,
                )
                cdp_ok = False
                if row.cdp_port and row.browser_ws_path:
                    try:
                        await self._cdp_version_fn(
                            row.cdp_port,
                            row.browser_ws_path,
                            deadline_seconds=self._settings.health_probe_timeout_seconds,
                        )
                        cdp_ok = True
                    except Exception:
                        cdp_ok = False

                if cdp_ok:
                    self._cdp_fail_streaks[row.instance_id] = 0
                    if row.state == InstanceState.UNHEALTHY.value:
                        row = self.transition_instance(row.instance_id, InstanceState.READY)
                        row.last_error = None
                        self._store.upsert_instance(row)
                        await self._emit_event(
                            instance_id=row.instance_id,
                            generation=row.generation,
                            state=InstanceState.READY,
                            reason="cdp_recovered",
                        )
                else:
                    streak = self._cdp_fail_streaks.get(row.instance_id, 0) + 1
                    self._cdp_fail_streaks[row.instance_id] = streak
                    if streak >= 2 and row.state in {InstanceState.READY.value, InstanceState.BUSY.value}:
                        row = self.transition_instance(row.instance_id, InstanceState.UNHEALTHY)
                        row.last_error = "cdp_probe_timeout"
                        self._store.upsert_instance(row)
                        await self._emit_event(
                            instance_id=row.instance_id,
                            generation=row.generation,
                            state=InstanceState.UNHEALTHY,
                            reason="cdp_probe_timeout",
                        )

    def _discover_cross_restart_children(
        self,
        row: InstanceRow,
        *,
        expected_exe: str,
        include_pid_scan: bool = True,
    ) -> dict[int, float | None]:
        """Re-attach named Job Object and discover surviving children across Worker restarts."""
        tracked = self._tracked_pids.setdefault(row.instance_id, {})
        if row.tracked_pids:
            for k, ct in row.tracked_pids.items():
                if k not in tracked or tracked[k] is None:
                    tracked[k] = ct

        job = self._jobs.get(row.instance_id)
        if job is None:
            job = self._attach_existing_job_if_present(row.instance_id, row=row)

        if job is not None:
            if hasattr(job, "active_pid_times"):
                verified_job_pids, _query_ok = job.active_pid_times()
                for jpid, jctime in verified_job_pids.items():
                    self._merge_verified_pid(tracked, jpid, jctime)
            else:
                for jpid in job.active_pids():
                    jctime_opt: float | None = None
                    with contextlib.suppress(psutil.Error):
                        jctime_opt = psutil.Process(jpid).create_time()
                    self._merge_verified_pid(tracked, jpid, jctime_opt)

        # Expand descendants of any surviving tracked child (excluding unrelated/main row.pid)
        for spid, sctime in list(tracked.items()):
            if spid == row.pid or sctime is None:
                continue
            sub_tree, sub_complete = self._call_capture_process_tree_verified(
                spid, expected_create_time=sctime
            )
            if not sub_complete:
                self._set_tree_unverified(row.instance_id, True, row=row)
            for k, ct in sub_tree.items():
                self._merge_verified_pid(tracked, k, ct)

        if include_pid_scan:
            seen_scan_exes: set[str] = set()
            for raw_scan_exe in (row.exe_path, expected_exe):
                if not raw_scan_exe:
                    continue
                try:
                    norm_scan = os.path.normcase(os.path.normpath(str(Path(raw_scan_exe).resolve())))
                except (OSError, ValueError):
                    norm_scan = os.path.normcase(os.path.normpath(raw_scan_exe))
                if norm_scan in seen_scan_exes:
                    continue
                seen_scan_exes.add(norm_scan)
                found = find_instance_related_pids(
                    expected_exe=raw_scan_exe,
                    user_data_dir=row.user_data_dir,
                    instance_id=row.instance_id,
                )
                for pid_k, ctime_v in found.items():
                    self._merge_verified_pid(tracked, pid_k, ctime_v)

        self._persist_tracked_pids(row.instance_id, tracked, row=row)
        return tracked

    @staticmethod
    def _allowed_instance_exes(row: InstanceRow, expected_exe: str) -> set[str]:
        """Return normalized executables belonging to this instance (configured and recorded)."""
        allowed: set[str] = set()
        for raw_exe in (expected_exe, row.exe_path):
            if not raw_exe:
                continue
            try:
                allowed.add(os.path.normcase(os.path.normpath(str(Path(raw_exe).resolve()))))
            except (OSError, ValueError):
                allowed.add(os.path.normcase(os.path.normpath(raw_exe)))
        return allowed

    @staticmethod
    def _is_live_mismatched_direct_child(
        pid: int, parent_pid: int, allowed_exes: set[str]
    ) -> bool:
        """Return True if pid is a live non-Chrome child spawned by mismatched parent_pid."""
        if pid == parent_pid or not allowed_exes:
            return False
        try:
            parent_proc = psutil.Process(parent_pid)
            child_proc = psutil.Process(pid)
            if child_proc.ppid() != parent_pid:
                return False
            if child_proc.create_time() < parent_proc.create_time():
                return False
            child_exe = child_proc.exe()
        except (psutil.Error, OSError):
            return False
        if not child_exe:
            return False
        try:
            resolved_child = os.path.normcase(os.path.normpath(str(Path(child_exe).resolve())))
        except (OSError, ValueError):
            return False
        return resolved_child not in allowed_exes

    async def _cleanup_and_finalize_dead_recovery(
        self,
        row: InstanceRow,
        *,
        reason: str,
        include_main: bool = False,
        skip_mismatched_direct_children_of: int | None = None,
    ) -> None:
        """Verify all descendants, named Job Object & port exited and finish dir cleanup before STOPPED."""
        expected_exe = str(self._settings.chrome_path.resolve()).lower()
        allowed_exes = self._allowed_instance_exes(row, expected_exe)
        tracked = self._discover_cross_restart_children(row, expected_exe=expected_exe)
        job = self._jobs.get(row.instance_id)

        # If row.pid itself is confirmed to belong to this instance (via Job Object or exact scan),
        # never exclude it from termination and exit verification.
        if not include_main and row.pid is not None:
            if job is not None:
                init_job_pids, _ = job.active_pids_verified()
                if row.pid in init_job_pids:
                    include_main = True
            if not include_main:
                for raw_exe in (row.exe_path, expected_exe):
                    if not raw_exe:
                        continue
                    related = find_instance_related_pids(
                        expected_exe=raw_exe,
                        user_data_dir=row.user_data_dir,
                        instance_id=row.instance_id,
                    )
                    if row.pid in related:
                        include_main = True
                        break

        if job is not None:
            job.terminate()

        descendants = {
            p: ct
            for p, ct in tracked.items()
            if (include_main or p != row.pid)
            and (
                skip_mismatched_direct_children_of is None
                or not self._is_live_mismatched_direct_child(
                    p, skip_mismatched_direct_children_of, allowed_exes
                )
            )
        }
        verified_descendants = {p: ct for p, ct in descendants.items() if ct is not None}
        if verified_descendants:
            kill_pid_map(verified_descendants, timeout=2.0)

        init_job_alive, init_job_ok = job.active_pids_verified() if job is not None else ([], True)
        if descendants or init_job_alive or not init_job_ok or row.instance_id in self._job_open_unverified:
            deadline = asyncio.get_running_loop().time() + 3.0
            while asyncio.get_running_loop().time() < deadline:
                if job is None and row.instance_id in self._job_open_unverified:
                    reopened, _open_unverified = Win32JobObject.open_existing_verified(
                        f"Local\\rbp-job-{row.instance_id}"
                    )
                    if reopened is not None:
                        self._jobs[row.instance_id] = reopened
                        self._set_job_open_unverified(row.instance_id, False, row=row)
                        job = reopened
                        job.terminate()
                alive_desc = (
                    find_alive_pid_map(descendants, pid_exists_fn=psutil.pid_exists)
                    if descendants
                    else []
                )
                job_pids, job_query_ok = (
                    job.active_pids_verified() if job is not None else ([], True)
                )
                job_alive = [jp for jp in job_pids if include_main or jp != row.pid]
                if (
                    not alive_desc
                    and not job_alive
                    and job_query_ok
                    and row.instance_id not in self._job_open_unverified
                    and row.instance_id not in self._tree_unverified
                ):
                    break
                await asyncio.sleep(0.1)

        alive_descendants = (
            find_alive_pid_map(descendants, pid_exists_fn=psutil.pid_exists)
            if descendants
            else []
        )
        final_job_pids, final_job_ok = job.active_pids_verified() if job is not None else ([], True)
        job_alive = [jp for jp in final_job_pids if include_main or jp != row.pid]
        job_unverified = (not final_job_ok) or (row.instance_id in self._job_open_unverified)
        tree_unverified = row.instance_id in self._tree_unverified
        port_open = row.cdp_port is not None and not is_port_closed(row.cdp_port)
        if alive_descendants or job_alive or job_unverified or tree_unverified or port_open:
            self._mark_recovery_stopping_held(
                row,
                "recovery_descendants_alive"
                if (alive_descendants or job_alive or job_unverified or tree_unverified)
                else "recovery_port_still_open",
            )
            return

        if row.profile_mode == ProfileMode.EPHEMERAL.value:
            try:
                await self._delete_dir_strict(Path(row.user_data_dir))
            except InstanceError:
                self._mark_recovery_stopping_held(row, "recovery_dir_cleanup_failed")
                return
        with contextlib.suppress(OSError):
            await asyncio.to_thread(shutil.rmtree, row.downloads_dir, True)
        self._close_job_tracking(row.instance_id)
        self._mark_recovery_failed_then_stopped(row, reason)

    async def recover_on_startup(self) -> list[InstanceRow]:
        """Re-verify surviving Chrome processes after Worker restart; safely quarantine mismatches."""
        cur_boot = float(psutil.boot_time())
        cur_boot_id = self._boot_id_detector()
        cur_sid, _user, _interactive = self._session_detector()
        prev_boot_id = self._store.get_metadata("boot_id")
        prev_sid = self._store.get_metadata("windows_session_id")

        # Confirm OS reboot strictly via same-source, clock-independent boot_id.
        rebooted = (
            cur_boot_id is not None
            and prev_boot_id is not None
            and cur_boot_id.partition(":")[0] == prev_boot_id.partition(":")[0]
            and cur_boot_id != prev_boot_id
        )
        # Atomically persist new boot/session markers and clear stale boot-cycle flags on reboot
        # so an interruption mid-recovery cannot lose the reboot cleanup state.
        self._store.commit_boot_transition(
            boot_id=cur_boot_id,
            boot_time=f"{cur_boot:.6f}",
            session_id=str(cur_sid),
            clear_stale_boot_flags=rebooted,
        )

        session_changed = prev_sid is not None and prev_sid != str(cur_sid)
        can_reattach = (not rebooted) and (not session_changed)

        recovered: list[InstanceRow] = []
        expected_exe = str(self._settings.chrome_path.resolve()).lower()

        for row in self._store.list_instances(active_only=True):
            if row.tracked_pids:
                self._tracked_pids[row.instance_id] = dict(row.tracked_pids)
            if rebooted:
                self._job_open_unverified.discard(row.instance_id)
                self._tree_unverified.discard(row.instance_id)
            else:
                if row.tree_unverified or (
                    row.last_error == "recovery_tree_unverified" and row.cleanup_pending
                ):
                    self._tree_unverified.add(row.instance_id)
                if row.job_open_unverified or (
                    row.last_error == "recovery_job_open_unverified" and row.cleanup_pending
                ):
                    self._job_open_unverified.add(row.instance_id)

            if row.pid is None:
                await self._cleanup_and_finalize_dead_recovery(row, reason="recovery_process_not_spawned")
                continue

            identity, verified_ctime, matches_configured_exe = (
                self._inspect_process_identity_with_meta(row, expected_exe)
            )
            port_closed = row.cdp_port is None or is_port_closed(row.cdp_port)

            if identity == "EXITED":
                await self._cleanup_and_finalize_dead_recovery(row, reason="recovery_process_exited")
                continue

            if identity in {"SYNTHETIC_ALIVE", "UNKNOWN"}:
                # Process cannot be inspected safely (e.g. AccessDenied): NEVER kill and NEVER unlock.
                # Retain the named Job Object (or record open failure) for subsequent cleanup retries.
                self._attach_existing_job_if_present(row.instance_id, row=row)
                self._mark_recovery_stopping_held(row, "recovery_identity_unverified")
                continue

            if identity == "REUSED":
                await self._cleanup_and_finalize_dead_recovery(
                    row, reason="recovery_verification_failed"
                )
                continue

            if identity == "MISMATCH":
                if row.process_create_time is not None and port_closed:
                    await self._cleanup_and_finalize_dead_recovery(
                        row,
                        reason="recovery_verification_failed",
                        skip_mismatched_direct_children_of=row.pid,
                    )
                else:
                    self._attach_existing_job_if_present(row.instance_id, row=row)
                    self._mark_recovery_stopping_held(row, "recovery_unverified_process_alive")
                continue

            # identity == "MATCH": backfill create_time from the ALREADY-verified inspection snapshot
            if row.process_create_time is None and verified_ctime is not None:
                row.process_create_time = verified_ctime
                self._store.upsert_instance(row)

            self._discover_cross_restart_children(row, expected_exe=expected_exe)

            cdp_live = False
            can_reattach_row = can_reattach and matches_configured_exe
            if can_reattach_row and row.state in {
                InstanceState.READY.value,
                InstanceState.BUSY.value,
                InstanceState.UNHEALTHY.value,
            } and row.cdp_port and row.browser_ws_path:
                try:
                    ver = await fetch_json_version(row.cdp_port, deadline_seconds=3.0)
                    expected_ws = f"ws://127.0.0.1:{row.cdp_port}{row.browser_ws_path}"
                    if ver.get("webSocketDebuggerUrl") == expected_ws:
                        await self._cdp_version_fn(
                            row.cdp_port, row.browser_ws_path, deadline_seconds=3.0
                        )
                        cdp_live = True
                except Exception:
                    cdp_live = False

            if cdp_live:
                if row.instance_id in self._job_open_unverified:
                    self._mark_recovery_stopping_held(row, "recovery_job_open_unverified")
                    continue
                job = self._jobs.get(row.instance_id)
                created_new_job = False
                if job is None:
                    job = Win32JobObject(
                        name=f"Local\\rbp-job-{row.instance_id}", inheritable=True
                    )
                    created_new_job = True
                tree_unverified = False
                if sys.platform == "win32":
                    any_assigned = False
                    query_failed = False
                    assigned = False
                    assigned_without_handle = False
                    for _attempt in range(5):
                        if row.process_create_time is None or not self._pid_identity_matches(
                            row.pid, row.process_create_time
                        ):
                            assigned = False
                            break

                        live_tree, main_enum_ok = self._call_capture_process_tree_verified(
                            row.pid, expected_create_time=row.process_create_time
                        )
                        if not main_enum_ok:
                            tree_unverified = True
                        tracked_map = self._tracked_pids.get(row.instance_id, {})
                        for spid, sctime in list(tracked_map.items()):
                            if spid == row.pid:
                                continue
                            if sctime is None:
                                if psutil.pid_exists(spid):
                                    tree_unverified = True
                                continue
                            self._merge_verified_pid(live_tree, spid, sctime)

                        # Iteratively expand descendants of every discovered live PID
                        visited_reattach: set[tuple[int, float]] = set()
                        while True:
                            pending_reattach = [
                                (spid, sctime)
                                for spid, sctime in list(live_tree.items())
                                if spid != row.pid
                                and sctime is not None
                                and (spid, sctime) not in visited_reattach
                            ]
                            if not pending_reattach:
                                break
                            for spid, sctime in pending_reattach:
                                visited_reattach.add((spid, sctime))
                                sub_tree, sub_enum_ok = self._call_capture_process_tree_verified(
                                    spid, expected_create_time=sctime
                                )
                                if not sub_enum_ok:
                                    tree_unverified = True
                                for k, ct in sub_tree.items():
                                    self._merge_verified_pid(live_tree, k, ct)

                        live_tree[row.pid] = row.process_create_time
                        if any(
                            ct is None and psutil.pid_exists(p) for p, ct in live_tree.items()
                        ):
                            tree_unverified = True

                        if tree_unverified:
                            assigned = False
                            break

                        required_pids = {row.pid} | set(
                            find_alive_pid_map(live_tree, pid_exists_fn=psutil.pid_exists)
                        )
                        active_in_job, query_ok = job.active_pids_verified()
                        if not query_ok:
                            query_failed = True
                            assigned = False
                            break

                        active_set = set(active_in_job)
                        ordered_required = [
                            row.pid,
                            *(p for p in sorted(required_pids) if p != row.pid),
                        ]
                        if job.handle:
                            missing_pids = [p for p in ordered_required if p not in active_set]
                        else:
                            missing_pids = [] if assigned_without_handle else ordered_required

                        if not missing_pids:
                            assigned = True
                            break

                        round_ok = True
                        for req_pid in missing_pids:
                            req_ctime = (
                                row.process_create_time
                                if req_pid == row.pid
                                else live_tree.get(req_pid)
                            )
                            if self._call_job_assign_pid(
                                job, req_pid, expected_create_time=req_ctime
                            ):
                                any_assigned = True
                            else:
                                round_ok = False
                                break
                        if not round_ok:
                            assigned = False
                            break
                        if not job.handle:
                            assigned_without_handle = True

                    if not assigned:
                        if created_new_job:
                            if any_assigned or query_failed:
                                # Keep handle so cleanup can terminate/verify job membership.
                                self._jobs[row.instance_id] = job
                            else:
                                job.close()
                        if tree_unverified:
                            self._set_tree_unverified(row.instance_id, True, row=row)
                            self._mark_recovery_stopping_held(row, "recovery_tree_unverified")
                            continue
                        cdp_live = False
                if cdp_live:
                    self._set_tree_unverified(row.instance_id, False, row=row)
                    self._jobs[row.instance_id] = job
                    self._capture_tree_pids(
                        row.instance_id,
                        row.pid,
                        job,
                        expected_create_time=row.process_create_time,
                        row=row,
                    )
                    recovered.append(row)
                    log.info("worker_recovered_instance", instance_id=row.instance_id, pid=row.pid)
                    continue

            alive_pids, port_open = await self._terminate_and_verify_tree(
                row.instance_id,
                row=row,
                main_pid=row.pid,
                main_ctime=row.process_create_time,
                cdp_port=row.cdp_port,
            )
            if alive_pids or port_open:
                self._mark_recovery_stopping_held(row, "recovery_stop_verification_failed")
                continue
            if row.profile_mode == ProfileMode.EPHEMERAL.value:
                try:
                    await self._delete_dir_strict(Path(row.user_data_dir))
                except InstanceError:
                    self._mark_recovery_stopping_held(row, "recovery_dir_cleanup_failed")
                    continue
            with contextlib.suppress(OSError):
                await asyncio.to_thread(shutil.rmtree, row.downloads_dir, True)
            self._close_job_tracking(row.instance_id)
            fail_reason = (
                "session_or_boot_reset" if not can_reattach else "recovery_verification_failed"
            )
            self._mark_recovery_failed_then_stopped(row, fail_reason)
        return recovered

    @classmethod
    def _match_process_metadata(
        cls,
        row: InstanceRow,
        expected_exe: str,
        *,
        require_create_time: bool = True,
    ) -> bool:
        if row.pid is None or (require_create_time and row.process_create_time is None):
            return False
        if expected_exe != expected_exe.lower():
            expected_exe = expected_exe.lower()
        try:
            proc = psutil.Process(row.pid)
            if row.process_create_time is not None:
                if (
                    abs(proc.create_time() - row.process_create_time)
                    > PROCESS_CREATE_TIME_TOLERANCE_SECONDS
                ):
                    return False
            exe = os.path.normcase(os.path.normpath(str(Path(proc.exe()).resolve())))
            if exe not in cls._allowed_instance_exes(row, expected_exe):
                return False
            if not cmdline_matches_user_data_dir(proc.cmdline(), row.user_data_dir):
                return False
            return True
        except (psutil.Error, OSError):
            return False

    async def _verify_surviving_process(
        self, row: InstanceRow, expected_exe: str
    ) -> tuple[bool, bool]:
        """Verify PID, create_time, exe, --user-data-dir cmdline, and live CDP."""
        if self._inspect_process_identity(row, expected_exe.lower()) != "MATCH":
            return False, False
        if not row.cdp_port or not row.browser_ws_path:
            return False, True

        # At this point we know the PID is genuinely our Chrome for this profile; verify live CDP
        try:
            ver = await fetch_json_version(row.cdp_port, deadline_seconds=3.0)
            expected_ws = f"ws://127.0.0.1:{row.cdp_port}{row.browser_ws_path}"
            if ver.get("webSocketDebuggerUrl") != expected_ws:
                return False, True
            await self._cdp_version_fn(row.cdp_port, row.browser_ws_path, deadline_seconds=3.0)
            return True, True
        except Exception:
            return False, True

    def _mark_recovery_stopping_held(self, row: InstanceRow, reason: str) -> None:
        row.last_error = reason
        row.cleanup_pending = True
        row.tree_unverified = row.instance_id in self._tree_unverified
        row.job_open_unverified = row.instance_id in self._job_open_unverified
        row.state = InstanceState.STOPPING.value
        row.updated_at = datetime.now(UTC).isoformat()
        self._store.upsert_instance(row)

    def _mark_recovery_stopped(self, row: InstanceRow, reason: str) -> None:
        self._store.release_profile_lock(row.profile_id, row.instance_id)
        row.last_error = reason
        row.cleanup_pending = False
        row.tree_unverified = False
        row.job_open_unverified = False
        row.tracked_pids = {}
        row.state = InstanceState.STOPPED.value
        row.stopped_at = datetime.now(UTC).isoformat()
        row.updated_at = row.stopped_at
        self._store.upsert_instance(row)

    def _mark_recovery_failed_then_stopped(self, row: InstanceRow, reason: str) -> None:
        self._store.release_profile_lock(row.profile_id, row.instance_id)
        row.last_error = reason
        row.cleanup_pending = False
        row.tree_unverified = False
        row.job_open_unverified = False
        row.tracked_pids = {}
        row.state = InstanceState.FAILED.value
        row.updated_at = datetime.now(UTC).isoformat()
        self._store.upsert_instance(row)
        row.state = InstanceState.STOPPED.value
        row.stopped_at = row.updated_at
        self._store.upsert_instance(row)
