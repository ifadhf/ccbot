"""Single-writer lock for CCBot state: <CCBOT_DIR>/bot.lock.

The bot holds an exclusive flock on bot.lock for its whole lifetime.
`ccbot link` takes the same lock before it touches state.json, so it
refuses to run while the bot is up (the bot would overwrite its changes).

The descriptor is close-on-exec: the bot may start the tmux server, and an
inherited descriptor would keep the lock held after the bot exits.

Key functions: try_lock(), lock().
"""

import fcntl
import os
from pathlib import Path


def _open(path: Path) -> int:
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)


def try_lock(path: Path) -> int | None:
    """Take the lock without waiting. Returns the open fd, or None if held."""
    fd = _open(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def lock(path: Path) -> int:
    """Take the lock, waiting until it is free. Returns the open fd."""
    fd = _open(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except BaseException:
        os.close(fd)
        raise
    return fd
