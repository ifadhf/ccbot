"""`ccbot link` — bind a running Claude background session to a Telegram topic.

    ccbot link TARGET [--name NAME] [--topic THREAD_ID] [--chat-id ID]
                      [--user ID] [--dry-run]

TARGET is a job id, a session id (or a hex prefix of 8+ chars), or a name
from `claude agents --json`. The command opens a window in tmux session
`ccbot` running `claude attach <job>`, registers it through the real
`ccbot hook`, creates the forum topic (unless --topic names an existing
one) and writes the binding through SessionManager.

It refuses to change anything while the bot runs: the bot holds
<CCBOT_DIR>/bot.lock and would overwrite state.json. --dry-run resolves the
target and prints the plan without the lock and without writing anything.

Output: one JSON object on stdout; hints on stderr. Exit 0 on success,
1 when refused or failed, 2 on a usage error.

Key functions: link_main(), resolve_target(), plan_link(), apply_link().
"""

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from .bg_jobs import (
    JOB_ID_RE,
    attach_command,
    claude_binary,
    is_shell,
    title_text,
    viewer_window_ids,
)

if TYPE_CHECKING:
    from .session import SessionManager

AGENTS_TIMEOUT = 60.0
HOOK_TIMEOUT = 15.0
ATTACH_TIMEOUT = 20.0
ATTACH_POLL = 0.5
TOPIC_NAME_MAX = 128
WINDOW_NAME_MAX = 64

_HEX_RE = re.compile(r"[0-9a-f]+")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class LinkError(Exception):
    """A refusal or failure, reported as {"error": message, **extra}."""

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.extra = extra


class UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="ccbot link",
        description=(
            "Bind a running Claude background session to a CCBot topic. "
            "Stop the bot first (it holds bot.lock); --dry-run works while it runs."
        ),
    )
    parser.add_argument("target", help="job id, session id, or session name")
    parser.add_argument("--name", help="topic name (default: the session name)")
    parser.add_argument(
        "--topic", type=int, help="bind this existing topic instead of creating one"
    )
    parser.add_argument("--chat-id", type=int, help="forum group chat id")
    parser.add_argument("--user", type=int, help="Telegram user id (route/owner)")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan and change nothing"
    )
    return parser


# ── Target resolution ─────────────────────────────────────────────────────


def _candidate(agent: dict) -> dict:
    return {
        key: agent.get(key) for key in ("id", "kind", "name", "state", "cwd", "pid")
    }


def resolve_target(agents: list[dict], query: str) -> dict:
    """Pick one agent from `claude agents --json` for query, or raise LinkError."""
    q = query.strip()
    if not q:
        raise LinkError("Empty target")
    rows = [a for a in agents if isinstance(a, dict)]
    lowered = q.lower()

    def name(a: dict) -> str:
        value = a.get("name")
        return value if isinstance(value, str) else ""

    def text(a: dict, key: str) -> str:
        value = a.get(key)
        return value if isinstance(value, str) else ""

    steps: list[list[dict]] = []
    if JOB_ID_RE.fullmatch(q):
        steps.append([a for a in rows if text(a, "id") == q])
    if _UUID_RE.fullmatch(q):
        steps.append([a for a in rows if text(a, "sessionId") == q])
    if len(q) >= 8 and _HEX_RE.fullmatch(q):
        steps.append(
            [
                a
                for a in rows
                if text(a, "id").startswith(q) or text(a, "sessionId").startswith(q)
            ]
        )
    steps.append([a for a in rows if name(a) == q])
    steps.append([a for a in rows if name(a).lower() == lowered])
    steps.append([a for a in rows if lowered in name(a).lower()])

    for matches in steps:
        if len(matches) > 1:
            raise LinkError(
                f"'{q}' matches {len(matches)} sessions; use a job id",
                candidates=[_candidate(a) for a in matches],
            )
        if matches:
            return _check_target(matches[0])
    raise LinkError(f"No running session matches '{q}'")


