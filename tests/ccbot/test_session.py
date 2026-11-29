"""Tests for SessionManager pure dict operations."""

import json

import pytest

import ccbot.session as session_mod
from ccbot.session import SessionManager, WindowState
from ccbot.tmux_manager import TmuxWindow


@pytest.fixture
def mgr(monkeypatch) -> SessionManager:
    monkeypatch.setattr(SessionManager, "_load_state", lambda self: None)
    monkeypatch.setattr(SessionManager, "_save_state", lambda self: None)
    return SessionManager()


class TestThreadBindings:
    def test_bind_and_get(self, mgr: SessionManager) -> None:
        mgr.bind_thread(100, 1, "@1")
        assert mgr.get_window_for_thread(100, 1) == "@1"

    def test_bind_unbind_get_returns_none(self, mgr: SessionManager) -> None:
        mgr.bind_thread(100, 1, "@1")
        mgr.unbind_thread(100, 1)
        assert mgr.get_window_for_thread(100, 1) is None

    def test_unbind_nonexistent_returns_none(self, mgr: SessionManager) -> None:
        assert mgr.unbind_thread(100, 999) is None

    def test_iter_thread_bindings(self, mgr: SessionManager) -> None:
        mgr.bind_thread(100, 1, "@1")
        mgr.bind_thread(100, 2, "@2")
        mgr.bind_thread(200, 3, "@3")
        result = set(mgr.iter_thread_bindings())
        assert result == {(100, 1, "@1"), (100, 2, "@2"), (200, 3, "@3")}


class TestGroupChatId:
    """Tests for group chat_id routing (supergroup forum topic support).

    IMPORTANT: These tests protect against regression. The group_chat_ids
    mapping is required for Telegram supergroup forum topics — without it,
    all outbound messages fail with "Message thread not found". This was
    erroneously removed once (26cb81f) and restored in PR #23. Do NOT
    delete these tests or the underlying functionality.
    """

    def test_resolve_with_stored_group_id(self, mgr: SessionManager) -> None:
        """resolve_chat_id returns stored group chat_id for known thread."""
        mgr.set_group_chat_id(100, 1, -1001234567890)
        assert mgr.resolve_chat_id(100, 1) == -1001234567890

    def test_resolve_without_group_id_falls_back_to_user_id(
        self, mgr: SessionManager
    ) -> None:
        """resolve_chat_id falls back to user_id when no group_id stored."""
        assert mgr.resolve_chat_id(100, 1) == 100

    def test_resolve_none_thread_id_falls_back_to_user_id(
        self, mgr: SessionManager
    ) -> None:
        """resolve_chat_id returns user_id when thread_id is None (private chat)."""
        mgr.set_group_chat_id(100, 1, -1001234567890)
        assert mgr.resolve_chat_id(100) == 100

    def test_set_group_chat_id_overwrites(self, mgr: SessionManager) -> None:
        """set_group_chat_id updates the stored value on change."""
        mgr.set_group_chat_id(100, 1, -999)
        mgr.set_group_chat_id(100, 1, -888)
        assert mgr.resolve_chat_id(100, 1) == -888

    def test_multiple_threads_independent(self, mgr: SessionManager) -> None:
        """Different threads for the same user store independent group chat_ids."""
        mgr.set_group_chat_id(100, 1, -111)
        mgr.set_group_chat_id(100, 2, -222)
        assert mgr.resolve_chat_id(100, 1) == -111
        assert mgr.resolve_chat_id(100, 2) == -222

    def test_multiple_users_independent(self, mgr: SessionManager) -> None:
        """Different users store independent group chat_ids."""
        mgr.set_group_chat_id(100, 1, -111)
        mgr.set_group_chat_id(200, 1, -222)
        assert mgr.resolve_chat_id(100, 1) == -111
        assert mgr.resolve_chat_id(200, 1) == -222

    def test_set_group_chat_id_with_none_thread(self, mgr: SessionManager) -> None:
        """set_group_chat_id handles None thread_id (mapped to 0)."""
        mgr.set_group_chat_id(100, None, -999)
        # thread_id=None in resolve falls back to user_id (by design)
        assert mgr.resolve_chat_id(100, None) == 100
        # The stored key is "100:0", only accessible with explicit thread_id=0
        assert mgr.group_chat_ids.get("100:0") == -999


