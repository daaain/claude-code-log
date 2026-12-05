"""Tests for structured Antigravity CLI (agy) provider parsing and depth filtering."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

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
                        "Path": '"/home/ubuntu/code/README.md"',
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
    # 3: tool_use (run_command, carries usage for first PLANNER_RESPONSE)
    # 4: tool_result (for read_file)
    # 5: tool_result (for run_command, is_error=True)
    # 6: assistant text (carries usage for second PLANNER_RESPONSE)
    assert len(entries) == 7
    assert isinstance(entries[0], UserTranscriptEntry)
    assert isinstance(entries[1], AssistantTranscriptEntry)
    assert isinstance(entries[1].message.content[0], ThinkingContent)
    assert entries[1].message.model == "gemini-4-neon-xhigh"
    assert entries[1].message.usage is None

    assert isinstance(entries[2], AssistantTranscriptEntry)
    tool_use_1 = entries[2].message.content[0]
    assert isinstance(tool_use_1, ToolUseContent)
    assert tool_use_1.name == "read_file"
    assert tool_use_1.input == {
        "Path": "/home/ubuntu/code/README.md",
        "StartLine": 1,
        "EndLine": 50,
    }
    assert entries[2].message.usage is None

    assert isinstance(entries[3], AssistantTranscriptEntry)
    tool_use_2 = entries[3].message.content[0]
    assert isinstance(tool_use_2, ToolUseContent)
    assert tool_use_2.name == "run_command"
    assert tool_use_2.input["CommandLine"] == "git status"
    assert tool_use_2.input["Truncated"] == '"unterminated <truncated 10 bytes>'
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
    assert entries[6].message.usage is not None
    assert entries[6].message.usage.input_tokens == 300
    assert entries[6].message.usage.cache_read_input_tokens == 1500
    assert entries[6].message.usage.output_tokens == 80

    # Linear parentUuid chaining must remain unbroken across all emitted entries
    assert [getattr(e, "parentUuid") for e in entries] == [
        None,
        *[getattr(e, "uuid") for e in entries[:-1]],
    ]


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
