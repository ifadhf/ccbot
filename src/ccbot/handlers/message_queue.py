"""Per-topic message queues for ordered message delivery.

Every topic has its own queue and worker, so a slow or failing send holds back
only the topic it belongs to. Within a topic:
  - Messages are sent in receive order (FIFO)
  - Status messages always follow content messages, and only the newest counts
  - Consecutive content messages can be merged for efficiency
  - A prompt with answer buttons is shown after the output queued before it,
    but waits at most PROMPT_MAX_WAIT for that output

Claude output is retried for as long as it certainly was not sent. When
Telegram may already have it, it is sent again only a few times, and then the
topic gets one notice instead of silence.

Rate limiting is handled globally by AIORateLimiter on the Application.

Key components:
  - MessageTask: Dataclass representing a queued message task (with thread_id)
  - get_or_create_queue: Get or create queue and worker for a topic
  - Message queue worker: Background task processing one topic's queue
  - Content task processing with tool_use/tool_result handling
  - Status message tracking and conversion (keyed by (user_id, thread_id))
  - enqueue_prompt: show the interactive UI of a window
  - drain_queues / shutdown_workers: used when the bot stops
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from telegram import Bot
from telegram.error import RetryAfter

from .. import telegram_request
from ..monitor_state import DeliveryReceipt
from ..session import session_manager
from ..terminal_parser import parse_status_line
from ..tmux_manager import tmux_manager
from .interactive_ui import (
    get_interactive_msg_id,
    get_interactive_window,
    handle_interactive_ui,
    is_prompt_refused,
    prompt_retry_at,
)
from .message_sender import (
    delete_in_background,
    edit_with_fallback,
    is_transient_network_error,
    run_in_background,
    send_or_raise,
    send_photo,
    send_with_fallback,
)

logger = logging.getLogger(__name__)


# Merge limit for content messages
MERGE_MAX_LENGTH = 3800  # Leave room for markdown conversion overhead


@dataclass
class MessageTask:
    """Message task for queue processing."""

    task_type: Literal["content", "status_update", "status_clear", "prompt"]
    text: str | None = None
    window_id: str | None = None
    # content type fields
    parts: list[str] = field(default_factory=list)
    tool_use_id: str | None = None
    content_type: str = "text"
    thread_id: int | None = None  # Telegram topic thread_id for targeted send
    image_data: list[tuple[str, bytes]] | None = None  # From tool_result images
    # Prompt type, when the transcript announced the prompt: content to send
    # instead if none is on screen (no parts: send nothing)
    fallback: "MessageTask | None" = None
    # Released once the task is delivered or given up, see DeliveryReceipt
    receipts: list[DeliveryReceipt] = field(default_factory=list)
    created_at: float = field(default_factory=time.monotonic)
    # True once some of the task could not be delivered
    undelivered: bool = False


# (user_id, thread_id_or_0)
TopicKey = tuple[int, int]

# Per-topic message queues and worker tasks
_message_queues: dict[TopicKey, asyncio.Queue[MessageTask]] = {}
_queue_workers: dict[TopicKey, asyncio.Task[None]] = {}
_queue_locks: dict[TopicKey, asyncio.Lock] = {}  # Protect drain/refill operations

# The newest prompt task waiting in each topic's queue
_queued_prompts: dict[TopicKey, MessageTask] = {}
# Held while a prompt is sent or edited, by the worker or by _show_prompt_now
_prompt_locks: dict[TopicKey, asyncio.Lock] = {}
# Topics where _show_prompt_now has not looked at the screen yet
_direct_prompts: set[TopicKey] = set()
# Prompt messages that newer output was posted below: topic -> message_id
_buried_prompts: dict[TopicKey, int] = {}

# Map (tool_use_id, user_id, thread_id_or_0) -> telegram message_id
# for editing tool_use messages with results
_tool_msg_ids: dict[tuple[str, int, int], int] = {}

# Status message tracking: (user_id, thread_id_or_0) -> (message_id, window_id, last_text)
_status_msg_info: dict[tuple[int, int], tuple[int, str, str]] = {}

# Messages whose edit failed on the network and that could not be deleted
# either: (user_id, thread_id_or_0) -> message_ids. They may already show the
# content, so they are deleted once the content is sent as a new message.
_undeleted_msg_ids: dict[tuple[int, int], list[int]] = {}

# A running status counts seconds and tokens, so its text differs on every poll.
# All topics of a group share Telegram's 20 messages per minute (edits count),
# so a change in the counters alone is sent at most this often.
STATUS_REFRESH_INTERVAL = 30.0  # seconds

# When a status was last queued: (user_id, thread_id_or_0) -> time.monotonic()
_status_refreshed_at: dict[tuple[int, int], float] = {}

# After a status could not be sent, wait this long before sending a new one.
# Telegram may have the failed one, so quick repeats would pile up in the topic.
STATUS_FAILURE_PAUSE = 60.0  # seconds
_status_paused_until: dict[TopicKey, float] = {}

# Text recorded for a status message after an edit that may or may not have
# been applied, or may still be applied later
UNKNOWN_TEXT = ""

# Flood control: user_id -> monotonic time when ban expires
_flood_until: dict[int, float] = {}

# Max seconds to wait for flood control before dropping tasks
FLOOD_CONTROL_MAX_WAIT = 10

# Waits between retries when sending Claude output hits a transient network
# error. While the output certainly was not sent, retries go on at the last
# interval; HTTP 5xx answers end when the delays are used up (about 8 minutes).
# Later output of the same topic stays queued in order while this waits.
CONTENT_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0, 10.0, 20.0, 30.0) + (60.0,) * 7

# How often output is sent again when Telegram may already have it, so a topic
# shows at most this many extra copies.
CONTENT_MAX_RESENDS = 2

# Output that arrives this long after it was read gets a log line
LATE_OUTPUT_SECONDS = 30.0

UNDELIVERED_NOTICE = (
    "⚠️ Telegram did not confirm some of Claude's output, so it may be missing "
    "here or shown twice. Use /history to read it."
)
# Topics with undelivered output -> True once the notice was posted. An entry
# is removed when a later message succeeds.
_undelivered_notices: dict[TopicKey, bool] = {}

# Time Claude Code gets to draw a question after the transcript mentions it
PROMPT_RENDER_DELAY = 0.3

# Claude waits for the answer to a prompt, so the prompt is not held back longer
# than this by earlier output that Telegram does not confirm.
PROMPT_MAX_WAIT = 10.0  # seconds


def get_message_queue(
    user_id: int, thread_id: int | None = None
) -> asyncio.Queue[MessageTask] | None:
    """Get the message queue for a topic (if exists)."""
    return _message_queues.get((user_id, thread_id or 0))


def get_or_create_queue(
    bot: Bot, user_id: int, thread_id: int | None = None
) -> asyncio.Queue[MessageTask]:
    """Get or create message queue and worker for a topic."""
    key = (user_id, thread_id or 0)
    if key not in _message_queues:
        _message_queues[key] = asyncio.Queue()
        _queue_locks[key] = asyncio.Lock()
        _queue_workers[key] = asyncio.create_task(_message_queue_worker(bot, key))
    return _message_queues[key]


def _inspect_queue(queue: asyncio.Queue[MessageTask]) -> list[MessageTask]:
    """Non-destructively inspect all items in queue.

    Drains the queue and returns all items. Caller must refill.
    """
    items: list[MessageTask] = []
    while not queue.empty():
        try:
            item = queue.get_nowait()
            items.append(item)
        except asyncio.QueueEmpty:
            break
    return items


def _can_merge_tasks(base: MessageTask, candidate: MessageTask) -> bool:
    """Check if two content tasks can be merged."""
    if base.thread_id != candidate.thread_id:
        return False
    if base.window_id != candidate.window_id:
        return False
    if candidate.task_type != "content":
        return False
    # tool_use/tool_result break merge chain
    # - tool_use: will be edited later by tool_result
    # - tool_result: edits previous message, merging would cause order issues
    if base.content_type in ("tool_use", "tool_result"):
        return False
    if candidate.content_type in ("tool_use", "tool_result"):
        return False
    return True


async def _merge_content_tasks(
    queue: asyncio.Queue[MessageTask],
    first: MessageTask,
    lock: asyncio.Lock,
) -> tuple[MessageTask, int]:
    """Merge consecutive content tasks from queue.

    Returns: (merged_task, merge_count) where merge_count is the number of
    additional tasks merged (0 if no merging occurred).

    Note on queue counter management:
        When we put items back, we call task_done() to compensate for the
        internal counter increment caused by put_nowait(). This is necessary
        because the items were already counted when originally enqueued.
        Without this compensation, queue.join() would wait indefinitely.
    """
    merged_parts = list(first.parts)
    merged_receipts: list[DeliveryReceipt] = []
    current_length = sum(len(p) for p in merged_parts)
    merge_count = 0

    async with lock:
        items = _inspect_queue(queue)
        remaining: list[MessageTask] = []

        for i, task in enumerate(items):
            if not _can_merge_tasks(first, task):
                # Can't merge, keep this and all remaining items
                remaining = items[i:]
                break

            # Check length before merging
            task_length = sum(len(p) for p in task.parts)
            if current_length + task_length > MERGE_MAX_LENGTH:
                # Too long, stop merging
                remaining = items[i:]
                break

            merged_parts.extend(task.parts)
            merged_receipts.extend(task.receipts)
            current_length += task_length
            merge_count += 1

        # Put remaining items back into the queue
        for item in remaining:
            queue.put_nowait(item)
            # Compensate: this item was already counted when first enqueued,
            # put_nowait adds a duplicate count that must be removed
            queue.task_done()

    if merge_count == 0:
        return first, 0

    return (
        MessageTask(
            task_type="content",
            window_id=first.window_id,
            parts=merged_parts,
            tool_use_id=first.tool_use_id,
            content_type=first.content_type,
            thread_id=first.thread_id,
            receipts=[*first.receipts, *merged_receipts],
            created_at=first.created_at,
        ),
        merge_count,
    )


def _note_flood_control(user_id: int, exc: RetryAfter) -> int:
    """Return how long to wait; a long ban also pauses the user's other topics."""
    retry_secs = (
        exc.retry_after
        if isinstance(exc.retry_after, int)
        else int(exc.retry_after.total_seconds())
    )
    if retry_secs > FLOOD_CONTROL_MAX_WAIT:
        _flood_until[user_id] = max(
            _flood_until.get(user_id, 0.0), time.monotonic() + retry_secs
        )
    return retry_secs


