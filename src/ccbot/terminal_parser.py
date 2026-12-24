"""Terminal output parser — detects Claude Code UI elements in pane text.

Parses captured tmux pane content to detect:
  - Interactive UIs (AskUserQuestion, ExitPlanMode, Permission Prompt,
    BypassPermissionsWarning, RestoreCheckpoint, TrustFolder, Settings) via
    regex-based UIPattern matching with top/bottom delimiters.
  - Status line (spinner characters + working text) by scanning from bottom up.

All Claude Code text patterns live here. To support a new UI type or
a changed Claude Code version, edit UI_PATTERNS / STATUS_SPINNERS.

Key functions: is_interactive_ui(), is_bypass_warning(),
extract_interactive_content(), parse_status_line(), strip_pane_chrome(),
extract_bash_output(), is_agent_view().
"""

import re
from dataclasses import dataclass


@dataclass
class InteractiveUIContent:
    """Content extracted from an interactive UI."""

    content: str  # The extracted display content
    name: str = ""  # Pattern name that matched (e.g. "AskUserQuestion")


@dataclass(frozen=True)
class UIPattern:
    """A text-marker pair that delimits an interactive UI region.

    Extraction scans lines top-down: the first line matching any `top` pattern
    marks the start, the first subsequent line matching any `bottom` pattern
    marks the end.  Both boundary lines are included in the extracted content.
    With ``bottom_within_last`` set, it scans upward instead: the last `bottom`
    line ends the region and the nearest `top` line above it starts it.

    ``top`` and ``bottom`` are tuples of compiled regexes — any single match
    is sufficient.  This accommodates wording changes across Claude Code
    versions (e.g. a reworded confirmation prompt).
    """

    name: str  # Descriptive label (not used programmatically)
    top: tuple[re.Pattern[str], ...]
    bottom: tuple[re.Pattern[str], ...]
    min_gap: int = 2  # minimum lines between top and bottom (inclusive)
    # When > 0, the bottom line must be among the last N non-empty lines, so
    # an old copy scrolled up the pane (or quoted text) does not match.
    bottom_within_last: int = 0


# ── UI pattern definitions (order matters — first match wins) ────────────

# Claude Code ends every dialog with a key-hint line such as
# "↑/↓ to navigate · enter to select · esc to cancel". The hints before "esc"
# change with the selected row, so only the last one is matched. Some earlier
# versions capitalized the keys.
_ESC_HINT = (
    re.compile(r"(?:^|·)\s*esc to (?:cancel|exit|go back)\s*$", re.IGNORECASE),
)

# Below that line there is at most the tail of a wrapped hint and the border
# `claude attach` draws. The normal prompt draws at least four lines below the
# transcript, so a quoted dialog never passes this limit.
_ESC_HINT_WITHIN_LAST = 3


def _current_dialog(name: str, *top: str) -> UIPattern:
    """Build a pattern for a current Claude Code dialog ending in _ESC_HINT."""
    return UIPattern(
        name=name,
        top=tuple(re.compile(regex) for regex in top),
        bottom=_ESC_HINT,
        bottom_within_last=_ESC_HINT_WITHIN_LAST,
    )


