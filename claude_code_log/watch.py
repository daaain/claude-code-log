"""Watch a project's transcripts and re-convert as they grow.

The engine is deliberately small and knows nothing about HTTP, the CLI,
or rendering. It answers one question on a timer — *might something have
changed?* — debounces the answer, and calls a callback. Everything else
is the callback's problem.

That division is the point. The watcher's scan is a cheap trigger, not a
source of truth: a false positive costs one no-op conversion (~0.2s on a
warm cache), while the conversion itself already knows precisely what is
stale. Duplicating the cache's freshness semantics out here would mean
two implementations that could disagree, and the cache is the one that
gets it right — since migration 011 it compares size as well as mtime,
so it no longer misses an append that lands inside the mtime tolerance.

Why polling rather than inotify/FSEvents: no dependency, works on network
filesystems, and at watch scope (one project, a few dozen files) a scan
is one `scandir` per directory. The latency floor that matters is the
conversion's, not the detector's.

Polling runs at two speeds, because the whole archive is a different
matter: `watch --all-projects` and `serve --watch` walk ~2,000
directories, ~0.1 s a walk, which at four polls a second kept ~40% of a
core busy while nothing happened. So a full walk runs only as often as
its own cost allows (`FULL_SCAN_BUDGET` of a core, at least every
`MAX_FULL_SCAN_INTERVAL`), and the polls between walks re-stat just the
files that changed in the last `HOT_FOR`: the sessions in use. A small
tree walks in about a millisecond, so it is still walked on every poll.
What waits for a walk is a file nothing has written lately: a new
session or sub-agent file, or a session waking after a quiet spell.

Testability comes from injecting the clock and from splitting "poll"
(`tick`) from "wait" (`run`). Unit tests call `tick()` by hand against a
fake clock and never sleep; a watcher tested with real timing is a
flaky-test generator.
"""

from __future__ import annotations

import fnmatch
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

# One poll every half second. Longer than the debounce quiet period, so
# the poll rate decides latency: a change surfaces 0.5-1 s after it lands.
# Between full walks a poll stats only the hot files, so it costs next to
# nothing; the interval is about wake-ups, which cost battery on their own.
DEFAULT_POLL_INTERVAL = 0.5

# A full walk runs as often as keeps it within this share of one core: a
# walk taking 0.1 s runs every 5 s, one taking a millisecond on every poll.
FULL_SCAN_BUDGET = 0.02

# ...but at least this often, however long it takes, so that a new session
# in a huge archive is never left unseen for minutes.
MAX_FULL_SCAN_INTERVAL = 30.0

# A file that changed within this long is polled between walks. Long enough
# to cover a user reading a reply before typing the next prompt; the hot set
# stays the sessions in use, a few dozen stats at most.
HOT_FOR = 600.0

# Claude Code appends several entries per turn, each landing within a
# second or so of the last. Without a quiet period every one of them
# would trigger its own conversion, and most of a turn would be spent
# rendering states nobody sees.
DEFAULT_QUIET_PERIOD = 0.3

# ...but a long unbroken stream of appends must still surface. This caps
# how long a change can sit undelivered while its neighbours keep
# resetting the quiet period.
DEFAULT_MAX_LATENCY = 2.0

# Files whose content feeds a render. Agent sidecars are included because
# spawn discovery reads them, and one can appear without the trunk
# transcript being touched at all (#213).
WATCHED_GLOBS = ("**/*.jsonl", "**/agent-*.meta.json")

# The watcher writes generated output into the tree it is watching, and
# atomic writes leave a `.name.pid.tmp` file there for an instant. Seeing
# our own output as a change would make the loop feed itself forever.
IGNORED_PREFIXES = (".",)

# Directories that never hold a watched file, so the walk does not list
# them: Claude Code's own `tool-results` (large tool outputs) and `memory`
# (auto-memory notes), and this tool's `assets` and `images` output. On a
# real archive they were 600 of the 2,000 directories each walk listed.
# Matched by name, never for a root or a root's own children: under an
# archive root those are projects, which can have any name (a one-project
# root then lists its own `assets` and `memory`, which costs nothing).
PRUNED_DIRS = frozenset({"tool-results", "memory", "assets", "images"})


FileStamp = tuple[int, int]
"""(size, mtime_ns) — the pair a change has to preserve to go unnoticed."""


_WATCHED_NAMES = tuple(pattern.rsplit("/", 1)[-1] for pattern in WATCHED_GLOBS)


