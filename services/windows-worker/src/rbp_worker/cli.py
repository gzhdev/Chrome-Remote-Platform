"""CLI entrypoint for rbp-worker (enroll, run)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import uvicorn

from rbp_worker.benchmark import render_markdown_report, run_worker_benchmark, write_runtime_yaml
from rbp_worker.config import RuntimeConfigWatcher, WorkerSettings
from rbp_worker.control_client import (
    ControlClient,
    build_ssl_context,
    enroll_with_control_plane,
    load_node_credential,
)
from rbp_worker.instance_manager import InstanceManager
from rbp_worker.local_api import create_local_diagnostic_app
from rbp_worker.logging_setup import cleanup_old_logs, configure_worker_logging
from rbp_worker.store import WorkerStore
from rbp_worker.tunnel_manager import TunnelManager
from rbp_worker.win32_utils import SingleInstanceError, SingleInstanceLock


async def _run_worker(settings: WorkerSettings) -> int:
    settings.ensure_directories()
    settings.apply_runtime_yaml()
    configure_worker_logging(settings.logs_dir, level=settings.log_level)
    cleanup_old_logs(settings.logs_dir)

    cred = load_node_credential(settings.credential_path)
    lock = SingleInstanceLock(
        f"RBP-Worker-{cred.node_id}",
        settings.data_dir / "worker.lock",
    )
    try:
        lock.acquire()
    except SingleInstanceError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    store = WorkerStore(settings.db_path)
    manager = InstanceManager(settings, store)
    await manager.recover_on_startup()
    manager.start_health_monitor()

    ssl_ctx = build_ssl_context(settings.ca_bundle_path)
    tunnels = TunnelManager(
        tunnel_ws_url=settings.tunnel_ws_url,
        store=store,
        instance_manager=manager,
        ssl_context=ssl_ctx,
    )
    client = ControlClient(
        settings=settings,
        store=store,
        instance_manager=manager,
        tunnel_manager=tunnels,
        credential=cred,
    )
    watcher = RuntimeConfigWatcher(settings)
    watcher.start()
    client.start()

    local_app = create_local_diagnostic_app(settings, store, manager)
    config = uvicorn.Config(
        local_app,
        host="127.0.0.1",
        port=settings.local_api_port,
        workers=1,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    try:
        await server.serve()
    finally:
        await client.stop()
        await tunnels.close_all(reason="worker_shutdown")
        await watcher.stop()
        await manager.stop_health_monitor()
        store.close()
        lock.release()
    return 0


def add_benchmark_arguments(parser: argparse.ArgumentParser) -> None:
    """Register benchmark CLI options onto an argparse parser."""
    parser.add_argument(
        "--data-dir", type=Path, default=None, help="Worker data directory (disk & temp probe)"
    )
    parser.add_argument(
        "--chrome-path", type=Path, default=None, help="Path to Chrome for Testing chrome.exe"
    )
    parser.add_argument(
        "--steps",
        type=str,
        default=None,
        help="Comma-separated concurrency ladder (e.g. 1,2,4,6); auto-computed if omitted",
    )
    parser.add_argument("--max-step", type=int, default=8, help="Max auto concurrency step (default: 8)")
    parser.add_argument(
        "--driver",
        choices=("auto", "cdp", "playwright"),
        default="auto",
        help="Browser exercise driver (default: auto)",
    )
    parser.add_argument(
        "--max-start-sla", type=float, default=8.0, help="Avg start SLA in seconds (default: 8.0)"
    )
    parser.add_argument(
        "--max-op-sla", type=float, default=10.0, help="Max page+shot SLA in seconds (default: 10.0)"
    )
    parser.add_argument(
        "--cpu-ceiling",
        type=float,
        default=85.0,
        help="Target host CPU soft ceiling percent (default: 85.0)",
    )
    parser.add_argument(
        "--write-runtime-yaml",
        type=Path,
        default=None,
        help="Write recommended runtime.yaml to this path",
    )
    parser.add_argument(
        "--report-out", type=Path, default=None, help="Write Markdown report to this path"
    )
    parser.add_argument(
        "--json-out", type=Path, default=None, help="Write JSON report & recommendation to path"
    )


def execute_benchmark_args(args: argparse.Namespace, settings: WorkerSettings) -> int:
    """Execute worker benchmark and emit formatted report + optional config files."""
    if getattr(args, "data_dir", None):
        settings.data_dir = args.data_dir
    chrome = getattr(args, "chrome_path", None) or settings.chrome_path
    steps = (
        [int(x.strip()) for x in str(args.steps).split(",") if x.strip()]
        if getattr(args, "steps", None)
        else None
    )
    report = asyncio.run(
        run_worker_benchmark(
            chrome_path=chrome,
            data_dir=settings.data_dir,
            steps=steps,
            max_step=int(args.max_step),
            driver=args.driver,
            max_start_sla_s=float(args.max_start_sla),
            max_op_sla_s=float(args.max_op_sla),
            target_cpu_ceiling_pct=float(args.cpu_ceiling),
        )
    )
    md = render_markdown_report(report)
    print(md)
    if args.write_runtime_yaml is not None:
        write_runtime_yaml(args.write_runtime_yaml, report.recommendation)
        print(f"Wrote recommended runtime.yaml -> {args.write_runtime_yaml}")
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(md, encoding="utf-8")
        print(f"Wrote benchmark report -> {args.report_out}")
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        print(f"Wrote benchmark JSON -> {args.json_out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rbp-worker", description="RBP Windows Browser Service Worker")
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="Run the worker service")
    run_p.add_argument("--data-dir", type=Path, default=None)

    enroll = sub.add_parser("enroll", help="Enroll node using one-time token")
    enroll.add_argument("--token", required=True)
    enroll.add_argument("--api-url", required=True)
    enroll.add_argument("--name", default=None)
    enroll.add_argument("--data-dir", type=Path, default=None)
    enroll.add_argument("--ca-bundle", type=Path, default=None)

    bench = sub.add_parser("benchmark", help="Benchmark host Chrome performance and recommend config")
    add_benchmark_arguments(bench)

    args = parser.parse_args(argv)
    settings = WorkerSettings()
    if getattr(args, "data_dir", None):
        settings.data_dir = args.data_dir

    if args.command == "benchmark":
        return execute_benchmark_args(args, settings)

    if args.command == "enroll":
        ca_path = args.ca_bundle or settings.ca_bundle_path
        stored = asyncio.run(
            enroll_with_control_plane(
                api_base_url=args.api_url,
                enroll_token=args.token,
                node_name=args.name,
                credential_path=settings.credential_path,
                ca_bundle_path=ca_path,
            )
        )
        print(
            json.dumps(
                {
                    "node_id": stored.node_id,
                    "credential_path": str(settings.credential_path),
                    "expires_at": stored.expires_at.isoformat(),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "run":
        return asyncio.run(_run_worker(settings))

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
