"""Input guard for topic windows that show a Claude background session.

A topic bound to a background session types into a viewer (`claude attach
<job>` or a TUI parked on the job). The viewer can leave the job: back to a
shell (Ctrl+Z, Escape in agent view), into Claude's agent view, where Enter
starts a NEW agent, or onto another session. Before user input is typed into
such a window, this module checks what the window shows:

  - "shell": reattach automatically (type `claude attach <job>` into the
    shell), then let the message through with a short note.
  - "other" (agent view or another session) and "stopped" (job not running):
    hold the message and offer a Reattach button (callback bg:ra:<window>),
    which respawns the pane and reattaches.

Normal windows (no background job) are never affected. The guard never
writes session_map.json; only a successful reattach does.

Key functions: check_bound_window(), hold_if_off_screen(), reattach(),
handle_reattach_callback(), reattach_keyboard().
"""

import asyncio
import logging
from dataclasses import dataclass

from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..bg_jobs import JOB_ID_RE, BgJob, attach_command, find_live_job, is_shell
from ..bg_jobs import view_state as classify_view
from ..config import config
from ..session import WindowState, session_manager
from ..terminal_parser import is_agent_view
from ..tmux_manager import tmux_manager
from .callback_data import CB_BG_REATTACH
from .message_sender import run_in_background, safe_edit, safe_reply

logger = logging.getLogger(__name__)

# Seconds before a second look at a window that is not "ok" (a viewer that is
# still drawing, or a title that lags). Tests set 0.
RECHECK_DELAY = 1.0
# Reattach: pause after respawning, poll interval and total wait for "ok".
RESPAWN_SETTLE = 0.5
REATTACH_POLL = 0.5
REATTACH_TIMEOUT = 10.0

_reattach_locks: dict[str, asyncio.Lock] = {}


@dataclass(frozen=True)
class GuardResult:
    """What a bound window shows: job id ("" for a normal window) and state."""

    job_id: str
    state: str  # "ok", "shell", "other" or "stopped"
    job: BgJob | None


@dataclass(frozen=True)
class ReattachResult:
    ok: bool
    reason: str
    job_id: str
    name: str


async def _observe(window_id: str, job_id: str) -> tuple[str, BgJob | None]:
    """Classify the window once. A missing window counts as "ok" here:
    the caller's own send path reports it. A pane that cannot be captured
    counts as "other": typing blind into it is not safe."""
    job = await asyncio.to_thread(find_live_job, job_id=job_id)
    w = await tmux_manager.find_window_by_id(window_id)
    if w is None:
        return "ok", job
    agent_view = False
    if job is not None and not is_shell(w.pane_current_command):
        pane = await tmux_manager.capture_pane(window_id)
        agent_view = pane is None or is_agent_view(pane)
    state = classify_view(
        w.pane_current_command, w.pane_title, job, agent_view=agent_view
    )
    return state, job


async def check_bound_window(window_id: str) -> GuardResult:
    """Check what a topic window shows before typing into it."""
    job_id = await session_manager.bg_job_id_for_window(window_id)
    if not job_id:
        return GuardResult("", "ok", None)
    state, job = await _observe(window_id, job_id)
    if state != "ok":
        await asyncio.sleep(RECHECK_DELAY)
        state, job = await _observe(window_id, job_id)
    return GuardResult(job_id, state, job)


def reattach_keyboard(window_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Reattach", callback_data=f"{CB_BG_REATTACH}{window_id}"
                )
            ]
        ]
    )


def _name(job: BgJob | None, window_id: str) -> str:
    if job is not None and job.name:
        return job.name
    return session_manager.get_display_name(window_id)


def hold_text(state: str, name: str, job_id: str) -> str:
    """The notice for a held message."""
    if state == "shell":
        return (
            "Not sent. The window for this topic is back at a shell, so background "
            f"session '{name}' ({job_id}) is not on screen. Tap Reattach to open it "
            "again, then resend."
        )
    if state == "stopped":
        return (
            f"Not sent. Background session {job_id} is not running. Tap Reattach "
            "to restart it in this window, then resend."
        )
    return (
        "Not sent. The window shows Claude's agent view or another session instead "
        f"of '{name}' ({job_id}); typing there could start a new agent. Tap Reattach "
        "to reopen it (this closes what the window shows now), then resend."
    )


async def guard_window(
    window_id: str, *, reattach_shell: bool = True
) -> tuple[bool, str]:
    """Check a bound window and reattach from a shell.

    Returns (hold, notice): hold=True means do not type into the window and
    show notice with reattach_keyboard(); hold=False with a notice means the
    window was reattached and the input may go through. With
    reattach_shell=False (the last check right before typing) a shell is
    held instead, so one message never triggers two reattaches or notes.
    """
    result = await check_bound_window(window_id)
    if result.state == "ok":
        return False, ""
    name = _name(result.job, window_id)
    if result.state == "shell" and reattach_shell:
        attached = await reattach(window_id)
        if attached.ok:
            return False, (
                f"Background session '{attached.name}' ({attached.job_id}) was off "
                "screen; reattached and delivered your message."
            )
        logger.warning(
            "Auto-reattach of %s in %s failed: %s",
            result.job_id,
            window_id,
            attached.reason,
        )
    return True, hold_text(result.state, name, result.job_id)