def _check_target(agent: dict) -> dict:
    label = agent.get("name") or agent.get("id") or agent.get("sessionId")
    if agent.get("kind") == "interactive":
        raise LinkError(
            f"'{label}' is an interactive session. Only background sessions can be "
            "linked: run /background in it (or press the left arrow on an empty "
            "prompt), then link the new background job id.",
            candidates=[_candidate(agent)],
        )
    job_id = agent.get("id")
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
        raise LinkError(f"'{label}' has no background job id")
    if not isinstance(agent.get("pid"), int):
        raise LinkError(
            f"Background session {job_id} is not running (no process); "
            f"start it with `claude attach {job_id}` or remove it with "
            f"`claude rm {job_id}`"
        )
    sid = agent.get("sessionId")
    if not isinstance(sid, str) or not _UUID_RE.fullmatch(sid):
        raise LinkError(f"Background session {job_id} has no valid session id")
    cwd = agent.get("cwd")
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        raise LinkError(f"Background session {job_id} has no working directory")
    return agent


# ── Plan ──────────────────────────────────────────────────────────────────


@dataclass
class LinkContext:
    """Live facts plan_link needs, gathered once (injectable for tests)."""

    tmux_session: str
    session_exists: bool
    session_identity: str
    panes: dict[int, tuple[str, str, str]] = field(default_factory=dict)
    chat_scoped: bool = True
    owner_lock: bool = False
    allowed_users: set[int] = field(default_factory=set)


def _cap(name: str, limit: int) -> str:
    return name.strip()[:limit].strip()


def plan_link(
    manager: "SessionManager", target: dict, args: argparse.Namespace, ctx: LinkContext
) -> dict:
    """Check every precondition and return the link plan, or raise LinkError."""
    job_id: str = target["id"]
    sid: str = target["sessionId"]

    for route_id, thread_id, wid in manager.iter_thread_bindings():
        state = manager.window_states.get(wid)
        if state is not None and (state.session_id == sid or state.bg_job_id == job_id):
            raise LinkError(
                f"Background session {job_id} is already linked to window {wid} "
                f"(topic {route_id}:{thread_id})",
                window_id=wid,
                thread_id=thread_id,
            )
    viewers = sorted(viewer_window_ids(job_id, ctx.panes))
    if viewers:
        raise LinkError(
            f"Background session {job_id} is already shown in window(s) "
            f"{', '.join(viewers)} of tmux session '{ctx.tmux_session}'; bind that "
            "window from a topic instead",
            window_ids=viewers,
        )

    if not ctx.session_exists:
        raise LinkError(
            f"tmux session '{ctx.tmux_session}' does not exist; start CCBot once first"
        )
    if (
        not ctx.session_identity
        or ctx.session_identity != manager.tmux_session_identity
    ):
        raise LinkError(
            f"tmux session '{ctx.tmux_session}' is not the one in CCBot's state "
            "(@ccbot-instance-id differs); start CCBot once so it recovers, then retry"
        )

    if args.chat_id is not None:
        chat_id = args.chat_id
    else:
        chats = sorted({v for v in manager.group_chat_ids.values() if v < 0})
        if len(chats) != 1:
            raise LinkError(
                "Pass --chat-id: "
                + ("no forum group is known" if not chats else "several groups known"),
                chat_ids=chats,
            )
        chat_id = chats[0]

    route_user: int | None = None
    route_id: int
    if ctx.chat_scoped:
        route_id = chat_id
    else:
        if args.user is not None:
            route_id = int(args.user)
        else:
            seen = set(manager.thread_bindings) | {
                int(key.split(":", 1)[0])
                for key, value in manager.group_chat_ids.items()
                if value == chat_id
            }
            users = sorted(seen & ctx.allowed_users)
            if len(users) != 1:
                raise LinkError("Pass --user: cannot tell which user", user_ids=users)
            route_id = users[0]
        route_user = route_id

    owner: int | None = None
    if ctx.owner_lock:
        if args.user is not None:
            owner = args.user
        elif route_user is not None:
            owner = route_user
        elif len(ctx.allowed_users) == 1:
            owner = next(iter(ctx.allowed_users))

    topic_name = _cap(args.name or target.get("name") or "", TOPIC_NAME_MAX)
    if not topic_name:
        topic_name = f"agent-{job_id}"
    window_name = _cap(topic_name, WINDOW_NAME_MAX)

    replaces: dict[str, Any] | None = None
    if args.topic is not None:
        key = f"{route_id}:{args.topic}"
        if key not in manager.group_chat_ids:
            raise LinkError(f"Topic {args.topic} is not known for route {route_id}")
        if manager.group_chat_ids[key] != chat_id:
            raise LinkError(f"Topic {args.topic} belongs to another chat")
        old = manager.get_window_for_thread(route_id, args.topic)
        live = {pane[1] for pane in ctx.panes.values()}
        if old is not None and old in live:
            raise LinkError(
                f"Topic {args.topic} is bound to live window {old}; /unbind it first",
                window_id=old,
            )
        pending = key in manager.pending_recoveries
        if old is not None or pending:
            replaces = {"window_id": old, "pending_recovery": pending}

    return {
        "target": {
            "job_id": job_id,
            "session_id": sid,
            "name": target.get("name") or "",
            "cwd": target["cwd"],
            "state": target.get("state"),
        },
        "chat_id": chat_id,
        "route_id": route_id,
        "owner": owner,
        "topic": {
            "thread_id": args.topic,
            "name": topic_name,
            "create": args.topic is None,
        },
        "window_name": window_name,
        "tmux_session": ctx.tmux_session,
        "replaces": replaces,
    }


