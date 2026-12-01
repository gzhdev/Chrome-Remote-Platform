"""CLI entrypoint for rbp-hub (node control WSS, data tunnels, CDP Gateway)."""

from __future__ import annotations

import argparse
import copy
from typing import Any

import uvicorn
from uvicorn.config import LOGGING_CONFIG

from rbp_control.config import get_settings


def build_redacted_uvicorn_log_config() -> dict[str, Any]:
    """Return Uvicorn logging config with SecretRedactingLoggingFilter attached to all loggers."""
    cfg = copy.deepcopy(LOGGING_CONFIG)
    cfg["filters"] = {
        "rbp_redact": {
            "()": "rbp_control.logging.SecretRedactingLoggingFilter",
        }
    }
    for handler in cfg.get("handlers", {}).values():
        if isinstance(handler, dict):
            handler.setdefault("filters", []).append("rbp_redact")
    return cfg


def build_hub_uvicorn_kwargs(
    *, host: str = "0.0.0.0", port: int = 8001
) -> dict[str, Any]:
    """Build Uvicorn kwargs using BoundedWebSocketProtocol so at most 1 frame buffers in protocol."""
    cfg = get_settings()
    ws_max = cfg.cdp_gateway.max_message_mb * 1024 * 1024
    return {
        "factory": True,
        "host": host,
        "port": port,
        "ws": "rbp_control.hub.ws_protocol:BoundedWebSocketProtocol",
        "ws_max_size": ws_max,
        "ws_max_queue": 1,
        "ws_ping_interval": float(cfg.cdp_gateway.ws_ping_interval_seconds),
        "ws_ping_timeout": float(cfg.cdp_gateway.ws_ping_timeout_seconds),
        "log_config": build_redacted_uvicorn_log_config(),
        "log_level": "info",
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="rbp-hub", description="RBP Control Server Hub/Gateway plane")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args(argv)
    uvicorn.run(
        "rbp_control.hub.app:create_hub_app",
        **build_hub_uvicorn_kwargs(host=args.host, port=args.port),
    )


if __name__ == "__main__":
    main()
