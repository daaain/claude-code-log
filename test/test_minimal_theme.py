"""Unit tests for the minimal theme's template helpers and page structure (P3a/P3b).

The helpers in ``claude_code_log.html.minimal_theme`` feed the minimal
row's gutter (role label, short time, compact tokens) and the header's
meta line; they're called only from the template's minimal branches.
Browser behaviour (toggle, toolbar, layout) is in
``test_minimal_theme_browser.py``.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from claude_code_log.converter import (
    convert_jsonl_to,
    load_directory_transcripts,
    load_transcript,
)
from claude_code_log.html import minimal_theme
from claude_code_log.html.renderer import generate_html

TEST_DATA = Path(__file__).parent / "test_data"
REPRESENTATIVE = TEST_DATA / "representative_messages.jsonl"


def _msg(**content: Any) -> Any:
    return cast(Any, SimpleNamespace(content=SimpleNamespace(**content)))


class TestRoleLabel:
    @pytest.mark.parametrize(
        ("classes", "label"),
        [
            ("user", "User"),
            ("user steering", "Steer"),
            ("user slash-command", "Command"),
            ("user command-output", "Output"),
            ("user compacted", "Compacted"),
            ("user task-notification", "Async"),
            ("user teammate", "Teammate"),
            ("assistant", "Assistant"),
            ("assistant sidechain agent-depth-1", "Agent"),
            ("thinking", "Thinking"),
            ("tool_result", "Result"),
            ("tool_result error", "Error"),
            ("system system-info", "System"),
            ("system system-warning", "Warning"),
            ("system system-error", "Error"),
            ("system system-hook", "Hook"),
            ("system system-away-summary", "Recap"),
            ("bash-input", "Bash"),
            ("bash-output", "Output"),
            ("tool_use workflow_phase", "Phase"),
            ("tool_use workflow_agent", "Agent"),
            ("unknown", "Unknown"),
        ],
    )
    def test_labels_follow_the_css_taxonomy(self, classes: str, label: str) -> None:
        assert minimal_theme.role_label(_msg(), classes) == label

    def test_tool_use_is_labelled_by_tool_name(self) -> None:
        assert minimal_theme.role_label(_msg(tool_name="Read"), "tool_use") == "Read"
        assert minimal_theme.role_label(_msg(), "tool_use memory") == "Tool"


class TestGenericTitle:
    @pytest.mark.parametrize(
        "title",
        [
            "",
            None,
            "User",
            "🤷 User",
            "🤖 Assistant",
            "💭 Thinking",
            "🔗 Sub-assistant",
        ],
    )
    def test_role_only_titles_are_generic(self, title: Any) -> None:
        assert minimal_theme.is_generic_title(title)

    @pytest.mark.parametrize(
        "title",
        [
            "📝 Edit <span class='tool-summary'>/tmp/x.py</span>",
            "🔄 Async result <span>Agent &quot;x&quot; completed</span>",
            "🚨 Error",
        ],
    )
    def test_informative_titles_stay(self, title: str) -> None:
        assert not minimal_theme.is_generic_title(title)


class TestCallTitle:
    """The call line drops the pictograph and the name the gutter repeats."""

    def _split(self, title: str, classes: str = "tool_use", **content: Any) -> Any:
        return minimal_theme.call_title(title, _msg(**content), classes)

    def test_tool_name_and_emoji_move_to_the_hidden_prefix(self) -> None:
        parts = self._split(
            "📝 Edit <span class='tool-summary'>/tmp/x.py</span>", tool_name="Edit"
        )
        assert parts["prefix"] == "📝 Edit "
        assert parts["rest"] == "<span class='tool-summary'>/tmp/x.py</span>"
        assert not parts["generic"]
        # The whole title survives as plain text for the tooltip.
        assert parts["tooltip"] == "📝 Edit /tmp/x.py"

    def test_name_only_titles_become_generic(self) -> None:
        for title, name in (
            ("🛠️ TodoWrite", "TodoWrite"),
            ("📝 Todo List", "TodoWrite"),
        ):
            parts = self._split(title, tool_name=name)
            assert parts["generic"], title
            assert parts["rest"] == ""

    def test_role_label_and_separator(self) -> None:
        hook = self._split("🪝 Hook · Stop", "system system-hook-attachment")
        assert (hook["prefix"], hook["rest"]) == ("🪝 Hook · ", "Stop")
        phase = self._split("🧩 Phase: Map", "tool_use workflow_phase")
        assert phase["rest"] == "Map"
        error = self._split("🚨 Error", "tool_result error")
        assert error["generic"]

    def test_task_tools_drop_the_task_word(self) -> None:
        parts = self._split(
            "🛠️ Task <code>#1</code> <span class='tool-summary'>Add</span>",
            tool_name="TaskCreate",
        )
        assert parts["rest"].startswith("<code>#1</code>")

    def test_a_longer_word_is_not_the_name(self) -> None:
        parts = self._split("🛠️ Tasks remaining", tool_name="Task")
        assert parts["rest"] == "Tasks remaining"

    def test_ascii_symbols_are_content_not_decoration(self) -> None:
        parts = self._split("/test-command", "user slash-command")
        assert parts["prefix"] == ""
        assert parts["rest"] == "/test-command"

    def test_title_hint_joins_the_tooltip(self) -> None:
        parts = minimal_theme.call_title(
            "💻 Bash <span class='tool-summary'>Run it</span>",
            _msg(tool_name="Bash"),
            "tool_use",
            "ID: toolu_1",
        )
        assert parts["tooltip"] == "💻 Bash Run it · ID: toolu_1"

    def test_role_tooltip_only_when_a_hidden_title_said_more(self) -> None:
        """A name-only title is hidden, so the role label carries its tooltip;
        a bare-role title adds nothing, and a visible title keeps its own."""
        name_only = minimal_theme.call_title(
            "🛠️ mcp__x__scan", _msg(tool_name="mcp__x__scan"), "tool_use", "ID: t1"
        )
        assert name_only["generic"]
        assert name_only["role_tooltip"] == "🛠️ mcp__x__scan · ID: t1"
        assert self._split("💭 Thinking", "thinking")["role_tooltip"] == ""
        visible = self._split(
            "📝 Edit <span class='tool-summary'>/tmp/x.py</span>", tool_name="Edit"
        )
        assert not visible["generic"] and visible["role_tooltip"] == ""

    def test_role_only_titles_stay_generic(self) -> None:
        assert self._split("🤷 User", "user")["generic"]
        assert self._split("🔗 Sub-assistant", "assistant sidechain")["generic"]
        assert self._split("", "assistant")["generic"]


class TestSessionHeader:
    def test_summary_and_short_id(self) -> None:
        content = SimpleNamespace(
            title="Fix the bug • abcdef12",
            session_id="abcdef1234",
            summary="Fix the bug",
        )
        html = minimal_theme.session_header(content, "Fix the bug • abcdef12")
        assert "<span class='mn-sh-sum' title='Fix the bug'>Fix the bug</span>" in html
        assert (
            "<span class='mn-sh-id' title='Session abcdef1234'>abcdef12</span>" in html
        )
        assert "•" not in html

    def test_keeps_badges_and_backlink(self) -> None:
        content = SimpleNamespace(
            title="abcdef12", session_id="abcdef1234", summary=None
        )
        formatted = (
            '<a class="session-backlink">↳ continues from x</a>abcdef12'
            '<span class="session-team-badge">Team</span>'
        )
        html = minimal_theme.session_header(content, formatted)
        assert html.startswith('<a class="session-backlink">')
        assert "<span class='mn-sh-id'" in html
        assert html.endswith('<span class="session-team-badge">Team</span>')


class TestPygmentsDark:
    def test_committed_sheet_matches_the_generator(self) -> None:
        """Drift guard: regenerate with scripts/generate_minimal_pygments_css.py."""
        import importlib.util

        script = (
            Path(__file__).parent.parent
            / "scripts"
            / "generate_minimal_pygments_css.py"
        )
        spec = importlib.util.spec_from_file_location("gen_pygments_dark", script)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert module.OUTPUT.read_text(encoding="utf-8") == module.build_css()

    def test_sheet_is_scoped_to_both_dark_selectors(self) -> None:
        sheet = (
            Path(str(minimal_theme.__file__)).parent
            / "templates"
            / "components"
            / "minimal"
            / "pygments_dark.css"
        ).read_text(encoding="utf-8")
        rules = [
            line.strip()
            for line in sheet.splitlines()
            if line.strip().startswith((":root", ".highlight"))
        ]
        assert rules
        media = [r for r in rules if r.startswith(':root:not([data-theme="light"])')]
        forced = [r for r in rules if r.startswith(':root[data-theme="dark"]')]
        assert len(media) == len(forced) == len(rules) / 2
        assert all(" .theme-minimal .highlight ." in r for r in rules)
        # The classic bold keyword must not leak into dark mode.
        assert any(
            r.endswith(".highlight .k { font-weight: normal; color: #ff7b72 }")
            for r in forced
        )


class TestDarkTokens:
    """tokens.css states the dark palette twice: once for the system's dark
    scheme, once for the in-page toggle's explicit ``data-theme="dark"``.
    A token missing from either block silently falls back to its light
    value in that mode, so the two must declare the same tokens, the same
    values, each exactly once."""

    @staticmethod
    def _declarations(block: str) -> list[tuple[str, str]]:
        import re

        block = re.sub(r"/\*.*?\*/", "", block, flags=re.DOTALL)
        return re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", block)

    @staticmethod
    def _block(sheet: str, selector: str) -> str:
        start = sheet.index("{", sheet.index(selector)) + 1
        return sheet[start : sheet.index("}", start)]

    def test_both_dark_blocks_define_the_same_tokens(self) -> None:
        sheet = (
            Path(str(minimal_theme.__file__)).parent
            / "templates"
            / "components"
            / "minimal"
            / "tokens.css"
        ).read_text(encoding="utf-8")
        media = sheet[sheet.index("@media (prefers-color-scheme: dark)") :]
        system = self._declarations(
            self._block(media, ':root:not([data-theme="light"])')
        )
        forced = self._declarations(self._block(sheet, ':root[data-theme="dark"]'))
        assert system and forced
        for declarations in (system, forced):
            names = [name for name, _ in declarations]
            assert len(names) == len(set(names)), "a token is declared twice"
        assert dict(system) == dict(forced)
        # Every dark token but the teammate colours (whose light values
        # live with the classic stylesheets) overrides one in :root, so a
        # misspelt name cannot hide in both blocks at once.
        light = dict(self._declarations(self._block(sheet, ":root {")))
        assert {n for n, _ in forced if not n.startswith("--cc-")} <= set(light)


class TestCompactNumbers:
    @pytest.mark.parametrize(
        ("value", "text"),
        [
            (0, "0"),
            (950, "950"),
            (1000, "1k"),
            (9400, "9.4k"),
            (61234, "61.2k"),
            (182345, "182k"),
            (1_400_000, "1.4M"),
            (2_000_000_000, "2B"),
        ],
    )
    def test_compact_count(self, value: int, text: str) -> None:
        assert minimal_theme.compact_count(value) == text

    @pytest.mark.parametrize(
        ("value", "text"),
        [
            (9400, "9.4k"),
            (61234, "61k"),
            (97940, "98k"),
            (97951, "98k"),
        ],
    )
    def test_compact_count_threshold(self, value: int, text: str) -> None:
        assert minimal_theme.compact_count(value, decimal_threshold=10) == text

    @pytest.mark.parametrize("cache_read", [97940, 97951])
    def test_token_usage_rounds_near_compact_boundary(self, cache_read: int) -> None:
        token_usage = (
            f"Input: 2 | Output: 364 | Cache Creation: 20012 | Cache Read: {cache_read}"
        )
        assert minimal_theme.compact_token_usage_parts(token_usage) == (
            "98k+20k",
            "364",
        )

    def test_token_usage_uses_one_precision_rule_for_uncached_and_output(self) -> None:
        assert minimal_theme.compact_token_usage_parts(
            "Input: 61234 | Output: 1400"
        ) == ("61k", "1.4k")
        assert minimal_theme.compact_token_usage_parts(
            "Input: 2 | Output: 12345 | Cache Creation: 20012 | Cache Read: 97521"
        ) == ("98k+20k", "12k")

    def test_token_usage_marks_a_turn_that_only_read_the_cache(self) -> None:
        # A fully cached turn (a Codex step can report no uncached input)
        # must not look like an uncached one.
        assert minimal_theme.compact_token_usage_parts(
            "Output: 50 | Cache Read: 97521"
        ) == ("98k+0", "50")

    def test_token_usage_parts_split_context_and_output_lines(self) -> None:
        issue_example = (
            "Input: 2 | Output: 364 | Cache Creation: 20012 | Cache Read: 97521"
        )
        assert minimal_theme.compact_token_usage_parts(issue_example) == (
            "98k+20k",
            "364",
        )
        assert minimal_theme.compact_token_usage_parts(
            "Input: 3 | Output: 1400 | Cache Creation: 1000"
        ) == ("+1k", "1.4k")
        assert minimal_theme.compact_token_usage_parts("Input: 25 | Output: 120") == (
            "25",
            "120",
        )
        assert minimal_theme.compact_token_usage_parts(None) == ("", "")
        assert minimal_theme.compact_token_usage_parts("no numbers") == ("", "")

    def test_token_usage_tooltip_explains_the_compact_figures(self) -> None:
        issue_example = (
            "Input: 2 | Output: 364 | Cache Creation: 20012 | Cache Read: 97521"
        )
        assert (
            minimal_theme.token_usage_tooltip(issue_example)
            == "Cache read 97,521 + new 20,014 (cache write 20,012, uncached 2) · output 364"
        )
        assert (
            minimal_theme.token_usage_tooltip("Input: 25 | Output: 120")
            == "Input 25 · output 120"
        )
        assert minimal_theme.token_usage_tooltip(None) == ""
        assert minimal_theme.token_usage_tooltip("no numbers") == ""

    def test_gutter_time(self) -> None:
        assert minimal_theme.gutter_time("2025-07-03 15:50:07") == "15:50:07"
        assert minimal_theme.gutter_time("15:50:07") == "15:50:07"
        assert minimal_theme.gutter_time("") == ""


class TestPageMeta:
    def test_single_session(self) -> None:
        sessions = [
            {
                "id": "3f9a21c4-aaaa",
                "timestamp_range": "2026-10-03 14:02:00 - 2026-10-03 14:31:00",
                "message_count": 46,
                "total_input_tokens": 2_000,
                "total_cache_creation_tokens": 40_000,
                "total_output_tokens": 9_400,
                "peak_context_tokens": 61_200,
            }
        ]
        assert minimal_theme.page_meta(sessions, None) == [
            "3f9a21c4",
            "2026-10-03 14:02:00 - 2026-10-03 14:31:00",
            "46 msgs",
            "61.2k peak",
            "42k new",
            "9.4k out",
        ]

    def test_several_sessions_take_the_largest_peak_and_sum_the_rest(
        self,
    ) -> None:
        sessions = [
            {
                "id": "a",
                "message_count": 3,
                "total_input_tokens": 10,
                "total_output_tokens": 5,
                "peak_context_tokens": 900,
            },
            {
                "id": "b",
                "message_count": 4,
                "total_input_tokens": 20,
                "total_output_tokens": 5,
                "peak_context_tokens": 400,
            },
            # Branch and fork rows are not sessions: their figures (here
            # deliberately large) must not count.
            {
                "id": "b@x",
                "is_branch": True,
                "message_count": 99,
                "peak_context_tokens": 99_999,
            },
            {"id": "f", "is_fork_point": True, "total_output_tokens": 99_999},
        ]
        assert minimal_theme.page_meta(sessions, None) == [
            "2 sessions",
            "7 msgs",
            "900 peak",
            "30 new",
            "10 out",
        ]

    def test_page_stats_win_on_paginated_pages(self) -> None:
        sessions = [
            {"id": "a", "message_count": 3, "total_output_tokens": 50},
            {"id": "b", "message_count": 4},
        ]
        stats = {
            "message_count": 120,
            "date_range": "2026-10-01 - 2026-10-03",
            "token_summary": "Input: 1,000 | Output: 2,000 | Cache Creation: 500",
            "total_input_tokens": 1_000,
            "total_cache_creation_tokens": 500,
            "total_output_tokens": 2_000,
            "peak_context_tokens": 7_000,
        }
        assert minimal_theme.page_meta(sessions, stats) == [
            "2 sessions",
            "2026-10-01 - 2026-10-03",
            "120 msgs",
            "7k peak",
            "1.5k new",
            "2k out",
        ]

    def test_nothing_to_say(self) -> None:
        assert minimal_theme.page_meta([], None) == []


class TestMinimalPage:
    def test_rows_carry_gutter_spans(self) -> None:
        html = generate_html(
            load_transcript(REPRESENTATIVE, silent=True), "T", theme="minimal"
        )
        assert (
            "<span class='mn-role'><svg class='mn-ic' aria-hidden='true'>"
            "<use href='#mi-user'/></svg>User</span>" in html
        )
        assert (
            "<span class='mn-role'><svg class='mn-ic' aria-hidden='true'>"
            "<use href='#mi-edit'/></svg>Edit</span>" in html
        )
        assert "<span class='mn-time'>15:50:07</span>" in html
        assert (
            "<span class='mn-tok' title='Input 25 · output 120'>25</span>"
            "<span class='mn-tok mn-tok-out' title='Input 25 · output 120'>120</span>"
            in html
        )
        assert "class='mn-title mn-generic'" in html
        # Call line: emoji and tool name hidden (kept for search), path shown.
        assert (
            "<span class='mn-tn'>📝 Edit </span><span class='tool-summary'>"
            "/tmp/decorator_example.py</span>" in html
        )
        # Compact session header: summary, short id, model.
        assert "<span class='mn-sh-sum' title='User learned about" in html
        assert (
            "<span class='mn-sh-id' title='Session test_session'>test_ses</span>"
            in html
        )
        assert "Session: User learned" not in html
        # P3b sheets are inlined.
        assert ':root[data-theme="dark"] .theme-minimal .highlight .k' in html
        assert "--cc-blue-bg: color-mix(" in html
        assert (
            "<div class='mn-stage'><div id='dag-rail' aria-hidden='true'></div>"
            '<div id="transcript">' in html
        )
        assert (
            "<div class='mn-seg mn-branches' role='group' aria-label='Branches' hidden>"
            in html
        )
        assert ".theme-minimal .mn-stage.dag-on #transcript .children.dag-entry" in html
        assert "window.claudeLogDag = {" in html
        assert "<nav class='mn-toolbar' aria-label='Transcript tools'>" in html
        # The head applies a stored colour scheme before the body exists.
        head = html.split("</head>", 1)[0]
        assert "claude-code-log:theme" in head
        assert "--bg: #14161a" in head  # dark tokens
        assert "theme-minimal" not in generate_html(
            load_transcript(REPRESENTATIVE, silent=True), "T", theme="classic"
        )

    def test_paginated_minimal_page_keeps_the_next_link_markers(
        self, tmp_path: Path
    ) -> None:
        """converter's bounded read expects the nav block early in the page."""
        from claude_code_log.converter import _NAV_BLOCK_PREFIX_CHARS

        project = tmp_path / "project"
        source = (
            TEST_DATA
            / "real_projects"
            / "-Users-dain-workspace-coderabbit-review-helper"
        )
        import shutil

        shutil.copytree(source, project)
        convert_jsonl_to("html", project, silent=True, theme="minimal", page_size=30)
        first = (project / "combined_transcripts.html").read_text(encoding="utf-8")
        start = first.index("<!-- PAGINATION_NEXT_LINK_START -->")
        assert "<!-- PAGINATION_NEXT_LINK_END -->" in first
        assert start < _NAV_BLOCK_PREFIX_CHARS


