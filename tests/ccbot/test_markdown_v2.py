"""Tests for Markdown → Telegram MarkdownV2 conversion."""

import pytest

from ccbot.markdown_v2 import (
    _escape_mdv2,
    convert_markdown,
    convert_markdown_tables,
)
from ccbot.transcript_parser import TranscriptParser

EXP_START = TranscriptParser.EXPANDABLE_QUOTE_START
EXP_END = TranscriptParser.EXPANDABLE_QUOTE_END


class TestEscapeMdv2:
    @pytest.mark.parametrize(
        "input_text,expected",
        [
            (
                "_*[]()~>#+\\-=|{}.!",
                "\\_\\*\\[\\]\\(\\)\\~\\>\\#\\+\\\\\\-\\=\\|\\{\\}\\.\\!",
            ),
            ("hello world 123", "hello world 123"),
            ("", ""),
        ],
        ids=["special-chars", "alphanumeric-unchanged", "empty-string"],
    )
    def test_escape(self, input_text: str, expected: str) -> None:
        assert _escape_mdv2(input_text) == expected


class TestConvertMarkdown:
    def test_plain_text(self) -> None:
        result = convert_markdown("hello world")
        assert "hello world" in result

    def test_bold(self) -> None:
        result = convert_markdown("**bold text**")
        assert "*bold text*" in result
        assert "**bold text**" not in result

    def test_code_block_preserved(self) -> None:
        result = convert_markdown("```python\nprint('hi')\n```")
        assert "```" in result
        assert "print" in result

    def test_expandable_quote_sentinels(self) -> None:
        text = f"{EXP_START}quoted content{EXP_END}"
        result = convert_markdown(text)
        assert EXP_START not in result
        assert EXP_END not in result
        assert ">quoted content||" in result

    def test_mixed_text_and_expandable_quote(self) -> None:
        text = f"before {EXP_START}inside quote{EXP_END} after"
        result = convert_markdown(text)
        assert EXP_START not in result
        assert EXP_END not in result
        assert ">inside quote||" in result
        assert "before" in result
        assert "after" in result


class TestConvertMarkdownTables:
    def test_empty_first_header_shows_row_label_only(self) -> None:
        text = "|  | Before | After |\n|---|---|---|\n| Speed | 1 | 2 |"
        assert convert_markdown(text) == "*Speed*\n*Before*: 1\n*After*: 2\n"

    def test_empty_header_without_space_keeps_columns_aligned(self) -> None:
        text = "|| Before | After |\n|---|---|---|\n| Speed | 1 | 2 |"
        assert convert_markdown_tables(text) == "**Speed**\n**Before**: 1\n**After**: 2"

    def test_empty_header_and_empty_value_are_skipped(self) -> None:
        text = "| A |  |\n|---|---|\n| 1 |  |\n|  | x |"
        assert (
            convert_markdown_tables(text) == "**A**: 1\n────────────\n**A**: —\n**x**"
        )

    def test_row_label_with_own_bold(self) -> None:
        text = "|  | A |\n|---|---|\n| **Speed** (new) | 1 |"
        assert convert_markdown(text) == "*Speed* \\(new\\)\n*A*: 1\n"

    def test_bold_header_is_not_doubled(self) -> None:
        text = "| **A** | B |\n|---|---|\n| *1* | 2 |"
        assert convert_markdown(text) == "*A*: _1_\n*B*: 2\n"


class TestTelegramCompatibleOutput:
    """Inputs whose output Telegram used to reject or show with raw markers."""

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("1. Tell:\n   > hello\n   > you", "1\\. Tell:\n   │ hello\n   │ you\n"),
            ("- > quoted", "⦁ │ quoted\n"),
            ("- a\n\n> quoted", "⦁ a\n\n>quoted\n"),
            ("> top\n> level", ">top\n>level\n"),
        ],
        ids=["ordered-list", "bullet", "after-list", "top-level"],
    )
    def test_quote_in_list(self, text: str, expected: str) -> None:
        assert convert_markdown(text) == expected

    @pytest.mark.parametrize(
        "text,expected",
        [
            (r"`a\\`", r"`a\\\\`"),
            (r"`\d+\.`", r"`\\d\+\\\.`"),
            ("```\n\\`\n```", "```\n\\\\\\`\n```"),
            (
                "<details>\nx \\( y\n</details>",
                "<details\\>\nx \\\\\\( y\n</details\\>",
            ),
            (r"C:\\dir 1\. x", r"C:\\dir 1\. x"),
        ],
        ids=["code-end", "code-regex", "fence", "html-block", "plain-text"],
    )
    def test_backslash_before_special_character(self, text: str, expected: str) -> None:
        assert convert_markdown(text).rstrip("\n") == expected

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("*a*_b_", "_a_\r_b_\n"),
            ("x *_y_*", "x _\r_y_\r_\n"),
            ("*a* _b_", "_a_ _b_\n"),
        ],
        ids=["adjacent", "nested", "separate-unchanged"],
    )
    def test_italic_markers_do_not_form_underline(
        self, text: str, expected: str
    ) -> None:
        assert convert_markdown(text) == expected

    @pytest.mark.parametrize(
        "text,expected",
        [
            # Code and link cannot overlap in Telegram, so the link is kept
            ("[`a.b`](http://x)", r"[a\.b](http://x)"),
            ("[**bold**](http://x)", "[*bold*](http://x)"),
            ("[a](http://x/(y))", r"[a](http://x/(y\))"),
            ("[a\nb](http://x)", "[a\nb](http://x)"),
            ("[t][r]\n\n[r]: http://x", "[t](http://x)\n\n🔗[r](http://x)"),
            ("[r][]\n\n[r]: http://x", "[r](http://x)\n\n🔗[r](http://x)"),
        ],
        ids=["code", "bold", "paren-in-url", "two-lines", "reference", "collapsed"],
    )
    def test_link(self, text: str, expected: str) -> None:
        assert convert_markdown(text).rstrip("\n") == expected

    def test_code_after_link_is_still_code(self) -> None:
        assert convert_markdown("[`a`](http://x) `b`") == "[a](http://x) `b`\n"

    def test_double_backtick_code(self) -> None:
        assert convert_markdown("`` a`b ``") == "`a\\`b`\n"

    def test_heading_with_closing_hashes(self) -> None:
        assert convert_markdown("# Title #") == "*📌 Title*\n"

    @pytest.mark.parametrize("fence", ["~~~", "````"])
    def test_other_fences_become_three_backticks(self, fence: str) -> None:
        assert convert_markdown(f"{fence}py\nx\n{fence}") == "```py\nx\n```\n"
