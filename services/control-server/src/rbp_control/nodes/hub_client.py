"""Internal HTTP RPC client used by rbp-api to invoke node operations on rbp-hub."""

from __future__ import annotations

import time
from typing import Any

import httpx
from pydantic import BaseModel
from rbp_protocol import CommandResultPayload, ErrorCode, MessageType

from rbp_control.errors import AppError
from rbp_control.metrics import INTERNAL_RPC_DURATION_SECONDS, INTERNAL_RPC_FAILURES_TOTAL


class HubClient:
    """HTTP RPC client for rbp-api -> rbp-hub /internal/v1/* endpoints."""

    def __init__(
        self,
        *,
        hub_base_url: str,
        internal_token: str,
        default_timeout_seconds: float = 35.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = hub_base_url.rstrip("/")
        self._token = internal_token
        self._timeout = default_timeout_seconds
        self._transport = transport

    def _client(self, request_timeout: float) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "base_url": self._base_url,
            "timeout": request_timeout,
            "trust_env": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def send_command(
        self,
        node_id: str,
        *,
        command_type: MessageType,
        payload: BaseModel | dict[str, Any],
        request_id: str,
        deadline_seconds: float = 15.0,
    ) -> CommandResultPayload:
        """Send a command to a connected node via rbp-hub, mapping transport errors."""
        payload_dict = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
        http_timeout = max(self._timeout, deadline_seconds + 5.0)
        op_name = f"command.{command_type.value.lower()}"
        t0 = time.monotonic()
        try:
            async with self._client(http_timeout) as client:
                resp = await client.post(
                    f"/internal/v1/nodes/{node_id}/commands",
                    headers={"X-Internal-Token": self._token},
                    json={
                        "command_type": command_type.value,
                        "request_id": request_id,
                        "deadline_seconds": deadline_seconds,
                        "payload": payload_dict,
                    },
                )
        except httpx.TimeoutException as exc:
            INTERNAL_RPC_DURATION_SECONDS.labels(operation=op_name, outcome="timeout").observe(
                time.monotonic() - t0
            )
            INTERNAL_RPC_FAILURES_TOTAL.labels(operation=op_name).inc()
            raise AppError(
                ErrorCode.DEADLINE_EXCEEDED,
                "Control command timed out; outcome unknown and requires reconciliation",
                details={
                    "node_id": node_id,
                    "command_type": command_type.value,
                    "request_id": request_id,
                    "reconcile_required": True,
                    "outcome": "unknown",
                },
            ) from exc
        except httpx.TransportError as exc:
            INTERNAL_RPC_DURATION_SECONDS.labels(operation=op_name, outcome="transport_error").observe(
                time.monotonic() - t0
            )
            INTERNAL_RPC_FAILURES_TOTAL.labels(operation=op_name).inc()
            raise AppError(
                ErrorCode.NODE_OFFLINE,
                f"rbp-hub unreachable while contacting node {node_id}",
                details={"node_id": node_id, "cause": type(exc).__name__},
            ) from exc

        if resp.status_code >= 400:
            INTERNAL_RPC_DURATION_SECONDS.labels(operation=op_name, outcome="error").observe(
                time.monotonic() - t0
            )
            INTERNAL_RPC_FAILURES_TOTAL.labels(operation=op_name).inc()
            err_code = ErrorCode.INTERNAL
            err_msg = f"Hub RPC failed with status {resp.status_code}"
            err_details: dict[str, Any] = {}
            try:
                body = resp.json()
                err_obj = body.get("error", {})
                raw_code = err_obj.get("code")
                if isinstance(raw_code, str) and raw_code in ErrorCode.__members__:
                    err_code = ErrorCode(raw_code)
                err_msg = str(err_obj.get("message") or err_msg)
                if isinstance(err_obj.get("details"), dict):
                    err_details = err_obj["details"]
            except Exception:
                pass
            raise AppError(err_code, err_msg, details=err_details)

        INTERNAL_RPC_DURATION_SECONDS.labels(operation=op_name, outcome="ok").observe(
            time.monotonic() - t0
        )
        return CommandResultPayload.model_validate(resp.json())

    async def disconnect_node(self, node_id: str, *, reason: str = "credential_revoked") -> bool:
        """Instruct rbp-hub to disconnect an active node WebSocket immediately."""
        try:
            async with self._client(5.0) as client:
                resp = await client.post(
                    f"/internal/v1/nodes/{node_id}/disconnect",
                    headers={"X-Internal-Token": self._token},
                    json={"reason": reason},
                )
                return resp.status_code < 400
        except httpx.HTTPError:
            return False

    async def close_lease_tunnels(
        self,
        lease_id: str,
        *,
        close_code: int = 4410,
        reason: str = "lease_ended",
    ) -> dict[str, Any] | None:
        """Ask rbp-hub to close client CDP connections and send CLOSE_TUNNEL for a lease."""
        t0 = time.monotonic()
        try:
            async with self._client(12.0) as client:
                resp = await client.post(
                    f"/internal/v1/leases/{lease_id}/close",
                    headers={"X-Internal-Token": self._token},
                    json={"close_code": close_code, "reason": reason},
                )
                if resp.status_code < 400:
                    INTERNAL_RPC_DURATION_SECONDS.labels(
                        operation="lease.close", outcome="ok"
                    ).observe(time.monotonic() - t0)
                    data: dict[str, Any] = resp.json()
                    return data
                INTERNAL_RPC_DURATION_SECONDS.labels(
                    operation="lease.close", outcome="error"
                ).observe(time.monotonic() - t0)
                INTERNAL_RPC_FAILURES_TOTAL.labels(operation="lease.close").inc()
        except httpx.HTTPError:
            INTERNAL_RPC_DURATION_SECONDS.labels(
                operation="lease.close", outcome="transport_error"
            ).observe(time.monotonic() - t0)
            INTERNAL_RPC_FAILURES_TOTAL.labels(operation="lease.close").inc()
            return None
        return None
