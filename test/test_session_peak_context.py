"""A session's peak context: the largest context one main-thread turn sent.

The summed session totals cannot give it back — each turn's cache read
counts the same context again — so the cache (``compute_session_data``)
and the renderer's session navigation (``_collect_session_info``) each
track it beside the totals. These pin that the two agree, that a
sub-agent's own context is not counted, and that a paired Thinking +
Assistant turn hands its figures to the pair's last half.
"""

from typing import Any

from pydantic import TypeAdapter

from claude_code_log.converter import compute_session_data
from claude_code_log.models import TranscriptEntry
from claude_code_log.renderer import _collect_session_info, generate_template_messages

_ENTRY = TypeAdapter(TranscriptEntry)
_SID = "sess-peak-1"


def _base(uuid: str, parent: str | None, ts: str, kind: str) -> dict[str, Any]:
    return {
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": _SID,
        "timestamp": f"2026-11-01T10:00:{ts}Z",
        "isSidechain": False,
        "userType": "external",
        "cwd": "/tmp/p",
        "version": "2.0.0",
    }


def _user(uuid: str, parent: str | None, ts: str, text: str) -> dict[str, Any]:
    entry = _base(uuid, parent, ts, "user")
    entry["message"] = {"role": "user", "content": [{"type": "text", "text": text}]}
    return entry


def _assistant(
    uuid: str,
    parent: str,
    ts: str,
    request_id: str,
    content: list[dict[str, Any]],
    usage: dict[str, int],
    sidechain: bool = False,
) -> dict[str, Any]:
    entry = _base(uuid, parent, ts, "assistant")
    entry["isSidechain"] = sidechain
    entry["requestId"] = request_id
    entry["message"] = {
        "id": f"msg-{request_id}",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4",
        "content": content,
        "stop_reason": "end_turn",
        "usage": usage,
    }
    return entry


def _text(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": text}]


def _usage(new: int, created: int, read: int, out: int) -> dict[str, int]:
    return {
        "input_tokens": new,
        "cache_creation_input_tokens": created,
        "cache_read_input_tokens": read,
        "output_tokens": out,
    }


def _entries() -> list[TranscriptEntry]:
    raw = [
        _user("u1", None, "00", "start"),
        _assistant("a1", "u1", "01", "r1", _text("one"), _usage(5, 1_000, 50_000, 10)),
        # A sub-agent's turn: its own, larger context, not the session's.
        _assistant(
            "s1",
            "a1",
            "02",
            "r-side",
            _text("side"),
            _usage(3, 0, 200_000, 7),
            sidechain=True,
        ),
        _assistant("a2", "a1", "03", "r2", _text("two"), _usage(3, 500, 60_000, 20)),
        # The same request again (a streamed chunk): counted once.
        _assistant("a2b", "a2", "04", "r2", _text("two"), _usage(3, 500, 60_000, 20)),
        _assistant("a3", "a2b", "05", "r3", _text("three"), _usage(2, 100, 40_000, 5)),
    ]
    return [_ENTRY.validate_python(entry) for entry in raw]


def test_cache_and_renderer_agree_on_the_main_thread_peak() -> None:
    entries = _entries()
    cached = compute_session_data(entries)[_SID]
    nav, _, _ = _collect_session_info(entries, {})
    # r2: 3 + 500 + 60,000. Not r-side's 200,003, and not a sum.
    assert cached.peak_context_tokens == 60_503
    assert nav[_SID]["peak_context_tokens"] == 60_503
    # The totals still count every request once, sub-agent included.
    assert cached.total_cache_read_tokens == 50_000 + 200_000 + 60_000 + 40_000
    assert nav[_SID]["total_cache_read_tokens"] == cached.total_cache_read_tokens


def test_a_session_without_usage_has_no_peak() -> None:
    entries = [_ENTRY.validate_python(_user("u1", None, "00", "hi"))]
    assert compute_session_data(entries)[_SID].peak_context_tokens is None
    nav, _, _ = _collect_session_info(entries, {})
    assert nav[_SID]["peak_context_tokens"] is None


def test_a_thinking_pair_hands_its_figures_to_its_last_half() -> None:
    raw = [
        _user("u1", None, "00", "start"),
        _assistant(
            "t1",
            "u1",
            "01",
            "r1",
            [{"type": "thinking", "thinking": "hm", "signature": "x"}],
            _usage(2, 20_012, 97_521, 364),
        ),
        _assistant(
            "x1", "t1", "02", "r1", _text("Ok."), _usage(2, 20_012, 97_521, 364)
        ),
    ]
    root = generate_template_messages([_ENTRY.validate_python(e) for e in raw])
    messages: list[Any] = []

    def walk(nodes: list[Any]) -> None:
        for node in nodes:
            messages.append(node)
            walk(node.children)

    walk(root[0] if isinstance(root, tuple) else root)
    thinking = next(m for m in messages if m.type == "thinking")
    reply = next(m for m in messages if m.type == "assistant")
    assert thinking.is_first_in_pair and reply.is_last_in_pair
    assert thinking.token_usage
    assert reply.pair_token_usage == thinking.token_usage


def test_a_paginated_page_takes_its_largest_peak_and_labels_cache_creation() -> None:
    from claude_code_log.cache import SessionCacheData
    from claude_code_log.converter import _plan_page

    def session(sid: str, peak: int | None) -> SessionCacheData:
        return SessionCacheData(
            session_id=sid,
            first_timestamp="2026-11-01T10:00:00Z",
            last_timestamp="2026-11-01T11:00:00Z",
            message_count=3,
            first_user_message="hi",
            total_input_tokens=10,
            total_output_tokens=5,
            total_cache_creation_tokens=1_000,
            total_cache_read_tokens=50_000,
            peak_context_tokens=peak,
        )

    data = {
        "a": session("a", 30_000),
        "b": session("b", None),
        "c": session("c", 45_000),
    }
    _, _, stats, _ = _plan_page(1, 1, ["a", "b", "c"], data, 100, "", "T", 9)
    assert stats["peak_context_tokens"] == 45_000
    assert stats["total_input_tokens"] == 30
    assert stats["total_cache_creation_tokens"] == 3_000
    # The label every other token summary uses, so a reader of the summary
    # finds cache creation under one name.
    assert "Cache Creation: 3,000" in stats["token_summary"]
    assert "Cache Create:" not in stats["token_summary"]