class TestCompactSpawnRows:
    """P7c: the minimal theme's spawn row — prompt preview, no ``Run`` row,
    the async acknowledgement marked for the engine; classic unchanged."""

    def test_short_prompt_stays_inline(self) -> None:
        from claude_code_log.html.tool_formatters import format_task_prompt_preview

        html = format_task_prompt_preview("Find every hard-coded colour.")
        assert html.startswith('<div class="task-prompt markdown">')
        assert "<details" not in html

    @pytest.mark.parametrize(
        "prompt",
        [
            "Explore the codebase. Focus on:\n\n1. How ZIP files are found\n2. Tests\n3. Docs",
            "word " * 60,  # one long line
        ],
        ids=["many-lines", "one-long-line"],
    )
    def test_long_prompt_is_a_two_line_preview(self, prompt: str) -> None:
        from claude_code_log.html.tool_formatters import format_task_prompt_preview

        html = format_task_prompt_preview(prompt)
        assert "<details class='collapsible-code'>" in html
        preview = html.split("<div class='preview-content markdown'>", 1)[1].split(
            "</div>", 1
        )[0]
        full = html.split("<div class='code-full markdown'>", 1)[1]
        # The first two non-blank lines, no "..." filler; the body has it all.
        assert "..." not in preview
        if "\n" in prompt:
            assert "How ZIP files are found" in preview and "Tests" not in preview
            assert "Docs" in full
        else:
            assert full.count("word") == 60

    def _spawn(self, theme: str) -> str:
        from claude_code_log.html.renderer import HtmlRenderer
        from claude_code_log.models import TaskInput

        renderer = HtmlRenderer()
        renderer.theme = theme
        task = TaskInput(
            prompt="Audit the colours.",
            description="Audit",
            subagent_type="Explore",
            run_in_background=True,
            name="alice",
        )
        return renderer.format_TaskInput(task, cast(Any, SimpleNamespace(meta=None)))

    def test_minimal_drops_the_run_row_only(self) -> None:
        minimal, classic = self._spawn("minimal"), self._spawn("classic")
        assert "<dt>Run</dt>" in classic
        assert "<dt>Run</dt>" not in minimal
        assert "alice" in minimal  # the other teammate fields stay