def _is_flood_controlled(user_id: int) -> bool:
    """Return True during a ban. Forgets a ban only once it has expired."""
    flood_end = _flood_until.get(user_id)
    if flood_end is None:
        return False
    if flood_end > time.monotonic():
        return True
    _flood_until.pop(user_id, None)
    logger.info("Flood control lifted for user %d", user_id)
    return False


async def _process_content_with_retry(
    bot: Bot, user_id: int, task: MessageTask
) -> None:
    """Send a content task, waiting out RetryAfter (flood control).

    Content is actual Claude output — unlike ephemeral status updates it must
    not be dropped just because a 429 bubbled past AIORateLimiter's retries.
    Telegram refused the message, so waiting and sending it again is safe, and
    _process_content_task continues with the parts that are left.
    """
    while True:
        try:
            await _process_content_task(bot, user_id, task)
            return
        except RetryAfter as e:
            retry_secs = _note_flood_control(user_id, e)
            logger.warning(
                "Flood control for user %d: retrying content in %ds",
                user_id,
                retry_secs,
            )
            await asyncio.sleep(retry_secs)


def _is_prompt_buried(key: TopicKey) -> bool:
    """Whether newer output was posted below the topic's prompt message."""
    msg_id = get_interactive_msg_id(key[0], key[1] or None)
    return msg_id is not None and _buried_prompts.get(key) == msg_id


