"""Background job lookup — which Claude daemon job a topic window shows.

A topic window can display a Claude Code background session (started with
`claude --bg`, `/background` or the left arrow) instead of running one
itself: the window runs `claude attach <job>` or the original TUI parked on
the job. This module reads ~/.claude/sessions/<pid>.json to find live jobs,
and classifies what a window shows from its foreground command and title.

This module must NOT import config.py: `ccbot link` and tests use it before
or without the bot's configuration. Process helpers are shared with hook.py.

Key components: BgJob, live_jobs(), find_live_job(), has_live_interactive(),
view_state(), attach_command(), viewer_window_ids().
"""

import json
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

from .hook import (
    _is_attach_to_job,
    _pane_for_pid,
    _parked_viewer_pids,
    _proc_matches,
)

# Claude daemon job ids are 8 lowercase hex chars; always use fullmatch.
JOB_ID_RE = re.compile(r"[0-9a-f]{8}")

SHELL_NAMES = frozenset(
    {"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "tcsh", "csh"}
)

# Claude Code titles its terminal "<status glyph> <name>", e.g. "✳ my-agent".
_RE_TITLE = re.compile(r"(\S)\s+(.+?)\s*")


@dataclass(frozen=True)
class BgJob:
    """A live Claude daemon job (background session)."""

    job_id: str
    session_id: str
    name: str
    cwd: str
    pid: int


def sessions_dir() -> Path:
    """Return Claude Code's per-process session registry directory."""
    return Path.home() / ".claude" / "sessions"


def _records() -> list[dict]:
    """Return every readable ~/.claude/sessions/*.json record."""
    try:
        files = sorted(sessions_dir().glob("*.json"))
    except OSError:
        return []
    records: list[dict] = []
    for path in files:
        try:
            info = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(info, dict):
            records.append(info)
    return records


def _alive(info: dict) -> bool:
    pid = info.get("pid")
    return (
        isinstance(pid, int) and pid > 1 and _proc_matches(pid, info.get("procStart"))
    )


def live_jobs() -> list[BgJob]:
    """Return live background jobs, skipping spare and dead processes."""
    jobs: list[BgJob] = []
    for info in _records():
        job_id = info.get("jobId")
        session_id = info.get("sessionId")
        if (
            info.get("kind") != "bg"
            or not isinstance(job_id, str)
            or not JOB_ID_RE.fullmatch(job_id)
            or info.get("spare") is True
            or not isinstance(session_id, str)
            or not session_id
            or not _alive(info)
        ):
            continue
        name = info.get("name")
        cwd = info.get("cwd")
        jobs.append(
            BgJob(
                job_id=job_id,
                session_id=session_id,
                name=name if isinstance(name, str) else "",
                cwd=cwd if isinstance(cwd, str) else "",
                pid=int(info["pid"]),
            )
        )
    return jobs


def find_live_job(*, job_id: str = "", session_id: str = "") -> BgJob | None:
    """Return the live job with this job id or current session id."""
    if not job_id and not session_id:
        return None
    for job in live_jobs():
        if job_id and job.job_id != job_id:
            continue
        if session_id and job.session_id != session_id:
            continue
        return job
    return None


def has_live_interactive(session_id: str) -> bool:
    """Check whether a live, unparked interactive process runs session_id."""
    if not session_id:
        return False
    return any(
        info.get("kind") == "interactive"
        and not info.get("parkedJobId")
        and info.get("sessionId") == session_id
        and _alive(info)
        for info in _records()
    )


def is_shell(cmd: str) -> bool:
    """Check whether a pane's foreground command is a login or plain shell."""
    return os.path.basename(cmd.strip()).lstrip("-") in SHELL_NAMES


def title_text(title: str) -> str | None:
    """Return the name in a Claude-style title ("✳ name"), else None."""
    match = _RE_TITLE.fullmatch(title.strip())
    if match is None or match.group(1).isalnum():
        return None
    return match.group(2)


def view_state(
    cmd: str, title: str, job: BgJob | None, *, agent_view: bool = False
) -> str:
    """Classify what a topic window bound to a background job shows.

    Returns "shell" (the viewer exited to a shell), "stopped" (the job is not
    running), "other" (agent view, or a Claude title naming another session)
    or "ok". The title check is skipped when the job has no name.
    """
    if is_shell(cmd):
        return "shell"
    if job is None:
        return "stopped"
    if agent_view:
        return "other"
    shown = title_text(title)
    if job.name and shown is not None and shown != job.name:
        return "other"
    return "ok"


def claude_binary(cmd: str) -> str:
    """Return the executable of a configured Claude command line."""
    try:
        parts = shlex.split(cmd)
    except ValueError:
        parts = []
    return parts[0] if parts else "claude"


def attach_command(cmd: str, job_id: str) -> str:
    """Build the shell command that opens job_id in the current terminal."""
    if not JOB_ID_RE.fullmatch(job_id):
        raise ValueError(f"Invalid background job id: {job_id!r}")
    return f"{shlex.quote(claude_binary(cmd))} attach {job_id}"


def _attach_pids(job_id: str) -> list[int]:
    """Return pids of `claude attach <job_id>` processes."""
    pids: list[int] = []
    try:
        procs = list(Path("/proc").iterdir())
    except OSError:
        return pids
    for proc in procs:
        if not proc.name.isdigit():
            continue
        try:
            raw = (proc / "cmdline").read_bytes()
        except OSError:
            continue
        argv = [a.decode(errors="replace") for a in raw.split(b"\0") if a]
        if _is_attach_to_job(argv, job_id):
            pids.append(int(proc.name))
    return pids


def viewer_window_ids(job_id: str, panes: dict[int, tuple[str, str, str]]) -> set[str]:
    """Return window ids of panes that show job_id (parked TUI or attach).

    panes maps pane pid -> (session_name, window_id, window_name), as built
    from `tmux list-panes -F '#{pane_pid}:#{session_name}:#{window_id}:...'`.
    """
    if not JOB_ID_RE.fullmatch(job_id) or not panes:
        return set()
    found: set[str] = set()
    for pid in [*_parked_viewer_pids(job_id), *_attach_pids(job_id)]:
        pane = _pane_for_pid(pid, panes)
        if pane is not None:
            found.add(pane[1])
    return found
