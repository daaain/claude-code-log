"""Pytest configuration and shared fixtures."""

import os
import shutil
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generator, Iterator, Optional

import pytest

if TYPE_CHECKING:
    from _pytest.config import Config
    from claude_code_log.cache import CacheManager

from test.host_env import scrub_host_settings
from test.snapshot_serializers import (
    NormalisedHTMLSerializer,
    NormalisedMarkdownSerializer,
)

# ========== Host settings stay out of the run ==========
# Before anything imports claude_code_log: some settings are read at import
# time. Nothing imported above may import it. See test/host_env.py.
_SCRUBBED_HOST_SETTINGS = scrub_host_settings()


def pytest_report_header() -> Optional[str]:
    if not _SCRUBBED_HOST_SETTINGS:
        return None
    return "host settings removed for the run: " + ", ".join(_SCRUBBED_HOST_SETTINGS)


# ========== Guard: --snapshot-update must not run under xdist parallelism ==========
# syrupy and pytest-xdist race on the shared ``.ambr`` files when snapshots are
# updated with more than one worker, on two observed occasions. One raced update
# silently TRUNCATED ~6000 lines, leaving a structurally-broken file that still
# passed on the next read — a confirmed corruption. Separately, a parallel update
# with a stale ``__pycache__`` made an *untouched* fixture appear to regenerate
# with markup it had never carried; that one's mechanism was never pinned down,
# but it did not survive a serial re-run with purged bytecode.
# ``pyproject.toml`` defaults to ``-n auto --dist=worksteal``, so the unsafe
# combination is the DEFAULT unless this guard stops it. The fix is always to
# regenerate serially with ``-n0``. See CONTRIBUTING.md.


def _snapshot_update_xdist_conflict(
    *, is_worker: bool, update_snapshots: bool, workers: int
) -> Optional[str]:
    """Return an error message if this is an unsafe ``--snapshot-update`` ×
    xdist-parallel combination, else ``None``.

    Pure and side-effect-free so the decision is unit-testable in isolation;
    :func:`pytest_configure` wraps it. Only the xdist *controller* gates
    (``is_worker`` False): a single worker (``workers <= 1``) or ``-n0``
    (``workers == 0``) writes serially and is safe, and a parallel run that
    is *not* updating snapshots (``update_snapshots`` False) never writes.
    """
    if is_worker or not update_snapshots or workers <= 1:
        return None
    return (
        f"Refusing to run --snapshot-update under pytest-xdist with {workers} "
        "workers: parallel writes to the shared .ambr snapshot files race and "
        "can silently truncate snapshot content (one observed run dropped "
        "~6000 lines), leaving a broken file that still passes on the next "
        "read. Regenerate serially instead:\n\n"
        "    uv run pytest <targets> -n0 --snapshot-update\n"
    )


def pytest_configure(config: "Config") -> None:
    """Fail fast on an unsafe ``--snapshot-update`` × parallel-xdist run.

    Runs in the controller before workers spawn, so a bad invocation aborts
    with a clear message rather than corrupting ``.ambr`` files.
    """
    message = _snapshot_update_xdist_conflict(
        is_worker=hasattr(config, "workerinput"),
        update_snapshots=bool(getattr(config.option, "update_snapshots", False)),
        workers=getattr(config.option, "numprocesses", None) or 0,
    )
    if message:
        raise pytest.UsageError(message)


# ========== Guard: tests leave test/test_data/ as they found it ==========
# A test that converts a fixture in place writes its page, and the timeline's
# assets/, beside the fixture, in the source tree. Copy the fixture into
# tmp_path instead. The controller lists the tree before and after the run and
# fails the run if anything appeared.

_TEST_DATA_DIR = Path(__file__).parent / "test_data"
_FIXTURE_TREE_KEY = pytest.StashKey[frozenset[str]]()


def _fixture_tree() -> frozenset[str]:
    return frozenset(
        path.relative_to(_TEST_DATA_DIR).as_posix()
        for path in _TEST_DATA_DIR.rglob("*")
        if "__pycache__" not in path.parts
    )


def pytest_sessionstart(session: pytest.Session) -> None:
    if not hasattr(session.config, "workerinput"):
        session.config.stash[_FIXTURE_TREE_KEY] = _fixture_tree()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    before = session.config.stash.get(_FIXTURE_TREE_KEY, None)
    if before is None:
        return
    added = sorted(_fixture_tree() - before)
    if not added:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.ensure_newline()
        reporter.write_line(
            "test/test_data/ gained files during the run (a test wrote into "
            "the fixture tree; copy the fixture into tmp_path instead): "
            + ", ".join(added[:10])
            + (" …" if len(added) > 10 else ""),
            red=True,
        )
    if session.exitstatus == 0:
        session.exitstatus = 1


