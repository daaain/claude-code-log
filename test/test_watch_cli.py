"""Tests for the `watch` subcommand's own logic.

The loop is covered by `test_watch_engine.py`; what's specific here is
which directory a bare `claude-code-log watch` decides to watch, and that
the wiring actually converts.
"""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from claude_code_log.cli import _resolve_watch_root, main
from claude_code_log.utils import real_path_to_project_dirname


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


class TestResolveWatchRoot:
    def test_an_explicit_path_wins(self, tmp_path: Path) -> None:
        explicit = tmp_path / "somewhere"
        explicit.mkdir()
        assert _resolve_watch_root(explicit, tmp_path / "projects", False) == explicit

    def test_all_projects_selects_the_hierarchy(self, tmp_path: Path) -> None:
        projects = tmp_path / "projects"
        projects.mkdir()
        assert _resolve_watch_root(None, projects, True) == projects

    def test_the_cwd_project_is_the_default(self, tmp_path: Path, monkeypatch) -> None:
        """Running this beside a live session should just work."""
        work = tmp_path / "myproject"
        work.mkdir()
        projects = tmp_path / "projects"
        # The same encoder the resolver uses — hand-rolling it here got the
        # separator wrong on Windows, where the untouched `D:\...` joined
        # back to an absolute path and the test tried to re-create `work`.
        encoded = projects / real_path_to_project_dirname(work)
        encoded.mkdir(parents=True)
        monkeypatch.chdir(work)

        assert _resolve_watch_root(None, projects, False) == encoded

    def test_an_unknown_cwd_reports_rather_than_guessing(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        work = tmp_path / "not-a-claude-project"
        work.mkdir()
        projects = tmp_path / "projects"
        projects.mkdir()
        monkeypatch.chdir(work)

        assert _resolve_watch_root(None, projects, False) is None
        err = capsys.readouterr().err
        assert "No transcripts found" in err
        assert "--all-projects" in err, "the error should say what to do instead"


class TestWatchCommand:
    def test_it_converts_once_before_watching(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A watch that only reacts leaves the output stale until the next
        message; the up-front conversion is what makes it usable at once."""
        projects = tmp_path / "projects"
        proj = projects / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "11111111-2222-3333-4444-555555555555"
        (proj / f"{sid}.jsonl").write_text(_entry("u0", "hello", sid), encoding="utf-8")
        out = tmp_path / "vault"

        # max_latency=0 with an immediate stop: run() ticks once, sees no
        # change (the up-front conversion primed after writing), and exits.
        import claude_code_log.watch as watch_mod

        calls: list[int] = []

        def run_once(engine, stop=None):
            calls.append(1)
            engine.tick()

        monkeypatch.setattr(watch_mod.WatchEngine, "run", run_once)
        result = CliRunner().invoke(
            main,
            [
                "watch",
                str(proj),
                "--projects-dir",
                str(projects),
                "-f",
                "md",
                "-o",
                str(out),
            ],
        )

        assert result.exit_code == 0, result.output
        assert calls, "the engine loop never ran"
        produced = list(out.rglob(f"session-{sid}.md"))
        assert produced, f"no session file was written: {result.output}"
        assert "hello" in produced[0].read_text(encoding="utf-8")
        assert "Watching" in result.output

    def test_ticks_share_one_recent_sessions_memo(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Each tick rewrites recent-data.js; the loop owns one memo, so a
        tick re-reads only the recent sessions that changed."""
        projects = tmp_path / "projects"
        proj = projects / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "11111111-2222-3333-4444-555555555555"
        (proj / f"{sid}.jsonl").write_text(_entry("u0", "hello", sid), encoding="utf-8")
        (projects / "recent.html").write_text("page", encoding="utf-8")

        import claude_code_log.recent as recent_mod
        import claude_code_log.watch as watch_mod

        memos: list[object] = []

        def spy(index_dir, projects_dir, **kwargs):
            memos.append(kwargs.get("memo"))

        def run_twice(engine, stop=None):
            engine.on_change(set())
            engine.on_change(set())

        monkeypatch.setattr(recent_mod, "write_recent_data", spy)
        monkeypatch.setattr(watch_mod.WatchEngine, "run", run_twice)
        result = CliRunner().invoke(
            main, ["watch", str(proj), "--projects-dir", str(projects)]
        )

        assert result.exit_code == 0, result.output
        # The up-front conversion, then two ticks: one memo throughout.
        assert len(memos) == 3, result.output
        assert isinstance(memos[0], recent_mod.RecentMemo)
        assert all(m is memos[0] for m in memos)

    @pytest.mark.parametrize("all_projects", [False, True], ids=["project", "archive"])
    def test_only_the_catch_up_fans_out(
        self, tmp_path: Path, monkeypatch, all_projects: bool
    ) -> None:
        """The conversion before the loop may have a lot to catch up on, and
        keeps the worker processes; a tick renders inline, since spawning
        workers to re-render a session file or two costs more CPU than it
        saves wall time. Either way one recent-sessions memo serves the
        whole watch. An archive watch's tick converts only the project that
        changed, with the watch's entry store (watch.ScopedArchiveTicks)."""
        projects = tmp_path / "projects"
        proj = projects / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "11111111-2222-3333-4444-555555555555"
        (proj / f"{sid}.jsonl").write_text(_entry("u0", "hello", sid), encoding="utf-8")

        import claude_code_log.cli as cli_mod
        import claude_code_log.watch as watch_mod

        calls: list[dict[str, object]] = []

        def spy(*_args: object, **kwargs: object) -> Path:
            calls.append(kwargs)
            return proj

        def run_twice(engine, stop=None):
            engine.on_change({proj / f"{sid}.jsonl"})
            engine.on_change({proj / f"{sid}.jsonl"})

        if all_projects:
            monkeypatch.setattr(cli_mod, "process_projects_hierarchy", spy)
            jobs, args = "jobs", [str(projects), "--all-projects"]
        else:
            monkeypatch.setattr(cli_mod, "convert_jsonl_to", spy)
            jobs, args = "render_jobs", [str(proj)]
        monkeypatch.setattr(watch_mod.WatchEngine, "run", run_twice)
        result = CliRunner().invoke(
            main, ["watch", *args, "--projects-dir", str(projects)]
        )

        assert result.exit_code == 0, result.output
        assert [call.get(jobs) for call in calls] == [None, 1, 1]
        if all_projects:
            memos = [call["recent_memo"] for call in calls]
            assert memos[0] is not None
            assert all(m is memos[0] for m in memos)
            assert [call["only_projects"] for call in calls] == [None, {proj}, {proj}]
            stores = [call["entry_store"] for call in calls]
            assert stores[1] is not None and stores[2] is stores[1]

    @pytest.mark.parametrize(
        "extra",
        [["--index-interval", "0"], ["--output", "OUT"]],
        ids=["zero", "output"],
    )
    def test_an_archive_watch_can_still_run_full_passes(
        self, tmp_path: Path, monkeypatch, extra: list[str]
    ) -> None:
        """--index-interval 0 asks for the index on every change; with
        --output the recent page's links are the full pass's to make."""
        projects = tmp_path / "projects"
        proj = projects / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "11111111-2222-3333-4444-555555555555"
        (proj / f"{sid}.jsonl").write_text(_entry("u0", "hello", sid), encoding="utf-8")
        extra = [str(tmp_path / "out") if arg == "OUT" else arg for arg in extra]

        import claude_code_log.cli as cli_mod
        import claude_code_log.watch as watch_mod

        calls: list[dict[str, object]] = []
        monkeypatch.setattr(
            cli_mod, "process_projects_hierarchy", lambda *_a, **kw: calls.append(kw)
        )
        monkeypatch.setattr(
            watch_mod.WatchEngine,
            "run",
            lambda engine, stop=None: engine.on_change({proj / f"{sid}.jsonl"}),
        )
        result = CliRunner().invoke(
            main,
            ["watch", str(projects), "--all-projects", "--projects-dir", str(projects)]
            + extra,
        )

        assert result.exit_code == 0, result.output
        assert [call["only_projects"] for call in calls] == [None, None]

    @pytest.mark.parametrize(("combined", "pages"), [("yes", True), ("only", False)])
    def test_the_refresh_links_rows_only_to_pages_it_writes(
        self, tmp_path: Path, monkeypatch, combined: str, pages: bool
    ) -> None:
        """`--combined only` writes no session pages, so the recent page's
        rows get no link to one."""
        projects = tmp_path / "projects"
        proj = projects / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "11111111-2222-3333-4444-555555555555"
        (proj / f"{sid}.jsonl").write_text(_entry("u0", "hello", sid), encoding="utf-8")
        (projects / "recent.html").write_text("page", encoding="utf-8")

        import claude_code_log.recent as recent_mod
        import claude_code_log.watch as watch_mod

        seen: list[object] = []

        def spy(index_dir, projects_dir, **kwargs):
            seen.append(kwargs.get("session_pages"))

        monkeypatch.setattr(recent_mod, "write_recent_data", spy)
        monkeypatch.setattr(
            watch_mod.WatchEngine, "run", lambda engine, stop=None: None
        )
        result = CliRunner().invoke(
            main,
            [
                "watch",
                str(proj),
                "--projects-dir",
                str(projects),
                "--combined",
                combined,
            ],
        )

        assert result.exit_code == 0, result.output
        assert seen == [pages], result.output

    def test_an_unresolvable_target_exits_nonzero(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        work = tmp_path / "elsewhere"
        work.mkdir()
        projects = tmp_path / "projects"
        projects.mkdir()
        monkeypatch.chdir(work)

        result = CliRunner().invoke(main, ["watch", "--projects-dir", str(projects)])
        assert result.exit_code == 1

    def test_a_project_dir_with_all_projects_fails_with_a_diagnosis(
        self, tmp_path: Path
    ) -> None:
        """`INPUT_PATH --all-projects` means "this is the archive root" --
        the same as it does for `convert`. Point it at a single project,
        whose JSONL files sit directly inside it rather than one level
        down, and there is nothing to convert.

        That is the user's mistake, but it used to surface as a raw
        traceback out of the up-front conversion, because only the
        *per-tick* failures had a handler. Watching on regardless would be
        worse: every tick would fail the same way, forever.
        """
        projects = tmp_path / "projects"
        proj = projects / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "66666666-7777-8888-9999-aaaaaaaaaaaa"
        (proj / f"{sid}.jsonl").write_text(_entry("u0", "hello", sid), encoding="utf-8")

        result = CliRunner().invoke(
            main,
            ["watch", str(proj), "--projects-dir", str(projects), "--all-projects"],
        )

        assert result.exit_code == 1
        assert "No project directories with JSONL files found" in result.output
        assert "Traceback" not in result.output

    def test_the_archive_root_with_all_projects_still_converts(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """The other half of the pair: an explicit path *is* honoured under
        `--all-projects` when it really is a hierarchy, so the guard above
        must not have turned the combination into a blanket rejection."""
        projects = tmp_path / "projects"
        proj = projects / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
        (proj / f"{sid}.jsonl").write_text(_entry("u0", "hello", sid), encoding="utf-8")

        import claude_code_log.watch as watch_mod

        monkeypatch.setattr(
            watch_mod.WatchEngine, "run", lambda engine, stop=None: None
        )
        result = CliRunner().invoke(
            main,
            ["watch", str(projects), "--projects-dir", str(projects), "--all-projects"],
        )

        assert result.exit_code == 0, result.output
        assert (proj / f"session-{sid}.html").exists(), result.output


class TestServeWatch:
    """`serve --watch` runs the same engine beside the HTTP server.

    The server never renders: it re-runs the ordinary conversion and lets
    the files on disk stay canonical, so a page served over http and the
    same file opened from file:// can never disagree.
    """

    def _project(self, tmp_path: Path) -> tuple[Path, Path, str]:
        projects = tmp_path / "projects"
        proj = projects / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        (proj / f"{sid}.jsonl").write_text(_entry("u0", "hello", sid), encoding="utf-8")
        return projects, proj, sid

    def _invoke(self, projects: Path, args: list[str], monkeypatch):
        """Run `serve`, returning as soon as the server would block.

        The stub calls `start()` rather than doing nothing:
        `BaseServer.shutdown()` waits on an event that only
        `serve_forever` sets, so a no-op stub makes the command's own
        `server.stop()` hang forever.
        """
        import claude_code_log.server as server_mod

        def start_instead(server):
            server_mod.ArchiveServer.start(server)

        monkeypatch.setattr(server_mod.ArchiveServer, "serve_forever", start_instead)
        return CliRunner().invoke(
            main,
            ["serve", "--projects-dir", str(projects), "--port", "0", "--no-index"]
            + args,
        )

    def test_watch_starts_and_stops_the_engine(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        projects, _proj, _sid = self._project(tmp_path)
        import claude_code_log.watch as watch_mod

        started: list[object] = []
        real_run_in_thread = watch_mod.WatchEngine.run_in_thread

        def spy(engine, stop):
            started.append(engine)
            return real_run_in_thread(engine, stop)

        monkeypatch.setattr(watch_mod.WatchEngine, "run_in_thread", spy)
        result = self._invoke(projects, ["--watch"], monkeypatch)

        assert result.exit_code == 0, result.output
        assert started, "the watch engine was never started"
        assert "watching for changes" in result.output
        # The engine's thread is a daemon and was asked to stop in the
        # finally block; nothing should still be running.
        import threading

        assert not any(
            t.name == "claude-code-log-watch" and t.is_alive()
            for t in threading.enumerate()
        )

    @pytest.mark.parametrize(
        ("args", "tick_jobs"), [([], 1), (["--jobs", "3"], 3)], ids=["default", "jobs"]
    )
    def test_ticks_render_inline_unless_jobs_says_otherwise(
        self, tmp_path: Path, monkeypatch, args: list[str], tick_jobs: int
    ) -> None:
        """As in `watch`: only the refresh before serving fans out by
        default, a tick renders inline, and one recent-sessions memo serves
        every tick. An explicit `--jobs` is the user's choice for both."""
        projects, proj, _sid = self._project(tmp_path)
        import threading

        import claude_code_log.cli as cli_mod
        import claude_code_log.watch as watch_mod

        calls: list[dict[str, object]] = []

        def spy(*_args: object, **kwargs: object) -> Path:
            calls.append(kwargs)
            return proj

        def tick_twice(engine, stop):
            engine.on_change({proj / f"{_sid}.jsonl"})
            engine.on_change({proj / f"{_sid}.jsonl"})
            thread = threading.Thread(target=lambda: None)
            thread.start()
            return thread

        monkeypatch.setattr(cli_mod, "process_projects_hierarchy", spy)
        monkeypatch.setattr(watch_mod.WatchEngine, "run_in_thread", tick_twice)
        result = self._invoke(projects, ["--watch", *args], monkeypatch)

        assert result.exit_code == 0, result.output
        startup_jobs = tick_jobs if args else None
        assert [call.get("jobs") for call in calls] == [
            startup_jobs,
            tick_jobs,
            tick_jobs,
        ]
        memos = [call.get("recent_memo") for call in calls[1:]]
        assert memos[0] is not None and memos[1] is memos[0]
        assert [call.get("only_projects") for call in calls] == [None, {proj}, {proj}]

    def test_without_the_flag_no_engine_runs(self, tmp_path: Path, monkeypatch) -> None:
        projects, _proj, _sid = self._project(tmp_path)
        import claude_code_log.watch as watch_mod

        started: list[object] = []

        def spy(engine, stop):
            started.append(engine)

        monkeypatch.setattr(watch_mod.WatchEngine, "run_in_thread", spy)
        result = self._invoke(projects, [], monkeypatch)

        assert result.exit_code == 0, result.output
        assert not started
        assert "watching for changes" not in result.output


class TestServeAllowHost:
    """`serve --allow-host` lets a reverse proxy (`tailscale serve`) through.

    The server still binds loopback only; the flag widens the `Host` check,
    nothing else.
    """

    def _invoke(
        self,
        tmp_path: Path,
        args: list[str],
        monkeypatch,
        env: dict[str, str] | None = None,
    ):
        import claude_code_log.server as server_mod

        projects = tmp_path / "projects"
        projects.mkdir()
        seen: dict[str, object] = {}
        real_init = server_mod.ArchiveServer.__init__

        def spy_init(server, *a, **kw):
            seen.update(kw)
            real_init(server, *a, **kw)

        monkeypatch.setattr(server_mod.ArchiveServer, "__init__", spy_init)
        monkeypatch.setattr(
            server_mod.ArchiveServer,
            "serve_forever",
            lambda server: server_mod.ArchiveServer.start(server),
        )
        result = CliRunner().invoke(
            main,
            ["serve", "--projects-dir", str(projects), "--port", "0"]
            + ["--no-convert", "--no-index"]
            + args,
            env=env,
        )
        return result, seen

    def test_hosts_reach_the_server(self, tmp_path: Path, monkeypatch) -> None:
        result, seen = self._invoke(
            tmp_path,
            ["--allow-host", "box.example.ts.net", "--allow-host", "other.lan"],
            monkeypatch,
        )
        assert result.exit_code == 0, result.output
        assert set(seen["extra_hosts"]) == {"box.example.ts.net", "other.lan"}
        assert seen["host"] == "127.0.0.1"
        assert "box.example.ts.net" in result.output

    def test_a_comma_list_is_split(self, tmp_path: Path, monkeypatch) -> None:
        result, seen = self._invoke(
            tmp_path, ["--allow-host", "a.ts.net, b.ts.net"], monkeypatch
        )
        assert result.exit_code == 0, result.output
        assert set(seen["extra_hosts"]) == {"a.ts.net", "b.ts.net"}

    def test_the_environment_variable_works(self, tmp_path: Path, monkeypatch) -> None:
        result, seen = self._invoke(
            tmp_path,
            [],
            monkeypatch,
            env={"CLAUDE_CODE_LOG_ALLOW_HOSTS": "box.example.ts.net,other.lan"},
        )
        assert result.exit_code == 0, result.output
        assert set(seen["extra_hosts"]) == {"box.example.ts.net", "other.lan"}

    def test_by_default_only_loopback(self, tmp_path: Path, monkeypatch) -> None:
        result, seen = self._invoke(tmp_path, [], monkeypatch)
        assert result.exit_code == 0, result.output
        assert not seen.get("extra_hosts")

    @pytest.mark.parametrize(
        "value", ["https://box.example.ts.net", "box.example.ts.net/recent.html"]
    )
    def test_a_url_is_refused_with_a_hint(
        self, tmp_path: Path, monkeypatch, value: str
    ) -> None:
        result, _ = self._invoke(tmp_path, ["--allow-host", value], monkeypatch)
        assert result.exit_code == 2
        assert "hostname" in result.output


class TestArchiveWatchRecentPage:
    def test_an_explicit_archive_gets_its_own_recent_page(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """`watch /archive --all-projects` without --projects-dir: a tick
        refreshes /archive's recent page, not the default archive's."""
        archive = tmp_path / "elsewhere"
        proj = archive / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "11111111-2222-3333-4444-555555555555"
        (proj / f"{sid}.jsonl").write_text(_entry("u0", "hello", sid), encoding="utf-8")

        import claude_code_log.cli as cli_mod
        import claude_code_log.recent as recent_mod
        import claude_code_log.watch as watch_mod

        written: list[tuple[Path, Path]] = []
        monkeypatch.setattr(cli_mod, "process_projects_hierarchy", lambda *a, **k: None)
        monkeypatch.setattr(
            recent_mod,
            "write_recent_data",
            lambda index_dir, projects_dir, **_kw: written.append(
                (index_dir, projects_dir)
            ),
        )
        monkeypatch.setattr(
            watch_mod.WatchEngine,
            "run",
            lambda engine, stop=None: engine.on_change({proj / f"{sid}.jsonl"}),
        )
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        result = CliRunner().invoke(main, ["watch", str(archive), "--all-projects"])

        assert result.exit_code == 0, result.output
        assert written == [(archive, archive)]


class TestArchiveWatchEndToEnd:
    """`watch --all-projects` with real conversions: a tick rewrites the
    changed session's page and the recent page's data, not the index; a
    new session, or the timer, brings the index up to date."""

    def test_a_tick_converts_the_project_and_leaves_the_index(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        import claude_code_log.watch as watch_mod

        projects = tmp_path / "projects"
        proj = projects / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "11111111-2222-3333-4444-555555555555"
        session = proj / f"{sid}.jsonl"
        session.write_text(_entry("u0", "hello", sid), encoding="utf-8")
        index = projects / "index.html"
        page = proj / f"session-{sid}.html"
        seen: dict[str, object] = {}

        def run(engine, stop=None):
            with session.open("a", encoding="utf-8") as f:
                f.write(
                    _entry("u1", "a later prompt", sid).replace(
                        '"parentUuid": null', '"parentUuid": "u0"'
                    )
                )
            before = index.read_text(encoding="utf-8")
            engine.on_change({session})
            seen["page"] = page.read_text(encoding="utf-8")
            seen["index_unchanged"] = index.read_text(encoding="utf-8") == before

            sid2 = "22222222-3333-4444-5555-666666666666"
            (proj / f"{sid2}.jsonl").write_text(
                _entry("v0", "a new session", sid2), encoding="utf-8"
            )
            engine.on_change({proj / f"{sid2}.jsonl"})
            seen["index_has_new"] = sid2 in index.read_text(encoding="utf-8")

        monkeypatch.setattr(watch_mod.WatchEngine, "run", run)
        result = CliRunner().invoke(
            main,
            ["watch", str(projects), "--all-projects", "--projects-dir", str(projects)],
        )

        assert result.exit_code == 0, result.output
        assert "a later prompt" in str(seen["page"])
        assert seen["index_unchanged"] is True
        assert seen["index_has_new"] is True

    def test_a_project_added_while_watching_is_indexed(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A project created after the watch started: its first transcript
        is a new session, which runs the full pass (not a scoped one), so it
        is converted and reaches the index at once."""
        import claude_code_log.watch as watch_mod

        projects = tmp_path / "projects"
        proj = projects / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "11111111-2222-3333-4444-555555555555"
        (proj / f"{sid}.jsonl").write_text(_entry("u0", "hello", sid), encoding="utf-8")
        seen: dict[str, bool] = {}

        def run(engine, stop=None):
            added = projects / "-tmp-added-later"
            added.mkdir()
            sid2 = "33333333-4444-5555-6666-777777777777"
            transcript = added / f"{sid2}.jsonl"
            transcript.write_text(_entry("w0", "a new project", sid2), encoding="utf-8")
            engine.on_change({transcript})
            index = (projects / "index.html").read_text(encoding="utf-8")
            seen["indexed"] = "added-later" in index
            seen["page"] = (added / f"session-{sid2}.html").exists()

        monkeypatch.setattr(watch_mod.WatchEngine, "run", run)
        result = CliRunner().invoke(
            main,
            ["watch", str(projects), "--all-projects", "--projects-dir", str(projects)],
        )

        assert result.exit_code == 0, result.output
        assert seen == {"indexed": True, "page": True}

    def test_a_tick_within_the_interval_leaves_the_index_for_the_timer(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """With real conversions: a scoped tick, and an idle poll before the
        interval is up, both leave index.html as the catch-up wrote it.
        (When the timer is due is the policy's, tested with a fake clock in
        test_watch_engine.py.)"""
        import claude_code_log.watch as watch_mod

        projects = tmp_path / "projects"
        proj = projects / "-tmp-demo"
        proj.mkdir(parents=True)
        sid = "11111111-2222-3333-4444-555555555555"
        session = proj / f"{sid}.jsonl"
        session.write_text(_entry("u0", "hello", sid), encoding="utf-8")
        index = projects / "index.html"
        stamps: list[int] = []

        def run(engine, stop=None):
            stamps.append(index.stat().st_mtime_ns)
            with session.open("a", encoding="utf-8") as f:
                f.write(
                    _entry("u1", "more", sid).replace(
                        '"parentUuid": null', '"parentUuid": "u0"'
                    )
                )
            engine.on_change({session})
            stamps.append(index.stat().st_mtime_ns)
            engine._on_idle()
            stamps.append(index.stat().st_mtime_ns)

        monkeypatch.setattr(watch_mod.WatchEngine, "run", run)
        result = CliRunner().invoke(
            main,
            [
                "watch",
                str(projects),
                "--all-projects",
                "--projects-dir",
                str(projects),
                "--index-interval",
                "3600",
            ],
        )
        assert result.exit_code == 0, result.output
        assert stamps[0] == stamps[1] == stamps[2]
