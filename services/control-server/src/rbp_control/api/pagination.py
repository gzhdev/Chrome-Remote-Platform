"""Cursor-based pagination helpers."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, TypeVar

from rbp_protocol import ErrorCode

from rbp_control.errors import AppError

_T = TypeVar("_T")

DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 200


def validate_limit(limit: int | None) -> int:
    """Validate and normalize page limit (default 50, max 200)."""
    if limit is None:
        return DEFAULT_PAGE_LIMIT
    if limit < 1 or limit > MAX_PAGE_LIMIT:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"limit must be between 1 and {MAX_PAGE_LIMIT}",
            details={"limit": limit, "max_limit": MAX_PAGE_LIMIT},
        )
    return limit


def encode_cursor(payload: dict[str, Any]) -> str:
    """Encode an opaque cursor dict as URL-safe base64."""
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> dict[str, Any]:
    """Decode an opaque cursor string or raise VALIDATION_FAILED."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("cursor must decode to object")
        return obj
    except Exception as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "Invalid pagination cursor") from exc


def decode_ts_id_cursor(cursor: str | None) -> tuple[datetime, str] | None:
    """Decode a descending (timestamp, id) keyset cursor."""
    if cursor is None:
        return None
    obj = decode_cursor(cursor)
    ts_raw = obj.get("ts")
    rec_id = obj.get("id")
    if not isinstance(ts_raw, str) or not isinstance(rec_id, str) or not rec_id:
        raise AppError(ErrorCode.VALIDATION_FAILED, "Invalid pagination cursor")
    try:
        ts = datetime.fromisoformat(ts_raw)
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "Invalid pagination cursor") from exc
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts, rec_id


def slice_ts_id_page(
    rows: list[_T],
    page_limit: int,
    *,
    ts_getter: Callable[[_T], datetime],
    id_getter: Callable[[_T], str],
) -> tuple[list[_T], str | None]:
    """Trim a (limit + 1) query result and encode next_cursor if more rows exist."""
    if len(rows) <= page_limit:
        return rows, None
    page = rows[:page_limit]
    last = page[-1]
    return page, encode_cursor({"ts": ts_getter(last).isoformat(), "id": id_getter(last)})
