"""Interactive UI handling for Claude Code prompts.

Handles interactive terminal UIs displayed by Claude Code:
  - AskUserQuestion: Multi-choice question prompts
  - ExitPlanMode: Plan mode exit confirmation
  - Permission Prompt: Tool permission requests
  - RestoreCheckpoint: Checkpoint restoration selection

Provides:
  - Keyboard navigation (up/down/left/right/enter/esc)
  - Terminal capture and display
  - Interactive mode tracking per user and thread
  - visible_prompt: which prompt a captured pane shows, without any network call
  - drop_outdated_prompt: remove a prompt message that no longer matches the screen

message_queue decides when handle_interactive_ui runs (see enqueue_prompt
there). It never raises on a network failure; it records when the status poller
may try again (prompt_retry_at).

State dicts are keyed by (user_id, thread_id_or_0) for Telegram topic support.
"""

import logging
import time
from typing import NamedTuple

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter

from ..config import config
from ..session import session_manager
from ..telegram_request import failure_kind
from ..terminal_parser import InteractiveUIContent, extract_interactive_content
from ..tmux_manager import tmux_manager
from .callback_data import (
    CB_ASK_DOWN,
    CB_ASK_ENTER,
    CB_ASK_ESC,
    CB_ASK_LEFT,
    CB_ASK_REFRESH,
    CB_ASK_RIGHT,
    CB_ASK_SPACE,
    CB_ASK_TAB,
    CB_ASK_UP,
)
from .message_sender import (
    NO_LINK_PREVIEW,
    delete_in_background,
    is_transient_network_error,
)

logger = logging.getLogger(__name__)

# Tool names that trigger interactive UI via JSONL (terminal capture + inline keyboard)
INTERACTIVE_TOOL_NAMES = frozenset({"AskUserQuestion", "ExitPlanMode"})

# Track interactive UI message IDs: (user_id, thread_id_or_0) -> message_id
_interactive_msgs: dict[tuple[int, int], int] = {}

# Text each of those messages was last given, or was meant to get when the edit
# failed: (user_id, thread_id_or_0) -> text
_interactive_texts: dict[tuple[int, int], str] = {}

# Track interactive mode: (user_id, thread_id_or_0) -> window_id
_interactive_mode: dict[tuple[int, int], str] = {}

# Seconds before a prompt that could not be shown is tried again. When Telegram
# may already have it, the pause doubles each time up to the maximum, because
# every further attempt can leave another copy in the topic.
PROMPT_RETRY_PAUSE = 5.0
PROMPT_RETRY_PAUSE_MAX = 300.0


class PromptFailure(NamedTuple):
    """A prompt that could not be shown or updated."""

    unconfirmed: int  # Attempts that Telegram may have applied
    retry_at: float  # time.monotonic()
    refused: bool = False  # Telegram answered and does not accept the message


# (user_id, thread_id_or_0) -> the last failure
_prompt_failures: dict[tuple[int, int], PromptFailure] = {}


def prompt_retry_at(user_id: int, thread_id: int | None = None) -> float | None:
    """When to try the topic's prompt again, or None if the last try worked."""
    failure = _prompt_failures.get((user_id, thread_id or 0))
    return failure.retry_at if failure else None


def is_prompt_refused(user_id: int, thread_id: int | None = None) -> bool:
    """Whether Telegram refused the topic's prompt, so waiting will not help."""
    failure = _prompt_failures.get((user_id, thread_id or 0))
    return failure is not None and failure.refused


def clear_prompt_failure(user_id: int, thread_id: int | None = None) -> None:
    """Forget failed attempts: the prompt was shown or is no longer on screen."""
    _prompt_failures.pop((user_id, thread_id or 0), None)


def _note_prompt_failure(ikey: tuple[int, int], exc: Exception) -> None:
    """Record a failed attempt and when to try again."""
    last = _prompt_failures.get(ikey)
    unconfirmed = last.unconfirmed if last else 0
    pause = PROMPT_RETRY_PAUSE
    refused = False
    if isinstance(exc, RetryAfter):
        retry_after = exc.retry_after
        pause = float(
            retry_after if isinstance(retry_after, int) else retry_after.total_seconds()
        )
    elif not is_transient_network_error(exc):
        refused = True
    elif failure_kind(exc) == "unconfirmed":
        pause = min(pause * 2**unconfirmed, PROMPT_RETRY_PAUSE_MAX)
        unconfirmed += 1
    _prompt_failures[ikey] = PromptFailure(
        unconfirmed, time.monotonic() + pause, refused
    )


