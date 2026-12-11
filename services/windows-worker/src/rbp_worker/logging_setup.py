"""Worker and per-instance rotating log configuration (50 MiB / 14 days)."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

import structlog

MAX_LOG_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_BACKUP_COUNT = 14
RETENTION_DAYS = 14


def cleanup_old_logs(
    logs_dir: Path,
    *,
    retention_days: int = RETENTION_DAYS,
    now: datetime | None = None,
    exclude_paths: Iterable[Path | str] | None = None,
) -> int:
    """Remove rotated/instance log files older than retention_days, skipping active logs."""
    if not logs_dir.exists():
        return 0
    excluded: set[str] = {
        os.path.normcase(os.path.normpath(str((logs_dir / "worker.log").resolve())))
    }
    if exclude_paths is not None:
        for p in exclude_paths:
            try:
                excluded.add(os.path.normcase(os.path.normpath(str(Path(p).resolve()))))
            except (OSError, ValueError):
                excluded.add(os.path.normcase(os.path.normpath(str(p))))
    cur_now = now or datetime.now(UTC)
    cutoff_ts = (cur_now - timedelta(days=retention_days)).timestamp()
    removed = 0
    for item in logs_dir.iterdir():
        if not item.is_file():
            continue
        try:
            norm_item = os.path.normcase(os.path.normpath(str(item.resolve())))
        except (OSError, ValueError):
            norm_item = os.path.normcase(os.path.normpath(str(item)))
        if norm_item in excluded:
            continue
        try:
            if item.stat().st_mtime < cutoff_ts:
                item.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def create_rotating_handler(
    log_path: Path,
    *,
    max_bytes: int = MAX_LOG_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> RotatingFileHandler:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    return RotatingFileHandler(
        log_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )


def configure_worker_logging(
    logs_dir: Path,
    *,
    level: str = "INFO",
    max_bytes: int = MAX_LOG_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> tuple[logging.Logger, RotatingFileHandler]:
    """Configure structlog JSON logger backed by console + 50 MiB rotating file handler."""
    log_file = logs_dir / "worker.log"
    handler = create_rotating_handler(log_file, max_bytes=max_bytes, backup_count=backup_count)
    root_logger = logging.getLogger("rbp_worker")
    root_logger.handlers.clear()
    root_logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    root_logger.addHandler(handler)
    root_logger.propagate = False

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,
    )
    return root_logger, handler


def get_instance_log_path(logs_dir: Path, instance_id: str) -> Path:
    return logs_dir / f"chrome-{instance_id}.log"
