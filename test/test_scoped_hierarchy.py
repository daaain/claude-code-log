"""Tests for `process_projects_hierarchy(only_projects=...)`.

The scoped pass is the watch tick's entry point: convert exactly the
named projects, with the full pass's semantics (plan, destination,
search link), and stop before the index. What matters here is the
boundary — what a scoped pass must touch, and what it must not.
"""

import json
from pathlib import Path

from claude_code_log.converter import process_projects_hierarchy


def _entry(uuid: str, text: str, session_id: str) -> str:
    return (
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-08-30T18:00:00Z",
                "parentUuid": None,
                "isSidechain": False,
                "userType": "human",
                "cwd": "/tmp/live/demo",
                "sessionId": session_id,
                "version": "1.0.0",
                "uuid": uuid,
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": text}],
                },
            }
        )
        + "\n"
    )


SID_A = "aaaaaaaa-0000-0000-0000-000000000001"
SID_B = "bbbbbbbb-0000-0000-0000-000000000002"


def _archive(tmp_path: Path) -> tuple[Path, Path, Path]:
    projects = tmp_path / "projects"
    proj_a = projects / "-tmp-alpha"
    proj_b = projects / "-tmp-beta"
    proj_a.mkdir(parents=True)
    proj_b.mkdir(parents=True)
    (proj_a / f"{SID_A}.jsonl").write_text(
        _entry("a0", "alpha says hi", SID_A), encoding="utf-8"
    )
    (proj_b / f"{SID_B}.jsonl").write_text(
        _entry("b0", "beta says hi", SID_B), encoding="utf-8"
    )
    return projects, proj_a, proj_b


class TestScopedPass:
    def test_converts_the_named_project_and_nothing_else(self, tmp_path: Path) -> None:
        projects, proj_a, proj_b = _archive(tmp_path)
        process_projects_hierarchy(projects)

        index = projects / "index.html"
        search = projects / "search.html"
        session_b = proj_b / f"session-{SID_B}.html"
        untouchable = {
            path: path.stat().st_mtime_ns for path in (index, search, session_b)
        }

        with open(proj_a / f"{SID_A}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(_entry("a1", "alpha grew a message", SID_A))
        process_projects_hierarchy(projects, only_projects=[proj_a])

        regenerated = (proj_a / f"session-{SID_A}.html").read_text(encoding="utf-8")
        assert "alpha grew a message" in regenerated
        for path, mtime_ns in untouchable.items():
            assert path.stat().st_mtime_ns == mtime_ns, (
                f"{path.name} was rewritten by a pass scoped to another project"
            )

    def test_does_not_recreate_a_missing_index(self, tmp_path: Path) -> None:
        """The index is phase 3's product and phase 3 is exactly what a
        scoped pass skips — even when the index is plainly stale."""
        projects, proj_a, _proj_b = _archive(tmp_path)
        process_projects_hierarchy(projects)
        (projects / "index.html").unlink()

        with open(proj_a / f"{SID_A}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(_entry("a1", "still no index business", SID_A))
        process_projects_hierarchy(projects, only_projects=[proj_a])

        assert not (projects / "index.html").exists()

    def test_leaves_other_stale_projects_alone(self, tmp_path: Path) -> None:
        """Scoping is a filter on *which* projects convert, not a hint:
        a stale project outside the scope stays stale."""
        projects, proj_a, proj_b = _archive(tmp_path)
        process_projects_hierarchy(projects)

        session_b = proj_b / f"session-{SID_B}.html"
        session_b.unlink()
        with open(proj_a / f"{SID_A}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(_entry("a1", "alpha only", SID_A))
        process_projects_hierarchy(projects, only_projects=[proj_a])

        assert not session_b.exists()

    def test_a_vanished_project_is_a_noop_not_an_error(self, tmp_path: Path) -> None:
        """A watch tick can outlive the project it saw change; the scoped
        pass must return quietly rather than kill the watch loop."""
        projects, _proj_a, _proj_b = _archive(tmp_path)
        process_projects_hierarchy(projects)

        process_projects_hierarchy(projects, only_projects=[projects / "-gone"])

    def test_an_empty_scope_over_an_empty_archive_does_not_raise(
        self, tmp_path: Path
    ) -> None:
        """The unscoped pass raises FileNotFoundError on an archive with
        no projects; a scoped no-op must not."""
        projects = tmp_path / "projects"
        projects.mkdir()

        process_projects_hierarchy(projects, only_projects=[])

    def test_it_does_not_list_the_archive(self, tmp_path: Path, monkeypatch) -> None:
        """The watcher already knows which projects changed, so a scoped
        pass goes straight to them: listing every project directory (and
        its transcripts) is the O(archive) work it exists to skip."""
        projects, proj_a, _proj_b = _archive(tmp_path)
        process_projects_hierarchy(projects)
        with open(proj_a / f"{SID_A}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(_entry("a1", "alpha grew a message", SID_A))

        listed: list[Path] = []
        real_iterdir = Path.iterdir

        def spy(self: Path):
            listed.append(self)
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", spy)
        process_projects_hierarchy(projects, only_projects={proj_a})

        assert projects not in listed
        assert "alpha grew a message" in (proj_a / f"session-{SID_A}.html").read_text(
            encoding="utf-8"
        )
