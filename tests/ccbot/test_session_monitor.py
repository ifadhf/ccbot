"""Unit tests for SessionMonitor JSONL reading and offset handling."""

import asyncio
import json
import time
from datetime import UTC, datetime

import pytest

from ccbot import session_monitor
from ccbot.monitor_state import TrackedSession
from ccbot.session_monitor import SessionMonitor, find_start_offset


class TestReadNewLinesOffsetRecovery:
    """Tests for _read_new_lines offset corruption recovery."""

    @pytest.fixture
    def monitor(self, tmp_path):
        """Create a SessionMonitor with temp state file."""
        return SessionMonitor(
            projects_path=tmp_path / "projects",
            state_file=tmp_path / "monitor_state.json",
        )

    @pytest.mark.asyncio
    async def test_mid_line_offset_recovery(self, monitor, tmp_path, make_jsonl_entry):
        """Recover from corrupted offset pointing mid-line."""
        # Create JSONL file with two valid lines
        jsonl_file = tmp_path / "session.jsonl"
        entry1 = make_jsonl_entry(msg_type="assistant", content="first message")
        entry2 = make_jsonl_entry(msg_type="assistant", content="second message")
        jsonl_file.write_text(
            json.dumps(entry1) + "\n" + json.dumps(entry2) + "\n",
            encoding="utf-8",
        )

        # Calculate offset pointing into the middle of line 1
        line1_bytes = len(json.dumps(entry1).encode("utf-8")) // 2
        session = TrackedSession(
            session_id="test-session",
            file_path=str(jsonl_file),
            last_byte_offset=line1_bytes,  # Mid-line (corrupted)
        )

        # Read should recover and return empty (offset moved to next line)
        result = await monitor._read_new_lines(session, jsonl_file)

        # Should return empty list (recovery skips to next line, no new content yet)
        assert result == []

        # Offset should now point to start of line 2
        line1_full = len(json.dumps(entry1).encode("utf-8")) + 1  # +1 for newline
        assert session.last_byte_offset == line1_full

    @pytest.mark.asyncio
    async def test_valid_offset_reads_normally(
        self, monitor, tmp_path, make_jsonl_entry
    ):
        """Normal reading when offset points to line start."""
        jsonl_file = tmp_path / "session.jsonl"
        entry1 = make_jsonl_entry(msg_type="assistant", content="first")
        entry2 = make_jsonl_entry(msg_type="assistant", content="second")
        jsonl_file.write_text(
            json.dumps(entry1) + "\n" + json.dumps(entry2) + "\n",
            encoding="utf-8",
        )

        # Offset at 0 should read both lines
        session = TrackedSession(
            session_id="test-session",
            file_path=str(jsonl_file),
            last_byte_offset=0,
        )

        result = await monitor._read_new_lines(session, jsonl_file)

        assert len(result) == 2
        assert session.last_byte_offset == jsonl_file.stat().st_size

    @pytest.mark.asyncio
    async def test_poison_line_skipped(self, monitor, tmp_path, make_jsonl_entry):
        """A complete (newline-terminated) but corrupt line must be skipped.

        Regression: previously any unparseable line was treated as a partial
        write and retried forever, permanently stalling the session.
        """
        jsonl_file = tmp_path / "session.jsonl"
        good = make_jsonl_entry(msg_type="assistant", content="ok")
        jsonl_file.write_text(
            json.dumps(good) + "\n" + "{corrupt json!!!\n" + json.dumps(good) + "\n",
            encoding="utf-8",
        )
        session = TrackedSession(
            session_id="test-session",
            file_path=str(jsonl_file),
            last_byte_offset=0,
        )

        result = await monitor._read_new_lines(session, jsonl_file)

        # Both good lines returned; offset advanced past the poison line
        assert len(result) == 2
        assert session.last_byte_offset == jsonl_file.stat().st_size

    @pytest.mark.asyncio
    async def test_partial_line_at_eof_retried(
        self, monitor, tmp_path, make_jsonl_entry
    ):
        """An unterminated line at EOF is a partial write — retry next cycle."""
        jsonl_file = tmp_path / "session.jsonl"
        good = make_jsonl_entry(msg_type="assistant", content="ok")
        good_line = json.dumps(good) + "\n"
        jsonl_file.write_text(good_line + '{"type": "assis', encoding="utf-8")
        session = TrackedSession(
            session_id="test-session",
            file_path=str(jsonl_file),
            last_byte_offset=0,
        )

        result = await monitor._read_new_lines(session, jsonl_file)

        assert len(result) == 1
        # Offset stops at the partial line, not EOF
        assert session.last_byte_offset == len(good_line.encode("utf-8"))

        # Writer completes the line — next cycle picks it up
        with open(jsonl_file, "a", encoding="utf-8") as f:
            f.write('tant", "message": {"content": "done"}}\n')
        result2 = await monitor._read_new_lines(session, jsonl_file)
        assert len(result2) == 1
        assert session.last_byte_offset == jsonl_file.stat().st_size

    @pytest.mark.asyncio
    async def test_truncation_detection(self, monitor, tmp_path, make_jsonl_entry):
        """Detect file truncation and reset offset."""
        jsonl_file = tmp_path / "session.jsonl"
        entry = make_jsonl_entry(msg_type="assistant", content="content")
        jsonl_file.write_text(json.dumps(entry) + "\n", encoding="utf-8")

        # Set offset beyond file size (simulates truncation)
        session = TrackedSession(
            session_id="test-session",
            file_path=str(jsonl_file),
            last_byte_offset=9999,  # Beyond file size
        )

        result = await monitor._read_new_lines(session, jsonl_file)

        # Should reset offset to 0 and read the line
        assert session.last_byte_offset == jsonl_file.stat().st_size
        assert len(result) == 1


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


