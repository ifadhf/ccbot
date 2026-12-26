"""Tests for message_queue — Claude output must outlast a connection outage."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from telegram.error import BadRequest, RetryAfter, TimedOut

import ccbot.handlers.interactive_ui as ui
import ccbot.handlers.message_queue as mq
import ccbot.handlers.message_sender as sender
from ccbot.monitor_state import MonitorState, TrackedSession

USER_ID = 111
THREAD_ID = 42


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sender, "NETWORK_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(mq, "CONTENT_RETRY_DELAYS", (0.0,) * 6)
    monkeypatch.setattr(mq, "_message_queues", {})
    monkeypatch.setattr(mq, "_status_msg_info", {})
    monkeypatch.setattr(mq, "_tool_msg_ids", {})
    monkeypatch.setattr(mq, "_undeleted_msg_ids", {})
    for name in (
        "_queue_workers",
        "_queue_locks",
        "_queued_prompts",
        "_undelivered_notices",
        "_status_paused_until",
        "_flood_until",
    ):
        monkeypatch.setattr(mq, name, {})
    monkeypatch.setattr(
        mq.session_manager, "resolve_chat_id", lambda user_id, thread_id: -100
    )
    monkeypatch.setattr(
        mq.tmux_manager, "find_window_by_id", AsyncMock(return_value=None)
    )


def not_sent() -> TimedOut:
    """A failure as python-telegram-bot raises it when no connection was made."""
    error = TimedOut()
    error.__cause__ = httpx.ConnectTimeout("")
    return error


def _texts(bot: AsyncMock) -> list[str]:
    """The text of every send attempt."""
    texts = [c.kwargs["text"].strip() for c in bot.send_message.await_args_list]
    return ["notice" if "/history" in text else text for text in texts]


def _content(text: str) -> mq.MessageTask:
    return mq.MessageTask(
        task_type="content", window_id="@1", parts=[text], thread_id=THREAD_ID
    )


async def test_content_keeps_retrying_past_the_short_schedule() -> None:
    sent = MagicMock(message_id=7)
    bot = AsyncMock()
    bot.send_message.side_effect = [not_sent()] * 20 + [sent]
    await mq._process_content_task(bot, USER_ID, _content("done"))
    assert bot.send_message.await_count == 21
    assert bot.send_message.await_args.kwargs["message_thread_id"] == THREAD_ID


async def test_unconfirmed_content_is_limited_to_three_copies_and_one_notice(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = TimedOut()
    with caplog.at_level(logging.ERROR, logger=mq.__name__):
        await mq._process_content_task(bot, USER_ID, _content("done"))
        await mq._process_content_task(bot, USER_ID, _content("more"))
    assert _texts(bot) == ["done"] * 3 + ["notice"] + ["more"] * 3
    assert "Dropped content for window @1" in caplog.text

    # After a message that arrived, a new problem is reported again
    bot.send_message.side_effect = None
    await mq._process_content_task(bot, USER_ID, _content("fine"))
    bot.send_message.side_effect = TimedOut()
    await mq._process_content_task(bot, USER_ID, _content("bad"))
    assert _texts(bot)[7:] == ["fine"] + ["bad"] * 3 + ["notice"]


async def test_notice_that_could_not_be_sent_follows_the_next_output() -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = [TimedOut()] * 3 + [not_sent()] * 3
    await mq._process_content_task(bot, USER_ID, _content("lost"))
    bot.send_message.side_effect = None
    await mq._process_content_task(bot, USER_ID, _content("fine"))
    await mq._process_content_task(bot, USER_ID, _content("also"))
    assert _texts(bot)[6:] == ["fine", "notice", "also"]


async def test_flood_control_does_not_repeat_delivered_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mq.asyncio, "sleep", AsyncMock())
    bot = AsyncMock()
    sent = MagicMock(message_id=7)
    bot.send_message.side_effect = [sent, *[RetryAfter(20)] * 5, sent]
    bot.send_photo.side_effect = [RetryAfter(20), sent]
    task = _content("one")
    task.parts.append("two")
    task.image_data = [("image/png", b"x")]
    await mq._process_content_with_retry(bot, USER_ID, task)
    assert _texts(bot) == ["one"] + ["two"] * 6
    assert bot.send_photo.await_count == 2


async def test_status_message_is_sent_once_and_then_pauses() -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = TimedOut()
    for _ in range(3):
        await mq._do_send_status_message(bot, USER_ID, THREAD_ID, "@1", "Working")
    assert bot.send_message.await_count == 1
    assert (USER_ID, THREAD_ID) not in mq._status_msg_info


SKEY = (USER_ID, THREAD_ID)
STATUS_ID = 5
TOOL_ID = 6
NEW_ID = 7
NOT_MODIFIED = BadRequest("Message is not modified: same content")
REJECTED = BadRequest("Can't parse entities: can't find end of bold entity")
GONE = BadRequest("Message to edit not found")


def _editing_bot(*outcomes: object) -> AsyncMock:
    bot = AsyncMock()
    bot.edit_message_text.side_effect = list(outcomes)
    bot.send_message.return_value = MagicMock(message_id=NEW_ID)
    return bot


def _formatted(mock: AsyncMock) -> list[bool]:
    """For each call, whether it asked Telegram for MarkdownV2."""
    return [
        c.kwargs.get("parse_mode") == sender.PARSE_MODE for c in mock.await_args_list
    ]


def _deleted(bot: AsyncMock) -> list[int]:
    return [c.kwargs["message_id"] for c in bot.delete_message.await_args_list]


@pytest.fixture(params=["status", "tool_result"])
def edited(request: pytest.FixtureRequest) -> tuple[mq.MessageTask, int]:
    """A content task delivered by editing a message, and that message's ID."""
    task = _content("**done**")
    if request.param == "status":
        mq._status_msg_info[SKEY] = (STATUS_ID, "@1", "Working")
        return task, STATUS_ID
    task.content_type = "tool_result"
    task.tool_use_id = "t1"
    mq._tool_msg_ids[("t1", USER_ID, THREAD_ID)] = TOOL_ID
    return task, TOOL_ID


