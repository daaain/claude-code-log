"""A session's last activity is its newest turn, not its newest entry.

Claude Code also writes entries that report on a session rather than
continue it: turn durations, hook summaries, an away summary a few
minutes after the last turn, a PR link, and notices such as "Plugins:
copy-buttons@shuhari installed and active.", which every running
Claude Code process appends to its current session at the same moment.
Each carries a fresh ``timestamp``. Counting them made an untouched
session jump to the top of recents, and its project to the top of the
index, whenever a plugin was installed.

So only user, assistant and queue-operation entries (the ones the
renderer's session navigation already counts) set a session's
``last_timestamp`` and a project's ``latest_timestamp``, less a
compaction's summary: Claude Code compacts idle sessions too, and the
summary is not cached until the next reply writes it, so counting it
restarted the recents page's prompt-cache countdown on an inert
session. A session with no conversation at all falls back to its newest
entry. The entries themselves still render.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from pydantic import TypeAdapter

from claude_code_log.converter import (
    compute_project_aggregates,
    compute_session_data,
    process_projects_hierarchy,
)
from claude_code_log.factories import COMPACTED_SUMMARY_PREFIX
from claude_code_log.models import RenderingDepth, TranscriptEntry
from claude_code_log.renderer import _collect_session_info, _filter_messages

_ENTRY = TypeAdapter(TranscriptEntry)
_SID = "sess-old"
DAY_1 = "2026-12-08T00:50:00.123Z"
DAY_1_REPLY = "2026-12-08T00:51:00.456Z"
DAY_3 = "2026-12-13T16:25:25.913Z"


def _base(uuid: str, parent: Optional[str], ts: str, kind: str) -> Dict[str, Any]:
    return {
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": _SID,
        "timestamp": ts,
        "isSidechain": False,
        "userType": "external",
        "cwd": "/tmp/p",
        "version": "2.1.346",
    }


def _user(uuid: str, parent: Optional[str], ts: str, text: str) -> Dict[str, Any]:
    entry = _base(uuid, parent, ts, "user")
    entry["message"] = {"role": "user", "content": [{"type": "text", "text": text}]}
    return entry


def _assistant(uuid: str, parent: str, ts: str) -> Dict[str, Any]:
    entry = _base(uuid, parent, ts, "assistant")
    entry["requestId"] = f"req-{uuid}"
    entry["message"] = {
        "id": f"msg-{uuid}",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4",
        "content": [{"type": "text", "text": "Done."}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    return entry


def _system(
    uuid: str, parent: str, ts: str, subtype: str, content: str
) -> Dict[str, Any]:
    entry = _base(uuid, parent, ts, "system")
    entry.update(subtype=subtype, level="notice", isMeta=False, content=content)
    return entry


def _plugin_notice(parent: str = "a1") -> Dict[str, Any]:
    """The line `claude plugin install` appended to every running session."""
    return _system(
        "n1",
        parent,
        DAY_3,
        "informational",
        "Plugins: copy-buttons@shuhari installed and active.",
    )


def _conversation() -> List[Dict[str, Any]]:
    return [
        _user("u1", None, DAY_1, "Fix the build"),
        _assistant("a1", "u1", DAY_1_REPLY),
    ]


def _parse(raw: List[Dict[str, Any]]) -> List[TranscriptEntry]:
    return [_ENTRY.validate_python(entry) for entry in raw]


REPORT_ONLY_ENTRIES = {
    "plugin notice": _plugin_notice(),
    "away summary": _system(
        "n1", "a1", DAY_3, "away_summary", "You were fixing the build."
    ),
    "turn duration": _system("n1", "a1", DAY_3, "turn_duration", ""),
    "pr link": {
        "type": "pr-link",
        "uuid": "n1",
        "parentUuid": "a1",
        "sessionId": _SID,
        "timestamp": DAY_3,
        "prNumber": 1,
        "prUrl": "https://example.invalid/pr/1",
    },
}


@pytest.mark.parametrize("late", REPORT_ONLY_ENTRIES.values(), ids=REPORT_ONLY_ENTRIES)
def test_an_entry_that_reports_on_a_session_does_not_move_its_last_activity(
    late: Dict[str, Any],
) -> None:
    messages = _parse([*_conversation(), late])

    session = compute_session_data(messages)[_SID]
    assert session.first_timestamp == DAY_1
    assert session.last_timestamp == DAY_1_REPLY

    aggregates = compute_project_aggregates(messages)
    assert aggregates["earliest_timestamp"] == DAY_1
    assert aggregates["latest_timestamp"] == DAY_1_REPLY

    # The renderer's session navigation already counted only the
    # conversation; the cache now agrees with it.
    sessions, _order, _shown = _collect_session_info(_filter_messages(messages), {})
    assert sessions[_SID]["last_timestamp"] == DAY_1_REPLY


def test_a_compaction_summary_is_not_activity() -> None:
    """Claude Code compacting a session after its last turn writes a
    ``compact_boundary`` and the summary as a user entry; neither moves
    the session's last activity, though the summary is a user entry."""
    boundary = _system("c1", "a1", DAY_3, "compact_boundary", "Conversation compacted")
    summary = _user("c2", "c1", DAY_3, f"{COMPACTED_SUMMARY_PREFIX}. Summary: ...")
    summary["isCompactSummary"] = True
    messages = _parse([*_conversation(), boundary, summary])
    assert compute_session_data(messages)[_SID].last_timestamp == DAY_1_REPLY
    assert compute_project_aggregates(messages)["latest_timestamp"] == DAY_1_REPLY

    # The next reply, on day 3, is activity again.
    reply = _assistant("c3", "c2", "2026-12-13T16:30:00.000Z")
    messages = _parse([*_conversation(), boundary, summary, reply])
    assert compute_session_data(messages)[_SID].last_timestamp == reply["timestamp"]