class TestAnswerPreviews:
    """P8: an agent's answer on its merge row — a sync ``Task`` result, an
    async ``<task-notification>`` — is the same two-line preview as a long
    prompt once it is longer than three lines; classic keeps the 20-line
    threshold."""

    LONG = "## Findings\n\n" + "\n".join(f"- point {n}" for n in range(1, 9))

    @staticmethod
    def _preview(html: str) -> str:
        return html.split("<div class='preview-content markdown'>", 1)[1].split(
            "</div>", 1
        )[0]

    def _result(self, theme: str, text: str) -> str:
        from claude_code_log.html.renderer import HtmlRenderer
        from claude_code_log.models import TaskOutput

        renderer = HtmlRenderer()
        renderer.theme = theme
        return renderer.format_TaskOutput(
            TaskOutput(result=text), cast(Any, SimpleNamespace(meta=None))
        )

    def _notification(self, theme: str, text: str) -> str:
        from claude_code_log.html.renderer import HtmlRenderer
        from claude_code_log.models import MessageMeta, TaskNotificationMessage

        renderer = HtmlRenderer()
        renderer.theme = theme
        content = TaskNotificationMessage(
            MessageMeta.empty(), task_id="a1", status="completed", result_text=text
        )
        return renderer.format_TaskNotificationMessage(
            content, cast(Any, SimpleNamespace(meta=None))
        )

    @pytest.mark.parametrize("kind", ["result", "notification"])
    def test_a_long_answer_is_a_two_line_preview(self, kind: str) -> None:
        render = self._result if kind == "result" else self._notification
        minimal = render("minimal", self.LONG)
        assert "<details class='collapsible-code'>" in minimal
        preview = self._preview(minimal)
        # The first two non-blank lines (the heading and the first point).
        assert "Findings" in preview and "point 1" in preview
        assert "point 2" not in preview and "..." not in preview
        assert "point 8" in minimal.split("<div class='code-full markdown'>", 1)[1]
        assert "<span class='line-count'>10 lines</span>" in minimal
        # Classic: under its 20-line threshold, so shown in full.
        assert "<details" not in render("classic", self.LONG)

    @pytest.mark.parametrize("kind", ["result", "notification"])
    def test_a_short_answer_stays_inline(self, kind: str) -> None:
        render = self._result if kind == "result" else self._notification
        html = render("minimal", "Done: 3 files changed.\nAll tests pass.")
        assert "<details" not in html
        assert "All tests pass." in html

    def test_one_long_line_previews(self) -> None:
        html = self._result("minimal", "word " * 80)
        assert "<details class='collapsible-code'>" in html


