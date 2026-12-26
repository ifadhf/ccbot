"""Terminal status line polling for thread-bound windows.

Provides background polling of terminal status lines for all active users:
  - Detects Claude Code status (working, waiting, etc.)
  - Detects interactive UIs (permission prompts) not triggered via JSONL
  - Updates status messages in Telegram
  - Polls thread_bindings (each topic = one window)

The poll loop only looks at tmux and queues work; it never waits for Telegram,
so a slow connection cannot delay prompt detection. The topic existence probe
needs Telegram and therefore runs in its own loop: it calls
unpin_all_forum_topic_messages (silent no-op when no pins) and cleans up
deleted topics (unbinds thread + kills tmux window).

Key components:
  - STATUS_POLL_INTERVAL: Polling frequency (1 second)
  - TOPIC_CHECK_INTERVAL: Topic existence probe frequency (5 minutes)
  - status_poll_loop: Background polling task
  - topic_probe_loop: Background topic existence probe
  - update_status_message: Poll and enqueue status updates
"""

import asyncio
import logging
import time

from telegram import Bot
from telegram.error import BadRequest, RetryAfter

from ..recovery import prepare_recovery
from ..session import session_manager
from ..terminal_parser import parse_status_line
from ..tmux_manager import tmux_manager
from .interactive_ui import (
    clear_interactive_msg,
    clear_prompt_failure,
    get_interactive_window,
    prompt_retry_at,
    visible_prompt,
)
from .cleanup import clear_topic_state
from .message_queue import (
    enqueue_prompt,
    enqueue_status_update,
    get_message_queue,
    is_prompt_pending,
    show_overdue_prompt,
)
from .message_sender import is_transient_network_error

logger = logging.getLogger(__name__)

# Status polling interval
STATUS_POLL_INTERVAL = 1.0  # seconds - faster response (rate limiting at send layer)

# Topic existence probe interval. Each probe uses one of the 20 requests per
# minute that all topics of a group share, so a deleted topic is noticed late.
TOPIC_CHECK_INTERVAL = 300.0  # seconds


async def update_status_message(
    bot: Bot,
    user_id: int,
    window_id: str,
    thread_id: int | None = None,
    skip_status: bool = False,
) -> None:
    """Poll terminal and check for interactive UIs and status updates.

    UI detection always happens regardless of skip_status. When skip_status=True,
    only UI detection runs (used when message queue is non-empty to avoid
    flooding the queue with status updates).

    Also detects permission prompt UIs (not triggered via JSONL) and enters
    interactive mode when found.
    """
    w = await tmux_manager.find_window_by_id(window_id)
    if not w:
        # Window gone, enqueue clear (unless skipping status)
        if not skip_status:
            await enqueue_status_update(
                bot, user_id, window_id, None, thread_id=thread_id
            )
        return

    pane_text = await tmux_manager.capture_pane(w.window_id)
    if not pane_text:
        # Transient capture failure - keep existing status message
        return

    prompt = visible_prompt(window_id, pane_text)
    interactive_window = get_interactive_window(user_id, thread_id)

    if interactive_window == window_id:
        # User is in interactive mode for THIS window
        if prompt:
            # Still showing — skip status update (user is interacting), but
            # repeat an update of the message that failed
            if prompt_retry_at(user_id, thread_id) is not None:
                _show_prompt_when_due(bot, user_id, window_id, thread_id)
            return
        # Interactive UI gone — clear interactive mode, fall through to status check.
        await clear_interactive_msg(user_id, bot, thread_id)
    elif interactive_window is not None:
        # User is in interactive mode for a DIFFERENT window (window switched)
        # Clear stale interactive mode
        await clear_interactive_msg(user_id, bot, thread_id)

    # Check for permission prompt (interactive UI not triggered via JSONL)
    # ALWAYS check UI, regardless of skip_status
    if prompt:
        _show_prompt_when_due(bot, user_id, window_id, thread_id)
        return
    clear_prompt_failure(user_id, thread_id)

    # Normal status line check — skip if queue is non-empty
    if skip_status:
        return

    status_line = parse_status_line(pane_text)

    if status_line:
        await enqueue_status_update(
            bot,
            user_id,
            window_id,
            status_line,
            thread_id=thread_id,
        )
    # If no status line, keep existing status message (don't clear on transient state)