@pytest.mark.parametrize(
    ("outcomes", "formatted"),
    [
        pytest.param([TimedOut(), True], [True, True], id="timeout-then-success"),
        pytest.param(
            [TimedOut(), NOT_MODIFIED], [True, True], id="timeout-then-not-modified"
        ),
        pytest.param([REJECTED, True], [True, False], id="rejected"),
    ],
)
async def test_content_edit_uses_plain_text_only_when_rejected(
    edited: tuple[mq.MessageTask, int], outcomes: list[object], formatted: list[bool]
) -> None:
    task, msg_id = edited
    bot = _editing_bot(*outcomes)
    await mq._process_content_task(bot, USER_ID, task)
    assert _formatted(bot.edit_message_text) == formatted
    assert bot.edit_message_text.await_args.kwargs["message_id"] == msg_id
    bot.send_message.assert_not_awaited()
    bot.delete_message.assert_not_awaited()


async def test_content_edit_that_keeps_timing_out_is_replaced_by_a_formatted_message(
    edited: tuple[mq.MessageTask, int],
) -> None:
    task, msg_id = edited
    bot = _editing_bot(*[TimedOut()] * 3)
    await mq._process_content_task(bot, USER_ID, task)
    assert _formatted(bot.edit_message_text) == [True] * 3
    assert _deleted(bot) == [msg_id]
    assert _formatted(bot.send_message) == [True]


async def test_replaced_message_is_deleted_once_the_connection_is_back(
    edited: tuple[mq.MessageTask, int],
) -> None:
    task, msg_id = edited
    bot = _editing_bot(*[TimedOut()] * 3)
    bot.delete_message.side_effect = [TimedOut(), True]
    await mq._process_content_task(bot, USER_ID, task)
    await sender.wait_background(1)
    assert bot.send_message.await_count == 1
    assert _deleted(bot) == [msg_id, msg_id]
    assert not mq._undeleted_msg_ids


