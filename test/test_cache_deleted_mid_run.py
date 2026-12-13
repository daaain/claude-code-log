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
from contextlib import closing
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
    # closing(): `with connect()` only ends the transaction, and Windows
    # won't delete a file an unclosed connection still holds.
    with closing(sqlite3.connect(db_path)) as conn:
        return [row[0] for row in conn.execute("SELECT session_id FROM sessions")]


def _tables(db_path: Path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}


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


def test_only_a_migrating_open_creates_the_cache(projects: Path) -> None:
    """The connection lease migrates a missing cache before opening it; a
    best-effort helper's open fails instead of creating an empty file."""
    from claude_code_log.cache import connection_lease, connect_existing_cache

    process_projects_hierarchy(projects, silent=True, jobs=1)
    db_path = get_cache_db_path(projects)
    _delete_cache(db_path)

    with pytest.raises(sqlite3.OperationalError):
        connect_existing_cache(db_path)
    assert not db_path.exists()

    with connection_lease(db_path):
        pass
    assert {"projects", "sessions", "messages"} <= _tables(db_path)


def test_a_cache_deleted_between_the_check_and_the_open_is_rebuilt(
    projects: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_code_log import cache as cache_module

    process_projects_hierarchy(projects, silent=True, jobs=1)
    db_path = get_cache_db_path(projects)
    real_ensure = cache_module.ensure_cache_schema
    calls: list[int] = []

    def ensure_then_lose_it(path: Path) -> None:
        real_ensure(path)
        calls.append(1)
        if len(calls) == 1:
            _delete_cache(path)

    monkeypatch.setattr(cache_module, "ensure_cache_schema", ensure_then_lose_it)
    with cache_module.connection_lease(db_path):
        pass
    assert len(calls) == 2
    assert {"projects", "sessions", "messages"} <= _tables(db_path)


def test_wal_maintenance_never_runs_the_migrations(
    projects: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`serve --no-convert` runs on an SQLite too old for the cache, where
    the migrations raise; the best-effort checkpoint must not reach them."""
    from claude_code_log import cache as cache_module

    process_projects_hierarchy(projects, silent=True, jobs=1)
    db_path = get_cache_db_path(projects)
    cache_module.forget_cache_schema(db_path)

    def too_old(_path: Path) -> None:
        raise RuntimeError("SQLite too old")

    monkeypatch.setattr(cache_module, "run_migrations", too_old)
    cache_module.checkpoint_wal(db_path)
    cache_module.trim_oversized_wal(db_path)


def test_a_lease_on_an_sqlite_the_cache_cannot_use_falls_back(
    projects: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An SQLite without JSON1 passes the CLI's version check and fails at
    the migrations. The lease then holds no connection, as when the file
    won't open, so the pass goes on and its projects convert cacheless."""
    from claude_code_log import cache as cache_module
    from claude_code_log.migrations.runner import SQLiteTooOldError

    process_projects_hierarchy(projects, silent=True, jobs=1)
    db_path = get_cache_db_path(projects)
    cache_module.forget_cache_schema(db_path)

    def no_json1(_path: Path) -> None:
        raise SQLiteTooOldError("no JSON1")

    monkeypatch.setattr(cache_module, "run_migrations", no_json1)
    with cache_module.connection_lease(db_path):
        assert cache_module._thread_leases() == {}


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
