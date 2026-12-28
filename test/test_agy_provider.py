"""Tests for structured Antigravity CLI (agy) provider parsing and depth filtering."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from click.testing import CliRunner
import pytest

from claude_code_log.cli import main
from claude_code_log.converter import compute_project_aggregates
from claude_code_log.html.renderer import generate_html, generate_session_html
from claude_code_log.markdown import MarkdownRenderer
from claude_code_log.models import (
    AssistantTranscriptEntry,
    RenderingDepth,
    SystemTranscriptEntry,
    TextContent,
    ThinkingContent,
    ToolResultContent,
    ToolUseContent,
    UserTranscriptEntry,
)
from claude_code_log.providers.agy import AgyProvider

AGY_FIXTURES = Path(__file__).parent / "test_data" / "agy"
AGY_FIXTURE_SESSION_ID = "22222222-2222-4222-8222-222222222222"


def _make_agy_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    records: list[dict[str, Any]],
    session_id: str = "abcd-1234",
) -> AgyProvider:
    root = tmp_path / "agy"
    logs = root / "brain" / session_id / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )
    provider = AgyProvider()
    monkeypatch.setattr(provider, "get_data_dir", lambda: root)
    return provider


def test_agy_pairs_parallel_tool_calls_with_generic_results_and_decodes_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [
        {
            "type": "USER_INPUT",
            "created_at": "2026-12-05T10:00:00Z",
            "content": "<USER_REQUEST>Check status</USER_REQUEST>",
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:01Z",
            "model": "gemini-4-neon-xhigh",
            "thinking": "Need to read config and run check.",
            "input_tokens": 1200,
            "cache_read_tokens": 800,
            "output_tokens": 150,
            "tool_calls": [
                {
                    "name": "read_file",
                    "args": {
                        "Path": '"/workspace/project/README.md"',
                        "StartLine": "1",
                        "EndLine": "50",
                    },
                },
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": '"git status"',
                        "Truncated": '"unterminated <truncated 10 bytes>',
                    },
                },
            ],
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-05T10:00:02Z",
            "content": "README_BODY_CONTENT",
        },
        {
            "type": "GENERIC",
            "status": "ERROR",
            "created_at": "2026-12-05T10:00:03Z",
            "content": "fatal: not a git repository",
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:04Z",
            "model": "gemini-4-neon-xhigh",
            "input_tokens": 300,
            "cache_read_tokens": 1500,
            "output_tokens": 80,
            "content": "Everything looks good except git is not initialized.",
        },
    ]

    provider = _make_agy_provider(tmp_path, monkeypatch, records)
    entries = list(provider.load_session("abcd-1234"))

    # Expected sequence:
    # 0: user input
    # 1: thinking
    # 2: tool_use (read_file)
    # 3: tool_use (run_command, carries usage & requestId for first PLANNER_RESPONSE)
    # 4: tool_result (for read_file)
    # 5: tool_result (for run_command, is_error=True)
    # 6: assistant text (carries usage & requestId for second PLANNER_RESPONSE)
    assert len(entries) == 7
    assert isinstance(entries[0], UserTranscriptEntry)
    assert isinstance(entries[1], AssistantTranscriptEntry)
    assert isinstance(entries[1].message.content[0], ThinkingContent)
    assert entries[1].message.model == "gemini-4-neon-xhigh"
    assert entries[1].message.usage is None
    assert entries[1].requestId is None

    assert isinstance(entries[2], AssistantTranscriptEntry)
    tool_use_1 = entries[2].message.content[0]
    assert isinstance(tool_use_1, ToolUseContent)
    assert tool_use_1.name == "read_file"
    assert tool_use_1.input == {
        "Path": "/workspace/project/README.md",
        "StartLine": 1,
        "EndLine": 50,
    }
    assert entries[2].message.usage is None
    assert entries[2].requestId is None

    assert isinstance(entries[3], AssistantTranscriptEntry)
    tool_use_2 = entries[3].message.content[0]
    assert isinstance(tool_use_2, ToolUseContent)
    assert tool_use_2.name == "run_command"
    assert tool_use_2.input["CommandLine"] == "git status"
    assert tool_use_2.input["Truncated"] == '"unterminated <truncated 10 bytes>'
    assert entries[3].requestId == "agy-abcd-1234-1"
    assert entries[3].message.usage is not None
    assert entries[3].message.usage.input_tokens == 1200
    assert entries[3].message.usage.cache_read_input_tokens == 800
    assert entries[3].message.usage.output_tokens == 150

    assert isinstance(entries[4], UserTranscriptEntry)
    tool_res_1 = entries[4].message.content[0]
    assert isinstance(tool_res_1, ToolResultContent)
    assert tool_res_1.tool_use_id == tool_use_1.id
    assert tool_res_1.content == "README_BODY_CONTENT"
    assert tool_res_1.is_error is None

    assert isinstance(entries[5], UserTranscriptEntry)
    tool_res_2 = entries[5].message.content[0]
    assert isinstance(tool_res_2, ToolResultContent)
    assert tool_res_2.tool_use_id == tool_use_2.id
    assert tool_res_2.content == "fatal: not a git repository"
    assert tool_res_2.is_error is True

    assert isinstance(entries[6], AssistantTranscriptEntry)
    assert isinstance(entries[6].message.content[0], TextContent)
    assert entries[6].requestId == "agy-abcd-1234-6"
    assert entries[6].message.usage is not None
    assert entries[6].message.usage.input_tokens == 300
    assert entries[6].message.usage.cache_read_input_tokens == 1500
    assert entries[6].message.usage.output_tokens == 80

    # Linear parentUuid chaining must remain unbroken across all emitted entries
    assert [getattr(e, "parentUuid") for e in entries] == [
        None,
        *[getattr(e, "uuid") for e in entries[:-1]],
    ]


def test_agy_rendered_html_and_markdown_token_totals_and_cache_only_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [
        {
            "type": "USER_INPUT",
            "created_at": "2026-12-05T10:00:00Z",
            "content": "<USER_REQUEST>Summarize usage</USER_REQUEST>",
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:01Z",
            "model": "gemini-4-neon-xhigh",
            "thinking": "Running check.",
            "input_tokens": 1200,
            "cache_read_tokens": 800,
            "output_tokens": 150,
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": '"echo ok"'}}
            ],
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-05T10:00:02Z",
            "content": "ok",
        },
        # Cache-only usage record (missing input_tokens & output_tokens) must
        # normalize missing counts to 0 rather than crashing += in renderer.py.
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:03Z",
            "model": "gemini-4-neon-xhigh",
            "cache_read_tokens": 400,
            "content": "Intermediate cached note.",
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:04Z",
            "model": "gemini-4-neon-xhigh",
            "input_tokens": 300,
            "cache_read_tokens": 1500,
            "output_tokens": 80,
            "content": "Final summary response.",
        },
    ]

    provider = _make_agy_provider(tmp_path, monkeypatch, records)
    entries = list(provider.load_session("abcd-1234"))

    # Single-session minimal HTML renders session header totals (1500 + 2700 = 4.2k in, 230 out)
    # and per-message token usage spans (including normalized 0s for cache-only turn).
    single_html = generate_session_html(
        entries, "abcd-1234", theme="minimal", output_dir=tmp_path
    )
    assert "4.2k in · 230 out" in single_html
    assert "Input: 0 | Output: 0 | Cache Read: 400" in single_html
    assert "Input: 300 | Output: 80 | Cache Read: 1500" in single_html

    # Multi-session HTML renders the full per-session TOC token_summary line.
    second_provider = _make_agy_provider(
        tmp_path / "second",
        monkeypatch,
        [
            {
                "type": "USER_INPUT",
                "created_at": "2026-12-05T11:00:00Z",
                "content": "<USER_REQUEST>Second session</USER_REQUEST>",
            },
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-05T11:00:01Z",
                "content": "Ack.",
                "input_tokens": 10,
                "output_tokens": 5,
            },
        ],
        session_id="ef01-5678",
    )
    combined_html = generate_html(
        [*entries, *list(second_provider.load_session("ef01-5678"))],
        output_dir=tmp_path,
    )
    assert "Token usage – Input: 1500 | Output: 230 | Cache Read: 2700" in combined_html
    assert "Token usage – Input: 10 | Output: 5" in combined_html

    md = MarkdownRenderer(no_timestamps=True).generate_session(entries, "abcd-1234")
    assert "Summarize usage" in md
    assert "Intermediate cached note." in md
    assert "Final summary response." in md


def test_agy_empty_planner_response_preserves_usage_without_double_counting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [
        {
            "type": "USER_INPUT",
            "created_at": "2026-12-05T10:00:00Z",
            "content": "<USER_REQUEST>Run check</USER_REQUEST>",
        },
        # Empty PLANNER_RESPONSE with usage only (no text, thinking, or tool calls)
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:01Z",
            "model": "gemini-4-neon-xhigh",
            "content": "",
            "input_tokens": 250,
            "cache_read_tokens": 900,
            "output_tokens": 15,
        },
        # Empty PLANNER_RESPONSE without usage should still emit nothing
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:02Z",
            "model": "gemini-4-neon-xhigh",
            "content": "",
        },
        # Multi-part PLANNER_RESPONSE with whitespace-only content must attach
        # usage to the single surviving entry rather than a trailing blank entry
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:03Z",
            "model": "gemini-4-neon-xhigh",
            "thinking": "Thinking before answer.",
            "content": "   \n  ",
            "input_tokens": 100,
            "cache_read_tokens": 1100,
            "output_tokens": 40,
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:04Z",
            "model": "gemini-4-neon-xhigh",
            "thinking": "Final thought.",
            "content": "Completed.",
            "input_tokens": 50,
            "cache_read_tokens": 1200,
            "output_tokens": 25,
        },
    ]

    provider = _make_agy_provider(tmp_path, monkeypatch, records)
    entries = list(provider.load_session("abcd-1234"))

    # 0: user, 1: empty usage-bearing assistant, 2: thinking-only turn,
    # 3: final thinking (no usage), 4: final text (carries usage)
    assert len(entries) == 5

    empty_turn = entries[1]
    assert isinstance(empty_turn, AssistantTranscriptEntry)
    assert empty_turn.message.content == []
    assert empty_turn.requestId == "agy-abcd-1234-1"
    assert empty_turn.message.usage is not None
    assert empty_turn.message.usage.input_tokens == 250
    assert empty_turn.message.usage.output_tokens == 15
    assert empty_turn.message.usage.cache_read_input_tokens == 900

    thinking_only_turn = entries[2]
    assert isinstance(thinking_only_turn, AssistantTranscriptEntry)
    assert isinstance(thinking_only_turn.message.content[0], ThinkingContent)
    assert thinking_only_turn.requestId == "agy-abcd-1234-2"
    assert thinking_only_turn.message.usage is not None

    assert isinstance(entries[3], AssistantTranscriptEntry)
    assert entries[3].message.usage is None
    assert entries[3].requestId is None
    assert isinstance(entries[4], AssistantTranscriptEntry)
    assert entries[4].requestId == "agy-abcd-1234-3"
    assert entries[4].message.usage is not None

    aggregates = compute_project_aggregates(entries)
    assert aggregates["total_input_tokens"] == 400
    assert aggregates["total_output_tokens"] == 80
    assert aggregates["total_cache_read_tokens"] == 3200


def test_agy_legacy_tool_record_pairs_with_pending_planner_call_without_shifting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:00Z",
            "model": "gemini-4-neon-xhigh",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": '"git status"'}},
                {"name": "read_file", "args": {"Path": '"/workspace/README.md"'}},
                {"name": "write_file", "args": {"Path": '"/workspace/out.txt"'}},
            ],
        },
        # Legacy RUN_COMMAND answers the pending run_command tool call directly
        {
            "type": "RUN_COMMAND",
            "status": "ERROR",
            "created_at": "2026-12-05T10:00:01Z",
            "command": "git status",
            "content": "fatal: not a git repository",
        },
        # Subsequent GENERIC must pair with read_file (call #1), not shift onto run_command
        {
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-05T10:00:02Z",
            "content": "# Demo Readme",
        },
        # Legacy CODE_ACTION answers the pending write_file tool call
        {
            "type": "CODE_ACTION",
            "status": "DONE",
            "created_at": "2026-12-05T10:00:03Z",
            "action": "write",
            "file_path": "/workspace/out.txt",
            "content": "wrote 12 bytes",
        },
    ]

    provider = _make_agy_provider(tmp_path, monkeypatch, records)
    entries = list(provider.load_session("abcd-1234"))

    assert len(entries) == 6
    tool_uses: list[ToolUseContent] = []
    for idx in range(3):
        entry = entries[idx]
        assert isinstance(entry, AssistantTranscriptEntry)
        item = entry.message.content[0]
        assert isinstance(item, ToolUseContent)
        tool_uses.append(item)

    expected_results = [
        (tool_uses[0].id, "fatal: not a git repository", True),
        (tool_uses[1].id, "# Demo Readme", None),
        (tool_uses[2].id, "wrote 12 bytes", None),
    ]
    for offset, (expected_id, expected_text, expected_err) in enumerate(
        expected_results
    ):
        res_entry = entries[3 + offset]
        assert isinstance(res_entry, UserTranscriptEntry)
        res_item = res_entry.message.content[0]
        assert isinstance(res_item, ToolResultContent)
        assert res_item.tool_use_id == expected_id
        assert res_item.content == expected_text
        assert res_item.is_error is expected_err


def test_agy_system_checkpoint_error_and_markdown_depth_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [
        {
            "type": "USER_INPUT",
            "created_at": "2026-12-05T10:00:00Z",
            "content": "<USER_REQUEST>Explain the fix</USER_REQUEST>",
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:01Z",
            "model": "gemini-4-neon-xhigh",
            "thinking": "INTERNAL_THINKING_MARKER",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {"CommandLine": '"echo TOOL_CMD_MARKER"'},
                }
            ],
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-05T10:00:02Z",
            "content": "TOOL_STDOUT_MARKER",
        },
        {
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-05T10:00:03Z",
            "content": "SYSTEM_NOTICE_MARKER",
        },
        {
            "type": "ERROR_MESSAGE",
            "created_at": "2026-12-05T10:00:04Z",
            "error": "API_ERROR_MARKER",
        },
        {
            "type": "CHECKPOINT",
            "created_at": "2026-12-05T10:00:05Z",
            "content": "CHECKPOINT_SUMMARY_MARKER",
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:06Z",
            "model": "gemini-4-neon-xhigh",
            "content": "FINAL_ANSWER_MARKER",
        },
    ]

    provider = _make_agy_provider(tmp_path, monkeypatch, records)
    entries = list(provider.load_session("abcd-1234"))

    system_entries = [e for e in entries if isinstance(e, SystemTranscriptEntry)]
    assert len(system_entries) == 3
    assert [(e.level, e.content) for e in system_entries] == [
        ("info", "SYSTEM_NOTICE_MARKER"),
        ("error", "API_ERROR_MARKER"),
        ("info", "[checkpoint]\nCHECKPOINT_SUMMARY_MARKER"),
    ]

    def _render(depth: RenderingDepth) -> str:
        renderer = MarkdownRenderer(no_timestamps=True)
        renderer.depth = depth
        return renderer.generate(entries, "Agy Depth Test")

    md_assistant = _render(RenderingDepth.ASSISTANT)
    assert "Explain the fix" in md_assistant
    assert "FINAL_ANSWER_MARKER" in md_assistant
    assert "TOOL_CMD_MARKER" not in md_assistant
    assert "TOOL_STDOUT_MARKER" not in md_assistant
    assert "INTERNAL_THINKING_MARKER" not in md_assistant
    assert "SYSTEM_NOTICE_MARKER" not in md_assistant
    assert "API_ERROR_MARKER" not in md_assistant
    assert "CHECKPOINT_SUMMARY_MARKER" not in md_assistant

    md_tool = _render(RenderingDepth.TOOL)
    assert "TOOL_CMD_MARKER" in md_tool
    assert "TOOL_STDOUT_MARKER" in md_tool
    assert "INTERNAL_THINKING_MARKER" in md_tool
    assert "SYSTEM_NOTICE_MARKER" not in md_tool
    assert "API_ERROR_MARKER" not in md_tool
    assert "CHECKPOINT_SUMMARY_MARKER" not in md_tool

    md_hook = _render(RenderingDepth.HOOK)
    assert "SYSTEM_NOTICE_MARKER" in md_hook
    assert "API_ERROR_MARKER" in md_hook
    assert "CHECKPOINT_SUMMARY_MARKER" in md_hook


def test_agy_dict_error_json_formatting_and_missing_transcript_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [
        {
            "type": "ERROR_MESSAGE",
            "created_at": "2026-12-05T10:00:00Z",
            "error": {"code": 429, "message": "Resource exhausted"},
        },
        {
            "type": "ERROR_MESSAGE",
            "created_at": "2026-12-05T10:00:01Z",
            "error": {},
            "content": {"status": 503, "detail": "Backend unavailable"},
        },
    ]

    provider = _make_agy_provider(tmp_path, monkeypatch, records)
    entries = list(provider.load_session("abcd-1234"))

    assert len(entries) == 2
    assert isinstance(entries[0], SystemTranscriptEntry)
    assert entries[0].level == "error"
    assert entries[0].content == '{"code": 429, "message": "Resource exhausted"}'
    assert isinstance(entries[1], SystemTranscriptEntry)
    assert entries[1].content == '{"status": 503, "detail": "Backend unavailable"}'

    with pytest.raises(
        FileNotFoundError,
        match=r"tried transcript_full\.jsonl and transcript\.jsonl",
    ):
        list(provider.load_session("dead-beef"))


def test_agy_orphaned_generic_and_legacy_tool_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [
        {
            "type": "GENERIC",
            "created_at": "2026-12-05T10:00:00Z",
            "content": "Orphaned generic note",
        },
        {
            "type": "RUN_COMMAND",
            "created_at": "2026-12-05T10:00:01Z",
            "command": "ls -la",
            "content": "file.txt",
        },
        {
            "type": "VIEW_FILE",
            "created_at": "2026-12-05T10:00:02Z",
            "file_path": "/tmp/a.py",
            "content": "print(1)",
        },
        {
            "type": "CODE_ACTION",
            "created_at": "2026-12-05T10:00:03Z",
            "action": "edit",
            "file_path": "/tmp/a.py",
            "content": "ok",
        },
    ]

    provider = _make_agy_provider(tmp_path, monkeypatch, records)
    entries = list(provider.load_session("abcd-1234"))

    # 1 fallback assistant entry + 3 legacy (tool_use, tool_result) pairs = 7 entries
    assert len(entries) == 7
    assert isinstance(entries[0], AssistantTranscriptEntry)
    assert isinstance(entries[0].message.content[0], TextContent)
    assert entries[0].message.content[0].text == "Orphaned generic note"

    for use_idx, expected_name in (
        (1, "run_command"),
        (3, "view_file"),
        (5, "code_action"),
    ):
        use_entry = entries[use_idx]
        res_entry = entries[use_idx + 1]
        assert isinstance(use_entry, AssistantTranscriptEntry)
        assert isinstance(res_entry, UserTranscriptEntry)
        use_item = use_entry.message.content[0]
        res_item = res_entry.message.content[0]
        assert isinstance(use_item, ToolUseContent)
        assert isinstance(res_item, ToolResultContent)
        assert use_item.name == expected_name
        assert res_item.tool_use_id == use_item.id


def test_agy_prefers_transcript_full_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compact_records = [
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:00Z",
            "content": "Truncated <truncated 500 bytes>",
        }
    ]
    full_records = [
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:00Z",
            "content": "Full untruncated assistant answer",
        }
    ]
    provider = _make_agy_provider(tmp_path, monkeypatch, compact_records)
    logs = tmp_path / "agy" / "brain" / "abcd-1234" / ".system_generated" / "logs"
    (logs / "transcript_full.jsonl").write_text(
        "\n".join(json.dumps(r) for r in full_records) + "\n",
        encoding="utf-8",
    )

    entries = list(provider.load_session("abcd-1234"))
    assert len(entries) == 1
    assert isinstance(entries[0], AssistantTranscriptEntry)
    assert isinstance(entries[0].message.content[0], TextContent)
    assert entries[0].message.content[0].text == "Full untruncated assistant answer"


def test_agy_edge_cases_null_content_nan_args_and_stale_tool_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [
        # Explicit null content should be skipped rather than becoming literal "None"
        {"type": "USER_INPUT", "created_at": "2026-12-05T10:00:00Z", "content": None},
        {
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-05T10:00:01Z",
            "content": None,
        },
        {"type": "LIST_DIRECTORY", "created_at": "2026-12-05T10:00:02Z", "content": ""},
        # Non-standard JSON constants (NaN/Infinity) must remain strings
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:03Z",
            "tool_calls": [
                {"name": "calc", "args": {"a": "NaN", "b": "Infinity", "c": "42"}}
            ],
        },
        # A text-only PLANNER_RESPONSE supersedes any unclosed pending tool call
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:04Z",
            "content": "Recovered without tool result",
        },
        # Subsequent GENERIC must NOT pair with the stale tool call from the earlier turn
        {
            "type": "GENERIC",
            "created_at": "2026-12-05T10:00:05Z",
            "content": "Late orphan note",
        },
    ]
    provider = _make_agy_provider(tmp_path, monkeypatch, records)
    entries = list(provider.load_session("abcd-1234"))

    assert len(entries) == 3
    assert isinstance(entries[0], AssistantTranscriptEntry)
    tool_use = entries[0].message.content[0]
    assert isinstance(tool_use, ToolUseContent)
    assert tool_use.input == {"a": "NaN", "b": "Infinity", "c": 42}

    assert isinstance(entries[1], AssistantTranscriptEntry)
    assert isinstance(entries[1].message.content[0], TextContent)
    assert entries[1].message.content[0].text == "Recovered without tool result"

    assert isinstance(entries[2], AssistantTranscriptEntry)
    assert isinstance(entries[2].message.content[0], TextContent)
    assert entries[2].message.content[0].text == "Late orphan note"


@pytest.mark.parametrize(("format_name", "suffix"), [("html", "html"), ("md", "md")])
def test_real_shape_agy_fixture_cli_export_and_disjoint_token_totals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    format_name: str,
    suffix: str,
) -> None:
    def _fixture_data_dir(_self: AgyProvider) -> Path:
        return AGY_FIXTURES

    monkeypatch.setattr(AgyProvider, "get_data_dir", _fixture_data_dir)
    output = tmp_path / f"agy.{suffix}"

    result = CliRunner().invoke(
        main,
        [
            "--provider",
            "agy",
            "--session-id",
            AGY_FIXTURE_SESSION_ID,
            "--theme",
            "minimal",
            "--format",
            format_name,
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    rendered = output.read_text(encoding="utf-8")

    assert "Inspect the health endpoint and run unit tests." in rendered
    assert "/workspace/demo-service/src/health.py" in rendered
    assert "2 passed in 0.14s" in rendered
    # Default CLI depth (--depth tool) hides SYSTEM_MESSAGE / ERROR_MESSAGE noise
    assert "Workspace initialized for /workspace/demo-service" not in rendered
    assert "Transient upstream HTTP 503; retrying turn" not in rendered

    if format_name == "html":
        # Turn 1 (15236 in, 0 cache, 412 out) + Turn 2 (6590 in, 15237 cache, 128 out):
        # Antigravity input_tokens is already uncached-only (6590 < 15237), so
        # total context in = 15236 + 6590 + 15237 = 37063 ("37.1k in · 540 out").
        assert "37.1k in · 540 out" in rendered
        assert "Input: 6590 | Output: 128 | Cache Read: 15237" in rendered
        assert "Cache read 15,237 + new 6,590 (uncached 6,590) · output 128" in rendered

    hook_output = tmp_path / f"agy.hook.{suffix}"
    hook_result = CliRunner().invoke(
        main,
        [
            "--provider",
            "agy",
            "--session-id",
            AGY_FIXTURE_SESSION_ID,
            "--depth",
            "hook",
            "--format",
            format_name,
            "--output",
            str(hook_output),
        ],
    )
    assert hook_result.exit_code == 0, hook_result.output
    hook_rendered = hook_output.read_text(encoding="utf-8")
    assert "Workspace initialized for /workspace/demo-service" in hook_rendered
    assert "Transient upstream HTTP 503; retrying turn" in hook_rendered