def _note_new_message(key: TopicKey) -> None:
    """Remember that a prompt message is no longer the last one in the topic."""
    msg_id = get_interactive_msg_id(key[0], key[1] or None)
    if msg_id is not None:
        _buried_prompts[key] = msg_id


async def _show_prompt(bot: Bot, key: TopicKey, window_id: str) -> bool:
    """Show the prompt that is on screen now, below the output already sent."""
    async with _prompt_locks.setdefault(key, asyncio.Lock()):
        _direct_prompts.discard(key)
        return await handle_interactive_ui(
            bot, key[0], window_id, key[1] or None, below=_is_prompt_buried(key)
        )


def _show_prompt_now(bot: Bot, key: TopicKey, window_id: str) -> None:
    """Show the prompt without waiting for the topic's queue."""
    if key not in _direct_prompts:
        _direct_prompts.add(key)
        run_in_background(_show_prompt(bot, key, window_id), "Show prompt")


async def _process_prompt_task(bot: Bot, user_id: int, task: MessageTask) -> None:
    """Show the prompt on screen, or send the fallback when there is none.

    The pane is captured now, not when the task was queued, so a prompt that
    was answered in the meantime is not shown.

    While the connection is down, a task with a fallback stays here until the
    prompt is shown or gone from the screen. Otherwise a question answered in
    the terminal during that time would never reach the topic.
    """
    key = (user_id, task.thread_id or 0)
    fallback = task.fallback
    if fallback:
        await asyncio.sleep(PROMPT_RENDER_DELAY)
    while not await _show_prompt(bot, key, task.window_id or ""):
        retry_at = prompt_retry_at(user_id, task.thread_id)
        if not fallback or not fallback.parts:
            return  # After a failure the status poller tries again
        if retry_at is None or is_prompt_refused(user_id, task.thread_id):
            await _process_content_with_retry(bot, user_id, fallback)
            return
        # The status poller resets retry_at when the prompt leaves the screen
        while retry_at is not None and (left := retry_at - time.monotonic()) > 0:
            await asyncio.sleep(min(left, 1.0))
            retry_at = prompt_retry_at(user_id, task.thread_id)