# ========== Collection cost control ==========
# Browser test modules import `playwright` and TUI modules import `textual`
# at module top level. pytest imports every test module during collection and
# only *then* applies `-m` marker deselection — so a plain unit run
# (`-m "not (tui or browser)"`) still pays to import playwright + textual for
# nothing. On Windows that tax is paid PER xdist worker, because workers spawn
# fresh interpreters and re-import the world (Linux forks instead). Skipping
# those modules at collection time when their marker can't be selected keeps the
# heavy deps out of unit collection entirely. See work/xdist-import-cost.md.


def pytest_ignore_collect(collection_path: Path, config: "Config") -> Optional[bool]:
    """Don't import browser/TUI test modules when their marker is excluded.

    Uses pytest's own marker-expression evaluator so the decision exactly
    tracks the active ``-m`` filter (no string-matching heuristics).
    Returns ``True`` to skip a module, ``None`` to defer to default behaviour.
    """
    markexpr: str = config.getoption("markexpr") or ""
    if not markexpr:
        return None  # no -m filter -> collect everything as usual

    # Filename coupling: we can't read a module's markers without importing it
    # (the very cost we're avoiding), so the heavy-dep modules are identified by
    # naming convention. A browser/TUI-marked test in a differently-named file
    # (e.g. test_index_timezone.py carries @pytest.mark.browser tests) is NOT
    # skipped here — still correct (it's deselected on unit runs anyway), just
    # not optimised. If such a file ever grows a *top-level* playwright/textual
    # import, rename it to *_browser.py / test_tui_* so this hook catches it.
    name = collection_path.name
    if name.endswith("_browser.py"):
        # What a test in such a module may carry: some run in other engines.
        marker_sets = ({"browser"}, {"browser", "engines"})
    elif name == "test_tui.py" or name.startswith("test_tui_"):
        marker_sets = ({"tui"},)
    else:
        return None

    from _pytest.mark.expression import Expression

    try:
        expr = Expression.compile(markexpr)
    except Exception:
        return None  # malformed expression: let pytest handle/report it

    def selects(markers: set[str]) -> bool:
        def has_marker(tag: str, /, **_kwargs: "str | int | bool | None") -> bool:
            # Signature matches pytest's ExpressionMatcher protocol.
            return tag in markers

        return expr.evaluate(has_marker)

    # If no test bearing these markers could be selected, the whole module
    # is dead weight for this run -> skip importing it.
    if not any(selects(markers) for markers in marker_sets):
        return True
    return None


@pytest.fixture(autouse=True)
def _fresh_image_store() -> Any:
    """Each test starts as a fresh process does: no image bytes held from
    an earlier test's parse, and no earlier test's cache to read them from
    (`image_store`)."""
    from claude_code_log import image_store

    image_store.reset()
    yield
    image_store.reset()


# ========== Cache isolation: every test gets its own cache database ==========
# A CacheManager built without a db_path, and a conversion run without
# CLAUDE_CODE_LOG_CACHE_PATH, put the cache at
# `<projects_dir>/claude-code-log-cache.db`. A test whose project sits directly
# in the system temp dir (`tempfile.TemporaryDirectory()`) therefore shares
# `<tmp>/claude-code-log-cache.db` with every other such test, every run and
# every checkout on the machine. Two things break: the file outlives the run
# and keeps whatever schema the last code to open it migrated it to, so a
# checkout with an older migration chain fails on columns it does not know;
# and on a fresh temp dir several xdist workers run the migrations on the
# same new file at once (`UNIQUE constraint failed: _schema_version.version`).
#
# So every test starts with CLAUDE_CODE_LOG_CACHE_PATH pointing at a file of
# its own. The directory is a fresh one beside the test's `tmp_path`, not
# inside it, so what a test finds in `tmp_path` is only what it put there.
# Subprocesses and render workers inherit the variable. A test that sets the
# variable itself overrides this one; a test about the default location takes
# `@pytest.mark.default_cache_path`, which unsets it instead.
#
# A fixture wider than a test (module, session) is set up before this one and
# sees the variable as the run started, normally unset: it resolves the
# default location, under its own temp dir. A test that looks that cache up
# again must resolve the same path, with the marker
# (test_minimal_pages_browser.py) or an explicit db_path.
#
# It holds a MonkeyPatch of its own rather than requesting `monkeypatch`: an
# autouse fixture that requests it sets it up before the xunit
# `setup_method` fixture, so the test's patches would be undone only after
# `teardown_method` ran, and a `teardown_method` that relies on them being
# gone fails (test_commit_linkifier.py's, for one).