def test_a_message_queued_while_a_turn_ran_is_activity() -> None:
    queued = {
        "type": "queue-operation",
        "operation": "enqueue",
        "sessionId": _SID,
        "timestamp": DAY_3,
        "content": "and the tests too",
    }
    messages = _parse([*_conversation(), queued])
    assert compute_session_data(messages)[_SID].last_timestamp == DAY_3
    assert compute_project_aggregates(messages)["latest_timestamp"] == DAY_3


def test_a_session_without_conversation_falls_back_to_its_newest_entry() -> None:
    later = "2026-12-08T00:52:00.000Z"
    messages = _parse(
        [
            _system(
                "s1", "", DAY_1, "local_command", "<command-name>/config</command-name>"
            ),
            _system(
                "s2",
                "s1",
                later,
                "local_command",
                "<command-name>/model</command-name>",
            ),
        ]
    )
    assert compute_session_data(messages)[_SID].last_timestamp == later
    assert compute_project_aggregates(messages)["latest_timestamp"] == later


# ---- through a real pass: the cache rows recents and the index read ----


def _write(path: Path, entries: List[Dict[str, Any]]) -> None:
    with path.open("a", encoding="utf-8") as f:
        for entry in entries:
            f.write(json.dumps(entry) + "\n")
    st = path.stat()
    os.utime(path, (st.st_atime, st.st_mtime + 10))


def _pass(projects_dir: Path) -> None:
    # System notices show only at the hook depth (``SystemMessage``'s
    # ``depth_visibility``); the depth changes no cache row.
    process_projects_hierarchy(
        projects_dir, write_combined=False, jobs=1, depth=RenderingDepth.HOOK
    )


def _rows(db_path: Path) -> Tuple[Dict[Tuple[str, str], str], Dict[str, str]]:
    """``(sessions' last_timestamp, projects' latest_timestamp)``."""
    with sqlite3.connect(db_path) as conn:
        sessions = {
            (Path(project).name, session): last
            for project, session, last in conn.execute(
                "SELECT p.project_path, s.session_id, s.last_timestamp"
                " FROM sessions s JOIN projects p ON p.id = s.project_id"
            )
        }
        projects = {
            Path(project).name: latest
            for project, latest in conn.execute(
                "SELECT project_path, latest_timestamp FROM projects"
            )
        }
    return sessions, projects


