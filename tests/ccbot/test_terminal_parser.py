"""Tests for terminal_parser — regex-based detection of Claude Code UI elements."""

from pathlib import Path

import pytest

from ccbot.terminal_parser import (
    extract_bash_output,
    extract_interactive_content,
    is_agent_view,
    is_bypass_warning,
    is_interactive_ui,
    parse_status_line,
    strip_pane_chrome,
)

# ── parse_status_line ────────────────────────────────────────────────────


class TestParseStatusLine:
    @pytest.mark.parametrize(
        ("spinner", "rest", "expected"),
        [
            ("·", "Working on task", "Working on task"),
            ("✻", "  Reading file  ", "Reading file"),
            ("✽", "Thinking deeply", "Thinking deeply"),
            ("✶", "Analyzing code", "Analyzing code"),
            ("✳", "Processing input", "Processing input"),
            ("✢", "Building project", "Building project"),
        ],
    )
    def test_spinner_chars(self, spinner: str, rest: str, expected: str, chrome: str):
        pane = f"some output\n{spinner}{rest}\n{chrome}"
        assert parse_status_line(pane) == expected

    @pytest.mark.parametrize(
        "pane",
        [
            pytest.param("just normal text\nno spinners here\n", id="no_spinner"),
            pytest.param("", id="empty"),
        ],
    )
    def test_returns_none(self, pane: str):
        assert parse_status_line(pane) is None

    def test_no_chrome_returns_none(self):
        """Without chrome separator, status can't be determined."""
        pane = "output\n✻ Doing work\nno chrome here\n"
        assert parse_status_line(pane) is None

    def test_blank_line_between_status_and_chrome(self, chrome: str):
        """Status line with blank lines before separator."""
        pane = f"output\n✻ Doing work\n\n{chrome}"
        assert parse_status_line(pane) == "Doing work"

    def test_idle_no_status(self, chrome: str):
        """Idle pane (no status line above chrome) returns None."""
        pane = f"some output\n● Tool result\n{chrome}"
        assert parse_status_line(pane) is None

    def test_false_positive_bullet(self, chrome: str):
        """· in regular output must NOT be detected as status."""
        pane = f"· bullet point one\n· bullet point two\nsome result\n{chrome}"
        assert parse_status_line(pane) is None

    def test_uses_fixture(self, sample_pane_status_line: str):
        assert parse_status_line(sample_pane_status_line) == "Reading file src/main.py"


_BORDER = "─" * 63
_INPUT_BOX = (
    f"{_BORDER}\n❯ \n{_BORDER}\n  Opus 5.6 ctx:50%\n  ⏵⏵ bypass permissions on\n"
)
_UPDATE_NOTICE = " " * 23 + "✔ Update installed · /restart to apply\n"
_AGENT_PANEL = "\n  ● main\n" + "".join(
    f"  ◯ general-purpose  Step {i} 7m 51s · ↓ 148.0k tokens\n" for i in range(9)
)


class TestStatusLineWithNotices:
    """Layouts seen in topic windows on Claude Code 2.1.354 to 2.1.358."""

    @pytest.mark.parametrize(
        "between",
        [
            pytest.param(_UPDATE_NOTICE, id="update_notice"),
            pytest.param("\n" + _UPDATE_NOTICE, id="blank_and_notice"),
            pytest.param(
                "  new task? /clear to sav… · ✔ Update installed · claude res…\n",
                id="notice_filling_the_row",
            ),
            pytest.param("  ⎿  Tip: Run tasks in the cloud\n\n", id="tip"),
            pytest.param(
                "  ⎿  Skills restored (sample-skill,\n     another-skill)\n\n"
                + _UPDATE_NOTICE,
                id="wrapped_note_and_notice",
            ),
            pytest.param(
                "  ⎿  ☐ Step one\n" + "     ☐ Next step\n" * 8 + "\n", id="task_list"
            ),
        ],
    )
    def test_finished_line_found_above_notices(self, between: str):
        pane = (
            "● All done.\n\n✻ Worked for 3m 17s · done 23.03\n" + between + _INPUT_BOX
        )
        assert parse_status_line(pane) == "Worked for 3m 17s · done 23.03"

    def test_agent_panel_below_the_input_box(self):
        pane = (
            "● Working on it.\n\n✽ Symbioting… (14m 26s · ↓ 14.7k tokens)\n"
            + _UPDATE_NOTICE
            + _INPUT_BOX
            + _AGENT_PANEL
        )
        assert parse_status_line(pane) == "Symbioting… (14m 26s · ↓ 14.7k tokens)"
        assert strip_pane_chrome(pane.split("\n"))[-1] == _UPDATE_NOTICE.rstrip("\n")

    def test_asterisk_spinner_frame(self):
        pane = "● Hi\n\n* Billowing… (3s · ↓ 211 tokens)\n\n" + _INPUT_BOX
        assert parse_status_line(pane) == "Billowing… (3s · ↓ 211 tokens)"

    def test_older_finished_line_above_a_new_message_is_ignored(self):
        pane = (
            "✻ Worked for 3m 17s · done 23.03\n\n● New message\n\n  Second part\n"
            + _UPDATE_NOTICE
            + _INPUT_BOX
        )
        assert parse_status_line(pane) is None

    def test_indented_bullet_is_not_a_status(self):
        pane = "● List\n  · first\n  · second\n" + _INPUT_BOX
        assert parse_status_line(pane) is None


