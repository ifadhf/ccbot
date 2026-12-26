"""CCBot on a slow, hanging or broken connection to Telegram.

Runs the real bot code and python-telegram-bot against a Bot API server on
localhost (fake_bot_api.py). Only tmux is replaced. Timeouts and retry delays
are scaled down: a call times out after READ_TIMEOUT seconds here.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fake_bot_api import CHAT_ID, FakeBotApi, Reply
from telegram import Update
from telegram.ext import Application

import ccbot.bot as bot_module
import ccbot.handlers.interactive_ui as ui
import ccbot.handlers.message_queue as mq
import ccbot.handlers.message_sender as sender
import ccbot.handlers.status_polling as polling
import ccbot.telegram_request as telegram_request
from ccbot.config import config
from ccbot.handlers.callback_data import (
    CB_ASK_DOWN,
    CB_ASK_ENTER,
    CB_DIR_CONFIRM,
    CB_WIN_BIND,
)
from ccbot.session import SessionManager
from ccbot.session_monitor import NewMessage, SessionMonitor

OWNER, OTHER = 111, 222
READ_TIMEOUT = 0.3
# "At once" for a step that must not wait for Telegram. Far below the timeouts
# of the code before this was fixed (5s), but relaxed enough for a busy machine.
AT_ONCE = 1.0

HANG = Reply(delay=None)
LOST = Reply(delay=None, applied=False)

PROMPT_PANE = "  Do you want to proceed?\n  Some permission details\n  Esc to cancel\n"


async def until(condition: Callable[[], Any], timeout: float = AT_ONCE) -> None:
    """Wait for a condition, or fail."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "did not happen in time"
        await asyncio.sleep(0.005)


class Env:
    """The running bot, its fake server, and a record of tmux input."""

    def __init__(self, app: Application, api: FakeBotApi, sm: SessionManager) -> None:
        self.app = app
        self.api = api
        self.sm = sm
        self.typed: list[tuple[str, str]] = []  # (window_id, text or key)
        self.panes: dict[str, str] = {}
        self.captures: list[float] = []
        self._update_id = 0

    def bind(self, *topics: int, announced: bool = True) -> None:
        """Bind topic N to window @N, showing session sN. Topic 1 is General."""
        for n in topics:
            self.sm.bind_thread(CHAT_ID, n, f"@{n}", window_name=f"w{n}")
            self.sm.set_group_chat_id(CHAT_ID, n, CHAT_ID)
            self.sm.get_window_state(f"@{n}").session_id = f"s{n}"
            if announced:
                self.sm.claim_topic(CHAT_ID, n, OWNER, "o", "O")["announced"] = True

    def _message(self, topic: int, user_id: int) -> dict[str, Any]:
        self._update_id += 1
        return {
            "message_id": self._update_id,
            "date": 1,
            "message_thread_id": topic,
            "is_topic_message": True,
            "chat": {"id": CHAT_ID, "type": "supergroup", "is_forum": True},
            "from": {"id": user_id, "is_bot": False, "first_name": "U"},
        }

    def text(self, topic: int, text: str, user_id: int = OWNER) -> dict[str, Any]:
        message = self._message(topic, user_id) | {"text": text}
        if text.startswith("/"):
            message["entities"] = [
                {"type": "bot_command", "offset": 0, "length": len(text)}
            ]
        return {"update_id": self._update_id, "message": message}

    def button(self, topic: int, data: str, user_id: int = OWNER) -> dict[str, Any]:
        message = self._message(topic, user_id)
        return {
            "update_id": self._update_id,
            "callback_query": {
                "id": str(self._update_id),
                "chat_instance": "1",
                "data": data,
                "from": message["from"],
                "message": message,
            },
        }

    async def receive(self, *updates: dict[str, Any]) -> None:
        """Hand updates to the running application, like the updater does."""
        for update in updates:
            await self.app.update_queue.put(Update.de_json(update, self.app.bot))

    async def output(self, topic: int, text: str, **kwargs: Any) -> None:
        """Claude wrote something; what the session monitor calls."""
        message = NewMessage(f"s{topic}", text, True, **kwargs)
        await bot_module.handle_new_message(message, self.app.bot)


