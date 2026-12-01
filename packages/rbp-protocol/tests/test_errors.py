"""Unit tests for rbp_protocol error codes and HTTP mappings."""

from __future__ import annotations

import pytest
from rbp_protocol import (
    ERROR_DEFAULT_RETRYABLE,
    ERROR_HTTP_STATUS,
    ErrorCode,
    ErrorDetail,
    ErrorResponse,
    default_retryable_for,
    http_status_for,
)

EXPECTED_REST_STATUS: dict[ErrorCode, int] = {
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
}


def test_all_error_codes_have_status_and_retryable() -> None:
    assert set(ERROR_HTTP_STATUS.keys()) == set(ErrorCode)
    assert set(ERROR_DEFAULT_RETRYABLE.keys()) == set(ErrorCode)


@pytest.mark.parametrize(("code", "status"), EXPECTED_REST_STATUS.items())
def test_rest_http_mapping(code: ErrorCode, status: int) -> None:
    assert http_status_for(code) == status
    assert isinstance(default_retryable_for(code), bool)


def test_error_response_roundtrip() -> None:
    resp = ErrorResponse(
        error=ErrorDetail(
            code=ErrorCode.PROFILE_IN_USE,
            message="Profile is active on another instance",
            retryable=True,
            details={"profile_id": "p-1"},
        ),
        request_id="req-123",
    )
    decoded = ErrorResponse.model_validate_json(resp.model_dump_json())
    assert decoded == resp
