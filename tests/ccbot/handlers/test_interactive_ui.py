"""Tests for interactive_ui — handle_interactive_ui and keyboard layout."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from telegram.error import BadRequest, RetryAfter, TimedOut

import ccbot.handlers.interactive_ui as ui
from ccbot.handlers.message_sender import wait_background

from ccbot.handlers.interactive_ui import (
    _build_interactive_keyboard,
    handle_interactive_ui,
)
from ccbot.handlers.callback_data import (
    CB_ASK_DOWN,
    CB_ASK_ENTER,
    CB_ASK_ESC,
    CB_ASK_LEFT,
    CB_ASK_RIGHT,
    CB_ASK_SPACE,
    CB_ASK_TAB,
    CB_ASK_UP,
)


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
class TestHandleInteractiveUI:
    @pytest.mark.asyncio
    async def test_handle_settings_ui_sends_keyboard(
        self, mock_bot: AsyncMock, sample_pane_settings: str
    ):
        """handle_interactive_ui captures Settings pane, sends message with keyboard."""
        window_id = "@5"
        mock_window = MagicMock()
        mock_window.window_id = window_id

        with (
            patch("ccbot.handlers.interactive_ui.tmux_manager") as mock_tmux,
            patch("ccbot.handlers.interactive_ui.session_manager") as mock_sm,
        ):
            mock_tmux.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux.capture_pane = AsyncMock(return_value=sample_pane_settings)
            mock_sm.resolve_chat_id.return_value = 100

            result = await handle_interactive_ui(
                mock_bot, user_id=1, window_id=window_id, thread_id=42
            )

        assert result is True
        mock_bot.send_message.assert_called_once()
        call_kwargs = mock_bot.send_message.call_args
        assert call_kwargs.kwargs["chat_id"] == 100
        assert call_kwargs.kwargs["message_thread_id"] == 42
        assert call_kwargs.kwargs["reply_markup"] is not None

    @pytest.mark.asyncio
    async def test_handle_no_ui_returns_false(self, mock_bot: AsyncMock):
        """Returns False when no interactive UI detected in pane."""
        window_id = "@5"
        mock_window = MagicMock()
        mock_window.window_id = window_id

        with (
            patch("ccbot.handlers.interactive_ui.tmux_manager") as mock_tmux,
            patch("ccbot.handlers.interactive_ui.session_manager"),
        ):
            mock_tmux.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux.capture_pane = AsyncMock(return_value="$ echo hello\nhello\n$\n")

            result = await handle_interactive_ui(
                mock_bot, user_id=1, window_id=window_id, thread_id=42
            )

        assert result is False
        mock_bot.send_message.assert_not_called()


class TestKeyboardLayoutForSettings:
    def test_settings_keyboard_includes_all_nav_keys(self):
        """Settings keyboard includes Tab, arrows (not vertical_only), Space, Esc, Enter."""
        keyboard = _build_interactive_keyboard("@5", ui_name="Settings")
        # Flatten all callback data values
        all_cb_data = [
            btn.callback_data for row in keyboard.inline_keyboard for btn in row
        ]
        assert any(CB_ASK_TAB in d for d in all_cb_data if d)
        assert any(CB_ASK_SPACE in d for d in all_cb_data if d)
        assert any(CB_ASK_UP in d for d in all_cb_data if d)
        assert any(CB_ASK_DOWN in d for d in all_cb_data if d)
        assert any(CB_ASK_LEFT in d for d in all_cb_data if d)
        assert any(CB_ASK_RIGHT in d for d in all_cb_data if d)
        assert any(CB_ASK_ESC in d for d in all_cb_data if d)
        assert any(CB_ASK_ENTER in d for d in all_cb_data if d)


KEY = (1, 42)


@pytest.fixture
def prompt_on_screen(
    monkeypatch: pytest.MonkeyPatch, sample_pane_settings: str
) -> None:
    monkeypatch.setattr(
        ui,
        "tmux_manager",
        SimpleNamespace(
            find_window_by_id=AsyncMock(return_value=SimpleNamespace(window_id="@5")),
            capture_pane=AsyncMock(return_value=sample_pane_settings),
        ),
    )
    monkeypatch.setattr(ui.session_manager, "resolve_chat_id", lambda *_: -100)
    for name in ("_interactive_msgs", "_interactive_mode", "_prompt_failures"):
        monkeypatch.setattr(ui, name, {})


def _pause() -> float:
    """Seconds until the prompt is tried again."""
    retry_at = ui.prompt_retry_at(*KEY)
    assert retry_at is not None
    return retry_at - ui.time.monotonic()


@pytest.mark.usefixtures("prompt_on_screen")
async def test_prompt_edit_that_times_out_keeps_the_existing_message(
    mock_bot: AsyncMock,
) -> None:
    ui._interactive_msgs[KEY] = 5
    mock_bot.edit_message_text.side_effect = TimedOut()
    assert await handle_interactive_ui(mock_bot, 1, "@5", 42)
    mock_bot.send_message.assert_not_awaited()
    assert ui._interactive_msgs[KEY] == 5
    # Its text may be outdated, so the poller has to try again
    assert ui.prompt_retry_at(*KEY) is not None
    mock_bot.edit_message_text.side_effect = BadRequest("Message is not modified")
    assert await handle_interactive_ui(mock_bot, 1, "@5", 42)
    assert ui.prompt_retry_at(*KEY) is None


@pytest.mark.usefixtures("prompt_on_screen")
async def test_rejected_prompt_edit_sends_a_new_message(mock_bot: AsyncMock) -> None:
    ui._interactive_msgs[KEY] = 5
    mock_bot.edit_message_text.side_effect = BadRequest("Message to edit not found")
    assert await handle_interactive_ui(mock_bot, 1, "@5", 42)
    await wait_background(1)
    assert ui._interactive_msgs[KEY] == 999
    mock_bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=5)


@pytest.mark.usefixtures("prompt_on_screen")
async def test_prompt_cleared_during_an_edit_does_not_come_back(
    mock_bot: AsyncMock,
) -> None:
    ui._interactive_msgs[KEY] = 5

    async def edit(**_: object) -> None:
        await ui.clear_interactive_msg(1, None, 42)

    mock_bot.edit_message_text.side_effect = edit
    assert not await handle_interactive_ui(mock_bot, 1, "@5", 42)
    mock_bot.send_message.assert_not_awaited()
    assert ui.get_interactive_window(*KEY) is None


@pytest.mark.usefixtures("prompt_on_screen")
async def test_pause_grows_only_when_the_prompt_may_have_arrived(
    mock_bot: AsyncMock,
) -> None:
    not_sent = TimedOut()
    not_sent.__cause__ = httpx.ConnectTimeout("")
    outcomes = [not_sent, not_sent, TimedOut(), TimedOut(), TimedOut(), RetryAfter(37)]
    pauses = []
    for outcome in outcomes:
        mock_bot.send_message.side_effect = outcome
        assert not await handle_interactive_ui(mock_bot, 1, "@5", 42)
        pauses.append(round(_pause()))
    assert pauses == [5, 5, 5, 10, 20, 37]


@pytest.mark.usefixtures("prompt_on_screen")
async def test_clearing_a_prompt_does_not_wait_for_telegram(
    mock_bot: AsyncMock,
) -> None:
    ui._interactive_msgs[KEY] = 5
    mock_bot.delete_message.side_effect = [TimedOut(), True]
    with patch("ccbot.handlers.message_sender.NETWORK_RETRY_DELAYS", (0.0,)):
        await ui.clear_interactive_msg(1, mock_bot, 42)
        assert KEY not in ui._interactive_msgs
        mock_bot.delete_message.assert_not_awaited()
        await wait_background(1)
    assert mock_bot.delete_message.await_count == 2