class TestWindowState:
    def test_get_creates_new(self, mgr: SessionManager) -> None:
        state = mgr.get_window_state("@0")
        assert state.session_id == ""
        assert state.cwd == ""

    def test_get_returns_existing(self, mgr: SessionManager) -> None:
        state = mgr.get_window_state("@1")
        state.session_id = "abc"
        assert mgr.get_window_state("@1").session_id == "abc"

    def test_clear_window_session(self, mgr: SessionManager) -> None:
        state = mgr.get_window_state("@1")
        state.session_id = "abc"
        mgr.clear_window_session("@1")
        assert mgr.get_window_state("@1").session_id == ""


class TestResolveWindowForThread:
    def test_none_thread_id_returns_none(self, mgr: SessionManager) -> None:
        assert mgr.resolve_window_for_thread(100, None) is None

    def test_unbound_thread_returns_none(self, mgr: SessionManager) -> None:
        assert mgr.resolve_window_for_thread(100, 42) is None

    def test_bound_thread_returns_window(self, mgr: SessionManager) -> None:
        mgr.bind_thread(100, 42, "@3")
        assert mgr.resolve_window_for_thread(100, 42) == "@3"


class TestDisplayNames:
    def test_get_display_name_fallback(self, mgr: SessionManager) -> None:
        """get_display_name returns window_id when no display name is set."""
        assert mgr.get_display_name("@99") == "@99"

    def test_set_and_get_display_name(self, mgr: SessionManager) -> None:
        mgr.bind_thread(100, 1, "@1", window_name="myproject")
        assert mgr.get_display_name("@1") == "myproject"

    def test_set_display_name_update(self, mgr: SessionManager) -> None:
        mgr.bind_thread(100, 1, "@1", window_name="old-name")
        mgr.window_display_names["@1"] = "new-name"
        assert mgr.get_display_name("@1") == "new-name"

    def test_bind_thread_sets_display_name(self, mgr: SessionManager) -> None:
        mgr.bind_thread(100, 1, "@1", window_name="proj")
        assert mgr.get_display_name("@1") == "proj"

    def test_bind_thread_without_name_no_display(self, mgr: SessionManager) -> None:
        mgr.bind_thread(100, 1, "@1")
        # No display name set, fallback to window_id
        assert mgr.get_display_name("@1") == "@1"


class TestIsWindowId:
    def test_valid_ids(self, mgr: SessionManager) -> None:
        assert mgr._is_window_id("@0") is True
        assert mgr._is_window_id("@12") is True
        assert mgr._is_window_id("@999") is True

    def test_invalid_ids(self, mgr: SessionManager) -> None:
        assert mgr._is_window_id("myproject") is False
        assert mgr._is_window_id("@") is False
        assert mgr._is_window_id("") is False
        assert mgr._is_window_id("@abc") is False


class TestMigrateOldFormatMap:
    """Pure-function tests for _migrate_old_format_map (session:name -> session:@id)."""

    def test_migrates_name_to_window_id(self, mgr: SessionManager) -> None:
        session_map = {
            "ccbot:ccmux": {"session_id": "sid-1", "cwd": "/proj"},
        }
        changed = mgr._migrate_old_format_map(session_map, {"ccmux": "@4"})
        assert changed is True
        assert "ccbot:ccmux" not in session_map
        assert session_map["ccbot:@4"] == {
            "session_id": "sid-1",
            "cwd": "/proj",
            "window_name": "ccmux",  # backfilled
        }

    def test_drops_orphan_without_live_window(self, mgr: SessionManager) -> None:
        session_map = {"ccbot:gone": {"session_id": "sid-2", "cwd": "/x"}}
        changed = mgr._migrate_old_format_map(session_map, {})
        assert changed is True
        assert session_map == {}

    def test_prefers_existing_window_id_key(self, mgr: SessionManager) -> None:
        session_map = {
            "ccbot:ccmux": {"session_id": "old-sid", "cwd": "/proj"},
            "ccbot:@4": {"session_id": "new-sid", "cwd": "/proj"},
        }
        changed = mgr._migrate_old_format_map(session_map, {"ccmux": "@4"})
        assert changed is True
        # @id entry wins; old-format key discarded
        assert session_map == {"ccbot:@4": {"session_id": "new-sid", "cwd": "/proj"}}

    def test_noop_for_window_id_keys(self, mgr: SessionManager) -> None:
        session_map = {"ccbot:@4": {"session_id": "sid", "cwd": "/proj"}}
        changed = mgr._migrate_old_format_map(session_map, {"ccmux": "@4"})
        assert changed is False
        assert session_map == {"ccbot:@4": {"session_id": "sid", "cwd": "/proj"}}

    def test_ignores_other_tmux_sessions(self, mgr: SessionManager) -> None:
        # Keys for other tmux sessions (different prefix) are left untouched.
        session_map = {"0:2.1.76": {"session_id": "sid", "cwd": "/other"}}
        changed = mgr._migrate_old_format_map(session_map, {"2.1.76": "@9"})
        assert changed is False
        assert session_map == {"0:2.1.76": {"session_id": "sid", "cwd": "/other"}}