class TestNamedPromptBorder:
    """Background session views put the session name into the prompt border."""

    PANE = (
        "Some output\n"
        "✻ Working… (3s)\n"
        "\n" + "─" * 60 + " agent-orchestrator ─\n"
        "❯ \n" + "─" * 80 + "\n"
        "  Opus 5.5 effort:high ctx:[----------] 3%\n"
        "  ⏵⏵ auto mode on (shift+tab to cycle)\n"
    )

    def test_status_above_named_border(self):
        assert parse_status_line(self.PANE) == "Working… (3s)"

    def test_strip_pane_chrome_from_named_border(self):
        lines = self.PANE.split("\n")
        assert strip_pane_chrome(lines) == ["Some output", "✻ Working… (3s)", ""]

    def test_border_with_spaced_name(self):
        pane = "✻ Thinking\n" + "─" * 40 + " nightly report job ─\n❯ \n"
        assert parse_status_line(pane) == "Thinking"

    @pytest.mark.parametrize(
        "line",
        [
            "── note ──",
            "─" * 5 + " short ─",
            "──── a heading in prose " + "x" * 20,
            "─" * 9 + " name ─",
        ],
    )
    def test_not_a_separator(self, line: str):
        pane = "✻ Working\n" + line + "\n❯ \n"
        assert parse_status_line(pane) is None
        assert strip_pane_chrome(pane.split("\n")) == pane.split("\n")


# ── extract_interactive_content ──────────────────────────────────────────


class TestExtractInteractiveContent:
    def test_exit_plan_mode(self, sample_pane_exit_plan: str):
        result = extract_interactive_content(sample_pane_exit_plan)
        assert result is not None
        assert result.name == "ExitPlanMode"
        assert "Would you like to proceed?" in result.content
        assert "ctrl-g to edit in" in result.content

    def test_exit_plan_mode_variant(self):
        pane = (
            "  Claude has written up a plan\n  ─────\n  Details here\n  Esc to cancel\n"
        )
        result = extract_interactive_content(pane)
        assert result is not None
        assert result.name == "ExitPlanMode"
        assert "Claude has written up a plan" in result.content

    def test_ask_user_multi_tab(self, sample_pane_ask_user_multi_tab: str):
        result = extract_interactive_content(sample_pane_ask_user_multi_tab)
        assert result is not None
        assert result.name == "AskUserQuestion"
        assert "←" in result.content

    def test_ask_user_single_tab(self, sample_pane_ask_user_single_tab: str):
        result = extract_interactive_content(sample_pane_ask_user_single_tab)
        assert result is not None
        assert result.name == "AskUserQuestion"
        assert "Enter to select" in result.content

    def test_permission_prompt(self, sample_pane_permission: str):
        result = extract_interactive_content(sample_pane_permission)
        assert result is not None
        assert result.name == "PermissionPrompt"
        assert "Do you want to proceed?" in result.content

    def test_restore_checkpoint(self):
        pane = (
            "  Restore the code to a previous state?\n"
            "  ─────\n"
            "  Some details\n"
            "  Enter to continue\n"
        )
        result = extract_interactive_content(pane)
        assert result is not None
        assert result.name == "RestoreCheckpoint"
        assert "Restore the code" in result.content

    def test_settings(self):
        pane = "  Settings: press tab to cycle\n  ─────\n  Option 1\n  Esc to cancel\n"
        result = extract_interactive_content(pane)
        assert result is not None
        assert result.name == "Settings"
        assert "Settings:" in result.content

    def test_settings_model_picker(self, sample_pane_settings: str):
        result = extract_interactive_content(sample_pane_settings)
        assert result is not None
        assert result.name == "Settings"
        assert "Select model" in result.content
        assert "Sonnet" in result.content
        assert "Enter to confirm" in result.content

    def test_settings_esc_to_cancel_bottom(self):
        pane = (
            "  Settings: press tab to cycle\n"
            "  ─────\n"
            "  Model\n"
            "  ─────\n"
            "  ● claude-sonnet-4-20250514\n"
            "  ○ claude-opus-4-20250514\n"
            "  Esc to cancel\n"
        )
        result = extract_interactive_content(pane)
        assert result is not None
        assert result.name == "Settings"
        assert "Esc to cancel" in result.content

    def test_settings_esc_to_exit_bottom(self):
        pane = (
            "  Settings: press tab to cycle\n"
            "  ─────\n"
            "  Model\n"
            "  ─────\n"
            "  ● Default (Opus 4.6)\n"
            "  ○ claude-sonnet-4-20250514\n"
            "\n"
            "  Enter to confirm · Esc to exit\n"
        )
        result = extract_interactive_content(pane)
        assert result is not None
        assert result.name == "Settings"
        assert "Enter to confirm" in result.content

    @pytest.mark.parametrize(
        "pane",
        [
            pytest.param("$ echo hello\nhello\n$\n", id="no_ui"),
            pytest.param("", id="empty"),
        ],
    )
    def test_returns_none(self, pane: str):
        assert extract_interactive_content(pane) is None

    def test_min_gap_too_small_returns_none(self):
        pane = "  Do you want to proceed?\n  Esc to cancel\n"
        assert extract_interactive_content(pane) is None