def _is_watched_name(name: str) -> bool:
    # `fnmatch.fnmatch`, not `fnmatchcase`: it normalises case the way the
    # platform does (insensitive on Windows, sensitive on POSIX), which is
    # also `Path.glob`'s rule -- and the converter discovers sessions with
    # `Path.glob("*.jsonl")`, so a session it renders must also wake the
    # watcher. Verified: `UP.JSONL` was rendered and never watched.
    return not name.startswith(IGNORED_PREFIXES) and any(
        fnmatch.fnmatch(name, pattern) for pattern in _WATCHED_NAMES
    )


def scan(roots: Iterable[Path]) -> dict[Path, FileStamp]:
    """Stamp every watched file under `roots`.

    Missing files are simply absent from the result, which makes deletion
    a change like any other. A file that vanishes mid-scan is skipped
    rather than raising: the next tick will see the settled state.

    One ``os.scandir`` walk rather than a ``glob`` per pattern plus a
    ``stat`` per hit: the directory listing already carries size and
    mtime on Windows, so ``DirEntry.stat`` costs nothing there, whereas
    ``Path.stat`` is a syscall per file. On a 332-project / 1,896-file
    archive the glob form took 0.4–0.9 s per poll — polled four times a
    second, the watch thread never slept — and this form returned the
    identical dict 4–7× faster. Symlinked directories are not followed,
    which is the one place this differs from ``glob("**")``; nothing in
    a transcript tree is a symlink, and not following rules out a loop.
    """
    stamps: dict[Path, FileStamp] = {}
    # A root's own children are never pruned: under an archive root they
    # are projects, and a project can have any name.
    pending = [(os.fspath(root), True) for root in roots]
    while pending:
        directory, is_root = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if is_root or entry.name not in PRUNED_DIRS:
                                pending.append((entry.path, False))
                            continue
                        if not _is_watched_name(entry.name):
                            continue
                        # Follow a symlinked file, as `Path.stat` did: the
                        # stamp has to be the target's, or appends to it go
                        # unnoticed. Still free on Windows for anything
                        # that is not a reparse point.
                        st = entry.stat()
                    except OSError:
                        continue
                    stamps[Path(entry.path)] = (st.st_size, st.st_mtime_ns)
        except OSError:
            continue
    return stamps


def changed_project_dirs(
    changed: Iterable[Path], projects_root: Path
) -> Optional[set[Path]]:
    """Map changed files to the project directories that own them.

    A project is an immediate child of ``projects_root``; anything deeper
    — an agent sidecar, a ``subagents/`` transcript — belongs to the
    child it sits under. The result is what an archive-wide watcher
    hands to ``process_projects_hierarchy(only_projects=...)`` so a tick
    converts the projects that changed instead of planning the whole
    archive (work/watch-live-sessions.md).

    Returns ``None`` when any path cannot be scoped that way — outside
    the root entirely, or a file sitting at the archive root with no
    project directory to own it. The caller should fall back to an
    unscoped pass rather than risk dropping a change; scoping is an
    optimisation, not a filter.

    The dirs are *derived*, not checked against the filesystem: one may
    have been deleted since the change was seen, and the scoped pass
    treats a vanished project as a no-op.
    """
    dirs: set[Path] = set()
    for path in changed:
        try:
            rel = path.relative_to(projects_root)
        except ValueError:
            return None
        if len(rel.parts) < 2:
            return None
        dirs.add(projects_root / rel.parts[0])
    return dirs


@dataclass
class WatchStats:
    """Counters worth surfacing when someone asks why nothing happened."""

    polls: int = 0
    walks: int = 0  # polls that walked the whole tree; the rest stat hot files
    changes_seen: int = 0
    conversions: int = 0
    errors: int = 0


@dataclass
class _Pending:
    paths: set[Path] = field(default_factory=set[Path])
    first_seen: float = 0.0
    last_seen: float = 0.0


# How long an archive watch lets the index, search and recent pages' full
# pass wait once something has changed (``--index-interval``).
DEFAULT_INDEX_INTERVAL = 300.0


