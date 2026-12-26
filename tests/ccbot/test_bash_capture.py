"""Tests for the message that shows the output of a ``!`` bash command."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from telegram.error import BadRequest, RetryAfter, TimedOut

import ccbot.bot as bot_module
from ccbot.handlers.message_sender import PARSE_MODE


async def _run(
    monkeypatch: pytest.MonkeyPatch, outputs: list[str], bot: AsyncMock
) -> None:
    """Run a capture that sees outputs in turn, without real pauses."""
    monkeypatch.setattr(bot_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(
        bot_module.session_manager, "resolve_chat_id", lambda user_id, thread_id: -100
    )
    # None ends the capture, as when the window is closed
    panes = AsyncMock(side_effect=[*outputs, None])
    monkeypatch.setattr(bot_module.tmux_manager, "capture_pane", panes)
    monkeypatch.setattr(bot_module, "extract_bash_output", lambda raw, command: raw)
    await bot_module._capture_bash_output(bot, 111, 42, "@1", "ls")


async def _capture(
    monkeypatch: pytest.MonkeyPatch, outputs: list[str], edits: list[object]
) -> list[tuple[str, bool]]:
    """Run a capture; return (text, formatted) edits."""
    bot = AsyncMock()
    bot.send_message.return_value = MagicMock(message_id=7)
    bot.edit_message_text.side_effect = edits
    await _run(monkeypatch, outputs, bot)
    assert bot.send_message.await_count == 1
    return [
        (c.kwargs["text"].strip(), c.kwargs.get("parse_mode") == PARSE_MODE)
        for c in bot.edit_message_text.await_args_list
    ]


async def test_timed_out_edit_is_repeated_formatted_for_unchanged_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edits = await _capture(
        monkeypatch,
        ["one", "two", "two", "two"],
        [TimedOut(), BadRequest("Message is not modified: same content")],
    )
    assert edits == [("two", True), ("two", True)]


async def test_rejected_edit_uses_plain_text(monkeypatch: pytest.MonkeyPatch) -> None:
    edits = await _capture(
        monkeypatch, ["one", "two"], [BadRequest("Can't parse entities"), True]
    )
    assert edits == [("two", True), ("two", False)]


def _sent(bot: AsyncMock) -> list[str]:
    return [c.kwargs["text"].strip() for c in bot.send_message.await_args_list]


async def test_first_output_outlasts_an_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    not_sent = TimedOut()
    not_sent.__cause__ = httpx.ConnectTimeout("")
    bot = AsyncMock()
    bot.send_message.side_effect = [not_sent] * 20 + [MagicMock(message_id=7)]
    await _run(monkeypatch, ["one"] * 3, bot)
    assert _sent(bot) == ["one"] * 21


async def test_growing_output_without_an_answer_is_not_sent_every_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = TimedOut()
    await _run(monkeypatch, [f"line {n}" for n in range(10)], bot)
    assert _sent(bot) == ["line 0"] * 3


async def test_first_output_is_sent_again_after_flood_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = [RetryAfter(1), MagicMock(message_id=7)]
    await _run(monkeypatch, ["one"] * 3, bot)
    assert _sent(bot) == ["one"] * 2
