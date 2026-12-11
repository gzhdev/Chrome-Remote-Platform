"""FastAPI dependencies for Bearer API Key and Console Session authentication + CSRF + scopes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Cookie, Depends, Header, Request
from rbp_protocol import ErrorCode, PrincipalRole
from sqlalchemy.ext.asyncio import AsyncSession

from rbp_control.auth.keys import constant_time_equals
from rbp_control.auth.service import (
    ROLE_ALLOWED_SCOPES,
    authenticate_api_key,
    authenticate_console_session,
)
from rbp_control.config import ControlSettings, get_settings
from rbp_control.db.models import Principal
from rbp_control.errors import AppError


@dataclass
class AuthContext:
    principal: Principal
    role: PrincipalRole
    effective_scopes: frozenset[str]
    auth_method: str  # "api_key" | "console_session"
    session_id: str | None = None
    key_id: str | None = None


async def get_db_session(request: Request) -> AsyncSession:  # type: ignore[misc]
    factory = request.app.state.session_factory
    async with factory() as session:
        yield session


async def get_auth_context(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
    session_cookie: str | None = Cookie(default=None, alias="rbp_session"),
    x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    csrf_cookie: str | None = Cookie(default=None, alias="rbp_csrf"),
    session: AsyncSession = Depends(get_db_session),
    settings: ControlSettings = Depends(get_settings),
) -> AuthContext:
    """Authenticate caller via Bearer API key or Console session cookie + CSRF."""
    if authorization and authorization.startswith("Bearer "):
        token = authorization.removeprefix("Bearer ").strip()
        # Reject node credentials on client REST API (domain separation)
        if not token.startswith("rbp_"):
            raise AppError(ErrorCode.UNAUTHENTICATED, "Invalid API key credentials")
        matched = await authenticate_api_key(session, token=token, pepper=settings.auth.server_pepper)
        if matched is None:
            raise AppError(ErrorCode.UNAUTHENTICATED, "Invalid, expired, or revoked API key")
        principal, key_rec = matched
        limiter = getattr(request.app.state, "rate_limiter", None)
        if limiter is not None:
            await limiter.check(principal.id)
        role = PrincipalRole(principal.role)
        effective = ROLE_ALLOWED_SCOPES[role] & frozenset(key_rec.scopes)
        await session.commit()
        return AuthContext(
            principal=principal,
            role=role,
            effective_scopes=effective,
            auth_method="api_key",
            key_id=key_rec.id,
        )

    if session_cookie:
        matched_cs = await authenticate_console_session(
            session,
            raw_session_id=session_cookie,
            idle_minutes=settings.auth.console_session_idle_minutes,
        )
        if matched_cs is None:
            await session.commit()
            raise AppError(ErrorCode.UNAUTHENTICATED, "Console session missing or expired")
        principal, cs = matched_cs
        limiter = getattr(request.app.state, "rate_limiter", None)
        if limiter is not None:
            await limiter.check(principal.id)
        if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            if (
                not x_csrf_token
                or not csrf_cookie
                or not constant_time_equals(x_csrf_token, cs.csrf_token)
                or not constant_time_equals(csrf_cookie, cs.csrf_token)
            ):
                raise AppError(ErrorCode.FORBIDDEN, "Missing or invalid CSRF token")
        role = PrincipalRole(principal.role)
        effective = ROLE_ALLOWED_SCOPES[role] & frozenset(cs.scopes)
        await session.commit()
        # Schedule session & CSRF cookie refresh in middleware so it applies even to direct Response returns
        is_prod = settings.service.environment == "production"
        max_age = settings.auth.console_session_idle_minutes * 60
        request.state.refresh_session_cookies = (session_cookie, cs.csrf_token, max_age, is_prod)
        return AuthContext(
            principal=principal,
            role=role,
            effective_scopes=effective,
            auth_method="console_session",
            session_id=cs.id,
            key_id=cs.api_key_id,
        )

    raise AppError(ErrorCode.UNAUTHENTICATED, "Authentication required")


def require_scopes(*required: str):  # type: ignore[no-untyped-def]
    """Dependency factory requiring all specified scopes in AuthContext.effective_scopes."""

    async def _dep(ctx: Annotated[AuthContext, Depends(get_auth_context)]) -> AuthContext:
        missing = [s for s in required if s not in ctx.effective_scopes]
        if missing:
            raise AppError(
                ErrorCode.FORBIDDEN,
                f"Missing required scope(s): {', '.join(missing)}",
                details={"missing_scopes": missing},
            )
        return ctx

    return _dep


def require_any_scope(*allowed: str):  # type: ignore[no-untyped-def]
    """Dependency factory requiring at least one of the specified scopes."""

    async def _dep(ctx: Annotated[AuthContext, Depends(get_auth_context)]) -> AuthContext:
        if not any(s in ctx.effective_scopes for s in allowed):
            raise AppError(
                ErrorCode.FORBIDDEN,
                f"Missing required scope (one of: {', '.join(allowed)})",
                details={"required_any_of": list(allowed)},
            )
        return ctx

    return _dep
