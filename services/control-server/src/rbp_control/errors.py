"""Application error exceptions and FastAPI error/request-id middlewares."""

from __future__ import annotations

import time
import uuid
from typing import Any

import structlog
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from rbp_protocol import ErrorCode, ErrorDetail, ErrorResponse, default_retryable_for, http_status_for
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from rbp_control.logging import redact_text

logger = structlog.get_logger("rbp.http")


class AppError(Exception):
    """Domain error mapped deterministically to RBP ErrorResponse."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retryable: bool | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.retryable = default_retryable_for(code) if retryable is None else retryable
        self.status_code = http_status_for(code) if status_code is None else status_code
        self.details = details or {}
        self.headers = headers or {}
        super().__init__(message)


def get_request_id(request: Request) -> str:
    rid = getattr(request.state, "request_id", None)
    if isinstance(rid, str) and rid:
        return rid
    return str(uuid.uuid4())


class RequestIdAndHttpsMiddleware(BaseHTTPMiddleware):
    """Attach X-Request-Id, bind structlog contextvars, and enforce HTTPS in production."""

    def __init__(self, app: Any, *, environment: str = "development") -> None:
        super().__init__(app)
        self.environment = environment

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        req_id = request.headers.get("X-Request-Id") or str(uuid.uuid4())
        request.state.request_id = req_id

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=req_id)

        if self.environment == "production" and not (
            request.url.path in ("/healthz", "/readyz", "/metrics")
            or request.url.path.startswith("/internal/")
        ):
            proto = request.headers.get("X-Forwarded-Proto", request.url.scheme)
            if proto.lower() != "https":
                err = ErrorResponse(
                    error=ErrorDetail(
                        code=ErrorCode.VALIDATION_FAILED,
                        message="HTTPS is required in production",
                        retryable=False,
                        details={},
                    ),
                    request_id=req_id,
                )
                return JSONResponse(
                    status_code=426,
                    content=err.model_dump(mode="json"),
                    headers={"X-Request-Id": req_id},
                )

        t0 = time.monotonic()
        response = await call_next(request)
        elapsed = time.monotonic() - t0
        refresh_cookies = getattr(request.state, "refresh_session_cookies", None)
        if refresh_cookies is not None and not getattr(request.state, "session_logged_out", False):
            session_val, csrf_val, max_age, is_prod = refresh_cookies
            response.set_cookie(
                key="rbp_session",
                value=session_val,
                httponly=True,
                secure=is_prod,
                samesite="strict",
                max_age=max_age,
                path="/",
            )
            response.set_cookie(
                key="rbp_csrf",
                value=csrf_val,
                httponly=False,
                secure=is_prod,
                samesite="strict",
                max_age=max_age,
                path="/",
            )
        response.headers["X-Request-Id"] = req_id
        route_obj = request.scope.get("route")
        route_tmpl = getattr(route_obj, "path", None) or "unmatched"
        from rbp_control.metrics import HTTP_REQUEST_DURATION_SECONDS

        HTTP_REQUEST_DURATION_SECONDS.labels(
            method=request.method,
            route=str(route_tmpl),
            status_code=str(response.status_code),
        ).observe(elapsed)
        logger.info(
            "http_request",
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
        )
        return response


def register_exception_handlers(app: FastAPI) -> None:
    """Register uniform ErrorResponse handlers for all exceptions."""

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        req_id = get_request_id(request)
        payload = ErrorResponse(
            error=ErrorDetail(
                code=exc.code,
                message=redact_text(exc.message),
                retryable=exc.retryable,
                details=exc.details,
            ),
            request_id=req_id,
        )
        headers = {"X-Request-Id": req_id, **exc.headers}
        return JSONResponse(
            status_code=exc.status_code,
            content=payload.model_dump(mode="json"),
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        req_id = get_request_id(request)
        payload = ErrorResponse(
            error=ErrorDetail(
                code=ErrorCode.VALIDATION_FAILED,
                message="Request validation failed",
                retryable=False,
                details={
                    "errors": [
                        {"loc": list(e.get("loc", ())), "msg": str(e.get("msg", ""))} for e in exc.errors()
                    ]
                },
            ),
            request_id=req_id,
        )
        return JSONResponse(
            status_code=422,
            content=payload.model_dump(mode="json"),
            headers={"X-Request-Id": req_id},
        )

    @app.exception_handler(HTTPException)
    async def handle_http_exception(request: Request, exc: HTTPException) -> JSONResponse:
        req_id = get_request_id(request)
        code = ErrorCode.NOT_FOUND if exc.status_code == 404 else ErrorCode.INTERNAL
        if exc.status_code == 401:
            code = ErrorCode.UNAUTHENTICATED
        elif exc.status_code == 403:
            code = ErrorCode.FORBIDDEN
        payload = ErrorResponse(
            error=ErrorDetail(
                code=code,
                message=redact_text(str(exc.detail)),
                retryable=default_retryable_for(code),
                details={},
            ),
            request_id=req_id,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=payload.model_dump(mode="json"),
            headers={"X-Request-Id": req_id},
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        req_id = get_request_id(request)
        logger.exception("unhandled_exception", exc_type=type(exc).__name__)
        payload = ErrorResponse(
            error=ErrorDetail(
                code=ErrorCode.INTERNAL,
                message="Internal server error",
                retryable=True,
                details={},
            ),
            request_id=req_id,
        )
        return JSONResponse(
            status_code=500,
            content=payload.model_dump(mode="json"),
            headers={"X-Request-Id": req_id},
        )
