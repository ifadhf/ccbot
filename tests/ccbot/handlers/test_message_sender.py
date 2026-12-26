"""Tests for message_sender — retrying sends and edits over a flaky connection."""

import asyncio
import io
import logging
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut

import ccbot.handlers.message_sender as sender


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sender, "NETWORK_RETRY_DELAYS", (0.0, 0.0))


def not_sent() -> TimedOut:
    """A failure as python-telegram-bot raises it when no connection was made."""
    error = TimedOut()
    error.__cause__ = httpx.ConnectTimeout("")
    return error


def _bot(*outcomes: object) -> AsyncMock:
    bot = AsyncMock()
    bot.send_message.side_effect = list(outcomes)
    return bot


def _formatted(call) -> bool:
    return call.kwargs.get("parse_mode") == sender.PARSE_MODE


async def test_timeout_is_retried_with_the_formatted_text() -> None:
    sent = MagicMock()
    bot = _bot(TimedOut(), NetworkError("httpx.ConnectError: "), sent)
    assert (
        await sender.send_with_fallback(bot, -100, "**hi**", message_thread_id=7)
        is sent
    )
    calls = bot.send_message.await_args_list
    assert len(calls) == 3
    assert all(_formatted(c) for c in calls)
    assert all(c.kwargs["message_thread_id"] == 7 for c in calls)


async def test_network_failure_gives_up_without_plain_text_resend() -> None:
    bot = _bot(TimedOut(), TimedOut(), TimedOut())
    assert await sender.send_with_fallback(bot, -100, "hi") is None
    calls = bot.send_message.await_args_list
    # Telegram may already have it, so it is sent again only once
    assert len(calls) == sender.MAX_RESENDS + 1
    assert all(_formatted(c) for c in calls)


async def test_rejected_markdown_falls_back_to_plain_text() -> None:
    sent = MagicMock()
    bot = _bot(BadRequest("Can't parse entities"), sent)
    assert await sender.send_with_fallback(bot, -100, "hi") is sent
    first, second = bot.send_message.await_args_list
    assert _formatted(first)
    assert not _formatted(second)


async def test_plain_text_fallback_is_retried_too() -> None:
    sent = MagicMock()
    bot = _bot(BadRequest("Can't parse entities"), TimedOut(), sent)
    assert await sender.send_with_fallback(bot, -100, "hi") is sent
    assert bot.send_message.await_count == 3


async def test_caller_can_ask_for_a_longer_retry() -> None:
    sent = MagicMock()
    bot = _bot(*[not_sent()] * 5, sent)
    assert (
        await sender.send_with_fallback(bot, -100, "hi", retry_delays=(0.0,) * 5)
        is sent
    )
    assert bot.send_message.await_count == 6
    assert "retry_delays" not in bot.send_message.await_args.kwargs


async def test_flood_control_is_left_to_the_caller() -> None:
    bot = _bot(RetryAfter(3))
    with pytest.raises(RetryAfter):
        await sender.send_with_fallback(bot, -100, "hi")
    assert bot.send_message.await_count == 1


async def test_safe_send_uses_the_same_retry() -> None:
    bot = _bot(TimedOut(), MagicMock())
    await sender.safe_send(bot, -100, "hi", message_thread_id=7)
    calls = bot.send_message.await_args_list
    assert len(calls) == 2
    assert all(c.kwargs["message_thread_id"] == 7 for c in calls)


def test_bad_request_is_not_transient() -> None:
    assert sender.is_transient_network_error(TimedOut())
    assert sender.is_transient_network_error(NetworkError("httpx.ReadError: "))
    assert not sender.is_transient_network_error(BadRequest("Topic_id_invalid"))
    assert not sender.is_transient_network_error(RetryAfter(1))
    assert not sender.is_transient_network_error(ValueError())


NOT_MODIFIED = BadRequest(
    "Message is not modified: specified new message content and reply markup "
    "are exactly the same as a current content and reply markup of the message"
)
REJECTED = BadRequest("Can't parse entities: can't find end of bold entity")


async def test_plain_text_fallback_is_logged_without_the_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot = _bot(REJECTED, MagicMock())
    with caplog.at_level(logging.WARNING, logger=sender.__name__):
        await sender.send_with_fallback(bot, -100, "secret")
    assert "Can't parse entities" in caplog.text
    assert "6 chars" in caplog.text
    assert "secret" not in caplog.text


async def test_failed_conversion_falls_back_without_logging_the_content(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        sender, "convert_markdown", MagicMock(side_effect=ValueError("secret"))
    )
    bot = _bot(MagicMock())
    with caplog.at_level(logging.WARNING, logger=sender.__name__):
        await sender.send_with_fallback(bot, -100, "secret")
    assert not _formatted(bot.send_message.await_args)
    assert "ValueError" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize(
    ("outcomes", "formatted"),
    [
        pytest.param([TimedOut(), True], [True, True], id="timeout-then-success"),
        pytest.param(
            [TimedOut(), NOT_MODIFIED], [True, True], id="timeout-then-not-modified"
        ),
        pytest.param([NOT_MODIFIED], [True], id="not-modified"),
        pytest.param([REJECTED, True], [True, False], id="rejected"),
        pytest.param(
            [REJECTED, TimedOut(), NOT_MODIFIED],
            [True, False, False],
            id="rejected-then-plain-text-timeout",
        ),
    ],
)
async def test_safe_edit_succeeds(
    outcomes: list[object], formatted: list[bool], caplog: pytest.LogCaptureFixture
) -> None:
    query = AsyncMock()
    query.edit_message_text.side_effect = outcomes
    with caplog.at_level(logging.ERROR, logger=sender.__name__):
        await sender.safe_edit(query, "**hi**", reply_markup="keyboard")
    calls = query.edit_message_text.await_args_list
    assert [_formatted(c) for c in calls] == formatted
    assert all(c.kwargs["reply_markup"] == "keyboard" for c in calls)
    assert not caplog.records