async def test_replaced_message_is_kept_when_the_new_one_was_not_sent(
    edited: tuple[mq.MessageTask, int],
) -> None:
    task, msg_id = edited
    bot = AsyncMock()
    for method in (bot.edit_message_text, bot.delete_message, bot.send_message):
        method.side_effect = TimedOut()
    await mq._process_content_task(bot, USER_ID, task)
    await sender.wait_background(1)
    assert _deleted(bot) == [msg_id]
    assert not mq._undeleted_msg_ids


async def test_content_is_sent_formatted_when_the_edited_message_is_gone(
    edited: tuple[mq.MessageTask, int],
) -> None:
    task, _ = edited
    bot = _editing_bot(GONE)
    await mq._process_content_task(bot, USER_ID, task)
    assert _formatted(bot.edit_message_text) == [True]
    assert _formatted(bot.send_message) == [True]


async def test_flood_control_on_a_content_edit_is_raised(
    edited: tuple[mq.MessageTask, int],
) -> None:
    task, msg_id = edited
    bot = _editing_bot(RetryAfter(3), True)
    with pytest.raises(RetryAfter):
        await mq._process_content_task(bot, USER_ID, task)
    # The next attempt still knows which message to edit
    await mq._process_content_task(bot, USER_ID, task)
    assert bot.edit_message_text.await_args.kwargs["message_id"] == msg_id
    bot.send_message.assert_not_awaited()


def _status_task(text: str) -> mq.MessageTask:
    return mq.MessageTask(
        task_type="status_update", window_id="@1", text=text, thread_id=THREAD_ID
    )


@pytest.mark.parametrize("timeout", [TimedOut(), None])
async def test_status_edit_timeout_keeps_the_message_for_the_next_update(
    timeout: TimedOut | None,
) -> None:
    mq._status_msg_info[SKEY] = (STATUS_ID, "@1", "Reading")
    bot = _editing_bot(timeout or not_sent(), NOT_MODIFIED)
    await mq._process_status_update_task(bot, USER_ID, _status_task("Writing"))
    assert _formatted(bot.edit_message_text) == [True]
    # An edit that may have been applied leaves the shown text unknown
    shown = mq.UNKNOWN_TEXT if timeout else "Reading"
    assert mq._status_msg_info[SKEY] == (STATUS_ID, "@1", shown)

    await mq._process_status_update_task(bot, USER_ID, _status_task("Writing"))
    assert _formatted(bot.edit_message_text) == [True, True]
    assert mq._status_msg_info[SKEY] == (STATUS_ID, "@1", "Writing")
    bot.send_message.assert_not_awaited()


async def test_content_does_not_reuse_a_status_that_can_still_change() -> None:
    mq._status_msg_info[SKEY] = (STATUS_ID, "@1", mq.UNKNOWN_TEXT)
    bot = _editing_bot()
    await mq._process_content_task(bot, USER_ID, _content("answer"))
    await sender.wait_background(1)
    bot.edit_message_text.assert_not_awaited()
    assert _texts(bot) == ["answer"]
    assert _deleted(bot) == [STATUS_ID]


async def test_status_edit_uses_plain_text_when_rejected() -> None:
    mq._status_msg_info[SKEY] = (STATUS_ID, "@1", "Reading")
    bot = _editing_bot(REJECTED, True)
    await mq._process_status_update_task(bot, USER_ID, _status_task("Writing"))
    assert _formatted(bot.edit_message_text) == [True, False]
    assert mq._status_msg_info[SKEY] == (STATUS_ID, "@1", "Writing")


