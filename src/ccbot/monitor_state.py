"""Monitor state persistence — tracks byte offsets for each session.

Persists TrackedSession records (session_id, file_path, last_byte_offset)
to ~/.ccbot/monitor_state.json so the session monitor can resume
incremental reading after restarts without re-sending old messages.

Output that was read but not delivered yet holds the saved offset back with a
DeliveryReceipt, so a restart reads it again instead of losing it.

Key classes: MonitorState, TrackedSession, DeliveryReceipt.
"""

import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class TrackedSession:
    """State for a tracked Claude Code session."""

    session_id: str
    file_path: str  # Path to .jsonl file
    last_byte_offset: int = 0  # Byte offset for incremental reading

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for JSON serialization."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TrackedSession":
        """Create from dict."""
        return cls(
            session_id=data.get("session_id", ""),
            file_path=data.get("file_path", ""),
            last_byte_offset=data.get("last_byte_offset", 0),
        )


class DeliveryReceipt:
    """Keeps a session's saved offset at or before output still to be delivered.

    It starts with one holder. Everyone who keeps the output for later calls
    retain(), and every holder calls release() once the output is delivered or
    given up. Do not release on cancellation: that is what makes the next
    start read the output again.
    """

    def __init__(self, state: "MonitorState", session_id: str, offset: int) -> None:
        self.session_id = session_id
        self.offset = offset
        self._state = state
        self._holders = 1

    def retain(self) -> "DeliveryReceipt":
        self._holders += 1
        return self

    def release(self) -> None:
        self._holders -= 1
        if self._holders == 0:
            self._state.drop_receipt(self)


@dataclass
class MonitorState:
    """Persistent state for the session monitor.

    Stores tracking information for all monitored sessions
    to prevent duplicate notifications after restarts.
    """

    state_file: Path
    tracked_sessions: dict[str, TrackedSession] = field(default_factory=dict)
    _dirty: bool = field(default=False, repr=False)
    _receipts: set[DeliveryReceipt] = field(
        default_factory=set, repr=False, compare=False
    )

    def load(self) -> None:
        """Load state from file."""
        if not self.state_file.exists():
            logger.debug(f"State file does not exist: {self.state_file}")
            return

        try:
            data = json.loads(self.state_file.read_text())
            sessions = data.get("tracked_sessions", {})
            self.tracked_sessions = {
                k: TrackedSession.from_dict(v) for k, v in sessions.items()
            }
            logger.info(
                f"Loaded {len(self.tracked_sessions)} tracked sessions from state"
            )
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            logger.warning(f"Failed to load state file: {e}")
            self.tracked_sessions = {}

    def save(self) -> None:
        """Save state to file atomically.

        A session with undelivered output is saved with the offset where that
        output begins.
        """
        from .utils import atomic_write_json

        sessions = {k: v.to_dict() for k, v in self.tracked_sessions.items()}
        for receipt in self._receipts:
            session = sessions.get(receipt.session_id)
            if session is not None:
                session["last_byte_offset"] = min(
                    session["last_byte_offset"], receipt.offset
                )
        data = {"tracked_sessions": sessions}

        try:
            atomic_write_json(self.state_file, data)
            self._dirty = False
            logger.debug(
                "Saved %d tracked sessions to state", len(self.tracked_sessions)
            )
        except OSError as e:
            logger.error("Failed to save state file: %s", e)

    def hold(self, session_id: str, offset: int) -> DeliveryReceipt:
        """Keep the saved offset of a session at or before offset."""
        receipt = DeliveryReceipt(self, session_id, offset)
        self._receipts.add(receipt)
        self._dirty = True
        return receipt

    def drop_receipt(self, receipt: DeliveryReceipt) -> None:
        """Called by the receipt when its last holder released it."""
        self._receipts.discard(receipt)
        self._dirty = True

    def get_session(self, session_id: str) -> TrackedSession | None:
        """Get tracked session by ID."""
        return self.tracked_sessions.get(session_id)

    def update_session(self, session: TrackedSession) -> None:
        """Update or add a tracked session."""
        self.tracked_sessions[session.session_id] = session
        self._dirty = True

    def remove_session(self, session_id: str) -> None:
        """Remove a tracked session."""
        if session_id in self.tracked_sessions:
            del self.tracked_sessions[session_id]
            self._dirty = True

    def save_if_dirty(self) -> None:
        """Save state only if it has been modified."""
        if self._dirty:
            self.save()
