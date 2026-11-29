"""Tmux session/window management via libtmux.

Wraps libtmux to provide async-friendly operations on a single tmux session:
  - list_windows / find_window_by_name: discover Claude Code windows.
  - capture_pane: read terminal content (plain or with ANSI colors).
  - send_keys: forward user input or control keys to a window.
  - create_window / kill_window: lifecycle management.
  - build_claude_command: the launch line, optionally with
    --dangerously-skip-permissions (Bypass mode) before --resume.

All blocking libtmux calls are wrapped in asyncio.to_thread().

Key class: TmuxManager (singleton instantiated as `tmux_manager`).
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

import libtmux

from .config import SENSITIVE_ENV_VARS, config

logger = logging.getLogger(__name__)

# Claude session IDs are UUIDs (JSONL filename stems)
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

# Added for windows launched in Bypass mode (CCBOT_PERMISSION_CHOICE).
BYPASS_PERMISSIONS_FLAG = "--dangerously-skip-permissions"


def build_claude_command(
    resume_session_id: str | None = None, skip_permissions: bool = False
) -> str:
    """Build the Claude launch line; callers validate resume_session_id first."""
    parts = [config.claude_command]
    if (
        skip_permissions
        and BYPASS_PERMISSIONS_FLAG not in config.claude_command.split()
    ):
        parts.append(BYPASS_PERMISSIONS_FLAG)
    if resume_session_id:
        parts += ["--resume", resume_session_id]
    return " ".join(parts)


def _tmux_literal(name: str) -> str:
    """Escape a window name for `new-window -n` / `rename-window`, which
    expand tmux formats: `#` must be written `##` to stay literal."""
    return name.replace("#", "##")


@dataclass
class TmuxWindow:
    """Information about a tmux window."""

    window_id: str
    window_name: str
    cwd: str  # Current working directory
    pane_current_command: str = ""  # Process running in active pane
    recovery_token: str = ""  # Identifies a journaled restore across bot crashes.
    pane_title: str = ""  # Active pane title (Claude sets "✳ <session name>").
    pane_id: str = ""  # Active pane id, e.g. "%12".


class TmuxManager:
    """Manages tmux windows for Claude Code sessions."""

    def __init__(self, session_name: str | None = None):
        """Initialize tmux manager.

        Args:
            session_name: Name of the tmux session to use (default from config)
        """
        self.session_name = session_name or config.tmux_session_name
        self._server: libtmux.Server | None = None

    @property
    def server(self) -> libtmux.Server:
        """Get or create tmux server connection."""
        if self._server is None:
            self._server = libtmux.Server()
        return self._server

    def get_session(self) -> libtmux.Session | None:
        """Get the tmux session if it exists."""
        try:
            return self.server.sessions.get(session_name=self.session_name)
        except Exception:
            return None

    def get_or_create_session(self) -> libtmux.Session:
        """Get existing session or create a new one."""
        session = self.get_session()
        if session:
            self._scrub_session_env(session)
            return session

        # Create new session with main window named specifically
        session = self.server.new_session(
            session_name=self.session_name,
            start_directory=str(Path.home()),
        )
        # Rename the default window to the main window name
        if session.windows:
            session.windows[0].rename_window(config.tmux_main_window_name)
        self._scrub_session_env(session)
        return session

    @staticmethod
    def _scrub_session_env(session: libtmux.Session) -> None:
        """Remove sensitive env vars from the tmux session environment.

        Prevents new windows (and their child processes like Claude Code)
        from inheriting secrets such as TELEGRAM_BOT_TOKEN.
        """
        for var in SENSITIVE_ENV_VARS:
            try:
                session.unset_environment(var)
            except Exception:
                pass  # var not set in session env — nothing to remove

    async def list_windows(self) -> list[TmuxWindow]:
        """List all windows in the session with their working directories.

        Returns:
            List of TmuxWindow with window info and cwd
        """

        def _sync_list_windows() -> list[TmuxWindow]:
            windows = []
            session = self.get_session()

            if not session:
                return windows

            for window in session.windows:
                name = window.window_name or ""
                # Skip the main window (placeholder window)
                if name == config.tmux_main_window_name:
                    continue

                try:
                    # Get the active pane's current path and command
                    pane = window.active_pane
                    if pane:
                        cwd = pane.pane_current_path or ""
                        pane_cmd = pane.pane_current_command or ""
                        pane_title = pane.pane_title or ""
                        pane_id = pane.pane_id or ""
                    else:
                        cwd = ""
                        pane_cmd = ""
                        pane_title = ""
                        pane_id = ""

                    windows.append(
                        TmuxWindow(
                            window_id=window.window_id or "",
                            window_name=name,
                            cwd=cwd,
                            pane_current_command=pane_cmd,
                            recovery_token=str(
                                window.show_option(
                                    "@ccbot-recovery-token", ignore_errors=True
                                )
                                or (
                                    name.removeprefix("__ccbot_recovery_")
                                    if name.startswith("__ccbot_recovery_")
                                    else ""
                                )
                            ),
                            pane_title=pane_title,
                            pane_id=pane_id,
                        )
                    )
                except Exception as e:
                    logger.debug(f"Error getting window info: {e}")

            return windows

        return await asyncio.to_thread(_sync_list_windows)

    async def session_identity(self) -> tuple[str, float]:
        """Identify this tmux session lifetime, including server/window-ID resets."""

        def identify() -> tuple[str, float]:
            session = self.get_session() or self.get_or_create_session()
            identity = session.show_option("@ccbot-instance-id", ignore_errors=True)
            if not identity:
                identity = str(uuid.uuid4())
                session.set_option("@ccbot-instance-id", identity)
            return str(identity), float(session.session_created or 0)

        return await asyncio.to_thread(identify)

    async def find_window_by_name(self, window_name: str) -> TmuxWindow | None:
        """Find a window by its name.

        Args:
            window_name: The window name to match

        Returns:
            TmuxWindow if found, None otherwise
        """
        windows = await self.list_windows()
        for window in windows:
            if window.window_name == window_name:
                return window
        logger.debug("Window not found by name: %s", window_name)
        return None

    async def find_window_by_id(self, window_id: str) -> TmuxWindow | None:
        """Find a window by its tmux window ID (e.g. '@0', '@12').

        Args:
            window_id: The tmux window ID to match

        Returns:
            TmuxWindow if found, None otherwise
        """
        windows = await self.list_windows()
        for window in windows:
            if window.window_id == window_id:
                return window
        logger.debug("Window not found by id: %s", window_id)
        return None

    async def capture_pane(self, window_id: str, with_ansi: bool = False) -> str | None:
        """Capture the visible text content of a window's active pane.

        Args:
            window_id: The window ID to capture
            with_ansi: If True, capture with ANSI color codes

        Returns:
            The captured text, or None on failure.
        """
        if with_ansi:
            # Use async subprocess to call tmux capture-pane -e for ANSI colors
            try:
                proc = await asyncio.create_subprocess_exec(
                    "tmux",
                    "capture-pane",
                    "-e",
                    "-p",
                    "-t",
                    window_id,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await proc.communicate()
                if proc.returncode == 0:
                    return stdout.decode("utf-8")
                logger.error(
                    f"Failed to capture pane {window_id}: {stderr.decode('utf-8')}"
                )
                return None
            except Exception as e:
                logger.error(f"Unexpected error capturing pane {window_id}: {e}")
                return None

        # Original implementation for plain text - wrap in thread
        def _sync_capture() -> str | None:
            session = self.get_session()
            if not session:
                return None
            try:
                window = session.windows.get(window_id=window_id)
                if not window:
                    return None
                pane = window.active_pane
                if not pane:
                    return None
                lines = pane.capture_pane()
                return "\n".join(lines) if isinstance(lines, list) else str(lines)
            except Exception as e:
                logger.error(f"Failed to capture pane {window_id}: {e}")
                return None

        return await asyncio.to_thread(_sync_capture)

    async def send_keys(
        self, window_id: str, text: str, enter: bool = True, literal: bool = True
    ) -> bool:
        """Send keys to a specific window.

        Args:
            window_id: The window ID to send to
            text: Text to send
            enter: Whether to press enter after the text
            literal: If True, send text literally. If False, interpret special keys
                     like "Up", "Down", "Left", "Right", "Escape", "Enter".

        Returns:
            True if successful, False otherwise
        """
        if literal and enter:
            # Split into text + delay + Enter via libtmux.
            # Claude Code's TUI sometimes interprets a rapid-fire Enter
            # (arriving in the same input batch as the text) as a newline
            # rather than submit.  A 500ms gap lets the TUI process the
            # text before receiving Enter.
            def _send_literal(chars: str) -> bool:
                session = self.get_session()
                if not session:
                    logger.error("No tmux session found")
                    return False
                try:
                    window = session.windows.get(window_id=window_id)
                    if not window:
                        logger.error(f"Window {window_id} not found")
                        return False
                    pane = window.active_pane
                    if not pane:
                        logger.error(f"No active pane in window {window_id}")
                        return False
                    pane.send_keys(chars, enter=False, literal=True)
                    return True
                except Exception as e:
                    logger.error(f"Failed to send keys to window {window_id}: {e}")
                    return False

            def _send_enter() -> bool:
                session = self.get_session()
                if not session:
                    return False
                try:
                    window = session.windows.get(window_id=window_id)
                    if not window:
                        return False
                    pane = window.active_pane
                    if not pane:
                        return False
                    pane.send_keys("", enter=True, literal=False)
                    return True
                except Exception as e:
                    logger.error(f"Failed to send Enter to window {window_id}: {e}")
                    return False

            # Claude Code's ! command mode: send "!" first so the TUI
            # switches to bash mode, wait 1s, then send the rest.
            if text.startswith("!"):
                if not await asyncio.to_thread(_send_literal, "!"):
                    return False
                rest = text[1:]
                if rest:
                    await asyncio.sleep(1.0)
                    if not await asyncio.to_thread(_send_literal, rest):
                        return False
            else:
                if not await asyncio.to_thread(_send_literal, text):
                    return False
            await asyncio.sleep(0.5)
            return await asyncio.to_thread(_send_enter)

        # Other cases: special keys (literal=False) or no-enter
        def _sync_send_keys() -> bool:
            session = self.get_session()
            if not session:
                logger.error("No tmux session found")
                return False

            try:
                window = session.windows.get(window_id=window_id)
                if not window:
                    logger.error(f"Window {window_id} not found")
                    return False

                pane = window.active_pane
                if not pane:
                    logger.error(f"No active pane in window {window_id}")
                    return False

                pane.send_keys(text, enter=enter, literal=literal)
                return True

            except Exception as e:
                logger.error(f"Failed to send keys to window {window_id}: {e}")
                return False

        return await asyncio.to_thread(_sync_send_keys)

    async def rename_window(self, window_id: str, new_name: str) -> bool:
        """Rename a tmux window by its ID."""

        def _sync_rename() -> bool:
            session = self.get_session()
            if not session:
                return False
            try:
                window = session.windows.get(window_id=window_id)
                if not window:
                    return False
                window.rename_window(_tmux_literal(new_name))
                logger.info("Renamed window %s to '%s'", window_id, new_name)
                return True
            except Exception as e:
                logger.error(f"Failed to rename window {window_id}: {e}")
                return False

        return await asyncio.to_thread(_sync_rename)

    async def kill_window(self, window_id: str) -> bool:
        """Kill a tmux window by its ID."""

        def _sync_kill() -> bool:
            session = self.get_session()
            if not session:
                return False
            try:
                window = session.windows.get(window_id=window_id)
                if not window:
                    return False
                window.kill()
                logger.info("Killed window %s", window_id)
                return True
            except Exception as e:
                logger.error(f"Failed to kill window {window_id}: {e}")
                return False

        return await asyncio.to_thread(_sync_kill)

    async def respawn_pane(self, window_id: str, cwd: str) -> bool:
        """Replace whatever runs in a window's active pane with a fresh shell.

        Keeps the window (and its ID) but kills the pane's processes. The
        tmux default shell is passed explicitly: without a command tmux would
        rerun the pane's original command, which for a recovery window is a
        `claude --resume` of the conversation.
        """

        def _sync_respawn() -> bool:
            session = self.get_session()
            if not session:
                return False
            try:
                window = session.windows.get(window_id=window_id)
                if not window or not window.active_pane:
                    return False
                shell = self.server.cmd("show-options", "-gv", "default-shell")
                args = ["-k"]
                if cwd:
                    args += ["-c", cwd]
                if shell.stdout and shell.stdout[0].strip():
                    args.append(shell.stdout[0].strip())
                result = window.active_pane.cmd("respawn-pane", *args)
                if result.stderr:
                    logger.error(
                        "Failed to respawn pane in %s: %s",
                        window_id,
                        " ".join(result.stderr),
                    )
                    return False
                logger.info("Respawned pane in window %s", window_id)
                return True
            except Exception as e:
                logger.error(f"Failed to respawn pane in {window_id}: {e}")
                return False

        return await asyncio.to_thread(_sync_respawn)

    async def create_window(
        self,
        work_dir: str,
        window_name: str | None = None,
        start_claude: bool = True,
        resume_session_id: str | None = None,
        recovery_token: str | None = None,
        skip_permissions: bool = False,
    ) -> tuple[bool, str, str, str]:
        """Create a new tmux window and optionally start Claude Code.

        Args:
            work_dir: Working directory for the new window
            window_name: Optional window name (defaults to directory name)
            start_claude: Whether to start claude command
            resume_session_id: If set, append --resume <id> to claude command
            recovery_token: Journal token attached before launching a restore.
            skip_permissions: Launch Claude with --dangerously-skip-permissions.

        Returns:
            Tuple of (success, message, window_name, window_id)
        """
        # Validate directory first
        path = Path(work_dir).expanduser().resolve()
        if not path.exists():
            return False, f"Directory does not exist: {work_dir}", "", ""
        if not path.is_dir():
            return False, f"Not a directory: {work_dir}", "", ""

        # resume_session_id is interpolated into a shell command line below;
        # it comes from JSONL filenames on disk, but validate defensively —
        # Claude session IDs are always UUIDs.
        if resume_session_id and not _UUID_RE.fullmatch(resume_session_id):
            logger.error("Rejecting non-UUID resume_session_id: %r", resume_session_id)
            return False, "Invalid session ID for resume", "", ""
        if recovery_token and (
            not _UUID_RE.fullmatch(recovery_token)
            or not resume_session_id
            or not start_claude
        ):
            return False, "Invalid recovery launch", "", ""
        if skip_permissions and not start_claude:
            return False, "Invalid launch options", "", ""

        # Create window name, adding suffix if name already exists
        final_window_name = window_name if window_name else path.name

        # Check for existing window name
        base_name = final_window_name
        counter = 2
        while await self.find_window_by_name(final_window_name):
            final_window_name = f"{base_name}-{counter}"
            counter += 1

        # Create window in thread
        def _create_and_start() -> tuple[bool, str, str, str]:
            session = self.get_or_create_session()
            try:
                # Create new window
                window = session.new_window(
                    window_name=(
                        f"__ccbot_recovery_{recovery_token}"
                        if recovery_token
                        else _tmux_literal(final_window_name)
                    ),
                    start_directory=str(path),
                    # The identifiable window and its resume command are one
                    # tmux operation, so a bot crash cannot strand a shell that
                    # a retry would mistake for an already launched Claude.
                    window_shell=(
                        build_claude_command(resume_session_id, skip_permissions)
                        if recovery_token
                        else None
                    ),
                )

                wid = window.window_id or ""

                # Prevent Claude Code from overriding window name
                window.set_option("allow-rename", "off")
                if recovery_token:
                    window.set_option("@ccbot-recovery-token", recovery_token)
                    window.rename_window(_tmux_literal(final_window_name))

                # Start Claude Code if requested
                if start_claude and not recovery_token:
                    pane = window.active_pane
                    if pane:
                        pane.send_keys(
                            build_claude_command(resume_session_id, skip_permissions),
                            enter=True,
                        )

                logger.info(
                    "Created window '%s' (id=%s) at %s mode=%s",
                    final_window_name,
                    wid,
                    path,
                    "bypass" if skip_permissions else "normal",
                )
                return (
                    True,
                    f"Created window '{final_window_name}' at {path}",
                    final_window_name,
                    wid,
                )

            except Exception as e:
                logger.error(f"Failed to create window: {e}")
                return False, f"Failed to create window: {e}", "", ""

        return await asyncio.to_thread(_create_and_start)


# Global instance with default session name
tmux_manager = TmuxManager()
