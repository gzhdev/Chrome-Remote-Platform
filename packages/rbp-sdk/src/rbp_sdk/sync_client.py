"""Synchronous RBP client and lease-backed browser session with background renew & atexit release."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import socket
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Callable
from concurrent.futures import CancelledError as FuturesCancelledError
from concurrent.futures import Future, InvalidStateError, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import UTC, datetime
from typing import Any

import httpx
from rbp_protocol import ErrorCode

from rbp_sdk.exceptions import (
    CaptureTimeoutError,
    LeaseExpiredError,
    RbpError,
    ResourceExhaustedError,
    exception_from_response,
)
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


def _clone_sync_http_transport_to_async(
    transport: httpx.BaseTransport | None,
) -> httpx.AsyncHTTPTransport | None:
    """Clone a plain httpx.HTTPTransport into an ephemeral per-poll AsyncHTTPTransport.

    Running each poll on its own async connection prevents cancelling a slow poll from tearing
    down a shared HTTP/2 connection carrying other streams, and ensures connection setup
    (DNS + TCP/TLS handshake) participates in asyncio cancellation on timeout/close.
    Returns None for subclassed or custom transports (e.g. MockTransport or custom BaseTransport).
    """
    if transport is None:
        return None
    if type(transport) is not httpx.HTTPTransport:
        return None
    if "handle_request" in transport.__dict__:
        return None
    pool = getattr(transport, "_pool", None)
    if pool is None:
        return None

    import httpcore

    ssl_context = getattr(pool, "_ssl_context", None)
    http1 = bool(getattr(pool, "_http1", True))
    http2 = bool(getattr(pool, "_http2", False))
    retries = int(getattr(pool, "_retries", 0))
    local_address = getattr(pool, "_local_address", None)
    uds = getattr(pool, "_uds", None)
    socket_options = getattr(pool, "_socket_options", None)

    async_pool: Any
    if type(pool) is httpcore.ConnectionPool:
        async_pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=1,
            max_keepalive_connections=0,
            http1=http1,
            http2=http2,
            retries=retries,
            local_address=local_address,
            uds=uds,
            socket_options=socket_options,
        )
    elif type(pool) is httpcore.HTTPProxy:
        async_pool = httpcore.AsyncHTTPProxy(
            proxy_url=pool._proxy_url,
            proxy_headers=pool._proxy_headers,
            ssl_context=ssl_context,
            proxy_ssl_context=pool._proxy_ssl_context,
            max_connections=1,
            max_keepalive_connections=0,
            http1=http1,
            http2=http2,
            socket_options=socket_options,
        )
    elif type(pool) is httpcore.SOCKSProxy:
        async_pool = httpcore.AsyncSOCKSProxy(
            proxy_url=pool._proxy_url,
            proxy_auth=pool._proxy_auth,
            ssl_context=ssl_context,
            max_connections=1,
            max_keepalive_connections=0,
            http1=http1,
            http2=http2,
        )
    else:
        return None

    async_tr = httpx.AsyncHTTPTransport.__new__(httpx.AsyncHTTPTransport)
    async_tr._pool = async_pool
    return async_tr


def _abort_tagged_pool_request(transport: httpx.BaseTransport | None, poll_tag: str) -> bool:
    """Close only an unshared HTTP/1.1 httpcore connection matching ``poll_tag``.

    Never tears down a multiplexed HTTP/2 connection or any connection shared by another
    in-flight request on the pool. Returns True when a dedicated matching connection was closed.
    Non-cancellable custom ``httpx.BaseTransport`` implementations without an ``httpcore`` pool
    cannot be forcibly interrupted mid-call and continue occupying their bounded poll worker slot
    until ``handle_request()`` returns.
    """
    if transport is None:
        return False
    pool = getattr(transport, "_pool", None)
    if pool is None:
        return False
    pool_lock = getattr(pool, "_optional_thread_lock", None)
    pool_requests = getattr(pool, "_requests", None)
    if pool_lock is None or pool_requests is None:
        return False
    conns_to_close: list[Any] = []
    with pool_lock:
        all_requests = list(pool_requests)
        conn_ref_counts: dict[int, int] = {}
        for pr in all_requests:
            conn_ref = getattr(pr, "connection", None)
            if conn_ref is not None:
                conn_ref_counts[id(conn_ref)] = conn_ref_counts.get(id(conn_ref), 0) + 1
        for pr in all_requests:
            req = getattr(pr, "request", None)
            exts = getattr(req, "extensions", None)
            if isinstance(exts, dict) and exts.get("rbp_poll_tag") == poll_tag:
                conn = getattr(pr, "connection", None)
                if conn is None:
                    continue
                inner = getattr(conn, "_connection", None)
                if (
                    conn_ref_counts.get(id(conn), 0) > 1
                    or type(inner).__name__ == "HTTP2Connection"
                ):
                    continue
                conns_to_close.append(conn)
    for conn in conns_to_close:
        with contextlib.suppress(Exception):
            conn.close()
    return bool(conns_to_close)


class _BoundedDaemonExecutor(ThreadPoolExecutor):
    """Bounded daemon-thread executor decoupled from concurrent.futures._python_exit.

    Subclasses ThreadPoolExecutor so asyncio.BaseEventLoop.set_default_executor() accepts it,
    while managing plain daemon threads directly so stuck OS DNS calls never block Python exit.
    """

    def __init__(
        self,
        max_workers: int = 2,
        *,
        thread_name_prefix: str = "rbp-cap-dns",
        enable_dns_dedup: bool = False,
    ) -> None:
        self._max_workers = max(1, max_workers)
        self._max_pending = self._max_workers
        self._prefix = thread_name_prefix
        self._enable_dns_dedup = enable_dns_dedup
        self._cond = threading.Condition(threading.Lock())
        self._running_count = 0
        self._shutdown_flag = False
        self._daemon_threads: list[threading.Thread] = []
        self._pending: deque[tuple[Future[Any], Callable[[], Any]]] = deque()
        self._inflight_dns: dict[tuple[Any, ...], Future[Any]] = {}
        self._proxy_waiters: set[Future[Any]] = set()

    def mark_inflight_dns_stale(self) -> None:
        """Prevent new polls from coalescing onto DNS lookups that outlived a timed-out poll."""
        with self._cond:
            self._inflight_dns.clear()

    @property
    def active_count(self) -> int:
        with self._cond:
            return self._running_count + len(self._pending)

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._shutdown_flag:
                    self._cond.wait()
                if not self._pending and self._shutdown_flag:
                    return
                fut, work = self._pending.popleft()
                if fut.cancelled():
                    continue
                self._running_count += 1
            try:
                if fut.set_running_or_notify_cancel():
                    try:
                        res = work()
                    except BaseException as exc:
                        fut.set_exception(exc)
                    else:
                        fut.set_result(res)
            finally:
                with self._cond:
                    self._running_count -= 1

    def _ensure_worker_locked(self) -> None:
        alive = [th for th in self._daemon_threads if th.is_alive()]
        self._daemon_threads = alive
        needed = min(self._max_workers, self._running_count + len(self._pending))
        while len(self._daemon_threads) < needed:
            idx = len(self._daemon_threads) + 1
            th = threading.Thread(
                target=self._worker_loop,
                name=f"{self._prefix}-{idx}",
                daemon=True,
            )
            th.start()
            self._daemon_threads.append(th)

    def submit(
        self,
        fn: Callable[..., Any],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Future[Any]:
        call_args = args
        dns_key: tuple[Any, ...] | None = None
        if self._enable_dns_dedup and fn is socket.getaddrinfo and len(args) >= 2 and not kwargs:
            host_arg = args[0]
            if isinstance(host_arg, (bytes, bytearray)):
                with contextlib.suppress(UnicodeDecodeError):
                    host_arg = bytes(host_arg).decode("ascii")
                    call_args = (host_arg, *args[1:])
            dns_key = (
                host_arg,
                args[1],
                args[2] if len(args) > 2 else 0,
                args[3] if len(args) > 3 else 0,
                args[4] if len(args) > 4 else 0,
                args[5] if len(args) > 5 else 0,
            )

        proxy_link: tuple[Future[Any], Future[Any]] | None = None
        dns_clear_link: tuple[Future[Any], tuple[Any, ...]] | None = None
        result_fut: Future[Any]

        with self._cond:
            if self._shutdown_flag:
                closed_fut: Future[Any] = Future()
                closed_fut.set_exception(TimeoutError(f"{self._prefix} pool closed"))
                return closed_fut

            if dns_key is not None:
                existing_fut = self._inflight_dns.get(dns_key)
                if existing_fut is not None and not existing_fut.done():
                    proxy_fut: Future[Any] = Future()
                    self._proxy_waiters.add(proxy_fut)
                    proxy_link = (existing_fut, proxy_fut)
                    result_fut = proxy_fut
                else:
                    proxy_link = None

            if proxy_link is None:
                if self._pending:
                    self._pending = deque((f, w) for f, w in self._pending if not f.cancelled())
                if (
                    self._running_count >= self._max_workers
                    and len(self._pending) >= self._max_pending
                ):
                    sat_fut: Future[Any] = Future()
                    sat_fut.set_exception(TimeoutError(f"{self._prefix} pool saturated"))
                    return sat_fut

                fut_out: Future[Any] = Future()
                if dns_key is not None:
                    self._inflight_dns[dns_key] = fut_out
                    dns_clear_link = (fut_out, dns_key)

                self._pending.append((fut_out, lambda: fn(*call_args, **kwargs)))
                self._ensure_worker_locked()
                self._cond.notify()
                result_fut = fut_out

        # Register completion callbacks strictly AFTER releasing self._cond to prevent
        # synchronous self-deadlock when a future completes concurrently on another thread.
        if proxy_link is not None:
            src_fut, dst_fut = proxy_link

            def _cleanup_proxy(pf: Future[Any]) -> None:
                with self._cond:
                    self._proxy_waiters.discard(pf)

            def _relay_result(sf: Future[Any], dst: Future[Any] = dst_fut) -> None:
                if dst.done():
                    return
                if sf.cancelled():
                    dst.cancel()
                    return
                exc = sf.exception()
                with contextlib.suppress(InvalidStateError):
                    if exc is not None:
                        dst.set_exception(exc)
                    else:
                        dst.set_result(sf.result())

            dst_fut.add_done_callback(_cleanup_proxy)
            src_fut.add_done_callback(_relay_result)
        elif dns_clear_link is not None:
            tracked_fut, tracked_key = dns_clear_link

            def _clear_dns_entry(
                done_f: Future[Any],
                key: tuple[Any, ...] = tracked_key,
            ) -> None:
                with self._cond:
                    if self._inflight_dns.get(key) is done_f:
                        self._inflight_dns.pop(key, None)

            tracked_fut.add_done_callback(_clear_dns_entry)

        return result_fut

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        # Lifecycle is owned by _SyncPollRunner.close(), not individual per-poll event loops.
        return None

    def force_shutdown(
        self,
        *,
        wait: bool = False,
        wait_if_idle: bool = False,
        cancel_futures: bool = True,
    ) -> None:
        unstarted: list[Future[Any]] = []
        proxies: list[Future[Any]] = []
        with self._cond:
            self._shutdown_flag = True
            if cancel_futures:
                while self._pending:
                    fut, _ = self._pending.popleft()
                    unstarted.append(fut)
                proxies = list(self._proxy_waiters)
                self._proxy_waiters.clear()
            should_wait = wait or (
                wait_if_idle and self._running_count == 0 and not self._pending
            )
            threads = [th for th in self._daemon_threads if th.is_alive()]
            self._cond.notify_all()
        for fut in unstarted:
            fut.cancel()
        for pfut in proxies:
            pfut.cancel()
        if should_wait:
            for th in threads:
                th.join(timeout=1.0)


class _SyncPollRunner:
    """Cancellable, bounded screenshot poll runner owned by RbpClient (aborts I/O on timeout/close)."""

    def __init__(
        self,
        *,
        config: SdkConfig,
        headers: dict[str, str],
        custom_transport: httpx.BaseTransport | None,
        shared_client: httpx.Client,
        max_inflight: int = 2,
    ) -> None:
        self._config = config
        self._headers = dict(headers)
        self._custom_transport = custom_transport
        self._shared_client = shared_client
        self._max_inflight = max_inflight
        self._sem = threading.BoundedSemaphore(max_inflight)
        self._lock = threading.Lock()
        self._closed = False
        self._active_tasks: set[tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]]] = set()
        self._active_waiters: set[
            tuple[threading.Event, threading.Event, Callable[[], Any]]
        ] = set()
        self._executor: _BoundedDaemonExecutor | None = None
        self._dns_executor: _BoundedDaemonExecutor | None = None
        self._custom_executor: _BoundedDaemonExecutor | None = None

    def _get_executor(self) -> _BoundedDaemonExecutor:
        with self._lock:
            if self._closed:
                raise CaptureTimeoutError(
                    ErrorCode.CAPTURE_TIMEOUT,
                    "Screenshot polling cancelled because client closed",
                )
            if self._executor is None:
                self._executor = _BoundedDaemonExecutor(
                    max_workers=self._max_inflight,
                    thread_name_prefix="rbp-cap-poll",
                )
            return self._executor

    def _get_dns_executor(self) -> _BoundedDaemonExecutor:
        with self._lock:
            if self._closed:
                raise CaptureTimeoutError(
                    ErrorCode.CAPTURE_TIMEOUT,
                    "Screenshot polling cancelled because client closed",
                )
            if self._dns_executor is None:
                self._dns_executor = _BoundedDaemonExecutor(
                    max_workers=self._max_inflight,
                    thread_name_prefix="rbp-cap-dns",
                    enable_dns_dedup=True,
                )
            return self._dns_executor

    def _get_custom_executor(self) -> _BoundedDaemonExecutor:
        with self._lock:
            if self._closed:
                raise CaptureTimeoutError(
                    ErrorCode.CAPTURE_TIMEOUT,
                    "Screenshot polling cancelled because client closed",
                )
            if self._custom_executor is None:
                self._custom_executor = _BoundedDaemonExecutor(
                    max_workers=self._max_inflight,
                    thread_name_prefix="rbp-cap-custom",
                )
            return self._custom_executor

    def close(self) -> None:
        with self._lock:
            self._closed = True
            active = list(self._active_tasks)
            waiters = list(self._active_waiters)
            executor = self._executor
            self._executor = None
            dns_executor = self._dns_executor
            self._dns_executor = None
            custom_executor = self._custom_executor
            self._custom_executor = None
        for loop, task in active:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
        for wake_ev, cancel_ev, abort_cb in waiters:
            cancel_ev.set()
            with contextlib.suppress(Exception):
                abort_cb()
            wake_ev.set()
        if executor is not None:
            executor.force_shutdown(wait_if_idle=True, cancel_futures=True)
        if dns_executor is not None:
            # Join idle DNS workers immediately when none are blocked; never block close() on stuck OS DNS.
            dns_executor.force_shutdown(wait_if_idle=True, cancel_futures=True)
        if custom_executor is not None:
            custom_executor.force_shutdown(wait_if_idle=True, cancel_futures=True)

    def _run_loop_without_dns_drain(
        self,
        coro_factory: Callable[[], Any],
    ) -> tuple[int, httpx.Headers, bytes]:
        """Run an async poll on a fresh loop using the bounded DNS pool without blocking on DNS drain."""
        loop = asyncio.new_event_loop()
        loop.set_default_executor(self._get_dns_executor())
        try:
            result: tuple[int, httpx.Headers, bytes] = loop.run_until_complete(coro_factory())
            return result
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                with contextlib.suppress(Exception):
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    def _poll_network_async(
        self,
        *,
        cap_id: str,
        deadline: float,
        poll_timeout_seconds: float,
        async_transport: httpx.AsyncHTTPTransport | None = None,
    ) -> tuple[int, httpx.Headers, bytes]:
        async def _run() -> tuple[int, httpx.Headers, bytes]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CaptureTimeoutError(
                    ErrorCode.CAPTURE_TIMEOUT,
                    f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                )
            loop = asyncio.get_running_loop()
            current_task = asyncio.current_task()
            entry = (loop, current_task) if current_task is not None else None
            with self._lock:
                if self._closed:
                    raise CaptureTimeoutError(
                        ErrorCode.CAPTURE_TIMEOUT,
                        f"Screenshot {cap_id} polling cancelled because client closed",
                    )
                if entry is not None:
                    self._active_tasks.add(entry)
            try:
                if async_transport is not None:
                    base_url = (
                        self._shared_client.base_url
                        if str(self._shared_client.base_url)
                        else self._config.normalized_base_url()
                    )
                    aclient = httpx.AsyncClient(
                        base_url=base_url,
                        params=self._shared_client.params,
                        headers=self._shared_client.headers,
                        cookies=self._shared_client.cookies,
                        follow_redirects=self._shared_client.follow_redirects,
                        max_redirects=self._shared_client.max_redirects,
                        default_encoding=self._shared_client._default_encoding,
                        transport=async_transport,
                        timeout=remaining,
                    )
                else:
                    def _build_client() -> httpx.AsyncClient:
                        return httpx.AsyncClient(
                            base_url=self._config.normalized_base_url(),
                            headers=dict(self._headers),
                            verify=self._config.ssl_verify(),
                            timeout=remaining,
                            trust_env=self._config.trust_env,
                        )

                    try:
                        aclient = await asyncio.wait_for(
                            loop.run_in_executor(None, _build_client),
                            timeout=remaining,
                        )
                    except (TimeoutError, asyncio.CancelledError) as exc:
                        raise CaptureTimeoutError(
                            ErrorCode.CAPTURE_TIMEOUT,
                            f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                        ) from exc

                async with aclient:
                    get_remaining = deadline - time.monotonic()
                    if get_remaining <= 0:
                        raise CaptureTimeoutError(
                            ErrorCode.CAPTURE_TIMEOUT,
                            f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                        )
                    try:
                        resp = await asyncio.wait_for(
                            aclient.get(f"/api/v1/captures/{cap_id}", timeout=get_remaining),
                            timeout=get_remaining,
                        )
                    except (httpx.TimeoutException, TimeoutError, asyncio.CancelledError) as exc:
                        with self._lock:
                            dns_exec = self._dns_executor
                        if dns_exec is not None:
                            dns_exec.mark_inflight_dns_stale()
                        raise CaptureTimeoutError(
                            ErrorCode.CAPTURE_TIMEOUT,
                            f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                        ) from exc
                    except httpx.HTTPError as exc:
                        if self._closed:
                            raise CaptureTimeoutError(
                                ErrorCode.CAPTURE_TIMEOUT,
                                f"Screenshot {cap_id} polling cancelled because client closed",
                            ) from exc
                        raise
                    if time.monotonic() >= deadline:
                        raise CaptureTimeoutError(
                            ErrorCode.CAPTURE_TIMEOUT,
                            f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                        )
                    return resp.status_code, resp.headers, resp.content
            finally:
                if entry is not None:
                    with self._lock:
                        self._active_tasks.discard(entry)

        try:
            asyncio.get_running_loop()
            has_running_loop = True
        except RuntimeError:
            has_running_loop = False

        if not has_running_loop:
            return self._run_loop_without_dns_drain(_run)

        fut = self._get_executor().submit(self._run_loop_without_dns_drain, _run)
        wait_budget = max(0.0, deadline - time.monotonic())
        try:
            res: tuple[int, httpx.Headers, bytes] = fut.result(timeout=wait_budget)
            return res
        except (FuturesTimeoutError, FuturesCancelledError, TimeoutError) as exc:
            fut.cancel()
            raise CaptureTimeoutError(
                ErrorCode.CAPTURE_TIMEOUT,
                f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
            ) from exc

    def _poll_custom_transport(
        self,
        *,
        cap_id: str,
        deadline: float,
        poll_timeout_seconds: float,
    ) -> tuple[int, httpx.Headers, bytes]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CaptureTimeoutError(
                ErrorCode.CAPTURE_TIMEOUT,
                f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
            )
        poll_tag = uuid.uuid4().hex
        active_transport: httpx.BaseTransport | None = self._custom_transport
        with contextlib.suppress(Exception):
            poll_url = httpx.URL(f"{self._config.normalized_base_url()}/api/v1/captures/{cap_id}")
            active_transport = self._shared_client._transport_for_url(poll_url)

        wake_ev = threading.Event()
        cancel_ev = threading.Event()

        def _abort_cb() -> bool:
            return _abort_tagged_pool_request(active_transport, poll_tag)

        waiter = (wake_ev, cancel_ev, _abort_cb)
        with self._lock:
            if self._closed:
                raise CaptureTimeoutError(
                    ErrorCode.CAPTURE_TIMEOUT,
                    f"Screenshot {cap_id} polling cancelled because client closed",
                )
            self._active_waiters.add(waiter)
        try:
            def _trace_cb(_event: str, _info: dict[str, Any]) -> None:
                if cancel_ev.is_set() or time.monotonic() >= deadline:
                    raise CaptureTimeoutError(
                        ErrorCode.CAPTURE_TIMEOUT,
                        f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                    )

            def _exec_custom() -> tuple[int, httpx.Headers, bytes]:
                if cancel_ev.is_set():
                    raise CaptureTimeoutError(
                        ErrorCode.CAPTURE_TIMEOUT,
                        f"Screenshot {cap_id} polling cancelled",
                    )
                inner_rem = deadline - time.monotonic()
                if inner_rem <= 0:
                    raise CaptureTimeoutError(
                        ErrorCode.CAPTURE_TIMEOUT,
                        f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                    )
                try:
                    with self._shared_client.stream(
                        "GET",
                        f"/api/v1/captures/{cap_id}",
                        timeout=inner_rem,
                        extensions={"rbp_poll_tag": poll_tag, "trace": _trace_cb},
                    ) as r_poll:
                        if cancel_ev.is_set() or time.monotonic() >= deadline:
                            raise CaptureTimeoutError(
                                ErrorCode.CAPTURE_TIMEOUT,
                                f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                            )
                        chunks = bytearray()
                        for chunk in r_poll.iter_bytes():
                            chunks.extend(chunk)
                            if cancel_ev.is_set() or time.monotonic() >= deadline:
                                raise CaptureTimeoutError(
                                    ErrorCode.CAPTURE_TIMEOUT,
                                    f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                                )
                        if cancel_ev.is_set() or time.monotonic() >= deadline:
                            raise CaptureTimeoutError(
                                ErrorCode.CAPTURE_TIMEOUT,
                                f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                            )
                        return r_poll.status_code, r_poll.headers, bytes(chunks)
                except httpx.TimeoutException as exc:
                    raise CaptureTimeoutError(
                        ErrorCode.CAPTURE_TIMEOUT,
                        f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                    ) from exc

            fut = self._get_custom_executor().submit(_exec_custom)
            fut.add_done_callback(lambda _f: wake_ev.set())
            wait_budget = max(0.0, deadline - time.monotonic())
            wake_ev.wait(timeout=wait_budget)
            if cancel_ev.is_set() or not fut.done() or time.monotonic() >= deadline:
                cancel_ev.set()
                fut.cancel()
                if _abort_cb():
                    # Allow the interrupted httpcore socket worker to unwind and release its slot.
                    with contextlib.suppress(BaseException):
                        fut.result(timeout=0.05)
                raise CaptureTimeoutError(
                    ErrorCode.CAPTURE_TIMEOUT,
                    f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                )
            try:
                res: tuple[int, httpx.Headers, bytes] = fut.result(timeout=0.0)
                return res
            except (FuturesTimeoutError, FuturesCancelledError, TimeoutError) as exc:
                raise CaptureTimeoutError(
                    ErrorCode.CAPTURE_TIMEOUT,
                    f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                ) from exc
        finally:
            cancel_ev.set()
            with self._lock:
                self._active_waiters.discard(waiter)

    def poll_once(
        self,
        *,
        cap_id: str,
        deadline: float,
        poll_timeout_seconds: float,
    ) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise CaptureTimeoutError(
                    ErrorCode.CAPTURE_TIMEOUT,
                    f"Screenshot {cap_id} polling cancelled because client closed",
                )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CaptureTimeoutError(
                ErrorCode.CAPTURE_TIMEOUT,
                f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
            )
        acquired = self._sem.acquire(timeout=remaining)
        if not acquired:
            raise CaptureTimeoutError(
                ErrorCode.CAPTURE_TIMEOUT,
                f"Screenshot {cap_id} polling timed out waiting for poll slot after {poll_timeout_seconds}s",
            )
        try:
            cloned_async_tr: httpx.AsyncHTTPTransport | None = None
            if (
                self._custom_transport is not None
                and self._shared_client.auth is None
                and not any(self._shared_client.event_hooks.values())
                and not (
                    self._shared_client.follow_redirects
                    and getattr(self._shared_client, "_mounts", None)
                )
            ):
                active_tr: httpx.BaseTransport | None = self._custom_transport
                with contextlib.suppress(Exception):
                    poll_url = self._shared_client.build_request(
                        "GET", f"/api/v1/captures/{cap_id}"
                    ).url
                    active_tr = self._shared_client._transport_for_url(poll_url)
                cloned_async_tr = _clone_sync_http_transport_to_async(active_tr)

            if self._custom_transport is None or cloned_async_tr is not None:
                poll_status, poll_headers, poll_body = self._poll_network_async(
                    cap_id=cap_id,
                    deadline=deadline,
                    poll_timeout_seconds=poll_timeout_seconds,
                    async_transport=cloned_async_tr,
                )
            else:
                poll_status, poll_headers, poll_body = self._poll_custom_transport(
                    cap_id=cap_id,
                    deadline=deadline,
                    poll_timeout_seconds=poll_timeout_seconds,
                )
        finally:
            self._sem.release()
        if poll_status >= 400:
            _raise_for_status(
                httpx.Response(poll_status, headers=poll_headers, content=poll_body)
            )
        parsed: dict[str, Any] = json.loads(poll_body.decode("utf-8"))
        return parsed


class BrowserSession:
    """Synchronous lease session with background daemon renew thread and reliable release."""

    def __init__(
        self,
        *,
        client: httpx.Client,
        lease_data: dict[str, Any],
        on_revoked: SyncRevokedCallback | None = None,
        poll_runner: _SyncPollRunner | None = None,
    ) -> None:
        self._client = client
        self._poll_runner = poll_runner
        self._owns_poll_runner = poll_runner is None
        self._runner_lock = threading.Lock()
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

    def _get_poll_runner(self) -> _SyncPollRunner:
        with self._runner_lock:
            if self._poll_runner is None:
                if self._released:
                    raise CaptureTimeoutError(
                        ErrorCode.CAPTURE_TIMEOUT,
                        "Screenshot polling cancelled because session was released",
                    )
                base_url = str(self._client.base_url) or "http://127.0.0.1"
                headers = dict(self._client.headers)
                client_transport = getattr(self._client, "_transport", None)
                self._poll_runner = _SyncPollRunner(
                    config=SdkConfig(base_url=base_url),
                    headers=headers,
                    custom_transport=client_transport,
                    shared_client=self._client,
                )
            return self._poll_runner

    def _poll_capture_once(
        self,
        *,
        cap_id: str,
        deadline: float,
        poll_timeout_seconds: float,
    ) -> dict[str, Any]:
        return self._get_poll_runner().poll_once(
            cap_id=cap_id,
            deadline=deadline,
            poll_timeout_seconds=poll_timeout_seconds,
        )

    def screenshot(
        self,
        target_id: str,
        *,
        full_page: bool = False,
        max_height_px: int = 16384,
        poll_interval_seconds: float = 0.5,
        poll_timeout_seconds: float = 60.0,
    ) -> ScreenshotResult:
        """Capture a screenshot and poll for completion within ``poll_timeout_seconds``.

        Cancellable transports (default async path and ``httpx.HTTPTransport`` / ``httpcore``-backed
        transports) abort the underlying socket immediately on timeout or close. Non-cancellable
        custom synchronous ``httpx.BaseTransport`` implementations cannot be interrupted mid-call
        and continue occupying a bounded poll worker thread until ``handle_request()`` returns.
        """
        resp = self._client.post(
            f"/api/v1/instances/{self.instance_id}/targets/{target_id}/screenshots",
            json={"format": "png", "full_page": full_page, "max_height_px": max_height_px},
        )
        _raise_for_status(resp)
        cap = resp.json()
        cap_id = str(cap["id"])
        deadline = time.monotonic() + max(0.0, poll_timeout_seconds)
        while cap.get("state") == "PENDING":
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CaptureTimeoutError(
                    ErrorCode.CAPTURE_TIMEOUT,
                    f"Screenshot {cap_id} polling timed out after {poll_timeout_seconds}s",
                )
            time.sleep(min(poll_interval_seconds, remaining))
            cap = self._poll_capture_once(
                cap_id=cap_id,
                deadline=deadline,
                poll_timeout_seconds=poll_timeout_seconds,
            )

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
        if self._owns_poll_runner:
            with self._runner_lock:
                owned_runner = self._poll_runner
                self._poll_runner = None
            if owned_runner is not None:
                owned_runner.close()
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
        self._custom_transport = transport
        self._base_headers = dict(headers)
        self._http = httpx.Client(**client_kwargs)
        self._poll_runner = _SyncPollRunner(
            config=self._config,
            headers=self._base_headers,
            custom_transport=self._custom_transport,
            shared_client=self._http,
        )

    def close(self) -> None:
        self._poll_runner.close()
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
            return BrowserSession(
                client=self._http,
                lease_data=resp.json(),
                on_revoked=on_revoked,
                poll_runner=self._poll_runner,
            )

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
                        poll_runner=self._poll_runner,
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
