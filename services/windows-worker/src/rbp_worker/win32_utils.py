"""Windows-specific primitives: Session detection, Single-instance Mutex/Lock, Job Object, DPAPI."""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes
import getpass
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import IO

import psutil


class SingleInstanceError(RuntimeError):
    """Raised when another rbp-worker instance holds the node lock."""


# Same-process create_time is constant on Windows (GetProcessTimes); use 1 us tolerance
# (larger than IEEE-754 ULP round-trip, strictly tighter than any millisecond skew).
PROCESS_CREATE_TIME_TOLERANCE_SECONDS = 1e-6


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", ctypes.wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.wintypes.BOOL),
    ]


class _ThreadEntry32(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.wintypes.DWORD),
        ("cntUsage", ctypes.wintypes.DWORD),
        ("th32ThreadID", ctypes.wintypes.DWORD),
        ("th32OwnerProcessID", ctypes.wintypes.DWORD),
        ("tpBasePri", ctypes.c_long),
        ("tpDeltaPri", ctypes.c_long),
        ("dwFlags", ctypes.wintypes.DWORD),
    ]


class _FileTime(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.wintypes.DWORD),
        ("dwHighDateTime", ctypes.wintypes.DWORD),
    ]


def _filetime_to_unix(ft: _FileTime) -> float:
    ticks = (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)
    return (ticks - 116444736000000000) / 10_000_000.0


def _kernel32() -> ctypes.WinDLL:  # type: ignore[name-defined]
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
    k32.CreateMutexW.restype = ctypes.wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = ctypes.wintypes.HANDLE
    k32.OpenJobObjectW.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
    k32.OpenJobObjectW.restype = ctypes.wintypes.HANDLE
    k32.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
    k32.OpenProcess.restype = ctypes.wintypes.HANDLE
    k32.GetProcessTimes.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
    ]
    k32.GetProcessTimes.restype = ctypes.wintypes.BOOL
    k32.GetExitCodeProcess.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.POINTER(ctypes.wintypes.DWORD),
    ]
    k32.GetExitCodeProcess.restype = ctypes.wintypes.BOOL
    k32.CreateToolhelp32Snapshot.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
    k32.Thread32First.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(_ThreadEntry32)]
    k32.Thread32First.restype = ctypes.wintypes.BOOL
    k32.Thread32Next.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(_ThreadEntry32)]
    k32.Thread32Next.restype = ctypes.wintypes.BOOL
    k32.OpenThread.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
    k32.OpenThread.restype = ctypes.wintypes.HANDLE
    k32.ResumeThread.argtypes = [ctypes.wintypes.HANDLE]
    k32.ResumeThread.restype = ctypes.wintypes.DWORD
    k32.AssignProcessToJobObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = ctypes.wintypes.BOOL
    k32.IsProcessInJob.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.wintypes.HANDLE,
        ctypes.POINTER(ctypes.wintypes.BOOL),
    ]
    k32.IsProcessInJob.restype = ctypes.wintypes.BOOL
    k32.TerminateJobObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.UINT]
    k32.TerminateJobObject.restype = ctypes.wintypes.BOOL
    k32.QueryInformationJobObject.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(ctypes.wintypes.DWORD),
    ]
    k32.QueryInformationJobObject.restype = ctypes.wintypes.BOOL
    k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    k32.CloseHandle.restype = ctypes.wintypes.BOOL
    return k32


