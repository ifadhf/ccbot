"""Markdown → Telegram MarkdownV2 conversion layer.

Wraps `telegramify_markdown` and adds special handling for expandable
blockquotes (delimited by sentinel tokens from TranscriptParser).
Expandable quotes are escaped and formatted as Telegram >…|| syntax
separately, so the library doesn't mangle them.

Key function: convert_markdown(text) → MarkdownV2 string.
"""

import re
from collections.abc import Iterable
from typing import Any

import mistletoe
from mistletoe import block_token, span_token
from mistletoe.block_token import BlockCode, remove_token
from mistletoe.markdown_renderer import BlankLine, Fragment, LinkReferenceDefinition
from telegramify_markdown import escape_latex
from telegramify_markdown.render import (
    TelegramMarkdownRenderer,
    validate_telegram_emoji,
)

from .transcript_parser import TranscriptParser

_TABLE_SEP_RE = re.compile(r"^[\s|:\-]+$")


def _split_table_row(line: str) -> list[str]:
    """Split a table row by pipes, respecting escaped pipes (\\|)."""
    # Drop only the outer pipes: "|| A |" starts with an empty cell
    content = line.strip().removeprefix("|").removesuffix("|")
    cells = re.split(r"(?<!\\)\|", content)
    return [cell.strip().replace("\\|", "|") for cell in cells]


def convert_markdown_tables(text: str) -> str:
    """Convert markdown tables to card-style key-value format.

    Telegram has no table rendering. This converts each row into a card
    with **Header**: value pairs, separated by horizontal lines — similar
    to how Claude Code renders tables in narrow terminals. A cell whose
    header is empty (usually the row label) is shown without a key.

    Skips tables inside code blocks.
    """
    lines = text.split("\n")
    result: list[str] = []
    i = 0
    in_code_block = False

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # Track code blocks
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            result.append(line)
            i += 1
            continue

        if in_code_block:
            result.append(line)
            i += 1
            continue

        # Check if this looks like a table header row
        if (
            stripped.startswith("|")
            and stripped.endswith("|")
            and "|" in stripped[1:-1]
        ):
            # Headers are made bold below, so drop bold markers they already have
            headers = [
                re.sub(r"^\*\*([^*]+)\*\*$", r"\1", cell)
                for cell in _split_table_row(stripped)
            ]

            # Next line must be separator (---|---|---)
            if i + 1 < len(lines):
                sep_line = lines[i + 1].strip()
                if sep_line.startswith("|") and _TABLE_SEP_RE.match(sep_line):
                    i += 2  # Skip header + separator
                    rows: list[list[str]] = []
                    while i < len(lines):
                        data_line = lines[i].strip()
                        if data_line.startswith("|") and data_line.endswith("|"):
                            rows.append(_split_table_row(data_line))
                            i += 1
                        else:
                            break

                    # Build card-style output
                    separator = "────────────"
                    cards: list[str] = []
                    for row in rows:
                        card_lines: list[str] = []
                        for j, header in enumerate(headers):
                            value = row[j] if j < len(row) else ""
                            if header:
                                card_lines.append(f"**{header}**: {value or '—'}")
                            elif value:
                                # Bold, unless the value has its own asterisks
                                card_lines.append(
                                    value if "*" in value else f"**{value}**"
                                )
                        cards.append("\n".join(card_lines))

                    result.append(f"\n{separator}\n".join(cards))
                    continue

        result.append(line)
        i += 1

    return "\n".join(result)


_EXPQUOTE_RE = re.compile(
    re.escape(TranscriptParser.EXPANDABLE_QUOTE_START)
    + r"([\s\S]*?)"
    + re.escape(TranscriptParser.EXPANDABLE_QUOTE_END)
)

# Characters that must be escaped in Telegram MarkdownV2 plain text
_MDV2_ESCAPE_RE = re.compile(r"([_*\[\]()~`>#+\-=|{}.!\\])")


def _escape_mdv2(text: str) -> str:
    """Escape special characters for Telegram MarkdownV2."""
    return _MDV2_ESCAPE_RE.sub(r"\\\1", text)


# Max rendered chars for a single expandable quote block.
# Leaves room for surrounding text within Telegram's 4096 char message limit.
_EXPQUOTE_MAX_RENDERED = 3800


def _render_expandable_quote(m: re.Match[str]) -> str:
    """Render an expandable blockquote block in raw MarkdownV2.

    Truncates the rendered output to _EXPQUOTE_MAX_RENDERED chars
    to ensure the final message fits within Telegram's 4096 limit.
    """
    inner = m.group(1)
    escaped = _escape_mdv2(inner)
    lines = escaped.split("\n")
    # Build quoted lines, truncating if needed to stay within budget
    built: list[str] = []
    total_len = 0
    suffix = "\n>… \\(truncated\\)||"
    budget = _EXPQUOTE_MAX_RENDERED - len(suffix)
    truncated = False
    for line in lines:
        # +1 for ">" prefix, +1 for "\n" separator
        line_cost = 1 + len(line) + 1
        if total_len + line_cost > budget:
            # Try to fit a partial line
            remaining = budget - total_len - 2  # -2 for ">" and "\n"
            if remaining > 20:
                built.append(f">{line[:remaining]}")
            truncated = True
            break
        built.append(f">{line}")
        total_len += line_cost
    if truncated:
        return "\n".join(built) + suffix
    return "\n".join(built) + "||"