# ── Current Claude Code dialogs ──────────────────────────────────────────

# Panes captured at 63x27, the size of a topic window, from Claude Code 2.1.358
# (ask_tabs_custom_* from 2.1.355, whose dialogs look the same).
PANES = Path(__file__).parent / "panes"


def _pane(name: str) -> str:
    return (PANES / f"{name}.txt").read_text(encoding="utf-8")


class TestCurrentDialogs:
    @pytest.mark.parametrize(
        ("pane", "name", "first", "last"),
        [
            ("ask_single", "AskUserQuestion", "Ask · Color", "enter to select"),
            ("ask_single_option2", "AskUserQuestion", "Ask · Color", "enter to select"),
            ("ask_single_typing", "AskUserQuestion", "Ask · Color", "enter to submit"),
            ("ask_multiselect", "AskUserQuestion", "Ask · Extras", "space to toggle"),
            (
                "ask_multiselect_submit",
                "AskUserQuestion",
                "Ask · Extras",
                "enter to confirm",
            ),
            ("ask_tabs", "AskUserQuestion", "Ask  Color ✔", "space to toggle"),
            ("ask_tabs_review", "AskUserQuestion", "Ask  Color ✔", "enter to select"),
            ("ask_tabs_wrapped", "AskUserQuestion", "Ask  Environ", "enter to select"),
            # The hint line is too long for the pane and wraps after "esc to".
            ("ask_tabs_custom_row", "AskUserQuestion", "Ask  Color ✔", "cancel"),
            ("ask_tabs_custom_typed", "AskUserQuestion", "Ask  Color ✔", "cancel"),
            # `claude attach` draws a border with the job name below the hints.
            ("ask_attached", "AskUserQuestion", "Ask  Color", "enter to select"),
            ("ask_long", "AskUserQuestion", "Ask · Rollout", "enter to select"),
            ("ask_long_last", "AskUserQuestion", "Ask · Rollout", "enter to submit"),
            ("plan", "ExitPlanMode", "Would you like to proceed?", "ctrl+g to edit"),
            (
                "plan_option3",
                "ExitPlanMode",
                "Would you like to proceed?",
                "ctrl+g to edit",
            ),
            ("permission_bash", "PermissionPrompt", "Do you want to", "tab to amend"),
            (
                "permission_bash_option2",
                "PermissionPrompt",
                "Do you want to",
                "esc to cancel",
            ),
            ("permission_edit", "PermissionPrompt", "Do you want to", "tab to amend"),
            ("permission_write", "PermissionPrompt", "Do you want to", "tab to amend"),
            (
                "permission_fetch",
                "PermissionPrompt",
                "Do you want to allow",
                "enter to confirm",
            ),
            ("model", "Settings", "Select model", "enter to save"),
            ("config", "Settings", "Settings  Status", "esc to go back"),
            ("rewind_list", "RestoreCheckpoint", "Rewind", "enter to continue"),
            ("rewind_confirm", "RestoreCheckpoint", "Rewind", "esc to go back"),
            (
                "trust_folder",
                "TrustFolder",
                "Trust this folder?",
                "enter to confirm",
            ),
        ],
    )
    def test_dialog_detected(self, pane: str, name: str, first: str, last: str):
        result = extract_interactive_content(_pane(pane))
        assert result is not None
        assert result.name == name
        lines = result.content.split("\n")
        assert lines[0].strip().startswith(first)
        assert last in lines[-1]

    def test_all_options_and_cursor_are_shown(self):
        result = extract_interactive_content(_pane("ask_single_option2"))
        assert result is not None
        for text in ("1. Red", "❯ 2. Green", "3. Blue", "4. Type something else"):
            assert text in result.content

    def test_wrapped_hint_line_in_an_attached_view(self):
        border = "─" * 40 + " sample-job ─\n"
        pane = _pane("ask_tabs_custom_row").rstrip() + "\n" + border
        result = extract_interactive_content(pane)
        assert result is not None
        assert "ctrl+g to edit in VS Code · esc to\n  cancel" in result.content
        assert "sample-job" not in result.content

    def test_capitalized_key_hints(self):
        # Footer seen in the bot log before the hints became lowercase.
        pane = _pane("ask_single").replace(
            "enter to select · esc to cancel", "Enter to select · Esc to cancel"
        )
        assert is_interactive_ui(pane)

    def test_answered_question_is_not_a_dialog(self):
        assert extract_interactive_content(_pane("ask_answered")) is None

    def test_dialog_quoted_above_the_prompt_is_ignored(self, chrome: str):
        for name in ("ask_single", "ask_tabs", "trust_folder", "rewind_list"):
            assert (
                extract_interactive_content(_pane(name).rstrip() + "\n" + chrome)
                is None
            )

    def test_quoted_header_does_not_hide_the_real_dialog(self):
        quoted = "  Ask · Old\n  Which one?\n  enter to select · esc to cancel\n"
        result = extract_interactive_content(quoted + _pane("ask_single"))
        assert result is not None
        assert result.content.lstrip().startswith("Ask · Color")


