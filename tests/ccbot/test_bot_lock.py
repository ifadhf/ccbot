"""Tests for the bot.lock single-writer lock."""

import os

from ccbot.bot_lock import lock, try_lock


def test_second_try_lock_fails_until_closed(tmp_path) -> None:
    path = tmp_path / "bot.lock"
    first = try_lock(path)
    assert first is not None
    assert try_lock(path) is None
    os.close(first)
    second = try_lock(path)
    assert second is not None
    os.close(second)


def test_lock_fd_is_not_inherited(tmp_path) -> None:
    fd = lock(tmp_path / "bot.lock")
    try:
        assert os.get_inheritable(fd) is False
        assert oct(os.stat(tmp_path / "bot.lock").st_mode & 0o777) == "0o600"
    finally:
        os.close(fd)