class TestLongDiffAndCommandPreviews:
    """P8: a long Edit / MultiEdit diff and a long Bash command preview in
    the minimal theme (first three lines, ``+N lines``); classic shows them
    in full."""

    OLD = "\n".join(f"line {n}" for n in range(30))
    NEW = "\n".join(f"line {n}!" for n in range(30))

    def _renderer(self, theme: str) -> Any:
        from claude_code_log.html.renderer import HtmlRenderer

        renderer = HtmlRenderer()
        renderer.theme = theme
        return renderer

    def test_a_long_diff_previews(self) -> None:
        from claude_code_log.models import EditInput

        edit = EditInput(file_path="/a.py", old_string=self.OLD, new_string=self.NEW)
        msg = cast(Any, SimpleNamespace(meta=None))
        minimal = self._renderer("minimal").format_EditInput(edit, msg)
        classic = self._renderer("classic").format_EditInput(edit, msg)
        assert "<details" not in classic
        assert "<details class='collapsible-code'>" in minimal
        summary = minimal.split("<summary>", 1)[1].split("</summary>", 1)[0]
        assert summary.count("<div class='diff-line") == 3
        assert "<span class='line-count'>60 lines</span>" in summary
        full = minimal.split("<div class='code-full'>", 1)[1]
        assert full.count("<div class='diff-line") == 60
        # The body is exactly classic's diff.
        assert classic.split("<div class='edit-diff'>", 1)[1] in full

    def test_a_short_diff_stays_whole(self) -> None:
        from claude_code_log.models import EditInput

        edit = EditInput(file_path="/a.py", old_string="a\nb", new_string="a\nc")
        msg = cast(Any, SimpleNamespace(meta=None))
        assert self._renderer("minimal").format_EditInput(edit, msg) == self._renderer(
            "classic"
        ).format_EditInput(edit, msg)

    def test_multiedit_previews_each_long_diff(self) -> None:
        from claude_code_log.models import EditItem, MultiEditInput

        multi = MultiEditInput(
            file_path="/a.py",
            edits=[
                EditItem(old_string=self.OLD, new_string=self.NEW),
                EditItem(old_string="x", new_string="y"),
            ],
        )
        msg = cast(Any, SimpleNamespace(meta=None))
        html = self._renderer("minimal").format_MultiEditInput(multi, msg)
        assert html.count("<details class='collapsible-code'>") == 1

    def test_a_long_command_previews(self) -> None:
        from claude_code_log.models import BashInput

        script = "cat <<'EOF' > x.py\n" + "\n".join(f"print({n})" for n in range(20))
        bash = BashInput(command=script)
        msg = cast(Any, SimpleNamespace(meta=None))
        minimal = self._renderer("minimal").format_BashInput(bash, msg)
        assert "<details" not in self._renderer("classic").format_BashInput(bash, msg)
        summary = minimal.split("<summary>", 1)[1].split("</summary>", 1)[0]
        assert "print(1)" in summary and "print(2)" not in summary
        assert "print(19)" in minimal.split("<div class='code-full'>", 1)[1]
        short = BashInput(command="ls -la")
        assert "<details" not in self._renderer("minimal").format_BashInput(short, msg)