async def hold_if_off_screen(
    message: Message, window_id: str, *, reattach_shell: bool = True
) -> bool:
    """Return True (and reply) when input for window_id must be held.

    Handlers call it once after resolving the window and, when they await
    other work before typing, again with reattach_shell=False right before
    the send (cheap for normal windows: no job, no tmux calls).
    """
    hold, notice = await guard_window(window_id, reattach_shell=reattach_shell)
    if hold:
        logger.info("Held input for %s: background session off screen", window_id)
        await safe_reply(message, notice, reply_markup=reattach_keyboard(window_id))
        return True
    if notice:
        # The caller types next; that must not wait for Telegram
        run_in_background(safe_reply(message, notice), "Reattach note")
    return False


async def reattach(window_id: str) -> ReattachResult:
    """Open the window's background job again with `claude attach <job>`.

    From a shell the command is typed into it. Otherwise the pane is
    respawned first, which closes what it shows now (a viewer or another
    session). On success session_map and the window state follow the job's
    current session id.
    """
    lock = _reattach_locks.setdefault(window_id, asyncio.Lock())
    async with lock:
        ws = session_manager.window_states.get(window_id)
        job_id = await session_manager.bg_job_id_for_window(window_id)
        display = session_manager.get_display_name(window_id)
        if ws is None or not JOB_ID_RE.fullmatch(job_id):
            return ReattachResult(
                False, "no background session is recorded for this window", "", display
            )
        try:
            command = attach_command(config.claude_command, job_id)
        except ValueError as e:
            return ReattachResult(False, str(e), job_id, display)
        w = await tmux_manager.find_window_by_id(window_id)
        if w is None:
            return ReattachResult(False, "the window no longer exists", job_id, display)
        state, job = await _observe(window_id, job_id)
        name = job.name if job is not None and job.name else display
        if state == "ok" and job is not None:
            # A stale button, or another tap already reattached: nothing to do.
            return await _finish_reattach(window_id, ws, job_id, job, display)

        if not is_shell(w.pane_current_command):
            if not await tmux_manager.respawn_pane(window_id, ws.cwd or w.cwd):
                return ReattachResult(False, "could not reset the window", job_id, name)
            await asyncio.sleep(RESPAWN_SETTLE)
        if not await tmux_manager.send_keys(window_id, command):
            return ReattachResult(False, "could not type into the window", job_id, name)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + REATTACH_TIMEOUT
        state = ""
        while True:
            state, job = await _observe(window_id, job_id)
            if state == "ok" and job is not None:
                break
            if loop.time() >= deadline:
                reason = {
                    "stopped": "the background session is not running",
                    "shell": "claude attach did not start",
                    "other": "the window still shows another view",
                }.get(state, "the session did not appear")
                return ReattachResult(False, reason, job_id, name)
            await asyncio.sleep(REATTACH_POLL)

        return await _finish_reattach(window_id, ws, job_id, job, display)


async def _finish_reattach(
    window_id: str, ws: WindowState, job_id: str, job: BgJob, display: str
) -> ReattachResult:
    """Point session_map and the window state at the job's current session."""
    if job.session_id != ws.session_id:
        await session_manager.override_session_map_entry(
            window_id, job.session_id, job.cwd, display
        )
        ws.session_id = job.session_id
        ws.cwd = job.cwd or ws.cwd
    ws.bg_job_id = job_id
    session_manager._save_state()
    logger.info("Background job %s is on screen in %s", job_id, window_id)
    return ReattachResult(True, "", job_id, job.name or display)


async def handle_reattach_callback(
    query: CallbackQuery, route_id: int, thread_id: int | None, data: str
) -> None:
    """Handle the Reattach button (bg:ra:<window>)."""
    window_id = data[len(CB_BG_REATTACH) :]
    bound = (
        session_manager.get_window_for_thread(route_id, thread_id)
        if thread_id is not None
        else None
    )
    if not window_id or bound != window_id:
        run_in_background(
            query.answer("This control belongs to another session.", show_alert=True),
            "Button answer",
        )
        return
    run_in_background(query.answer("Reattaching…"), "Button answer")
    result = await reattach(window_id)
    if result.ok:
        await safe_edit(
            query,
            f"Reattached to '{result.name}' ({result.job_id}). Send your message again.",
        )
    else:
        await safe_edit(
            query,
            f"Reattach failed: {result.reason}. If the session was removed, "
            "use /unbind to start a new conversation here.",
        )