# ── is_interactive_ui ────────────────────────────────────────────────────


class TestIsInteractiveUI:
    def test_true_when_ui_present(self, sample_pane_exit_plan: str):
        assert is_interactive_ui(sample_pane_exit_plan) is True

    def test_false_when_no_ui(self, sample_pane_no_ui: str):
        assert is_interactive_ui(sample_pane_no_ui) is False

    def test_settings_is_interactive(self, sample_pane_settings: str):
        assert is_interactive_ui(sample_pane_settings) is True

    def test_false_for_empty_string(self):
        assert is_interactive_ui("") is False


# ── strip_pane_chrome ───────────────────────────────────────────────────


class TestStripPaneChrome:
    def test_strips_from_separator(self):
        lines = [
            "some output",
            "more output",
            "─" * 30,
            "❯",
            "─" * 30,
            "  [Opus 4.6] Context: 34%",
        ]
        assert strip_pane_chrome(lines) == ["some output", "more output"]

    def test_no_separator_returns_all(self):
        lines = ["line 1", "line 2", "line 3"]
        assert strip_pane_chrome(lines) == lines

    def test_short_separator_not_triggered(self):
        lines = ["output", "─" * 10, "more output"]
        assert strip_pane_chrome(lines) == lines

    def test_only_searches_last_10_lines(self):
        # Separator at line 0 with 15 lines total — outside the last-10 window
        lines = ["─" * 30] + [f"line {i}" for i in range(14)]
        assert strip_pane_chrome(lines) == lines


# ── extract_bash_output ─────────────────────────────────────────────────


class TestExtractBashOutput:
    def test_extracts_command_output(self):
        pane = "some context\n! echo hello\n⎿ hello\n"
        result = extract_bash_output(pane, "echo hello")
        assert result is not None
        assert "! echo hello" in result
        assert "hello" in result

    def test_command_not_found_returns_none(self):
        pane = "some context\njust normal output\n"
        assert extract_bash_output(pane, "echo hello") is None

    def test_chrome_stripped(self):
        pane = (
            "some context\n"
            "! ls\n"
            "⎿ file.txt\n"
            + "─" * 30
            + "\n"
            + "❯\n"
            + "─" * 30
            + "\n"
            + "  [Opus 4.6] Context: 34%\n"
        )
        result = extract_bash_output(pane, "ls")
        assert result is not None
        assert "file.txt" in result
        assert "Opus" not in result

    def test_prefix_match_long_command(self):
        pane = "! long_comma…\n⎿ output\n"
        result = extract_bash_output(pane, "long_command_that_gets_truncated")
        assert result is not None
        assert "output" in result

    def test_trailing_blank_lines_stripped(self):
        pane = "! echo hi\n⎿ hi\n\n\n"
        result = extract_bash_output(pane, "echo hi")
        assert result is not None
        assert not result.endswith("\n")


