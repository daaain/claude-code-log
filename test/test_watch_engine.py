"""Tests for the watch engine's detection and debounce.

All of it runs against a fake clock and a hand-driven `tick()`. Nothing
sleeps: a watcher tested with real timing is a flaky-test generator, and
these are the tests that have to stay trustworthy when the conversion
behind them gets slower.
"""

import fnmatch
import os
import time
from pathlib import Path
from typing import Any

import pytest

from claude_code_log.watch import (
    DEFAULT_MAX_LATENCY,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_QUIET_PERIOD,
    FULL_SCAN_BUDGET,
    HOT_FOR,
    MAX_FULL_SCAN_INTERVAL,
    PRUNED_DIRS,
    ScopedArchiveTicks,
    WatchEngine,
    changed_project_dirs,
    scan,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def settle(self) -> None:
        """Advance clear of the quiet period.

        Deliberately not `advance(DEFAULT_QUIET_PERIOD)`: that lands the
        comparison exactly on the threshold, where binary floating point
        decides it (1000.0 + 0.3 - 1000.0 == 0.29999999999995453). Real
        clocks never sit on the boundary; tests shouldn't either.
        """
        self.advance(DEFAULT_QUIET_PERIOD * 2)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    d = tmp_path / "proj"
    d.mkdir()
    (d / "s1.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")
    return d


def build(project: Path, clock: FakeClock) -> tuple[WatchEngine, list[set[Path]]]:
    fired: list[set[Path]] = []
    engine = WatchEngine([project], fired.append, clock=clock)
    engine.prime()
    return engine, fired


def append(path: Path, text: str = '{"type":"user"}\n') -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(text)


class TestDetection:
    def test_priming_does_not_fire_on_an_existing_archive(self, project: Path) -> None:
        clock = FakeClock()
        engine, fired = build(project, clock)
        clock.advance(10)
        assert engine.tick() is None
        assert fired == []

    def test_an_append_is_detected(self, project: Path) -> None:
        clock = FakeClock()
        engine, fired = build(project, clock)
        append(project / "s1.jsonl")

        assert engine.tick() is None, "first sighting starts the quiet period"
        clock.settle()
        assert engine.tick() == {project / "s1.jsonl"}
        assert fired == [{project / "s1.jsonl"}]

    def test_a_new_file_is_detected(self, project: Path) -> None:
        clock = FakeClock()
        engine, _fired = build(project, clock)
        (project / "s2.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")

        engine.tick()
        clock.settle()
        assert engine.tick() == {project / "s2.jsonl"}

    def test_a_deletion_is_detected(self, project: Path) -> None:
        clock = FakeClock()
        engine, _fired = build(project, clock)
        (project / "s1.jsonl").unlink()

        engine.tick()
        clock.settle()
        assert engine.tick() == {project / "s1.jsonl"}

    def test_agent_sidecars_are_watched(self, project: Path) -> None:
        """A sidecar can appear without the trunk transcript changing (#213)."""
        clock = FakeClock()
        engine, _fired = build(project, clock)
        sub = project / "s1" / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-abc.meta.json").write_text("{}", encoding="utf-8")

        engine.tick()
        clock.settle()
        assert engine.tick() == {sub / "agent-abc.meta.json"}

    def test_our_own_temp_files_are_ignored(self, project: Path) -> None:
        """Atomic writes leave a dot-prefixed temp beside the output.

        Treating it as a change would make the loop feed itself: convert,
        see the temp, convert again, forever.
        """
        clock = FakeClock()
        engine, fired = build(project, clock)
        (project / ".session-x.html.999.tmp").write_text("x", encoding="utf-8")

        clock.advance(DEFAULT_MAX_LATENCY * 2)
        assert engine.tick() is None
        assert fired == []

    def test_generated_output_is_not_watched(self, project: Path) -> None:
        """Output lands in the watched tree; only sources may trigger."""
        clock = FakeClock()
        engine, fired = build(project, clock)
        (project / "session-x.html").write_text("<html>", encoding="utf-8")
        (project / "combined_transcripts.html").write_text("<html>", encoding="utf-8")

        clock.advance(DEFAULT_MAX_LATENCY * 2)
        assert engine.tick() is None
        assert fired == []

    def test_scan_skips_a_file_that_vanishes(self, tmp_path: Path) -> None:
        assert scan([tmp_path / "does-not-exist"]) == {}


class TestDebounce:
    def test_a_burst_produces_one_conversion(self, project: Path) -> None:
        """The turn shape: several entries land in quick succession."""
        clock = FakeClock()
        engine, fired = build(project, clock)

        for _ in range(5):
            append(project / "s1.jsonl")
            engine.tick()
            clock.advance(DEFAULT_QUIET_PERIOD / 2)  # never quiet

        assert fired == [], "still inside the burst"
        clock.settle()
        engine.tick()
        assert len(fired) == 1
        assert engine.stats.conversions == 1

    def test_max_latency_forces_delivery_during_a_long_stream(
        self, project: Path
    ) -> None:
        """An unbroken stream must still surface, not starve."""
        clock = FakeClock()
        engine, fired = build(project, clock)

        elapsed = 0.0
        while elapsed < DEFAULT_MAX_LATENCY:
            append(project / "s1.jsonl")
            engine.tick()
            step = DEFAULT_QUIET_PERIOD / 2
            clock.advance(step)
            elapsed += step

        engine.tick()
        assert fired, "max_latency did not force a delivery"

    def test_all_changed_paths_in_a_burst_are_delivered_together(
        self, project: Path
    ) -> None:
        clock = FakeClock()
        engine, fired = build(project, clock)

        append(project / "s1.jsonl")
        engine.tick()
        clock.advance(DEFAULT_QUIET_PERIOD / 2)
        (project / "s2.jsonl").write_text("{}\n", encoding="utf-8")
        engine.tick()
        clock.settle()
        delivered = engine.tick()

        assert delivered == {project / "s1.jsonl", project / "s2.jsonl"}
        assert len(fired) == 1

    def test_pending_is_cleared_after_delivery(self, project: Path) -> None:
        clock = FakeClock()
        engine, _fired = build(project, clock)
        append(project / "s1.jsonl")
        engine.tick()
        clock.settle()
        engine.tick()

        assert engine.pending_paths == frozenset()
        clock.advance(DEFAULT_MAX_LATENCY * 2)
        assert engine.tick() is None, "a delivered change must not re-fire"


class TestErrors:
    def test_a_failing_conversion_does_not_stop_the_watch(self, project: Path) -> None:
        clock = FakeClock()
        seen: list[BaseException] = []
        calls: list[int] = []

        def boom(_paths: set[Path]) -> None:
            calls.append(1)
            raise RuntimeError("render exploded")

        engine = WatchEngine([project], boom, clock=clock, on_error=seen.append)
        engine.prime()

        for _ in range(2):
            append(project / "s1.jsonl")
            engine.tick()
            clock.settle()
            engine.tick()

        assert len(calls) == 2, "the watch kept going after the first failure"
        assert len(seen) == 2
        assert engine.stats.errors == 2

    def test_an_interrupt_is_not_a_failed_conversion(self, project: Path) -> None:
        """Ctrl+C must stop the watch, not be reported and slept off.

        `claude-code-log watch` runs the loop on the main thread, so an
        interrupt lands wherever the thread happens to be — and on an
        active project that is usually inside the conversion, not the
        sleep. Handing it to `on_error` would print "conversion failed"
        and carry on, leaving the operator pressing Ctrl+C until one
        happened to land in `stop.wait`.
        """
        clock = FakeClock()
        seen: list[BaseException] = []

        def interrupted(_paths: set[Path]) -> None:
            raise KeyboardInterrupt

        engine = WatchEngine([project], interrupted, clock=clock, on_error=seen.append)
        engine.prime()
        append(project / "s1.jsonl")
        engine.tick()
        clock.settle()
        with pytest.raises(KeyboardInterrupt):
            engine.tick()
        assert not seen, "the interrupt was reported as a conversion failure"

    def test_without_a_handler_the_error_propagates(self, project: Path) -> None:
        """Silently swallowing by default would hide real breakage."""
        clock = FakeClock()

        def boom(_paths: set[Path]) -> None:
            raise RuntimeError("render exploded")

        engine = WatchEngine([project], boom, clock=clock)
        engine.prime()
        append(project / "s1.jsonl")
        engine.tick()
        clock.settle()
        with pytest.raises(RuntimeError, match="render exploded"):
            engine.tick()


class TestLoop:
    """`run`/`run_in_thread` are what `serve --watch` will use.

    These are the only tests here that use a real clock — the loop's job
    *is* to wait — so they keep the interval tiny and assert on an event
    rather than on elapsed time.
    """

    def test_run_in_thread_delivers_and_stops(self, project: Path) -> None:
        import threading

        delivered = threading.Event()
        engine = WatchEngine(
            [project],
            lambda _paths: delivered.set(),
            poll_interval=0.01,
            quiet_period=0.0,
            max_latency=0.0,
        )
        # Prime before starting the thread: otherwise the baseline is
        # taken at whatever moment the loop thread gets scheduled, and an
        # append landing before that is absorbed into it and never seen.
        engine.prime()
        stop = threading.Event()
        thread = engine.run_in_thread(stop)
        try:
            append(project / "s1.jsonl")
            assert delivered.wait(timeout=10), "the loop never delivered the append"
        finally:
            stop.set()
            thread.join(timeout=10)
        assert not thread.is_alive(), "the loop did not stop when asked"


class TestScanParity:
    """The scandir walk must return exactly what the glob form returned.

    The glob form is kept here as the reference so a divergence names the
    path that differs, rather than showing up later as a session that
    stopped updating.
    """

    @staticmethod
    def _glob_scan(roots: list[Path]) -> dict[Path, tuple[int, int]]:
        from claude_code_log.watch import IGNORED_PREFIXES, WATCHED_GLOBS

        stamps: dict[Path, tuple[int, int]] = {}
        for root in roots:
            for pattern in WATCHED_GLOBS:
                for path in root.glob(pattern):
                    if path.name.startswith(IGNORED_PREFIXES):
                        continue
                    if PRUNED_DIRS & set(path.relative_to(root).parts[1:-1]):
                        continue
                    st = path.stat()
                    stamps[path] = (st.st_size, st.st_mtime_ns)
        return stamps

    def test_scandir_scan_matches_the_glob_scan(self, tmp_path: Path) -> None:
        root = tmp_path / "projects"
        p1 = root / "p1"
        p2 = root / "p2"
        deep = p1 / "s1" / "subagents"
        deep.mkdir(parents=True)
        p2.mkdir()
        (p1 / "s1.jsonl").write_text("{}\n", encoding="utf-8")
        (p1 / "s2.jsonl").write_text("{}{}\n", encoding="utf-8")
        (deep / "agent-abc.jsonl").write_text("{}\n", encoding="utf-8")
        (deep / "agent-abc.meta.json").write_text("{}", encoding="utf-8")
        (deep / "agent-abc.other.json").write_text("{}", encoding="utf-8")
        (deep / "notes.meta.json").write_text("{}", encoding="utf-8")
        (p1 / ".s1.html.123.tmp").write_text("x", encoding="utf-8")
        (p1 / "session-s1.html").write_text("<html>", encoding="utf-8")
        (p2 / "solo.jsonl").write_text("{}\n", encoding="utf-8")
        (root / "top.jsonl").write_text("{}\n", encoding="utf-8")
        (root / ".hidden").mkdir()
        (root / ".hidden" / "h.jsonl").write_text("{}\n", encoding="utf-8")
        # Case follows the platform, as it does for `Path.glob` and for the
        # converter's own `*.jsonl` discovery: watched on Windows, not on
        # POSIX. The parity assertion below is what checks it either way.
        (p2 / "UP.JSONL").write_text("{}\n", encoding="utf-8")

        got = scan([root])
        assert got == self._glob_scan([root])
        expected = {
            "s1.jsonl",
            "s2.jsonl",
            "agent-abc.jsonl",
            "agent-abc.meta.json",
            "solo.jsonl",
            "top.jsonl",
            "h.jsonl",
        }
        if fnmatch.fnmatch("UP.JSONL", "*.jsonl"):
            expected.add("UP.JSONL")
        assert {p.name for p in got} == expected

    def test_scan_over_several_roots(self, tmp_path: Path) -> None:
        a = tmp_path / "a"
        b = tmp_path / "b"
        a.mkdir()
        b.mkdir()
        (a / "x.jsonl").write_text("{}\n", encoding="utf-8")
        (b / "y.jsonl").write_text("{}\n", encoding="utf-8")
        assert set(scan([a, b])) == {a / "x.jsonl", b / "y.jsonl"}
        assert scan([a, b]) == self._glob_scan([a, b])


class TestTwoSpeeds:
    """Between full walks, only recently changed ("hot") files are polled.

    A full walk of a large archive costs ~0.1 s (2,000 directories), and
    at four polls a second that kept ~40% of a core busy while nothing
    happened. So the walk runs as often as its cost allows within
    ``FULL_SCAN_BUDGET`` of a core, and the polls between walks re-stat
    only the hot files. A walk that takes no time (a small tree, or the
    fake clock here, which the walk does not move) still runs on every
    poll, as before.
    """

    @pytest.fixture
    def slow_walk(self, monkeypatch: pytest.MonkeyPatch) -> tuple[FakeClock, list[int]]:
        """A clock that each full walk moves by 0.1 s, and a walk counter."""
        from claude_code_log import watch

        clock = FakeClock()
        walks: list[int] = []
        real_scan = watch.scan

        def scan_slowly(roots: Any) -> Any:
            walks.append(1)
            clock.advance(0.1)
            return real_scan(roots)

        monkeypatch.setattr(watch, "scan", scan_slowly)
        return clock, walks

    def test_a_hot_file_is_polled_between_walks(
        self, project: Path, slow_walk: tuple[FakeClock, list[int]]
    ) -> None:
        clock, walks = slow_walk
        engine, fired = build(project, clock)  # s1 was just written: hot
        clock.advance(DEFAULT_POLL_INTERVAL)
        engine.tick()  # the walk after priming is due later than this
        assert len(walks) == 1

        append(project / "s1.jsonl")
        clock.advance(DEFAULT_POLL_INTERVAL)
        engine.tick()
        clock.settle()
        assert engine.tick() == {project / "s1.jsonl"}
        assert len(walks) == 1, "found without walking the tree"

    def test_a_new_file_waits_for_the_next_walk(
        self, project: Path, slow_walk: tuple[FakeClock, list[int]]
    ) -> None:
        clock, walks = slow_walk
        engine, fired = build(project, clock)
        (project / "s2.jsonl").write_text("{}\n", encoding="utf-8")
        clock.advance(DEFAULT_POLL_INTERVAL)
        assert engine.tick() is None
        assert engine.pending_paths == frozenset()

        # 0.1 s per walk within a 2% budget: the next walk is 5 s on.
        clock.advance(0.1 / FULL_SCAN_BUDGET)
        engine.tick()
        assert len(walks) == 2
        assert engine.pending_paths == {project / "s2.jsonl"}

    def test_a_cold_file_is_found_by_the_walk_and_then_polled(
        self, project: Path, slow_walk: tuple[FakeClock, list[int]]
    ) -> None:
        clock, walks = slow_walk
        old = project / "old.jsonl"
        old.write_text("{}\n", encoding="utf-8")
        a_day_ago = time.time() - 86400
        os.utime(old, (a_day_ago, a_day_ago))
        engine, fired = build(project, clock)

        append(old)
        clock.advance(DEFAULT_POLL_INTERVAL)
        engine.tick()
        assert engine.pending_paths == frozenset(), "cold: left to the walk"
        clock.advance(0.1 / FULL_SCAN_BUDGET)
        engine.tick()
        clock.settle()
        assert engine.tick() == {old}

        append(old)
        clock.advance(DEFAULT_POLL_INTERVAL)
        walks_before = len(walks)
        engine.tick()
        assert engine.pending_paths == {old}, "now hot: polled between walks"
        assert len(walks) == walks_before

    def test_a_file_goes_cold_after_a_quiet_spell(
        self, project: Path, slow_walk: tuple[FakeClock, list[int]]
    ) -> None:
        clock, walks = slow_walk
        engine, fired = build(project, clock)
        clock.advance(HOT_FOR + 1)
        engine.tick()  # a walk, and s1 has been quiet for too long

        append(project / "s1.jsonl")
        clock.advance(DEFAULT_POLL_INTERVAL)
        engine.tick()
        assert engine.pending_paths == frozenset()

    def test_a_deleted_hot_file_is_noticed_between_walks(
        self, project: Path, slow_walk: tuple[FakeClock, list[int]]
    ) -> None:
        clock, walks = slow_walk
        engine, fired = build(project, clock)
        (project / "s1.jsonl").unlink()
        clock.advance(DEFAULT_POLL_INTERVAL)
        engine.tick()
        assert engine.pending_paths == {project / "s1.jsonl"}
        assert len(walks) == 1

    def test_the_walk_period_is_capped(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A walk so slow its budget would leave new files unseen for
        minutes still runs every ``MAX_FULL_SCAN_INTERVAL``."""
        from claude_code_log import watch

        clock = FakeClock()
        real_scan = watch.scan

        def scan_very_slowly(roots: Any) -> Any:
            clock.advance(2.0)  # a 100 s period at 2%
            return real_scan(roots)

        monkeypatch.setattr(watch, "scan", scan_very_slowly)
        engine, fired = build(project, clock)
        (project / "s2.jsonl").write_text("{}\n", encoding="utf-8")
        clock.advance(MAX_FULL_SCAN_INTERVAL)
        engine.tick()
        assert engine.pending_paths == {project / "s2.jsonl"}


class TestPruning:
    def test_folders_that_never_hold_a_transcript_are_not_walked(
        self, tmp_path: Path
    ) -> None:
        """Claude Code's ``tool-results`` and ``memory`` folders and our own
        ``assets`` and ``images`` output hold no transcript; on a real
        archive they were 600 of the 2,000 directories each walk listed."""
        root = tmp_path / "projects"
        project = root / "p"
        session = project / "s1"
        (session / "subagents").mkdir(parents=True)
        (project / "s1.jsonl").write_text("{}\n", encoding="utf-8")
        (session / "subagents" / "agent-a.jsonl").write_text("{}\n", encoding="utf-8")
        for pruned in ("tool-results", "memory", "assets", "images"):
            assert pruned in PRUNED_DIRS
            d = session / pruned if pruned != "assets" else project / pruned
            d.mkdir()
            (d / "x.jsonl").write_text("{}\n", encoding="utf-8")
        assert set(scan([root])) == {
            project / "s1.jsonl",
            session / "subagents" / "agent-a.jsonl",
        }

    def test_a_projects_name_is_never_pruned(self, tmp_path: Path) -> None:
        """Under an archive root its children are projects, which can have
        any name: one called ``images`` is still watched, its own
        ``images`` output still is not."""
        root = tmp_path / "projects"
        project = root / "images"
        (project / "images").mkdir(parents=True)
        (project / "s1.jsonl").write_text("{}\n", encoding="utf-8")
        (project / "images" / "x.jsonl").write_text("{}\n", encoding="utf-8")
        assert set(scan([root])) == {project / "s1.jsonl"}


class TestChangedProjectDirs:
    """Mapping changed files to the projects that own them.

    This is what lets an archive-wide tick convert O(what changed)
    instead of planning the whole hierarchy; None is the "can't scope,
    do the full pass" answer, so the cases that return it matter as
    much as the ones that map.
    """

    def test_maps_files_to_their_project(self, tmp_path: Path) -> None:
        changed = {
            tmp_path / "-proj-a" / "s1.jsonl",
            tmp_path / "-proj-a" / "s2.jsonl",
            tmp_path / "-proj-b" / "s3.jsonl",
        }
        assert changed_project_dirs(changed, tmp_path) == {
            tmp_path / "-proj-a",
            tmp_path / "-proj-b",
        }

    def test_nested_agent_files_belong_to_the_top_level_project(
        self, tmp_path: Path
    ) -> None:
        """Agent sidecars and subagent transcripts sit below the project
        dir; they must scope to it, not to their immediate parent."""
        changed = {
            tmp_path / "-proj-a" / "subagents" / "agent-1.jsonl",
            tmp_path / "-proj-a" / "agent-1.meta.json",
        }
        assert changed_project_dirs(changed, tmp_path) == {tmp_path / "-proj-a"}

    def test_a_path_outside_the_root_declines(self, tmp_path: Path) -> None:
        changed = {
            tmp_path / "-proj-a" / "s1.jsonl",
            tmp_path.parent / "elsewhere.jsonl",
        }
        assert changed_project_dirs(changed, tmp_path) is None

    def test_a_file_at_the_archive_root_declines(self, tmp_path: Path) -> None:
        """A transcript directly in the projects dir has no project to
        scope to; the caller must fall back to the full pass rather
        than silently dropping the change."""
        assert changed_project_dirs({tmp_path / "stray.jsonl"}, tmp_path) is None

    def test_a_vanished_project_still_maps(self, tmp_path: Path) -> None:
        """Deletion is a change like any other; the scoped pass treats a
        project that no longer exists as a no-op, so the mapping must
        not require the directory to exist."""
        changed = {tmp_path / "-gone" / "s1.jsonl"}
        assert changed_project_dirs(changed, tmp_path) == {tmp_path / "-gone"}

    def test_an_empty_change_set_maps_to_no_projects(self, tmp_path: Path) -> None:
        assert changed_project_dirs(set(), tmp_path) == set()


class TestScopedArchiveTicks:
    """What an archive-wide watch converts on a tick.

    A tick converts only the projects that changed; the index, search and
    recent pages' archive-wide pass runs when the shape of the archive
    changes (a session transcript added or removed), and otherwise on a
    timer, once something has changed since the last one.
    """

    @pytest.fixture
    def archive(self, tmp_path: Path) -> Path:
        root = tmp_path / "projects"
        for project in ("-a", "-b"):
            (root / project).mkdir(parents=True)
            (root / project / "s1.jsonl").write_text("{}\n", encoding="utf-8")
        return root

    def _ticks(
        self, archive: Path, clock: FakeClock, interval: float = 300.0
    ) -> tuple[ScopedArchiveTicks, list[str]]:
        calls: list[str] = []
        ticks = ScopedArchiveTicks(
            archive,
            full_pass=lambda: calls.append("full"),
            scoped_pass=lambda dirs: calls.append(
                "scoped " + ",".join(sorted(d.name for d in dirs))
            ),
            index_interval=interval,
            clock=clock,
        )
        return ticks, calls

    def test_a_grown_session_converts_only_its_project(self, archive: Path) -> None:
        ticks, calls = self._ticks(archive, FakeClock())
        ticks.on_change({archive / "-a" / "s1.jsonl"})
        assert calls == ["scoped -a"]

    def test_a_sub_agent_transcript_is_not_a_new_session(self, archive: Path) -> None:
        ticks, calls = self._ticks(archive, FakeClock())
        agent = archive / "-a" / "s1" / "subagents" / "agent-x.jsonl"
        agent.parent.mkdir(parents=True)
        agent.write_text("{}\n", encoding="utf-8")
        ticks.on_change({agent})
        assert calls == ["scoped -a"]

    def test_a_new_session_rewrites_the_index_at_once(self, archive: Path) -> None:
        ticks, calls = self._ticks(archive, FakeClock())
        new = archive / "-b" / "s2.jsonl"
        new.write_text("{}\n", encoding="utf-8")
        ticks.on_change({new})
        assert calls == ["full"]
        # Known from then on: its next change is an ordinary one.
        ticks.on_change({new})
        assert calls == ["full", "scoped -b"]

    def test_a_new_project_rewrites_the_index_at_once(self, archive: Path) -> None:
        ticks, calls = self._ticks(archive, FakeClock())
        (archive / "-c").mkdir()
        (archive / "-c" / "s1.jsonl").write_text("{}\n", encoding="utf-8")
        ticks.on_change({archive / "-c" / "s1.jsonl"})
        assert calls == ["full"]

    def test_a_deleted_session_rewrites_the_index_at_once(self, archive: Path) -> None:
        ticks, calls = self._ticks(archive, FakeClock())
        (archive / "-a" / "s1.jsonl").unlink()
        ticks.on_change({archive / "-a" / "s1.jsonl"})
        assert calls == ["full"]

    def test_a_change_it_cannot_scope_runs_the_full_pass(self, archive: Path) -> None:
        ticks, calls = self._ticks(archive, FakeClock())
        ticks.on_change({archive / "stray.jsonl"})
        assert calls == ["full"]

    def test_the_index_catches_up_on_a_timer_once_something_changed(
        self, archive: Path
    ) -> None:
        """At most one full pass per interval, counted from the last one,
        and none while nothing has changed since."""
        clock = FakeClock()
        ticks, calls = self._ticks(archive, clock)
        clock.advance(400)
        ticks.on_idle()
        assert calls == [], "nothing changed since the last full pass"

        ticks.on_change({archive / "-a" / "s1.jsonl"})
        assert calls == ["full"], "overdue: the change gets the full pass"
        ticks.on_change({archive / "-a" / "s1.jsonl"})
        clock.advance(100)
        ticks.on_idle()
        assert calls == ["full", "scoped -a"], "not due yet"
        clock.advance(200)
        ticks.on_idle()
        ticks.on_idle()
        assert calls == ["full", "scoped -a", "full"]

    def test_the_timer_is_kept_under_continuous_activity(self, archive: Path) -> None:
        """With changes pending on every poll the engine never idles, so
        an overdue change runs the full pass itself (CodeRabbit, #446)."""
        clock = FakeClock()
        ticks, calls = self._ticks(archive, clock)
        for _ in range(4):
            clock.advance(120)
            ticks.on_change({archive / "-a" / "s1.jsonl"})
        assert calls == ["scoped -a", "scoped -a", "full", "scoped -a"]

    def test_a_session_made_during_the_full_pass_is_still_new(
        self, archive: Path
    ) -> None:
        """The session list is taken before the full pass, so one written
        while it ran (and maybe missed by it) brings the next full pass."""
        new = archive / "-b" / "s2.jsonl"
        calls: list[str] = []

        def full_pass() -> None:
            calls.append("full")
            new.write_text("{}\n", encoding="utf-8")

        ticks = ScopedArchiveTicks(
            archive,
            full_pass=full_pass,
            scoped_pass=lambda dirs: calls.append("scoped"),
            clock=FakeClock(),
        )
        (archive / "-a" / "s3.jsonl").write_text("{}\n", encoding="utf-8")
        ticks.on_change({archive / "-a" / "s3.jsonl"})
        ticks.on_change({new})
        assert calls == ["full", "full"]

    def test_a_session_file_follows_the_platforms_case_rule(
        self, archive: Path
    ) -> None:
        """As the walk and the converter's discovery do: ``UP.JSONL`` is a
        new session on Windows, and not a transcript on POSIX."""
        ticks, calls = self._ticks(archive, FakeClock())
        upper = archive / "-a" / "UP.JSONL"
        upper.write_text("{}\n", encoding="utf-8")
        ticks.on_change({upper})
        expected = "full" if fnmatch.fnmatch("UP.JSONL", "*.jsonl") else "scoped -a"
        assert calls == [expected]

    def test_the_interval_runs_from_the_end_of_the_catch_up(
        self, archive: Path
    ) -> None:
        """Built before the catch-up, so that pass's session list is the
        one taken before it; a long catch-up does not make the first tick
        overdue."""
        clock = FakeClock()
        ticks, calls = self._ticks(archive, clock)
        clock.advance(400)  # the catch-up
        ticks.full_pass_finished()
        ticks.on_change({archive / "-a" / "s1.jsonl"})
        assert calls == ["scoped -a"]

    def test_an_interval_of_zero_rewrites_the_index_on_every_change(
        self, archive: Path
    ) -> None:
        ticks, calls = self._ticks(archive, FakeClock(), interval=0)
        ticks.on_change({archive / "-a" / "s1.jsonl"})
        assert calls == ["full"]


class TestIdleHook:
    def test_it_runs_only_when_nothing_is_pending(self, project: Path) -> None:
        clock = FakeClock()
        idle: list[float] = []
        engine = WatchEngine(
            [project],
            lambda _changed: None,
            clock=clock,
            on_idle=lambda: idle.append(clock()),
        )
        engine.prime()
        engine.tick()
        assert len(idle) == 1

        append(project / "s1.jsonl")
        engine.tick()  # a change is pending: the idle work waits
        assert len(idle) == 1
        clock.settle()
        engine.tick()  # delivered
        assert len(idle) == 1
        engine.tick()
        assert len(idle) == 2

    def test_its_failure_is_reported_like_a_conversions(self, project: Path) -> None:
        seen: list[BaseException] = []

        def boom() -> None:
            raise RuntimeError("index pass failed")

        engine = WatchEngine(
            [project],
            lambda _changed: None,
            clock=FakeClock(),
            on_idle=boom,
            on_error=seen.append,
        )
        engine.prime()
        engine.tick()
        assert [str(e) for e in seen] == ["index pass failed"]
        assert engine.stats.errors == 1