def verify_process_handle(proc_h: int, expected_create_time: float | None) -> bool:
    """Verify an open Win32 process handle is still active and matches expected_create_time."""
    if sys.platform != "win32" or not proc_h:
        return False
    STILL_ACTIVE = 259
    k32 = _kernel32()
    exit_code = ctypes.wintypes.DWORD(0)
    if not k32.GetExitCodeProcess(proc_h, ctypes.byref(exit_code)):
        return False
    if int(exit_code.value) != STILL_ACTIVE:
        return False
    if expected_create_time is not None:
        creation = _FileTime()
        exit_t = _FileTime()
        kernel = _FileTime()
        user = _FileTime()
        if not k32.GetProcessTimes(
            proc_h,
            ctypes.byref(creation),
            ctypes.byref(exit_t),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return False
        handle_ctime = _filetime_to_unix(creation)
        if abs(handle_ctime - expected_create_time) > PROCESS_CREATE_TIME_TOLERANCE_SECONDS:
            return False
    return True


def resume_process_threads(pid: int) -> bool:
    """Resume all suspended threads belonging to pid on Windows."""
    if sys.platform != "win32":
        return True
    TH32CS_SNAPTHREAD = 0x00000004
    THREAD_SUSPEND_RESUME = 0x0002
    invalid_handle = ctypes.wintypes.HANDLE(-1).value
    k32 = _kernel32()
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if not snap or snap == invalid_handle:
        return False
    resumed = 0
    failed = False
    try:
        entry = _ThreadEntry32()
        entry.dwSize = ctypes.sizeof(_ThreadEntry32)
        ok = bool(k32.Thread32First(snap, ctypes.byref(entry)))
        while ok:
            if entry.th32OwnerProcessID == pid:
                th = k32.OpenThread(THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if not th:
                    failed = True
                else:
                    try:
                        prev = int(k32.ResumeThread(th))
                        if prev == 0xFFFFFFFF:
                            failed = True
                        else:
                            resumed += 1
                    finally:
                        k32.CloseHandle(th)
            ok = bool(k32.Thread32Next(snap, ctypes.byref(entry)))
    finally:
        k32.CloseHandle(snap)
    return resumed > 0 and not failed


def detect_windows_session() -> tuple[int, str, bool]:
    """Return (session_id, username, interactive_session) for current process."""
    username = getpass.getuser()
    if sys.platform != "win32":
        return 1, username, True

    session_id = ctypes.wintypes.DWORD(0)
    ok = _kernel32().ProcessIdToSessionId(os.getpid(), ctypes.byref(session_id))
    sid = int(session_id.value) if ok else 0
    # Windows Session 0 is the non-interactive services session
    return sid, username, sid > 0


class SingleInstanceLock:
    """Node-level exclusive lock combining a named Windows Mutex and an OS file lock."""

    ERROR_ALREADY_EXISTS = 183

    def __init__(self, lock_name: str, lock_file: Path) -> None:
        self._lock_name = lock_name
        self._lock_file = lock_file
        self._mutex_handle: int | None = None
        self._fh: IO[bytes] | None = None

    def acquire(self) -> None:
        self._lock_file.parent.mkdir(parents=True, exist_ok=True)
        # 1) Windows named mutex (Global namespace first, fallback to Local if non-elevated)
        if sys.platform == "win32":
            k32 = _kernel32()
            for prefix in ("Global\\", "Local\\"):
                handle = k32.CreateMutexW(None, False, f"{prefix}{self._lock_name}")
                last_err = k32.GetLastError()
                if handle:
                    if last_err == self.ERROR_ALREADY_EXISTS:
                        k32.CloseHandle(handle)
                        raise SingleInstanceError(
                            f"Another worker holds mutex {prefix}{self._lock_name}"
                        )
                    self._mutex_handle = int(handle)
                    break

        # 2) Exclusive OS file lock
        fh = open(self._lock_file, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n".encode("ascii"))
            fh.flush()
            self._fh = fh
        except OSError as exc:
            fh.close()
            self.release()
            raise SingleInstanceError(f"Another worker holds file lock {self._lock_file}: {exc}") from exc

    def release(self) -> None:
        if self._fh is not None:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                self._fh.close()
                self._fh = None
        if sys.platform == "win32" and self._mutex_handle is not None:
            _kernel32().CloseHandle(self._mutex_handle)
            self._mutex_handle = None


class Win32JobObject:
    """Windows Job Object WITHOUT KILL_ON_JOB_CLOSE so Chrome survives Worker restarts."""

    _JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
    _ERROR_MORE_DATA = 234
    _ERROR_FILE_NOT_FOUND = 2
    _ERROR_PATH_NOT_FOUND = 3
    _JOB_OBJECT_ALL_ACCESS = 0x1F001F
    _last_open_error: int = 0

    def __init__(
        self,
        *,
        name: str | None = None,
        inheritable: bool = False,
        _handle: int | None = None,
    ) -> None:
        self._handle: int | None = _handle
        self.name = name
        self.tracked_pids: dict[int, float | None] = {}
        self.last_query_ok: bool = True
        self.last_terminate_ok: bool = True
        if _handle is None and sys.platform == "win32":
            sa_ptr: ctypes.c_void_p | None = None
            if inheritable:
                sa = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), None, True)
                sa_ptr = ctypes.cast(ctypes.byref(sa), ctypes.c_void_p)
            h = _kernel32().CreateJobObjectW(sa_ptr, name)
            if h:
                self._handle = int(h)

    @classmethod
    def open_existing(cls, name: str) -> Win32JobObject | None:
        """Open an existing named Windows Job Object if any process still holds a handle to it."""
        cls._last_open_error = 0
        if sys.platform != "win32" or not name:
            return None
        k32 = _kernel32()
        h = k32.OpenJobObjectW(cls._JOB_OBJECT_ALL_ACCESS, False, name)
        if not h:
            cls._last_open_error = int(k32.GetLastError())
            return None
        return cls(name=name, _handle=int(h))

    @classmethod
    def open_existing_verified(cls, name: str) -> tuple[Win32JobObject | None, bool]:
        """Return (job_or_none, open_failed_unexpectedly).

        open_failed_unexpectedly is True when OpenJobObjectW failed with an error other than
        ERROR_FILE_NOT_FOUND / ERROR_PATH_NOT_FOUND (e.g. ERROR_ACCESS_DENIED).
        """
        cls._last_open_error = 0
        job = cls.open_existing(name)
        if job is not None:
            return job, False
        err = cls._last_open_error
        if err not in (0, cls._ERROR_FILE_NOT_FOUND, cls._ERROR_PATH_NOT_FOUND):
            return None, True
        return None, False

    @property
    def handle(self) -> int | None:
        return self._handle

    def assign_pid(self, pid: int, *, expected_create_time: float | None = None) -> bool:
        if sys.platform != "win32" or not self._handle:
            return False
        PROCESS_SET_QUOTA = 0x0100
        PROCESS_TERMINATE = 0x0001
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = _kernel32()
        proc_h = k32.OpenProcess(
            PROCESS_SET_QUOTA | PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            pid,
        )
        if not proc_h and expected_create_time is None:
            proc_h = k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
        if not proc_h:
            return False
        try:
            if expected_create_time is not None and not verify_process_handle(
                int(proc_h), expected_create_time
            ):
                return False
            ok = bool(k32.AssignProcessToJobObject(self._handle, proc_h))
            return ok
        finally:
            k32.CloseHandle(proc_h)

    def active_pids(self) -> list[int]:
        """Return PIDs currently alive in this Job Object (Windows only)."""
        if sys.platform != "win32" or not self._handle:
            self.last_query_ok = True
            return []
        k32 = _kernel32()
        max_pids = 256
        for _ in range(4):
            class _ProcessIdList(ctypes.Structure):
                _fields_ = [
                    ("NumberOfAssignedProcesses", ctypes.wintypes.DWORD),
                    ("NumberOfProcessIdsInList", ctypes.wintypes.DWORD),
                    ("ProcessIdList", ctypes.c_size_t * max_pids),
                ]

            buf = _ProcessIdList()
            ret_len = ctypes.wintypes.DWORD(0)
            ok = k32.QueryInformationJobObject(
                self._handle,
                self._JOB_OBJECT_BASIC_PROCESS_ID_LIST,
                ctypes.byref(buf),
                ctypes.sizeof(buf),
                ctypes.byref(ret_len),
            )
            if ok:
                self.last_query_ok = True
                count = min(int(buf.NumberOfProcessIdsInList), max_pids)
                return [int(buf.ProcessIdList[i]) for i in range(count) if buf.ProcessIdList[i]]
            if k32.GetLastError() == self._ERROR_MORE_DATA:
                max_pids = max(max_pids * 2, int(buf.NumberOfAssignedProcesses) + 16)
                continue
            self.last_query_ok = False
            return []
        self.last_query_ok = False
        return []

    def active_pids_verified(self) -> tuple[list[int], bool]:
        """Return (active_pids, query_ok); query_ok is False if QueryInformationJobObject failed."""
        pids = self.active_pids()
        return pids, self.last_query_ok

    def active_pid_times(self) -> tuple[dict[int, float], bool]:
        """Return ({pid: create_time}, query_ok) verifying IsProcessInJob + GetProcessTimes on one handle."""
        pids, query_ok = self.active_pids_verified()
        if not query_ok:
            return {}, False
        if sys.platform != "win32" or not self._handle:
            return {}, True
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = _kernel32()
        verified: dict[int, float] = {}
        for jpid in pids:
            proc_h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, jpid)
            if not proc_h:
                continue
            try:
                in_job = ctypes.wintypes.BOOL(0)
                if not k32.IsProcessInJob(proc_h, self._handle, ctypes.byref(in_job)):
                    continue
                if not in_job.value:
                    continue
                exit_code = ctypes.wintypes.DWORD(0)
                if not k32.GetExitCodeProcess(proc_h, ctypes.byref(exit_code)):
                    continue
                if int(exit_code.value) != STILL_ACTIVE:
                    continue
                creation = _FileTime()
                exit_t = _FileTime()
                kernel = _FileTime()
                user = _FileTime()
                if not k32.GetProcessTimes(
                    proc_h,
                    ctypes.byref(creation),
                    ctypes.byref(exit_t),
                    ctypes.byref(kernel),
                    ctypes.byref(user),
                ):
                    continue
                verified[jpid] = _filetime_to_unix(creation)
            finally:
                k32.CloseHandle(proc_h)
        return verified, True

    def terminate(self, exit_code: int = 1) -> bool:
        if sys.platform != "win32" or not self._handle:
            self.last_terminate_ok = True
            return True
        ok = bool(_kernel32().TerminateJobObject(self._handle, exit_code))
        self.last_terminate_ok = ok
        return ok

    def close(self) -> None:
        if sys.platform == "win32" and self._handle:
            _kernel32().CloseHandle(self._handle)
            self._handle = None