UI_PATTERNS: list[UIPattern] = [
    # Checked against live 2.1.354, 2.1.355 and 2.1.358 panes (tests/ccbot/panes).
    # One question: "Ask · Header". Several: "Ask  Header ✔   Header   Submit".
    _current_dialog("AskUserQuestion", r"^\s*Ask(?: · | {2,})\S"),
    _current_dialog("ExitPlanMode", r"^\s*Would you like to proceed\?"),
    _current_dialog(
        "PermissionPrompt",
        r"^\s*Do you want to (?:proceed\?|(?:make this edit|create|delete|allow)\b)",
    ),
    _current_dialog("RestoreCheckpoint", r"^\s*Rewind\s*$"),
    _current_dialog("Settings", r"^\s*Select model\s*$", r"^\s*Settings {2,}Status\b"),
    # Shown before Claude starts in a new folder; "No, exit" is preselected.
    _current_dialog("TrustFolder", r"^\s*Trust this folder\?"),
    # Older Claude Code versions.
    UIPattern(
        name="ExitPlanMode",
        top=(
            re.compile(r"^\s*Would you like to proceed\?"),
            # v2.1.29+: longer prefix that may wrap across lines
            re.compile(r"^\s*Claude has written up a plan"),
        ),
        bottom=(
            re.compile(r"^\s*ctrl-g to edit in "),
            re.compile(r"^\s*Esc to (cancel|exit)"),
        ),
    ),
    UIPattern(
        name="AskUserQuestion",
        top=(re.compile(r"^\s*←\s+[☐✔☒]"),),  # Multi-tab: no bottom needed
        bottom=(),
        min_gap=1,
    ),
    UIPattern(
        name="AskUserQuestion",
        top=(re.compile(r"^\s*[☐✔☒]"),),  # Single-tab: bottom required
        bottom=(re.compile(r"^\s*Enter to select"),),
        min_gap=1,
    ),
    UIPattern(
        name="PermissionPrompt",
        top=(
            re.compile(r"^\s*Do you want to proceed\?"),
            re.compile(r"^\s*Do you want to make this edit"),
            re.compile(r"^\s*Do you want to create \S"),
            re.compile(r"^\s*Do you want to delete \S"),
        ),
        bottom=(re.compile(r"^\s*Esc to cancel"),),
    ),
    UIPattern(
        # One-time confirmation shown when Claude starts with
        # --dangerously-skip-permissions ("1. No, exit / 2. Yes, I accept").
        # Wording not captured from a live pane; must precede the generic
        # numbered menu below.
        # Anchored to dialog lines: optional box border or spaces only, so a
        # "●"-prefixed reply that quotes the wording does not match.
        name="BypassPermissionsWarning",
        top=(
            re.compile(
                r"^[\s│┃║|]*(WARNING:\s*)?Claude Code running in Bypass Permissions mode"
            ),
        ),
        bottom=(re.compile(r"^[\s│┃║|]*(❯\s*)?2\.\s*Yes, I accept"),),
        min_gap=2,
        bottom_within_last=8,
    ),
    UIPattern(
        # Permission menu with numbered choices (no "Esc to cancel" line)
        name="PermissionPrompt",
        top=(re.compile(r"^\s*❯\s*1\.\s*Yes"),),
        bottom=(),
        min_gap=2,
    ),
    UIPattern(
        # Bash command approval
        name="BashApproval",
        top=(
            re.compile(r"^\s*Bash command\s*$"),
            re.compile(r"^\s*This command requires approval"),
        ),
        bottom=(re.compile(r"^\s*Esc to cancel"),),
    ),
    UIPattern(
        name="RestoreCheckpoint",
        top=(re.compile(r"^\s*Restore the code"),),
        bottom=(re.compile(r"^\s*Enter to continue"),),
    ),
    UIPattern(
        name="Settings",
        top=(
            re.compile(r"^\s*Settings:.*tab to cycle"),
            re.compile(r"^\s*Select model"),
        ),
        bottom=(
            re.compile(r"Esc to cancel"),
            re.compile(r"Esc to exit"),
            re.compile(r"Enter to confirm"),
            re.compile(r"^\s*Type to filter"),
        ),
    ),
]


# ── Post-processing ──────────────────────────────────────────────────────

_RE_LONG_DASH = re.compile(r"^─{5,}$")


def _shorten_separators(text: str) -> str:
    """Replace lines of 5+ ─ characters with exactly ─────."""
    return "\n".join(
        "─────" if _RE_LONG_DASH.match(line) else line for line in text.split("\n")
    )


# ── Core extraction ──────────────────────────────────────────────────────


def _try_extract(lines: list[str], pattern: UIPattern) -> InteractiveUIContent | None:
    """Try to extract content matching a single UI pattern.

    When ``pattern.bottom`` is empty, the region extends from the top marker
    to the last non-empty line (used for multi-tab AskUserQuestion where the
    bottom delimiter varies by tab).
    """
    if pattern.bottom_within_last:
        return _try_extract_from_bottom(lines, pattern)

    top_idx: int | None = None
    bottom_idx: int | None = None

    for i, line in enumerate(lines):
        if top_idx is None:
            if any(p.search(line) for p in pattern.top):
                top_idx = i
        elif pattern.bottom and any(p.search(line) for p in pattern.bottom):
            bottom_idx = i
            break

    if top_idx is None:
        return None

    # No bottom patterns → use last non-empty line as boundary
    if not pattern.bottom:
        for i in range(len(lines) - 1, top_idx, -1):
            if lines[i].strip():
                bottom_idx = i
                break

    if bottom_idx is None or bottom_idx - top_idx < pattern.min_gap:
        return None

    return _build_content(lines, top_idx, bottom_idx, pattern)


