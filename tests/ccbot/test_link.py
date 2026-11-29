"""Tests for `ccbot link`: target resolution, planning, apply and rollback."""

import argparse
import json
import os
from types import SimpleNamespace

import pytest

import ccbot.link as link
import ccbot.session as session_mod
from ccbot.bot_lock import try_lock
from ccbot.config import config
from ccbot.link import LinkContext, LinkDeps, LinkError
from ccbot.session import SessionManager, WindowState
from ccbot.tmux_manager import TmuxWindow

IDENTITY = "11111111-1111-1111-1111-111111111111"
JOB = "45b698c5"
SID = "45b698c5-0f12-4c9c-ba76-72c74b852ab2"
CHAT = -1001234

AGENTS = [
    {
        "id": "3baf9344",
        "cwd": "/work/a",
        "kind": "background",
        "sessionId": "3baf9344-adce-41e2-866f-7befc809d4f0",
        "name": "agent-orchestrator",
        "state": "blocked",
    },
    {
        "pid": 5027,
        "cwd": "/work/a",
        "kind": "interactive",
        "sessionId": "8188d5a8-9b03-4ba6-8e41-18633583d93f",
        "name": "agent-orchestrator",
    },
    {
        "pid": 700,
        "id": JOB,
        "cwd": "/work/b",
        "kind": "background",
        "sessionId": SID,
        "name": "Nightly Report",
        "state": "idle",
    },
    {
        "pid": 701,
        "id": "cb7e2402",
        "cwd": "/work/c",
        "kind": "background",
        "sessionId": "a8cd3505-6302-44e8-a6fe-db4ed98ccb34",
        "name": "agent-addons",
        "state": "done",
    },
    {
        "pid": 702,
        "id": "eae98bfa",
        "cwd": "/work/c",
        "kind": "background",
        "sessionId": "eae98bfa-2d4f-48a2-8257-7bdb6c5de941",
        "name": "agent-toolkit",
        "state": "blocked",
    },
]


def args(target="Nightly Report", **kw) -> argparse.Namespace:
    values = {
        "target": target,
        "name": None,
        "topic": None,
        "chat_id": None,
        "user": None,
        "dry_run": False,
    }
    values.update(kw)
    return argparse.Namespace(**values)


class TestResolveTarget:
    @pytest.mark.parametrize(
        "query", [JOB, SID, "Nightly Report", "nightly report", "NIGHTLY"]
    )
    def test_resolves(self, query: str) -> None:
        assert link.resolve_target(AGENTS, query)["id"] == JOB

    def test_session_id_prefix(self) -> None:
        assert link.resolve_target(AGENTS, "a8cd3505")["id"] == "cb7e2402"

    def test_name_collision_is_ambiguous(self) -> None:
        with pytest.raises(LinkError) as err:
            link.resolve_target(AGENTS, "agent-orchestrator")
        candidates = err.value.extra["candidates"]
        assert {c["kind"] for c in candidates} == {"background", "interactive"}
        assert "use a job id" in str(err.value)

    def test_ambiguous_substring(self) -> None:
        with pytest.raises(LinkError) as err:
            link.resolve_target(AGENTS, "agent-")
        assert len(err.value.extra["candidates"]) == 4

    def test_job_without_process_refused(self) -> None:
        with pytest.raises(LinkError, match="not running"):
            link.resolve_target(AGENTS, "3baf9344")

    def test_interactive_refused(self) -> None:
        rows = [a for a in AGENTS if a.get("kind") == "interactive"]
        with pytest.raises(LinkError, match="/background"):
            link.resolve_target(rows, "agent-orchestrator")

    def test_no_match(self) -> None:
        with pytest.raises(LinkError, match="No running session"):
            link.resolve_target(AGENTS, "missing")

    def test_missing_cwd_refused(self) -> None:
        row = dict(AGENTS[2], cwd="")
        with pytest.raises(LinkError, match="working directory"):
            link.resolve_target([row], JOB)


@pytest.fixture
def manager(monkeypatch, tmp_path) -> SessionManager:
    monkeypatch.setattr(config, "state_file", tmp_path / "state.json")
    monkeypatch.setattr(config, "session_map_file", tmp_path / "session_map.json")
    monkeypatch.setattr(config, "chat_scoped_topics", True)
    monkeypatch.setattr(config, "session_recovery", True)
    monkeypatch.setattr(config, "tmux_session_name", "ccbot")
    monkeypatch.setattr(config, "claude_command", "claude")
    monkeypatch.setattr(link, "viewer_window_ids", lambda job, panes: set())
    mgr = SessionManager()
    mgr.tmux_session_identity = IDENTITY
    mgr.group_chat_ids[f"{CHAT}:5"] = CHAT
    mgr._save_state()
    return mgr