class TestShowcaseFixture:
    """``test_data/minimal_showcase/`` gathers, in one session, the cases a
    reader looks at to see the minimal theme's gutter labels, expand-all
    controls and image sizing; render it with
    ``claude-code-log test/test_data/minimal_showcase --theme minimal``.
    This pins that each case is still there, so the fixture can't rot."""

    @pytest.fixture(scope="class")
    def html(self) -> str:
        entries, tree = load_directory_transcripts(
            TEST_DATA / "minimal_showcase", silent=True
        )
        return generate_html(entries, "Showcase", session_tree=tree, theme="minimal")

    def test_a_long_name_only_tool_moves_its_tooltip_to_the_role(
        self, html: str
    ) -> None:
        assert (
            "<span class='mn-role' title=\"🛠️ "
            "mcp__plugin_showcase_example__inspect_repository_structure"
        ) in html

    def test_the_runtime_only_cases_are_still_there(self, html: str) -> None:
        """The short-first-card hover and the JS truncation tooltip only show
        in a browser; this keeps a fixture trim from dropping their rows."""
        assert "mcp__plugin_showcase_example__refresh_search_index" in html
        assert "<use href='#mi-wakeup'/></svg>ScheduleWakeup</span>" in html

    def test_a_json_result_carries_both_expand_all_kinds(self, html: str) -> None:
        assert "<button type='button' class='tool-params-expand-all'" in html
        for kind in ("properties", "rows"):
            assert (
                "class='tool-param-rows-toggle' data-state='collapsed'"
                f" data-kind='{kind}'"
            ) in html

    def test_two_agent_lanes_and_the_image_in_the_first(self, html: str) -> None:
        transcript = html.split('id="transcript"', 1)[1]
        assert 'data-lane="agent-showcol2"' in transcript
        # The wide image is a Markdown <img> inside the first agent's card:
        # the nearest lane marker before it is that agent's.
        before_image = transcript.split("columns-light.png", 1)[0]
        assert "<img src=" in before_image.rsplit('data-lane="', 1)[1]
        assert before_image.rsplit('data-lane="', 1)[1].startswith("agent-showcol1")
