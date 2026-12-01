"""Typed SDK exceptions mapped from central RBP ErrorCode responses."""

from __future__ import annotations

from typing import Any

from rbp_protocol import ErrorCode


class RbpError(Exception):
    """Base exception raised by RBP SDK calls (never exposes API keys)."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        status_code: int = 500,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        self.retryable = retryable
        self.details = details or {}
        self.request_id = request_id
        super().__init__(f"[{code.value}] {message}")


class AuthenticationError(RbpError):
    pass


class ForbiddenError(RbpError):
    pass


class NotFoundError(RbpError):
    pass


class ProfileNotFoundError(NotFoundError):
    pass


class ValidationFailedError(RbpError):
    pass


class ProfileInUseError(RbpError):
    pass


class LeaseConflictError(RbpError):
    pass


class LeaseExpiredError(RbpError):
    pass


class NodeCapacityReachedError(RbpError):
    pass


class StaleEpochError(RbpError):
    pass


class QuotaExceededError(RbpError):
    pass


class RateLimitedError(RbpError):
    pass


class ResourceExhaustedError(RbpError):
    pass


class NodeOfflineError(RbpError):
    pass


class TunnelTimeoutError(RbpError):
    pass


class CaptureTimeoutError(RbpError):
    pass


_ERROR_MAP: dict[ErrorCode, type[RbpError]] = {
    ErrorCode.UNAUTHENTICATED: AuthenticationError,
    ErrorCode.FORBIDDEN: ForbiddenError,
    ErrorCode.NOT_FOUND: NotFoundError,
    ErrorCode.PROFILE_NOT_FOUND: ProfileNotFoundError,
    ErrorCode.VALIDATION_FAILED: ValidationFailedError,
    ErrorCode.PROFILE_IN_USE: ProfileInUseError,
    ErrorCode.LEASE_CONFLICT: LeaseConflictError,
    ErrorCode.LEASE_EXPIRED: LeaseExpiredError,
    ErrorCode.NODE_CAPACITY_REACHED: NodeCapacityReachedError,
    ErrorCode.STALE_EPOCH: StaleEpochError,
    ErrorCode.QUOTA_EXCEEDED: QuotaExceededError,
    ErrorCode.RATE_LIMITED: RateLimitedError,
    ErrorCode.RESOURCE_EXHAUSTED: ResourceExhaustedError,
    ErrorCode.NODE_OFFLINE: NodeOfflineError,
    ErrorCode.TUNNEL_TIMEOUT: TunnelTimeoutError,
    ErrorCode.CAPTURE_TIMEOUT: CaptureTimeoutError,
}


def exception_from_response(status_code: int, body: Any) -> RbpError:
    """Map an HTTP JSON error payload into the corresponding typed RbpError."""
    err_obj = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err_obj, dict):
        code = (
            ErrorCode.UNAUTHENTICATED
            if status_code == 401
            else ErrorCode.FORBIDDEN
            if status_code == 403
            else ErrorCode.NOT_FOUND
            if status_code == 404
            else ErrorCode.INTERNAL
        )
        return (_ERROR_MAP.get(code, RbpError))(
            code,
            f"HTTP {status_code}",
            status_code=status_code,
        )

    raw_code = str(err_obj.get("code") or ErrorCode.INTERNAL.value)
    code = ErrorCode(raw_code) if raw_code in ErrorCode.__members__ else ErrorCode.INTERNAL
    exc_cls = _ERROR_MAP.get(code, RbpError)
    details = err_obj.get("details")
    return exc_cls(
        code,
        str(err_obj.get("message") or raw_code),
        status_code=status_code,
        retryable=bool(err_obj.get("retryable", False)),
        details=dict(details) if isinstance(details, dict) else {},
        request_id=str(err_obj["request_id"]) if err_obj.get("request_id") else None,
    )