def ctx(**kw) -> LinkContext:
    values = {
        "tmux_session": "ccbot",
        "session_exists": True,
        "session_identity": IDENTITY,
        "panes": {500: ("ccbot", "@3", "other")},
        "chat_scoped": True,
        "owner_lock": True,
        "allowed_users": {111},
    }
    values.update(kw)
    return LinkContext(**values)


TARGET = link.resolve_target(AGENTS, JOB)


class TestPlanLink:
    def test_chat_scoped_plan(self, manager) -> None:
        plan = link.plan_link(manager, TARGET, args(), ctx())
        assert (plan["chat_id"], plan["route_id"], plan["owner"]) == (CHAT, CHAT, 111)
        assert plan["topic"] == {
            "thread_id": None,
            "name": "Nightly Report",
            "create": True,
        }
        assert plan["window_name"] == "Nightly Report"

    def test_already_bound_refused(self, manager) -> None:
        manager.window_states["@10"] = WindowState(SID, "/work/b", "x")
        manager.bind_thread(CHAT, 5, "@10")
        with pytest.raises(LinkError, match="already linked to window @10"):
            link.plan_link(manager, TARGET, args(), ctx())

    def test_bound_by_job_id_refused(self, manager) -> None:
        manager.window_states["@10"] = WindowState("other", "/w", bg_job_id=JOB)
        manager.bind_thread(CHAT, 5, "@10")
        with pytest.raises(LinkError, match="@10"):
            link.plan_link(manager, TARGET, args(), ctx())

    def test_shown_in_unbound_window_refused(self, manager, monkeypatch) -> None:
        monkeypatch.setattr(link, "viewer_window_ids", lambda job, panes: {"@7"})
        with pytest.raises(LinkError, match="already shown in window"):
            link.plan_link(manager, TARGET, args(), ctx())

    @pytest.mark.parametrize(
        "kw",
        [
            {"session_identity": "22222222-2222-2222-2222-222222222222"},
            {"session_identity": ""},
            {"session_exists": False},
        ],
    )
    def test_tmux_session_mismatch_refused(self, manager, kw) -> None:
        with pytest.raises(LinkError, match="tmux session"):
            link.plan_link(manager, TARGET, args(), ctx(**kw))

    def test_several_chats_need_chat_id(self, manager) -> None:
        manager.group_chat_ids[f"{-1009}:1"] = -1009
        with pytest.raises(LinkError) as err:
            link.plan_link(manager, TARGET, args(), ctx())
        assert err.value.extra["chat_ids"] == [-1001234, -1009]
        plan = link.plan_link(manager, TARGET, args(chat_id=-1009), ctx())
        assert plan["route_id"] == -1009

    def test_user_scope_infers_single_user(self, manager) -> None:
        manager.group_chat_ids.clear()
        manager.group_chat_ids["111:5"] = CHAT
        manager.thread_bindings[111] = {5: "@3"}
        plan = link.plan_link(
            manager, TARGET, args(), ctx(chat_scoped=False, allowed_users={111, 222})
        )
        assert (plan["chat_id"], plan["route_id"], plan["owner"]) == (CHAT, 111, 111)

    def test_user_scope_ambiguous_needs_user(self, manager) -> None:
        manager.group_chat_ids.clear()
        manager.group_chat_ids["111:5"] = CHAT
        manager.group_chat_ids["222:6"] = CHAT
        with pytest.raises(LinkError, match="--user"):
            link.plan_link(
                manager,
                TARGET,
                args(),
                ctx(chat_scoped=False, allowed_users={111, 222}),
            )
        plan = link.plan_link(
            manager,
            TARGET,
            args(user=222),
            ctx(chat_scoped=False, allowed_users={111, 222}),
        )
        assert (plan["route_id"], plan["owner"]) == (222, 222)

    def test_owner_none_without_lock(self, manager) -> None:
        assert (
            link.plan_link(manager, TARGET, args(), ctx(owner_lock=False))["owner"]
            is None
        )

    def test_names_are_capped_and_defaulted(self, manager) -> None:
        plan = link.plan_link(manager, TARGET, args(name="  " + "x" * 200), ctx())
        assert len(plan["topic"]["name"]) == 128
        assert len(plan["window_name"]) == 64
        nameless = dict(TARGET, name="")
        assert link.plan_link(manager, nameless, args(), ctx())["topic"]["name"] == (
            f"agent-{JOB}"
        )

    def test_topic_bound_to_live_window_refused(self, manager) -> None:
        manager.bind_thread(CHAT, 5, "@3")
        with pytest.raises(LinkError, match="live window @3"):
            link.plan_link(manager, TARGET, args(topic=5), ctx())

    def test_unknown_topic_refused(self, manager) -> None:
        with pytest.raises(LinkError, match="not known"):
            link.plan_link(manager, TARGET, args(topic=99), ctx())

    def test_topic_with_pending_recovery_is_replaced(self, manager) -> None:
        manager.pending_recoveries[f"{CHAT}:5"] = {
            "window_state": {"session_id": "x", "cwd": "/w"},
            "token": "t",
        }
        plan = link.plan_link(manager, TARGET, args(topic=5), ctx())
        assert plan["replaces"] == {"window_id": None, "pending_recovery": True}
        assert plan["topic"]["create"] is False


