"""Tests for background job lookup and window view classification."""

import json

import pytest

import ccbot.bg_jobs as bg_jobs
from ccbot.bg_jobs import BgJob


@pytest.fixture
def registry(monkeypatch, tmp_path):
    """A fake ~/.claude/sessions; every pid is alive unless listed as dead."""
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    dead: set[int] = set()
    monkeypatch.setattr(bg_jobs, "sessions_dir", lambda: sessions)
    monkeypatch.setattr(bg_jobs, "_proc_matches", lambda pid, start: pid not in dead)

    def write(pid: int, **fields) -> None:
        (sessions / f"{pid}.json").write_text(json.dumps({"pid": pid, **fields}))

    write.dead = dead  # type: ignore[attr-defined]
    write.dir = sessions  # type: ignore[attr-defined]
    return write


JOB = BgJob("45b698c5", "45b698c5-0f12-4c9c-ba76-72c74b852ab2", "agent-x", "/w", 700)


class TestLiveJobs:
    def test_finds_bg_job(self, registry) -> None:
        registry(
            700,
            kind="bg",
            jobId="45b698c5",
            sessionId="s-1",
            name="agent-x",
            cwd="/w",
        )
        assert bg_jobs.live_jobs() == [BgJob("45b698c5", "s-1", "agent-x", "/w", 700)]

    def test_skips_spare_dead_interactive_and_invalid(self, registry) -> None:
        registry(701, kind="bg", jobId="aaaaaaaa", sessionId="s-2", spare=True)
        registry(702, kind="bg", jobId="bbbbbbbb", sessionId="s-3")
        registry.dead.add(702)
        registry(703, kind="interactive", sessionId="s-4", parkedJobId="cccccccc")
        registry(704, kind="bg", jobId="NOT-A-ID", sessionId="s-5")
        registry(705, kind="bg", jobId="dddddddd", sessionId="")
        (registry.dir / "706.json").write_text("{broken")
        registry(1, kind="bg", jobId="eeeeeeee", sessionId="s-6")
        assert bg_jobs.live_jobs() == []

    def test_missing_name_is_empty(self, registry) -> None:
        registry(700, kind="bg", jobId="45b698c5", sessionId="s-1")
        assert bg_jobs.live_jobs()[0].name == ""

    def test_find_live_job(self, registry) -> None:
        registry(700, kind="bg", jobId="45b698c5", sessionId="s-1", name="a")
        registry(701, kind="bg", jobId="aaaaaaaa", sessionId="s-2", name="b")
        assert bg_jobs.find_live_job(job_id="aaaaaaaa").session_id == "s-2"  # type: ignore[union-attr]
        assert bg_jobs.find_live_job(session_id="s-1").job_id == "45b698c5"  # type: ignore[union-attr]
        assert bg_jobs.find_live_job(session_id="s-9") is None
        assert bg_jobs.find_live_job() is None

    def test_has_live_interactive(self, registry) -> None:
        registry(800, kind="interactive", sessionId="s-1")
        registry(801, kind="interactive", sessionId="s-2", parkedJobId="45b698c5")
        registry(802, kind="interactive", sessionId="s-3")
        registry.dead.add(802)
        assert bg_jobs.has_live_interactive("s-1")
        assert not bg_jobs.has_live_interactive("s-2")
        assert not bg_jobs.has_live_interactive("s-3")
        assert not bg_jobs.has_live_interactive("")


class TestTitleAndShell:
    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            ("✳ agent-x", "agent-x"),
            ("⠂ Some long title  ", "Some long title"),
            ("claude attach 45b698c5", None),
            ("3 awaiting input · claude agents", None),
            ("user@host:~", None),
            ("", None),
        ],
    )
    def test_title_text(self, title: str, expected: str | None) -> None:
        assert bg_jobs.title_text(title) == expected

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            ("zsh", True),
            ("-zsh", True),
            ("/bin/bash", True),
            ("claude", False),
            ("", False),
        ],
    )
    def test_is_shell(self, cmd: str, expected: bool) -> None:
        assert bg_jobs.is_shell(cmd) is expected


class TestViewState:
    @pytest.mark.parametrize(
        ("cmd", "title", "job", "agent_view", "expected"),
        [
            ("zsh", "✳ agent-x", JOB, False, "shell"),
            ("zsh", "", None, False, "shell"),
            ("claude", "✳ agent-x", None, False, "stopped"),
            ("claude", "✳ agent-x", JOB, True, "other"),
            ("claude", "✳ another-agent", JOB, False, "other"),
            ("claude", "✳ agent-x", JOB, False, "ok"),
            ("claude", "claude attach 45b698c5", JOB, False, "ok"),
            ("node", "", JOB, False, "ok"),
        ],
    )
    def test_matrix(self, cmd, title, job, agent_view, expected) -> None:
        assert bg_jobs.view_state(cmd, title, job, agent_view=agent_view) == expected

    def test_nameless_job_skips_title_check(self) -> None:
        job = BgJob("45b698c5", "s", "", "/w", 1)
        assert bg_jobs.view_state("claude", "✳ whatever", job) == "ok"


class TestAttachCommand:
    def test_uses_configured_binary(self) -> None:
        assert (
            bg_jobs.attach_command("'/opt/my claude/bin/claude' --flag", "45b698c5")
            == "'/opt/my claude/bin/claude' attach 45b698c5"
        )

    def test_defaults_to_claude(self) -> None:
        assert bg_jobs.attach_command("", "45b698c5") == "claude attach 45b698c5"
        assert bg_jobs.claude_binary("'unterminated") == "claude"

    @pytest.mark.parametrize("bad", ["", "45B698C5", "45b698c", "45b698c5; rm", "../x"])
    def test_rejects_bad_job_id(self, bad: str) -> None:
        with pytest.raises(ValueError):
            bg_jobs.attach_command("claude", bad)


class TestViewerWindowIds:
    def test_parked_and_attached(self, monkeypatch) -> None:
        monkeypatch.setattr(bg_jobs, "_parked_viewer_pids", lambda job: [600])
        monkeypatch.setattr(bg_jobs, "_attach_pids", lambda job: [610, 999])
        parents = {600: 500, 610: 510}
        monkeypatch.setattr("ccbot.hook._parent_pid", lambda pid: parents.get(pid, 0))
        panes = {500: ("ccbot", "@9", "a"), 510: ("ccbot", "@10", "b")}
        assert bg_jobs.viewer_window_ids("45b698c5", panes) == {"@9", "@10"}

    def test_bad_job_id_or_no_panes(self) -> None:
        assert bg_jobs.viewer_window_ids("bad", {1: ("s", "@1", "w")}) == set()
        assert bg_jobs.viewer_window_ids("45b698c5", {}) == set()