def visible_prompt(window_id: str, pane_text: str) -> InteractiveUIContent | None:
    """Return the prompt shown in a captured pane, or None.

    The Bypass warning only appears for windows CCBot launched in Bypass;
    anywhere else a match is a false positive. Same gate as text_handler: flag
    on and window recorded as Bypass.
    """
    content = extract_interactive_content(pane_text)
    if content and content.name == "BypassPermissionsWarning":
        state = session_manager.window_states.get(window_id)
        if not (config.permission_choice and state and state.skip_permissions):
            return None
    return content


def get_interactive_window(user_id: int, thread_id: int | None = None) -> str | None:
    """Get the window_id for user's interactive mode."""
    return _interactive_mode.get((user_id, thread_id or 0))


def set_interactive_mode(
    user_id: int,
    window_id: str,
    thread_id: int | None = None,
) -> None:
    """Set interactive mode for a user."""
    logger.debug(
        "Set interactive mode: user=%d, window_id=%s, thread=%s",
        user_id,
        window_id,
        thread_id,
    )
    _interactive_mode[(user_id, thread_id or 0)] = window_id


def clear_interactive_mode(user_id: int, thread_id: int | None = None) -> None:
    """Clear interactive mode for a user (without deleting message)."""
    logger.debug("Clear interactive mode: user=%d, thread=%s", user_id, thread_id)
    _interactive_mode.pop((user_id, thread_id or 0), None)


def get_interactive_msg_id(user_id: int, thread_id: int | None = None) -> int | None:
    """Get the interactive message ID for a user."""
    return _interactive_msgs.get((user_id, thread_id or 0))