def _escape_tokens(token: Any) -> None:
    """Escape the text of all leaf tokens in place.

    Replaces telegramify_markdown's _update_block. Its escape_markdown() runs a
    second pass that removes one backslash where the source has a backslash
    before a special character. That leaves the character unescaped, or escapes
    the closing backtick of a code span.
    """
    if getattr(token, "children", None):
        for child in token.children:
            _escape_tokens(child)
    elif isinstance(token, block_token.ThematicBreak):
        token.line = "————————"
    elif isinstance(token, (LinkReferenceDefinition, BlankLine)):
        pass
    elif hasattr(token, "content"):
        token.content = _escape_mdv2(token.content)


class _Renderer(TelegramMarkdownRenderer):
    """TelegramMarkdownRenderer with fixes for output Telegram rejects or shows raw.

    Token text is already escaped by _escape_tokens() when these methods run.
    """

    _list_depth = 0
    _in_link = False

    def make_fragments(self, tokens: Iterable[Any]) -> Iterable[Fragment]:
        """Keep two italic markers apart, since "__" means underline.

        Telegram ignores "\\r" between them. Literal underscores are escaped,
        so a bare "_" fragment is always an italic marker.
        """
        previous = ""
        for fragment in super().make_fragments(tokens):
            if previous == fragment.text == "_":
                yield Fragment("\r")
            yield fragment
            previous = fragment.text

    def render_heading(
        self, token: block_token.Heading, max_line_length: int
    ) -> Iterable[str]:
        """Drop the optional closing "#" run, which would be sent unescaped."""
        token.closing_sequence = ""
        return super().render_heading(token, max_line_length)

    def render_fenced_code_block(
        self, token: Any, max_line_length: int
    ) -> Iterable[str]:
        """Always use three backticks, the only code block MarkdownV2 has."""
        token.delimiter = "```"
        return super().render_fenced_code_block(token, max_line_length)

    def render_list_item(
        self, token: block_token.ListItem, max_line_length: int
    ) -> Iterable[str]:
        self._list_depth += 1
        try:
            return list(super().render_list_item(token, max_line_length))
        finally:
            self._list_depth -= 1

    def render_quote(
        self, token: block_token.Quote, max_line_length: int
    ) -> Iterable[str]:
        """Use a plain bar inside lists: ">" is only valid at the line start."""
        if not self._list_depth:
            return super().render_quote(token, max_line_length)
        children: Any = token.children
        lines = self.blocks_to_lines(children, max_line_length=max_line_length)
        return self.prefix_lines(list(lines) or [""], "│ ")

    def render_inline_code(self, token: span_token.InlineCode) -> Iterable[Fragment]:
        """Replace a double-backtick delimiter, which MarkdownV2 does not have.

        Triple backticks are left to the library, which renders them as a block.
        Inside a link the code is plain text: Telegram does not allow both on the
        same characters and would drop the link.
        """
        if self._in_link:
            return self.make_fragments(token.children or ())
        if len(token.delimiter) not in (1, 3):
            token.delimiter = "`"
            token.padding = ""
        return super().render_inline_code(token)

    def render_link_or_image(
        self, token: span_token.SpanToken, target: str
    ) -> Iterable[Fragment]:
        """Render the link text once; the library escapes its formatting again."""
        if validate_telegram_emoji(target):
            return super().render_link_or_image(token, target)
        outer, self._in_link = self._in_link, True
        try:
            text = "".join(f.text for f in self.make_fragments(token.children or ()))
        finally:
            self._in_link = outer
        url = re.sub(r"([)\\])", r"\\\1", target)
        return [Fragment(f"[{text}]({url})")]


def _markdownify(text: str) -> str:
    """Custom markdownify with our rendering rules.

    Uses our TelegramMarkdownRenderer subclass directly (instead of calling
    telegramify_markdown.markdownify) so we can tweak token rules
    inside the context manager — reset_tokens() in __exit__ would
    otherwise undo any module-level changes.

    Custom rules:
      - Disable indented code blocks (only fenced ``` blocks are code).
    """
    with _Renderer(normalize_whitespace=False) as renderer:
        remove_token(BlockCode)
        content = escape_latex(text)
        document = mistletoe.Document(content)
        _escape_tokens(document)
        return renderer.render(document)


def convert_markdown(text: str) -> str:
    """Convert standard Markdown to Telegram MarkdownV2 format.

    Expandable blockquote sections (marked by sentinel tokens from
    TranscriptParser) are extracted, escaped, and formatted separately
    so that telegramify_markdown doesn't mangle the >...|| syntax.
    """
    # Convert markdown tables to card-style format before telegramify
    text = convert_markdown_tables(text)

    # Extract expandable quote blocks before telegramify
    segments: list[tuple[bool, str]] = []  # (is_quote, content)
    last_end = 0
    for m in _EXPQUOTE_RE.finditer(text):
        if m.start() > last_end:
            segments.append((False, text[last_end : m.start()]))
        segments.append((True, m.group(0)))
        last_end = m.end()
    if last_end < len(text):
        segments.append((False, text[last_end:]))

    if not segments:
        return _markdownify(text)

    parts: list[str] = []
    for is_quote, segment in segments:
        if is_quote:
            parts.append(_EXPQUOTE_RE.sub(_render_expandable_quote, segment))
        else:
            parts.append(_markdownify(segment))
    return "".join(parts)