# ── Apply ─────────────────────────────────────────────────────────────────


class LinkDeps:
    """Side effects of `ccbot link`; tests replace them with fakes."""

    def __init__(self, tmux: Any, token: str, claude_cmd: str) -> None:
        self.tmux = tmux
        self.token = token
        self.claude_cmd = claude_cmd

    def agents(self) -> list[dict]:
        result = subprocess.run(
            [claude_binary(self.claude_cmd), "agents", "--json"],
            capture_output=True,
            text=True,
            timeout=AGENTS_TIMEOUT,
        )
        if result.returncode != 0:
            raise LinkError(
                f"claude agents --json failed: {result.stderr.strip()[:300]}"
            )
        data = json.loads(result.stdout)
        if not isinstance(data, list):
            raise LinkError("claude agents --json did not return a list")
        return data

    def context(self, session: str, cfg: Any) -> LinkContext:
        exists = (
            subprocess.run(
                ["tmux", "has-session", "-t", f"={session}"], capture_output=True
            ).returncode
            == 0
        )
        identity = ""
        panes: dict[int, tuple[str, str, str]] = {}
        if exists:
            identity = subprocess.run(
                [
                    "tmux",
                    "show-options",
                    "-qv",
                    "-t",
                    f"={session}:",
                    "@ccbot-instance-id",
                ],
                capture_output=True,
                text=True,
            ).stdout.strip()
            listing = subprocess.run(
                [
                    "tmux",
                    "list-panes",
                    "-s",
                    "-t",
                    f"={session}",
                    "-F",
                    "#{pane_pid}:#{session_name}:#{window_id}:#{window_name}",
                ],
                capture_output=True,
                text=True,
            ).stdout
            for line in listing.splitlines():
                parts = line.split(":", 3)
                if len(parts) == 4 and parts[0].isdigit():
                    panes[int(parts[0])] = (parts[1], parts[2], parts[3])
        return LinkContext(
            tmux_session=session,
            session_exists=exists,
            session_identity=identity,
            panes=panes,
            chat_scoped=cfg.chat_scoped_topics,
            owner_lock=cfg.topic_owner_lock,
            allowed_users=set(cfg.allowed_users),
        )

    def run_hook(self, pane_id: str, session_id: str, cwd: str) -> str:
        """Run the real SessionStart hook for pane_id; return a short outcome."""
        from .hook import _find_ccbot_path

        payload = {
            "hook_event_name": "SessionStart",
            "session_id": session_id,
            "cwd": cwd,
        }
        try:
            result = subprocess.run(
                [_find_ccbot_path(), "hook"],
                input=json.dumps(payload),
                env={**os.environ, "TMUX_PANE": pane_id},
                capture_output=True,
                text=True,
                timeout=HOOK_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"hook failed to run: {type(e).__name__}: {e}"
        tail = " | ".join(result.stderr.strip().splitlines()[-3:])[-300:]
        return f"hook exit {result.returncode}" + (f": {tail}" if tail else "")

    async def create_topic(self, chat_id: int, name: str) -> int:
        from telegram import Bot

        async with Bot(self.token) as bot:
            topic = await bot.create_forum_topic(chat_id=chat_id, name=name)
        return topic.message_thread_id

    async def delete_topic(self, chat_id: int, thread_id: int) -> None:
        from telegram import Bot

        async with Bot(self.token) as bot:
            await bot.delete_forum_topic(chat_id=chat_id, message_thread_id=thread_id)

    async def post(self, chat_id: int, thread_id: int, text: str) -> None:
        from telegram import Bot

        async with Bot(self.token) as bot:
            await bot.send_message(
                chat_id=chat_id, message_thread_id=thread_id, text=text
            )

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def _scrub(text: str, token: str) -> str:
    return text.replace(token, "***") if token else text


async def _wait_for_attach(deps: LinkDeps, wid: str, name: str) -> Any:
    """Wait until the window runs the viewer: two polls in a row not at a
    shell, with the session's title or a non-Claude title."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ATTACH_TIMEOUT
    streak = 0
    while True:
        w = await deps.tmux.find_window_by_id(wid)
        if w is None:
            raise LinkError("The new window closed before claude attach started")
        shown = title_text(w.pane_title)
        if not is_shell(w.pane_current_command) and (
            shown is None or not name or shown == name
        ):
            streak += 1
            if streak >= 2:
                return w
        else:
            streak = 0
        if loop.time() >= deadline:
            raise LinkError(
                "claude attach did not open the session in the new window "
                f"(shows {w.pane_current_command!r}, title {w.pane_title!r})"
            )
        await deps.sleep(ATTACH_POLL)


def _read_map(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


async def apply_link(manager: "SessionManager", plan: dict, deps: LinkDeps) -> dict:
    """Create the window, register it, create the topic and bind it."""
    from .config import config
    from .session import WindowState

    target = plan["target"]
    job_id, sid, cwd = target["job_id"], target["session_id"], target["cwd"]
    chat_id, route_id = plan["chat_id"], plan["route_id"]
    map_key = ""
    wid = ""
    thread_id: int | None = plan["topic"]["thread_id"]
    created_topic = False
    try:
        ok, message, window_name, wid = await deps.tmux.create_window(
            cwd, plan["window_name"], start_claude=False
        )
        if not ok or not wid:
            raise LinkError(f"Could not create the window: {message}")
        map_key = f"{config.tmux_session_name}:{wid}"
        if not await deps.tmux.send_keys(wid, attach_command(deps.claude_cmd, job_id)):
            raise LinkError("Could not type claude attach into the new window")
        window = await _wait_for_attach(deps, wid, target["name"])
        if not window.pane_id:
            raise LinkError("Could not read the new window's pane id")
        hook_outcome = await asyncio.to_thread(deps.run_hook, window.pane_id, sid, cwd)
        entry = _read_map(config.session_map_file).get(map_key)
        if not isinstance(entry, dict) or entry.get("session_id") != sid:
            raise LinkError(
                f"ccbot hook did not register {map_key} for session {sid}"
                + (f" ({hook_outcome})" if hook_outcome else "")
            )

        if thread_id is None:
            thread_id = await deps.create_topic(chat_id, plan["topic"]["name"])
            created_topic = True

        manager.window_states[wid] = WindowState(
            sid, cwd, window_name, bg_job_id=job_id
        )
        manager.set_group_chat_id(route_id, thread_id, chat_id)
        if plan["owner"] is not None:
            manager.claim_topic(chat_id, thread_id, plan["owner"], None, "")
        if plan["replaces"] is not None:
            manager.unbind_thread(route_id, thread_id)
        manager.bind_thread(route_id, thread_id, wid, window_name)
    except BaseException as exc:
        # Also on Ctrl+C or cancellation: undo first, then let it propagate.
        result = await _rollback(
            manager, deps, wid, map_key, chat_id, route_id, thread_id, created_topic
        )
        if isinstance(exc, LinkError):
            exc.extra.update(result)
            raise
        if not isinstance(exc, Exception):
            raise
        raise LinkError(f"{type(exc).__name__}: {exc}", **result) from exc

    try:
        await deps.post(
            chat_id,
            thread_id,
            f"Linked to background session '{target['name'] or job_id}' ({job_id}). "
            "Messages in this topic go to it.",
        )
    except Exception as exc:  # the binding is done; the note is best effort
        print(
            f"note: could not post in the topic: {_scrub(str(exc), deps.token)}",
            file=sys.stderr,
        )

    return {
        "linked": True,
        "job_id": job_id,
        "session_id": sid,
        "name": target["name"],
        "window_id": wid,
        "window_name": window_name,
        "session_map_key": map_key,
        "chat_id": chat_id,
        "route_id": route_id,
        "thread_id": thread_id,
        "created_topic": created_topic,
        "replaced": plan["replaces"],
    }


async def _rollback(
    manager: "SessionManager",
    deps: LinkDeps,
    wid: str,
    map_key: str,
    chat_id: int,
    route_id: int,
    thread_id: int | None,
    created_topic: bool,
) -> dict:
    """Undo what apply_link created; return what could not be undone.

    Each step runs on its own, so one failure does not skip the rest.
    """
    leftovers: dict[str, Any] = {"rolled_back": True}
    errors: list[str] = []

    async def step(label: str, action: Any) -> bool:
        try:
            result = action()
            if asyncio.iscoroutine(result):
                result = await result
            return result is not False
        except Exception as e:
            errors.append(f"{label}: {type(e).__name__}: {_scrub(str(e), deps.token)}")
            return False

    def drop_state() -> None:
        for route, tid, bound in list(manager.iter_thread_bindings()):
            if bound == wid:
                manager.unbind_thread(route, tid)
        if manager.window_states.pop(wid, None) is not None:
            manager._save_state()

    def drop_map_entry() -> bool:
        manager._mutate_session_map_locked(
            lambda session_map: session_map.pop(map_key, None) is not None
        )
        return True

    def drop_topic_records() -> None:
        manager.topic_owners.pop(f"{chat_id}:{thread_id}", None)
        manager.group_chat_ids.pop(f"{route_id}:{thread_id}", None)
        manager._save_state()

    if wid:
        await step("state", drop_state)
        if not await step("window", lambda: deps.tmux.kill_window(wid)):
            leftovers["orphan_window"] = wid
    if map_key:
        await step("session_map", lambda: asyncio.to_thread(drop_map_entry))
    if created_topic and thread_id is not None:
        await step("topic records", drop_topic_records)
        if not await step("topic", lambda: deps.delete_topic(chat_id, thread_id)):
            leftovers["orphan_topic"] = {"chat_id": chat_id, "thread_id": thread_id}
    if errors:
        leftovers["rollback_errors"] = errors
    return leftovers


# ── CLI ───────────────────────────────────────────────────────────────────


def _emit(result: dict, code: int, token: str = "") -> NoReturn:
    print(_scrub(json.dumps(result, ensure_ascii=False), token))
    sys.exit(code)


async def run_link(
    args: argparse.Namespace, manager: "SessionManager", deps: LinkDeps, cfg: Any
) -> dict:
    agents = await asyncio.to_thread(deps.agents)
    target = resolve_target(agents, args.target)
    ctx = await asyncio.to_thread(deps.context, cfg.tmux_session_name, cfg)
    plan = plan_link(manager, target, args, ctx)
    if args.dry_run:
        return {"dry_run": True, **plan}
    return await apply_link(manager, plan, deps)


def link_main(argv: list[str] | None = None) -> None:
    """Entry point for `ccbot link`."""
    parser = build_parser()
    try:
        args = parser.parse_args(sys.argv[2:] if argv is None else argv)
    except UsageError as e:
        print(parser.format_usage(), file=sys.stderr, end="")
        _emit({"error": str(e)}, 2)

    try:
        from .config import config
    except ValueError as e:
        _emit({"error": f"CCBot configuration: {e}"}, 1)

    token = config.telegram_bot_token
    lock_fd: int | None = None
    if not args.dry_run:
        from .bot_lock import try_lock

        lock_fd = try_lock(config.config_dir / "bot.lock")
        if lock_fd is None:
            print(
                "hint: systemctl --user stop ccbot, then run ccbot link again",
                file=sys.stderr,
            )
            _emit({"error": "CCBot is running; stop it first"}, 1)

    try:
        from .session import session_manager
        from .tmux_manager import tmux_manager

        deps = LinkDeps(tmux_manager, token, config.claude_command)
        result = asyncio.run(run_link(args, session_manager, deps, config))
    except LinkError as e:
        _emit({"error": _scrub(str(e), token), **e.extra}, 1, token)
    except Exception as e:
        _emit({"error": _scrub(f"{type(e).__name__}: {e}", token)}, 1, token)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
    if result.get("dry_run"):
        print(
            "hint: stop CCBot, then run the same command without --dry-run",
            file=sys.stderr,
        )
    _emit(result, 0, token)