@pytest.mark.parametrize("incremental", ["1", "0"], ids=["incremental", "full"])
def test_a_plugin_notice_leaves_the_session_and_project_where_they_were(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, incremental: str
) -> None:
    """The report's case end to end: a session last used on day 1 gains
    only a plugin notice on day 3. Its cached session row (which orders
    recents) and its project row (the index's "last interaction") keep
    day 1, whether the refresh that sees the notice is incremental or
    full, and its session page still shows the notice."""
    from claude_code_log import converter

    monkeypatch.setenv("CLAUDE_CODE_LOG_INCREMENTAL_CACHE", incremental)
    projects_dir = tmp_path / "projects"
    project = projects_dir / "-old"
    project.mkdir(parents=True)
    db_path = projects_dir / "cache.db"
    monkeypatch.setenv("CLAUDE_CODE_LOG_CACHE_PATH", str(db_path))
    transcript = project / f"{_SID}.jsonl"
    _write(transcript, _conversation())
    # Earlier sessions the notice leaves alone, so that the changed file
    # is a small enough part of the project for the incremental refresh.
    for n in range(3):
        sid = f"sess-earlier-{n}"
        _write(
            project / f"{sid}.jsonl",
            [
                {
                    **_user(f"{sid}-u", None, f"2026-12-0{n + 1}T09:00:00Z", "hi"),
                    "sessionId": sid,
                },
                {
                    **_assistant(f"{sid}-a", f"{sid}-u", f"2026-12-0{n + 1}T09:01:00Z"),
                    "sessionId": sid,
                },
            ],
        )
    _pass(projects_dir)
    before = _rows(db_path)

    refreshed: List[bool] = []
    real_refresh = converter._incremental_cache_refresh

    def spy(*args: Any, **kwargs: Any) -> bool:
        refreshed.append(real_refresh(*args, **kwargs))
        return refreshed[-1]

    monkeypatch.setattr(converter, "_incremental_cache_refresh", spy)
    _write(transcript, [_plugin_notice()])
    _pass(projects_dir)

    assert refreshed == ([True] if incremental == "1" else [])
    assert _rows(db_path) == before
    sessions, projects = before
    assert sessions[("-old", _SID)].startswith("2026-12-08T00:51")
    assert projects["-old"].startswith("2026-12-08T00:51")
    page = (project / f"session-{_SID}.hook.html").read_text(encoding="utf-8")
    assert "copy-buttons@shuhari installed and active" in page


@pytest.mark.parametrize("incremental", ["1", "0"], ids=["incremental", "full"])
def test_a_project_without_conversation_follows_its_newest_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, incremental: str
) -> None:
    """A project whose sessions hold no conversation at all (only, say,
    slash commands) has its newest entry as its last activity, so a new
    entry moves it on. Then a conversation imported from before that
    becomes its last activity, though it is older. The incremental
    refresh cannot tell a fallback time from an activity time, so for
    such a project it declines to the full one."""
    from claude_code_log import converter

    monkeypatch.setenv("CLAUDE_CODE_LOG_INCREMENTAL_CACHE", incremental)
    projects_dir = tmp_path / "projects"
    project = projects_dir / "-commands-only"
    project.mkdir(parents=True)
    db_path = projects_dir / "cache.db"
    monkeypatch.setenv("CLAUDE_CODE_LOG_CACHE_PATH", str(db_path))
    for n in range(4):
        sid = f"sess-cmd-{n}"
        entry = _system(
            f"{sid}-s", "", f"2026-12-0{n + 1}T09:00:00Z", "local_command", "/config"
        )
        _write(
            project / f"{sid}.jsonl", [{**entry, "sessionId": sid, "parentUuid": None}]
        )
    _pass(projects_dir)
    assert _rows(db_path)[1]["-commands-only"].startswith("2026-12-04T09:00")

    refreshed: List[bool] = []
    real_refresh = converter._incremental_cache_refresh

    def spy(*args: Any, **kwargs: Any) -> bool:
        refreshed.append(real_refresh(*args, **kwargs))
        return refreshed[-1]

    monkeypatch.setattr(converter, "_incremental_cache_refresh", spy)
    later = _system("sess-cmd-0-t", "sess-cmd-0-s", DAY_3, "local_command", "/model")
    _write(project / "sess-cmd-0.jsonl", [{**later, "sessionId": "sess-cmd-0"}])
    _pass(projects_dir)
    assert _rows(db_path)[1]["-commands-only"].startswith("2026-12-13T16:25")

    # A conversation from 11 December, imported after.
    _write(
        project / f"{_SID}.jsonl",
        [
            _user("u1", None, "2026-12-11T10:00:00.000Z", "Fix the build"),
            _assistant("a1", "u1", "2026-12-11T10:01:00.000Z"),
        ],
    )
    _pass(projects_dir)
    assert _rows(db_path)[1]["-commands-only"].startswith("2026-12-11T10:01")
    assert refreshed == ([False, False] if incremental == "1" else [])


# ---- migration 020: rows cached under the old rule ----


