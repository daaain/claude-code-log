"""Remote Control sessions mix versioned and unversioned entries (#431)."""

from pathlib import Path

from claude_code_log.converter import load_transcript


def test_remote_control_session_keeps_all_entries():
    path = Path(__file__).parent / "test_data" / "remote_control.jsonl"
    entries = load_transcript(path)

    assert [entry.type for entry in entries] == [
        "user",
        "user",
        "assistant",
        "system",
        "assistant",
    ]

    assert [entry.version for entry in entries if entry.type != "system"] == [
        "2.1.328",
        "",
        "",
        "2.1.328",
    ]