def capture_process_tree_verified(
    pid: int,
    *,
    expected_create_time: float | None = None,
) -> tuple[dict[int, float | None], bool]:
    """Snapshot ({pid: create_time}, complete) for pid and descendants; complete=False on enum errors."""
    try:
        parent = psutil.Process(pid)
        parent_ctime = parent.create_time()
        if (
            expected_create_time is not None
            and abs(parent_ctime - expected_create_time) > PROCESS_CREATE_TIME_TOLERANCE_SECONDS
        ):
            return {}, True
    except psutil.NoSuchProcess:
        return {}, not psutil.pid_exists(pid)
    except (psutil.Error, OSError):
        return {}, False

    captured: dict[int, float | None] = {parent.pid: parent_ctime}
    complete = True
    try:
        children = parent.children(recursive=True)
    except psutil.NoSuchProcess:
        return {}, not psutil.pid_exists(pid)
    except (psutil.Error, OSError):
        return captured, False

    for proc in children:
        if proc.pid in captured:
            continue
        try:
            captured[proc.pid] = proc.create_time()
        except psutil.NoSuchProcess:
            continue
        except (psutil.Error, OSError):
            captured[proc.pid] = None
            complete = False
    return captured, complete


def capture_process_tree(
    pid: int,
    *,
    expected_create_time: float | None = None,
) -> dict[int, float | None]:
    """Snapshot {pid: create_time} for pid and descendants after verifying expected_create_time."""
    captured, _complete = capture_process_tree_verified(
        pid, expected_create_time=expected_create_time
    )
    return captured


