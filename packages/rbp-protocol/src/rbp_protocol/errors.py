"""Error code catalog, HTTP status mapping, and unified error response models."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ErrorCode(StrEnum):
    """Stable error codes across REST API, control protocol, and SDK."""

    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN = "FORBIDDEN"
    PROFILE_NOT_FOUND = "PROFILE_NOT_FOUND"
    NOT_FOUND = "NOT_FOUND"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    PROFILE_IN_USE = "PROFILE_IN_USE"
    LEASE_CONFLICT = "LEASE_CONFLICT"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    NODE_CAPACITY_REACHED = "NODE_CAPACITY_REACHED"
    INVALID_STATE_TRANSITION = "INVALID_STATE_TRANSITION"
    STALE_EPOCH = "STALE_EPOCH"
    IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    RATE_LIMITED = "RATE_LIMITED"
    RESOURCE_EXHAUSTED = "RESOURCE_EXHAUSTED"
    NODE_OFFLINE = "NODE_OFFLINE"
    CDP_UNHEALTHY = "CDP_UNHEALTHY"
    CHROME_START_TIMEOUT = "CHROME_START_TIMEOUT"
    TUNNEL_TIMEOUT = "TUNNEL_TIMEOUT"
    CAPTURE_TIMEOUT = "CAPTURE_TIMEOUT"
    INTERNAL = "INTERNAL"

    # Control-plane protocol error codes
    PROTOCOL_INVALID = "PROTOCOL_INVALID"
    UNKNOWN_TYPE = "UNKNOWN_TYPE"
    HANDSHAKE_INCOMPLETE = "HANDSHAKE_INCOMPLETE"
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
    PROTOCOL_VERSION_UNSUPPORTED = "PROTOCOL_VERSION_UNSUPPORTED"
    MESSAGE_TOO_LARGE = "MESSAGE_TOO_LARGE"


ERROR_HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.UNAUTHENTICATED: 401,
    ErrorCode.FORBIDDEN: 403,
    ErrorCode.PROFILE_NOT_FOUND: 404,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.VALIDATION_FAILED: 422,
    ErrorCode.PROFILE_IN_USE: 409,
    ErrorCode.LEASE_CONFLICT: 409,
    ErrorCode.LEASE_EXPIRED: 409,
    ErrorCode.NODE_CAPACITY_REACHED: 409,
    ErrorCode.INVALID_STATE_TRANSITION: 409,
    ErrorCode.STALE_EPOCH: 409,
    ErrorCode.IDEMPOTENCY_KEY_REUSED: 422,
    ErrorCode.QUOTA_EXCEEDED: 429,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.RESOURCE_EXHAUSTED: 503,
    ErrorCode.NODE_OFFLINE: 503,
    ErrorCode.CDP_UNHEALTHY: 502,
    ErrorCode.CHROME_START_TIMEOUT: 504,
    ErrorCode.TUNNEL_TIMEOUT: 504,
    ErrorCode.CAPTURE_TIMEOUT: 504,
    ErrorCode.INTERNAL: 500,
    ErrorCode.PROTOCOL_INVALID: 400,
    ErrorCode.UNKNOWN_TYPE: 400,
    ErrorCode.HANDSHAKE_INCOMPLETE: 409,
    ErrorCode.DEADLINE_EXCEEDED: 504,
    ErrorCode.PROTOCOL_VERSION_UNSUPPORTED: 400,
    ErrorCode.MESSAGE_TOO_LARGE: 413,
}

ERROR_DEFAULT_RETRYABLE: dict[ErrorCode, bool] = {
    ErrorCode.UNAUTHENTICATED: False,
    ErrorCode.FORBIDDEN: False,
    ErrorCode.PROFILE_NOT_FOUND: False,
    ErrorCode.NOT_FOUND: False,
    ErrorCode.VALIDATION_FAILED: False,
    ErrorCode.PROFILE_IN_USE: True,
    ErrorCode.LEASE_CONFLICT: True,
    ErrorCode.LEASE_EXPIRED: False,
    ErrorCode.NODE_CAPACITY_REACHED: True,
    ErrorCode.INVALID_STATE_TRANSITION: False,
    ErrorCode.STALE_EPOCH: False,
    ErrorCode.IDEMPOTENCY_KEY_REUSED: False,
    ErrorCode.QUOTA_EXCEEDED: True,
    ErrorCode.RATE_LIMITED: True,
    ErrorCode.RESOURCE_EXHAUSTED: True,
    ErrorCode.NODE_OFFLINE: True,
    ErrorCode.CDP_UNHEALTHY: True,
    ErrorCode.CHROME_START_TIMEOUT: True,
    ErrorCode.TUNNEL_TIMEOUT: True,
    ErrorCode.CAPTURE_TIMEOUT: True,
    ErrorCode.INTERNAL: True,
    ErrorCode.PROTOCOL_INVALID: False,
    ErrorCode.UNKNOWN_TYPE: False,
    ErrorCode.HANDSHAKE_INCOMPLETE: True,
    ErrorCode.DEADLINE_EXCEEDED: True,
    ErrorCode.PROTOCOL_VERSION_UNSUPPORTED: False,
    ErrorCode.MESSAGE_TOO_LARGE: False,
}


def http_status_for(code: ErrorCode) -> int:
    """Return the canonical HTTP status code for a given ErrorCode."""
    return ERROR_HTTP_STATUS[code]


def default_retryable_for(code: ErrorCode) -> bool:
    """Return whether an error code is retryable by default."""
    return ERROR_DEFAULT_RETRYABLE[code]


class ErrorDetail(BaseModel):
    """Inner error object within unified REST error responses."""

    model_config = ConfigDict(extra="ignore")

    code: ErrorCode
    message: str
    retryable: bool
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    """Unified REST API error envelope."""

    model_config = ConfigDict(extra="ignore")

    error: ErrorDetail
    request_id: str