BYPASS_WARNING = (
    " WARNING: Claude Code running in Bypass Permissions mode\n"
    "\n"
    " In Bypass Permissions mode, Claude Code will not ask for your approval\n"
    " before running potentially dangerous commands.\n"
    "\n"
    " ❯ 1. No, exit\n"
    "   2. Yes, I accept\n"
    "\n"
    " Enter to confirm · Esc to exit\n"
)


class TestBypassPermissionsWarning:
    # Wording modeled on Claude Code's one-time Bypass warning; not captured live.
    def test_warning_detected(self):
        result = extract_interactive_content(BYPASS_WARNING)
        assert result is not None
        assert result.name == "BypassPermissionsWarning"
        assert is_bypass_warning(BYPASS_WARNING)

    def test_not_confused_with_permission_prompt(self, sample_pane_permission: str):
        assert not is_bypass_warning(sample_pane_permission)
        numbered = "  Allow this?\n ❯ 1. Yes\n   2. Yes, always\n   3. No\n"
        assert not is_bypass_warning(numbered)
        result = extract_interactive_content(numbered)
        assert result is not None and result.name == "PermissionPrompt"

    def test_footer_indicator_is_not_the_warning(self, chrome: str):
        pane = "done\n" + chrome + "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
        assert not is_bypass_warning(pane)

    def test_empty(self):
        assert not is_bypass_warning("")


class TestBypassWarningFalsePositives:
    def test_bullet_reply_quoting_both_phrases(self, chrome: str):
        pane = (
            "● Claude Code running in Bypass Permissions mode asks you to pick\n"
            "  2. Yes, I accept before it continues.\n" + chrome
        )
        assert not is_bypass_warning(pane)

    def test_phrases_mid_pane_followed_by_more_output(self, chrome: str):
        pane = (
            BYPASS_WARNING + "".join(f"output line {i}\n" for i in range(10)) + chrome
        )
        assert not is_bypass_warning(pane)

    def test_inline_mentions_are_not_dialog_lines(self):
        pane = (
            "  The Bypass Permissions mode dialog\n"
            "  has an option Yes, I accept\n"
            "  and another line\n"
        )
        assert not is_bypass_warning(pane)

    def test_boxed_dialog_still_detected(self):
        pane = (
            "╭──────────────────────────────╮\n"
            "│ WARNING: Claude Code running in Bypass Permissions mode │\n"
            "│                              │\n"
            "│ ❯ 1. No, exit                │\n"
            "│   2. Yes, I accept           │\n"
            "╰──────────────────────────────╯\n"
        )
        assert is_bypass_warning(pane)


# ── is_agent_view ───────────────────────────────────────────────────────

# Sanitized from Claude Code 2.1.332 after pressing ← in `claude attach`.
AGENT_VIEW_PANE = (
    "  ∙ Release checklist               Built and signed; waiting on review…   #16   1h\n"
    "  ∙ Docs refresh                    stopped                                #36   2h\n"
    "  … 13 more\n"
    + "─" * 80
    + "\n❯ describe a task for a new session\n"
    + "─" * 80
    + "\n  enter to return · space to reply · ctrl+x to remove · ? for shortcuts\n"
)

# The same job shown by `claude attach` (state A of the experiment).
ATTACHED_PANE = (
    "❯ reply with OK only\n"
    "● OK\n"
    "✻ Crunched for 3s · done 9.53\n"
    + "─" * 60
    + " sample-job ─\n❯ \n"
    + "─" * 80
    + "\n  ⏵⏵ auto mode on (shift+tab to cycle) · ← 3 agents\n"
)


class TestIsAgentView:
    def test_agent_view_detected(self):
        assert is_agent_view(AGENT_VIEW_PANE)

    def test_footer_alone_detected(self):
        pane = "\n".join(AGENT_VIEW_PANE.split("\n")[:3]) + (
            "\n  enter to return · space to reply · ctrl+x to remove\n"
        )
        assert is_agent_view(pane)

    def test_attached_session_is_not_agent_view(self):
        assert not is_agent_view(ATTACHED_PANE)
        assert not is_agent_view("")

    def test_marker_above_bottom_lines_ignored(self):
        pane = (
            "● I typed describe a task for a new session\n"
            "❯ describe a task for a new session\n"
            + "\n".join(f"line {i}" for i in range(20))
            + "\n"
            + ATTACHED_PANE
        )
        assert not is_agent_view(pane)

    def test_quoted_marker_in_reply_is_not_agent_view(self):
        pane = "● The placeholder reads: describe a task for a new session\n" + (
            ATTACHED_PANE
        )
        assert not is_agent_view(pane)
