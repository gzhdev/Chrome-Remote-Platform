"""Structured JSON logging with structlog and automatic secret redaction."""

from __future__ import annotations

import logging
import re
from typing import Any

import structlog

_SENSITIVE_KEYS = frozenset(
    {
        "authorization",
        "cookie",
        "set-cookie",
        "ticket",
        "tunnel_nonce",
        "nonce",
        "upload_token",
        "api_key",
        "key",
        "secret",
        "password",
        "csrf_token",
        "x-internal-token",
        "x-csrf-token",
    }
)

_TOKEN_PATTERNS = [
    re.compile(r"(Bearer\s+)[^\s\"']+", re.IGNORECASE),
    re.compile(r"\b(rbp_[A-Za-z0-9_-]{6,})\b"),
    re.compile(r"\b(rbpn_[A-Za-z0-9_-]{6,})\b"),
    re.compile(r"((?:[?&]|\b)(?:ticket|token|upload_token|nonce)=)[^&\s\"']+", re.IGNORECASE),
]


def redact_text(value: str) -> str:
    """Redact bearer tokens, API/node keys, and query tickets from strings."""
    out = value
    out = _TOKEN_PATTERNS[0].sub(r"\1[REDACTED]", out)
    out = _TOKEN_PATTERNS[1].sub("[REDACTED_API_KEY]", out)
    out = _TOKEN_PATTERNS[2].sub("[REDACTED_NODE_CRED]", out)
    out = _TOKEN_PATTERNS[3].sub(r"\1[REDACTED]", out)
    return out


def _redact_value(key: str | None, val: Any) -> Any:
    if key and key.lower() in _SENSITIVE_KEYS:
        return "[REDACTED]"
    if isinstance(val, str):
        return redact_text(val)
    if isinstance(val, dict):
        return {k: _redact_value(str(k), v) for k, v in val.items()}
    if isinstance(val, list):
        return [_redact_value(key, item) for item in val]
    return val


def redact_secrets_processor(
    _logger: Any,
    _method_name: str,
    event_dict: dict[str, Any],
) -> dict[str, Any]:
    """Structlog processor scrubbing secret keys and token patterns."""
    return {k: _redact_value(k, v) for k, v in event_dict.items()}


class SecretRedactingLoggingFilter(logging.Filter):
    """Stdlib logging filter redacting query tickets, bearer tokens, and keys (e.g. uvicorn logs)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = redact_text(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = None
        except Exception:
            if isinstance(record.msg, str):
                record.msg = redact_text(record.msg)
        return True


def install_uvicorn_secret_redaction() -> None:
    """Attach secret-redaction filter to uvicorn loggers (handshake & access logs)."""
    flt = SecretRedactingLoggingFilter()
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lgr = logging.getLogger(name)
        if not any(isinstance(existing, SecretRedactingLoggingFilter) for existing in lgr.filters):
            lgr.addFilter(flt)


def configure_logging(component: str, log_level: str = "INFO") -> None:
    """Configure structlog JSON output with contextvars and secret redaction."""
    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(format="%(message)s", level=level, force=True)
    install_uvicorn_secret_redaction()

    def _inject_component(
        _logger: Any,
        _method_name: str,
        event_dict: dict[str, Any],
    ) -> dict[str, Any]:
        event_dict.setdefault("component", component)
        return event_dict

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True, key="ts"),
            _inject_component,
            redact_secrets_processor,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )
