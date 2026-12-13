"""A cache deleted under a running process gets its schema back.

`--clear-cache` in one process can delete the cache while another (a
`watch` or `serve --watch`) is between passes. The long-running process
remembers that it already migrated that path, to spare every
`CacheManager` a migration check; the record used to be keyed on the path
alone. The next pass opens its connection lease before any manager is
built, and that plain read-write connect created an empty file, which the
record then vouched for: no tables, and every query failed.

The record is now keyed on the file's identity and checked on every
read-write open, so whatever opens a missing or replaced file migrates it
first. And `--clear-cache` deletes the database's WAL sidecars with it, and
waits for any running pass first.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from claude_code_log.cache import get_cache_db_path
from claude_code_log.cli import main
from claude_code_log.converter import process_projects_hierarchy

SID = "11111111-2222-3333-4444-555555555555"


def _transcript(project: Path) -> None:
    entry = {
        "type": "user",
        "uuid": "u1",
        "parentUuid": None,
        "sessionId": SID,
        "timestamp": "2026-12-01T10:00:00Z",
        "isSidechain": False,
        "userType": "external",
        "cwd": "/tmp/p",
        "version": "2.0.0",
        "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
    }
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{SID}.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")


def _session_ids(db_path: Path) -> list[str]:
    with sqlite3.connect(db_path) as conn:
        return [row[0] for row in conn.execute("SELECT session_id FROM sessions")]


def _delete_cache(db_path: Path) -> None:
    for path in db_path.parent.glob(db_path.name + "*"):
        if path.is_file() and not path.name.endswith(".pass-lock"):
            path.unlink()


@pytest.fixture
def projects(tmp_path: Path) -> Path:
    projects = tmp_path / "projects"
    _transcript(projects / "-tmp-p")
    return projects


def test_a_pass_after_the_cache_was_deleted_rebuilds_it(projects: Path) -> None:
    process_projects_hierarchy(projects, silent=True, jobs=1)
    db_path = get_cache_db_path(projects)
    assert _session_ids(db_path) == [SID]

    # Deleted as another process's --clear-cache would: this process still
    # remembers having migrated the path.
    _delete_cache(db_path)
    process_projects_hierarchy(projects, silent=True, jobs=1)

    assert _session_ids(db_path) == [SID]


def test_a_cache_replaced_by_an_empty_file_is_migrated_on_open(projects: Path) -> None:
    """Whatever creates the file, the next read-write open migrates it."""
    from claude_code_log.cache import connection_lease

    process_projects_hierarchy(projects, silent=True, jobs=1)
    db_path = get_cache_db_path(projects)
    _delete_cache(db_path)
    sqlite3.connect(db_path).close()  # an empty database at the path

    with connection_lease(db_path):
        pass
    with sqlite3.connect(db_path) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert {"projects", "sessions", "messages"} <= tables


def test_clear_cache_takes_the_wal_sidecars_and_waits_for_a_pass(
    projects: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_code_log import cache as cache_module
    from claude_code_log.pass_lock import pass_lock_held

    process_projects_hierarchy(projects, silent=True, jobs=1)
    db_path = get_cache_db_path(projects)
    for suffix in ("-wal", "-shm"):
        db_path.with_name(db_path.name + suffix).touch()

    held: list[bool] = []
    real_discard = cache_module.discard_database_files

    def spy(path: Path) -> bool:
        held.append(pass_lock_held(path))
        return real_discard(path)

    monkeypatch.setattr(cache_module, "discard_database_files", spy)
    result = CliRunner().invoke(
        main, [str(projects), "--all-projects", "--clear-cache", "--no-cache"]
    )

    assert result.exit_code == 0, result.output
    assert held == [True]
    assert not [
        p.name
        for p in db_path.parent.iterdir()
        if p.name.startswith(db_path.name) and not p.name.endswith(".pass-lock")
    ]