@pytest.fixture
async def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[Env]:
    for name, value in {
        "CONNECT_TIMEOUT": READ_TIMEOUT,
        "READ_TIMEOUT": READ_TIMEOUT,
        "OUTPUT_READ_TIMEOUT": READ_TIMEOUT,
        "GET_UPDATES_READ_TIMEOUT": READ_TIMEOUT,
    }.items():
        monkeypatch.setattr(telegram_request, name, value)
    monkeypatch.setattr(sender, "NETWORK_RETRY_DELAYS", (0.01, 0.02))
    monkeypatch.setattr(mq, "CONTENT_RETRY_DELAYS", (0.01, 0.02, 0.05))
    monkeypatch.setattr(mq, "PROMPT_RENDER_DELAY", 0, raising=False)
    for module, names in (
        (mq, ("_message_queues", "_queue_workers", "_queue_locks", "_tool_msg_ids")),
        (mq, ("_status_msg_info", "_status_refreshed_at", "_undeleted_msg_ids")),
        (mq, ("_undelivered_notices", "_status_paused_until", "_flood_until")),
        (mq, ("_queued_prompts", "_prompt_locks", "_buried_prompts")),
        (ui, ("_interactive_msgs", "_interactive_mode", "_prompt_failures")),
        (ui, ("_interactive_texts",)),
    ):
        for name in names:
            monkeypatch.setattr(module, name, {}, raising=False)

    for name, value in {
        "chat_scoped_topics": True,
        "topic_owner_lock": True,
        "session_recovery": False,
        "show_tool_calls": True,
        "allowed_users": {OWNER, OTHER},
        "state_file": tmp_path / "state.json",
        "session_map_file": tmp_path / "session_map.json",
        "telegram_bot_token": "1:dummy",
    }.items():
        monkeypatch.setattr(config, name, value)
    sm = SessionManager()
    for module in (bot_module, mq, ui, polling):
        monkeypatch.setattr(module, "session_manager", sm)

    api = FakeBotApi()
    await api.start()
    url = f"http://127.0.0.1:{api.port}"
    # Never go through a proxy configured on this machine
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(
        bot_module,
        "Application",
        SimpleNamespace(
            builder=lambda: (
                Application.builder()
                .base_url(f"{url}/bot")
                .base_file_url(f"{url}/file/bot")
            )
        ),
    )
    app = bot_module.create_bot()
    env = Env(app, api, sm)

    async def capture(window_id: str, **_: Any) -> str:
        env.captures.append(time.monotonic())
        return env.panes.get(window_id, "hello\n")

    async def send_keys(window_id: str, keys: str, **_: Any) -> bool:
        env.typed.append((window_id, keys))
        return True

    async def send_to_window(window_id: str, text: str) -> tuple[bool, str]:
        env.typed.append((window_id, text))
        return True, "ok"

    def window(window_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            window_id=window_id,
            window_name=window_id,
            pane_current_command="claude",
            cwd="/tmp",
            pane_title="",
            recovery_token="",
        )

    tmux = bot_module.tmux_manager
    monkeypatch.setattr(tmux, "find_window_by_id", AsyncMock(side_effect=window))
    monkeypatch.setattr(tmux, "list_windows", AsyncMock(return_value=[]))
    monkeypatch.setattr(tmux, "capture_pane", capture)
    monkeypatch.setattr(tmux, "send_keys", send_keys)
    monkeypatch.setattr(sm, "send_to_window", send_to_window)

    await app.initialize()
    await app.start()
    yield env
    # Let hanging calls end now instead of waiting for them
    await api.stop()
    await mq.shutdown_workers()
    await sender.wait_background(0)
    await app.stop()
    await app.shutdown()


# --- User input reaches tmux ---


@pytest.mark.parametrize("first", ["one", "/esc", "/compact"])
async def test_input_does_not_wait_for_telegram(env: Env, first: str) -> None:
    env.bind(11, 12)
    env.api.on(LOST)
    await env.receive(
        env.text(11, first), env.text(11, "same topic"), env.text(12, "other topic")
    )
    await until(lambda: len(env.typed) == 3)
    assert ("@12", "other topic") in env.typed
    in_first_topic = [text for window_id, text in env.typed if window_id == "@11"]
    assert in_first_topic == [{"/esc": "\x1b"}.get(first, first), "same topic"]