class FakeDeps(LinkDeps):
    def __init__(self, manager, *, fail_topic=False, hook_ok=True):
        self.windows: dict[str, TmuxWindow] = {}
        self.keys: list[tuple[str, str]] = []
        self.killed: list[str] = []
        self.topics: list[tuple[int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.posts: list[tuple[int, int, str]] = []
        self.fail_topic = fail_topic
        self.hook_ok = hook_ok
        self.state_at_hook = None
        deps = self

        async def create_window(cwd, name, start_claude=True):
            assert start_claude is False
            deps.windows["@20"] = TmuxWindow("@20", name, cwd, "zsh", "", "", "%20")
            return True, "created", name, "@20"

        async def send_keys(wid, text, enter=True, literal=True):
            deps.keys.append((wid, text))
            deps.windows[wid].pane_current_command = "claude"
            deps.windows[wid].pane_title = "✳ Nightly Report"
            return True

        async def find_window_by_id(wid):
            return deps.windows.get(wid)

        async def kill_window(wid):
            deps.killed.append(wid)
            return deps.windows.pop(wid, None) is not None

        tmux = SimpleNamespace(
            create_window=create_window,
            send_keys=send_keys,
            find_window_by_id=find_window_by_id,
            kill_window=kill_window,
        )
        super().__init__(tmux, "123456:SECRET-TOKEN", "claude")

    def agents(self):
        return AGENTS

    def context(self, session, cfg):
        return ctx()

    def run_hook(self, pane_id, session_id, cwd):
        assert pane_id == "%20"
        if not self.hook_ok:
            return "hook exit 1: Cannot determine tmux window"
        path = config.session_map_file
        data = json.loads(path.read_text()) if path.exists() else {}
        data["ccbot:@20"] = {"session_id": session_id, "cwd": cwd, "window_name": "n"}
        path.write_text(json.dumps(data))
        return "hook exit 0"

    async def create_topic(self, chat_id, name):
        if self.fail_topic:
            raise RuntimeError("Bad Request: not enough rights (123456:SECRET-TOKEN)")
        self.topics.append((chat_id, name))
        return 77

    async def delete_topic(self, chat_id, thread_id):
        self.deleted.append((chat_id, thread_id))

    async def post(self, chat_id, thread_id, text):
        self.posts.append((chat_id, thread_id, text))

    async def sleep(self, seconds):
        return None


@pytest.mark.asyncio
async def test_happy_path_binds_topic(manager) -> None:
    deps = FakeDeps(manager)
    result = await link.run_link(args(JOB), manager, deps, config)
    assert deps.keys == [("@20", f"claude attach {JOB}")]
    assert deps.topics == [(CHAT, "Nightly Report")]
    assert result == {
        "linked": True,
        "job_id": JOB,
        "session_id": SID,
        "name": "Nightly Report",
        "window_id": "@20",
        "window_name": "Nightly Report",
        "session_map_key": "ccbot:@20",
        "chat_id": CHAT,
        "route_id": CHAT,
        "thread_id": 77,
        "created_topic": True,
        "replaced": None,
    }
    reloaded = SessionManager()
    assert reloaded.get_window_for_thread(CHAT, 77) == "@20"
    assert reloaded.window_states["@20"] == WindowState(
        SID, "/work/b", "Nightly Report", bg_job_id=JOB
    )
    assert reloaded.group_chat_ids[f"{CHAT}:77"] == CHAT
    assert reloaded.topic_owners[f"{CHAT}:77"]["user_id"] == 111
    assert deps.posts and deps.posts[0][:2] == (CHAT, 77)


@pytest.mark.asyncio
async def test_rollback_when_topic_creation_fails(manager) -> None:
    deps = FakeDeps(manager, fail_topic=True)
    with pytest.raises(LinkError) as err:
        await link.run_link(args(JOB), manager, deps, config)
    assert deps.killed == ["@20"]
    assert "ccbot:@20" not in json.loads(config.session_map_file.read_text())
    reloaded = SessionManager()
    assert "@20" not in reloaded.window_states
    assert not list(reloaded.iter_thread_bindings())
    assert err.value.extra["rolled_back"] is True
    assert "orphan_topic" not in err.value.extra


@pytest.mark.asyncio
async def test_rollback_when_hook_does_not_register(manager) -> None:
    deps = FakeDeps(manager, hook_ok=False)
    with pytest.raises(LinkError, match="did not register") as err:
        await link.run_link(args(JOB), manager, deps, config)
    assert "hook exit 1: Cannot determine tmux window" in str(err.value)
    assert deps.killed == ["@20"]
    assert deps.topics == []


@pytest.mark.asyncio
async def test_existing_topic_with_pending_recovery_is_replaced(manager) -> None:
    manager.pending_recoveries[f"{CHAT}:5"] = {
        "window_state": {"session_id": "x", "cwd": "/w"},
        "token": "t",
    }
    manager._save_state()
    deps = FakeDeps(manager)
    result = await link.run_link(args(JOB, topic=5), manager, deps, config)
    assert deps.topics == []
    assert result["thread_id"] == 5
    assert result["created_topic"] is False
    assert result["replaced"] == {"window_id": None, "pending_recovery": True}
    reloaded = SessionManager()
    assert reloaded.get_window_for_thread(CHAT, 5) == "@20"
    assert f"{CHAT}:5" not in reloaded.pending_recoveries


def _run_main(argv, capsys) -> tuple[int, dict]:
    with pytest.raises(SystemExit) as exit_info:
        link.link_main(argv)
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1
    return int(exit_info.value.code or 0), json.loads(out[0])


def test_refuses_while_bot_holds_lock(manager, monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setattr(config, "config_dir", tmp_path)
    fd = try_lock(tmp_path / "bot.lock")
    assert fd is not None
    try:
        code, out = _run_main([JOB], capsys)
    finally:
        os.close(fd)
    assert code == 1
    assert out == {"error": "CCBot is running; stop it first"}


def test_dry_run_needs_no_lock_and_writes_nothing(
    manager, monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setattr(config, "config_dir", tmp_path)
    monkeypatch.setattr(session_mod, "session_manager", manager)
    monkeypatch.setattr(LinkDeps, "agents", lambda self: AGENTS)
    monkeypatch.setattr(LinkDeps, "context", lambda self, session, cfg: ctx())
    before = config.state_file.read_bytes()
    fd = try_lock(tmp_path / "bot.lock")
    try:
        code, out = _run_main([JOB, "--dry-run"], capsys)
    finally:
        if fd is not None:
            os.close(fd)
    assert code == 0
    assert out["dry_run"] is True
    assert out["target"]["job_id"] == JOB
    assert config.state_file.read_bytes() == before
    assert not config.session_map_file.exists()


def test_errors_never_print_the_token(manager, monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setattr(config, "config_dir", tmp_path)
    monkeypatch.setattr(config, "telegram_bot_token", "123456:SECRET-TOKEN")
    monkeypatch.setattr(session_mod, "session_manager", manager)

    def boom(self):
        raise LinkError("failed for 123456:SECRET-TOKEN")

    monkeypatch.setattr(LinkDeps, "agents", boom)
    code, out = _run_main([JOB], capsys)
    assert code == 1
    assert "SECRET" not in json.dumps(out)


def test_usage_error_exits_2(capsys) -> None:
    code, out = _run_main(["--topic", "abc"], capsys)
    assert code == 2
    assert "error" in out


@pytest.mark.asyncio
async def test_rollback_continues_after_a_failed_step(manager) -> None:
    deps = FakeDeps(manager, fail_topic=False)

    async def broken_kill(wid):
        raise RuntimeError("tmux gone")

    async def failing_post_bind(chat_id, name):
        deps.topics.append((chat_id, name))
        return 77

    deps.tmux.kill_window = broken_kill
    deps.create_topic = failing_post_bind  # type: ignore[method-assign]
    original_bind = manager.bind_thread

    def bind_fails(*a, **k):
        raise ValueError("bind failed")

    manager.bind_thread = bind_fails  # type: ignore[method-assign]
    try:
        with pytest.raises(LinkError) as err:
            await link.run_link(args(JOB), manager, deps, config)
    finally:
        manager.bind_thread = original_bind  # type: ignore[method-assign]
    extra = err.value.extra
    assert extra["orphan_window"] == "@20"
    assert any("tmux gone" in e for e in extra["rollback_errors"])
    # Later steps still ran: map entry dropped, topic deleted, records gone.
    assert "ccbot:@20" not in json.loads(config.session_map_file.read_text())
    assert deps.deleted == [(CHAT, 77)]
    assert f"{CHAT}:77" not in manager.group_chat_ids
    assert "@20" not in manager.window_states


@pytest.mark.asyncio
async def test_interrupt_still_rolls_back(manager) -> None:
    deps = FakeDeps(manager)

    async def interrupted(chat_id, name):
        raise KeyboardInterrupt

    deps.create_topic = interrupted  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        await link.run_link(args(JOB), manager, deps, config)
    assert deps.killed == ["@20"]
    assert "ccbot:@20" not in json.loads(config.session_map_file.read_text())