def _normalize_path_for_compare(raw: str) -> str:
    """Normalize a filesystem path for case-insensitive exact comparison."""
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    try:
        return os.path.normcase(os.path.normpath(str(Path(cleaned).resolve())))
    except (OSError, ValueError):
        return os.path.normcase(os.path.normpath(cleaned))


def cmdline_matches_user_data_dir(cmdline_items: list[str], user_data_dir: str) -> bool:
    """Return True iff cmdline tokens contain an exact --user-data-dir path match."""
    target_udd_norm = _normalize_path_for_compare(user_data_dir) if user_data_dir else ""
    if not target_udd_norm:
        return False
    prefix = "--user-data-dir="
    for idx, raw_item in enumerate(cmdline_items):
        item = str(raw_item)
        lower = item.lower()
        if lower.startswith(prefix):
            if _normalize_path_for_compare(item[len(prefix) :]) == target_udd_norm:
                return True
        elif lower == "--user-data-dir" and idx + 1 < len(cmdline_items):
            if _normalize_path_for_compare(str(cmdline_items[idx + 1])) == target_udd_norm:
                return True
    return False


def find_instance_related_pids(
    *,
    expected_exe: str,
    user_data_dir: str,
    instance_id: str | None = None,
) -> dict[int, float | None]:
    """Scan running OS processes for surviving Chrome processes matching expected_exe and udd/env."""
    if not expected_exe:
        return {}
    found: dict[int, float | None] = {}
    self_pid = os.getpid()
    exe_target = _normalize_path_for_compare(expected_exe)

    for proc in psutil.process_iter(["pid", "exe", "cmdline", "create_time"]):
        try:
            pid = proc.pid
            if pid == self_pid:
                continue
            info = proc.info
            exe_raw = info.get("exe")
            if not exe_raw or _normalize_path_for_compare(str(exe_raw)) != exe_target:
                continue

            ctime_val = info.get("create_time")
            ctime = float(ctime_val) if ctime_val is not None else None

            cmdline_items = [str(x) for x in (info.get("cmdline") or [])]
            matched = cmdline_matches_user_data_dir(cmdline_items, user_data_dir)

            if not matched and instance_id:
                with contextlib.suppress(psutil.Error, OSError):
                    if proc.environ().get("RBP_INSTANCE_ID") == instance_id:
                        matched = True
            if matched:
                found[pid] = ctime
        except (psutil.Error, OSError):
            continue
    return found