class ScopedArchiveTicks:
    """What an archive-wide watch converts on each tick.

    ``watch --all-projects`` and ``serve --watch`` used to answer every
    change with a full hierarchy pass: every project planned, the index,
    search and recent pages rewritten, the search index caught up. On a
    real 113-project archive that floor was 0.35 s of a 1.2 s tick, and
    the rest is the project that changed. So a tick converts only the
    projects that own the changed files (``scoped_pass``, with
    ``changed_project_dirs``), and the full pass (``full_pass``) runs:

    - at once when the shape of the archive changes: a session transcript
      (``<project>/<session>.jsonl``) added or removed, or a change it
      cannot attribute to a project; a sub-agent's transcript belongs to
      its session and is not a new one;
    - otherwise once ``index_interval`` seconds have passed since the last
      full pass, if anything changed since (``on_idle``, which the engine
      calls when nothing is pending).

    ``index_interval <= 0`` runs the full pass on every change, as before.
    The caller runs the first full pass (the catch-up before the loop)
    itself, after building this, and says so (``full_pass_finished``).
    """

    def __init__(
        self,
        root: Path,
        *,
        full_pass: Callable[[], None],
        scoped_pass: Callable[[set[Path]], None],
        index_interval: float = DEFAULT_INDEX_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.root = root
        self.full_pass = full_pass
        self.scoped_pass = scoped_pass
        self.index_interval = index_interval
        self._clock = clock
        self._last_full = clock()
        self._dirty = False
        self._sessions = self._session_files()

    def _session_files(self) -> set[Path]:
        # `Path.glob` follows the platform's case rule, as the converter's
        # discovery does; `_reshapes_the_archive` matches it with fnmatch.
        return set(self.root.glob("*/*.jsonl"))

    def _reshapes_the_archive(self, changed: Iterable[Path]) -> bool:
        for path in changed:
            if path.parent.parent != self.root or not fnmatch.fnmatch(
                path.name, "*.jsonl"
            ):
                continue  # not a session transcript
            if path.exists() != (path in self._sessions):
                return True
        return False

    def on_change(self, changed: set[Path]) -> None:
        dirs = (
            changed_project_dirs(changed, self.root)
            if self.index_interval > 0
            else None
        )
        # Overdue: the full pass covers this change too. Checked here as well
        # as in on_idle, because under continuous activity the engine never
        # has a quiet poll to call that from.
        if (
            dirs is None
            or self._reshapes_the_archive(changed)
            or self._clock() - self._last_full >= self.index_interval
        ):
            self._run_full_pass()
            return
        if dirs:
            self.scoped_pass(dirs)
            self._dirty = True

    def full_pass_finished(self) -> None:
        """The caller's own full pass (the catch-up before the loop) has
        just finished: the interval runs from now. The session list stays
        the one taken when this was built, before that pass."""
        self._last_full = self._clock()
        self._dirty = False

    def on_idle(self) -> bool:
        """Run the full pass if it is due; True if it ran."""
        if self._dirty and self._clock() - self._last_full >= self.index_interval:
            self._run_full_pass()
            return True
        return False

    def _run_full_pass(self) -> None:
        # The session list the pass is about to index, taken before it: a
        # session written while it runs, which it may have missed, stays
        # new and brings the next full pass.
        sessions = self._session_files()
        self.full_pass()
        self._last_full = self._clock()
        self._dirty = False
        self._sessions = sessions


class WatchEngine:
    """Poll `roots`, debounce, and call `on_change` with the changed paths.

    `on_change` receives the set of paths that changed since the last
    delivery. It is called on the engine's own thread, one call at a
    time — never concurrently with itself — so it does not need to be
    reentrant, and a slow conversion simply delays the next poll rather
    than piling up.
    """

    def __init__(
        self,
        roots: Iterable[Path],
        on_change: Callable[[set[Path]], None],
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        quiet_period: float = DEFAULT_QUIET_PERIOD,
        max_latency: float = DEFAULT_MAX_LATENCY,
        clock: Callable[[], float] = time.monotonic,
        on_error: Optional[Callable[[BaseException], None]] = None,
        on_idle: Optional[Callable[[], object]] = None,
    ) -> None:
        self.roots = [Path(r) for r in roots]
        self.on_change = on_change
        self.poll_interval = poll_interval
        self.quiet_period = quiet_period
        self.max_latency = max_latency
        self._clock = clock
        self._on_error = on_error
        self._on_idle = on_idle
        self.stats = WatchStats()
        self._stamps: dict[Path, FileStamp] = {}
        # Hot files, each with the engine time of its last change.
        self._hot: dict[Path, float] = {}
        self._next_walk = 0.0
        self._pending = _Pending()
        self._primed = False

    # ---- state ----------------------------------------------------------

    def prime(self) -> None:
        """Adopt the current tree as the baseline, without firing.

        Called once before the loop so an existing archive isn't reported
        as one enormous change on the first tick. Files written within
        `HOT_FOR` start hot (by mtime, which is wall-clock time; the
        engine's clock need not be).
        """
        self._stamps = self._walk()
        now = self._clock()
        recent_ns = (time.time() - HOT_FOR) * 1e9
        self._hot = {
            path: now
            for path, (_size, mtime_ns) in self._stamps.items()
            if mtime_ns >= recent_ns
        }
        self._primed = True

    def _walk(self) -> dict[Path, FileStamp]:
        """Walk the whole tree, and schedule the next walk by its cost."""
        started = self._clock()
        stamps = scan(self.roots)
        finished = self._clock()
        self.stats.walks += 1
        self._next_walk = finished + min(
            (finished - started) / FULL_SCAN_BUDGET, MAX_FULL_SCAN_INTERVAL
        )
        return stamps

    def _poll_hot(self) -> set[Path]:
        """Re-stamp the hot files alone; returns those that changed."""
        changed: set[Path] = set()
        for path in self._hot:
            try:
                # Follows a symlink, as the walk's `DirEntry.stat` does.
                st = os.stat(path)
            except OSError:
                if self._stamps.pop(path, None) is not None:
                    changed.add(path)  # deleted
                continue
            stamp = (st.st_size, st.st_mtime_ns)
            if self._stamps.get(path) != stamp:
                self._stamps[path] = stamp
                changed.add(path)
        return changed

    @property
    def pending_paths(self) -> frozenset[Path]:
        return frozenset(self._pending.paths)

    # ---- the unit of work -----------------------------------------------

    def tick(self) -> Optional[set[Path]]:
        """Poll once. Returns the delivered paths, or None if nothing fired.

        Separating "poll" from "wait" is what makes this testable: tests
        drive `tick()` against a fake clock and never sleep.
        """
        if not self._primed:
            self.prime()

        self.stats.polls += 1
        now = self._clock()

        if now >= self._next_walk:
            stamps = self._walk()
            changed = {
                path
                for path, stamp in stamps.items()
                if self._stamps.get(path) != stamp
            }
            changed |= set(self._stamps) - set(stamps)  # deletions
            self._stamps = stamps
        else:
            changed = self._poll_hot()
        for path in changed:
            self._hot[path] = now
        self._hot = {
            path: at
            for path, at in self._hot.items()
            if now - at <= HOT_FOR and path in self._stamps
        }

        if changed:
            self.stats.changes_seen += len(changed)
            if not self._pending.paths:
                self._pending.first_seen = now
            self._pending.paths |= changed
            self._pending.last_seen = now

        if not self._pending.paths:
            if self._on_idle is not None:
                # Work that waits for a quiet moment (an archive watch's
                # timed index pass): never while a change is pending, so
                # it can't hold a conversion back.
                self._guarded(self._on_idle)
            return None

        quiet_enough = now - self._pending.last_seen >= self.quiet_period
        waited_long_enough = now - self._pending.first_seen >= self.max_latency
        if not (quiet_enough or waited_long_enough):
            return None

        delivered = self._pending.paths
        self._pending = _Pending()
        self.stats.conversions += 1
        self._guarded(lambda: self.on_change(set(delivered)))
        return set(delivered)

    def _guarded(self, work: Callable[[], object]) -> None:
        """Run a callback, reporting rather than raising its failure."""
        try:
            work()
        except (KeyboardInterrupt, SystemExit):
            # Asking the watch to stop is not a conversion failing. The
            # `watch` command runs this loop on the main thread, so a
            # Ctrl+C lands wherever the thread is — on an active project
            # that is usually inside the conversion rather than the sleep
            # below — and swallowing it here would leave the operator
            # pressing Ctrl+C until one happened to hit `stop.wait`.
            raise
        except BaseException as exc:  # noqa: BLE001 - reported, never fatal
            # One bad conversion must not end the watch. A transcript can
            # be mid-write, a disk can fill, a plugin can throw; the next
            # tick usually succeeds, and a dead watcher is worse than a
            # skipped render.
            self.stats.errors += 1
            if self._on_error is None:
                raise
            self._on_error(exc)

    # ---- the loop -------------------------------------------------------

    def run(self, stop: Optional[threading.Event] = None) -> None:
        """Tick until `stop` is set (or forever).

        Primes only if the caller hasn't. Priming unconditionally here
        would make the baseline moment depend on when this thread got
        scheduled, so a change landing between `run_in_thread` returning
        and this line would be absorbed into the baseline and never
        reported. Callers that care — anything that starts the watch and
        then does something observable — should `prime()` first.
        """
        stop = stop or threading.Event()
        if not self._primed:
            self.prime()
        while not stop.is_set():
            self.tick()
            # Event.wait doubles as the sleep so a stop is instant rather
            # than up to one poll interval late.
            if stop.wait(self.poll_interval):
                break

    def run_in_thread(self, stop: threading.Event) -> threading.Thread:
        """Start `run` on a daemon thread and return it."""
        thread = threading.Thread(
            target=self.run, args=(stop,), name="claude-code-log-watch", daemon=True
        )
        thread.start()
        return thread
