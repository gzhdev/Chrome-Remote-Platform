"""Unit and real-Chrome integration tests for deployment benchmark & config recommender."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from rbp_worker.benchmark import (
    HostHardwareInfo,
    StageBenchmarkResult,
    auto_candidate_steps,
    recommend_worker_config,
    render_markdown_report,
    write_runtime_yaml,
)
from rbp_worker.config import WorkerSettings

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_CFT_EXE = (
    REPO_ROOT
    / "poc"
    / ".cft"
    / "chrome-win64-157.0.8103.78"
    / "chrome-win64"
    / "chrome.exe"
)
BENCH_SCRIPT = REPO_ROOT / "deploy" / "scripts" / "benchmark-worker.py"


def _make_host(
    *,
    logical_cores: int = 8,
    physical_cores: int = 4,
    total_ram_mb: int = 16384,
    avail_ram_mb: int = 12288,
    disk_free_mb: int = 102400,
    interactive: bool = True,
) -> HostHardwareInfo:
    return HostHardwareInfo(
        hostname="win-exec-01",
        os_platform="Windows-11",
        logical_cores=logical_cores,
        physical_cores=physical_cores,
        total_ram_mb=total_ram_mb,
        initial_avail_ram_mb=avail_ram_mb,
        disk_free_mb=disk_free_mb,
        chrome_path="C:/RBP-Worker/cft/chrome.exe",
        chrome_version="Google Chrome for Testing 157.0.8103.78",
        windows_session_id=1 if interactive else 0,
        windows_username="browser-runner" if interactive else "SYSTEM",
        interactive_session=interactive,
    )


def _make_stage(
    concurrency: int,
    *,
    errors: int = 0,
    avg_start_s: float = 0.8,
    max_start_s: float = 1.1,
    avg_op_s: float = 0.5,
    max_op_s: float = 0.9,
    per_ram_mb: float = 350.0,
    host_cpu_pct: float = 25.0,
    avail_mb: int = 9000,
    sla_passed: bool = True,
    stop_reason: str | None = None,
) -> StageBenchmarkResult:
    return StageBenchmarkResult(
        concurrency=concurrency,
        attempted=concurrency,
        succeeded=concurrency - errors,
        errors=errors,
        avg_start_s=avg_start_s,
        max_start_s=max_start_s,
        avg_op_s=avg_op_s,
        max_op_s=max_op_s,
        per_instance_ram_mb=per_ram_mb,
        pool_ram_mb=round(per_ram_mb * concurrency, 1),
        host_cpu_pct=host_cpu_pct,
        host_ram_avail_mb=avail_mb,
        host_ram_used_pct=45.0,
        sla_passed=sla_passed,
        stop_reason=stop_reason,
    )


def test_recommend_worker_config_memory_and_small_vm_constraints(tmp_path: Path) -> None:
    small_host = _make_host(
        logical_cores=4,
        physical_cores=2,
        total_ram_mb=4096,
        avail_ram_mb=2500,
        disk_free_mb=40000,
        interactive=False,
    )
    assert auto_candidate_steps(small_host, max_step=8) == [1, 2]

    rec = recommend_worker_config(
        small_host,
        [_make_stage(1, per_ram_mb=450.0), _make_stage(2, per_ram_mb=460.0)],
    )
    # 2500 avail - 1024 reserve = 1476 MB -> ~3 by RAM, clamped by tested_cap=2 & cpu_soft_limit=80
    assert rec.min_free_memory_mb == 1024
    assert rec.cpu_soft_limit_percent == 80.0
    assert rec.max_instances == 2
    assert rec.allow_non_interactive is True
    assert any("non-interactive" in w for w in rec.warnings)

    yaml_path = tmp_path / "runtime.yaml"
    write_runtime_yaml(yaml_path, rec)
    ws = WorkerSettings(data_dir=tmp_path)
    loaded = ws.apply_runtime_yaml(yaml_path)
    assert loaded.max_instances == rec.max_instances
    assert loaded.min_free_memory_mb == rec.min_free_memory_mb
    assert loaded.cpu_soft_limit_percent == rec.cpu_soft_limit_percent


def test_recommend_worker_config_detects_latency_disk_and_stability_limits() -> None:
    host = _make_host(logical_cores=16, physical_cores=8, total_ram_mb=32768, avail_ram_mb=24000)

    # Latency breach on concurrency=6 keeps max_instances at 4
    rec_lat = recommend_worker_config(
        host,
        [
            _make_stage(1, host_cpu_pct=10.0),
            _make_stage(2, host_cpu_pct=18.0),
            _make_stage(4, host_cpu_pct=32.0, max_start_s=7.2),
            _make_stage(
                6,
                avg_start_s=9.5,
                max_op_s=12.0,
                sla_passed=False,
                stop_reason="avg start latency 9.5s exceeded SLA 8.0s",
            ),
        ],
    )
    assert rec_lat.max_instances == 4
    assert rec_lat.limiting_factor == "latency"
    assert rec_lat.start_timeout_seconds == 30.0
    assert rec_lat.control_plane_policy["policy_max_instances"] == 4

    # Disk constraint: 1500 MB free -> disk_cap=2 even if 4 instances passed CPU/RAM
    low_disk = _make_host(
        logical_cores=8,
        total_ram_mb=16384,
        avail_ram_mb=12288,
        disk_free_mb=1500,
    )
    rec_disk = recommend_worker_config(
        low_disk,
        [_make_stage(1), _make_stage(2), _make_stage(4)],
    )
    assert rec_disk.max_instances == 2
    assert rec_disk.limiting_factor == "disk"


def test_benchmark_script_real_cft_end_to_end(tmp_path: Path) -> None:
    if not REAL_CFT_EXE.exists():
        pytest.skip(f"CfT binary not present: {REAL_CFT_EXE}")

    yaml_out = tmp_path / "runtime.yaml"
    json_out = tmp_path / "bench.json"
    md_out = tmp_path / "bench.md"
    proc = subprocess.run(
        [
            sys.executable,
            str(BENCH_SCRIPT),
            "--data-dir",
            str(tmp_path),
            "--chrome-path",
            str(REAL_CFT_EXE),
            "--steps",
            "1,2",
            "--driver",
            "cdp",
            "--write-runtime-yaml",
            str(yaml_out),
            "--json-out",
            str(json_out),
            "--report-out",
            str(md_out),
        ],
        capture_output=True,
        text=True,
        timeout=120.0,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert yaml_out.exists()
    assert json_out.exists()
    assert md_out.exists()

    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert len(data["stages"]) == 2
    assert all(s["errors"] == 0 and s["sla_passed"] for s in data["stages"])
    assert data["recommendation"]["max_instances"] >= 1
    assert data["recommendation"]["estimated_per_chrome_ram_mb"] > 0

    ws = WorkerSettings(data_dir=tmp_path)
    applied = ws.apply_runtime_yaml(yaml_out)
    assert applied.max_instances == data["recommendation"]["max_instances"]
    assert "Recommended `max_instances`" in render_markdown_report(
        __import__("rbp_worker.benchmark", fromlist=["BenchmarkReport"]).BenchmarkReport.model_validate(data)
    )