def _try_extract_from_bottom(
    lines: list[str], pattern: UIPattern
) -> InteractiveUIContent | None:
    """Match a pattern whose bottom line must be near the end of the pane.

    Only the last ``bottom_within_last`` non-empty lines may hold the bottom
    marker; the nearest top marker above it starts the region. A marker that
    the pane width wrapped onto the next line is matched too.
    """
    seen = 0
    bottom_idx: int | None = None
    for i in range(len(lines) - 1, -1, -1):
        if not lines[i].strip():
            continue
        if any(p.search(lines[i]) for p in pattern.bottom):
            bottom_idx = i
            break
        if i + 1 < len(lines):
            joined = f"{lines[i].rstrip()} {lines[i + 1].strip()}"
            if any(p.search(joined) for p in pattern.bottom):
                bottom_idx = i + 1
                break
        seen += 1
        if seen >= pattern.bottom_within_last:
            return None

    if bottom_idx is None:
        return None

    for i in range(bottom_idx - pattern.min_gap, -1, -1):
        if any(p.search(lines[i]) for p in pattern.top):
            return _build_content(lines, i, bottom_idx, pattern)
    return None


def _build_content(
    lines: list[str], top_idx: int, bottom_idx: int, pattern: UIPattern
) -> InteractiveUIContent:
    """Join the matched region, both boundary lines included."""
    content = "\n".join(lines[top_idx : bottom_idx + 1]).rstrip()
    return InteractiveUIContent(content=_shorten_separators(content), name=pattern.name)


# ── Public API ───────────────────────────────────────────────────────────


def extract_interactive_content(pane_text: str) -> InteractiveUIContent | None:
    """Extract content from an interactive UI in terminal output.

    Tries each UI pattern in declaration order; first match wins.
    Returns None if no recognizable interactive UI is found.
    """
    if not pane_text:
        return None

    lines = pane_text.strip().split("\n")
    for pattern in UI_PATTERNS:
        result = _try_extract(lines, pattern)
        if result:
            return result
    return None


def is_interactive_ui(pane_text: str) -> bool:
    """Check if terminal currently shows an interactive UI."""
    return extract_interactive_content(pane_text) is not None


def is_bypass_warning(pane_text: str) -> bool:
    """Check if the pane shows Claude's one-time Bypass Permissions warning."""
    content = extract_interactive_content(pane_text)
    return content is not None and content.name == "BypassPermissionsWarning"


# ── Status line parsing ─────────────────────────────────────────────────

# Spinner characters Claude Code uses in its status line
STATUS_SPINNERS = frozenset(["·", "✻", "✽", "✶", "✳", "✢", "*"])


# A prompt border that carries a session name, as background session views
# draw it: ``──────── agent-name ─``.
_RE_NAMED_BORDER = re.compile(r"─{2,} \S(?:.*\S)? ─+")


def _is_chrome_separator(stripped: str) -> bool:
    """Return True if a stripped pane line is Claude Code's prompt border.

    Accepts a plain run of ``─`` (20+ chars) and the named border used by
    background session views, which needs at least 10 ``─`` so prose like
    ``── note ──`` never counts.
    """
    if len(stripped) < 20:
        return False
    if all(c == "─" for c in stripped):
        return True
    return bool(_RE_NAMED_BORDER.fullmatch(stripped)) and stripped.count("─") >= 10


# First character of the input box: normal prompt or "!" bash mode.
_INPUT_MARKERS = ("❯", "!")


def _find_prompt_top(lines: list[str]) -> int | None:
    """Return the index of the border above Claude Code's input box.

    The box sits between two borders. Agent and background task panels can
    follow it, so its distance from the bottom varies. Without a complete box,
    fall back to the topmost border in the last 10 lines.
    """
    borders = [
        i
        for i, line in enumerate(lines)
        if line.startswith("─") and _is_chrome_separator(line.strip())
    ]
    for top, bottom in reversed(list(zip(borders, borders[1:]))):
        if bottom - top > 1 and lines[top + 1].startswith(_INPUT_MARKERS):
            return top

    for i in range(max(0, len(lines) - 10), len(lines)):
        if _is_chrome_separator(lines[i].strip()):
            return i
    return None


def parse_status_line(pane_text: str) -> str | None:
    """Extract the Claude Code status line from terminal output.

    The status line is the spinner line while Claude works ("✽ Working… (3s)")
    and the summary once it finishes ("✻ Worked for 3m 17s · done 23.03"). It
    is the last block above the input box and starts in the first column.
    Indented lines may follow it: tips, the task list, or a notice such as
    "✔ Update installed". Every other block also starts in the first column
    ("●", "❯"), so the first such line decides, and ``·`` bullets inside
    Claude's output never match.

    Returns the text after the spinner, or None if no status line found.
    """
    if not pane_text:
        return None

    lines = pane_text.split("\n")
    prompt_top = _find_prompt_top(lines)
    if prompt_top is None:
        return None  # No chrome visible — can't determine status

    for line in reversed(lines[:prompt_top]):
        if not line.strip() or line[0].isspace():
            continue
        if line[0] in STATUS_SPINNERS:
            return line[1:].strip()
        return None
    return None