def find_alive_pid_map(
    pid_map: dict[int, float | None],
    *,
    pid_exists_fn: Callable[[int], bool] = psutil.pid_exists,
) -> list[int]:
    """Return PIDs from pid_map still alive, guarding against OS PID reuse via create_time."""
    alive: list[int] = []
    for pid, expected_ctime in pid_map.items():
        if not pid_exists_fn(pid):
            continue
        if expected_ctime is not None:
            try:
                proc = psutil.Process(pid)
                if abs(proc.create_time() - expected_ctime) > PROCESS_CREATE_TIME_TOLERANCE_SECONDS:
                    continue
            except psutil.NoSuchProcess:
                continue
            except psutil.Error:
                alive.append(pid)
                continue
        alive.append(pid)
    return alive


def kill_pid_map(pid_map: dict[int, float | None], *, timeout: float = 2.0) -> list[int]:
    """Force-terminate verified PIDs in pid_map (requiring matching create_time) and return still-alive."""
    targets: list[psutil.Process] = []
    for pid, expected_ctime in pid_map.items():
        if expected_ctime is None:
            continue
        try:
            proc = psutil.Process(pid)
            if abs(proc.create_time() - expected_ctime) > PROCESS_CREATE_TIME_TOLERANCE_SECONDS:
                continue
            targets.append(proc)
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            continue
    for proc in targets:
        with contextlib.suppress(psutil.Error):
            proc.kill()
    if not targets:
        return []
    _gone, alive = psutil.wait_procs(targets, timeout=timeout)
    return [p.pid for p in alive if p.is_running()]