@pytest.mark.parametrize(
    ("error", "attempts"),
    [(TimedOut(), 3), (BadRequest("Message to edit not found"), 1)],
)
async def test_safe_edit_logs_a_failure_plain_text_cannot_fix(
    error: Exception, attempts: int, caplog: pytest.LogCaptureFixture
) -> None:
    query = AsyncMock()
    query.edit_message_text.side_effect = error
    with caplog.at_level(logging.ERROR, logger=sender.__name__):
        await sender.safe_edit(query, "**hi**")
    calls = query.edit_message_text.await_args_list
    assert len(calls) == attempts
    assert all(_formatted(c) for c in calls)
    assert "Failed to edit message" in caplog.text


async def test_safe_edit_leaves_flood_control_to_the_caller() -> None:
    query = AsyncMock()
    query.edit_message_text.side_effect = [TimedOut(), RetryAfter(3)]
    with pytest.raises(RetryAfter):
        await sender.safe_edit(query, "hi")
    assert query.edit_message_text.await_count == 2


async def test_safe_reply_retries_a_timeout_with_the_formatted_text() -> None:
    sent = MagicMock()
    message = AsyncMock()
    message.reply_text.side_effect = [TimedOut(), sent]
    assert await sender.safe_reply(message, "**hi**", do_quote=True) is sent
    calls = message.reply_text.await_args_list
    assert [_formatted(c) for c in calls] == [True, True]
    assert all(c.kwargs["do_quote"] for c in calls)


async def test_safe_reply_uses_plain_text_when_rejected() -> None:
    sent = MagicMock()
    message = AsyncMock()
    message.reply_text.side_effect = [REJECTED, sent]
    assert await sender.safe_reply(message, "hi") is sent
    calls = message.reply_text.await_args_list
    assert [_formatted(c) for c in calls] == [True, False]


async def test_safe_reply_raises_after_the_retries() -> None:
    message = AsyncMock()
    message.reply_text.side_effect = TimedOut()
    with pytest.raises(TimedOut):
        await sender.safe_reply(message, "hi")
    calls = message.reply_text.await_args_list
    assert len(calls) == sender.MAX_RESENDS + 1
    assert all(_formatted(c) for c in calls)


async def test_requests_that_never_left_are_retried_without_limit() -> None:
    sent = MagicMock()
    bot = _bot(*[not_sent()] * 20, sent)
    result = await sender.send_with_fallback(
        bot, -100, "hi", retry_delays=(0.0, 0.0), max_unconfirmed=0, keep_trying=True
    )
    assert result is sent


async def test_unconfirmed_sends_stay_limited_between_connect_failures() -> None:
    bot = _bot(*[not_sent()] * 5, TimedOut(), not_sent(), TimedOut(), TimedOut())
    result = await sender.send_with_fallback(
        bot, -100, "hi", retry_delays=(0.0, 0.0), max_unconfirmed=2, keep_trying=True
    )
    assert result is None
    assert bot.send_message.await_count == 9


async def test_server_errors_do_not_retry_forever() -> None:
    bot = _bot(*[NetworkError("Bad Gateway")] * 10)
    result = await sender.send_with_fallback(
        bot, -100, "hi", retry_delays=(0.0, 0.0), keep_trying=True
    )
    assert result is None
    assert bot.send_message.await_count == 3


async def test_retries_are_logged_sparsely(caplog: pytest.LogCaptureFixture) -> None:
    bot = _bot(*[not_sent()] * 25, MagicMock())
    with caplog.at_level(logging.WARNING, logger=sender.__name__):
        await sender.send_with_fallback(
            bot, -100, "hi", retry_delays=(0.0,), keep_trying=True
        )
    # 1, 2, 3, 10 and 20
    assert len(caplog.records) == 5


async def test_each_photo_attempt_uploads_the_whole_image() -> None:
    bot = AsyncMock()
    uploads: list[bytes] = []

    async def upload(photo: io.BytesIO, **_: object) -> None:
        uploads.append(photo.read())
        if len(uploads) == 1:
            raise TimedOut()

    bot.send_photo.side_effect = upload
    assert await sender.send_photo(bot, -100, [("image/png", b"data")])
    assert uploads == [b"data", b"data"]


async def test_background_call_never_raises(caplog: pytest.LogCaptureFixture) -> None:
    query = AsyncMock()
    query.answer.side_effect = BadRequest("Query is too old")
    with caplog.at_level(logging.WARNING, logger=sender.__name__):
        sender.run_in_background(query.answer("Done"), "Button answer")
        await sender.wait_background(1)
    assert "Button answer failed: Query is too old" in caplog.text


async def test_waiting_for_background_calls_is_limited() -> None:
    task = sender.run_in_background(asyncio.Event().wait(), "Hanging call")
    await sender.wait_background(0.01)
    assert task.cancelled()
