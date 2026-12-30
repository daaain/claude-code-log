"""Regression tests for transcript entries without a top-level `version` field (#431)."""

from claude_code_log.models import (
    AssistantTranscriptEntry,
    SystemTranscriptEntry,
    UserTranscriptEntry,
)


def test_transcript_entries_allow_missing_version():
    base = {
        "parentUuid": None,
        "isSidechain": False,
        "userType": "external",
        "cwd": "/tmp/project",
        "sessionId": "session-123",
        "uuid": "uuid-1",
        "timestamp": "2026-12-30T00:00:00Z",
    }

    user_entry = UserTranscriptEntry.model_validate(
        {
            **base,
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "hello from remote control"}],
            },
        }
    )
    assert user_entry.version == ""

    assistant_entry = AssistantTranscriptEntry.model_validate(
        {
            **base,
            "uuid": "uuid-2",
            "type": "assistant",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-5",
                "content": [{"type": "text", "text": "hi"}],
            },
        }
    )
    assert assistant_entry.version == ""

    system_entry = SystemTranscriptEntry.model_validate(
        {
            **base,
            "uuid": "uuid-3",
            "type": "system",
            "subtype": "stop_hook_summary",
        }
    )
    assert system_entry.version == ""
