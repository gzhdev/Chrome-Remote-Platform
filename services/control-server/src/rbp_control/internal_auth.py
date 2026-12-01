"""Service-to-service internal RPC authentication."""

from __future__ import annotations

import secrets

from fastapi import Depends, Header
from rbp_protocol import ErrorCode

from rbp_control.config import ControlSettings, get_settings
from rbp_control.errors import AppError


async def require_internal_token(
    x_internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
    settings: ControlSettings = Depends(get_settings),
) -> None:
    """Validate internal service-to-service token on /internal/v1/* routes."""
    expected = settings.internal.rpc_token
    if not x_internal_token or not secrets.compare_digest(x_internal_token, expected):
        raise AppError(
            ErrorCode.UNAUTHENTICATED,
            "Missing or invalid internal service token",
        )