class TestResolveStaleIds:
    """Regression tests for startup re-resolution after tmux server restart.

    IMPORTANT: window IDs reset when the tmux server restarts; thread
    bindings MUST survive by re-resolving through display names. A previous
    bug popped window_display_names entries while migrating window_states,
    so the thread_bindings loop could no longer resolve the same stale ID
    and silently dropped every topic binding.
    """

    def _setup(self, mgr: SessionManager, monkeypatch, tmp_path, live) -> None:
        async def fake_list_windows() -> list[TmuxWindow]:
            return live

        monkeypatch.setattr(session_mod.tmux_manager, "list_windows", fake_list_windows)
        # Point session_map at a nonexistent file so the trailing
        # session_map cleanup steps are no-ops
        monkeypatch.setattr(
            session_mod.config, "session_map_file", tmp_path / "no_map.json"
        )

    @pytest.mark.asyncio
    async def test_tmux_restart_remaps_bindings_and_offsets(
        self, mgr: SessionManager, monkeypatch, tmp_path
    ) -> None:
        """All state keyed by a stale window_id follows it to the new id."""
        state = mgr.get_window_state("@5")
        state.session_id = "sid-1"
        state.cwd = "/proj"
        state.window_name = "proj"
        mgr.window_display_names["@5"] = "proj"
        mgr.bind_thread(100, 42, "@5", window_name="proj")
        mgr.user_window_offsets = {100: {"@5": 123}}

        # tmux restarted: same window name, new id
        self._setup(mgr, monkeypatch, tmp_path, [TmuxWindow("@1", "proj", "/proj")])
        await mgr.resolve_stale_ids()

        assert mgr.get_window_for_thread(100, 42) == "@1"
        assert mgr.window_states["@1"].session_id == "sid-1"
        assert "@5" not in mgr.window_states
        assert mgr.user_window_offsets[100] == {"@1": 123}
        assert mgr.get_display_name("@1") == "proj"

    @pytest.mark.asyncio
    async def test_binding_without_window_state_still_remaps(
        self, mgr: SessionManager, monkeypatch, tmp_path
    ) -> None:
        """Bindings resolve via display names even with no window_state entry."""
        mgr.window_display_names["@7"] = "other"
        mgr.bind_thread(100, 9, "@7", window_name="other")

        self._setup(mgr, monkeypatch, tmp_path, [TmuxWindow("@2", "other", "/o")])
        await mgr.resolve_stale_ids()

        assert mgr.get_window_for_thread(100, 9) == "@2"

    @pytest.mark.asyncio
    async def test_unmatched_binding_dropped(
        self, mgr: SessionManager, monkeypatch, tmp_path
    ) -> None:
        """A stale binding with no live window of the same name is dropped."""
        mgr.window_display_names["@5"] = "gone"
        mgr.bind_thread(100, 42, "@5", window_name="gone")

        self._setup(mgr, monkeypatch, tmp_path, [TmuxWindow("@1", "unrelated", "/u")])
        await mgr.resolve_stale_ids()

        assert mgr.get_window_for_thread(100, 42) is None

    @pytest.mark.asyncio
    async def test_live_ids_untouched(
        self, mgr: SessionManager, monkeypatch, tmp_path
    ) -> None:
        """Bindings pointing at still-live window IDs are kept as-is."""
        mgr.window_display_names["@3"] = "keep"
        mgr.bind_thread(100, 7, "@3", window_name="keep")
        state = mgr.get_window_state("@3")
        state.session_id = "sid-keep"

        self._setup(mgr, monkeypatch, tmp_path, [TmuxWindow("@3", "keep", "/k")])
        await mgr.resolve_stale_ids()

        assert mgr.get_window_for_thread(100, 7) == "@3"
        assert mgr.window_states["@3"].session_id == "sid-keep"