def _as_before_020(db_path: Path) -> None:
    """The cache as the old rule left it: each session's and project's
    newest timestamp over every entry it counted, whatever its kind."""
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """UPDATE sessions SET last_timestamp = (
                   SELECT MAX(m.timestamp) FROM messages m
                   WHERE m.project_id = sessions.project_id
                     AND m.session_id = sessions.session_id
                     AND m.type NOT IN ('summary', 'ai-title', 'attachment'))"""
        )
        conn.execute(
            """UPDATE projects SET latest_timestamp = (
                   SELECT MAX(m.timestamp) FROM messages m
                   WHERE m.project_id = projects.id)"""
        )
        conn.execute("DELETE FROM _schema_version WHERE version = 20")


def _to_the_second(
    rows: Tuple[Dict[Tuple[str, str], str], Dict[str, str]],
) -> Tuple[Dict[Tuple[str, str], str], Dict[str, str]]:
    """The cache keeps entry timestamps to the second, so that is as
    precise as the migration can be; a refresh writes them in full."""
    sessions, projects = rows
    return (
        {key: (value or "")[:19] for key, value in sessions.items()},
        {key: (value or "")[:19] for key, value in projects.items()},
    )


def test_migration_020_moves_back_sessions_a_notice_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Migration 020 recomputes, from the cached entries, the rows the
    old rule wrote: archived projects (sources gone) included, which no
    refresh visits again. A row it has no reason to change keeps the
    precision a refresh gave it."""
    from claude_code_log.migrations.runner import run_migrations

    projects_dir = tmp_path / "projects"
    db_path = projects_dir / "cache.db"
    monkeypatch.setenv("CLAUDE_CODE_LOG_CACHE_PATH", str(db_path))
    for name in ("-live", "-archived"):
        (projects_dir / name).mkdir(parents=True)
        _write(
            projects_dir / name / f"{_SID}.jsonl", [*_conversation(), _plugin_notice()]
        )
    quiet = projects_dir / "-quiet"
    quiet.mkdir()
    _write(quiet / f"{_SID}.jsonl", _conversation())
    _pass(projects_dir)
    for source in (projects_dir / "-archived").glob("*.jsonl"):
        source.unlink()
    _pass(projects_dir)
    before = _rows(db_path)
    assert before[0][("-quiet", _SID)] == DAY_1_REPLY  # full precision

    _as_before_020(db_path)
    stale = _rows(db_path)
    assert stale[0][("-archived", _SID)].startswith("2026-12-13T16:25")
    assert stale[1]["-archived"].startswith("2026-12-13T16:25")

    assert run_migrations(db_path) == 1
    after = _rows(db_path)
    assert _to_the_second(after) == _to_the_second(before)
    assert after[0][("-quiet", _SID)] == stale[0][("-quiet", _SID)]


def test_migration_020_agrees_with_compute_session_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The migration's SQL applies the rule ``compute_session_data`` and
    ``compute_project_aggregates`` apply: over fixtures with sub-agents
    (sidechain and agent files), teammates, queued messages, system
    entries and the real-project samples, it gives every session and
    project the value a refresh wrote, to the second. (It cannot see a
    compaction's summary, whose text is compressed in the cache; none of
    these sessions ends on one.)"""
    from claude_code_log.migrations.runner import run_migrations

    data = Path(__file__).parent / "test_data"
    projects_dir = tmp_path / "projects"
    for name in ("async_agents", "nested_agents", "teammates", "workflow_basic"):
        shutil.copytree(data / name, projects_dir / f"-{name}")
    for real in (data / "real_projects").iterdir():
        if real.is_dir():
            shutil.copytree(real, projects_dir / real.name)
    for pair in ("dedup", "sidechain"):
        target = projects_dir / f"-{pair}"
        target.mkdir()
        for source in data.glob(f"{pair}_*.jsonl"):
            shutil.copy(source, target)
    for name in ("representative_messages", "memory_sidechain", "dag_resume"):
        target = projects_dir / f"-{name}"
        target.mkdir()
        shutil.copy(data / f"{name}.jsonl", target)
    db_path = projects_dir / "cache.db"
    monkeypatch.setenv("CLAUDE_CODE_LOG_CACHE_PATH", str(db_path))
    _pass(projects_dir)
    before = _to_the_second(_rows(db_path))

    _as_before_020(db_path)
    # Not a comparison of rows nothing moved: the old rule put some
    # sessions later than their conversation.
    assert _to_the_second(_rows(db_path)) != before

    assert run_migrations(db_path) == 1
    assert _to_the_second(_rows(db_path)) == before
