"""Tests for status_polling — Settings UI detection via the poller path.

Simulates the user workflow: /model is sent to Claude Code, the Settings
model picker renders in the terminal, and the status poller detects it
on its next 1s tick.
"""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.error import BadRequest, TimedOut

import ccbot.handlers.interactive_ui as interactive_ui
import ccbot.handlers.message_queue as message_queue
import ccbot.handlers.status_polling as polling
from ccbot.handlers.status_polling import update_status_message


@pytest.fixture
def mock_bot():
    bot = AsyncMock()
    sent_msg = MagicMock()
    sent_msg.message_id = 999
    bot.send_message.return_value = sent_msg
    return bot


@pytest.fixture
def _clear_interactive_state():
    """Ensure interactive state is clean before and after each test."""
    from ccbot.handlers.interactive_ui import _interactive_mode, _interactive_msgs

    _interactive_mode.clear()
    _interactive_msgs.clear()
    yield
    _interactive_mode.clear()
    _interactive_msgs.clear()


@pytest.mark.usefixtures("_clear_interactive_state")
class TestStatusPollerSettingsDetection:
    """Simulate the status poller detecting a Settings UI in the terminal.

    This is the actual code path for /model: no JSONL tool_use entry exists,
    so the status poller (update_status_message) is the only detector.
    """

    @pytest.mark.asyncio
    async def test_settings_ui_detected_and_keyboard_sent(
        self, mock_bot: AsyncMock, sample_pane_settings: str
    ):
        """Poller captures Settings pane → the prompt is queued, not sent."""
        window_id = "@5"
        mock_window = MagicMock()
        mock_window.window_id = window_id

        with (
            patch("ccbot.handlers.status_polling.tmux_manager") as mock_tmux,
            patch(
                "ccbot.handlers.status_polling.enqueue_prompt"
            ) as mock_enqueue_prompt,
        ):
            mock_tmux.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux.capture_pane = AsyncMock(return_value=sample_pane_settings)
            await update_status_message(
                mock_bot, user_id=1, window_id=window_id, thread_id=42
            )

            mock_enqueue_prompt.assert_called_once_with(mock_bot, 1, window_id, 42)

    @pytest.mark.asyncio
    async def test_normal_pane_no_interactive_ui(self, mock_bot: AsyncMock):
        """Normal pane text → no prompt queued, just status check."""
        window_id = "@5"
        mock_window = MagicMock()
        mock_window.window_id = window_id
        normal_pane = (
            "some output\n"
            "✻ Reading file\n"
            "──────────────────────────────────────\n"
            "❯ \n"
            "──────────────────────────────────────\n"
            "  [Opus 4.6] Context: 50%\n"
        )

        with (
            patch("ccbot.handlers.status_polling.tmux_manager") as mock_tmux,
            patch(
                "ccbot.handlers.status_polling.enqueue_prompt"
            ) as mock_enqueue_prompt,
            patch(
                "ccbot.handlers.status_polling.enqueue_status_update",
                new_callable=AsyncMock,
            ),
        ):
            mock_tmux.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux.capture_pane = AsyncMock(return_value=normal_pane)

            await update_status_message(
                mock_bot, user_id=1, window_id=window_id, thread_id=42
            )

            mock_enqueue_prompt.assert_not_called()

    @pytest.mark.asyncio
    async def test_settings_ui_end_to_end_sends_telegram_keyboard(
        self, mock_bot: AsyncMock, sample_pane_settings: str
    ):
        """Full end-to-end: poller → topic queue → handle_interactive_ui
        → bot.send_message with keyboard.

        Uses real handle_interactive_ui (not mocked) to verify the full path.
        """
        window_id = "@5"
        mock_window = MagicMock()
        mock_window.window_id = window_id

        with (
            patch("ccbot.handlers.status_polling.tmux_manager") as mock_tmux_poll,
            patch("ccbot.handlers.interactive_ui.tmux_manager") as mock_tmux_ui,
            patch("ccbot.handlers.interactive_ui.session_manager") as mock_sm,
        ):
            mock_tmux_poll.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux_poll.capture_pane = AsyncMock(return_value=sample_pane_settings)
            mock_tmux_ui.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux_ui.capture_pane = AsyncMock(return_value=sample_pane_settings)
            mock_sm.resolve_chat_id.return_value = 100

            await update_status_message(
                mock_bot, user_id=1, window_id=window_id, thread_id=42
            )
            await message_queue.drain_queues(1)
            await message_queue.shutdown_workers()

            # Verify bot.send_message was called with keyboard
            mock_bot.send_message.assert_called_once()
            call_kwargs = mock_bot.send_message.call_args.kwargs
            assert call_kwargs["chat_id"] == 100
            assert call_kwargs["message_thread_id"] == 42
            keyboard = call_kwargs["reply_markup"]
            assert keyboard is not None
            # Verify the message text contains model picker content
            assert "Select model" in call_kwargs["text"]


