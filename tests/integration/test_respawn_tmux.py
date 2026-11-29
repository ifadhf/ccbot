"""respawn_pane on an isolated tmux server: same window, fresh default shell.

Never touches the production `ccbot` tmux socket.
"""

import asyncio
import shutil
import uuid

import libtmux
import pytest

from ccbot.tmux_manager import TmuxManager


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is unavailable")
async def test_respawn_keeps_window_id_and_starts_a_shell(tmp_path):
    socket_name = "ccbot-respawn-test-" + uuid.uuid4().hex
    server = libtmux.Server(socket_name=socket_name, config_file="/dev/null")
    try:
        session = server.new_session(session_name="ccbot", window_name="__main__")
        server.cmd("set-option", "-g", "default-shell", "/bin/sh")
        # A window whose original command is not a shell, like a recovery
        # window launched with `claude --resume`.
        window = session.new_window(window_name="viewer", window_shell="sleep 300")
        wid = window.window_id or ""
        tmux = TmuxManager("ccbot")
        tmux._server = server
        assert await tmux.respawn_pane(wid, str(tmp_path))
        for _ in range(40):
            w = await tmux.find_window_by_id(wid)
            if w is not None and w.pane_current_command == "sh":
                break
            await asyncio.sleep(0.05)
        assert w is not None
        assert w.window_id == wid
        assert w.pane_current_command == "sh"
        assert w.cwd == str(tmp_path)
        assert not await tmux.respawn_pane("@999", str(tmp_path))
    finally:
        server.kill()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is unavailable")
async def test_window_names_keep_hash_literal(tmp_path):
    socket_name = "ccbot-names-test-" + uuid.uuid4().hex
    server = libtmux.Server(socket_name=socket_name, config_file="/dev/null")
    try:
        server.new_session(session_name="ccbot", window_name="__main__")
        tmux = TmuxManager("ccbot")
        tmux._server = server
        ok, _, name, wid = await tmux.create_window(
            str(tmp_path), "issue #12 ##x #{session_name}", start_claude=False
        )
        assert ok
        assert name == "issue #12 ##x #{session_name}"
        w = await tmux.find_window_by_id(wid)
        assert w is not None and w.window_name == name
        assert await tmux.rename_window(wid, "renamed #3")
        w = await tmux.find_window_by_id(wid)
        assert w is not None and w.window_name == "renamed #3"
    finally:
        server.kill()