async def _process_task(
    bot: Bot, key: TopicKey, queue: asyncio.Queue[MessageTask], task: MessageTask
) -> None:
    """Process one task. RetryAfter is raised only for status messages."""
    user_id = key[0]
    if task.task_type in ("status_update", "status_clear"):
        if _is_flood_controlled(user_id):
            return  # Status is ephemeral — safe to drop
        if task.task_type == "status_clear":
            _do_clear_status_message(bot, *key)
        elif queue.empty():  # Otherwise output or a newer status follows
            await _process_status_update_task(bot, user_id, task)
        return

    superseded = False
    if task.task_type == "prompt":
        superseded = _queued_prompts.get(key) is not task
        if not superseded:
            del _queued_prompts[key]

    # This is actual Claude output — wait until the ban is over
    while _is_flood_controlled(user_id):
        await asyncio.sleep(max(0.0, _flood_until[user_id] - time.monotonic()))

    try:
        if task.task_type == "prompt":
            # A newer prompt task follows, but only this one has its fallback
            if not superseded or task.fallback:
                await _process_prompt_task(bot, user_id, task)
        else:
            task, merge_count = await _merge_content_tasks(
                queue, task, _queue_locks[key]
            )
            if merge_count > 0:
                logger.debug("Merged %d tasks for topic %s", merge_count, key)
                for _ in range(merge_count):
                    queue.task_done()
            await _process_content_with_retry(bot, user_id, task)
    except Exception as e:
        logger.error("Error processing output for topic %s: %s", key, e)

    # The only place that releases receipts. Not reached when the worker is
    # cancelled, so output cut off by a shutdown is read again.
    for receipt in task.receipts:
        receipt.release()
    task.receipts = []
    waited = time.monotonic() - task.created_at
    if waited > LATE_OUTPUT_SECONDS and not task.undelivered:
        logger.warning("Output for topic %s arrived after %.0fs", key, waited)

    if task.task_type == "content":
        await _check_and_send_status(bot, user_id, task.window_id or "", task.thread_id)


async def _message_queue_worker(bot: Bot, key: TopicKey) -> None:
    """Process message tasks for a topic sequentially."""
    queue = _message_queues[key]
    logger.info("Message queue worker started for topic %s", key)

    while True:
        try:
            task = await queue.get()
            try:
                await _process_task(bot, key, queue, task)
                if queue.empty() and _is_prompt_buried(key):
                    window_id = get_interactive_window(key[0], key[1] or None)
                    await _show_prompt(bot, key, window_id or "")
            except RetryAfter as e:
                retry_secs = _note_flood_control(key[0], e)
                logger.warning("Flood control for topic %s: %ds", key, retry_secs)
                if retry_secs <= FLOOD_CONTROL_MAX_WAIT:
                    await asyncio.sleep(retry_secs)
            except Exception as e:
                logger.error("Error processing message task for topic %s: %s", key, e)
            finally:
                queue.task_done()
        except asyncio.CancelledError:
            logger.info("Message queue worker cancelled for topic %s", key)
            break
        except Exception as e:
            logger.error("Unexpected error in queue worker for topic %s: %s", key, e)


def _send_kwargs(thread_id: int | None) -> dict[str, Any]:
    """Build message_thread_id kwargs for bot.send_message()."""
    if thread_id is not None:
        return {"message_thread_id": thread_id}
    return {}