@pytest.fixture(autouse=True)
def _isolated_cache_path(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[None, None, None]:
    """Point CLAUDE_CODE_LOG_CACHE_PATH at a cache database for this test only."""
    with pytest.MonkeyPatch.context() as mp:
        if request.node.get_closest_marker("default_cache_path"):
            mp.delenv("CLAUDE_CODE_LOG_CACHE_PATH", raising=False)
        else:
            cache_dir = tmp_path_factory.mktemp("cache")
            mp.setenv(
                "CLAUDE_CODE_LOG_CACHE_PATH",
                str(cache_dir / "claude-code-log-cache.db"),
            )
        yield


# ========== Cache Test Fixtures ==========
# These fixtures use explicit db_path for true test isolation,
# enabling parallel test execution without database conflicts.


@pytest.fixture
def isolated_cache_dir(tmp_path: Path) -> Path:
    """Create an isolated project directory with explicit db_path.

    This fixture ensures each test gets its own SQLite database,
    enabling full parallel execution with pytest-xdist.
    """
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    return project_dir


@pytest.fixture
def isolated_db_path(tmp_path: Path) -> Path:
    """Return an isolated database path for cache tests."""
    return tmp_path / "test-cache.db"


@pytest.fixture
def isolated_cache_manager(
    isolated_cache_dir: Path, isolated_db_path: Path
) -> Generator["CacheManager", None, None]:
    """Create a CacheManager with explicit db_path for test isolation.

    This fixture is preferred over the older temp_project_dir pattern
    as it guarantees database isolation for parallel test execution.
    """
    from claude_code_log.cache import CacheManager

    yield CacheManager(isolated_cache_dir, "1.0.0-test", db_path=isolated_db_path)


def run_in_both_themes(*renderers: str) -> Any:
    """An autouse fixture that runs every test in its module once per theme.

    Assign it in a module (``theme = run_in_both_themes("convert_jsonl_to")``):
    each name in *renderers* is rebound, for that module only, to the real
    function with ``theme=`` given explicitly, as ``--theme`` passes it, so a
    worker process the render spawns receives it as well. A call that passes
    ``theme=`` itself still wins. The fixture's value is the theme, for tests
    that want it.

    For tests that compare two routes to the same output (memoized against
    plain, streamed against whole, parallel against serial): that claim
    holds in each theme, and the minimal theme takes paths of its own.
    """
    import functools

    from claude_code_log.utils import THEMES

    @pytest.fixture(autouse=True, params=THEMES)
    def theme(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
        for name in renderers:
            renderer = getattr(request.module, name)
            monkeypatch.setattr(
                request.module,
                name,
                functools.partial(renderer, theme=request.param),
            )
        return request.param

    return theme


@pytest.fixture
def windows_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sharing-violation retry budget Windows gets, at a test's pace.

    ``retry_on_sharing_violation`` tries once off Windows; tests that
    simulate a refused replace (PermissionError) need its Windows budget.
    """
    monkeypatch.setattr("claude_code_log.utils._SHARING_RETRY_ATTEMPTS", 10)
    monkeypatch.setattr("claude_code_log.utils._SHARING_RETRY_BACKOFF_S", 0.001)


@pytest.fixture
def test_data_dir() -> Path:
    """Return path to test data directory."""
    return Path(__file__).parent / "test_data"


@pytest.fixture
def html_snapshot(snapshot):
    """Snapshot fixture with HTML normalisation for regression testing."""
    return snapshot.use_extension(NormalisedHTMLSerializer)


@pytest.fixture
def markdown_snapshot(snapshot):
    """Snapshot fixture with Markdown normalisation for regression testing."""
    return snapshot.use_extension(NormalisedMarkdownSerializer)


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    """Configure browser context for tests."""
    return {
        **browser_context_args,
        "viewport": {"width": 1280, "height": 720},
        "ignore_https_errors": True,
    }


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args):
    """Configure browser launch arguments.

    RenderDocument is off. With it, Chromium gives a navigation a new
    document host, and under load a ``file://`` page's localStorage write
    can be lost across it: the reloaded or linked page reads the value from
    before the write, and so does every other page from then on. With 8
    busy cores, 16 of 30 reloads after the theme toggle lost the choice from
    disk, none of 30 when served, and none of 30 from disk with the feature
    off. ``test_minimal_pages_browser``'s from-disk theme tests failed this
    way about one xdist run in three.
    """
    return {
        **browser_type_launch_args,
        "headless": True,  # Set to False for debugging
        "slow_mo": 0,  # Add delay for debugging
        "args": [
            *browser_type_launch_args.get("args", []),
            "--disable-features=RenderDocument",
        ],
    }


@pytest.fixture(scope="session")
def _browser_user_data_dir(worker_id):
    """Create a per-worker directory for browser user data (enables HTTP caching).

    Uses a fixed directory in the project that persists across test runs.
    (It was introduced to keep vis-timeline cached from its CDN; the library
    is a local sidecar now, issue #278.)
    Each xdist worker gets its own subdirectory to avoid Chromium lock conflicts.
    What pages stored in an earlier run is cleared (`clear_stored_page_data`).
    """
    # Use a fixed cache directory that persists across runs
    cache_base = Path(__file__).parent.parent / ".playwright_cache"
    # Each worker needs its own user data dir to avoid Chromium lock conflicts
    # worker_id is "master" for non-xdist runs, or "gw0", "gw1", etc. for xdist
    worker_dir = cache_base / worker_id
    worker_dir.mkdir(parents=True, exist_ok=True)
    clear_stored_page_data(worker_dir)
    return worker_dir


#: What a Chromium profile keeps of the pages it opened, as against its
#: HTTP cache.
_STORED_PAGE_DATA = ("Local Storage", "Session Storage", "IndexedDB")


def clear_stored_page_data(user_data_dir: Path) -> None:
    """Delete the page storage an earlier run left in a browser profile.

    The profile outlives the run, and every ``file://`` page shares one
    ``localStorage``, so a choice stored by a test that was interrupted (a
    theme, a branch mode, a fold depth) is read by the next run's tests on
    the same worker. Seven minimal-theme tests failed that way, on one
    worker of sixteen, until the profile was deleted.
    """
    for name in _STORED_PAGE_DATA:
        shutil.rmtree(user_data_dir / "Default" / name, ignore_errors=True)


#: Set where the engines must be there (CI's `engines` job), so that one
#: that isn't fails the test instead of skipping it.
REQUIRE_ENGINES_ENV = "REQUIRE_BROWSER_ENGINES"


@contextmanager
def launch_engine(playwright: Any, engine: str) -> Iterator[Any]:
    """A browser of the ``engine`` named, for a test marked ``engines``.

    Skips the test where the engine isn't installed, unless
    ``REQUIRE_BROWSER_ENGINES`` is set.
    """
    try:
        browser = getattr(playwright, engine).launch()
    except Exception as exc:
        if os.environ.get(REQUIRE_ENGINES_ENV):
            raise
        pytest.skip(f"{engine} not available: {exc}")
    try:
        yield browser
    finally:
        browser.close()


@pytest.fixture(scope="session")
def _browser_expect_timeout():
    """Give web-first assertions room for a starved CI machine.

    Playwright's default is 5 s, which is a budget for *the page*, not for
    the machine — and browser tests run under ``-n auto``, so a 4-core
    Windows runner hosts four Chromiums at once. A confirmed failure there
    (``test_search_unfolds_matches_in_folded_subtrees``, Windows/3.13,
    green on 3.11 in the same matrix) had Playwright resolving its locator
    only three times inside the five seconds — ~1.6 s per poll — so the
    assertion expired while the page was still catching up rather than
    because anything was wrong with it. Raising the ceiling costs nothing
    on a passing run: an assertion that will pass still returns as soon as
    it does.
    """
    from playwright.sync_api import expect

    expect.set_options(timeout=20_000)


@pytest.fixture(scope="session")
def _persistent_context(
    playwright,
    browser_type_launch_args,
    _browser_user_data_dir,
    _browser_expect_timeout,
):
    """Create a persistent browser context that shares HTTP cache across tests.

    Introduced to cache vis-timeline from its CDN, which the timeline no longer
    uses (issue #278); tests still share this one context, and its
    ``file://`` localStorage, so they clear what they rely on.
    """
    browser_type = playwright.chromium
    context = browser_type.launch_persistent_context(
        _browser_user_data_dir,
        **{
            **browser_type_launch_args,
            "viewport": {"width": 1280, "height": 720},
            "ignore_https_errors": True,
        },
    )
    yield context
    context.close()


@pytest.fixture
def context(_persistent_context):
    """Override pytest-playwright's context fixture to use persistent context.

    This ensures all browser tests share the same HTTP cache.
    """
    return _persistent_context


@pytest.fixture
def page(context):
    """Create a new page for each test using the shared persistent context."""
    page = context.new_page()
    yield page
    page.close()


@pytest.fixture(scope="session")
def _isolated_browser(playwright, browser_type_launch_args, _browser_expect_timeout):
    """A plain (non-persistent) browser per worker, for ``isolated_page``."""
    browser = playwright.chromium.launch(**browser_type_launch_args)
    yield browser
    browser.close()


@pytest.fixture
def isolated_page(_isolated_browser):
    """A page in a fresh context of its own, closed with the test.

    Use it instead of ``page`` for anything that changes the *context*
    rather than the page — above all ``page.clock.install()``: Playwright's
    clock belongs to the context, and ``page``'s context is shared by every
    browser test on the worker, so a fake clock installed there stays
    installed for the tests that follow. (It did: a recent-sessions test's
    clock froze ``requestAnimationFrame`` timing for a later search test,
    which then failed whenever xdist put the two on one worker.)
    """
    context = _isolated_browser.new_context(
        viewport={"width": 1280, "height": 720}, ignore_https_errors=True
    )
    page = context.new_page()
    yield page
    context.close()


# ========== Deterministic mtime changes ==========
# The cache treats a file as unchanged when its mtime is within 1.0 s of the
# recorded one (``_cache_row_is_fresh``). Tests used to force a change with
# ``time.sleep(1.1)``, which leaves only 0.1 s of margin and is not reliable:
# the filesystem timestamp source can drift from the monotonic clock
# ``sleep`` uses, and a 1.1 s sleep was measured producing an mtime delta of
# **0.917 s** on this VM — under the threshold, so the cache saw the file as
# fresh and the test failed. It reproduced roughly one run in six, in
# isolation, which had it misread as an xdist flake.
#
# Setting the mtime explicitly is both deterministic and instant.


def bump_mtime(path: "Path", seconds: float = 10.0) -> float:
    """Move a file's mtime forward so the cache sees it as modified.

    Returns the new mtime. Prefer this over sleeping: it states the intent
    ("this file now looks newer than what was cached") instead of hoping a
    sleep clears a threshold.
    """
    import os

    stat = path.stat()
    new_mtime = stat.st_mtime + seconds
    os.utime(path, (stat.st_atime, new_mtime))
    return new_mtime


def assert_regenerated(path: "Path", previous_mtime: float) -> None:
    """Assert a file has been rewritten since ``previous_mtime`` was read.

    Compares for *change*, not for "later". These call sites mean "this is
    no longer the file from before", and ``>`` only expresses that on a
    host whose wall clock advances monotonically — this VM's does not (a
    0.26 s *backwards* jump measured inside a 4-second sample, guest clock
    sync), so a genuinely regenerated file can carry an *earlier* mtime and
    fail a ``>`` comparison with no bug behind it. Equality still catches
    the real failure: a file that was never rewritten keeps its mtime.
    """
    assert path.stat().st_mtime != previous_mtime, (
        f"{path.name} was not regenerated (mtime unchanged)"
    )


def collect_page_errors(page: Any, url: str) -> list[str]:
    """Collect ``page``'s console errors and uncaught exceptions into a list.

    For live-update tests: a dropped connection on a poll of the page's own
    ``url`` is skipped, since live_update.js catches and retries it on the
    next tick by design, yet Chromium still logs it as a console error (seen
    as ``net::ERR_CONNECTION_FAILED`` on a Windows runner). Only ``net::``
    failures are skipped — an HTTP error answer to the poll logs as
    ``Failed to load resource: the server responded with a status of …``
    and still counts, as do script errors and every other failed load.
    Attach before navigating.
    """
    errors: list[str] = []

    def on_console(message: Any) -> None:
        if message.type != "error":
            return
        source = (message.location or {}).get("url", "")
        if message.text.startswith("Failed to load resource: net::") and source == url:
            return
        errors.append(f"{message.text} ({source})" if source else message.text)

    page.on("console", on_console)
    page.on("pageerror", lambda e: errors.append(str(e)))
    return errors