class TestNewSessionStart:
    """A new session skips old history but not a reply that beat the first poll."""

    @pytest.fixture
    def project(self, tmp_path):
        project = tmp_path / "projects" / "-work"
        project.mkdir(parents=True)
        return project

    @pytest.fixture
    def monitor(self, tmp_path, project, monkeypatch):
        monitor = SessionMonitor(
            projects_path=project.parent,
            state_file=tmp_path / "monitor_state.json",
        )
        self.session_map: dict[str, str] = {}

        async def load_map():
            return dict(self.session_map)

        async def no_cwds():
            return set()

        monkeypatch.setattr(monitor, "_load_current_session_map", load_map)
        monkeypatch.setattr(monitor, "_get_active_cwds", no_cwds)
        return monitor

    @pytest.fixture
    def write(self, project, make_jsonl_entry):
        def _write(session_id: str, *entries: tuple[float, str]) -> None:
            with (project / f"{session_id}.jsonl").open("a") as f:
                for epoch, text in entries:
                    entry = make_jsonl_entry(
                        content=[{"type": "text", "text": text}],
                        timestamp=_iso(epoch),
                    )
                    f.write(json.dumps(entry) + "\n")
                # Claude Code ends each turn with entries that have no timestamp
                f.write(json.dumps({"type": "mode", "mode": "normal"}) + "\n")

        return _write

    async def _poll(self, monitor) -> list[str]:
        current = await monitor._detect_and_cleanup_changes()
        messages = await monitor.check_for_updates(set(current.values()))
        return [m.text for m in messages]

    @pytest.mark.asyncio
    async def test_reply_before_first_poll_is_delivered_once(self, monitor, write):
        assert await self._poll(monitor) == []
        self.session_map["@1"] = "new"
        write("new", (time.time(), "Hi!"))

        assert await self._poll(monitor) == ["Hi!"]
        assert await self._poll(monitor) == []

    @pytest.mark.asyncio
    async def test_progress_notes_are_delivered_with_thinking_hidden(
        self, monitor, project, make_jsonl_entry, make_thinking_block, monkeypatch
    ):
        monkeypatch.setattr(session_monitor.config, "show_thinking", False)
        self.session_map["@1"] = "s"
        with (project / "s.jsonl").open("w") as f:
            for display, thinking in (
                ("updates", ""),
                ("updates", "Tests pass, deploying next."),
                (None, "private reasoning"),
            ):
                entry = make_jsonl_entry(
                    content=[make_thinking_block(thinking)],
                    timestamp=_iso(time.time()),
                )
                if display:
                    entry["thinkingDisplay"] = display
                f.write(json.dumps(entry) + "\n")

        assert await self._poll(monitor) == ["Tests pass, deploying next."]

    @pytest.mark.asyncio
    async def test_transcript_created_some_polls_after_the_session(
        self, monitor, write
    ):
        self.session_map["@1"] = "new"
        assert await self._poll(monitor) == []
        replied_at = time.time()
        assert await self._poll(monitor) == []
        write("new", (replied_at, "Hi!"))

        assert await self._poll(monitor) == ["Hi!"]

    @pytest.mark.asyncio
    async def test_resumed_history_is_not_replayed(self, monitor, write):
        write("old", (time.time() - 3600, "old reply"))
        self.session_map["@1"] = "old"
        assert await self._poll(monitor) == []

        write("old", (time.time(), "new reply"))
        assert await self._poll(monitor) == ["new reply"]

    @pytest.mark.asyncio
    async def test_returning_to_a_session_does_not_replay_it(self, monitor, write):
        self.session_map["@1"] = "a"
        write("a", (time.time(), "from a"))
        assert await self._poll(monitor) == ["from a"]
        self.session_map["@1"] = "b"
        assert await self._poll(monitor) == []
        assert await self._poll(monitor) == []
        self.session_map["@1"] = "a"

        assert await self._poll(monitor) == []

    def test_offset_search_grows_past_a_small_tail(self, project, write, monkeypatch):
        monkeypatch.setattr(session_monitor, "_START_SCAN_BYTES", 16)
        write("s", (100.0, "old é"))
        path = project / "s.jsonl"
        old_entry_end = len(path.read_bytes().splitlines(keepends=True)[0])
        write("s", (200.0, "new é"), (201.0, "newer"))

        assert find_start_offset(path, 150.0) == old_entry_end
        assert find_start_offset(path, 50.0) == 0

    @pytest.mark.asyncio
    async def test_broken_transcript_does_not_lose_other_output(
        self, monitor, write, monkeypatch
    ):
        self.session_map.update({"@1": "good", "@2": "bad"})
        assert await self._poll(monitor) == []
        write("good", (time.time(), "from good"))
        write("bad", (time.time(), "from bad"))
        read = monitor._read_new_lines

        async def read_or_fail(session, file_path):
            if session.session_id == "bad":
                raise ValueError("broken")
            return await read(session, file_path)

        monkeypatch.setattr(monitor, "_read_new_lines", read_or_fail)
        assert await self._poll(monitor) == ["from good"]

    @pytest.mark.asyncio
    async def test_stop_between_reading_and_delivery_rewinds(
        self, monitor, write, monkeypatch
    ):
        self.session_map["@1"] = "s"
        write("s", (time.time(), "one"))
        await monitor._detect_and_cleanup_changes()
        reading = asyncio.Event()

        async def hang(session_id, entries):
            reading.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(monitor, "_follow_continuations", hang)
        task = asyncio.create_task(monitor.check_for_updates({"s"}))
        await reading.wait()
        assert monitor.state.get_session("s").last_byte_offset > 0
        task.cancel()
        monitor.stop()
        saved = json.loads(monitor.state.state_file.read_text())
        assert saved["tracked_sessions"]["s"]["last_byte_offset"] == 0