class TestLoadSessionMapMigration:
    """load_session_map self-heals old-format keys at runtime and fills window_states."""

    def _mock_windows(self, monkeypatch, windows: list[TmuxWindow]) -> None:
        async def fake_list_windows() -> list[TmuxWindow]:
            return windows

        monkeypatch.setattr(session_mod.tmux_manager, "list_windows", fake_list_windows)

    @pytest.mark.asyncio
    async def test_old_format_key_populates_window_state(
        self, mgr: SessionManager, monkeypatch, tmp_path
    ) -> None:
        map_file = tmp_path / "session_map.json"
        map_file.write_text(
            json.dumps({"ccbot:ccmux": {"session_id": "sid-1", "cwd": "/proj"}})
        )
        monkeypatch.setattr(session_mod.config, "session_map_file", map_file)
        self._mock_windows(monkeypatch, [TmuxWindow("@4", "ccmux", "/proj")])

        await mgr.load_session_map()

        # Delivery path can now resolve @4 -> sid-1
        state = mgr.get_window_state("@4")
        assert state.session_id == "sid-1"
        assert state.cwd == "/proj"
        # File was rewritten to the @window_id form
        rewritten = json.loads(map_file.read_text())
        assert "ccbot:ccmux" not in rewritten
        assert rewritten["ccbot:@4"]["session_id"] == "sid-1"

    @pytest.mark.asyncio
    async def test_no_tmux_lookup_when_no_old_keys(
        self, mgr: SessionManager, monkeypatch, tmp_path
    ) -> None:
        map_file = tmp_path / "session_map.json"
        map_file.write_text(
            json.dumps({"ccbot:@4": {"session_id": "sid-1", "cwd": "/proj"}})
        )
        monkeypatch.setattr(session_mod.config, "session_map_file", map_file)

        async def boom() -> list[TmuxWindow]:
            raise AssertionError("list_windows should not be called without old keys")

        monkeypatch.setattr(session_mod.tmux_manager, "list_windows", boom)

        await mgr.load_session_map()
        assert mgr.get_window_state("@4").session_id == "sid-1"


class TestWindowStatePermissionMode:
    """skip_permissions records the launch mode chosen with CCBOT_PERMISSION_CHOICE."""

    @pytest.fixture
    def real(self, monkeypatch, tmp_path) -> SessionManager:
        monkeypatch.setattr(session_mod.config, "state_file", tmp_path / "state.json")
        monkeypatch.setattr(session_mod.config, "chat_scoped_topics", False)
        return SessionManager()

    def test_roundtrip(self) -> None:
        state = WindowState("sid", "/proj", "proj", skip_permissions=True)
        data = state.to_dict()
        assert data["skip_permissions"] is True
        assert WindowState.from_dict(data) == state

    def test_normal_omits_key(self) -> None:
        assert "skip_permissions" not in WindowState("sid", "/proj").to_dict()

    def test_old_state_loads_normal(self) -> None:
        assert WindowState.from_dict({"session_id": "s", "cwd": "/p"}) == WindowState(
            "s", "/p"
        )

    @pytest.mark.parametrize("value", ["true", 1, None])
    def test_invalid_type_refuses_load(self, real, value) -> None:
        session_mod.config.state_file.write_text(
            json.dumps(
                {
                    "window_states": {
                        "@1": {
                            "session_id": "s",
                            "cwd": "/p",
                            "skip_permissions": value,
                        }
                    }
                }
            )
        )
        with pytest.raises(RuntimeError, match="refusing to overwrite"):
            SessionManager()

    def test_survives_save_and_reload(self, real) -> None:
        real.get_window_state("@1").skip_permissions = True
        real.bind_thread(100, 42, "@1", "proj")
        reloaded = SessionManager()
        assert reloaded.window_states["@1"].skip_permissions is True

    def test_stage_recovery_snapshot_keeps_mode(self, real) -> None:
        state = real.get_window_state("@1")
        state.session_id, state.cwd, state.skip_permissions = "sid", "/proj", True
        real.bind_thread(100, 42, "@1", "proj")
        real.stage_recovery(100, 42)
        snapshot = SessionManager().pending_recoveries["100:42"]["window_state"]
        assert snapshot["skip_permissions"] is True
        assert WindowState.from_dict(snapshot).skip_permissions is True