def output_policy(thread_id: int | None) -> dict[str, Any]:
    """Arguments for sending output the user can see nowhere else in Telegram.

    Wait long for an answer, outlast an outage, and limit the copies.
    """
    return {
        "retry_delays": CONTENT_RETRY_DELAYS,
        "max_unconfirmed": CONTENT_MAX_RESENDS,
        "keep_trying": True,
        "read_timeout": telegram_request.OUTPUT_READ_TIMEOUT,
        **_send_kwargs(thread_id),
    }


async def _edit_tool_message(
    bot: Bot, chat_id: int, skey: TopicKey, task: MessageTask
) -> bool:
    """Put a tool result into the message of its tool call.

    Returns False when there is no such message or it could not be edited; the
    caller then sends the result as a new message.
    """
    tkey = (task.tool_use_id or "", *skey)
    msg_id = _tool_msg_ids.get(tkey)
    if msg_id is None:
        return False
    _do_clear_status_message(bot, *skey)
    try:
        # Join all parts for editing (merged content goes together)
        await edit_with_fallback(
            bot.edit_message_text,
            "\n\n".join(task.parts),
            chat_id=chat_id,
            message_id=msg_id,
        )
    except RetryAfter:
        raise  # The ID stays recorded for the next attempt
    except Exception as e:
        _tool_msg_ids.pop(tkey, None)
        logger.warning(
            "Failed to edit tool message %d (%s), sending a new message", msg_id, e
        )
        if is_transient_network_error(e):
            # The edit may have been applied: avoid showing it twice
            await _delete_replaced_message(bot, chat_id, skey, msg_id)
        return False
    _tool_msg_ids.pop(tkey, None)
    return True


async def _process_content_task(bot: Bot, user_id: int, task: MessageTask) -> None:
    """Deliver what is left of a content task.

    Parts and images are removed from the task as soon as they are delivered
    or given up. After RetryAfter the task can therefore be processed again
    without repeating what already arrived.
    """
    wid = task.window_id or ""
    tid = task.thread_id or 0
    skey = (user_id, tid)
    chat_id = session_manager.resolve_chat_id(user_id, task.thread_id)
    policy = output_policy(task.thread_id)

    # 1. A tool result replaces the text of its tool call
    if task.parts and task.content_type == "tool_result" and task.tool_use_id:
        if await _edit_tool_message(bot, chat_id, skey, task):
            task.parts.clear()

    # 2. Send the parts; an existing status message becomes the first one
    while task.parts:
        part = task.parts[0]
        msg_id = await _convert_status_to_content(bot, user_id, tid, wid, part)
        if msg_id is None:
            sent = await send_with_fallback(bot, chat_id, part, **policy)
            msg_id = sent.message_id if sent else None
            _note_new_message(skey)  # Also after a failure: it may have arrived
        task.parts.pop(0)
        if msg_id is None:
            task.undelivered = True
            logger.error(
                "Dropped content for window %s (thread %s, %d chars)",
                wid,
                task.thread_id,
                len(part),
            )
        elif task.tool_use_id and task.content_type == "tool_use":
            # Remember the message, the tool result is edited into it later
            _tool_msg_ids[(task.tool_use_id, user_id, tid)] = msg_id

    # Replaced messages that could not be deleted earlier. After a drop they are
    # left alone, because they may hold the only copy of the content.
    for old_id in _undeleted_msg_ids.pop(skey, []):
        if not task.undelivered:
            delete_in_background(bot, chat_id, old_id)

    # 3. Send images if present (from tool_result with base64 image blocks)
    if task.image_data:
        logger.info(
            "Sending %d image(s) in thread %s", len(task.image_data), task.thread_id
        )
        if not await send_photo(bot, chat_id, task.image_data, **policy):
            task.undelivered = True
        _note_new_message(skey)
        task.image_data = None

    # 4. Tell the user when something is missing
    await _update_undelivered_notice(bot, chat_id, skey, task.undelivered)


