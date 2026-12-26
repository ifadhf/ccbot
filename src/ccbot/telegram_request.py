"""HTTP transport settings for a Telegram connection that is often slow.

A read timeout is ambiguous: Telegram may already have applied the request, so
giving up early creates duplicates. A failed connect is not, so it can fail
sooner. This module holds the timeouts, tells the two cases apart, and logs
slow and failed calls without ever writing the URL (it contains the bot token).

Key components:
  - build_requests: the two request objects create_bot() hands to PTB
  - TimedRequest: HTTPXRequest that reports slow and failed calls
  - SlowCallLog: at most one warning per LOG_INTERVAL, with a summary
  - failure_kind: did a failed call reach Telegram?
"""

import asyncio
import logging
import time
from typing import Any, Literal

import httpx
from telegram.error import NetworkError, TelegramError, TimedOut
from telegram.request import BaseRequest, HTTPXRequest

logger = logging.getLogger(__name__)

# Seconds. Used by every call that does not pass its own value.
CONNECT_TIMEOUT = 10.0
READ_TIMEOUT = 30.0
WRITE_TIMEOUT = 20.0
MEDIA_WRITE_TIMEOUT = 60.0
POOL_TIMEOUT = 10.0

# Claude output is not safe to repeat, so wait longer before calling it lost:
# TCP can still finish the original request instead of the bot sending a copy.
OUTPUT_READ_TIMEOUT = 60.0

# PTB adds the 10s long poll to this. Too low a value fails every poll on a
# slow connection, and then the user's messages never arrive.
GET_UPDATES_READ_TIMEOUT = 20.0

# A call this slow is worth a log line
SLOW_CALL_SECONDS = 3.0
# Minimum time between those log lines
LOG_INTERVAL = 60.0

FailureKind = Literal["not_sent", "server_error", "unconfirmed"]


def failure_kind(exc: BaseException) -> FailureKind:
    """Tell what a transient network error says about the request.

    not_sent: no connection was made, so repeating the call is always safe.
    server_error: Telegram answered with HTTP 5xx, so it refused the call.
    unconfirmed: the request may have been applied and only the answer is lost.
    """
    cause = exc.__cause__
    if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return "not_sent"
    if (
        isinstance(exc, NetworkError)
        and not isinstance(exc, TimedOut)
        and (cause is None or isinstance(cause, TelegramError))
        # 504: a gateway gave up waiting for the server that has the request
        and "gateway time" not in str(exc).lower()
    ):
        return "server_error"
    return "unconfirmed"


class SlowCallLog:
    """Logs slow and failed calls, one line per LOG_INTERVAL.

    Calls in between are counted and summed up in the next line.
    """

    def __init__(self) -> None:
        self._logged_at: float | None = None
        self._count = 0
        self._failed = 0
        self._worst = 0.0

    def record(self, endpoint: str, seconds: float, error: str | None) -> None:
        """Report one finished call; error is None when it succeeded."""
        # getUpdates is a long poll, so its duration says nothing
        slow = seconds >= SLOW_CALL_SECONDS and endpoint != "getUpdates"
        now = time.monotonic()
        due = self._logged_at is None or now - self._logged_at >= LOG_INTERVAL
        if not slow and error is None:
            if due and self._count:
                logger.warning("Telegram connection: %s", self._summary())
                self._logged_at = now
            return
        if not due:
            self._count += 1
            self._failed += error is not None
            self._worst = max(self._worst, seconds)
            return
        logger.warning(
            "Telegram call %s %s after %.1fs%s",
            endpoint,
            f"failed ({error})" if error else "answered",
            seconds,
            f"; since the last report: {self._summary()}" if self._count else "",
        )
        self._logged_at = now

    def _summary(self) -> str:
        text = (
            f"{self._count} slow or failed calls, "
            f"{self._failed} failed, longest {self._worst:.1f}s"
        )
        self._count = self._failed = 0
        self._worst = 0.0
        return text


class TimedRequest(HTTPXRequest):
    """HTTPXRequest that reports how long calls take and why they fail."""

    def __init__(self, log: SlowCallLog, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._log = log

    async def do_request(
        self,
        url: str,
        method: str,
        request_data: Any = None,
        read_timeout: Any = BaseRequest.DEFAULT_NONE,
        write_timeout: Any = BaseRequest.DEFAULT_NONE,
        connect_timeout: Any = BaseRequest.DEFAULT_NONE,
        pool_timeout: Any = BaseRequest.DEFAULT_NONE,
    ) -> tuple[int, bytes]:
        # Bot API methods are POST; GET is only used to download files, whose
        # path does not belong in the log.
        endpoint = "download" if method == "GET" else url.rsplit("/", 1)[-1]
        started = time.monotonic()
        error: str | None = None
        try:
            code, payload = await super().do_request(
                url,
                method,
                request_data,
                read_timeout,
                write_timeout,
                connect_timeout,
                pool_timeout,
            )
            if code >= 500:
                error = f"HTTP {code}"
            return code, payload
        except asyncio.CancelledError:
            raise
        except Exception as e:
            error = type(e.__cause__ or e).__name__
            raise
        finally:
            self._log.record(endpoint, time.monotonic() - started, error)


def build_requests() -> tuple[TimedRequest, TimedRequest]:
    """Return the requests for bot calls and for getUpdates."""
    log = SlowCallLog()
    calls = TimedRequest(
        log,
        connect_timeout=CONNECT_TIMEOUT,
        read_timeout=READ_TIMEOUT,
        write_timeout=WRITE_TIMEOUT,
        media_write_timeout=MEDIA_WRITE_TIMEOUT,
        pool_timeout=POOL_TIMEOUT,
    )
    updates = TimedRequest(
        log,
        connection_pool_size=1,
        connect_timeout=CONNECT_TIMEOUT,
        read_timeout=GET_UPDATES_READ_TIMEOUT,
        write_timeout=WRITE_TIMEOUT,
        pool_timeout=POOL_TIMEOUT,
    )
    return calls, updates