# ── Agent view detection ────────────────────────────────────────────────

# Claude Code's agent view (the background session list opened with ← or by
# leaving `claude attach`) has a prompt that starts a NEW agent on Enter.
# Markers observed in Claude Code 2.1.332: the prompt placeholder and the
# footer key hints. Only the bottom of the pane is searched, so a transcript
# quoting them does not count.
_AGENT_VIEW_PLACEHOLDER = "describe a task for a new session"
_AGENT_VIEW_FOOTER = ("enter to return", "space to reply")
_AGENT_VIEW_TAIL_LINES = 15


def is_agent_view(pane_text: str) -> bool:
    """Detect Claude Code's agent view in the bottom lines of a pane."""
    if not pane_text:
        return False
    lines = pane_text.rstrip("\n").split("\n")[-_AGENT_VIEW_TAIL_LINES:]
    for line in lines:
        stripped = line.strip()
        if stripped.lstrip("❯").strip() == _AGENT_VIEW_PLACEHOLDER:
            return True
        if all(marker in stripped for marker in _AGENT_VIEW_FOOTER):
            return True
    return False


# ── Pane chrome stripping & bash output extraction ─────────────────────


def strip_pane_chrome(lines: list[str]) -> list[str]:
    """Strip Claude Code's bottom chrome (prompt area + status bar).

    The bottom of the pane looks like::

        ────────────────────────  (separator)
        ❯                        (prompt)
        ────────────────────────  (separator)
          [Opus 4.6] Context: 34%
          ⏵⏵ bypass permissions…

    This function finds the border above the input box and strips everything
    from there down.
    """
    prompt_top = _find_prompt_top(lines)
    return lines if prompt_top is None else lines[:prompt_top]


def extract_bash_output(pane_text: str, command: str) -> str | None:
    """Extract ``!`` command output from a captured tmux pane.

    Searches from the bottom for the ``! <command>`` echo line, then
    returns that line and everything below it (including the ``⎿`` output).
    Returns *None* if the command echo wasn't found.
    """
    lines = strip_pane_chrome(pane_text.splitlines())

    # Find the last "! <command>" echo line (search from bottom).
    # Match on the first 10 chars of the command in case the line is truncated.
    cmd_idx: int | None = None
    match_prefix = command[:10]
    for i in range(len(lines) - 1, -1, -1):
        stripped = lines[i].strip()
        if stripped.startswith(f"! {match_prefix}") or stripped.startswith(
            f"!{match_prefix}"
        ):
            cmd_idx = i
            break

    if cmd_idx is None:
        return None

    # Include the command echo line and everything after it
    raw_output = lines[cmd_idx:]

    # Strip trailing empty lines
    while raw_output and not raw_output[-1].strip():
        raw_output.pop()

    if not raw_output:
        return None

    return "\n".join(raw_output).strip()


# ── Usage modal parsing ──────────────────────────────────────────────────────────


@dataclass
class UsageInfo:
    """Parsed output from Claude Code's /usage modal."""

    raw_text: str  # Full captured pane text
    parsed_lines: list[str]  # Cleaned content lines from the modal


def parse_usage_output(pane_text: str) -> UsageInfo | None:
    """Extract usage information from Claude Code's /usage settings tab.

    The /usage modal shows a Settings overlay with a "Usage" tab containing
    progress bars and reset times.  This parser looks for the Settings header
    line, then collects all content until "Esc to cancel".

    Returns UsageInfo with cleaned lines, or None if not detected.
    """
    if not pane_text:
        return None

    lines = pane_text.strip().split("\n")

    # Find the Settings header that indicates we're in the usage modal
    start_idx: int | None = None
    end_idx: int | None = None

    for i, line in enumerate(lines):
        stripped = line.strip()
        if start_idx is None:
            # The usage tab header line
            if "Settings:" in stripped and "Usage" in stripped:
                start_idx = i + 1  # skip the header itself
        else:
            if stripped.startswith("Esc to"):
                end_idx = i
                break

    if start_idx is None:
        return None
    if end_idx is None:
        end_idx = len(lines)

    # Collect content lines, stripping progress bar characters and whitespace
    cleaned: list[str] = []
    for line in lines[start_idx:end_idx]:
        # Strip the line but preserve meaningful content
        stripped = line.strip()
        if not stripped:
            continue
        # Remove progress bar block characters but keep the rest
        # Progress bars are like: █████▋   38% used
        # Strip leading block chars, keep the percentage
        stripped = re.sub(r"^[\u2580-\u259f\s]+", "", stripped).strip()
        if stripped:
            cleaned.append(stripped)

    if cleaned:
        return UsageInfo(raw_text=pane_text, parsed_lines=cleaned)

    return None
