"""Synchronous RBP client and lease-backed browser session with background renew & atexit release."""

from __future__ import annotations

import atexit
import contextlib
import threading
import time
import uuid
import weakref
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from rbp_protocol import ErrorCode

from rbp_sdk.exceptions import LeaseExpiredError, RbpError, ResourceExhaustedError, exception_from_response
from rbp_sdk.models import (
    ScreenshotResult,
    SdkConfig,
    TargetInfo,
    recoverable_grace_deadline,
)

SyncRevokedCallback = Callable[[str], None]
_OPEN_SYNC_SESSIONS: weakref.WeakSet[BrowserSession] = weakref.WeakSet()


def _cleanup_open_sessions_on_exit() -> None:
    for sess in list(_OPEN_SYNC_SESSIONS):
        with contextlib.suppress(Exception):
            sess.release()


atexit.register(_cleanup_open_sessions_on_exit)


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    try:
        body = resp.json()
    except Exception:
        body = None
    raise exception_from_response(resp.status_code, body)


class BrowserSession:
    """Synchronous lease session with background daemon renew thread and reliable release."""

    def __init__(
        self,
        *,
        client: httpx.Client,
        lease_data: dict[str, Any],
        on_revoked: SyncRevokedCallback | None = None,
    ) -> None:
        self._client = client
        self._lease = dict(lease_data)
        self._on_revoked = on_revoked
        self._state = str(lease_data.get("state", "ACTIVE")).lower()
        self._released = False
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        _OPEN_SYNC_SESSIONS.add(self)

    @property
    def lease_id(self) -> str:
        return str(self._lease["id"])

    @property
    def instance_id(self) -> str:
        return str(self._lease["instance_id"])

    @property
    def profile_id(self) -> str:
        return str(self._lease["profile_id"])

    @property
    def node_id(self) -> str:
        return str(self._lease["node_id"])

    @property
    def lease_epoch(self) -> int:
        return int(self._lease["lease_epoch"])

    @property
    def state(self) -> str:
        return self._state

    def start_background_renew(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._renew_loop, name=f"rbp-renew-{self.lease_id}", daemon=True
            )
            self._thread.start()

    def cdp_url(self) -> str:
        """Obtain a brand-new single-use CDP WebSocket URL (never cached)."""
        resp = self._client.post(f"/api/v1/leases/{self.lease_id}/connect-ticket")
        _raise_for_status(resp)
        return str(resp.json()["cdp_url"])

    def renew(self) -> dict[str, Any]:
        resp = self._client.post(
            f"/api/v1/leases/{self.lease_id}/renew",
            json={"lease_epoch": self.lease_epoch},
        )
        _raise_for_status(resp)
        data: dict[str, Any] = resp.json()
        self._lease = data
        self._state = str(data.get("state", "ACTIVE")).lower()
        return data

    def list_targets(self) -> list[TargetInfo]:
        resp = self._client.get(f"/api/v1/instances/{self.instance_id}/targets")
        _raise_for_status(resp)
        return [
            TargetInfo(
                target_id=str(t["target_id"]),
                type=str(t.get("type", "page")),
                title=str(t.get("title", "")),
                url=str(t.get("url", "")),
                attached=bool(t.get("attached", False)),
            )
            for t in resp.json()
        ]

    def screenshot(
        self,
        target_id: str,
        *,
        full_page: bool = False,
        max_height_px: int = 16384,
        poll_interval_seconds: float = 0.5,
    ) -> ScreenshotResult:
        resp = self._client.post(
            f"/api/v1/instances/{self.instance_id}/targets/{target_id}/screenshots",
            json={"format": "png", "full_page": full_page, "max_height_px": max_height_px},
        )
        _raise_for_status(resp)
        cap = resp.json()
        cap_id = str(cap["id"])
        while cap.get("state") == "PENDING":
            time.sleep(poll_interval_seconds)
            r_poll = self._client.get(f"/api/v1/captures/{cap_id}")
            _raise_for_status(r_poll)
            cap = r_poll.json()

        if cap.get("state") != "COMPLETED":
            raise RbpError(
                ErrorCode(str(cap.get("error_code") or ErrorCode.INTERNAL.value)),
                f"Screenshot {cap_id} ended in state {cap.get('state')}",
            )

        r_bin = self._client.get(f"/api/v1/captures/{cap_id}/content")
        _raise_for_status(r_bin)
        captured_at_raw = cap.get("captured_at")
        captured_at = datetime.fromisoformat(str(captured_at_raw)) if captured_at_raw else None
        return ScreenshotResult(
            capture_id=cap_id,
            data=r_bin.content,
            sha256=str(cap.get("sha256") or ""),
            width=int(cap["width"]) if cap.get("width") is not None else None,
            height=int(cap["height"]) if cap.get("height") is not None else None,
            size_bytes=len(r_bin.content),
            truncated=bool(cap.get("truncated", False)),
            captured_at=captured_at,
        )

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._stop_ev.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        with contextlib.suppress(httpx.HTTPError, RbpError):
            resp = self._client.delete(f"/api/v1/leases/{self.lease_id}")
            if resp.status_code < 400:
                self._state = "released"

    def _notify_revoked(self, reason: str) -> None:
        self._state = "revoked"
        if self._on_revoked is not None:
            self._on_revoked(reason)

    def _renew_loop(self) -> None:
        interval = max(0.2, float(self._lease.get("renew_after_seconds", 30)))
        backoff = 1.0
        while not self._stop_ev.wait(timeout=interval):
            try:
                self.renew()
                backoff = 1.0
                interval = max(0.2, float(self._lease.get("renew_after_seconds", 30)))
            except (LeaseExpiredError, RbpError, httpx.HTTPError) as exc:
                if isinstance(exc, RbpError) and exc.code in {
                    ErrorCode.LEASE_EXPIRED,
                    ErrorCode.NOT_FOUND,
                    ErrorCode.STALE_EPOCH,
                }:
                    self._notify_revoked(exc.code.value)
                    break
                deadline = recoverable_grace_deadline(self._lease)
                if deadline is not None and deadline <= datetime.now(UTC):
                    self._notify_revoked("grace_expired")
                    break
                interval = min(backoff, 10.0)
                backoff = min(backoff * 2.0, 15.0)

    def __enter__(self) -> BrowserSession:
        self.start_background_renew()
        return self

    def __exit__(self, *_exc: Any) -> None:
        with contextlib.suppress(Exception):
            self.release()