def detect_windows_boot_id() -> str | None:
    """Return a single-source, clock-independent OS boot identifier.

    Never falls back to a different identifier source on the same platform so transient
    read errors cannot switch identifier formats and be misread as an OS reboot.
    """
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters",
            ) as key:
                val, _kind = winreg.QueryValueEx(key, "BootId")
                return f"win-boot-id:{int(val)}"
        except OSError:
            return None
    boot_id_path = Path("/proc/sys/kernel/random/boot_id")
    if boot_id_path.exists():
        with contextlib.suppress(OSError):
            val_str = boot_id_path.read_text(encoding="utf-8").strip()
            if val_str:
                return f"linux-boot-id:{val_str}"
    return None


def kill_process_tree_with_status(
    pid: int,
    *,
    timeout: float = 5.0,
    expected_create_time: float | None = None,
) -> tuple[dict[int, float | None], bool]:
    """Force-terminate a verified process tree; return (surviving {pid: ctime}, enum_complete)."""
    try:
        parent = psutil.Process(pid)
        parent_ctime = parent.create_time()
        if expected_create_time is not None:
            if abs(parent_ctime - expected_create_time) > PROCESS_CREATE_TIME_TOLERANCE_SECONDS:
                return {}, True
    except psutil.NoSuchProcess:
        return {}, not psutil.pid_exists(pid)
    except (psutil.Error, OSError):
        return {}, False

    enum_complete = True
    try:
        children = parent.children(recursive=True)
    except psutil.NoSuchProcess:
        return {}, not psutil.pid_exists(pid)
    except (psutil.Error, OSError):
        children = []
        enum_complete = False

    all_procs = [*children, parent]
    proc_ctimes: dict[int, float | None] = {}
    for proc in all_procs:
        if proc is parent:
            proc_ctimes[proc.pid] = parent_ctime
            continue
        try:
            proc_ctimes[proc.pid] = proc.create_time()
        except psutil.NoSuchProcess:
            proc_ctimes[proc.pid] = None
        except (psutil.Error, OSError):
            proc_ctimes[proc.pid] = None
            enum_complete = False
    for proc in all_procs:
        with contextlib.suppress(psutil.Error):
            proc.kill()
    if not all_procs:
        return {}, enum_complete
    _gone, alive = psutil.wait_procs(all_procs, timeout=timeout)
    surviving = {p.pid: proc_ctimes.get(p.pid) for p in alive if p.is_running()}
    return surviving, enum_complete


def kill_process_tree_verified(
    pid: int,
    *,
    timeout: float = 5.0,
    expected_create_time: float | None = None,
) -> dict[int, float | None]:
    """Force-terminate a verified process tree and return surviving {pid: verified_create_time}."""
    surviving, _complete = kill_process_tree_with_status(
        pid,
        timeout=timeout,
        expected_create_time=expected_create_time,
    )
    return surviving


def kill_process_tree(
    pid: int,
    *,
    timeout: float = 5.0,
    expected_create_time: float | None = None,
) -> list[int]:
    """Force-terminate a verified process tree and return any still-alive descendant/root PIDs."""
    return list(
        kill_process_tree_verified(
            pid,
            timeout=timeout,
            expected_create_time=expected_create_time,
        ).keys()
    )


def dpapi_protect(data: bytes, *, description: str = "rbp-node-credential") -> bytes:
    """Encrypt bytes using Windows DPAPI bound to the current user (CRYPTPROTECT_UI_FORBIDDEN)."""
    if sys.platform != "win32":
        raise RuntimeError("DPAPI requires Windows")
    import win32crypt  # type: ignore[import-untyped]

    blob: bytes = win32crypt.CryptProtectData(data, description, None, None, None, 0x1)
    return blob


def dpapi_unprotect(blob: bytes) -> bytes:
    """Decrypt Windows DPAPI-protected bytes for the current user."""
    if sys.platform != "win32":
        raise RuntimeError("DPAPI requires Windows")
    import win32crypt  # type: ignore[import-untyped]

    _desc, data = win32crypt.CryptUnprotectData(blob, None, None, None, 0x1)
    return bytes(data)