async def _update_undelivered_notice(
    bot: Bot, chat_id: int, skey: TopicKey, undelivered: bool
) -> None:
    """Post one notice per run of undelivered output.

    If the notice itself cannot be sent, the next output of the topic tries
    again.
    """
    if undelivered:
        _undelivered_notices.setdefault(skey, False)
    else:
        _status_paused_until.pop(skey, None)  # The connection works again
    posted = _undelivered_notices.get(skey)
    if posted is None:
        return
    if not posted:
        try:
            await send_or_raise(
                bot,
                chat_id,
                UNDELIVERED_NOTICE,
                max_unconfirmed=0,
                **_send_kwargs(skey[1] or None),
            )
            posted = True
        except RetryAfter:
            raise
        except Exception as e:
            # Repeat it only if Telegram certainly does not have it, and not
            # after a refusal, which would be the same next time
            posted = (
                not is_transient_network_error(e)
                or telegram_request.failure_kind(e) == "unconfirmed"
            )
            logger.warning("Could not post the undelivered notice: %s", e)
        _undelivered_notices[skey] = posted
    if posted and not undelivered:
        del _undelivered_notices[skey]


async def _delete_replaced_message(
    bot: Bot, chat_id: int, skey: tuple[int, int], msg_id: int
) -> None:
    """Delete a message whose content is about to be sent as a new message.

    Best effort: after a network error the delete is tried once more when the
    new message has been sent.
    """
    try:
        await bot.delete_message(chat_id=chat_id, message_id=msg_id)
    except Exception as e:
        logger.debug(f"Failed to delete replaced message {msg_id}: {e}")
        if is_transient_network_error(e):
            _undeleted_msg_ids.setdefault(skey, []).append(msg_id)


async def _convert_status_to_content(
    bot: Bot,
    user_id: int,
    thread_id_or_0: int,
    window_id: str,
    content_text: str,
) -> int | None:
    """Convert status message to content message by editing it.

    Returns the message_id if converted successfully. Returns None when there
    is nothing to convert or the edit failed; the caller then sends the
    content as a new message.
    """
    skey = (user_id, thread_id_or_0)
    info = _status_msg_info.pop(skey, None)
    if not info:
        return None

    msg_id, stored_wid, last_text = info
    chat_id = session_manager.resolve_chat_id(user_id, thread_id_or_0 or None)
    if stored_wid != window_id or last_text == UNKNOWN_TEXT:
        # Another window's status, or one that a late status edit could still
        # overwrite: delete it instead of putting content there
        delete_in_background(bot, chat_id, msg_id)
        return None

    # Edit status message to show content
    try:
        await edit_with_fallback(
            bot.edit_message_text,
            content_text,
            chat_id=chat_id,
            message_id=msg_id,
        )
        return msg_id
    except RetryAfter:
        _status_msg_info.setdefault(skey, info)  # For the next attempt
        raise
    except Exception as e:
        logger.warning(
            "Failed to convert status message %d to content (%s), "
            "sending a new message",
            msg_id,
            e,
        )
        # The status is outdated, and after a timeout it may already show the
        # content, so remove it before the caller sends the new message.
        await _delete_replaced_message(bot, chat_id, skey, msg_id)
        return None


async def _process_status_update_task(
    bot: Bot, user_id: int, task: MessageTask
) -> None:
    """Process a status update task."""
    wid = task.window_id or ""
    tid = task.thread_id or 0
    chat_id = session_manager.resolve_chat_id(user_id, task.thread_id)
    skey = (user_id, tid)
    status_text = task.text or ""

    if not status_text:
        # No status text means clear status
        _do_clear_status_message(bot, user_id, tid)
        return

    current_info = _status_msg_info.get(skey)

    if current_info:
        msg_id, stored_wid, last_text = current_info

        if stored_wid != wid:
            # Window changed - delete old and send new
            _do_clear_status_message(bot, user_id, tid)
            await _do_send_status_message(bot, user_id, tid, wid, status_text)
        elif status_text == last_text:
            # Same content, skip edit
            return
        else:
            # Same window, text changed - edit in place
            try:
                # One attempt only: content waits in the same queue, and the
                # next poll brings a newer status anyway.
                await edit_with_fallback(
                    bot.edit_message_text,
                    status_text,
                    retry_delays=(),
                    chat_id=chat_id,
                    message_id=msg_id,
                )
                _status_msg_info[skey] = (msg_id, wid, status_text)
            except RetryAfter:
                raise
            except Exception as e:
                if is_transient_network_error(e):
                    # Keep tracking the message, so a later status update edits
                    # it again.
                    logger.warning("Failed to edit status message %d: %s", msg_id, e)
                    if telegram_request.failure_kind(e) == "unconfirmed":
                        _status_msg_info[skey] = (msg_id, wid, UNKNOWN_TEXT)
                    return
                logger.debug(f"Failed to edit status message: {e}")
                _status_msg_info.pop(skey, None)
                await _do_send_status_message(bot, user_id, tid, wid, status_text)
    else:
        # No existing status message, send new
        await _do_send_status_message(bot, user_id, tid, wid, status_text)


