"""bot.lock is taken only on the bot path of `ccbot`, never by `ccbot hook`."""

import io
import os
from types import SimpleNamespace

import ccbot.bot as bot_module
import ccbot.main as main_module
from ccbot.bot_lock import try_lock
from ccbot.config import config
from ccbot.tmux_manager import tmux_manager


def test_hook_does_not_create_bot_lock(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(config, "config_dir", tmp_path)
    monkeypatch.setenv("CCBOT_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["ccbot", "hook"])
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    main_module.main()
    assert not (tmp_path / "bot.lock").exists()


def test_bot_path_holds_bot_lock_while_running(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(config, "config_dir", tmp_path)
    monkeypatch.setattr("sys.argv", ["ccbot"])
    monkeypatch.setattr(
        tmux_manager,
        "get_or_create_session",
        lambda: SimpleNamespace(session_name="ccbot"),
    )
    held_during_run: list[bool] = []

    def run_polling(**kwargs) -> None:
        probe = try_lock(tmp_path / "bot.lock")
        held_during_run.append(probe is None)
        if probe is not None:
            os.close(probe)

    monkeypatch.setattr(
        bot_module, "create_bot", lambda: SimpleNamespace(run_polling=run_polling)
    )
    try:
        main_module.main()
        assert held_during_run == [True]
        fd = main_module._bot_lock_fd
        assert fd is not None and os.get_inheritable(fd) is False
    finally:
        if main_module._bot_lock_fd is not None:
            os.close(main_module._bot_lock_fd)
            main_module._bot_lock_fd = None
