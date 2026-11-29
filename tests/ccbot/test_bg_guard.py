"""Tests for the background session input guard and the Reattach button."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import CallbackQuery

import ccbot.bot as bot_module
import ccbot.handlers.bg_guard as bg_guard
import ccbot.session as session_mod
from ccbot.bg_jobs import BgJob
from ccbot.config import config
from ccbot.handlers.callback_data import CB_BG_REATTACH, CB_WIN_BIND
from ccbot.handlers.directory_browser import STATE_KEY, UNBOUND_WINDOWS_KEY
from ccbot.routing import get_topic_data
from ccbot.session import SessionManager, WindowState
from ccbot.tmux_manager import TmuxWindow

SID = "45b698c5-0f12-4c9c-ba76-72c74b852ab2"
NEW_SID = "11111111-2222-3333-4444-555555555555"
JOB_ID = "45b698c5"
ATTACH = f"claude attach {JOB_ID}"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "chat_scoped_topics", True)
    monkeypatch.setattr(config, "topic_owner_lock", False)
    monkeypatch.setattr(config, "fixed_workdir", "")
    monkeypatch.setattr(config, "allowed_users", {111})
    monkeypatch.setattr(config, "claude_command", "claude")
    monkeypatch.setattr(config, "tmux_session_name", "ccbot")
    monkeypatch.setattr(config, "state_file", tmp_path / "state.json")
    monkeypatch.setattr(config, "session_map_file", tmp_path / "session_map.json")
    for name, value in [
        ("RECHECK_DELAY", 0),
        ("RESPAWN_SETTLE", 0),
        ("REATTACH_POLL", 0),
        ("REATTACH_TIMEOUT", 0),
    ]:
        monkeypatch.setattr(bg_guard, name, value)

    manager = SessionManager()
    monkeypatch.setattr(bot_module, "session_manager", manager)
    monkeypatch.setattr(bg_guard, "session_manager", manager)
    for target in (bot_module, bg_guard):
        monkeypatch.setattr(target, "safe_reply", AsyncMock())
    monkeypatch.setattr(bg_guard, "safe_edit", AsyncMock())
    monkeypatch.setattr(bot_module, "safe_edit", AsyncMock())
    monkeypatch.setattr(bot_module, "safe_send", AsyncMock())
    monkeypatch.setattr(bot_module, "enqueue_status_update", AsyncMock())
    monkeypatch.setattr(bot_module, "get_interactive_window", lambda *a: None)

    jobs = {JOB_ID: BgJob(JOB_ID, SID, "agent-x", "/w", 700)}

    def find_job(*, job_id="", session_id=""):
        for job in jobs.values():
            if (not job_id or job.job_id == job_id) and (
                not session_id or job.session_id == session_id
            ):
                return job
        return None

    monkeypatch.setattr(bg_guard, "find_live_job", find_job)
    monkeypatch.setattr(session_mod, "find_live_job", find_job)
    monkeypatch.setattr(session_mod, "has_live_interactive", lambda sid: False)

    windows = {"@11": TmuxWindow("@11", "agent-x", "/w", "claude", "", "✳ agent-x")}
    panes: dict[str, str] = {}
    titles: dict[str, list[str]] = {}
    events: list[tuple] = []
    attach_works = {"value": True}

    async def find_window(wid):
        w = windows.get(wid)
        if w is not None and titles.get(wid):
            w.pane_title = titles[wid].pop(0)
        return w

    async def send_keys(wid, text, enter=True, literal=True):
        events.append(("keys", wid, text))
        if text == ATTACH and attach_works["value"]:
            windows[wid].pane_current_command = "claude"
            windows[wid].pane_title = "✳ agent-x"
            panes[wid] = ""
        return True

    async def respawn(wid, cwd):
        events.append(("respawn", wid, cwd))
        windows[wid].pane_current_command = "zsh"
        windows[wid].pane_title = "user@host:~"
        return True

    async def send_to_window(wid, text):
        events.append(("send", wid, text))
        return True, "ok"

    tmux = bot_module.tmux_manager
    monkeypatch.setattr(tmux, "find_window_by_id", AsyncMock(side_effect=find_window))
    monkeypatch.setattr(
        tmux, "capture_pane", AsyncMock(side_effect=lambda wid, **k: panes.get(wid, ""))
    )
    monkeypatch.setattr(tmux, "send_keys", AsyncMock(side_effect=send_keys))
    monkeypatch.setattr(tmux, "respawn_pane", AsyncMock(side_effect=respawn))
    manager.send_to_window = AsyncMock(side_effect=send_to_window)  # type: ignore[method-assign]

    manager.window_states["@11"] = WindowState(SID, "/w", "agent-x", bg_job_id=JOB_ID)
    manager.bind_thread(-10011, 42, "@11", "agent-x")
    return SimpleNamespace(
        manager=manager,
        windows=windows,
        panes=panes,
        titles=titles,
        events=events,
        jobs=jobs,
        attach_works=attach_works,
        tmux=tmux,
    )


def make_update(text="hello", thread_id=42):
    update = MagicMock()
    update.effective_user.id = 111
    update.effective_chat.id = -10011
    update.effective_chat.type = "supergroup"
    update.message.text = text
    update.message.message_thread_id = thread_id
    update.message.chat = update.effective_chat
    update.message.chat.send_action = AsyncMock()
    update.callback_query = None
    return update


def make_callback(data, thread_id=42):
    update = make_update(thread_id=thread_id)
    message = update.message
    update.message = None
    update.callback_query = MagicMock(spec=CallbackQuery)
    update.callback_query.message = message
    update.callback_query.data = data
    update.callback_query.answer = AsyncMock()
    return update


def make_context():
    context = MagicMock()
    context.bot = AsyncMock()
    context.user_data = {}
    context.chat_data = {}
    return context


def sent(env) -> list[str]:
    return [e[2] for e in env.events if e[0] == "send"]


def held_markup(env):
    call = bg_guard.safe_reply.call_args
    return call.kwargs.get("reply_markup") if call else None


def button_data(markup) -> str:
    return markup.inline_keyboard[0][0].callback_data


@pytest.mark.asyncio
async def test_shell_auto_reattaches_then_delivers(env):
    env.windows["@11"].pane_current_command = "zsh"
    await bot_module.text_handler(make_update("hi"), make_context())
    assert env.events == [("keys", "@11", ATTACH), ("send", "@11", "hi")]
    note = bg_guard.safe_reply.call_args.args[1]
    assert "reattached and delivered your message" in note
    assert "'agent-x' (45b698c5)" in note
    assert "reply_markup" not in bg_guard.safe_reply.call_args.kwargs
    env.tmux.respawn_pane.assert_not_awaited()


@pytest.mark.asyncio
async def test_shell_reattach_failure_holds_with_button(env):
    env.windows["@11"].pane_current_command = "zsh"
    env.attach_works["value"] = False
    await bot_module.text_handler(make_update("hi"), make_context())
    assert sent(env) == []
    assert "back at a shell" in bg_guard.safe_reply.call_args.args[1]
    assert button_data(held_markup(env)) == "bg:ra:@11"


@pytest.mark.asyncio
async def test_normal_window_at_shell_is_unchanged(env):
    env.manager.window_states["@11"] = WindowState("other-sid", "/w", "plain")
    env.windows["@11"].pane_current_command = "zsh"
    await bot_module.text_handler(make_update("ls"), make_context())
    assert sent(env) == ["ls"]
    env.tmux.send_keys.assert_not_awaited()
    bg_guard.safe_reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_matching_title_is_sent(env):
    await bot_module.text_handler(make_update("hi"), make_context())
    assert env.events == [("send", "@11", "hi")]


@pytest.mark.asyncio
async def test_other_then_ok_on_recheck_is_sent(env):
    env.titles["@11"] = ["✳ another-agent", "✳ agent-x"]
    await bot_module.text_handler(make_update("hi"), make_context())
    assert env.events == [("send", "@11", "hi")]


@pytest.mark.asyncio
async def test_other_session_is_held_without_respawn(env):
    env.windows["@11"].pane_title = "✳ another-agent"
    await bot_module.text_handler(make_update("hi"), make_context())
    assert env.events == []
    assert "agent view or another session" in bg_guard.safe_reply.call_args.args[1]
    assert button_data(held_markup(env)) == f"{CB_BG_REATTACH}@11"


@pytest.mark.asyncio
async def test_agent_view_is_held(env):
    env.windows["@11"].pane_title = "3 awaiting input · claude agents"
    env.panes["@11"] = (
        "─" * 40 + "\n❯ describe a task for a new session\n" + "─" * 40 + "\n"
    )
    await bot_module.text_handler(make_update("hi"), make_context())
    assert env.events == []
    assert (
        "typing there could start a new agent"
        in (bg_guard.safe_reply.call_args.args[1])
    )


@pytest.mark.asyncio
async def test_stopped_job_is_held(env):
    env.jobs.clear()
    await bot_module.text_handler(make_update("hi"), make_context())
    assert env.events == []
    assert "45b698c5 is not running" in bg_guard.safe_reply.call_args.args[1]


@pytest.mark.asyncio
async def test_forwarded_command_is_held(env):
    env.windows["@11"].pane_title = "✳ another-agent"
    await bot_module.forward_command_handler(make_update("/compact"), make_context())
    assert env.events == []
    assert button_data(held_markup(env)) == "bg:ra:@11"


@pytest.mark.asyncio
async def test_window_bind_pending_text_is_held(env):
    env.manager.unbind_thread(-10011, 42)
    env.windows["@11"].pane_title = "✳ another-agent"
    env.windows["@11"].recovery_token = ""
    context = make_context()
    data = get_topic_data(context, 42)
    assert data is not None
    data[STATE_KEY] = "selecting_window"
    data[UNBOUND_WINDOWS_KEY] = ["@11"]
    data["_pending_thread_id"] = 42
    data["_pending_thread_text"] = "queued"
    data["_pending_user_id"] = 111
    await bot_module.callback_handler(make_callback(f"{CB_WIN_BIND}0"), context)
    assert env.manager.get_window_for_thread(-10011, 42) == "@11"
    assert sent(env) == []
    call = bot_module.safe_send.call_args
    assert "agent view or another session" in call.args[2]
    assert button_data(call.kwargs["reply_markup"]) == "bg:ra:@11"


@pytest.mark.asyncio
async def test_reattach_button_respawns_and_attaches(env):
    env.windows["@11"].pane_title = "✳ another-agent"
    update = make_callback("bg:ra:@11")
    await bot_module.callback_handler(update, make_context())
    assert env.events == [("respawn", "@11", "/w"), ("keys", "@11", ATTACH)]
    assert "Reattached to 'agent-x' (45b698c5)" in bg_guard.safe_edit.call_args.args[1]


@pytest.mark.asyncio
async def test_reattach_follows_new_session_id(env):
    env.jobs[JOB_ID] = BgJob(JOB_ID, NEW_SID, "agent-x", "/w2", 700)
    env.windows["@11"].pane_current_command = "zsh"
    await bot_module.callback_handler(make_callback("bg:ra:@11"), make_context())
    state = env.manager.window_states["@11"]
    assert (state.session_id, state.cwd, state.bg_job_id) == (NEW_SID, "/w2", JOB_ID)
    saved = json.loads(config.session_map_file.read_text())
    assert saved["ccbot:@11"]["session_id"] == NEW_SID
    assert (
        json.loads(config.state_file.read_text())["window_states"]["@11"]["bg_job_id"]
        == JOB_ID
    )


@pytest.mark.asyncio
async def test_reattach_with_bad_job_id_touches_no_tmux(env):
    env.manager.window_states["@11"] = WindowState(
        "gone-sid", "/w", "agent-x", bg_job_id="45b698c5; rm -rf /"
    )
    await bot_module.callback_handler(make_callback("bg:ra:@11"), make_context())
    assert env.events == []
    env.tmux.respawn_pane.assert_not_awaited()
    assert "Reattach failed" in bg_guard.safe_edit.call_args.args[1]


@pytest.mark.asyncio
async def test_reattach_button_for_another_window_is_refused(env):
    env.windows["@12"] = TmuxWindow("@12", "x", "/w", "claude")
    update = make_callback("bg:ra:@12")
    await bot_module.callback_handler(update, make_context())
    assert env.events == []
    update.callback_query.answer.assert_awaited_once()
    assert update.callback_query.answer.call_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_reattach_failure_reports_reason(env):
    env.windows["@11"].pane_title = "✳ another-agent"
    env.attach_works["value"] = False
    await bot_module.callback_handler(make_callback("bg:ra:@11"), make_context())
    text = bg_guard.safe_edit.call_args.args[1]
    assert text.startswith("Reattach failed: claude attach did not start.")
    assert "/unbind" in text


# ── Review fixes ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_usage_command_is_held_in_agent_view(env):
    env.windows["@11"].pane_title = "3 awaiting input · claude agents"
    env.panes["@11"] = "❯ describe a task for a new session\n"
    await bot_module.usage_command(make_update("/usage"), make_context())
    env.tmux.send_keys.assert_not_awaited()
    assert button_data(held_markup(env)) == "bg:ra:@11"


@pytest.mark.asyncio
async def test_usage_command_runs_when_on_screen(env, monkeypatch):
    monkeypatch.setattr(bot_module.asyncio, "sleep", AsyncMock())
    await bot_module.usage_command(make_update("/usage"), make_context())
    assert ("keys", "@11", "/usage") in env.events


@pytest.mark.asyncio
async def test_window_changing_before_send_is_held(env):
    async def drift(*args, **kwargs):
        env.windows["@11"].pane_title = "✳ another-agent"

    bot_module.enqueue_status_update.side_effect = drift
    await bot_module.text_handler(make_update("hi"), make_context())
    assert sent(env) == []
    assert button_data(held_markup(env)) == "bg:ra:@11"


@pytest.mark.asyncio
async def test_shell_before_send_is_held_without_second_reattach(env):
    async def drift(*args, **kwargs):
        env.windows["@11"].pane_current_command = "zsh"

    bot_module.enqueue_status_update.side_effect = drift
    await bot_module.text_handler(make_update("hi"), make_context())
    assert env.events == []
    assert bg_guard.safe_reply.await_count == 1
    assert "back at a shell" in bg_guard.safe_reply.call_args.args[1]


@pytest.mark.asyncio
async def test_auto_reattach_posts_one_note(env):
    env.windows["@11"].pane_current_command = "zsh"
    await bot_module.text_handler(make_update("hi"), make_context())
    assert sent(env) == ["hi"]
    assert bg_guard.safe_reply.await_count == 1


@pytest.mark.asyncio
async def test_photo_rechecks_window_before_send(env, monkeypatch):
    monkeypatch.setattr(bot_module, "_IMAGES_DIR", __import__("pathlib").Path("/tmp"))
    update = make_update()
    update.message.caption = ""
    photo = MagicMock()
    photo.file_unique_id = "u1"

    async def download(path):
        env.windows["@11"].pane_title = "✳ another-agent"

    tg_file = MagicMock()
    tg_file.download_to_drive = AsyncMock(side_effect=download)
    photo.get_file = AsyncMock(return_value=tg_file)
    update.message.photo = [photo]
    monkeypatch.setattr(bot_module, "clear_status_msg_info", lambda *a: None)
    await bot_module.photo_handler(update, make_context())
    assert sent(env) == []
    assert button_data(held_markup(env)) == "bg:ra:@11"


@pytest.mark.asyncio
async def test_uncapturable_pane_is_held(env):
    env.panes["@11"] = None  # type: ignore[assignment]
    await bot_module.text_handler(make_update("hi"), make_context())
    assert env.events == []
    assert "agent view or another session" in bg_guard.safe_reply.call_args.args[1]


@pytest.mark.asyncio
async def test_stale_reattach_button_does_not_respawn(env):
    await bot_module.callback_handler(make_callback("bg:ra:@11"), make_context())
    assert env.events == []
    assert "Reattached to 'agent-x'" in bg_guard.safe_edit.call_args.args[1]


def test_reattach_wait_is_bounded():
    # Updates are handled one at a time, so a reattach must not stall long.
    assert bg_guard.REATTACH_TIMEOUT <= 10


@pytest.mark.asyncio
async def test_job_lookups_run_off_the_event_loop(env, monkeypatch):
    import threading

    threads: list[str] = []
    real = bg_guard.find_live_job

    def spy(**kwargs):
        threads.append(threading.current_thread().name)
        return real(**kwargs)

    monkeypatch.setattr(bg_guard, "find_live_job", spy)
    env.windows["@11"].pane_title = "✳ another-agent"
    await bot_module.text_handler(make_update("hi"), make_context())
    assert threads and threading.main_thread().name not in threads