async def test_first_message_does_not_wait_for_the_owner_notice(env: Env) -> None:
    env.bind(11, announced=False)
    env.api.on(LOST)
    await env.receive(env.text(11, "one"), env.text(11, "two"))
    await until(lambda: env.typed == [("@11", "one"), ("@11", "two")])
    await until(lambda: env.api.sent("sendMessage"))
    assert len(env.api.sent("sendMessage")) == 1  # Not once per message
    assert not env.sm.topic_owners[f"{CHAT_ID}:11"]["announced"]


async def test_failed_photo_download_is_reported(env: Env) -> None:
    env.bind(11)
    env.api.on(Reply(applied=False, reset=True), method="getFile")
    photo = {"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}
    update = env.text(11, "")
    del update["message"]["text"]
    update["message"]["photo"] = [photo]
    await env.receive(update)
    await until(lambda: env.api.texts(11))
    assert "could not be downloaded" in env.api.texts(11)[0]
    assert len(env.api.sent("getFile")) == 3
    assert env.typed == []


async def test_messages_of_a_topic_stay_in_order(env: Env) -> None:
    env.bind(11, 12)
    env.api.on(Reply(delay=0.02))
    await env.receive(*(env.text(11 + n % 2, str(n)) for n in range(50)))
    await until(lambda: len(env.typed) == 50, 5)
    for window_id, numbers in (("@11", range(0, 50, 2)), ("@12", range(1, 50, 2))):
        assert [t for w, t in env.typed if w == window_id] == [str(n) for n in numbers]


async def test_waiting_reply_holds_up_only_its_own_topic(env: Env) -> None:
    env.bind(11, 12)
    env.api.on(LOST, method="sendMessage", thread_id=11)
    # /start waits for its reply
    await env.receive(env.text(11, "/start"), env.text(11, "later"))
    await until(lambda: env.api.sent("sendMessage", 11))
    await env.receive(env.text(12, "hello"))
    await until(lambda: env.typed, READ_TIMEOUT)
    assert env.typed == [("@12", "hello")]


async def test_slow_typing_keeps_the_order_of_a_topic(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.bind(11)

    async def send_to_window(window_id: str, text: str) -> tuple[bool, str]:
        if text == "one":
            await asyncio.sleep(0.1)
        env.typed.append((window_id, text))
        return True, "ok"

    monkeypatch.setattr(env.sm, "send_to_window", send_to_window)
    await env.receive(env.text(11, "one"), env.text(11, "two"))
    await until(lambda: len(env.typed) == 2)
    assert [text for _, text in env.typed] == ["one", "two"]


async def test_updates_arrive_through_a_slow_long_poll(env: Env) -> None:
    env.bind(11)
    env.api.on(Reply(delay=0.2), method="getUpdates")
    env.api.push_update(env.text(11, "hello"))
    assert env.app.updater is not None
    await env.app.updater.start_polling(timeout=0, bootstrap_retries=0)
    try:
        await until(lambda: env.typed == [("@11", "hello")], 2)
    finally:
        await env.app.updater.stop()


async def test_button_key_is_sent_while_telegram_hangs(env: Env) -> None:
    env.bind(11)
    env.api.on(LOST)
    await env.receive(*(env.button(11, f"{CB_ASK_ENTER}@11") for _ in range(2)))
    await until(lambda: env.typed == [("@11", "Enter")] * 2, 2)


@pytest.mark.parametrize(
    "answer",
    [LOST, Reply(applied=False, reset=True), Reply(status=400, description="expired")],
    ids=["timeout", "reset", "expired"],
)
async def test_failed_answer_does_not_open_the_owner_lock(
    env: Env, answer: Reply
) -> None:
    env.bind(11)
    env.api.on(answer, method="answerCallbackQuery")
    update = Update.de_json(env.button(11, f"{CB_ASK_ENTER}@11", OTHER), env.app.bot)
    await env.app.process_update(update)
    await until(lambda: env.api.sent("answerCallbackQuery"))
    assert env.typed == []


async def test_failed_notice_does_not_skip_the_recovery_guard(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "session_recovery", True)
    monkeypatch.setattr(bot_module, "prepare_recovery", AsyncMock())
    env.sm.claim_topic(CHAT_ID, 11, OWNER, "o", "O")["announced"] = True
    env.sm.pending_recoveries[f"{CHAT_ID}:11"] = {"error": "x"}
    env.api.on(LOST, method="sendMessage")
    handler = AsyncMock()
    monkeypatch.setattr(bot_module.tmux_manager, "list_windows", handler)
    await env.app.process_update(Update.de_json(env.text(11, "hello"), env.app.bot))
    handler.assert_not_awaited()  # The text handler looks for free windows first


# --- Topic setup ---


async def test_parallel_setups_share_neither_window_nor_text(
    env: Env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Per-user routing: all topics of a user share context.user_data
    monkeypatch.setattr(config, "chat_scoped_topics", False)
    monkeypatch.setattr(config, "permission_choice", False)
    created: list[str] = []

    async def create(path: str, **_: Any) -> tuple[bool, str, str, str]:
        created.append(f"@{len(created) + 1}")
        window_id = created[-1]
        await asyncio.sleep(0.02)
        return True, "created", window_id, window_id

    async def list_windows() -> list[SimpleNamespace]:
        return [
            SimpleNamespace(window_id=w, window_name=w, cwd="/tmp", recovery_token="")
            for w in created
        ]

    async def hook(_window_id: str, timeout: float) -> bool:
        await asyncio.sleep(0.1)
        return True

    monkeypatch.setattr(bot_module.tmux_manager, "create_window", create)
    monkeypatch.setattr(bot_module.tmux_manager, "list_windows", list_windows)
    monkeypatch.setattr(env.sm, "wait_for_session_map_entry", hook)
    monkeypatch.setattr(
        env.sm, "list_sessions_for_directory", AsyncMock(return_value=[])
    )
    await env.receive(env.text(11, "task 1"), env.text(12, "task 2"))
    await until(lambda: len(env.api.sent("sendMessage")) == 4)  # 2 owner notices
    env.api.on(LOST)
    await env.receive(env.button(11, CB_DIR_CONFIRM), env.button(12, CB_DIR_CONFIRM))
    await asyncio.sleep(0.05)
    # Another topic must not be offered a window that is still starting
    await env.receive(env.text(13, "task 3"))
    await until(lambda: len(env.typed) == 2)
    windows = {n: env.sm.get_window_for_thread(OWNER, n) for n in (11, 12)}
    assert len(set(windows.values())) == 2
    assert sorted(env.typed) == sorted((windows[n], f"task {n - 10}") for n in (11, 12))
    await until(lambda: len(env.api.sent("sendMessage", 13)) >= 2)
    offered = [call.text for call in env.api.sent("sendMessage", 13)]
    assert not any("@1" in text or "@2" in text for text in offered)


@pytest.mark.parametrize("picker", ["Bind to Existing Window", "Select Working"])
async def test_setup_starts_again_when_the_picker_was_not_delivered(
    env: Env, monkeypatch: pytest.MonkeyPatch, picker: str
) -> None:
    if picker == "Bind to Existing Window":
        window = SimpleNamespace(
            window_id="@9", window_name="w", cwd="/tmp", recovery_token=""
        )
        windows = AsyncMock(return_value=[window])
        monkeypatch.setattr(bot_module.tmux_manager, "list_windows", windows)
    env.sm.claim_topic(CHAT_ID, 11, OWNER, "o", "O")["announced"] = True
    env.api.on(Reply(applied=False, reset=True), method="sendMessage")
    await env.receive(env.text(11, "first"))
    await until(lambda: len(env.api.sent("sendMessage")) == 2)
    await asyncio.sleep(0.05)

    env.api.on(Reply(), method="sendMessage")
    await env.receive(env.text(11, "again"))
    await until(lambda: env.api.texts(11))
    assert picker in env.api.texts(11)[0]
    # This one arrived, so the next message is not taken for a new setup
    await env.receive(env.text(11, "more"))
    await until(lambda: len(env.api.texts(11)) == 2)
    assert "above, or tap Cancel" in env.api.texts(11)[1]


async def test_buttons_of_an_unconfirmed_picker_work(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = SimpleNamespace(
        window_id="@9", window_name="w", cwd="/tmp", recovery_token=""
    )
    monkeypatch.setattr(
        bot_module.tmux_manager, "list_windows", AsyncMock(return_value=[window])
    )
    env.sm.claim_topic(CHAT_ID, 11, OWNER, "o", "O")["announced"] = True
    env.api.on(HANG, method="sendMessage")
    await env.receive(env.text(11, "first"))
    # In order, so the button is handled once the send was given up
    await env.receive(env.button(11, f"{CB_WIN_BIND}0"))
    await until(lambda: env.typed, 2)
    assert env.typed == [("@9", "first")]


async def test_window_that_is_still_starting_cannot_be_picked(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bot_module, "_starting_windows", {"@9"})
    _, refusal = await bot_module._bind_picked_window(CHAT_ID, 11, "@9")
    assert "already bound" in refusal
    assert env.sm.get_window_for_thread(CHAT_ID, 11) is None


# --- Claude output ---


async def test_slow_answers_create_no_duplicates(env: Env) -> None:
    env.bind(11)
    env.api.on(Reply(delay=READ_TIMEOUT * 0.6))
    await env.output(11, "first")
    await env.output(11, "second", content_type="tool_use", tool_use_id="t")
    await env.output(11, "third")
    await until(lambda: "third" in env.api.texts(11), 3)
    assert env.api.texts(11) == ["first", "second", "third"]


async def test_output_waits_longer_for_an_answer_than_other_calls(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telegram_request, "OUTPUT_READ_TIMEOUT", READ_TIMEOUT * 5)
    env.bind(11)
    env.api.on(Reply(delay=READ_TIMEOUT * 1.5), method="sendMessage")
    await env.output(11, "answer")
    queue = mq.get_message_queue(CHAT_ID, 11)
    assert queue is not None
    await asyncio.wait_for(queue.join(), 3)
    assert env.api.texts(11) == ["answer"]


async def test_slow_topic_does_not_delay_a_fast_one(env: Env) -> None:
    env.bind(11, 12)
    env.api.on(LOST, thread_id=11)
    await env.output(11, "stuck")
    for text in ("one", "two"):
        await env.output(12, text, content_type="tool_use", tool_use_id=text)
    await until(lambda: env.api.texts(12) == ["one", "two"], READ_TIMEOUT)
    assert env.api.texts(11) == []


async def test_unconfirmed_output_is_limited_and_reported_once(env: Env) -> None:
    env.bind(11)
    env.api.on(HANG, method="sendMessage")  # Applied, but the answer gets lost
    await env.output(11, "answer")
    await until(lambda: any("/history" in t for t in env.api.texts(11)), 5)
    queue = mq.get_message_queue(CHAT_ID, 11)
    assert queue is not None
    await asyncio.wait_for(queue.join(), 2)
    texts = env.api.texts(11)
    assert texts[:3] == ["answer"] * 3
    assert len(texts) == 4


async def test_reset_connection_is_retried(env: Env) -> None:
    env.bind(11)
    lost = Reply(applied=False, reset=True)
    env.api.on(lost, lost, Reply(), method="sendMessage")
    await env.output(11, "answer")
    await until(lambda: env.api.texts(11) == ["answer"])


async def test_output_waits_out_a_long_outage_without_duplicates(env: Env) -> None:
    env.bind(11)
    await env.api.stop()
    await env.output(11, "one", content_type="tool_use", tool_use_id="a")
    await env.output(11, "two", content_type="tool_use", tool_use_id="b")
    # Far longer than the retry delays take altogether
    await asyncio.sleep(0.4)
    await env.api.start()
    await until(lambda: len(env.api.texts(11)) == 2)
    assert env.api.texts(11) == ["one", "two"]


async def test_late_status_edit_cannot_replace_an_answer(env: Env) -> None:
    env.bind(11)
    bot = env.app.bot
    await mq.enqueue_status_update(bot, CHAT_ID, "@11", "Reading", 11)
    await until(lambda: env.api.texts(11) == ["Reading"])
    status_id = next(iter(env.api.messages))
    env.api.on(LOST, Reply(), method="editMessageText")
    await mq.enqueue_status_update(bot, CHAT_ID, "@11", "Writing", 11)
    await until(lambda: env.api.sent("editMessageText"))
    await env.output(11, "answer")
    await until(lambda: env.api.texts(11) == ["answer"], 2)
    assert status_id not in env.api.messages


# --- Status polling and prompts ---


async def test_hanging_probes_do_not_stop_pane_checks(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(polling, "STATUS_POLL_INTERVAL", 0.02)
    monkeypatch.setattr(polling, "prepare_recovery", AsyncMock())
    env.bind(*range(11, 18))
    env.panes["@17"] = PROMPT_PANE
    env.api.on(LOST, method="unpinAllForumTopicMessages")
    loops = [polling.status_poll_loop(env.app.bot), polling.topic_probe_loop]
    tasks = [
        asyncio.create_task(loops[0]),
        asyncio.create_task(loops[1](env.app.bot)),
    ]
    try:
        await until(lambda: env.api.sent("unpinAllForumTopicMessages"))
        env.captures.clear()
        await until(lambda: len(env.captures) >= 7 * 5)
        await until(lambda: len(env.api.texts(17)) == 1)
        await asyncio.sleep(READ_TIMEOUT)
        assert len(env.api.sent("sendMessage", 17)) == 1  # One keyboard
        # The first network error ends the round
        assert len(env.api.sent("unpinAllForumTopicMessages")) == 1
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_monitor_does_not_wait_when_a_question_appears(env: Env) -> None:
    env.bind(11, 12)
    env.api.on(LOST, thread_id=12)
    await env.output(12, "stuck")
    env.panes["@11"] = PROMPT_PANE
    await asyncio.wait_for(env.output(11, "the plan"), READ_TIMEOUT)
    question = env.output(
        11,
        "question",
        content_type="tool_use",
        tool_use_id="q",
        tool_name="AskUserQuestion",
    )
    await asyncio.wait_for(question, READ_TIMEOUT)
    await until(lambda: len(env.api.texts(11)) == 2)
    plan, prompt = env.api.texts(11)
    assert plan == "the plan"
    assert "Do you want to proceed?" in prompt


@pytest.fixture
async def polled(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Callable[[], list[str]]]:
    """Topic 11 with the status poller running; returns the prompts it shows."""
    monkeypatch.setattr(polling, "STATUS_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(polling, "prepare_recovery", AsyncMock())
    monkeypatch.setattr(ui, "PROMPT_RETRY_PAUSE", 0.05)
    env.bind(11)
    poller = asyncio.create_task(polling.status_poll_loop(env.app.bot))
    yield lambda: [t for t in env.api.texts(11) if "Do you want" in t]
    poller.cancel()
    await asyncio.gather(poller, return_exceptions=True)


Prompts = Callable[[], list[str]]


async def test_prompt_stays_while_output_gets_no_answer(
    env: Env, polled: Prompts
) -> None:
    env.panes["@11"] = PROMPT_PANE
    await until(polled)
    # The monitor reads the text written just before the prompt a bit later
    env.api.on(HANG, method="sendMessage", text="output")
    await env.output(11, "output")
    while len(env.api.texts(11)) < 5:  # 3 copies, the notice, the prompt
        assert len(polled()) == 1
        await asyncio.sleep(0.005)
    # Finally it moves below the output, and there is still only one
    await until(lambda: "Do you want" in env.api.texts(11)[-1])
    await until(lambda: len(polled()) == 1)


async def test_new_prompt_overtakes_output_without_an_answer(
    env: Env, polled: Prompts, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mq, "PROMPT_MAX_WAIT", 0.05)
    monkeypatch.setattr(telegram_request, "OUTPUT_READ_TIMEOUT", 30)
    env.api.on(LOST, method="sendMessage", text="output")
    await env.output(11, "output")
    await until(lambda: env.api.sent("sendMessage"))
    env.panes["@11"] = PROMPT_PANE
    await until(polled)
    # A pressed button updates the prompt although the output is still stuck
    env.panes["@11"] = PROMPT_PANE.replace("Some", "Other")
    await env.receive(env.button(11, f"{CB_ASK_DOWN}@11"))
    await until(lambda: "Other permission" in polled()[0], 2)
    assert len(env.api.sent("sendMessage")) == 2


@pytest.mark.parametrize("now", ["hello\n", PROMPT_PANE.replace("Some", "Other")])
async def test_outdated_prompt_does_not_stay_while_output_is_stuck(
    env: Env, polled: Prompts, now: str
) -> None:
    env.panes["@11"] = PROMPT_PANE
    await until(polled)
    env.api.on(LOST, method="sendMessage")
    env.panes["@11"] = now
    await env.output(11, "output")
    await until(lambda: not polled())


@pytest.mark.parametrize("answered", [True, False])
async def test_question_during_an_outage_is_not_lost(
    env: Env, polled: Prompts, answered: bool
) -> None:
    env.panes["@11"] = PROMPT_PANE
    await env.api.stop()
    await env.output(
        11,
        "Which color?",
        content_type="tool_use",
        tool_use_id="q",
        tool_name="AskUserQuestion",
    )
    await until(lambda: ui.prompt_retry_at(CHAT_ID, 11), 2)
    if answered:  # In the terminal
        env.panes["@11"] = "hello\n"
        await until(lambda: ui.prompt_retry_at(CHAT_ID, 11) is None)
    await env.api.start()
    if answered:
        await env.output(11, "later")
        await until(lambda: len(env.api.texts(11)) == 2, 2)
        assert env.api.texts(11) == ["Which color?", "later"]
    else:
        await until(polled, 2)
        await asyncio.sleep(0.1)
        assert env.api.texts(11) == polled()
        assert len(polled()) == 1


# --- Logging and restart ---


async def test_connection_errors_are_logged_without_a_traceback(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.api.on(LOST)
    update = Update.de_json(env.text(11, "/start"), env.app.bot)
    env.sm.claim_topic(CHAT_ID, 11, OWNER, "o", "O")["announced"] = True
    await env.app.process_update(update)
    records = [r for r in caplog.records if "Telegram call failed" in r.message]
    assert len(records) == 1
    assert not any(r.exc_info for r in caplog.records)


def _transcript_line(text: str) -> str:
    message = {"role": "assistant", "content": [{"type": "text", "text": text}]}
    return json.dumps({"type": "assistant", "message": message}) + "\n"


async def test_output_not_sent_before_a_stop_is_sent_after_it(
    env: Env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env.bind(11)
    monkeypatch.setattr(bot_module, "STOP_DRAIN_TIMEOUT", 0.05, raising=False)
    monkeypatch.setattr(bot_module, "STOP_BACKGROUND_TIMEOUT", 0.05, raising=False)
    project = tmp_path / "projects" / "-tmp"
    project.mkdir(parents=True)
    transcript = project / "s11.jsonl"
    transcript.write_text("")
    prefix = config.tmux_session_name
    config.session_map_file.write_text(
        json.dumps({f"{prefix}:@11": {"session_id": "s11", "cwd": "/tmp"}})
    )

    async def deliver(msg: NewMessage) -> None:
        await bot_module.handle_new_message(msg, env.app.bot)

    def start_monitor() -> SessionMonitor:
        monitor = SessionMonitor(
            projects_path=tmp_path / "projects",
            poll_interval=0.01,
            state_file=tmp_path / "monitor_state.json",
        )
        monkeypatch.setattr(monitor, "_get_active_cwds", AsyncMock(return_value=set()))
        monitor.set_message_callback(deliver)
        monkeypatch.setattr(bot_module, "session_monitor", monitor)
        monitor.start()
        return monitor

    import ccbot.session as session_module

    monkeypatch.setattr(session_module, "session_manager", env.sm)
    monitor = start_monitor()
    await until(lambda: monitor.state.get_session("s11"))
    transcript.write_text(_transcript_line("before"))
    await until(lambda: env.api.texts(11) == ["before"])

    env.api.on(LOST, method="sendMessage")
    with transcript.open("a") as f:
        f.write(_transcript_line("during"))
    await until(lambda: len(env.api.sent("sendMessage")) == 2)
    # As registered in create_bot: PTB calls it before it closes the HTTP client
    assert env.app.post_stop is not None
    await env.app.post_stop(env.app)

    env.api.on(Reply(), method="sendMessage")
    start_monitor()
    await until(lambda: len(env.api.texts(11)) > 1)
    await asyncio.sleep(0.05)
    await bot_module.post_stop(env.app)
    # Nothing lost, and what had arrived is not repeated
    assert env.api.texts(11) == ["before", "during"]
