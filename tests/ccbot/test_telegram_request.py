"""Tests for telegram_request — timeouts, failure kinds, and the slow-call log."""

import logging

import httpx
import pytest
from telegram.error import NetworkError, TelegramError, TimedOut
from telegram.request import HTTPXRequest

import ccbot.bot as bot_module
import ccbot.telegram_request as tr


def _error(error: TelegramError, cause: BaseException | None) -> TelegramError:
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (_error(TimedOut(), httpx.ConnectTimeout("")), "not_sent"),
        (_error(TimedOut(), httpx.PoolTimeout("")), "not_sent"),
        (_error(NetworkError("x"), httpx.ConnectError("")), "not_sent"),
        (_error(TimedOut(), httpx.ReadTimeout("")), "unconfirmed"),
        (_error(TimedOut(), httpx.WriteTimeout("")), "unconfirmed"),
        (_error(NetworkError("x"), httpx.ReadError("")), "unconfirmed"),
        (_error(NetworkError("x"), httpx.RemoteProtocolError("")), "unconfirmed"),
        (_error(NetworkError("x"), ValueError()), "unconfirmed"),
        (TimedOut(), "unconfirmed"),
        (NetworkError("Bad Gateway"), "server_error"),
        (_error(NetworkError("Bad Gateway (502)"), TelegramError("")), "server_error"),
        # The gateway gave up, but the request may still be processed
        (NetworkError("Gateway Timeout"), "unconfirmed"),
    ],
)
def test_failure_kind(error: TelegramError, kind: str) -> None:
    assert tr.failure_kind(error) == kind


async def test_built_bot_uses_the_long_timeouts() -> None:
    bot = bot_module.create_bot().bot
    updates, calls = bot._request
    assert isinstance(updates, tr.TimedRequest) and isinstance(calls, tr.TimedRequest)
    timeout = calls._client.timeout
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (
        10,
        30,
        20,
        10,
    )
    assert calls._media_write_timeout == 60
    timeout = updates._client.timeout
    assert (timeout.connect, timeout.read, timeout.pool) == (10, 20, 10)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(tr.time, "monotonic", lambda: now[0])
    return now


def test_many_slow_calls_give_one_line_and_a_summary(
    clock: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    log = tr.SlowCallLog()
    with caplog.at_level(logging.DEBUG, logger=tr.__name__):
        for n in range(100):
            log.record("sendMessage", 4.0 + n, None if n % 2 else "ReadTimeout")
        assert len(caplog.records) == 1
        assert "sendMessage failed (ReadTimeout) after 4.0s" in caplog.text
        caplog.clear()
        clock[0] += tr.LOG_INTERVAL
        # A fast call is enough to report what was left out
        log.record("getUpdates", 10.0, None)
    assert "99 slow or failed calls, 49 failed, longest 103.0s" in caplog.text


def test_long_polls_and_fast_calls_are_not_logged(
    clock: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    log = tr.SlowCallLog()
    log.record("getUpdates", 25.0, None)
    log.record("sendMessage", 0.2, None)
    assert not caplog.records
    log.record("getUpdates", 10.0, "ConnectTimeout")
    assert "getUpdates failed (ConnectTimeout)" in caplog.text


@pytest.mark.parametrize(
    ("method", "path", "name"),
    [
        ("POST", "/bot123:SECRET/sendMessage", "sendMessage"),
        ("GET", "/file/bot123:SECRET/photos/private-name.jpg", "download"),
    ],
)
async def test_log_names_the_error_but_no_token_or_path(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    method: str,
    path: str,
    name: str,
) -> None:
    async def fail(*_: object) -> tuple[int, bytes]:
        raise _error(TimedOut(), httpx.ReadTimeout("https://x/bot123:SECRET"))

    monkeypatch.setattr(HTTPXRequest, "do_request", fail)
    request, _updates = tr.build_requests()
    with pytest.raises(TimedOut):
        await request.do_request(f"https://api.example{path}", method)
    assert f"{name} failed (ReadTimeout)" in caplog.text
    assert "SECRET" not in caplog.text and "private-name" not in caplog.text