@pytest.fixture
def prompt_pane(monkeypatch: pytest.MonkeyPatch, sample_pane_settings: str):
    """A window with a prompt; returns the mock that queues prompts."""
    tmux = SimpleNamespace(
        find_window_by_id=AsyncMock(return_value=SimpleNamespace(window_id="@5")),
        capture_pane=AsyncMock(return_value=sample_pane_settings),
    )
    monkeypatch.setattr(polling, "tmux_manager", tmux)
    enqueue = MagicMock()
    monkeypatch.setattr(polling, "enqueue_prompt", enqueue)
    return enqueue


@pytest.mark.usefixtures("_clear_interactive_state")
async def test_prompt_on_its_way_is_not_queued_again(
    prompt_pane: MagicMock, monkeypatch: pytest.MonkeyPatch, mock_bot: AsyncMock
) -> None:
    monkeypatch.setattr(polling, "is_prompt_pending", lambda *_: True)
    await update_status_message(mock_bot, 1, "@5", 42)
    prompt_pane.assert_not_called()


@pytest.mark.usefixtures("_clear_interactive_state")
@pytest.mark.parametrize("shown_before", [False, True])
async def test_failed_prompt_is_tried_again_after_a_pause(
    prompt_pane: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    mock_bot: AsyncMock,
    shown_before: bool,
) -> None:
    if shown_before:
        interactive_ui.set_interactive_mode(1, "@5", 42)
    failure = interactive_ui.PromptFailure(1, time.monotonic() + 60)
    failures = {(1, 42): failure}
    monkeypatch.setattr(interactive_ui, "_prompt_failures", failures)
    await update_status_message(mock_bot, 1, "@5", 42)
    prompt_pane.assert_not_called()
    failures[(1, 42)] = failure._replace(retry_at=time.monotonic() - 1)
    await update_status_message(mock_bot, 1, "@5", 42)
    prompt_pane.assert_called_once_with(mock_bot, 1, "@5", 42)


@pytest.fixture
def probed(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Three bound topics; records what happens to a deleted one."""
    bindings = {41: "@1", 42: "@2", 43: "@3"}
    events: list[str] = []

    async def kill(window_id: str) -> None:
        events.append(f"kill {window_id}")

    def unbind(_user_id: int, thread_id: int) -> None:
        events.append(f"unbind {bindings.pop(thread_id)}")

    monkeypatch.setattr(polling, "prepare_recovery", AsyncMock())
    monkeypatch.setattr(polling, "clear_topic_state", AsyncMock())
    monkeypatch.setattr(
        polling,
        "session_manager",
        SimpleNamespace(
            iter_thread_bindings=lambda: ((1, t, w) for t, w in bindings.items()),
            get_window_for_thread=lambda _user, t: bindings.get(t),
            resolve_chat_id=lambda *_: -100,
            unbind_thread=unbind,
        ),
    )
    monkeypatch.setattr(
        polling,
        "tmux_manager",
        SimpleNamespace(
            find_window_by_id=AsyncMock(
                side_effect=lambda w: SimpleNamespace(window_id=w)
            ),
            kill_window=kill,
        ),
    )
    return SimpleNamespace(events=events, bindings=bindings)


async def test_probe_round_ends_at_the_first_network_error(
    probed: SimpleNamespace,
) -> None:
    bot = AsyncMock()
    bot.unpin_all_forum_topic_messages.side_effect = [True, TimedOut(), True]
    await polling.probe_topics(bot)
    assert bot.unpin_all_forum_topic_messages.await_count == 2
    assert probed.events == []


async def test_deleted_topic_is_unbound_before_its_window_is_killed(
    probed: SimpleNamespace,
) -> None:
    bot = AsyncMock()
    bot.unpin_all_forum_topic_messages.side_effect = [
        BadRequest("Topic_id_invalid"),
        BadRequest("Not enough rights"),
        True,
    ]
    await polling.probe_topics(bot)
    assert probed.events == ["unbind @1", "kill @1"]
    assert list(probed.bindings) == [42, 43]