async def _do_send_status_message(
    bot: Bot,
    user_id: int,
    thread_id_or_0: int,
    window_id: str,
    text: str,
) -> None:
    """Send a new status message and track it (internal, called from worker)."""
    skey = (user_id, thread_id_or_0)
    thread_id: int | None = thread_id_or_0 if thread_id_or_0 != 0 else None
    chat_id = session_manager.resolve_chat_id(user_id, thread_id)
    if _status_paused_until.get(skey, 0.0) > time.monotonic():
        return
    # Safety net: delete any orphaned status message before sending a new one.
    # This catches edge cases where tracking was cleared without deleting the message.
    old = _status_msg_info.pop(skey, None)
    if old:
        delete_in_background(bot, chat_id, old[0])
    # One attempt only: the next poll brings a newer status anyway
    sent = await send_with_fallback(
        bot, chat_id, text, retry_delays=(), **_send_kwargs(thread_id)
    )
    if sent:
        _status_msg_info[skey] = (sent.message_id, window_id, text)
        _status_paused_until.pop(skey, None)
    else:
        _status_paused_until[skey] = time.monotonic() + STATUS_FAILURE_PAUSE


def _do_clear_status_message(
    bot: Bot,
    user_id: int,
    thread_id_or_0: int = 0,
) -> None:
    """Delete the status message for a topic (internal, called from worker)."""
    info = _status_msg_info.pop((user_id, thread_id_or_0), None)
    if info:
        chat_id = session_manager.resolve_chat_id(user_id, thread_id_or_0 or None)
        delete_in_background(bot, chat_id, info[0])


async def _check_and_send_status(
    bot: Bot,
    user_id: int,
    window_id: str,
    thread_id: int | None = None,
) -> None:
    """Check terminal for status line and send status message if present."""
    # Skip if there are more messages pending in the queue
    queue = get_message_queue(user_id, thread_id)
    if queue and not queue.empty():
        return
    w = await tmux_manager.find_window_by_id(window_id)
    if not w:
        return

    pane_text = await tmux_manager.capture_pane(w.window_id)
    if not pane_text:
        return

    tid = thread_id or 0
    status_line = parse_status_line(pane_text)
    if status_line:
        await _do_send_status_message(bot, user_id, tid, window_id, status_line)


async def enqueue_content_message(
    bot: Bot,
    user_id: int,
    window_id: str,
    parts: list[str],
    tool_use_id: str | None = None,
    content_type: str = "text",
    text: str | None = None,
    thread_id: int | None = None,
    image_data: list[tuple[str, bytes]] | None = None,
    receipt: DeliveryReceipt | None = None,
) -> None:
    """Enqueue a content message task.

    receipt is retained until the output is delivered or given up.
    """
    logger.debug(
        "Enqueue content: user=%d, window_id=%s, content_type=%s",
        user_id,
        window_id,
        content_type,
    )
    queue = get_or_create_queue(bot, user_id, thread_id)

    task = MessageTask(
        task_type="content",
        text=text,
        window_id=window_id,
        parts=parts,
        tool_use_id=tool_use_id,
        content_type=content_type,
        thread_id=thread_id,
        image_data=image_data,
        receipts=[receipt.retain()] if receipt else [],
    )
    queue.put_nowait(task)


def is_prompt_pending(user_id: int, thread_id: int | None = None) -> bool:
    """Return True while a prompt of this topic is queued or being sent."""
    key = (user_id, thread_id or 0)
    lock = _prompt_locks.get(key)
    return (
        key in _queued_prompts
        or key in _direct_prompts
        or (lock is not None and lock.locked())
    )


def show_overdue_prompt(
    bot: Bot, user_id: int, window_id: str, thread_id: int | None = None
) -> None:
    """Show a prompt that waited PROMPT_MAX_WAIT for the output queued before it.

    Its task stays queued and moves the prompt below that output later.
    """
    key = (user_id, thread_id or 0)
    task = _queued_prompts.get(key)
    lock = _prompt_locks.get(key)
    if (
        task is None
        or time.monotonic() - task.created_at < PROMPT_MAX_WAIT
        or (lock is not None and lock.locked())
        or _is_flood_controlled(user_id)
    ):
        return
    logger.info("Prompt for topic %s overtakes output that is not confirmed", key)
    _show_prompt_now(bot, key, window_id)