class TestWindowStateBgJob:
    """bg_job_id records the background job a topic window shows."""

    def test_roundtrip(self) -> None:
        state = WindowState("sid", "/proj", "proj", bg_job_id="45b698c5")
        data = state.to_dict()
        assert data["bg_job_id"] == "45b698c5"
        assert WindowState.from_dict(data) == state

    def test_normal_omits_key(self) -> None:
        assert "bg_job_id" not in WindowState("sid", "/proj").to_dict()

    @pytest.mark.parametrize("value", [1, None, ["45b698c5"]])
    def test_invalid_type_rejected(self, value) -> None:
        with pytest.raises(ValueError):
            WindowState.from_dict({"session_id": "s", "bg_job_id": value})

    @pytest.mark.asyncio
    async def test_new_session_in_map_clears_job(
        self, mgr: SessionManager, monkeypatch, tmp_path
    ) -> None:
        map_file = tmp_path / "session_map.json"
        map_file.write_text(
            json.dumps({"ccbot:@4": {"session_id": "sid-2", "cwd": "/proj"}})
        )
        monkeypatch.setattr(session_mod.config, "session_map_file", map_file)
        mgr.window_states["@4"] = WindowState("sid-1", "/proj", bg_job_id="45b698c5")
        await mgr.load_session_map()
        assert mgr.window_states["@4"].bg_job_id == ""

    @pytest.mark.asyncio
    async def test_same_session_keeps_job(
        self, mgr: SessionManager, monkeypatch, tmp_path
    ) -> None:
        map_file = tmp_path / "session_map.json"
        map_file.write_text(
            json.dumps({"ccbot:@4": {"session_id": "sid-1", "cwd": "/new"}})
        )
        monkeypatch.setattr(session_mod.config, "session_map_file", map_file)
        mgr.window_states["@4"] = WindowState("sid-1", "/proj", bg_job_id="45b698c5")
        await mgr.load_session_map()
        assert mgr.window_states["@4"].bg_job_id == "45b698c5"


class TestBgJobIdForWindow:
    @pytest.fixture
    def jobs(self, monkeypatch):
        from ccbot.bg_jobs import BgJob

        live = {"sid-bg": BgJob("45b698c5", "sid-bg", "agent-x", "/w", 700)}
        interactive: set[str] = set()
        monkeypatch.setattr(
            session_mod,
            "find_live_job",
            lambda *, job_id="", session_id="": live.get(session_id),
        )
        monkeypatch.setattr(
            session_mod, "has_live_interactive", lambda sid: sid in interactive
        )
        return interactive

    @pytest.mark.asyncio
    async def test_unknown_window(self, mgr: SessionManager, jobs) -> None:
        assert await mgr.bg_job_id_for_window("@1") == ""
        mgr.window_states["@1"] = WindowState()
        assert await mgr.bg_job_id_for_window("@1") == ""

    @pytest.mark.asyncio
    async def test_lazy_fill_persists(
        self, mgr: SessionManager, jobs, monkeypatch
    ) -> None:
        saves: list[int] = []
        monkeypatch.setattr(SessionManager, "_save_state", lambda self: saves.append(1))
        mgr.window_states["@1"] = WindowState("sid-bg", "/w")
        assert await mgr.bg_job_id_for_window("@1") == "45b698c5"
        assert mgr.window_states["@1"].bg_job_id == "45b698c5"
        assert saves == [1]

    @pytest.mark.asyncio
    async def test_persisted_id_used_without_lookup(
        self, mgr: SessionManager, jobs
    ) -> None:
        mgr.window_states["@1"] = WindowState("sid-old", "/w", bg_job_id="aaaaaaaa")
        assert await mgr.bg_job_id_for_window("@1") == "aaaaaaaa"

    @pytest.mark.asyncio
    async def test_normal_session_has_no_job(self, mgr: SessionManager, jobs) -> None:
        mgr.window_states["@1"] = WindowState("sid-normal", "/w")
        assert await mgr.bg_job_id_for_window("@1") == ""

    @pytest.mark.asyncio
    async def test_live_interactive_clears(self, mgr: SessionManager, jobs) -> None:
        jobs.add("sid-bg")
        mgr.window_states["@1"] = WindowState("sid-bg", "/w", bg_job_id="45b698c5")
        assert await mgr.bg_job_id_for_window("@1") == ""
        assert mgr.window_states["@1"].bg_job_id == ""