def _build_interactive_keyboard(
    window_id: str,
    ui_name: str = "",
) -> InlineKeyboardMarkup:
    """Build keyboard for interactive UI navigation.

    ``ui_name`` controls the layout: ``RestoreCheckpoint`` and
    ``BypassPermissionsWarning`` omit ←/→ keys since only vertical selection
    is needed.
    """
    vertical_only = ui_name in ("RestoreCheckpoint", "BypassPermissionsWarning")

    rows: list[list[InlineKeyboardButton]] = []
    # Row 1: directional keys
    rows.append(
        [
            InlineKeyboardButton(
                "␣ Space", callback_data=f"{CB_ASK_SPACE}{window_id}"[:64]
            ),
            InlineKeyboardButton("↑", callback_data=f"{CB_ASK_UP}{window_id}"[:64]),
            InlineKeyboardButton(
                "⇥ Tab", callback_data=f"{CB_ASK_TAB}{window_id}"[:64]
            ),
        ]
    )
    if vertical_only:
        rows.append(
            [
                InlineKeyboardButton(
                    "↓", callback_data=f"{CB_ASK_DOWN}{window_id}"[:64]
                ),
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    "←", callback_data=f"{CB_ASK_LEFT}{window_id}"[:64]
                ),
                InlineKeyboardButton(
                    "↓", callback_data=f"{CB_ASK_DOWN}{window_id}"[:64]
                ),
                InlineKeyboardButton(
                    "→", callback_data=f"{CB_ASK_RIGHT}{window_id}"[:64]
                ),
            ]
        )
    # Row 2: action keys
    rows.append(
        [
            InlineKeyboardButton(
                "⎋ Esc", callback_data=f"{CB_ASK_ESC}{window_id}"[:64]
            ),
            InlineKeyboardButton(
                "🔄", callback_data=f"{CB_ASK_REFRESH}{window_id}"[:64]
            ),
            InlineKeyboardButton(
                "⏎ Enter", callback_data=f"{CB_ASK_ENTER}{window_id}"[:64]
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


async def handle_interactive_ui(
    bot: Bot,
    user_id: int,
    window_id: str,
    thread_id: int | None = None,
    below: bool = False,
) -> bool:
    """Capture terminal and send interactive UI content to user.

    Handles AskUserQuestion, ExitPlanMode, Permission Prompt, and
    RestoreCheckpoint UIs. Returns True if the topic has a message for the UI,
    False otherwise. After a network failure prompt_retry_at() is set; an edit
    that failed this way keeps the existing message.

    With below=True an existing message is replaced by a new one at the end of
    the topic, instead of being edited in place.
    """
    ikey = (user_id, thread_id or 0)
    chat_id = session_manager.resolve_chat_id(user_id, thread_id)
    w = await tmux_manager.find_window_by_id(window_id)
    if not w:
        return False

    # Capture plain text (no ANSI colors)
    pane_text = await tmux_manager.capture_pane(w.window_id)
    if not pane_text:
        logger.debug("No pane text captured for window_id %s", window_id)
        return False

    content = visible_prompt(window_id, pane_text)
    if not content:
        logger.debug(
            "No interactive UI detected in window_id %s (last 3 lines: %s)",
            window_id,
            pane_text.strip().split("\n")[-3:],
        )
        _prompt_failures.pop(ikey, None)
        return False

    # Build message with navigation keyboard
    keyboard = _build_interactive_keyboard(window_id, ui_name=content.name)

    # Send as plain text (no markdown conversion)
    text = content.content

    # Build thread kwargs for send_message
    thread_kwargs: dict[str, int] = {}
    if thread_id is not None:
        thread_kwargs["message_thread_id"] = thread_id

    # Check if we have an existing interactive message to edit
    existing_msg_id = _interactive_msgs.get(ikey)
    _interactive_texts[ikey] = text
    if existing_msg_id and not below:
        failure: Exception | None = None
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=existing_msg_id,
                text=text,
                reply_markup=keyboard,
                link_preview_options=NO_LINK_PREVIEW,
            )
        except Exception as e:
            if "Message is not modified" not in str(e):
                failure = e
        if _interactive_msgs.get(ikey) != existing_msg_id:
            # Cleared during the edit. If the prompt is still on screen, the
            # status poller shows it again.
            return False
        if failure is None:
            _interactive_mode[ikey] = window_id
            _prompt_failures.pop(ikey, None)
            return True
        logger.debug("Edit failed for interactive msg %s: %s", existing_msg_id, failure)
        if isinstance(failure, RetryAfter) or is_transient_network_error(failure):
            # The buttons of the existing message still work, and the edit may
            # have been applied. A second message would only confuse.
            _note_prompt_failure(ikey, failure)
            _interactive_mode[ikey] = window_id
            return True
        # Rejected — send a new message, but keep the old one until the
        # replacement succeeds

    # Send new message (plain text — terminal content is not markdown)
    logger.info(
        "Sending interactive UI to user %d for window_id %s", user_id, window_id
    )
    try:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=keyboard,
            link_preview_options=NO_LINK_PREVIEW,
            **thread_kwargs,  # type: ignore[arg-type]
        )
    except Exception as e:
        logger.error("Failed to send interactive UI: %s", e)
        _note_prompt_failure(ikey, e)
        # A message that was only to be moved is still there and usable
        return below and existing_msg_id is not None
    if sent:
        _interactive_msgs[ikey] = sent.message_id
        _interactive_mode[ikey] = window_id
        _prompt_failures.pop(ikey, None)
        # New message sent successfully — now safe to delete the old one
        if existing_msg_id:
            delete_in_background(bot, chat_id, existing_msg_id)
        return True
    return False


async def drop_outdated_prompt(
    bot: Bot, user_id: int, thread_id: int | None = None
) -> None:
    """Delete the topic's prompt message if the screen no longer shows that prompt.

    Called when Claude wrote something new. That often means the prompt was
    answered, but the output can also be the text written just before it, and
    then the user still needs the buttons.
    """
    ikey = (user_id, thread_id or 0)
    msg_id = _interactive_msgs.get(ikey)
    if msg_id is None:
        return
    window_id = _interactive_mode.get(ikey)
    if window_id:
        window = await tmux_manager.find_window_by_id(window_id)
        pane_text = (
            await tmux_manager.capture_pane(window.window_id) if window else None
        )
        if window and not pane_text:
            return  # Capture failed; the status poller looks again
        prompt = visible_prompt(window_id, pane_text or "")
        if prompt and prompt.content == _interactive_texts.get(ikey):
            return
    if _interactive_msgs.get(ikey) == msg_id:
        await clear_interactive_msg(user_id, bot, thread_id)


async def clear_interactive_msg(
    user_id: int,
    bot: Bot | None = None,
    thread_id: int | None = None,
) -> None:
    """Clear tracked interactive message, delete from chat, and exit interactive mode.

    The state is cleared at once; the message is deleted in the background.
    """
    ikey = (user_id, thread_id or 0)
    msg_id = _interactive_msgs.pop(ikey, None)
    _interactive_texts.pop(ikey, None)
    _interactive_mode.pop(ikey, None)
    _prompt_failures.pop(ikey, None)
    logger.debug(
        "Clear interactive msg: user=%d, thread=%s, msg_id=%s",
        user_id,
        thread_id,
        msg_id,
    )
    if bot and msg_id:
        chat_id = session_manager.resolve_chat_id(user_id, thread_id)
        delete_in_background(bot, chat_id, msg_id)