async def test_status_is_sent_again_when_its_message_was_deleted() -> None:
    mq._status_msg_info[SKEY] = (STATUS_ID, "@1", "Reading")
    bot = _editing_bot(GONE)
    await mq._process_status_update_task(bot, USER_ID, _status_task("Writing"))
    assert bot.send_message.await_count == 1
    assert mq._status_msg_info[SKEY] == (NEW_ID, "@1", "Writing")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(mq.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(mq, "_status_refreshed_at", {})
    monkeypatch.setattr(
        mq, "get_or_create_queue", lambda bot, user_id, thread_id: _QUEUE
    )
    while not _QUEUE.empty():
        _QUEUE.get_nowait()
    return now


_QUEUE: asyncio.Queue[mq.MessageTask] = asyncio.Queue()


async def _status(text: str) -> bool:
    """Offer a status like the poller does; return whether it was queued."""
    await mq.enqueue_status_update(AsyncMock(), USER_ID, "@1", text, THREAD_ID)
    if _QUEUE.empty():
        return False
    _QUEUE.get_nowait()
    mq._status_msg_info[(USER_ID, THREAD_ID)] = (5, "@1", text)
    return True


async def test_running_timer_refreshes_only_every_interval(clock: list[float]) -> None:
    assert await _status("Working… (1s · ↓ 10 tokens)")
    clock[0] += 1
    assert not await _status("Working… (2s · ↓ 20 tokens)")
    clock[0] += mq.STATUS_REFRESH_INTERVAL
    assert await _status("Working… (32s · ↓ 90 tokens)")


async def test_new_activity_and_finished_line_are_sent_at_once(
    clock: list[float],
) -> None:
    assert await _status("Working… (1s · ↓ 10 tokens)")
    assert await _status("Running tests… (2s · ↓ 20 tokens)")
    assert await _status("Worked for 3s · done 23.03")
    assert not await _status("Worked for 3s · done 23.03")


async def test_status_is_sent_again_after_the_message_is_gone(
    clock: list[float],
) -> None:
    assert await _status("Working… (1s · ↓ 10 tokens)")
    mq._status_msg_info.clear()
    assert await _status("Working… (2s · ↓ 20 tokens)")


async def test_unknown_status_text_keeps_the_refresh_interval(
    clock: list[float],
) -> None:
    assert await _status("Working… (1s · ↓ 10 tokens)")
    mq._status_msg_info[SKEY] = (STATUS_ID, "@1", mq.UNKNOWN_TEXT)
    clock[0] += 1
    assert not await _status("Working… (2s · ↓ 20 tokens)")
    clock[0] += mq.STATUS_REFRESH_INTERVAL
    assert await _status("Working… (32s · ↓ 90 tokens)")


# --- One queue per topic ---


@pytest.fixture
async def workers() -> AsyncIterator[None]:
    yield
    await mq.shutdown_workers()
    await sender.wait_background(0)


def _hanging_topic_bot(hanging_thread: int) -> AsyncMock:
    """A bot whose sends to one topic never return."""
    bot = AsyncMock()

    async def send(message_thread_id: int, **_: object) -> MagicMock:
        if message_thread_id == hanging_thread:
            await asyncio.Event().wait()
        return MagicMock(message_id=NEW_ID)

    bot.send_message.side_effect = send
    return bot


@pytest.mark.usefixtures("workers")
async def test_hanging_topic_does_not_hold_back_another_topic() -> None:
    bot = _hanging_topic_bot(1)
    for thread_id in (1, 2):
        await mq.enqueue_content_message(
            bot, USER_ID, "@1", ["hi"], thread_id=thread_id
        )
    queue = mq.get_message_queue(USER_ID, 2)
    assert queue is not None
    await asyncio.wait_for(queue.join(), 1)


@pytest.mark.usefixtures("workers")
async def test_only_the_newest_status_is_sent() -> None:
    bot = AsyncMock()
    for n in range(5):
        await mq.enqueue_status_update(bot, USER_ID, "@1", f"Step {n}", THREAD_ID)
    await mq.drain_queues(1)
    assert _texts(bot) == ["Step 4"]


@pytest.fixture
def prompt(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Stands in for handle_interactive_ui; returns whether a prompt is shown."""
    show = AsyncMock(return_value=True)
    monkeypatch.setattr(mq, "handle_interactive_ui", show)
    monkeypatch.setattr(mq, "PROMPT_RENDER_DELAY", 0)
    return show


@pytest.mark.usefixtures("workers")
async def test_prompt_follows_the_output_queued_before_it(prompt: AsyncMock) -> None:
    order: list[str] = []
    bot = AsyncMock()

    async def send(text: str, **_: object) -> MagicMock:
        order.append(text.strip())
        return MagicMock(message_id=NEW_ID)

    async def show(*_: object, **__: object) -> bool:
        order.append("prompt")
        return True

    bot.send_message.side_effect = send
    prompt.side_effect = show
    # The poller saw the prompt before the monitor read the plan
    mq.enqueue_prompt(bot, USER_ID, "@1", THREAD_ID)
    await mq.enqueue_content_message(
        bot, USER_ID, "@1", ["the plan"], thread_id=THREAD_ID
    )
    mq.enqueue_prompt(bot, USER_ID, "@1", THREAD_ID, fallback=_content("question"))
    mq.enqueue_prompt(bot, USER_ID, "@1", THREAD_ID)
    await mq.drain_queues(1)
    assert order == ["the plan", "prompt"]


@pytest.mark.usefixtures("workers")
async def test_tool_text_is_sent_when_no_prompt_is_on_screen(
    prompt: AsyncMock,
) -> None:
    prompt.return_value = False
    bot = AsyncMock()
    mq.enqueue_prompt(bot, USER_ID, "@1", THREAD_ID, fallback=_content("question"))
    await mq.drain_queues(1)
    assert _texts(bot) == ["question"]
    assert not mq.is_prompt_pending(USER_ID, THREAD_ID)


@pytest.mark.usefixtures("workers")
async def test_tool_text_is_sent_when_telegram_refuses_the_prompt(
    prompt: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt.return_value = False
    refused = ui.PromptFailure(0, time.monotonic() + 60, refused=True)
    monkeypatch.setattr(ui, "_prompt_failures", {SKEY: refused})
    bot = AsyncMock()
    mq.enqueue_prompt(bot, USER_ID, "@1", THREAD_ID, fallback=_content("question"))
    await mq.drain_queues(1)
    assert _texts(bot) == ["question"]


# --- Delivery receipts ---


def _saved_offset(state: MonitorState) -> int:
    state.save()
    saved = json.loads(state.state_file.read_text())
    return saved["tracked_sessions"]["s"]["last_byte_offset"]


@pytest.fixture
def state(tmp_path: Path) -> MonitorState:
    state = MonitorState(state_file=tmp_path / "monitor_state.json")
    state.update_session(TrackedSession("s", "/s.jsonl", 500))
    return state


async def _enqueue_with_receipts(bot: AsyncMock, state: MonitorState) -> None:
    """Queue output from two read batches the way the monitor does."""
    for offset in (100, 300):
        receipt = state.hold("s", offset)
        await mq.enqueue_content_message(
            bot, USER_ID, "@1", [f"from {offset}"], thread_id=1, receipt=receipt
        )
        receipt.release()


@pytest.mark.usefixtures("workers")
async def test_delivered_output_releases_every_merged_receipt(
    state: MonitorState,
) -> None:
    bot = AsyncMock()
    await _enqueue_with_receipts(bot, state)
    assert _saved_offset(state) == 100
    await mq.drain_queues(1)
    assert _texts(bot) == ["from 100", "from 300"]
    assert _saved_offset(state) == 500


@pytest.mark.usefixtures("workers")
async def test_output_cut_off_by_a_stop_is_read_again(state: MonitorState) -> None:
    await _enqueue_with_receipts(_hanging_topic_bot(1), state)
    await asyncio.sleep(0)
    await mq.drain_queues(0.01)
    await mq.shutdown_workers()
    assert _saved_offset(state) == 100


@pytest.mark.usefixtures("workers")
async def test_prompt_holds_its_receipt_until_it_is_shown(
    prompt: AsyncMock, state: MonitorState
) -> None:
    answered = asyncio.Event()

    async def show(*_: object, **__: object) -> bool:
        await answered.wait()
        return True

    prompt.side_effect = show
    receipt = state.hold("s", 100)
    mq.enqueue_prompt(AsyncMock(), USER_ID, "@1", THREAD_ID, receipt=receipt)
    receipt.release()
    await asyncio.sleep(0.01)
    assert _saved_offset(state) == 100
    answered.set()
    await mq.drain_queues(1)
    assert _saved_offset(state) == 500


@pytest.mark.usefixtures("workers")
async def test_output_given_up_with_a_notice_is_not_read_again(
    state: MonitorState,
) -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = TimedOut()
    await _enqueue_with_receipts(bot, state)
    await mq.drain_queues(1)
    assert _saved_offset(state) == 500
