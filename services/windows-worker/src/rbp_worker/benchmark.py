"""Deployment benchmark runner and automatic configuration recommender for Windows Worker."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import http.server
import json
import platform
import shutil
import socket
import statistics
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import psutil
import websockets
import yaml
from pydantic import BaseModel, Field
from rbp_protocol import ProfileMode

from rbp_worker.chrome import fetch_targets
from rbp_worker.config import WorkerSettings
from rbp_worker.instance_manager import InstanceManager
from rbp_worker.store import WorkerStore
from rbp_worker.win32_utils import detect_windows_session

_FIXTURE_HTML = b"""<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<title>RBP Worker Benchmark Page</title>
<style>
  body { font-family: sans-serif; margin: 24px; background: linear-gradient(135deg, #f5f7fa, #dbe4f0); }
  .grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-top: 12px; }
  .card { padding: 12px; background: #fff; border: 1px solid #cbd5e1; border-radius: 6px; }
</style>
</head>
<body>
  <h1>RBP Executor Node Benchmark</h1>
  <input id="probe" type="text" value="" />
  <div class="grid" id="cards"></div>
  <script>
    const c = document.getElementById("cards");
    for (let i = 0; i < 40; i++) {
      const d = document.createElement("div");
      d.className = "card";
      d.textContent = "Cell #" + i;
      c.appendChild(d);
    }
  </script>
</body>
</html>
"""


class HostHardwareInfo(BaseModel):
    hostname: str
    os_platform: str
    logical_cores: int
    physical_cores: int
    total_ram_mb: int
    initial_avail_ram_mb: int
    disk_free_mb: int
    chrome_path: str
    chrome_version: str
    windows_session_id: int
    windows_username: str
    interactive_session: bool


class StageBenchmarkResult(BaseModel):
    concurrency: int
    attempted: int
    succeeded: int
    errors: int
    avg_start_s: float
    max_start_s: float
    avg_op_s: float
    max_op_s: float
    per_instance_ram_mb: float
    pool_ram_mb: float
    host_cpu_pct: float
    host_ram_avail_mb: int
    host_ram_used_pct: float
    sla_passed: bool
    stop_reason: str | None = None
    error_messages: list[str] = Field(default_factory=list)


class RecommendedWorkerConfig(BaseModel):
    max_instances: int
    cpu_soft_limit_percent: float
    min_free_memory_mb: int
    start_timeout_seconds: float
    screenshot_timeout_seconds: float
    allow_non_interactive: bool
    limiting_factor: Literal["memory", "cpu", "latency", "disk", "stability", "tested_cap"]
    estimated_per_chrome_ram_mb: float
    ram_cap: int
    cpu_cap: int
    disk_cap: int
    runtime_yaml: dict[str, Any] = Field(default_factory=dict)
    control_plane_policy: dict[str, Any] = Field(default_factory=dict)
    env_recommendations: dict[str, str] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class BenchmarkReport(BaseModel):
    generated_at: str
    driver: str
    host: HostHardwareInfo
    stages: list[StageBenchmarkResult]
    recommendation: RecommendedWorkerConfig


class _FixtureHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(_FIXTURE_HTML)))
        self.end_headers()
        self.wfile.write(_FIXTURE_HTML)

    def log_message(self, _fmt: str, *_args: Any) -> None:
        return


class _FixtureServer:
    def __init__(self) -> None:
        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        self.port = int(self._srv.server_address[1])
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def __enter__(self) -> _FixtureServer:
        self._thread.start()
        return self

    def __exit__(self, *_args: Any) -> None:
        self._srv.shutdown()
        self._srv.server_close()
        self._thread.join(timeout=3.0)


def probe_chrome_version(chrome_path: Path) -> str:
    """Best-effort Chrome binary version detection."""
    if not chrome_path.exists():
        return "missing"
    try:
        proc = subprocess.run(
            [str(chrome_path), "--version"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def _measure_process_tree_rss_mb(root_pids: list[int]) -> float:
    """Sum unique RSS memory (MB) across Chrome root processes and their children."""
    seen_pids: set[int] = set()
    total_bytes = 0
    for pid in root_pids:
        if pid <= 0:
            continue
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            proc = psutil.Process(pid)
            procs = [proc, *proc.children(recursive=True)]
            for p in procs:
                if p.pid in seen_pids:
                    continue
                seen_pids.add(p.pid)
                with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                    total_bytes += int(p.memory_info().rss)
    return round(total_bytes / (1024 * 1024), 1)


def collect_host_info(data_dir: Path, chrome_path: Path) -> HostHardwareInfo:
    """Collect CPU, RAM, disk, Chrome version, and Windows logon session metadata."""
    probe_dir = data_dir if data_dir.exists() else data_dir.parent
    while not probe_dir.exists() and probe_dir != probe_dir.parent:
        probe_dir = probe_dir.parent
    vm = psutil.virtual_memory()
    disk = shutil.disk_usage(probe_dir)
    sid, username, interactive = detect_windows_session()
    logical = psutil.cpu_count(logical=True) or 1
    physical = psutil.cpu_count(logical=False) or logical
    return HostHardwareInfo(
        hostname=socket.gethostname(),
        os_platform=platform.platform(),
        logical_cores=int(logical),
        physical_cores=int(physical),
        total_ram_mb=int(vm.total // (1024 * 1024)),
        initial_avail_ram_mb=int(vm.available // (1024 * 1024)),
        disk_free_mb=int(disk.free // (1024 * 1024)),
        chrome_path=str(chrome_path),
        chrome_version=probe_chrome_version(chrome_path),
        windows_session_id=sid,
        windows_username=username,
        interactive_session=interactive,
    )


def auto_candidate_steps(host: HostHardwareInfo, max_step: int = 8) -> list[int]:
    """Build a safe progressive concurrency ladder capped by initial free memory."""
    ladder = [1, 2, 4, 6, 8, 12, 16]
    # Keep at least 1 GB reserve during probe estimation; assume ~450 MB minimum per Chrome
    est_cap = max(1, int(max(0, host.initial_avail_ram_mb - 1024) // 450))
    ceiling = min(max_step, max(1, est_cap), max(1, host.logical_cores * 2))
    steps = [s for s in ladder if s <= ceiling]
    return steps or [1]


def _pick_min_free_memory_mb(total_ram_mb: int) -> tuple[int, list[str]]:
    warnings: list[str] = []
    if total_ram_mb >= 12288:
        raw = max(2048, min(4096, int(total_ram_mb * 0.12)))
        reserve = ((raw + 255) // 256) * 256
    elif total_ram_mb >= 6144:
        reserve = 1536
        warnings.append(
            f"Host total RAM ({total_ram_mb} MB) is below 12 GB; lowered min_free_memory_mb to 1536 MB."
        )
    else:
        reserve = 1024
        warnings.append(
            f"Host total RAM ({total_ram_mb} MB) is constrained (< 6 GB); Chrome concurrency will be tight."
        )
    return reserve, warnings


def recommend_worker_config(
    host: HostHardwareInfo,
    stages: list[StageBenchmarkResult],
    *,
    max_start_sla_s: float = 8.0,
    max_op_sla_s: float = 10.0,
    target_cpu_ceiling_pct: float = 85.0,
) -> RecommendedWorkerConfig:
    """Derive safe Worker runtime.yaml and control-plane policy from benchmark results."""
    min_free_mb, warnings = _pick_min_free_memory_mb(host.total_ram_mb)

    ram_samples = [s.per_instance_ram_mb for s in stages if s.per_instance_ram_mb > 0 and s.succeeded > 0]
    per_chrome_ram = round(statistics.median(ram_samples), 1) if ram_samples else 450.0

    # Reserve OS headroom from currently available RAM so existing host services are never starved
    usable_avail_mb = max(0.0, float(host.initial_avail_ram_mb - min_free_mb))
    ram_cap = int(usable_avail_mb // max(per_chrome_ram, 300.0))
    if ram_cap <= 0:
        warnings.append(
            f"Available RAM ({host.initial_avail_ram_mb} MB) is below reserve ({min_free_mb} MB); "
            "close competing applications or add RAM before production scheduling."
        )
        ram_cap = 1
    elif host.initial_avail_ram_mb < host.total_ram_mb * 0.45:
        warnings.append(
            f"Initial free RAM ({host.initial_avail_ram_mb} MB / {host.total_ram_mb} MB total) reflects "
            "significant background memory usage on this host during benchmarking."
        )

    passing = [
        s for s in stages if s.errors == 0 and s.succeeded == s.concurrency and s.sla_passed
    ]
    highest_passing = max((s.concurrency for s in passing), default=0)

    core_limit = max(1, host.logical_cores * 2)
    if passing:
        top = max(passing, key=lambda s: s.concurrency)
        if top.host_cpu_pct >= 20.0:
            cpu_extrapolated = int((top.concurrency * target_cpu_ceiling_pct) / top.host_cpu_pct)
            cpu_cap = max(top.concurrency, min(core_limit, cpu_extrapolated))
        else:
            cpu_cap = core_limit
    else:
        cpu_cap = max(1, min(core_limit, host.logical_cores))

    disk_cap = max(1, int(host.disk_free_mb // 512))
    if host.disk_free_mb < 4096:
        warnings.append(
            f"Free disk on data_dir ({host.disk_free_mb} MB) < 4 GB; disk restricts pool size."
        )

    if not host.interactive_session:
        warnings.append(
            "Current logon appears non-interactive (Session 0 / SSH headless). Production RBP workers "
            "must run via Scheduled Task (InteractiveToken) inside a desktop user session."
        )

    tested_cap = highest_passing if highest_passing > 0 else 1
    if stages and highest_passing == 0:
        warnings.append(
            "No benchmark stage satisfied all SLA thresholds without errors; falling back to max_instances=1."
        )

    candidates: dict[Literal["memory", "cpu", "disk", "tested_cap"], int] = {
        "memory": ram_cap,
        "cpu": cpu_cap,
        "disk": disk_cap,
        "tested_cap": tested_cap,
    }
    raw_min = min(candidates.values())
    limiting: Literal["memory", "cpu", "latency", "disk", "stability", "tested_cap"]
    if stages and highest_passing == 0:
        failing = stages[0]
        if failing.errors > 0:
            limiting = "stability"
        elif failing.avg_start_s > max_start_sla_s or failing.max_op_s > max_op_sla_s:
            limiting = "latency"
        else:
            limiting = "memory" if ram_cap <= cpu_cap else "cpu"
    else:
        # Check if a tested higher step explicitly failed latency or stability
        failed_steps = [s for s in stages if not (s.errors == 0 and s.sla_passed)]
        if failed_steps:
            first_fail = min(failed_steps, key=lambda s: s.concurrency)
            if first_fail.errors > 0:
                limiting = "stability"
            elif first_fail.avg_start_s > max_start_sla_s or first_fail.max_op_s > max_op_sla_s:
                limiting = "latency"
            elif first_fail.host_cpu_pct >= target_cpu_ceiling_pct:
                limiting = "cpu"
            else:
                limiting = "memory"
        elif ram_cap == raw_min and ram_cap < tested_cap:
            limiting = "memory"
        elif disk_cap == raw_min and disk_cap < tested_cap:
            limiting = "disk"
        elif cpu_cap == raw_min and cpu_cap < tested_cap:
            limiting = "cpu"
        elif raw_min == tested_cap:
            limiting = "tested_cap"
            theoretical = min(ram_cap, cpu_cap, disk_cap)
            if theoretical > tested_cap:
                warnings.append(
                    f"Passed tested stages up to {tested_cap} instances; estimated hardware headroom "
                    f"supports ~{theoretical}. Re-run with higher --steps to verify."
                )
        else:
            limiting = "memory"

    recommended_max = max(1, raw_min)
    cpu_soft_limit = 80.0 if host.logical_cores <= 4 else target_cpu_ceiling_pct

    observed_max_start = max(
        (s.max_start_s for s in passing),
        default=max((s.max_start_s for s in stages), default=2.0),
    )
    observed_max_op = max(
        (s.max_op_s for s in passing),
        default=max((s.max_op_s for s in stages), default=1.0),
    )
    start_timeout = 30.0 if observed_max_start > 6.0 else 20.0
    screenshot_timeout = 20.0 if observed_max_op > 4.0 else 10.0

    runtime_yaml: dict[str, Any] = {
        "max_instances": recommended_max,
        "cpu_soft_limit_percent": cpu_soft_limit,
        "min_free_memory_mb": min_free_mb,
        "log_level": "INFO",
    }
    control_policy: dict[str, Any] = {
        "policy_max_instances": recommended_max,
        "cpu_soft_limit_percent": cpu_soft_limit,
        "min_free_memory_mb": min_free_mb,
    }
    env_recs = {
        "RBP_WORKER_MAX_INSTANCES": str(recommended_max),
        "RBP_WORKER_CPU_SOFT_LIMIT_PERCENT": str(cpu_soft_limit),
        "RBP_WORKER_MIN_FREE_MEMORY_MB": str(min_free_mb),
        "RBP_WORKER_START_TIMEOUT_SECONDS": str(start_timeout),
        "RBP_WORKER_SCREENSHOT_TIMEOUT_SECONDS": str(screenshot_timeout),
    }
    return RecommendedWorkerConfig(
        max_instances=recommended_max,
        cpu_soft_limit_percent=cpu_soft_limit,
        min_free_memory_mb=min_free_mb,
        start_timeout_seconds=start_timeout,
        screenshot_timeout_seconds=screenshot_timeout,
        allow_non_interactive=not host.interactive_session,
        limiting_factor=limiting,
        estimated_per_chrome_ram_mb=per_chrome_ram,
        ram_cap=ram_cap,
        cpu_cap=cpu_cap,
        disk_cap=disk_cap,
        runtime_yaml=runtime_yaml,
        control_plane_policy=control_policy,
        env_recommendations=env_recs,
        warnings=warnings,
    )


async def _cdp_page_exercise(cdp_port: int, target_url: str) -> None:
    """Exercise real Chrome page load, DOM mutation, and PNG capture over one local CDP session."""
    targets = await fetch_targets(cdp_port, deadline_seconds=8.0)
    page = next((t for t in targets if t.get("type") == "page"), targets[0] if targets else None)
    if page is None or not page.get("id"):
        raise RuntimeError(f"No CDP page target found on port {cdp_port}")
    target_id = str(page["id"])
    ws_url = f"ws://127.0.0.1:{cdp_port}/devtools/page/{target_id}"
    async with websockets.connect(ws_url, proxy=None, max_size=32 * 1024 * 1024) as ws:
        req_id = 0

        async def _call(
            method: str, params: dict[str, Any] | None = None, timeout_s: float = 20.0
        ) -> dict[str, Any]:
            nonlocal req_id
            req_id += 1
            cur = req_id
            await ws.send(json.dumps({"id": cur, "method": method, "params": params or {}}))
            deadline = time.monotonic() + timeout_s
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"CDP {method} timed out")
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=rem)
                except TimeoutError as exc:
                    raise TimeoutError(f"CDP {method} timed out after {timeout_s}s") from exc
                msg = json.loads(raw)
                if msg.get("id") == cur:
                    if "error" in msg:
                        raise RuntimeError(f"CDP {method} error: {msg['error']}")
                    res: dict[str, Any] = msg.get("result") or {}
                    return res

        await _call("Page.enable")
        await _call("Page.navigate", {"url": target_url})
        await asyncio.sleep(0.25)
        expr = (
            "(() => { const el = document.getElementById('probe'); "
            "if (el) el.value = 'bench'; return document.querySelectorAll('.card').length; })()"
        )
        await _call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True},
        )
        shot = await _call(
            "Page.captureScreenshot",
            {"format": "png", "fromSurface": True},
            timeout_s=25.0,
        )
        raw_b64 = shot.get("data")
        if not isinstance(raw_b64, str) or not raw_b64:
            raise RuntimeError("Empty PNG screenshot payload returned by Chrome")
        png_bytes = base64.b64decode(raw_b64)
        if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RuntimeError("Invalid PNG screenshot bytes returned by Chrome")


async def _playwright_page_exercise(
    pw: Any, cdp_port: int, browser_ws_path: str, target_url: str
) -> None:
    """Exercise real Chrome page load, form fill, and screenshot via Playwright connect_over_cdp."""
    ws_url = f"ws://127.0.0.1:{cdp_port}{browser_ws_path}"
    br = await pw.chromium.connect_over_cdp(ws_url, timeout=20000)
    try:
        ctx = br.contexts[0] if br.contexts else await br.new_context()
        page = await ctx.new_page()
        await page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
        await page.fill("#probe", "bench")
        png = await page.screenshot(type="png", animations="disabled", timeout=30000)
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RuntimeError("Invalid PNG screenshot bytes returned by Playwright")
        await page.close()
    finally:
        await br.close()


async def _run_single_stage(
    concurrency: int,
    *,
    mgr: InstanceManager,
    store: WorkerStore,
    fixture_url: str,
    pw_obj: Any,
    max_start_sla_s: float,
    max_op_sla_s: float,
    target_cpu_ceiling_pct: float,
    min_free_guard: int,
) -> StageBenchmarkResult:
    start_times: list[float] = []
    op_times: list[float] = []
    created_ids: list[str] = []
    pids: list[int] = []
    errors = 0
    error_messages: list[str] = []

    async def _start_one(idx: int) -> None:
        nonlocal errors
        inst_id = str(uuid.uuid4())
        prof_id = str(uuid.uuid4())
        t0 = time.monotonic()
        try:
            row = await mgr.create_instance(
                instance_id=inst_id,
                profile_id=prof_id,
                profile_mode=ProfileMode.EPHEMERAL,
                lease_epoch=1,
            )
            start_times.append(time.monotonic() - t0)
            created_ids.append(row.instance_id)
            if row.pid:
                pids.append(row.pid)
        except Exception as exc:
            errors += 1
            error_messages.append(f"start[{idx}]: {type(exc).__name__}: {exc}")

    await asyncio.gather(*[_start_one(i) for i in range(concurrency)])

    async def _exercise_one(inst_id: str) -> None:
        nonlocal errors
        row = store.get_instance(inst_id)
        if row is None or not row.cdp_port:
            errors += 1
            error_messages.append(f"exercise[{inst_id}]: missing cdp_port")
            return
        t0 = time.monotonic()
        try:
            if pw_obj is not None and row.browser_ws_path:
                await _playwright_page_exercise(
                    pw_obj, row.cdp_port, row.browser_ws_path, fixture_url
                )
            else:
                await _cdp_page_exercise(row.cdp_port, fixture_url)
            op_times.append(time.monotonic() - t0)
        except Exception as exc:
            errors += 1
            error_messages.append(f"exercise[{inst_id}]: {type(exc).__name__}: {exc}")

    psutil.cpu_percent(interval=None)
    await asyncio.gather(*[_exercise_one(iid) for iid in created_ids])

    host_cpu = round(float(psutil.cpu_percent(interval=0.25)), 1)
    vm = psutil.virtual_memory()
    avail_mb = int(vm.available // (1024 * 1024))
    pool_ram_mb = _measure_process_tree_rss_mb(pids)
    per_inst_ram = round(pool_ram_mb / len(created_ids), 1) if created_ids and pool_ram_mb > 0 else 0.0

    await asyncio.gather(
        *[mgr.stop_instance(iid, reason="benchmark_done", delete_profile_dir=True) for iid in created_ids],
        return_exceptions=True,
    )

    avg_start = round(statistics.mean(start_times), 3) if start_times else 0.0
    max_start = round(max(start_times), 3) if start_times else 0.0
    avg_op = round(statistics.mean(op_times), 3) if op_times else 0.0
    max_op = round(max(op_times), 3) if op_times else 0.0

    stop_reason: str | None = None
    if errors > 0:
        stop_reason = f"{errors} instance/CDP errors occurred"
    elif avg_start > max_start_sla_s:
        stop_reason = f"avg start latency {avg_start}s exceeded SLA {max_start_sla_s}s"
    elif max_op > max_op_sla_s:
        stop_reason = f"max page+screenshot latency {max_op}s exceeded SLA {max_op_sla_s}s"
    elif host_cpu >= target_cpu_ceiling_pct:
        stop_reason = f"host CPU {host_cpu}% reached soft ceiling {target_cpu_ceiling_pct}%"
    elif avail_mb < min_free_guard:
        stop_reason = f"available RAM {avail_mb} MB dropped below reserve {min_free_guard} MB"

    sla_ok = stop_reason is None and len(created_ids) == concurrency
    return StageBenchmarkResult(
        concurrency=concurrency,
        attempted=concurrency,
        succeeded=len(op_times),
        errors=errors,
        avg_start_s=avg_start,
        max_start_s=max_start,
        avg_op_s=avg_op,
        max_op_s=max_op,
        per_instance_ram_mb=per_inst_ram,
        pool_ram_mb=pool_ram_mb,
        host_cpu_pct=host_cpu,
        host_ram_avail_mb=avail_mb,
        host_ram_used_pct=round(float(vm.percent), 1),
        sla_passed=sla_ok,
        stop_reason=stop_reason,
        error_messages=error_messages,
    )


async def run_worker_benchmark(
    *,
    chrome_path: Path,
    data_dir: Path | None = None,
    steps: list[int] | None = None,
    max_step: int = 8,
    driver: Literal["auto", "cdp", "playwright"] = "auto",
    max_start_sla_s: float = 8.0,
    max_op_sla_s: float = 10.0,
    target_cpu_ceiling_pct: float = 85.0,
    stop_on_degradation: bool = True,
) -> BenchmarkReport:
    """Execute progressive local Chrome load tests and generate config recommendations."""
    resolved_chrome, resolved_data_dir = await asyncio.to_thread(
        lambda: (chrome_path.resolve(), (data_dir or Path("C:/RBP-Worker")).resolve())
    )
    host = await asyncio.to_thread(collect_host_info, resolved_data_dir, resolved_chrome)
    if host.chrome_version == "missing":
        raise FileNotFoundError(f"Chrome executable not found: {resolved_chrome}")

    chosen_driver = driver
    pw_cm: Any = None
    if driver == "playwright":
        from playwright.async_api import async_playwright

        pw_cm = async_playwright
        chosen_driver = "playwright"
    else:
        chosen_driver = "cdp"

    step_list = steps or auto_candidate_steps(host, max_step=max_step)
    dd_exists = await asyncio.to_thread(resolved_data_dir.exists)
    work_parent = resolved_data_dir if dd_exists else Path(tempfile.gettempdir())
    stages: list[StageBenchmarkResult] = []
    min_free_guard, _ = _pick_min_free_memory_mb(host.total_ram_mb)

    with (
        tempfile.TemporaryDirectory(
            prefix="rbp-bench-", dir=str(work_parent), ignore_cleanup_errors=True
        ) as tmp_str,
        _FixtureServer() as fixture,
    ):
        tmp_dir = Path(tmp_str)
        bench_settings = WorkerSettings(
            data_dir=tmp_dir,
            chrome_path=resolved_chrome,
            max_instances=max(step_list),
            min_free_memory_mb=128,
            cpu_soft_limit_percent=100.0,
            allow_non_interactive=True,
            start_timeout_seconds=max(20.0, max_start_sla_s + 10.0),
        )
        await asyncio.to_thread(bench_settings.ensure_directories)
        store = WorkerStore(bench_settings.db_path)
        mgr = InstanceManager(
            bench_settings,
            store,
            resource_sampler=lambda: (0.0, 999_999),
            session_detector=lambda: (host.windows_session_id, host.windows_username, True),
        )
        psutil.cpu_percent(interval=None)
        pw_ctx: Any = None
        pw_obj: Any = None
        try:
            if pw_cm is not None:
                pw_ctx = pw_cm()
                pw_obj = await pw_ctx.__aenter__()
            for concurrency in step_list:
                stage = await _run_single_stage(
                    concurrency,
                    mgr=mgr,
                    store=store,
                    fixture_url=fixture.url,
                    pw_obj=pw_obj,
                    max_start_sla_s=max_start_sla_s,
                    max_op_sla_s=max_op_sla_s,
                    target_cpu_ceiling_pct=target_cpu_ceiling_pct,
                    min_free_guard=min_free_guard,
                )
                stages.append(stage)
                if stop_on_degradation and not stage.sla_passed:
                    break
                await asyncio.sleep(0.5)
        finally:
            if pw_ctx is not None:
                await pw_ctx.__aexit__(None, None, None)
            active_rows = store.list_instances(active_only=True)
            for row in active_rows:
                with contextlib.suppress(Exception):
                    await mgr.stop_instance(
                        row.instance_id, reason="benchmark_cleanup", delete_profile_dir=True
                    )
            store.close()

    rec = recommend_worker_config(
        host,
        stages,
        max_start_sla_s=max_start_sla_s,
        max_op_sla_s=max_op_sla_s,
        target_cpu_ceiling_pct=target_cpu_ceiling_pct,
    )
    return BenchmarkReport(
        generated_at=datetime.now(UTC).isoformat(),
        driver=chosen_driver,
        host=host,
        stages=stages,
        recommendation=rec,
    )


def write_runtime_yaml(path: Path, rec: RecommendedWorkerConfig) -> None:
    """Persist recommended runtime.yaml configuration cleanly."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(rec.runtime_yaml, sort_keys=False), encoding="utf-8")


def render_markdown_report(report: BenchmarkReport) -> str:
    """Render a deployment-ready Markdown report with measured stages and recommended config."""
    h = report.host
    r = report.recommendation
    lines = [
        "# RBP Windows Worker Performance Benchmark & Auto-Config Report",
        "",
        f"- Generated at: `{report.generated_at}`",
        f"- Host: `{h.hostname}` (`{h.os_platform}`)",
        f"- CPU: `{h.physical_cores}` physical / `{h.logical_cores}` logical cores",
        f"- RAM: `{h.total_ram_mb} MB` total, `{h.initial_avail_ram_mb} MB` initially available",
        f"- Disk free: `{h.disk_free_mb} MB` | Chrome: `{h.chrome_version}` (`{h.chrome_path}`)",
        (
            f"- Logon Session: id=`{h.windows_session_id}`, user=`{h.windows_username}`, "
            f"interactive=`{h.interactive_session}`"
        ),
        f"- Benchmark driver: `{report.driver}`",
        "",
        "## Progressive Load Results",
        "",
        (
            "| Concurrency | OK / Tried | Avg Start (s) | Max Start (s) | Avg Page+Shot (s) | "
            "Max Page+Shot (s) | Pool RSS (MB) | Per-Chrome RSS (MB) | Host CPU (%) | Avail RAM (MB) | SLA |"
        ),
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---|",
    ]
    for s in report.stages:
        sla_text = "PASS" if s.sla_passed else f"STOP ({s.stop_reason or 'failed'})"
        lines.append(
            f"| {s.concurrency} | {s.succeeded}/{s.attempted} | {s.avg_start_s:.3f} | {s.max_start_s:.3f} "
            f"| {s.avg_op_s:.3f} | {s.max_op_s:.3f} | {s.pool_ram_mb:.1f} | {s.per_instance_ram_mb:.1f} "
            f"| {s.host_cpu_pct:.1f} | {s.host_ram_avail_mb} | {sla_text} |"
        )

    lines.extend(
        [
            "",
            "## Recommended Node Configuration",
            "",
            f"- **Recommended `max_instances`:** `{r.max_instances}` (limit: `{r.limiting_factor}`)",
            f"- **Estimated RAM per Chrome tree:** `{r.estimated_per_chrome_ram_mb:.1f} MB` "
            f"(theoretical caps: RAM=`{r.ram_cap}`, CPU=`{r.cpu_cap}`, Disk=`{r.disk_cap}`)",
            "",
            "### `runtime.yaml`",
            "",
            "```yaml",
            yaml.safe_dump(r.runtime_yaml, sort_keys=False).strip(),
            "```",
            "",
            "### Control Plane Node Policy (`PATCH /api/v1/nodes/{node_id}/policy`)",
            "",
            "```json",
            json.dumps(r.control_plane_policy, indent=2),
            "```",
            "",
            "### Environment Overrides",
            "",
            "```env",
            *[f"{k}={v}" for k, v in r.env_recommendations.items()],
            "```",
        ]
    )
    if r.warnings:
        lines.extend(["", "### Warnings & Notes", ""])
        lines.extend([f"- {w}" for w in r.warnings])
    stage_errors = [
        f"Stage {s.concurrency}: {msg}" for s in report.stages for msg in s.error_messages
    ]
    if stage_errors:
        lines.extend(["", "### Stage Errors", ""])
        lines.extend([f"- {err}" for err in stage_errors])
    return "\n".join(lines) + "\n"