def _show_prompt_when_due(
    bot: Bot, user_id: int, window_id: str, thread_id: int | None
) -> None:
    """Queue the prompt unless it is on its way or recently failed.

    One that is stuck behind unconfirmed output is shown without further wait.
    """
    if time.monotonic() < (prompt_retry_at(user_id, thread_id) or 0.0):
        return
    if is_prompt_pending(user_id, thread_id):
        show_overdue_prompt(bot, user_id, window_id, thread_id)
        return
    logger.debug(
        "Interactive UI detected in polling (user=%d, window=%s, thread=%s)",
        user_id,
        window_id,
        thread_id,
    )
    enqueue_prompt(bot, user_id, window_id, thread_id)


async def probe_topics(bot: Bot) -> None:
    """Look for deleted topics, one request at a time.

    Stops at the first network error: the other probes would fail as well, and
    the next round comes anyway.
    """
    for user_id, thread_id, wid in list(session_manager.iter_thread_bindings()):
        try:
            await bot.unpin_all_forum_topic_messages(
                chat_id=session_manager.resolve_chat_id(user_id, thread_id),
                message_thread_id=thread_id,
            )
        except Exception as e:
            if is_transient_network_error(e) or isinstance(e, RetryAfter):
                logger.debug("Topic probes stopped at %s: %s", wid, e)
                return
            if not (isinstance(e, BadRequest) and "Topic_id_invalid" in str(e)):
                logger.debug("Topic probe error for %s: %s", wid, e)
                continue
            # The probe can take a while. Do not touch a window that belongs to
            # another tmux instance or another topic by now.
            await prepare_recovery(session_manager)
            if session_manager.get_window_for_thread(user_id, thread_id) != wid:
                continue
            # Topic deleted. Unbind before killing the window: the poll loop
            # would take a bound window that is gone for a lost session.
            session_manager.unbind_thread(user_id, thread_id)
            await clear_topic_state(user_id, thread_id, bot)
            w = await tmux_manager.find_window_by_id(wid)
            if w:
                await tmux_manager.kill_window(w.window_id)
            logger.info(
                "Topic deleted: killed window_id '%s' and "
                "unbound thread %d for user %d",
                wid,
                thread_id,
                user_id,
            )


async def topic_probe_loop(bot: Bot) -> None:
    """Background task that probes for deleted topics."""
    while True:
        try:
            await probe_topics(bot)
        except Exception as e:
            logger.error("Topic probe loop error: %s", e)
        await asyncio.sleep(TOPIC_CHECK_INTERVAL)


async def status_poll_loop(bot: Bot) -> None:
    """Background task to poll terminal status for all thread-bound windows."""
    logger.info("Status polling started (interval: %ss)", STATUS_POLL_INTERVAL)
    while True:
        try:
            await prepare_recovery(session_manager)
            for user_id, thread_id, wid in list(session_manager.iter_thread_bindings()):
                try:
                    # Clean up stale bindings (window no longer exists)
                    w = await tmux_manager.find_window_by_id(wid)
                    if not w:
                        staged = session_manager.release_lost_binding(
                            user_id, thread_id
                        )
                        await clear_topic_state(user_id, thread_id, bot)
                        logger.info(
                            "%s: user=%d thread=%d window_id=%s",
                            "Preserved lost session for recovery"
                            if staged
                            else "Cleaned up stale binding",
                            user_id,
                            thread_id,
                            wid,
                        )
                        continue

                    # UI detection happens unconditionally in update_status_message.
                    # Status enqueue is skipped inside update_status_message when
                    # interactive UI is detected (returns early) or when queue is non-empty.
                    queue = get_message_queue(user_id, thread_id)
                    skip_status = queue is not None and not queue.empty()

                    await update_status_message(
                        bot,
                        user_id,
                        wid,
                        thread_id=thread_id,
                        skip_status=skip_status,
                    )
                except Exception as e:
                    logger.debug(
                        f"Status update error for user {user_id} "
                        f"thread {thread_id}: {e}"
                    )
        except Exception as e:
            logger.error(f"Status poll loop error: {e}")

        await asyncio.sleep(STATUS_POLL_INTERVAL)