class RbpClient:
    """Synchronous RBP platform client."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        ca_bundle: str | None = None,
        config: SdkConfig | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        base_cfg = config or SdkConfig()
        self._config = SdkConfig(
            base_url=base_url or base_cfg.base_url,
            api_key=api_key if api_key is not None else base_cfg.api_key,
            ca_bundle=ca_bundle if ca_bundle is not None else base_cfg.ca_bundle,
            request_timeout_seconds=base_cfg.request_timeout_seconds,
            max_acquire_retries=base_cfg.max_acquire_retries,
            poll_interval_seconds=base_cfg.poll_interval_seconds,
            trust_env=base_cfg.trust_env,
        )
        headers: dict[str, str] = {}
        if self._config.api_key:
            headers["Authorization"] = f"Bearer {self._config.api_key}"
        client_kwargs: dict[str, Any] = {
            "base_url": self._config.normalized_base_url(),
            "headers": headers,
            "verify": self._config.ssl_verify(),
            "timeout": self._config.request_timeout_seconds,
            "trust_env": self._config.trust_env,
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._http = httpx.Client(**client_kwargs)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> RbpClient:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def acquire(
        self,
        *,
        profile_id: str | None = None,
        reuse: bool = True,
        wait_timeout: int = 0,
        node_tags: list[str] | None = None,
        on_revoked: SyncRevokedCallback | None = None,
    ) -> BrowserSession:
        """Acquire a browser lease with automatic Idempotency-Key retries and 202 polling."""
        idem_key = f"sdk-{uuid.uuid4()}"
        payload = {
            "profile_id": profile_id,
            "reuse": reuse,
            "wait_timeout_seconds": wait_timeout,
            "constraints": {"node_tags": node_tags or [], "browser": "chrome"},
        }
        resp: httpx.Response | None = None
        last_exc: Exception | None = None
        for attempt in range(self._config.max_acquire_retries):
            try:
                resp = self._http.post(
                    "/api/v1/leases/acquire",
                    headers={"Idempotency-Key": idem_key},
                    json=payload,
                )
                if resp.status_code in {502, 503, 504} and attempt + 1 < self._config.max_acquire_retries:
                    time.sleep(0.2 * (2**attempt))
                    continue
                break
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt + 1 >= self._config.max_acquire_retries:
                    raise ResourceExhaustedError(
                        ErrorCode.NODE_OFFLINE, f"Acquire network failure: {type(exc).__name__}"
                    ) from exc
                time.sleep(0.2 * (2**attempt))

        if resp is None:
            raise ResourceExhaustedError(ErrorCode.INTERNAL, f"Acquire failed: {last_exc}")

        if resp.status_code in (200, 201):
            return BrowserSession(client=self._http, lease_data=resp.json(), on_revoked=on_revoked)

        if resp.status_code == 202:
            acq_id = str(resp.json()["acquisition_request_id"])
            deadline = time.monotonic() + float(max(wait_timeout, 1))
            while True:
                if time.monotonic() >= deadline:
                    with contextlib.suppress(Exception):
                        self._http.delete(f"/api/v1/acquisition-requests/{acq_id}")
                    raise ResourceExhaustedError(
                        ErrorCode.RESOURCE_EXHAUSTED,
                        f"Timed out waiting {wait_timeout}s for acquisition {acq_id}",
                        status_code=503,
                        retryable=True,
                    )
                time.sleep(self._config.poll_interval_seconds)
                r_poll = self._http.get(f"/api/v1/acquisition-requests/{acq_id}")
                _raise_for_status(r_poll)
                st_obj = r_poll.json()
                st_val = st_obj.get("state")
                if st_val == "FULFILLED" and st_obj.get("lease"):
                    return BrowserSession(
                        client=self._http,
                        lease_data=st_obj["lease"],
                        on_revoked=on_revoked,
                    )
                if st_val in {"FAILED", "EXPIRED", "CANCELLED"}:
                    raise exception_from_response(
                        503,
                        {
                            "error": {
                                "code": st_obj.get("error_code") or ErrorCode.RESOURCE_EXHAUSTED.value,
                                "message": f"Queued acquire ended in state {st_val}",
                                "details": st_obj.get("error_details") or {},
                                "retryable": st_val != "CANCELLED",
                            }
                        },
                    )

        _raise_for_status(resp)
        raise AssertionError("Unreachable")
