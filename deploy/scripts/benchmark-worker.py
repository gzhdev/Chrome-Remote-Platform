#!/usr/bin/env python3
"""Standalone deployment tool to benchmark a Windows Worker node and recommend config."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _bootstrap_repo_paths() -> None:
    """Allow running directly from a source checkout without pre-installing packages."""
    repo_root = Path(__file__).resolve().parents[2]
    for rel in ("packages/rbp-protocol/src", "services/windows-worker/src"):
        candidate = str(repo_root / rel)
        if candidate not in sys.path:
            sys.path.insert(0, candidate)


def main(argv: list[str] | None = None) -> int:
    _bootstrap_repo_paths()
    from rbp_worker.cli import add_benchmark_arguments, execute_benchmark_args
    from rbp_worker.config import WorkerSettings

    parser = argparse.ArgumentParser(
        prog="benchmark-worker.py",
        description="Benchmark an RBP Windows Worker node and compute recommended runtime configuration.",
    )
    add_benchmark_arguments(parser)
    args = parser.parse_args(argv)
    return execute_benchmark_args(args, WorkerSettings())


if __name__ == "__main__":
    raise SystemExit(main())