def enqueue_prompt(
    bot: Bot,
    user_id: int,
    window_id: str,
    thread_id: int | None = None,
    fallback: MessageTask | None = None,
    receipt: DeliveryReceipt | None = None,
) -> None:
    """Show the window's interactive UI, after the output queued before it.

    One queued prompt per topic is enough, because it shows whatever is on
    screen when its turn comes. A prompt with a fallback is always queued: the
    fallback must not get lost, and the prompt has to follow the output that
    led to it, so it replaces one that is waiting further ahead.

    A prompt that already has a message is updated at once, for example after a
    button was pressed: its place in the topic does not depend on the queue.
    """
    key = (user_id, thread_id or 0)
    if fallback is None:
        if get_interactive_msg_id(
            user_id, thread_id
        ) is not None and not _is_flood_controlled(user_id):
            _show_prompt_now(bot, key, window_id)
            return
        if key in _queued_prompts:
            return
    task = MessageTask(
        task_type="prompt",
        window_id=window_id,
        thread_id=thread_id,
        fallback=fallback,
        receipts=[receipt.retain()] if receipt else [],
    )
    _queued_prompts[key] = task
    get_or_create_queue(bot, user_id, thread_id).put_nowait(task)


async def enqueue_status_update(
    bot: Bot,
    user_id: int,
    window_id: str,
    status_text: str | None,
    thread_id: int | None = None,
) -> None:
    """Enqueue status update.

    Skipped if the text is unchanged, if only the counters of a running status
    changed within STATUS_REFRESH_INTERVAL, or during flood control.
    """
    # Don't enqueue during flood control — they'd just be dropped
    if _is_flood_controlled(user_id):
        return

    tid = thread_id or 0

    # Deduplicate: skip if text matches what's already displayed
    if status_text:
        skey = (user_id, tid)
        now = time.monotonic()
        info = _status_msg_info.get(skey)
        if info and info[1] == window_id:
            if info[2] == status_text:
                return
            # "Working… (3s · ↓ 10 tokens)": only the part in parentheses moves
            same_activity = info[2] == UNKNOWN_TEXT or (
                info[2].split(" (")[0] == status_text.split(" (")[0]
            )
            refreshed_at = _status_refreshed_at.get(skey, 0.0)
            if same_activity and now - refreshed_at < STATUS_REFRESH_INTERVAL:
                return
        _status_refreshed_at[skey] = now

    queue = get_or_create_queue(bot, user_id, thread_id)

    if status_text:
        task = MessageTask(
            task_type="status_update",
            text=status_text,
            window_id=window_id,
            thread_id=thread_id,
        )
    else:
        task = MessageTask(task_type="status_clear", thread_id=thread_id)

    queue.put_nowait(task)


def clear_status_msg_info(user_id: int, thread_id: int | None = None) -> None:
    """Clear status message tracking for a user (and optionally a specific thread)."""
    skey = (user_id, thread_id or 0)
    _status_msg_info.pop(skey, None)
    _status_refreshed_at.pop(skey, None)
    _status_paused_until.pop(skey, None)


def clear_tool_msg_ids_for_topic(user_id: int, thread_id: int | None = None) -> None:
    """Clear tool message ID tracking for a specific topic.

    Removes all entries in _tool_msg_ids that match the given user and thread.
    """
    tid = thread_id or 0
    # Find and remove all matching keys
    keys_to_remove = [
        key for key in _tool_msg_ids if key[1] == user_id and key[2] == tid
    ]
    for key in keys_to_remove:
        _tool_msg_ids.pop(key, None)


async def drain_queues(timeout: float) -> None:
    """Give the workers some time to send what is still queued."""
    queues = list(_message_queues.values())
    if not queues:
        return
    try:
        await asyncio.wait_for(
            asyncio.gather(*(queue.join() for queue in queues)), timeout
        )
    except TimeoutError:
        logger.warning(
            "Stopping with unsent output; it is read again at the next start"
        )


async def shutdown_workers() -> None:
    """Stop all queue workers (called during bot shutdown)."""
    for _, worker in list(_queue_workers.items()):
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
    _queue_workers.clear()
    _message_queues.clear()
    _queue_locks.clear()
    _queued_prompts.clear()
    _prompt_locks.clear()
    _direct_prompts.clear()
    _buried_prompts.clear()
    logger.info("Message queue workers stopped")
