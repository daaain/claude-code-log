#!/usr/bin/env python3
"""SQLite-based cache management for Claude Code Log."""

import functools
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Generator,
    Iterable,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    get_args,
)

from packaging import version
from pydantic import BaseModel

from . import image_store
from .cache_images import (
    MERGE_BLOBS,
    dump_entry,
    load_blobs,
    missing_blobs,
    restore_images,
    row_refs,
    write_blobs,
)
from .factories import create_transcript_entry
from .migrations.runner import (
    WAL_SIZE_LIMIT_BYTES,
    SQLiteTooOldError,
    apply_write_pragmas,
    cache_busy_timeout,
    run_migrations,
)
from .refresh_spool import (
    MESSAGE_COLUMN_LIST,
    MESSAGE_COLUMN_NAMES,
    RefreshSpool,
    SpooledFile,
)
from .write_queue import write_turn
from .models import (
    AssistantTranscriptEntry,
    QueueOperationTranscriptEntry,
    SummaryTranscriptEntry,
    SystemTranscriptEntry,
    TranscriptEntry,
    UserTranscriptEntry,
)

logger = logging.getLogger(__name__)


def _row_has_images(row: sqlite3.Row) -> bool:
    """Whether a ``messages`` row read with its ``image_refs`` references any
    image (a row read without the column references none it can restore)."""
    try:
        return bool(row["image_refs"])
    except (IndexError, KeyError):
        return False


# ========== Data Models ==========


class CachedFileInfo(BaseModel):
    """Information about a cached JSONL file."""

    file_path: str
    source_mtime: float
    cached_mtime: float
    message_count: int


class CachedFileState(BaseModel):
    """One file's identity-relevant cached state, for the incremental
    cache refresh (work/render-format-once.md, stage 4).

    Captured from the messages table *before* a modified file is
    re-parsed (the parse replaces its rows), so the refresh can compute
    the append-only check, the coupling closure, and the metadata /
    attachment count deltas against what the last refresh saw.
    """

    sessions: set[str] = set()
    uuids: set[str] = set()
    parent_uuids: set[str] = set()
    request_ids: set[str] = set()
    # Counts by entry type for the classes compute_session_data skips
    # (summary / ai-title / attachment) — the residual terms of the
    # total_message_count identity.
    type_counts: Dict[str, int] = {}
    # Metadata this file *names*: summary leafUuids (resolve to owner
    # sessions) and ai-title sessionIds. A summary in one session's file
    # routinely titles another session, so these sessions' cache rows
    # must be recomputed when this file changes even though none of
    # their own entries did.
    summary_leaf_uuids: set[str] = set()
    ai_title_sessions: set[str] = set()
    # SHA-256 of each cached entry's complete serialized model, in source
    # insertion order. The old sequence must be an exact prefix of the new
    # one for an incremental refresh to be append-only.
    row_fingerprints: List[bytes] = []


def _row_peak(row: sqlite3.Row) -> Optional[int]:
    """A session row's ``peak_context_tokens`` (``None`` when unknown)."""
    return row["peak_context_tokens"] if "peak_context_tokens" in row.keys() else None


class SessionCacheData(BaseModel):
    """Cached session-level information."""

    session_id: str
    summary: Optional[str] = None
    # Claude Code's AI-generated short session title, sourced from
    # `ai-title` JSONL entries (last one wins). Preferred over `summary`
    # for display when present.
    ai_title: Optional[str] = None
    first_timestamp: str
    last_timestamp: str
    message_count: int
    first_user_message: str
    cwd: Optional[str] = None  # Working directory from session messages
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_creation_tokens: int = 0
    total_cache_read_tokens: int = 0
    # Migration 019: the largest context one main-thread turn sent (input +
    # cache creation + cache read); the migration fills it for every
    # session already cached. ``None`` is unknown — a session with no
    # usage, or a provider (Codex) that reports only cumulative totals —
    # and is not shown, never read as a zero.
    peak_context_tokens: Optional[int] = None
    # Teammates feature — set when the session was active in a team.
    # First non-None ``teamName`` of any entry in the session.
    team_name: Optional[str] = None
    # Migration 010: traversed entries this session owns that
    # ``compute_session_data`` does not count (attachment / ai-title).
    # ``None`` marks a row written before the migration — an unknown
    # basis the incremental refresh must decline on, never a zero.
    residual_count: Optional[int] = None
    # Migration 009: warmup-only and empty/agent-only sessions are
    # persisted with hidden=True instead of being filtered before the
    # write, so the incremental cache refresh can compute aggregate
    # deltas over every session's contribution. Read sites that mean
    # "sessions a human would render" filter these out, preserving the
    # pre-009 visible set byte-for-byte.
    hidden: bool = False


class HtmlCacheEntry(BaseModel):
    """Information about a generated HTML file."""

    html_path: str  # e.g., "session-abc123.html" or "combined_transcripts.html"
    generated_at: str  # ISO timestamp when HTML was generated
    source_session_id: Optional[str] = (
        None  # session_id for individual files, None for combined
    )
    message_count: int = 0  # for sanity checking
    library_version: str  # which version generated it
    # Whether the page carries the combined-transcript back-link, so a run
    # that changes the answer can mark it stale (migration 013). None for
    # rows written before that migration, and for outputs with no link.
    combined_linked: Optional[int] = None


class PageCacheData(BaseModel):
    """Information about a paginated combined transcript page."""

    page_number: int
    html_path: str  # e.g., "combined_transcripts.html" or "combined_transcripts_2.html"
    page_size_config: int  # the --page-size value used
    message_count: int  # total messages on this page
    session_ids: List[str]  # sessions on this page, in order
    first_session_id: str
    last_session_id: str
    first_timestamp: Optional[str] = None
    last_timestamp: Optional[str] = None
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_creation_tokens: int = 0
    total_cache_read_tokens: int = 0
    generated_at: str  # ISO timestamp when page was generated
    library_version: str


class ProjectCache(BaseModel):
    """Project-level cache index structure for index.json."""

    version: str
    cache_created: str
    last_updated: str
    project_path: str

    # File-level cache information
    cached_files: dict[str, CachedFileInfo]

    # Aggregated project information
    total_message_count: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_creation_tokens: int = 0
    total_cache_read_tokens: int = 0

    # Session metadata
    sessions: dict[str, SessionCacheData]

    # Working directories associated with this project
    working_directories: list[str] = []

    # Timeline information
    earliest_timestamp: str = ""
    latest_timestamp: str = ""


class SessionSidecar(BaseModel):
    """Cross-session facts persisted at full-load time (migration 008).

    Compact projections of a full directory load's ``SessionTree``, kept
    so a later run can regenerate one stale session's file from that
    session's own JSONL alone (the session-scoped incremental path —
    ``converter._load_stale_session_transcripts``). Each field answers
    one question a partial load cannot answer from its own entries:

    - ``parents``: ``{session_id: (parent_session_id, attachment_uuid)}``
      for every DAG-line attached to a parent session — restores the
      resume/fork linkage when the parent session isn't loaded.
    - ``junctions``: ``{uuid: (session_id, [target_session_ids])}`` for
      every junction point, targets in the tree's chronological order —
      restores fork markers whose target sessions aren't loaded.
    - ``dedup_winners``: ``{uuid: winner_session_id}`` for uuids carried
      by more than one session (resume replay prefixes) — tells a
      partial load which of its entries the whole-project dedup drops.
    """

    parents: dict[str, tuple[Optional[str], Optional[str]]]
    junctions: dict[str, tuple[str, list[str]]]
    dedup_winners: dict[str, str]


# ========== Helper Functions ==========


# Lone TOOL surrogates (U+D800–U+DBFF) are not in surrogateescape's
# back-mapping range (which only covers low surrogates U+DC80–U+DCFF
# produced from raw byte decoding), so the surrogateescape-encode step
# in scrub_surrogates would raise on them. Pre-substitute high
# surrogates directly with U+FFFD before the encode step.
_HIGH_SURROGATE_RE = re.compile(r"[\ud800-\udbff]")


def scrub_surrogates(s: Optional[str]) -> Optional[str]:
    """Replace lone surrogates (U+D800…U+DFFF) with U+FFFD.

    Public helper used wherever ``surrogateescape``-decoded JSONL data
    might cross a strict-UTF-8 boundary (issue #139). Examples:
    sqlite3's text-binding path (``cache.update_session_cache``) and
    TUI export (``tui.SessionBrowser._ensure_session_file``) — both
    raise ``UnicodeEncodeError`` on lone surrogates the moment we try
    to persist them.

    Two ranges to handle, with two different mechanisms:

    - **Low surrogates** (U+DC80…U+DCFF) — what ``surrogateescape``
      uses when decoding raw bytes. ``encode("utf-8",
      errors="surrogateescape")`` reverses the mapping back to the
      original raw byte (``\\udcb2`` → ``b"\\xb2"``); the subsequent
      ``decode("utf-8", errors="replace")`` then substitutes those
      invalid bytes with U+FFFD on the decode side.
    - **High surrogates** (U+D800…U+DBFF) — ``surrogateescape`` has
      no mapping for these (they're not produced by raw-byte decoding),
      so the encode step would raise ``UnicodeEncodeError``. Pre-scrub
      them directly via regex substitution before the encode step.

    Why not the simpler ``encode(..., errors="replace")``? That emits
    ASCII ``?`` (U+003F) on encode rather than the canonical Unicode
    replacement U+FFFD on decode — also valid UTF-8, but a less
    informative sentinel.
    """
    if s is None:
        return None
    s = _HIGH_SURROGATE_RE.sub("�", s)
    return s.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")


# Compression level for a cached entry's content blob. zlib's default
# (6) spends most of its time for the last few percent of size, and
# rewriting a file's rows is the largest item in a watch tick.
#
# The size cost is much smaller than a single-file measurement suggests.
# Over one atypical 207-entry, 40 MB session (~190 KB per entry) level 6
# takes 183 ms to reach 2.92 MB against level 3's 81 ms to reach 3.44 MB
# — 18% more bytes. But zlib levels only diverge on large payloads, and a
# real archive is mostly small entries: across a 49 MB archive's 18,288
# rows the blobs grow 26.37 MB -> 27.05 MB, i.e. **2.6%**, for a cold
# conversion 11% faster (6.15 s -> 5.49 s) and a tick ~20% faster.
#
# Decompression is unaffected (~50 ms either way) and level-agnostic, so
# this is backward compatible: rows written at any level still read. The
# only visible transition is that re-serialising an existing entry
# changes its blob, hence its row fingerprint, so the first incremental
# refresh over a level-6 cache declines to a full refresh once and is
# consistent thereafter.
CONTENT_COMPRESSION_LEVEL = 3


def _combined_link_stale(cached: Optional[int], desired: Optional[bool]) -> bool:
    """Whether a page's combined back-link state no longer matches reality.

    ``cached`` is the ``html_cache.combined_linked`` column: 1/0 for pages
    written since migration 013, NULL for anything older. NULL is treated
    as matching — the page's link state is simply unknown, and marking
    every pre-013 page stale would re-render every session in every
    project on upgrade for a cosmetic affordance (the 007/011 precedent).

    ``desired`` is None for callers that aren't rendering session pages.

    Shared by ``is_transcript_stale`` and ``get_stale_sessions``, which
    are otherwise parallel implementations of the same checks — this is
    the one place the rule lives, so they cannot drift apart on it.
    """
    if cached is None or desired is None:
        return False
    return bool(cached) != desired


def _is_bare_page_name(name: object) -> bool:
    """True for a combined page's own file name (``combined_transcripts*.html``)."""
    return (
        isinstance(name, str)
        and name.startswith("combined_transcripts")
        and "/" not in name
        and "\\" not in name
        and name.endswith((".html", ".md"))
    )


@functools.lru_cache(maxsize=1)
def get_library_version() -> str:
    """Get the current library version from package metadata or pyproject.toml.

    Memoised because it is called *per rendered file* on the staleness
    path (``is_transcript_stale`` → ``is_html_outdated``), and each call
    re-parses the installed package metadata through
    ``importlib.metadata``: 173 calls and 35 ms of a 1.1 s watch tick on
    a 217-session project, scaling with the session count rather than
    with anything that changed. An installed version cannot change inside
    a process, so a one-slot cache is exact; tests that need a different
    value patch this name on the module, which is unaffected.

    The decorator has to sit directly above this ``def``: a helper once
    got inserted between the two, which silently moved the memo onto the
    helper and put the 675-call, 3.3 s re-parse back into every archive
    pass. ``test_cache.py`` pins the wrapper to this function.
    """
    # First try to get version from installed package metadata
    try:
        from importlib.metadata import version as get_version

        return get_version("claude-code-log")
    except Exception:
        # Package not installed or other error, continue to file-based detection
        pass

    # Second approach: Use importlib.resources for more robust package location detection
    try:
        from importlib import resources
        import toml

        # Get the package directory and navigate to parent for pyproject.toml
        package_files = resources.files("claude_code_log")
        # Convert to Path to access parent reliably
        package_root = Path(str(package_files)).parent
        pyproject_path = package_root / "pyproject.toml"

        if pyproject_path.exists():
            with open(pyproject_path, "r", encoding="utf-8") as f:
                pyproject_data = toml.load(f)
            return pyproject_data.get("project", {}).get("version", "unknown")
    except Exception:
        pass

    # Final fallback: Try to read from pyproject.toml using file-relative path
    try:
        import toml

        project_root = Path(__file__).parent.parent
        pyproject_path = project_root / "pyproject.toml"

        if pyproject_path.exists():
            with open(pyproject_path, "r", encoding="utf-8") as f:
                pyproject_data = toml.load(f)
            return pyproject_data.get("project", {}).get("version", "unknown")
    except Exception:
        pass

    return "unknown"


# ========== Cache Path Configuration ==========


class _DirScan:
    """One directory's sub-agent inputs: its ``agent-*.meta.json`` count and
    newest whole-second mtime, and each ``agent-<id>.jsonl``'s
    ``(mtime_ns, size)`` keyed by agent id. ``unstable`` when a file
    vanished mid-scan."""

    __slots__ = ("meta_count", "meta_newest", "agents", "unstable")

    def __init__(self, directory: Path) -> None:
        self.meta_count = 0
        self.meta_newest = 0
        self.agents: Dict[str, Tuple[int, int]] = {}
        self.unstable = False
        if not directory.is_dir():
            return
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if not name.startswith("agent-"):
                        continue
                    if name.endswith(".meta.json"):
                        self.meta_count += 1
                        self.meta_newest = max(
                            self.meta_newest, int(entry.stat().st_mtime)
                        )
                    elif name.endswith(".jsonl"):
                        st = entry.stat()
                        self.agents[name[len("agent-") : -len(".jsonl")]] = (
                            st.st_mtime_ns,
                            st.st_size,
                        )
        except OSError:
            self.unstable = True


class SubagentsSnapshot:
    """The sub-agent inputs of one transcript's parse, scanned once.

    Taken BEFORE the parse, so the fingerprint it yields describes the
    world as-of-the-parse (or older): a sidecar or transcript landing
    mid-parse mismatches on the next read instead of being fingerprinted
    as covered. The fingerprint itself is built AFTER the parse, because
    for an agent file in a flat ``subagents/`` dir which sibling
    transcripts count depends on what the parse spliced — see
    :meth:`fingerprint`.
    """

    def __init__(
        self,
        jsonl_path: Path,
        scan: Callable[[Path], _DirScan] = _DirScan,
    ) -> None:
        self.own = scan(jsonl_path.parent / jsonl_path.stem / "subagents")
        self.siblings = (
            scan(jsonl_path.parent) if jsonl_path.parent.name == "subagents" else None
        )

    def fingerprint(self, scope: Optional[frozenset[str]] = None) -> str:
        """``"<count>:<newest int mtime>"`` over the sidecars, then — when
        agent transcripts count — ``"|<count>:<newest mtime_ns>:<total
        bytes>"`` over them (size is exact where the mtime may tie inside
        a second). Sidecars are written once at spawn time, so count +
        newest mtime captures every addition and removal; transcripts
        only grow. Empty string when there is nothing.

        ``scope`` narrows the transcripts of the CONTAINING dir (an agent
        file's siblings) to the agent ids whose entries the parse spliced
        in — children and, through them, grandchildren. Without it a
        running agent's append invalidated every sibling's row, so a
        watch tick re-parsed the whole flat family. A scoped fingerprint
        always carries its transcript part, suffixed ``"@<sorted ids>"``,
        so a later check can rebuild the same scope from the stored
        string (:func:`fingerprint_scope`). ``None`` counts every sibling
        transcript — the conservative form, and the only one rows written
        before scoping carry, so they keep matching. The sidecar part is
        never scoped: a new spawn anywhere in the family may be this
        file's child, which only a re-parse can tell.
        """
        scans = [self.own] if self.siblings is None else [self.own, self.siblings]
        meta_count = sum(s.meta_count for s in scans)
        if any(s.unstable for s in scans):
            # An always-mismatching fingerprint is safe: the next check
            # re-reads.
            return f"{meta_count}:unstable"
        meta_newest = max(s.meta_newest for s in scans)
        stats = list(self.own.agents.values())
        if self.siblings is not None:
            stats += [
                stat
                for agent_id, stat in self.siblings.agents.items()
                if scope is None or agent_id in scope
            ]
        if scope is None and not meta_count and not stats:
            return ""
        fingerprint = f"{meta_count}:{meta_newest}" if meta_count else ""
        if stats or scope is not None:
            newest = max((mtime for mtime, _ in stats), default=0)
            total = sum(size for _, size in stats)
            fingerprint += f"|{len(stats)}:{newest}:{total}"
        if scope is not None:
            fingerprint += "@" + ",".join(sorted(scope))
        return fingerprint


def subagents_fingerprint(
    jsonl_path: Path, scope: Optional[frozenset[str]] = None
) -> str:
    """Fingerprint of the sub-agent inputs a transcript's parse reads (#213).

    Parsing a transcript also reads ``agent-*.meta.json`` sidecars (see
    ``converter._subagent_meta_map``), so they must take part in cache
    invalidation: a sidecar appearing after the transcript was cached
    (e.g. a still-running agent spawning a child without touching the
    trunk file) would otherwise go unnoticed by the mtime-only check.

    The same parse splices the agents' own transcripts
    (``agent-*.jsonl``) into the transcript's cached rows, so those count
    too: a **running** sub-agent appends to its transcript while the trunk
    sits idle on the spawning tool_use (a synchronous agent blocks it; an
    async one runs beside it), and without them a watch kept serving the
    cached trunk — the agent's lane did not grow until the trunk next
    changed (work/minimal-theme-dag.md, P7b).

    Scans the dirs where this transcript's children can live — the
    sibling ``<stem>/subagents/`` dir, plus the containing dir for agent
    files (the flat layout puts children next to their parent). Format
    and ``scope``: :meth:`SubagentsSnapshot.fingerprint`.

    Deliberately narrower than ``converter._subagent_meta_map``'s scan
    for TRUNK files: the parse also defensively checks the project dir
    itself, but Claude Code never writes sidecars there, and
    fingerprinting it would rescan a potentially large dir on every
    cache read for a theoretical-only input.
    """
    return SubagentsSnapshot(jsonl_path).fingerprint(scope)


def fingerprint_scope(fingerprint: Optional[str]) -> Optional[frozenset[str]]:
    """The sibling scope a stored fingerprint was built with, so a freshness
    check recomputes the same narrowing; ``None`` for an unscoped one."""
    if not fingerprint or "@" not in fingerprint:
        return None
    ids = fingerprint.rsplit("@", 1)[1]
    return frozenset(ids.split(",")) if ids else frozenset()


def spliced_agent_scope(
    jsonl_path: Path, entries: List[TranscriptEntry]
) -> Optional[frozenset[str]]:
    """The scope (:meth:`SubagentsSnapshot.fingerprint`) for an agent file's
    parse: every agent id other than its own among its sidechain entries —
    the transcripts the parse spliced in, at any depth, since a child's
    spliced rows carry its own children's entries. ``None`` for a
    transcript outside a ``subagents/`` dir, which has no sibling part."""
    if jsonl_path.parent.name != "subagents":
        return None
    own = jsonl_path.stem[len("agent-") :]
    return frozenset(
        agent_id
        for entry in entries
        if (agent_id := getattr(entry, "agentId", None))
        and agent_id != own
        and getattr(entry, "isSidechain", False)
    )


def _fingerprints_match(cached: str, current: str) -> bool:
    """Compare a stored sub-agent fingerprint with today's.

    Rows written before agent transcripts joined the fingerprint (no
    ``|`` part) are compared on their sidecar part alone, so an upgrade
    does not re-parse every cached session at once; such a row picks up
    the full fingerprint the next time its file is parsed for any other
    reason (any append to the trunk).
    """
    if cached == current:
        return True
    if "|" in cached or not cached:
        return False
    return current.split("|", 1)[0] == cached


# Manual salt for content-shape changes the field names cannot see: a
# field whose *meaning* or serialized representation changed while keeping
# its name. Bump it and every cached blob is re-parsed once. Leave it alone
# for field additions/removals/renames — those move the digest by
# themselves, which is the point.
# 2: Read results drop toolUseResult.file.base64.
# 3: Images in image_blobs.
# 4: Reparse Remote Control entries previously skipped without a version (#431).
_CONTENT_SCHEMA_SALT = "4"


def _nested_models(annotation: object) -> Generator[type[BaseModel], None, None]:
    """Every Pydantic model reachable through a type annotation.

    Unwraps whatever containers the annotation is wrapped in -- ``Optional``,
    unions, ``List``, ``Dict`` -- because what matters is which models can end
    up serialized, not how they are addressed.
    """
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
        return
    for arg in get_args(annotation):
        yield from _nested_models(arg)


def _content_models() -> List[type[BaseModel]]:
    """Every model whose fields can land in a stored content blob.

    ``model_dump()`` serializes the whole tree, not just the entry's own
    fields, so a digest over the top-level union members alone leaves the
    #320 hazard live one level down -- and the content-item models are
    exactly where new fields actually appear. Measured before this walk
    existed: adding a field to ``TextContent`` left the digest unmoved.

    Sorted by name so the digest does not depend on traversal order.
    """
    seen: Dict[str, type[BaseModel]] = {}
    queue: List[type[BaseModel]] = list(get_args(TranscriptEntry))
    while queue:
        model = queue.pop()
        key = model.__module__ + "." + model.__qualname__
        if key in seen:
            continue
        seen[key] = model
        for field in model.model_fields.values():
            for nested in _nested_models(field.annotation):
                queue.append(nested)
    return sorted(seen.values(), key=lambda m: m.__module__ + "." + m.__qualname__)


@functools.lru_cache(maxsize=1)
def content_schema_version() -> str:
    """Digest of the shape of what we store in ``messages.content``.

    Cached entries are ``zlib(json(entry.model_dump()))``, so a blob is only
    as complete as the model that produced it. File freshness keys on mtime,
    size and the sidecar fingerprint — all properties of the *source* — so
    before this existed, adding a field to a transcript model left every
    unchanged file serving a blob written without it. The field then read as
    absent for data that plainly had it (issue #320: ``imagePasteIds``
    rehydrated as ``None`` on transcripts untouched since before it shipped).

    Deriving the version from the declared field names rather than asking a
    developer to bump a constant is deliberate: the failure it replaces was
    exactly a remembered step nobody remembered. Add a field and the digest
    moves on its own.

    It covers the whole serialized *tree* (``_content_models``), not just the
    entry types: ``model_dump()`` writes nested models too, so a digest over
    the top-level union alone would leave the same hazard live one level
    down — in the content-item models, which is where fields actually get
    added. Measured while this was still top-level-only: a new field on
    ``TextContent`` left the digest unmoved.

    Field *names* only — not types or ordering — so the digest is stable
    across Python and Pydantic versions and cannot mass-invalidate a 3 GB
    cache on a dependency upgrade. Semantic changes that keep every name are
    invisible here and are what ``_CONTENT_SCHEMA_SALT`` is for.
    """
    parts = [_CONTENT_SCHEMA_SALT]
    for model in _content_models():
        parts.append(model.__name__ + ":" + ",".join(sorted(model.model_fields)))
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return digest[:12]


def _cache_row_is_fresh(
    row: sqlite3.Row,
    source_mtime: float,
    current_fp: Callable[[Optional[frozenset[str]]], str],
    source_size: Optional[int] = None,
) -> bool:
    """Decide whether a cached_files row is still fresh.

    Single source of truth for the freshness rule shared by
    is_file_cached() and get_modified_files(). current_fp is a callable
    so callers only pay for the sidecar fingerprint scan when the mtime
    check passes (and get_modified_files() can plug in its
    scandir-optimized variant).

    Cache is valid if the size matches, modification times match
    (within 1 second tolerance), and the sidecar inputs of spawn
    discovery (#213) match too — new agent-*.meta.json files appear
    without touching the source jsonl. Pre-007 rows carry a NULL
    fingerprint: accept those only when the file has no sidecars today
    (nothing to miss), so legacy caches don't mass-invalidate while
    sessions WITH sidecars reparse once.

    The size check exists because the mtime tolerance — which is there
    for coarse filesystem timestamp granularity — hides any write that
    lands within a second of the mtime recorded at cache time. Appending
    to a transcript and converting immediately alternates between seeing
    and missing the change; the last message of a turn can stay stranded
    indefinitely. Size is exact and free (callers already stat the
    file), and the combined rule is strictly tightening: it marks more
    files stale, never fewer. Pre-011 rows carry NULL and fall back to
    the mtime-only check so a populated cache doesn't mass-invalidate.
    """
    # Unlike the size and fingerprint columns above, a NULL here is NOT
    # accepted. Those describe inputs we might have missed; this describes
    # the completeness of what we wrote, and a NULL means the row was
    # written before we tracked it -- the issue #320 state exactly. Treat
    # unknown as stale so it re-parses once.
    if row["content_version"] != content_schema_version():
        return False
    if source_size is not None:
        cached_size = row["source_size"]
        if cached_size is not None and cached_size != source_size:
            return False
    if abs(source_mtime - row["source_mtime"]) >= 1.0:
        return False
    cached_fp = row["subagents_fingerprint"]
    if cached_fp is None:
        return current_fp(None) == ""
    return _fingerprints_match(cached_fp, current_fp(fingerprint_scope(cached_fp)))


def get_cache_db_path(projects_dir: Path) -> Path:
    """Get cache database path, respecting CLAUDE_CODE_LOG_CACHE_PATH env var.

    Priority: CLAUDE_CODE_LOG_CACHE_PATH env var > default location.

    Args:
        projects_dir: Path to the projects directory (e.g., ~/.claude/projects)

    Returns:
        Path to the SQLite cache database.
    """
    env_path = os.getenv("CLAUDE_CODE_LOG_CACHE_PATH")
    if env_path:
        return Path(env_path)
    return projects_dir / "claude-code-log-cache.db"


# SQLite error text meaning "this file is damaged past the point of being
# read at all". Matched on the message because Python funnels every one of
# them into the same `sqlite3.DatabaseError` — there is no distinct class
# to catch. Deliberately narrow: "database is locked" and "database or disk
# is full" are also DatabaseErrors, and neither is a reason to delete a
# perfectly good cache.
_CORRUPTION_MARKERS = (
    # SQLITE_CORRUPT. Observed shape: a cache truncated to 2833 pages while
    # its header still claimed 14189, which fails every read including
    # `PRAGMA page_count`. That one came from the virtiofs mount the file
    # lived on, so it is the filesystem's kind of damage, not the writer's —
    # expect it to recur wherever the cache sits on a shared/virtualised
    # mount.
    "database disk image is malformed",
    # SQLITE_NOTADB — a garbage or encrypted header.
    "file is not a database",
    # A virtual-table declaration in sqlite_master that no longer parses,
    # e.g. an FTS5 index carrying an option this SQLite build lacks.
    "malformed database schema",
)


def is_corrupt_database_error(exc: BaseException) -> bool:
    """Whether ``exc`` says the database file itself is unusable.

    Note a zero-byte file is *not* corruption — SQLite happily adopts one as
    a new database — so an interrupted create heals on its own.
    """
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    message = str(exc).lower()
    return any(marker in message for marker in _CORRUPTION_MARKERS)


def is_busy_database_error(exc: BaseException) -> bool:
    """Whether ``exc`` is SQLite giving up on a lock another connection held.

    That is contention, not a fault in the data: the same work succeeds
    once the other writer has finished, which is what lets the hierarchy
    pass defer a locked-out project and retry it rather than fail it.
    """
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    # sqlite_errorcode is 3.11+; SQLITE_BUSY = 5, SQLITE_LOCKED = 6 (the
    # extended codes keep the primary one in their low byte).
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in (5, 6)
    message = str(exc).lower()
    return "database is locked" in message or "database is busy" in message


def discard_database_files(db_path: Path) -> bool:
    """Delete a cache database and its WAL sidecars. True if all are gone.

    The sidecars have to go with it: a ``-wal`` left beside a recreated
    database is a mismatched log, which is its own route back into
    "malformed". So a surviving sidecar is a failure just as much as a
    surviving ``.db`` — the caller should run cacheless rather than
    recreate a database next to a stale log.
    """
    paths = (
        db_path,
        db_path.with_name(db_path.name + "-wal"),
        db_path.with_name(db_path.name + "-shm"),
    )
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            # Windows refuses to unlink a file another process still holds
            # open (WinError 32). Report and let the caller decide.
            print(f"  Warning: could not delete {path.name}: {e}")
    return not any(path.exists() for path in paths)


# ========== Cache Manager ==========


# Process-level memo of cache DBs whose migrations have already been
# checked: path -> the identity (device, inode) of the file they ran on.
# CacheManager is constructed per project (the TUI project selector builds
# one per table row, on every resize), so without the memo every instance
# re-pays the migration check: a connection plus version-table and
# migration-directory reads, ~2ms each (issue #12).
#
# A long-running process (`watch`, `serve --watch`) can outlive its cache
# file, deleted by another process's --clear-cache. Its next pass used to
# open the connection lease with a plain read-write connect, which
# recreated the file empty before any manager looked, and the memo then
# vouched for a file with no tables. So no connection but the migration
# runner's ever creates the file (`connect_existing_cache`), the lease and
# CacheManager check the memo before they open (`_open_connection(...,
# migrate=True)`), and the memo is keyed on the file's identity as well
# as its path.
_migrated_db_paths: Dict[str, Tuple[int, int]] = {}


def _file_identity(db_path: Path) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(db_path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def connect_existing_cache(db_path: Path) -> sqlite3.Connection:
    """A read-write connection to ``db_path``, which must exist.

    ``mode=rw``: a plain connect creates a missing file, empty, and only
    the migration runner may create the cache (see `_migrated_db_paths`).
    Raises ``sqlite3.OperationalError`` when the file is missing. as_uri()
    percent-encodes the (absolute) path, so URI mode is safe for paths with
    spaces or query-ish characters.
    """
    return sqlite3.connect(
        db_path.resolve().as_uri() + "?mode=rw",
        uri=True,
        timeout=cache_busy_timeout(),
    )


def ensure_cache_schema(db_path: Path) -> None:
    """Run the migrations on ``db_path`` unless this process already ran
    them on this very file. Creates the database if it is missing."""
    key = str(db_path)
    identity = _file_identity(db_path)
    if identity is not None and _migrated_db_paths.get(key) == identity:
        return
    run_migrations(db_path)
    migrated = _file_identity(db_path)
    if migrated is not None:
        _migrated_db_paths[key] = migrated


def forget_cache_schema(db_path: Path) -> None:
    """Drop ``db_path`` from the memo, so its next open checks migrations."""
    _migrated_db_paths.pop(str(db_path), None)


# ========== Connection lifecycle ==========
#
# By default every `CacheManager._get_connection()` opens a connection and
# closes it on exit, so no handle lingers on the .db/.db-wal/.db-shm files
# (Windows refuses to delete an open file, and tests tear temp dirs down).
# That is the right default for a single call and the wrong one for a
# loop: in WAL mode, closing the *last* connection checkpoints the database
# and deletes the -wal/-shm files, and the next `connect` + `PRAGMA
# journal_mode=WAL` creates them again. A hierarchy pass on a 332-project
# archive did that 3,658 times — 11 opens per project, each the only
# connection alive — and on Windows against an 890 MB cache the churn was
# ~90 s of a 96 s pass (41 s in `close` alone). Measured per cycle on that
# file: 29 ms with nothing else open, 6.7 ms with one idle connection held.
#
# `batch()` already fixes this *within* a project build by sharing one
# connection per instance. A lease is the same idea one level up: one
# connection for the scope, shared by every instance addressing that
# database on this thread, closed on scope exit. Same steady pass: 96 s →
# 5.3 s. Per thread because sqlite3 connections are thread-bound, and the
# server thread answers requests while the watch thread converts.


# Connections currently inside a `write_transaction`, by id (sqlite3
# connections take no attributes). Thread-bound like the connections.
_open_write_transactions = threading.local()
# Per connection id: the images its open transaction stores, released
# from memory (`image_store.release`) once it commits.
_images_on_commit = threading.local()


def _release_images_on_commit(conn: sqlite3.Connection, digests: Set[str]) -> None:
    """Let go of these held images once ``conn``'s transaction commits:
    from then on they are read back from the cache."""
    if not digests:
        return
    pending: Dict[int, Set[str]] = getattr(_images_on_commit, "by_conn", None) or {}
    _images_on_commit.by_conn = pending
    pending.setdefault(id(conn), set()).update(digests)


def _images_committed(conn: sqlite3.Connection, committed: bool) -> None:
    pending: Dict[int, Set[str]] = getattr(_images_on_commit, "by_conn", None) or {}
    digests = pending.pop(id(conn), None)
    if digests and committed:
        image_store.release(digests)


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Generator[None, None, None]:
    """One write transaction on ``conn``: take a turn, write, commit.

    Every write to the cache goes through here, so it is the one place
    the database's single write lock is taken. It waits for this
    process's turn in the pass-wide queue when one is installed (see
    `write_queue` — without it, siblings in a project pool starve each
    other into ``database is locked``), then opens the transaction with
    ``BEGIN IMMEDIATE``, taking SQLite's lock up front rather than at
    whichever statement happens to write first. Commits on a clean exit,
    rolls back on an exception.

    Nesting on the same connection joins the outer transaction, so a
    writer may call another without committing half of its work. A
    connection already in a transaction opened some other way joins it
    too and commits at the end, as the per-method ``commit()`` it
    replaces did; it takes no turn, since a connection that has written
    already holds SQLite's lock, and waiting for a turn while holding it
    would hold up whoever has the turn.
    """
    open_ids: set[int] = getattr(_open_write_transactions, "ids", None) or set()
    _open_write_transactions.ids = open_ids
    if id(conn) in open_ids:
        yield
        return
    if conn.in_transaction:
        try:
            yield
        except BaseException:
            _images_committed(conn, False)
            raise
        conn.commit()
        _images_committed(conn, True)
        return
    with write_turn():
        conn.execute("BEGIN IMMEDIATE")
        open_ids.add(id(conn))
        committed = False
        try:
            yield
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        else:
            conn.commit()
            committed = True
        finally:
            open_ids.discard(id(conn))
            _images_committed(conn, committed)


def _configure_connection(conn: sqlite3.Connection, *, read_only: bool) -> None:
    """Apply the standard pragmas/row factory to a fresh connection."""
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if read_only:
        # A mode=ro connection cannot switch journal modes, and a
        # reader needs neither pragma: the writing parent already
        # keeps the database in WAL.
        return
    # Shared with the migration runner's own connection — see
    # apply_write_pragmas for why WAL and synchronous=NORMAL are a pair.
    apply_write_pragmas(conn)


def _open_connection(
    db_path: Path,
    *,
    read_only: bool,
    configure: Callable[[sqlite3.Connection], None],
    migrate: bool = False,
) -> sqlite3.Connection:
    """Open a connection and run ``configure`` on it, closing it if that fails.

    If a PRAGMA in ``configure`` raises, the just-opened handle is closed
    before re-raising so it can't leak and lock the .db/.db-wal/.db-shm
    files — the exact failure mode the connection lifecycle elsewhere is
    careful to avoid (Windows WinError 32). ``configure`` is a parameter
    rather than a fixed call so an instance can route through its own
    (patchable) ``_configure_connection`` hook.

    A read-write open never creates the database. With ``migrate`` (the
    connection lease, CacheManager) it first makes sure the file exists
    with its schema (`ensure_cache_schema`); without (the best-effort WAL
    and compaction helpers) a missing file is an ``sqlite3.Error`` like any
    other, and no migration runs, so they keep working where the cache
    can't (an SQLite too old for it, under ``serve --no-convert``).
    """
    if read_only:
        # as_uri() percent-encodes the (absolute) path, so URI mode is
        # safe for paths with spaces or query-ish characters.
        conn = sqlite3.connect(
            db_path.resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=cache_busy_timeout(),
        )
    elif migrate:
        ensure_cache_schema(db_path)
        try:
            conn = connect_existing_cache(db_path)
        except sqlite3.OperationalError:
            # Deleted between the check and the open: build it again.
            forget_cache_schema(db_path)
            ensure_cache_schema(db_path)
            conn = connect_existing_cache(db_path)
    else:
        conn = connect_existing_cache(db_path)
    try:
        configure(conn)
    except BaseException:
        conn.close()
        raise
    return conn


_LeaseKey = Tuple[str, bool]
# Thread-local, and safe across the render pools only because both use
# `multiprocessing.get_context("spawn")`: a forked child would inherit
# this dict and its sqlite3 handles, which is undefined behaviour. Keep
# the pools on spawn.
_leases = threading.local()


def _thread_leases() -> Dict[_LeaseKey, sqlite3.Connection]:
    """This thread's active leases, keyed by (database path, read_only)."""
    conns: Optional[Dict[_LeaseKey, sqlite3.Connection]] = getattr(
        _leases, "conns", None
    )
    if conns is None:
        conns = {}
        _leases.conns = conns
    return conns


def _drop_leases(db_path: Path) -> None:
    """Close and forget any lease this thread holds on ``db_path``.

    For the corruption-rebuild path, which must delete the file: the
    enclosing ``connection_lease`` scope then simply has nothing to close.
    """
    leases = _thread_leases()
    for key in [k for k in leases if k[0] == str(db_path)]:
        conn = leases.pop(key)
        conn.close()
        _forget_leftover_spool(conn)


@contextmanager
def connection_lease(
    db_path: Path, *, read_only: bool = False
) -> Generator[None, None, None]:
    """Hold one connection to ``db_path`` open for the scope, on this thread.

    Every ``CacheManager`` addressing that database from this thread
    reuses it — ``_get_connection`` and ``batch()`` both yield it and leave
    the closing to the lease — so a loop over many projects opens one
    connection instead of one per query. Nesting reuses the outer lease.

    The connection is closed on scope exit, including on exception, so the
    Windows file-lock guarantee holds at the scope boundary rather than
    per call. A database that cannot be opened here (typically corrupt)
    is not the lease's problem: the scope runs without one, and the first
    ``CacheManager`` inside it reports and rebuilds the file as before.
    """
    key: _LeaseKey = (str(db_path), read_only)
    leases = _thread_leases()
    if key in leases:
        yield
        return
    try:
        conn = _open_connection(
            db_path,
            read_only=read_only,
            configure=functools.partial(_configure_connection, read_only=read_only),
            migrate=True,
        )
    except (sqlite3.DatabaseError, SQLiteTooOldError):
        # No lease; the pass's own cache opens then fail the same way and
        # each project converts without a cache. An SQLite lacking JSON1
        # passes the CLI's version check and only fails at the migrations.
        yield
        return
    leases[key] = conn
    try:
        yield
    finally:
        # `_drop_leases` may already have removed and closed it.
        if leases.pop(key, None) is not None:
            conn.close()
            _forget_leftover_spool(conn)


# How long a WAL checkpoint waits for readers to move off old snapshots. A
# TRUNCATE checkpoint holds writers off while it waits, so it is kept short:
# it is housekeeping, and one that cannot finish now leaves the log for the
# next pass rather than stalling this one.
_CHECKPOINT_BUSY_TIMEOUT_MS = 2000


def checkpoint_wal(
    db_path: Path, *, busy_timeout_ms: int = _CHECKPOINT_BUSY_TIMEOUT_MS
) -> Optional[Tuple[int, int, int]]:
    """Copy the WAL back into ``db_path`` and truncate it to zero bytes.

    SQLite checkpoints on its own, but only passively, and it only
    *restarts* the log when no reader is using it — so while many
    processes are reading and writing at once the WAL can only grow, and
    closing the last connection (the other time SQLite truncates it) never
    happens when a pass is interrupted or another process keeps the
    database open. Issue #332 met both: a 17.8 GB WAL that took the next
    start 98 minutes to get through. Calling this at the end of a pass,
    when its workers have exited, bounds the WAL to what one pass writes.

    Best effort: returns SQLite's ``(busy, log_frames, checkpointed)``
    row, or None when the database is missing or unreadable. A reader
    still on an old snapshot makes it return busy rather than wait long.
    Uses this thread's lease on the database when there is one.
    """
    if not db_path.exists():
        return None
    leased = _thread_leases().get((str(db_path), False))
    try:
        conn = leased or _open_connection(
            db_path,
            read_only=False,
            configure=functools.partial(_configure_connection, read_only=False),
        )
    except sqlite3.Error:
        return None
    try:
        if conn.in_transaction:
            # Not ours to end, and a checkpoint cannot run inside it.
            return None
        previous = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        try:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            conn.execute(f"PRAGMA busy_timeout = {int(previous)}")
        return (int(row[0]), int(row[1]), int(row[2]))
    except sqlite3.Error:
        return None
    finally:
        if leased is None:
            conn.close()


def sweep_image_blobs(
    db_path: Path, *, grace_seconds: Optional[float] = None
) -> Optional[int]:
    """Delete the cached images no row has referenced for a while.

    Blobs outlive their rows when a file is rewritten, re-parsed or
    deleted. Run at the end of an all-projects pass, under the pass lock,
    so two sweeps never race (`cache_images.sweep_blobs`): a blob no row
    references is marked, one referenced again is unmarked, and one marked
    for longer than ``grace_seconds`` (an hour) is deleted. The grace period
    covers a reader that read rows and has yet to read their blobs; a
    writer needs none, since a blob is written in the transaction of the
    rows that reference it. Returns the number deleted, or None when the
    database was missing, busy or unreadable. Never raises.
    """
    from .cache_images import SWEEP_GRACE_SECONDS, sweep_blobs

    if not db_path.exists():
        return None
    grace = SWEEP_GRACE_SECONDS if grace_seconds is None else grace_seconds
    leased = _thread_leases().get((str(db_path), False))
    try:
        conn = leased or _open_connection(
            db_path,
            read_only=False,
            configure=functools.partial(_configure_connection, read_only=False),
        )
    except sqlite3.Error:
        return None
    try:
        if conn.in_transaction:
            return None
        with write_transaction(conn):
            return sweep_blobs(conn, time.time(), grace)
    except sqlite3.Error:
        return None
    finally:
        if leased is None:
            conn.close()


# A pass compacts the cache when at least this share of it, and this many
# bytes, are free pages. Free pages are reused by later writes, so most
# runs leave few; a re-parse after a schema change (a content-schema salt
# bump, say) frees a lot at once and nothing hands it back to the disk.
_COMPACT_MIN_FREE_FRACTION = 0.2
_COMPACT_MIN_FREE_BYTES = 64 * 1024 * 1024
_COMPACT_BUSY_TIMEOUT_MS = 5000


def compact_cache(
    db_path: Path,
    *,
    min_free_fraction: float = _COMPACT_MIN_FREE_FRACTION,
    min_free_bytes: int = _COMPACT_MIN_FREE_BYTES,
) -> Optional[int]:
    """``VACUUM`` the cache when enough of it is free pages.

    SQLite never shrinks a database file on its own: pages a write frees
    stay in the file for later writes to reuse. After #416's re-parse a
    real 5.57GB cache held about 1.4GB it no longer needed. Run at the end
    of a pass, after the search index catch-up and before the WAL
    checkpoint (``VACUUM`` writes the whole database through the WAL in WAL
    mode; the checkpoint then truncates it).

    Returns the bytes the file shrank by, or None when it was not sparse
    enough, or the database was missing, busy (another process reading or
    writing: the next pass tries again) or unreadable. Never raises.
    ``CLAUDE_CODE_LOG_CACHE_COMPACT=0`` switches it off.
    """
    if os.environ.get("CLAUDE_CODE_LOG_CACHE_COMPACT", "").strip().lower() in (
        "0",
        "off",
        "no",
        "false",
    ):
        return None
    if not db_path.exists():
        return None
    leased = _thread_leases().get((str(db_path), False))
    try:
        conn = leased or _open_connection(
            db_path,
            read_only=False,
            configure=functools.partial(_configure_connection, read_only=False),
        )
    except sqlite3.Error:
        return None
    try:
        if conn.in_transaction:
            return None
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        free_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        free_bytes = free_pages * page_size
        if (
            page_count == 0
            or free_bytes < min_free_bytes
            or free_pages < page_count * min_free_fraction
        ):
            return None
        previous = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        conn.execute(f"PRAGMA busy_timeout = {int(_COMPACT_BUSY_TIMEOUT_MS)}")
        try:
            conn.execute("VACUUM")
        finally:
            conn.execute(f"PRAGMA busy_timeout = {int(previous)}")
        after = int(conn.execute("PRAGMA page_count").fetchone()[0])
        return max(0, (page_count - after) * page_size)
    except sqlite3.Error:
        return None
    finally:
        if leased is None:
            conn.close()


def catch_up_search_index(db_path: Path) -> int:
    """Bring an existing search index up to date after a hierarchy pass.

    The pass's entry writes leave the index alone (see
    `search.index_maintenance_deferred`), so this is where the files they
    rewrote get re-indexed: once, serially, on this thread's lease when
    there is one, after the pool has exited — so the tokenising never
    holds the write lock against a sibling. Returns the number of files
    refreshed; 0 when no index exists or maintenance is switched off
    (`CLAUDE_CODE_LOG_SEARCH_AUTO_INDEX=0`).

    The index is derived data that the next pass heals (its entries stay
    behind their cache rows until re-extracted), so no error here is
    worth failing the pass over: the pages are written already. A cache
    busy with another process's writer, a full disk and a damaged index
    are all reported with the same warning and return 0 — unlike an entry
    write, where the same error fails that one project's save and nothing
    else. An undecodable blob is not among them: the index leaves that
    message out and names its file (``search._rows_for_file``).
    """
    from .search import auto_index_enabled, catch_up_index

    if not auto_index_enabled() or not db_path.exists():
        return 0
    leased = _thread_leases().get((str(db_path), False))
    try:
        conn = leased or _open_connection(
            db_path,
            read_only=False,
            configure=functools.partial(_configure_connection, read_only=False),
        )
    except sqlite3.Error:
        return 0
    try:
        return catch_up_index(conn)
    # zlib.error and ValueError (what decoding raises past zlib) stay as a
    # backstop; a blob that fails to decode is handled per message before
    # it could get here.
    except (sqlite3.Error, zlib.error, ValueError) as exc:
        print(
            "Warning: the search index was not brought up to date "
            f"({exc}); the next run or `serve` start tries again."
        )
        return 0
    finally:
        if leased is None:
            conn.close()


def trim_oversized_wal(
    db_path: Path, *, announce: Callable[[str], None] = print
) -> Optional[int]:
    """Truncate a WAL left oversized by an earlier run, before this one starts.

    The end-of-pass `checkpoint_wal` keeps the WAL small after a pass
    that finishes, but one that was interrupted (Ctrl+C, a closed
    terminal), or that ran while another process kept a reader open,
    leaves its log behind — 17.8 GB in issue #332. The next run's first
    connection must read all of it to rebuild the WAL index whatever we
    do, and the checkpoint costs about as much again (measured: 2 GB took
    1.1 s to recover and 1.1 s to checkpoint on a warm Linux page cache;
    the reporter's Windows disk managed ~30 MB/s). So it is cheap to pay
    up front, in one process, with the ordinary busy timeout and a
    message saying why the start is slow — rather than leave every read
    and write of the pass to wade through the log, and the end-of-pass
    checkpoint to copy it with a 2 s budget. A log within
    ``WAL_SIZE_LIMIT_BYTES`` is left alone: costs one ``stat``.

    Returns the size it found when it acted, else None. A checkpoint that
    cannot finish (another process mid-read) is left for the end of the
    pass, as before.
    """
    wal = db_path.with_name(db_path.name + "-wal")
    try:
        size = wal.stat().st_size
    except OSError:
        return None
    if size <= WAL_SIZE_LIMIT_BYTES:
        return None
    shown = f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{size / 1e6:.0f} MB"
    announce(
        f"Compacting the cache's {shown} write-ahead log left by an earlier "
        f"run (this can take a while on a slow disk)..."
    )
    checkpoint_wal(db_path, busy_timeout_ms=int(cache_busy_timeout() * 1000))
    return size


# One file's rows, as `_serialize_entry` produces them (`project_id` and
# `file_id` included), into the shared `messages` table.
_INSERT_MESSAGE = (
    f"INSERT INTO messages (project_id, file_id, {MESSAGE_COLUMN_LIST})"
    " VALUES (:project_id, :file_id, "
    + ", ".join(f":{name}" for name in MESSAGE_COLUMN_NAMES)
    + ")"
)

# A file's record, by (project, name): kept on conflict so its id, and the
# messages rows pointing at it, survive a rewrite (no cascade delete).
_UPSERT_CACHED_FILE = """
    INSERT INTO cached_files
    (project_id, file_name, file_path, source_mtime, source_size,
     cached_mtime, message_count, subagents_fingerprint, content_version,
     image_bytes)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(project_id, file_name) DO UPDATE SET
        file_path = excluded.file_path,
        source_mtime = excluded.source_mtime,
        source_size = excluded.source_size,
        cached_mtime = excluded.cached_mtime,
        message_count = excluded.message_count,
        subagents_fingerprint = excluded.subagents_fingerprint,
        content_version = excluded.content_version,
        image_bytes = excluded.image_bytes
"""

# The same columns on a file whose id is known (an append).
_UPDATE_CACHED_FILE = """
    UPDATE cached_files
    SET file_path = ?, source_mtime = ?, source_size = ?, cached_mtime = ?,
        message_count = ?, subagents_fingerprint = ?, content_version = ?,
        image_bytes = ?
    WHERE id = ?
"""

# The same rows from an attached spool, with the ids the merge decides.
_MERGE_MESSAGES = (
    f"INSERT INTO messages (project_id, file_id, {MESSAGE_COLUMN_LIST})"
    f" SELECT ?, ?, {MESSAGE_COLUMN_LIST} FROM spool.messages"
    " WHERE file_id = ? ORDER BY id"
)


# How a refresh's merge commits (`CacheManager._merge_refresh`). In one
# transaction, its lock hold is the sum of what each spooled file's rows
# cost to insert; per file, the longest is the largest file's. One
# transaction is kept while the difference, the rows beyond the largest
# file's, stays under this many bytes of spooled content: about half a
# second of extra hold at the rates measured on a cold merge (24-55 ms per
# spooled MB, most of it the messages indexes). A watch tick and a small
# daily delta merge at once; a refresh spread over many files, per file.
ATOMIC_MERGE_MAX_EXTRA_BYTES = 16 * 1024 * 1024
ENV_ATOMIC_MERGE_MB = "CLAUDE_CODE_LOG_ATOMIC_MERGE_MB"

# The page cache a merge runs with, in KiB. SQLite's default is 2 MB, and
# a merge maintains the messages indexes in random key order: on a
# 191k-row cold merge 64 MB took the copy from 6.1 s to 3.4 s. Set for the
# merge alone and given back, so it is not held by every writing
# connection (a pool of workers each holding 64 MB).
MERGE_CACHE_SIZE_KIB = 64 * 1024


def atomic_merge_max_extra_bytes() -> int:
    """`ATOMIC_MERGE_MAX_EXTRA_BYTES`, or ``$CLAUDE_CODE_LOG_ATOMIC_MERGE_MB``.

    The override is in megabytes and may be fractional; ``0`` merges
    per file whenever more than one file is spooled, a large value
    always at once. Unparsable or negative falls back to the default.
    Read at each merge, as the other switches are.
    """
    raw = os.environ.get(ENV_ATOMIC_MERGE_MB, "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = -1.0
        if value >= 0:
            return int(value * 1024 * 1024)
    return ATOMIC_MERGE_MAX_EXTRA_BYTES


# Spools a scope could not DETACH when it ended (a statement was still
# active on the connection), by connection: released at the next scope's
# entry on that connection, or when the connection closes. Keyed by the
# connection object, not its address, which a later connection may
# reuse. See `CacheManager._detach_spool`.
_leftover_spools: Dict[sqlite3.Connection, Path] = {}


def _forget_leftover_spool(conn: sqlite3.Connection) -> None:
    """After ``conn`` closed: its attachment went with it, the file goes."""
    path = _leftover_spools.pop(conn, None)
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass


# A file's record identity (`CacheManager._file_record_identity`), by
# file name, for the files of one project.
_FileRecords = Dict[str, Tuple[Any, ...]]


class _PendingRefresh:
    """What an `atomic_refresh` scope accumulates until its merge.

    ``spool`` holds the entry rows. ``deferred`` holds the derived
    writes (session rows, sidecar, aggregates) as callables of the
    connection, in the order they were requested, run inside the merge
    transaction after the rows. ``appends`` keeps, per file spooled as
    a tail, the parse that produced it: if the merge finds the file's
    rows are no longer what the tail expected to follow, it rewrites
    the file whole from those entries, as the direct path's refused
    append falls back to a full save.

    ``records`` is the project's file records as the scope opened
    (`CacheManager._project_file_records`): the merge writes the derived
    rows only if every file it did not write itself still carries its
    own (`CacheManager._moved_files`).
    """

    def __init__(self, spool: RefreshSpool, records: _FileRecords) -> None:
        self.spool = spool
        self.records = records
        self.deferred: List[Callable[[sqlite3.Connection], None]] = []
        self.appends: Dict[
            str,
            Tuple[Path, List[TranscriptEntry], Optional[str], os.stat_result, int],
        ] = {}


class _ColdBuild:
    """What a `CacheManager.cold_build` scope remembers until its
    aggregates: the project's file records as it opened, and the
    record of each file it has written since."""

    def __init__(self, records: _FileRecords) -> None:
        self.records = records
        self.written: Dict[str, Optional[Tuple[Any, ...]]] = {}


class CacheManager:
    """SQLite-based cache manager for Claude Code Log."""

    def __init__(
        self,
        project_path: Path,
        library_version: str,
        db_path: Optional[Path] = None,
        *,
        read_only: bool = False,
    ):
        """Initialise cache manager for a project.

        Args:
            project_path: Path to the project directory containing JSONL files
            library_version: Current version of the library for cache invalidation
            db_path: Optional explicit path to the cache database. If not provided,
                uses CLAUDE_CODE_LOG_CACHE_PATH env var or default location.
            read_only: Open the cache strictly for reading. Skips the
                migration run and the project-row upsert, and opens every
                connection in SQLite's ``mode=ro``, so this instance can
                never write the shared database. Built for spawned render
                workers, which would otherwise all race those writes. The
                project id is looked up rather than created, so a missing
                database or row degrades to "no cached data" instead of
                erroring.
        """
        self.project_path = project_path
        self.library_version = library_version
        self._read_only = read_only

        # Priority: explicit db_path > env var > default location
        if db_path:
            self.db_path = db_path
        else:
            self.db_path = get_cache_db_path(project_path.parent)

        # When inside a batch() scope this holds the single shared connection
        # reused by every _get_connection() call; None means the default
        # open-a-connection-per-call behaviour. Set before _init_database() so
        # the field always exists before any _get_connection() could run, even
        # if migrations are ever routed through it.
        self._shared_conn: Optional[sqlite3.Connection] = None

        # Inside an `atomic_refresh` scope: the spool and the deferred
        # derived writes; None means every write lands at once.
        self._refresh: Optional[_PendingRefresh] = None
        self._cold: Optional[_ColdBuild] = None

        # Images not held in memory are read back from here (render
        # workers' read-only instances included).
        image_store.register_cache(self.db_path)

        self._project_id: Optional[int] = None
        if read_only:
            # Migrations and the project-row upsert both write; a reader
            # takes the schema and row exactly as the parent process left
            # them, and only looks its project up.
            self._lookup_project_id()
        else:
            # Initialise database and ensure project exists
            try:
                self._init_database()
                self._ensure_project_exists()
            except sqlite3.DatabaseError as exc:
                if not is_corrupt_database_error(exc):
                    raise
                self._rebuild_corrupt_database(exc)

    def _configure_connection(self, conn: sqlite3.Connection) -> None:
        """Apply the standard pragmas/row factory to a fresh connection."""
        _configure_connection(conn, read_only=self._read_only)

    def _open_configured_connection(self) -> sqlite3.Connection:
        """Open a connection and apply pragmas, closing it if setup fails."""
        return _open_connection(
            self.db_path,
            read_only=self._read_only,
            configure=self._configure_connection,
            migrate=True,
        )

    def _leased_connection(self) -> Optional[sqlite3.Connection]:
        """The connection a `connection_lease` holds for this database on
        this thread, if any."""
        return _thread_leases().get((str(self.db_path), self._read_only))

    @contextmanager
    def _get_connection(self) -> Generator[sqlite3.Connection, None, None]:
        """Get a database connection with proper settings.

        Inside a ``batch()`` scope this yields the shared connection without
        closing it (the batch owns its lifecycle). Under a
        ``connection_lease`` for this database it yields the leased one,
        likewise without closing it. Otherwise it opens a fresh connection
        and closes it on exit — the default, Windows-safe behaviour (no
        lingering file handle on the .db/.db-wal/.db-shm files).
        """
        if self._shared_conn is not None:
            yield self._shared_conn
            return

        leased = self._leased_connection()
        if leased is not None:
            yield leased
            return

        conn = self._open_configured_connection()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def batch(self) -> Generator[None, None, None]:
        """Reuse a single connection for every operation within the scope.

        A full project build issues ~190 ``_get_connection`` calls; opening a
        fresh SQLite connection each time dominates cache-build cost. Wrapping
        the build in ``with cache_manager.batch():`` collapses those to one
        connection.

        Lifecycle guarantees (the risky part — see the integrity tests):
        - The shared connection is **always closed on scope exit**, including
          when the body raises (the ``finally``). This releases the file lock
          on the .db/.db-wal/.db-shm files *before* any caller tears down a
          TemporaryDirectory or runs ``clear_cache``/rmtree — critical on
          Windows, which refuses to delete open files (WinError 32).
        - Outside a batch, behaviour is unchanged (connection-per-call).
        - Nesting is a no-op: an inner ``batch()`` reuses the outer connection
          and does NOT close it, so the converter loop can't double-open or
          close a connection still in use by an enclosing scope.
        """
        if self._shared_conn is not None:
            # Already batching — reuse the existing shared connection and leave
            # its lifecycle to the outermost batch().
            yield
            return

        leased = self._leased_connection()
        if leased is not None:
            # A lease is an outermost batch that spans instances: reuse
            # its connection and leave the closing to the lease.
            self._shared_conn = leased
            try:
                yield
            finally:
                self._shared_conn = None
            return

        # Open+configure first; only publish to _shared_conn once setup has
        # succeeded, so a failed PRAGMA never leaves a half-initialised (and
        # now-closed) handle assigned for other calls to reuse.
        conn = self._open_configured_connection()
        self._shared_conn = conn
        try:
            yield
        finally:
            self._shared_conn = None
            conn.close()
            _forget_leftover_spool(conn)

    @contextmanager
    def atomic_refresh(self) -> Generator[None, None, None]:
        """Commit every write of the scope in one transaction, at its end.

        Inside the scope, ``save_cached_entries`` and
        ``extend_cached_entries`` serialise as usual but write to a
        private spool file (``refresh_spool.py``) instead of the cache,
        taking no shared lock; ``update_session_cache``,
        ``save_session_sidecar``, ``merge_session_sidecar`` and
        ``update_project_aggregates`` are deferred. On a clean exit the
        merge takes one write transaction, copies the spooled rows in
        with ``INSERT ... SELECT`` from the attached spool, runs the
        deferred writes in the order they were requested, and commits.
        An exception leaves the cache exactly as it was: nothing was
        written to it, and the spool is removed either way.

        So a refresh that stops at any point (a lock-out, a kill, a
        full disk) never records a file as current over session rows
        that predate its entries, and a reader on another connection
        sees either the whole refresh or none of it.

        Another refresh of the project may commit while this one runs
        (only `process_projects_hierarchy` holds the pass lock). A file
        this one parsed is written with the record of that parse, so if
        the other's was newer the file reads modified and the next run
        reparses it. A file it took from the cache is not written, and
        its record would read current over derived rows computed from
        the rows it replaced: so the scope reads every file record of
        the project as it opens, before the body's first read, and the
        merge writes the derived rows only if each file it did not
        write still carries that record (`_moved_files`). If one moved,
        the merge commits the rows and leaves the project marked
        unfinished (its total at 0), and the next run refreshes it in
        full from what the cache then holds.

        The snapshot comes after the caller's ``get_modified_files``,
        which is only a gate: a commit in between is one the body's
        reads already see, so the check firing on it costs a full
        refresh and nothing else. Files the body parses come from disk
        or from an ``entry_store`` hit, which is stamped with the source
        file's size and mtime (`entry_store.stamp_file`), so never older
        than the disk, nor than a record another writer took from it.

        Needs a single connection for the scope, so it opens a
        ``batch()`` of its own when the caller has none. Nesting joins
        the outer scope. A read-only instance cannot write and gets no
        spool: its writes behave as outside a scope.
        """
        if self._refresh is not None or self._read_only or self._project_id is None:
            # Nested: join. Read-only, or no project row: every write of
            # this instance returns early, so there is nothing to spool.
            yield
            return

        with self.batch(), self._get_connection() as conn:
            # ATTACH and DETACH refuse to run inside a transaction; the
            # scope opens on a connection that is only reading. Python's
            # sqlite3 opens one implicitly at any DML outside
            # `write_transaction`, so say what happened rather than let
            # ATTACH report it.
            if conn.in_transaction:
                raise sqlite3.ProgrammingError(
                    "atomic_refresh: the connection is already in a "
                    "transaction; a write on it bypassed write_transaction"
                )
            self._release_leftover_spool(conn)
            records = self._project_file_records(conn)
            pending = _PendingRefresh(RefreshSpool(self.db_path), records)
            try:
                conn.execute("ATTACH DATABASE ? AS spool", (str(pending.spool.path),))
                try:
                    self._refresh = pending
                    try:
                        self._create_overlay(conn)
                        yield
                    finally:
                        self._refresh = None
                        self._drop_overlay(conn)
                    self._merge_refresh(conn, pending)
                    # Committed: the spooled images are the cache's now.
                    image_store.release(pending.spool.image_digests)
                finally:
                    self._detach_spool(conn, pending.spool)
            finally:
                pending.spool.close()
                if conn not in _leftover_spools:
                    pending.spool.unlink()

    @staticmethod
    def _detach_spool(conn: sqlite3.Connection, spool: RefreshSpool) -> None:
        """DETACH the spool, or leave it for the next scope on ``conn``.

        A statement still active on the connection (a cursor the scope's
        body left unexhausted, kept alive by the traceback of the
        exception that ended the scope) makes DETACH fail with "database
        spool is locked". That must neither replace the body's exception
        nor turn a committed merge into a failure, so the attachment is
        recorded and released at the next scope's entry, or at the
        connection's close, whichever comes first; the file goes with it.
        """
        try:
            conn.execute("DETACH DATABASE spool")
        except sqlite3.OperationalError:
            _leftover_spools[conn] = spool.path

    @staticmethod
    def _release_leftover_spool(conn: sqlite3.Connection) -> None:
        """Finish a scope's cleanup that `_detach_spool` could not."""
        path = _leftover_spools.pop(conn, None)
        if path is None:
            return
        conn.execute("DROP VIEW IF EXISTS temp.messages")
        conn.execute("DROP VIEW IF EXISTS temp.cached_files")
        conn.execute("DROP VIEW IF EXISTS temp.image_blobs")
        attached = {row[1] for row in conn.execute("PRAGMA database_list")}
        if "spool" in attached:
            conn.execute("DETACH DATABASE spool")
        try:
            path.unlink()
        except OSError:
            pass

    def _create_overlay(self, conn: sqlite3.Connection) -> None:
        """Make the scope's reads see the cache as the merge will leave it.

        Two TEMP views named ``cached_files`` and ``messages`` shadow the
        tables for every unqualified read on this connection: each is
        the table minus the rows the spooled files replace, UNION ALL
        the spool's rows. The incremental refresh reads back the rows it
        has just written (file states, uuid owners, the closure's
        entries); with the rows in the spool, those reads find them here.
        A spooled file that is new to the cache has no id yet, so it
        reads as ``-<spool id>``, which nothing else can collide with;
        the merge gives it its real id. A spooled tail follows the file's
        rows in the cache, so its row ids are offset past the cache's
        last, keeping the file's order. Both views select the table's
        own columns, in its order, so ``SELECT *`` readers see the same
        shape.

        A write through the shadow fails ("cannot modify ... because it
        is a view"): inside a scope, the entry rows go to the spool and
        nothing else may write these tables, so that is the right noise.
        The views are dropped before the merge, which writes the tables.
        """
        pid = int(self._project_id or 0)
        spooled = "(SELECT file_name FROM spool.files)"
        replaced = (
            "(SELECT c.id FROM main.cached_files c JOIN spool.files f"
            f" ON f.file_name = c.file_name WHERE c.project_id = {pid}"
            " AND f.mode = 'replace')"
        )
        # The join giving a spooled file its cache id when it has one.
        known = (
            "LEFT JOIN main.cached_files c"
            f" ON c.project_id = {pid} AND c.file_name = f.file_name"
        )

        file_columns = [
            row[1] for row in conn.execute("PRAGMA main.table_info(cached_files)")
        ]
        file_overlay = {"id": "COALESCE(c.id, -f.id)", "project_id": str(pid)}
        conn.execute(
            f"""CREATE TEMP VIEW cached_files AS
                SELECT {", ".join(file_columns)} FROM main.cached_files
                WHERE NOT (project_id = {pid} AND file_name IN {spooled})
                UNION ALL
                SELECT {", ".join(file_overlay.get(c, f"f.{c}") for c in file_columns)}
                FROM spool.files f {known}"""
        )

        message_columns = [
            row[1] for row in conn.execute("PRAGMA main.table_info(messages)")
        ]
        message_overlay = {
            "id": "s.id + (SELECT COALESCE(MAX(id), 0) FROM main.messages)",
            "project_id": str(pid),
            "file_id": "COALESCE(c.id, -f.id)",
        }
        conn.execute(
            f"""CREATE TEMP VIEW messages AS
                SELECT {", ".join(message_columns)} FROM main.messages
                WHERE NOT (project_id = {pid} AND file_id IN {replaced})
                UNION ALL
                SELECT {", ".join(message_overlay.get(c, f"s.{c}" if c in MESSAGE_COLUMN_NAMES else "NULL") for c in message_columns)}
                FROM spool.messages s JOIN spool.files f ON f.id = s.file_id {known}"""
        )

        # The spooled rows' images are in the spool until the merge.
        conn.execute(
            """CREATE TEMP VIEW image_blobs AS
                SELECT digest, media_type, data, orphaned_at FROM main.image_blobs
                UNION ALL
                SELECT digest, media_type, data, NULL FROM spool.image_blobs"""
        )

    @staticmethod
    def _drop_overlay(conn: sqlite3.Connection) -> None:
        conn.execute("DROP VIEW IF EXISTS temp.messages")
        conn.execute("DROP VIEW IF EXISTS temp.cached_files")
        conn.execute("DROP VIEW IF EXISTS temp.image_blobs")

    def _merge_refresh(
        self, conn: sqlite3.Connection, pending: _PendingRefresh
    ) -> None:
        """Commit what an `atomic_refresh` scope accumulated.

        Runs with the spool attached and the overlay views dropped, so
        the tables it writes are the tables, and with a larger page
        cache (`MERGE_CACHE_SIZE_KIB`), given back after. In one
        transaction when the rows beyond the largest file's are at most
        `atomic_merge_max_extra_bytes()`; otherwise per file
        (`_merge_per_file`), since one transaction would hold the lock
        for the sum of what per file holds at most once.
        """
        spooled = pending.spool.files()
        if not spooled and not pending.deferred:
            return
        sizes = [f.content_bytes for f in spooled]
        at_once = sum(sizes) - max(sizes, default=0) <= atomic_merge_max_extra_bytes()
        with self._merge_page_cache(conn):
            if at_once:
                self._merge_at_once(conn, pending, spooled)
            else:
                self._merge_per_file(conn, pending, spooled)

    @staticmethod
    @contextmanager
    def _merge_page_cache(conn: sqlite3.Connection) -> Generator[None, None, None]:
        (previous,) = conn.execute("PRAGMA cache_size").fetchone()
        conn.execute(f"PRAGMA cache_size = -{MERGE_CACHE_SIZE_KIB}")
        try:
            yield
        finally:
            conn.execute(f"PRAGMA cache_size = {int(previous)}")

    @staticmethod
    def _reindex(conn: sqlite3.Connection, file_ids: List[int]) -> None:
        """Refresh the search index for merged files, as each direct
        write does for its file (a hierarchy pass defers it to its end,
        the same way)."""
        from .search import (
            auto_index_enabled,
            index_maintenance_deferred,
            reindex_files,
        )

        if auto_index_enabled() and not index_maintenance_deferred():
            reindex_files(conn, file_ids, commit=False)

    def _merge_at_once(
        self,
        conn: sqlite3.Connection,
        pending: _PendingRefresh,
        spooled: List[SpooledFile],
    ) -> None:
        """The whole refresh in one transaction: rows, then derived rows."""
        with write_transaction(conn):
            file_ids = [self._merge_spooled_file(conn, f, pending) for f in spooled]
            if file_ids:
                self._reindex(conn, file_ids)
                self._update_last_updated(conn)
            if not pending.deferred:
                return
            # The spooled files' records are written above, in this
            # transaction: only the others can have moved.
            own: Dict[str, Optional[Tuple[Any, ...]]] = {
                f.file_name: None for f in spooled
            }
            if self._moved_files(conn, pending.records, own):
                self._mark_refresh_unfinished(conn)
                return
            for write in pending.deferred:
                write(conn)

    def _merge_per_file(
        self,
        conn: sqlite3.Connection,
        pending: _PendingRefresh,
        spooled: List[SpooledFile],
    ) -> None:
        """The refresh in one transaction per file, between two more.

        The first marks the project unfinished, its message total at 0,
        which the next run reads as "refresh in full, from the cached
        entries" (migration 016's heal); each file then commits its
        record with its rows; the last writes the derived rows, the
        aggregates among them, which lift the mark. A merge that stops
        anywhere leaves every file whole and the project marked.

        The last transaction first checks that each file still carries
        the record this merge wrote, and every other file the record it
        had as the scope opened (`_moved_files`). Another writer may
        have rewritten one in between, from a newer parse; derived rows
        from this merge's view would then read as current over those
        rows, so they are not written, and the mark stays for the next
        run.

        With nothing deferred there are no derived rows to fall out of
        step, and no mark either.
        """
        if pending.deferred:
            with write_transaction(conn):
                self._mark_refresh_unfinished(conn)
        merged: Dict[str, Optional[Tuple[Any, ...]]] = {}
        for spooled_file in spooled:
            _file_id, record = self._merge_one_file(conn, spooled_file, pending)
            merged[spooled_file.file_name] = record
        with write_transaction(conn):
            if pending.deferred and self._moved_files(conn, pending.records, merged):
                return
            if merged:
                self._update_last_updated(conn)
            for write in pending.deferred:
                write(conn)

    def has_cached_files(self) -> bool:
        """Whether the cache holds any file of this project.

        A refresh of a project with none is a cold build, which
        `ensure_fresh_cache` runs without a spool.
        """
        if self._project_id is None:
            return False
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT 1 FROM cached_files WHERE project_id = ? LIMIT 1",
                (self._project_id,),
            ).fetchall()
        return bool(rows)

    @contextmanager
    def cold_build(self) -> Generator[None, None, None]:
        """The scope of a refresh without a spool: a project's first build.

        Its files commit one by one as they are parsed, and the project's
        total stays 0 until the aggregates, its last write. Another
        refresh may commit in between (over the files already written,
        so in an `atomic_refresh` scope of its own), and the session
        rows this build derives would then describe an older view of a
        file whose record reads current. So the scope reads the
        project's file records as it opens, remembers the record it
        leaves on each file it writes, and the aggregates are written
        only if every file still carries the one or the other
        (`_moved_files`); otherwise the total is written 0 again, and
        the next run refreshes the project in full.

        Nesting, a read-only instance or no project row: no scope.
        """
        if (
            self._cold is not None
            or self._refresh is not None
            or self._read_only
            or self._project_id is None
        ):
            yield
            return
        with self.batch(), self._get_connection() as conn:
            self._cold = _ColdBuild(self._project_file_records(conn))
            try:
                yield
            finally:
                self._cold = None

    def _project_file_records(self, conn: sqlite3.Connection) -> _FileRecords:
        """Every file record of the project, by name, from the table
        itself (not a scope's overlay)."""
        rows = conn.execute(
            "SELECT file_name, source_mtime, source_size, cached_mtime,"
            " message_count FROM main.cached_files WHERE project_id = ?",
            (self._project_id,),
        ).fetchall()
        return {row[0]: tuple(row[1:]) for row in rows}

    def _moved_files(
        self,
        conn: sqlite3.Connection,
        records: _FileRecords,
        own: Dict[str, Optional[Tuple[Any, ...]]],
    ) -> List[str]:
        """The files whose record another writer has changed since a
        refresh read ``records``, under the caller's write lock.

        ``own`` holds the files the refresh wrote itself, with the
        record it left (None: written in this transaction, so it cannot
        have moved); every other file must still carry its record in
        ``records``, and a file on one side only has moved.
        """
        current = self._project_file_records(conn)
        moved = sorted(
            name
            for name in set(current) | set(records) | set(own)
            if (
                own[name] is not None and current.get(name) != own[name]
                if name in own
                else current.get(name) != records.get(name)
            )
        )
        if moved:
            logger.info(
                "%d file(s) of %s rewritten by another writer during the"
                " refresh; left for the next run to derive",
                len(moved),
                self.project_path,
            )
        return moved

    def _mark_refresh_unfinished(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "UPDATE projects SET total_message_count = 0 WHERE id = ?",
            (self._project_id,),
        )

    def _merge_one_file(
        self,
        conn: sqlite3.Connection,
        spooled_file: SpooledFile,
        pending: _PendingRefresh,
    ) -> Tuple[int, Optional[Tuple[Any, ...]]]:
        """One spooled file in a transaction of its own; returns its id
        and the record it was left with."""
        with write_transaction(conn):
            file_id = self._merge_spooled_file(conn, spooled_file, pending)
            self._reindex(conn, [file_id])
            return file_id, self._file_record_identity(conn, file_id)

    @staticmethod
    def _file_record_identity(
        conn: sqlite3.Connection, file_id: int
    ) -> Optional[Tuple[Any, ...]]:
        """What tells one write of a file's record from another."""
        row = conn.execute(
            "SELECT source_mtime, source_size, cached_mtime, message_count"
            " FROM cached_files WHERE id = ?",
            (file_id,),
        ).fetchone()
        return None if row is None else tuple(row)

    def _merge_spooled_file(
        self,
        conn: sqlite3.Connection,
        spooled: SpooledFile,
        pending: _PendingRefresh,
    ) -> int:
        """Copy one spooled file's rows into the cache; returns its file id."""
        record = (
            self._project_id,
            spooled.file_name,
            spooled.file_path,
            spooled.source_mtime,
            spooled.source_size,
            spooled.cached_mtime,
            spooled.message_count,
            spooled.subagents_fingerprint,
            spooled.content_version,
            spooled.image_bytes,
        )
        if spooled.mode == "append":
            row = conn.execute(
                "SELECT id FROM cached_files WHERE project_id = ? AND file_name = ?",
                (self._project_id, spooled.file_name),
            ).fetchone()
            if row is not None:
                file_id = row["id"]
                count = conn.execute(
                    "SELECT COUNT(*) AS n FROM messages WHERE file_id = ?", (file_id,)
                ).fetchone()["n"]
                if count == spooled.expected_existing:
                    conn.execute(_UPDATE_CACHED_FILE, (*record[2:], file_id))
                    conn.execute(MERGE_BLOBS, (spooled.id,))
                    conn.execute(
                        _MERGE_MESSAGES, (self._project_id, file_id, spooled.id)
                    )
                    return file_id
            # The rows the tail expected to follow are not there (another
            # process rewrote the file's rows since the parse): rewrite
            # the file whole from the parse, under the lock, as the
            # direct path's refused append falls back to a full save.
            jsonl_path, entries, subagents_fp, source_stat, image_bytes = (
                pending.appends[spooled.file_name]
            )
            rows = [self._serialize_entry(entry, 0) for entry in entries]
            return self._replace_file_rows(
                conn, jsonl_path, rows, source_stat, subagents_fp, image_bytes
            )

        conn.execute(_UPSERT_CACHED_FILE, record)
        file_id = self._file_id_under_lock(conn, spooled.file_name)
        conn.execute("DELETE FROM messages WHERE file_id = ?", (file_id,))
        conn.execute(MERGE_BLOBS, (spooled.id,))
        conn.execute(_MERGE_MESSAGES, (self._project_id, file_id, spooled.id))
        return file_id

    def _write_or_defer(
        self, write: Callable[[sqlite3.Connection], None], *, sidecar: bool = False
    ) -> None:
        """Run a derived write now, or at the scope's merge when in one.

        A sidecar write deferred to the merge runs in a savepoint: a
        failure that is not contention rolls back the sidecar alone,
        drops its ``sidecar_state`` marker, and lets the rest of the
        refresh commit, which is what ``abandon_session_sidecar`` does
        for a direct write that failed (the caller handles that one).
        Contention re-raises and fails the whole merge, as it fails
        the direct write.
        """
        if self._refresh is None:
            with self._get_connection() as conn, write_transaction(conn):
                write(conn)
            return
        if sidecar:
            self._refresh.deferred.append(
                functools.partial(self._guarded_sidecar_write, write)
            )
        else:
            self._refresh.deferred.append(write)

    def _guarded_sidecar_write(
        self, write: Callable[[sqlite3.Connection], None], conn: sqlite3.Connection
    ) -> None:
        """A deferred sidecar write, in a savepoint of the merge."""
        conn.execute("SAVEPOINT sidecar")
        try:
            write(conn)
        except Exception as exc:
            if not conn.in_transaction:
                # A full disk, an I/O error or memory exhaustion can
                # abort the whole transaction, savepoint included; the
                # merge then fails on that cause, not on a missing
                # savepoint.
                raise
            conn.execute("ROLLBACK TO sidecar")
            conn.execute("RELEASE sidecar")
            if is_busy_database_error(exc):
                raise
            conn.execute(
                "DELETE FROM sidecar_state WHERE project_id = ?", (self._project_id,)
            )
            logger.warning("Failed to write session sidecar, dropped it: %s", exc)
        else:
            conn.execute("RELEASE sidecar")

    def _init_database(self) -> None:
        """Create schema if needed using migration runner."""
        ensure_cache_schema(self.db_path)

    def _rebuild_corrupt_database(self, exc: sqlite3.DatabaseError) -> None:
        """Delete an unreadable cache database and build a fresh one.

        The cache is derived data, regenerable in full from the JSONL
        source, so discarding it costs only the next run's rebuild time —
        whereas keeping it costs every run, forever. Corruption is sticky:
        `apply_migration` only records a migration that completed, so a
        `CREATE INDEX` that hits a damaged page is re-attempted and re-fails
        on every subsequent invocation.

        Nothing is salvaged first. In the case this was written for, the
        file was truncated to a fifth of the size its own header claimed,
        and *no* statement against it succeeded — not even `PRAGMA
        page_count`. A partial-salvage path would be untested code guarding
        against a case we have not seen.

        Only reached from the writing constructor. A ``read_only``
        instance — every spawned render worker — must never delete the
        database out from under its siblings, and doesn't need to:
        `_lookup_project_id` already degrades to "no cached data".
        """
        print(f"Cache database is corrupt ({exc}): {self.db_path}")
        # A lease on this thread holds the file open, and Windows refuses
        # to delete an open file. Drop it first; the rest of the enclosing
        # scope falls back to a connection per call, which is correct and
        # merely slower.
        _drop_leases(self.db_path)
        if not discard_database_files(self.db_path):
            # Couldn't remove it, so a retry would just fail the same way.
            # Re-raise and let the caller degrade to running cacheless.
            print("  Could not delete it; continuing without a cache.")
            raise exc
        # The memo records "migrations already checked for this path", which
        # the file we just deleted is no longer evidence of.
        forget_cache_schema(self.db_path)
        print("  Deleted it and rebuilding from scratch (this run will be slower).")
        self._init_database()
        self._ensure_project_exists()

    def _lookup_project_id(self) -> None:
        """Read-only counterpart of ``_ensure_project_exists``: find, never create.

        No version-compatibility handling either — invalidating on a
        mismatch is a write, and the (writing) parent that spawned this
        reader already resolved any mismatch before handing over. Leaves
        ``_project_id`` as None — reads return "no cached data" — when the
        database, schema, or row is absent, rather than raising out of a
        worker's initialiser.
        """
        if not self.db_path.exists():
            return
        try:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT id FROM projects WHERE project_path = ?",
                    (str(self.project_path),),
                ).fetchone()
        except sqlite3.Error:
            return
        if row:
            self._project_id = row["id"]

    def _ensure_project_exists(self) -> None:
        """Ensure project record exists and get its ID."""
        project_path_str = str(self.project_path)

        def lookup(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
            return conn.execute(
                "SELECT id, version FROM projects WHERE project_path = ?",
                (project_path_str,),
            ).fetchone()

        with self._get_connection() as conn:
            # Every CacheManager runs this, and almost always the row is
            # there and current: read first, so that common case takes
            # no write lock (and no turn in a pool's write queue).
            row = lookup(conn)
            if row and self._is_cache_version_compatible(row["version"]):
                self._project_id = row["id"]
                return

            with write_transaction(conn):
                # Re-read under the lock: a sibling may have created or
                # upgraded the row since.
                row = lookup(conn)
                if row is None:
                    self._project_id = self._create_project(conn)
                elif self._is_cache_version_compatible(row["version"]):
                    self._project_id = row["id"]
                else:
                    print(
                        f"Cache version incompatible: {row['version']} -> {self.library_version}, invalidating cache"
                    )
                    self._project_id = row["id"]
                    self._clear_project_data(conn)
                    self._project_id = self._create_project(conn)

    def _create_project(self, conn: sqlite3.Connection) -> int:
        """Create a new project record."""
        now = datetime.now().isoformat()
        cursor = conn.execute(
            """
            INSERT INTO projects (project_path, version, cache_created, last_updated)
            VALUES (?, ?, ?, ?)
            """,
            (str(self.project_path), self.library_version, now, now),
        )
        return cursor.lastrowid or 0

    def _clear_project_data(self, conn: sqlite3.Connection) -> None:
        """Clear all data for the current project."""
        if self._project_id is None:
            return

        # Cascade delete will handle messages and files
        conn.execute("DELETE FROM projects WHERE id = ?", (self._project_id,))

    def _update_last_updated(self, conn: sqlite3.Connection) -> None:
        """Update the last_updated timestamp for the project."""
        if self._project_id is None:
            return

        conn.execute(
            "UPDATE projects SET last_updated = ? WHERE id = ?",
            (datetime.now().isoformat(), self._project_id),
        )

    def _normalize_timestamp(self, timestamp: Optional[str]) -> Optional[str]:
        """Normalize timestamp to consistent format for reliable string comparison.

        Converts various ISO 8601 formats to a canonical form:
        - Strips fractional seconds (e.g., '.875368')
        - Normalizes timezone to 'Z' suffix

        This ensures lexicographic string comparison works correctly in SQL queries.
        Without normalization, '2023-01-01T10:00:00.5Z' < '2023-01-01T10:00:00Z'
        because '.' < 'Z' in ASCII, even though the first is 500ms later.

        Args:
            timestamp: ISO 8601 timestamp string, or None

        Returns:
            Normalized timestamp in 'YYYY-MM-DDTHH:MM:SSZ' format, or None
        """
        if timestamp is None:
            return None

        # Pattern matches: YYYY-MM-DDTHH:MM:SS followed by optional fractional seconds
        # and timezone (Z or +HH:MM or +HH or +HHMM)
        match = re.match(
            r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})"  # Base datetime
            r"(?:\.\d+)?"  # Optional fractional seconds (discard)
            r"(?:Z|[+-]\d{2}:?\d{0,2})?$",  # Optional timezone
            timestamp,
        )

        if match:
            # Return just the base datetime with Z suffix
            return match.group(1) + "Z"

        # If pattern doesn't match, return original (shouldn't happen with valid data)
        return timestamp

    def _serialize_entry(self, entry: TranscriptEntry, file_id: int) -> Dict[str, Any]:
        """Convert TranscriptEntry to dict for SQLite insertion."""
        raw_timestamp = getattr(entry, "timestamp", None)
        base: Dict[str, Any] = {
            "project_id": self._project_id,
            "file_id": file_id,
            "type": entry.type,
            "timestamp": self._normalize_timestamp(raw_timestamp),
            "session_id": getattr(entry, "sessionId", None),
            "_uuid": getattr(entry, "uuid", None),
            "_parent_uuid": getattr(entry, "parentUuid", None),
            "_is_sidechain": 1 if getattr(entry, "isSidechain", False) else 0,
            "_user_type": getattr(entry, "userType", None),
            "_cwd": getattr(entry, "cwd", None),
            "_version": getattr(entry, "version", None),
            "_is_meta": (
                1
                if getattr(entry, "isMeta", None) is True
                else (0 if getattr(entry, "isMeta", None) is False else None)
            ),
            "_agent_id": getattr(entry, "agentId", None),
            "_request_id": None,
            "input_tokens": None,
            "output_tokens": None,
            "cache_creation_tokens": None,
            "cache_read_tokens": None,
            "_leaf_uuid": None,
            "_level": None,
            "_operation": None,
        }
        # Images go to `image_blobs`, once each; the row keeps a reference
        # (`cache_images`). The blobs ride along with the row until it is
        # written, in the same transaction.
        text, image_refs, image_blobs = dump_entry(entry.model_dump())
        base["content"] = zlib.compress(text.encode("utf-8"), CONTENT_COMPRESSION_LEVEL)
        base["image_refs"] = json.dumps(image_refs) if image_refs else None
        base["_image_blobs"] = image_blobs

        # Extract flattened usage for assistant messages
        if isinstance(entry, AssistantTranscriptEntry):
            base["_request_id"] = entry.requestId
            if entry.message and entry.message.usage:
                usage = entry.message.usage
                base["input_tokens"] = usage.input_tokens
                base["output_tokens"] = usage.output_tokens
                base["cache_creation_tokens"] = usage.cache_creation_input_tokens
                base["cache_read_tokens"] = usage.cache_read_input_tokens

        # User entry specific
        if isinstance(entry, UserTranscriptEntry):
            if entry.agentId:
                base["_agent_id"] = entry.agentId

        # Summary specific
        if isinstance(entry, SummaryTranscriptEntry):
            base["_leaf_uuid"] = entry.leafUuid

        # System specific
        if isinstance(entry, SystemTranscriptEntry):
            base["_level"] = entry.level

        # Queue-operation specific
        if isinstance(entry, QueueOperationTranscriptEntry):
            base["_operation"] = entry.operation

        return base

    def _deserialize_entry(self, row: sqlite3.Row) -> TranscriptEntry:
        """Convert SQLite row back to TranscriptEntry. Its images stay
        references, read from the cache where one is written out
        (`image_store`)."""
        content_dict = json.loads(zlib.decompress(row["content"]).decode("utf-8"))
        return create_transcript_entry(content_dict)

    @staticmethod
    def _row_digests(rows: Sequence[sqlite3.Row]) -> List[str]:
        """The image digests ``rows`` reference."""
        return [
            digest
            for row in rows
            if _row_has_images(row)
            for digest in row_refs(row["image_refs"])
        ]

    @classmethod
    def _row_blobs(
        cls, conn: sqlite3.Connection, rows: Sequence[sqlite3.Row]
    ) -> Dict[str, Tuple[str, bytes]]:
        """The image blobs ``rows`` reference, in one lookup on ``conn``."""
        digests = cls._row_digests(rows)
        return load_blobs(conn, digests) if digests else {}

    def _get_file_id(self, jsonl_path: Path) -> Optional[int]:
        """Get the file ID for a JSONL file."""
        if self._project_id is None:
            return None

        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT id FROM cached_files WHERE project_id = ? AND file_name = ?",
                (self._project_id, jsonl_path.name),
            ).fetchone()

        return row["id"] if row else None

    def is_file_cached(self, jsonl_path: Path) -> bool:
        """Check if a JSONL file has a valid cache entry."""
        if self._project_id is None:
            return False

        if not jsonl_path.exists():
            return False

        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT source_mtime, source_size, subagents_fingerprint,"
                " content_version"
                " FROM cached_files"
                " WHERE project_id = ? AND file_name = ?",
                (self._project_id, jsonl_path.name),
            ).fetchone()

        if not row:
            return False

        source_stat = jsonl_path.stat()
        return _cache_row_is_fresh(
            row,
            source_stat.st_mtime,
            lambda scope: subagents_fingerprint(jsonl_path, scope),
            source_stat.st_size,
        )

    def load_cached_entries(self, jsonl_path: Path) -> Optional[List[TranscriptEntry]]:
        """Load cached transcript entries for a JSONL file."""
        if not self.is_file_cached(jsonl_path):
            return None

        file_id = self._get_file_id(jsonl_path)
        if file_id is None:
            return None

        return self._entries_for_file(file_id, None, None)

    def load_cached_entries_filtered(
        self, jsonl_path: Path, from_date: Optional[str], to_date: Optional[str]
    ) -> Optional[List[TranscriptEntry]]:
        """Load cached entries with SQL-based timestamp filtering."""
        if not self.is_file_cached(jsonl_path):
            return None

        # If no date filtering needed, fall back to regular loading
        if not from_date and not to_date:
            return self.load_cached_entries(jsonl_path)

        file_id = self._get_file_id(jsonl_path)
        if file_id is None:
            return None

        return self._entries_for_file(file_id, from_date, to_date)

    def load_snapshot_entries(
        self,
        jsonl_path: Path,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
    ) -> Optional[List[TranscriptEntry]]:
        """The entries the cache holds for ``jsonl_path``, however the file
        has moved since they were written.

        This is the render's read. A run refreshes the cache, then renders
        what the refresh committed: a session file can grow in between,
        and parsing it again here would put lines in the pages that the
        session rows and aggregates do not count. Lines that land after the
        refresh are the next refresh's. So the file's size, mtime and
        sub-agent fingerprint are not consulted; only the content version
        is, since rows of another version may lack what the renderer reads.

        None when the cache holds no usable rows for the file: it appeared
        after the refresh, which leaves it to the next run.
        """
        if self._project_id is None:
            return None

        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT id, content_version FROM cached_files"
                " WHERE project_id = ? AND file_name = ?",
                (self._project_id, jsonl_path.name),
            ).fetchone()

        if row is None or row["content_version"] != content_schema_version():
            return None
        # The render may not parse the file again (it may have grown past
        # the refresh), so an image gone from the cache is a placeholder.
        return self._entries_for_file(
            row["id"], from_date, to_date, missing_images_ok=True
        )

    def _entries_for_file(
        self,
        file_id: int,
        from_date: Optional[str],
        to_date: Optional[str],
        *,
        missing_images_ok: bool = False,
    ) -> Optional[List[TranscriptEntry]]:
        """A cached file's entries, in timestamp order, within the window if
        one is given. When one of its images has left the cache: None (the
        file reads as not cached, and is parsed again), or, with
        ``missing_images_ok``, the entries with that image as a placeholder."""
        sql = "SELECT content, image_refs FROM messages WHERE file_id = ?"
        params: List[Any] = [file_id]

        if from_date or to_date:
            # The renderer's reading of the window: ``filter_messages_by_date``
            # makes the exact cut after this load, so the two must agree on
            # what a bound means.
            from .utils import parse_date_bounds

            from_dt, to_dt = parse_date_bounds(from_date, to_date)

            if from_dt:
                # Same format as stored timestamps (``_normalize_timestamp``)
                from_bound = from_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                # Include entries with NULL timestamp (like summaries) OR within date range
                sql += " AND (timestamp IS NULL OR timestamp >= ?)"
                params.append(from_bound)

            if to_dt:
                to_bound = to_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                sql += " AND (timestamp IS NULL OR timestamp <= ?)"
                params.append(to_bound)

        sql += " ORDER BY timestamp NULLS LAST"

        with self._get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            digests = self._row_digests(rows)
            missing: Set[str] = set()
            if digests and not missing_images_ok:
                missing = missing_blobs(conn, digests)

        if missing:
            # The sweep deletes only blobs no row has referenced for an
            # hour, so this takes a reader that held these rows that long.
            # The file reads as not cached, and is parsed again.
            logger.warning(
                "cached image %s of file id %s is gone; reading the file again",
                sorted(missing)[0],
                file_id,
            )
            return None
        return [self._deserialize_entry(row) for row in rows]

    def save_cached_entries(
        self,
        jsonl_path: Path,
        entries: List[TranscriptEntry],
        subagents_fp: Optional[str] = None,
        source_stat: Optional[os.stat_result] = None,
        image_bytes: int = 0,
    ) -> None:
        """Save parsed transcript entries to cache.

        ``image_bytes`` is how much of the file's own text the parse did
        not keep in memory (`image_store.take_images`), recorded for the
        memory checks (`resident_transcript_bytes`).

        ``subagents_fp`` is the sidecar fingerprint AS OF THE PARSE —
        callers that scanned sidecars should pass the value captured
        before the scan, so a sidecar landing mid-parse mismatches on the
        next read and forces a reparse (over-invalidation; computing it
        here at save time would instead validate a parse that never saw
        the late sidecar). Falls back to computing now when omitted.

        ``source_stat`` is the file's identity as of the parse, and is
        the same argument one level down: a session that grew *while*
        being read would otherwise be stamped with the size and mtime it
        reached, marking a cache that is missing those lines as current —
        and if the file then never changes again, permanently so. Stamped
        with what was actually parsed, the growth invalidates instead.
        """
        if self._project_id is None:
            return

        if source_stat is None:
            source_stat = jsonl_path.stat()
        if subagents_fp is None:
            subagents_fp = subagents_fingerprint(jsonl_path)

        # Serialise (json.dumps + zlib per entry — the costly part, and it
        # scales with the session) *before* the first write. Python's sqlite3
        # opens the transaction, and so takes the database's one write lock,
        # at that write; doing this inside it held every other process's
        # writes off for its whole duration (issue #332). The file id is
        # only known inside the transaction, so it is filled in there.
        serialized_entries = [self._serialize_entry(entry, 0) for entry in entries]

        if self._refresh is not None:
            # Spooled: the merge at the scope's end writes it, in one
            # transaction with everything else the refresh produced.
            self._refresh.spool.add(
                self._file_record(
                    jsonl_path, source_stat, len(entries), subagents_fp, image_bytes
                ),
                serialized_entries,
                mode="replace",
            )
            return

        with self._get_connection() as conn, write_transaction(conn):
            file_id = self._replace_file_rows(
                conn,
                jsonl_path,
                serialized_entries,
                source_stat,
                subagents_fp,
                image_bytes,
            )
            if self._cold is not None:
                self._cold.written[jsonl_path.name] = self._file_record_identity(
                    conn, file_id
                )

            # Keep the full-archive search index in step with the rows we
            # just replaced, inside the same transaction. This is a no-op
            # (one sqlite_master lookup) unless someone has run
            # `claude-code-log serve` and built an index, so users who never
            # search pay essentially nothing — and those who do never meet a
            # stale index, because the file's old rows go out with its old
            # messages rather than waiting for the next server start.
            # Inside a hierarchy pass the tokenising would run under the
            # write lock in every worker, so the pass defers it to one
            # catch-up at its end (`catch_up_search_index`).
            from .search import (
                auto_index_enabled,
                index_maintenance_deferred,
                reindex_files,
            )

            if auto_index_enabled() and not index_maintenance_deferred():
                reindex_files(conn, [file_id], commit=False)

            self._update_last_updated(conn)

    def _file_record(
        self,
        jsonl_path: Path,
        source_stat: os.stat_result,
        message_count: int,
        subagents_fp: Optional[str],
        image_bytes: int = 0,
    ) -> Dict[str, Any]:
        """A file's ``cached_files`` columns as of a parse, by name."""
        return {
            "file_name": jsonl_path.name,
            "file_path": str(jsonl_path),
            "source_mtime": source_stat.st_mtime,
            "source_size": source_stat.st_size,
            "cached_mtime": datetime.now().timestamp(),
            "message_count": message_count,
            "subagents_fingerprint": subagents_fp,
            "content_version": content_schema_version(),
            "image_bytes": image_bytes,
        }

    def _file_id_under_lock(self, conn: sqlite3.Connection, file_name: str) -> int:
        """The id of a file record that was just written on ``conn``."""
        row = conn.execute(
            "SELECT id FROM cached_files WHERE project_id = ? AND file_name = ?",
            (self._project_id, file_name),
        ).fetchone()
        return row["id"]

    def _replace_file_rows(
        self,
        conn: sqlite3.Connection,
        jsonl_path: Path,
        serialized_entries: List[Dict[str, Any]],
        source_stat: os.stat_result,
        subagents_fp: Optional[str],
        image_bytes: int = 0,
    ) -> int:
        """Write a file's record and its whole row set, under the caller's
        write lock; returns the file id."""
        record = self._file_record(
            jsonl_path, source_stat, len(serialized_entries), subagents_fp, image_bytes
        )
        conn.execute(
            _UPSERT_CACHED_FILE,
            (
                self._project_id,
                record["file_name"],
                record["file_path"],
                record["source_mtime"],
                record["source_size"],
                record["cached_mtime"],
                record["message_count"],
                record["subagents_fingerprint"],
                record["content_version"],
                record["image_bytes"],
            ),
        )
        file_id = self._file_id_under_lock(conn, jsonl_path.name)
        conn.execute("DELETE FROM messages WHERE file_id = ?", (file_id,))
        for serialized in serialized_entries:
            serialized["file_id"] = file_id
        _release_images_on_commit(conn, write_blobs(conn, serialized_entries))
        conn.executemany(_INSERT_MESSAGE, serialized_entries)
        return file_id

    def extend_cached_entries(
        self,
        jsonl_path: Path,
        all_entries: List[TranscriptEntry],
        appended: List[TranscriptEntry],
        subagents_fp: Optional[str] = None,
        source_stat: Optional[os.stat_result] = None,
        image_bytes: int = 0,
    ) -> bool:
        """Insert only ``appended``, leaving the file's existing rows in place.

        ``save_cached_entries`` deletes every row for a file and rewrites
        it, which costs a ``json.dumps`` + ``zlib.compress`` per entry —
        310 ms to add one line to a 39.7 MB session, and the largest item
        in a watch tick (work/watch-mode.md). When the caller can show the
        new entries are exactly the old ones plus a tail, only the tail
        needs writing.

        The caller owns that proof (a byte-verified file prefix, plus no
        agent splicing — see ``load_transcript``); this method owns the
        one part the caller cannot see, which is whether the *rows*
        still match what the caller thinks it wrote. Another process may
        have rewritten them since. Returns False whenever the row count
        disagrees, and the caller falls back to the full rewrite; that
        check is why the two stores cannot silently drift apart.

        ``source_stat`` is the file's identity AS OF THE PARSE, for the
        same reason as ``subagents_fp`` — see ``save_cached_entries``.
        """
        if self._project_id is None or not appended:
            return False
        expected_existing = len(all_entries) - len(appended)
        if expected_existing <= 0:
            return False

        if source_stat is None:
            source_stat = jsonl_path.stat()
        if subagents_fp is None:
            subagents_fp = subagents_fingerprint(jsonl_path)

        # Serialised before the lock for the same reason as in
        # `save_cached_entries`; the file id is filled in under it.
        appended_rows = [self._serialize_entry(entry, 0) for entry in appended]

        if self._refresh is not None:
            # Spooled as a tail; the row check runs at the merge, under
            # its lock, and a refusal there rewrites the file from the
            # entries kept here. A file already spooled in this scope
            # cannot take a tail (it has rows of its own in the spool
            # the check would not see); it is saved whole instead.
            if self._refresh.spool.has(jsonl_path.name):
                return False
            self._refresh.spool.add(
                self._file_record(
                    jsonl_path, source_stat, len(all_entries), subagents_fp, image_bytes
                ),
                appended_rows,
                mode="append",
                expected_existing=expected_existing,
            )
            self._refresh.appends[jsonl_path.name] = (
                jsonl_path,
                all_entries,
                subagents_fp,
                source_stat,
                image_bytes,
            )
            return True

        with self._get_connection() as conn, write_transaction(conn):
            # The count and the insert have to be one transaction, and
            # `write_transaction` opens it with `BEGIN IMMEDIATE`: Python's
            # sqlite3 would otherwise open one on the first *write*, not on
            # the count's SELECT, so another writer sharing the cache (a
            # second `watch`, or a TUI beside one) could append in the window
            # between them and both appends land — the row check would have
            # refused had it seen them. A refusal writes nothing, so the
            # commit it ends with is empty. Inside a `batch()` scope already
            # in a transaction, that one covers it.
            appended_ok = self._append_under_lock(
                conn,
                jsonl_path,
                all_entries,
                appended_rows,
                expected_existing,
                source_stat,
                subagents_fp,
                image_bytes,
            )
            if appended_ok and self._cold is not None:
                self._cold.written[jsonl_path.name] = self._file_record_identity(
                    conn, self._file_id_under_lock(conn, jsonl_path.name)
                )
            return appended_ok

    def _append_under_lock(
        self,
        conn: sqlite3.Connection,
        jsonl_path: Path,
        all_entries: List[TranscriptEntry],
        appended_rows: List[Dict[str, Any]],
        expected_existing: int,
        source_stat: os.stat_result,
        subagents_fp: Optional[str],
        image_bytes: int = 0,
    ) -> bool:
        """The checked append itself, run under the caller's write lock.

        ``appended_rows`` are the new entries already serialised, with a
        placeholder file id this fills in once it has looked the file up.
        """
        row = conn.execute(
            "SELECT id FROM cached_files WHERE project_id = ? AND file_name = ?",
            (self._project_id, jsonl_path.name),
        ).fetchone()
        if row is None:
            return False
        file_id = row["id"]

        count = conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE file_id = ?", (file_id,)
        ).fetchone()["n"]
        if count != expected_existing:
            return False

        record = self._file_record(
            jsonl_path, source_stat, len(all_entries), subagents_fp, image_bytes
        )
        conn.execute(
            _UPDATE_CACHED_FILE,
            (
                record["file_path"],
                record["source_mtime"],
                record["source_size"],
                record["cached_mtime"],
                record["message_count"],
                record["subagents_fingerprint"],
                record["content_version"],
                record["image_bytes"],
                file_id,
            ),
        )
        _release_images_on_commit(conn, write_blobs(conn, appended_rows))
        conn.executemany(
            _INSERT_MESSAGE, [{**row, "file_id": file_id} for row in appended_rows]
        )

        # The index still refreshes the whole file: `reindex_files`
        # deletes and re-adds its rows, and an append-only variant
        # would need its own correctness argument. Only users who have
        # built an index pay it, exactly as before — and a hierarchy
        # pass defers it to its end, as `save_cached_entries` does.
        from .search import (
            auto_index_enabled,
            index_maintenance_deferred,
            reindex_files,
        )

        if auto_index_enabled() and not index_maintenance_deferred():
            reindex_files(conn, [file_id], commit=False)

        self._update_last_updated(conn)
        return True

    def update_session_cache(self, session_data: Dict[str, SessionCacheData]) -> None:
        """Update cached session information."""
        if self._project_id is None:
            return

        def write(conn: sqlite3.Connection) -> None:
            for session_id, data in session_data.items():
                conn.execute(
                    """
                    INSERT INTO sessions (
                        project_id, session_id, summary, first_timestamp, last_timestamp,
                        message_count, first_user_message, cwd,
                        total_input_tokens, total_output_tokens,
                        total_cache_creation_tokens, total_cache_read_tokens,
                        team_name, ai_title, hidden, residual_count,
                        peak_context_tokens
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(project_id, session_id) DO UPDATE SET
                        summary = excluded.summary,
                        first_timestamp = excluded.first_timestamp,
                        last_timestamp = excluded.last_timestamp,
                        message_count = excluded.message_count,
                        first_user_message = excluded.first_user_message,
                        cwd = excluded.cwd,
                        total_input_tokens = excluded.total_input_tokens,
                        total_output_tokens = excluded.total_output_tokens,
                        total_cache_creation_tokens = excluded.total_cache_creation_tokens,
                        total_cache_read_tokens = excluded.total_cache_read_tokens,
                        team_name = excluded.team_name,
                        ai_title = excluded.ai_title,
                        hidden = excluded.hidden,
                        residual_count = excluded.residual_count,
                        peak_context_tokens = excluded.peak_context_tokens
                    """,
                    (
                        self._project_id,
                        session_id,
                        # Scrub surrogate-bearing strings before binding —
                        # sqlite3 raises UnicodeEncodeError on lone
                        # surrogates that surrogateescape-decoded JSONL
                        # may have leaked into these text fields. (#139)
                        scrub_surrogates(data.summary),
                        data.first_timestamp,
                        data.last_timestamp,
                        data.message_count,
                        scrub_surrogates(data.first_user_message),
                        scrub_surrogates(data.cwd),
                        data.total_input_tokens,
                        data.total_output_tokens,
                        data.total_cache_creation_tokens,
                        data.total_cache_read_tokens,
                        scrub_surrogates(data.team_name),
                        scrub_surrogates(data.ai_title),
                        1 if data.hidden else 0,
                        data.residual_count or 0,
                        data.peak_context_tokens,
                    ),
                )

            self._update_last_updated(conn)

        self._write_or_defer(write)

    def update_project_aggregates(
        self,
        total_message_count: int,
        total_input_tokens: int,
        total_output_tokens: int,
        total_cache_creation_tokens: int,
        total_cache_read_tokens: int,
        earliest_timestamp: str,
        latest_timestamp: str,
    ) -> None:
        """Update project-level aggregate information.

        The last write of a refresh, after every entry write and the
        session rows and sidecar derived from them; inside an
        ``atomic_refresh`` scope it commits with them.
        """
        if self._project_id is None:
            return

        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE projects SET
                    total_message_count = ?,
                    total_input_tokens = ?,
                    total_output_tokens = ?,
                    total_cache_creation_tokens = ?,
                    total_cache_read_tokens = ?,
                    earliest_timestamp = ?,
                    latest_timestamp = ?,
                    last_updated = ?
                WHERE id = ?
                """,
                (
                    total_message_count,
                    total_input_tokens,
                    total_output_tokens,
                    total_cache_creation_tokens,
                    total_cache_read_tokens,
                    earliest_timestamp,
                    latest_timestamp,
                    datetime.now().isoformat(),
                    self._project_id,
                ),
            )

        cold = self._cold
        if cold is not None and self._refresh is None:
            # A cold build's last write: if another writer moved a file
            # since the build read or wrote it, the session rows already
            # written may describe an older view; leave the project
            # unfinished for the next run instead (`cold_build`).
            def guarded(conn: sqlite3.Connection) -> None:
                if self._moved_files(conn, cold.records, cold.written):
                    self._mark_refresh_unfinished(conn)
                else:
                    write(conn)

            self._write_or_defer(guarded)
            return
        self._write_or_defer(write)

    def save_session_sidecar(self, sidecar: SessionSidecar) -> None:
        """Persist the cross-session sidecar (migration 008), wholesale.

        Called at the end of every full directory load, inside the same
        ``batch()`` scope as the per-file cache writes, so the sidecar is
        exactly as fresh as ``cached_files``: whenever ``get_modified_files``
        reports nothing modified, a present sidecar describes the current
        source tree. Delete + insert in one transaction — a crash leaves
        either the old sidecar or the new one, never a mix, and the
        ``sidecar_state`` marker row is only written alongside the rows it
        vouches for.
        """
        if self._project_id is None or self._read_only:
            return

        def write(conn: sqlite3.Connection) -> None:
            pid = self._project_id
            conn.execute("DELETE FROM session_parents WHERE project_id = ?", (pid,))
            conn.execute("DELETE FROM junction_uuids WHERE project_id = ?", (pid,))
            conn.execute("DELETE FROM dedup_winners WHERE project_id = ?", (pid,))
            conn.executemany(
                """INSERT INTO session_parents
                   (project_id, session_id, parent_session_id, attachment_uuid)
                   VALUES (?, ?, ?, ?)""",
                [
                    (pid, sid, parent, attachment)
                    for sid, (parent, attachment) in sidecar.parents.items()
                ],
            )
            conn.executemany(
                """INSERT INTO junction_uuids
                   (project_id, uuid, session_id, target_session_id, seq)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (pid, uuid, session_id, target, seq)
                    for uuid, (session_id, targets) in sidecar.junctions.items()
                    for seq, target in enumerate(targets)
                ],
            )
            conn.executemany(
                """INSERT INTO dedup_winners (project_id, uuid, winner_session_id)
                   VALUES (?, ?, ?)""",
                [(pid, uuid, winner) for uuid, winner in sidecar.dedup_winners.items()],
            )
            conn.execute(
                """INSERT INTO sidecar_state (project_id, populated_at)
                   VALUES (?, ?)
                   ON CONFLICT(project_id) DO UPDATE SET
                       populated_at = excluded.populated_at""",
                (pid, datetime.now().isoformat()),
            )

        self._write_or_defer(write, sidecar=True)

    def load_session_sidecar(self) -> Optional[SessionSidecar]:
        """Load the cross-session sidecar, or None when never populated.

        ``None`` (no ``sidecar_state`` row — e.g. a cache built before
        migration 008, or a project never fully loaded since) tells the
        caller to decline the session-scoped path and fall back to a full
        load, which repopulates the sidecar. An *empty* sidecar with a
        state row is a valid answer: most projects have no cross-session
        coupling at all.
        """
        if self._project_id is None:
            return None

        with self._get_connection() as conn:
            pid = self._project_id
            state = conn.execute(
                "SELECT 1 FROM sidecar_state WHERE project_id = ?", (pid,)
            ).fetchone()
            if state is None:
                return None

            parents: dict[str, tuple[Optional[str], Optional[str]]] = {}
            for row in conn.execute(
                """SELECT session_id, parent_session_id, attachment_uuid
                   FROM session_parents WHERE project_id = ?""",
                (pid,),
            ):
                parents[row["session_id"]] = (
                    row["parent_session_id"],
                    row["attachment_uuid"],
                )

            junctions: dict[str, tuple[str, list[str]]] = {}
            for row in conn.execute(
                """SELECT uuid, session_id, target_session_id
                   FROM junction_uuids WHERE project_id = ?
                   ORDER BY uuid, seq""",
                (pid,),
            ):
                entry = junctions.setdefault(row["uuid"], (row["session_id"], []))
                entry[1].append(row["target_session_id"])

            dedup_winners: dict[str, str] = {}
            for row in conn.execute(
                "SELECT uuid, winner_session_id FROM dedup_winners WHERE project_id = ?",
                (pid,),
            ):
                dedup_winners[row["uuid"]] = row["winner_session_id"]

        return SessionSidecar(
            parents=parents, junctions=junctions, dedup_winners=dedup_winners
        )

    def get_session_file_map(
        self, session_ids: Optional[Iterable[str]] = None
    ) -> Dict[str, set[str]]:
        """``{session_id: {file_name, ...}}`` from the cached messages table.

        Which source files hold each session's entries. Usually 1:1 with
        the ``<session-id>.jsonl`` naming, but not always — real archives
        contain files whose entries span two sessions (a continuation
        written into the previous session's file), and sessions with no
        file of their own. The session-scoped incremental path loads by
        this map instead of by filename stem for exactly that reason.

        Entries with a NULL session_id (summaries) are skipped; agent
        file rows are included and it is the caller's business to know
        that ``agent-*`` files load via trunk-file recursion.

        ``session_ids`` limits the map to those sessions. Every caller in
        a conversion asks about a handful (the stale ones, a refresh's
        closure), and the whole map walks every row in the project: on a
        93k-row project 9 ms, and 33 ms through a refresh scope's
        overlay, against 0.6 ms for three sessions by
        ``idx_messages_project_session_ts``.
        """
        if self._project_id is None:
            return {}

        result: Dict[str, set[str]] = {}
        query = """SELECT DISTINCT m.session_id, cf.file_name
                   FROM messages m JOIN cached_files cf ON m.file_id = cf.id
                   WHERE m.project_id = ? AND m.session_id {}"""
        if session_ids is None:
            batches = [(query.format("IS NOT NULL"), ())]
        else:
            wanted = sorted(set(session_ids))
            batches = [
                (query.format(f"IN ({','.join('?' * len(chunk))})"), tuple(chunk))
                for chunk in (
                    wanted[i : i + self._IN_CHUNK]
                    for i in range(0, len(wanted), self._IN_CHUNK)
                )
            ]
        with self._get_connection() as conn:
            for sql, args in batches:
                for row in conn.execute(sql, (self._project_id, *args)):
                    result.setdefault(row["session_id"], set()).add(row["file_name"])
        return result

    # ----- Incremental cache refresh queries (stage 4) -----------------
    # All of these are metadata projections over the messages table —
    # the point is answering coupling/identity questions *without*
    # materializing entries. See work/render-format-once.md, stage-4
    # design, for who consumes what.

    _IN_CHUNK = 500

    _RESIDUAL_TYPES = ("summary", "ai-title", "attachment")

    def get_cached_file_names(self) -> set[str]:
        """Every file name the cache has rows for (trunk + agent files)."""
        if self._project_id is None:
            return set()
        with self._get_connection() as conn:
            return {
                row["file_name"]
                for row in conn.execute(
                    "SELECT file_name FROM cached_files WHERE project_id = ?",
                    (self._project_id,),
                )
            }

    def image_bytes_by_file(self) -> Dict[str, int]:
        """Per cached file of the project, how much of its text its parse
        did not keep in memory (images, `image_store.take_images`); files
        recorded before migration 018, or with no image, are left out."""
        if self._project_id is None:
            return {}
        try:
            with self._get_connection() as conn:
                return {
                    row["file_name"]: int(row["image_bytes"])
                    for row in conn.execute(
                        "SELECT file_name, image_bytes FROM cached_files"
                        " WHERE project_id = ? AND image_bytes > 0",
                        (self._project_id,),
                    )
                }
        except sqlite3.Error:
            return {}

    def get_file_states(self, file_names: List[str]) -> Dict[str, CachedFileState]:
        """Identity-relevant cached state per file (see CachedFileState).

        Files without cached rows simply have no key in the result —
        that is the "new file" signature.

        Resolves names to ``file_id`` first and filters the messages
        table on that, rather than joining ``cached_files`` and filtering
        on ``file_name``. The join form gives SQLite no indexed way in:
        it falls back to ``idx_messages_project_timestamp`` and walks
        every row in the project, which on a real archive is ~16 ms a
        call to read a handful of files. Filtering on ``file_id`` uses
        ``idx_messages_file`` and the same call measures 0.0 ms.
        """
        result: Dict[str, CachedFileState] = {}
        if self._project_id is None or not file_names:
            return result
        with self._get_connection() as conn:
            names_by_id: Dict[int, str] = {}
            for i in range(0, len(file_names), self._IN_CHUNK):
                chunk = file_names[i : i + self._IN_CHUNK]
                placeholders = ",".join("?" * len(chunk))
                for row in conn.execute(
                    f"""SELECT id, file_name FROM cached_files
                        WHERE project_id = ? AND file_name IN ({placeholders})""",
                    (self._project_id, *chunk),
                ):
                    names_by_id[row["id"]] = row["file_name"]

            file_ids = sorted(names_by_id)
            for i in range(0, len(file_ids), self._IN_CHUNK):
                chunk_ids = file_ids[i : i + self._IN_CHUNK]
                placeholders = ",".join("?" * len(chunk_ids))
                # Ordering within a file is what matters — row_fingerprints
                # is positional — and `file_id, id` gives it.
                for row in conn.execute(
                    f"""SELECT file_id, session_id, _uuid, _parent_uuid,
                               _request_id, type, _leaf_uuid, content
                        FROM messages
                        WHERE file_id IN ({placeholders})
                        ORDER BY file_id, id""",
                    chunk_ids,
                ):
                    # Not `setdefault(name, CachedFileState())`: its default
                    # is built for every row, and a CachedFileState deep-
                    # copies eight mutable defaults on construction.
                    name = names_by_id[row["file_id"]]
                    state = result.get(name)
                    if state is None:
                        state = result[name] = CachedFileState()
                    state.row_fingerprints.append(
                        hashlib.sha256(bytes(row["content"])).digest()
                    )
                    row_type = row["type"]
                    if row_type == "summary":
                        if row["_leaf_uuid"]:
                            state.summary_leaf_uuids.add(row["_leaf_uuid"])
                    elif row_type == "ai-title":
                        if row["session_id"]:
                            state.ai_title_sessions.add(row["session_id"])
                    if row["session_id"]:
                        state.sessions.add(row["session_id"])
                    if row["_uuid"]:
                        state.uuids.add(row["_uuid"])
                    if row["_parent_uuid"]:
                        state.parent_uuids.add(row["_parent_uuid"])
                    if row["_request_id"]:
                        state.request_ids.add(row["_request_id"])
                    if row_type in self._RESIDUAL_TYPES:
                        state.type_counts[row_type] = (
                            state.type_counts.get(row_type, 0) + 1
                        )

            # A cached file whose rows are all filtered (e.g. an empty
            # file) still needs a key, or it would read as "new". The
            # name resolution above already enumerated exactly those
            # files, so no second query is needed.
            for name in names_by_id.values():
                if name not in result:
                    result[name] = CachedFileState()
        return result

    def get_parent_uuid_dependents(self, uuids: List[str]) -> Dict[str, set[str]]:
        """Return sessions whose entries reference any named parent UUID.

        This is the inverse edge of :meth:`get_uuid_owners`. A newly added
        UUID can resolve an orphan already cached in an untouched file, so
        the incremental DAG closure needs both directions.
        """
        result: Dict[str, set[str]] = {}
        if self._project_id is None or not uuids:
            return result
        with self._get_connection() as conn:
            for i in range(0, len(uuids), self._IN_CHUNK):
                chunk = uuids[i : i + self._IN_CHUNK]
                placeholders = ",".join("?" * len(chunk))
                # `session_id IS NOT NULL` is filtered in Python, not SQL:
                # as a SQL predicate it lets the planner satisfy the query
                # with the (project_id, session_id, …) index as a range
                # scan over every session-bearing row, instead of seeking
                # the handful of uuids asked for. See `get_uuid_owners`.
                for row in conn.execute(
                    f"""SELECT _parent_uuid, session_id FROM messages
                        WHERE project_id = ? AND _parent_uuid IN ({placeholders})""",
                    (self._project_id, *chunk),
                ):
                    if row["session_id"] is not None:
                        result.setdefault(row["_parent_uuid"], set()).add(
                            row["session_id"]
                        )
        return result

    def get_uuid_owners(self, uuids: List[str]) -> Dict[str, set[Tuple[str, str]]]:
        """``{uuid: {(session_id, entry_type), ...}}`` across the project.

        The coupling-closure query: which sessions hold copies of these
        uuids (dedup partners / attachment-point owners), and of what
        entry type (the attachment-dedup decline guard).
        """
        result: Dict[str, set[Tuple[str, str]]] = {}
        if self._project_id is None or not uuids:
            return result
        with self._get_connection() as conn:
            for i in range(0, len(uuids), self._IN_CHUNK):
                chunk = uuids[i : i + self._IN_CHUNK]
                placeholders = ",".join("?" * len(chunk))
                # The `session_id IS NOT NULL` filter is applied in Python
                # rather than SQL, and the difference is not cosmetic: as a
                # SQL predicate SQLite can satisfy it from
                # `idx_messages_project_session_ts` as a range scan —
                # walking every session-bearing row in the project — and
                # prefers that to seeking the uuids actually asked for.
                # Measured on a 38,706-row archive, 500 uuids: **17.2 ms
                # with the predicate in SQL, 0.9 ms without**.
                for row in conn.execute(
                    f"""SELECT _uuid, session_id, type FROM messages
                        WHERE project_id = ? AND _uuid IN ({placeholders})""",
                    (self._project_id, *chunk),
                ):
                    if row["session_id"] is not None:
                        result.setdefault(row["_uuid"], set()).add(
                            (row["session_id"], row["type"])
                        )
        return result

    def get_request_id_entries(
        self, rids: List[str]
    ) -> Dict[str, set[Tuple[str, str]]]:
        """``{request_id: {(uuid, session_id), ...}}`` across the project.

        The refresh's token-attribution guard needs the uuid alongside
        the session: a requestId spanning sessions via *the same* uuid
        is a dedup-resolved replay (only the winner's copy survives to
        be counted), while distinct uuids mean genuinely independent
        surviving copies whose D1 attribution depends on global order.
        """
        result: Dict[str, set[Tuple[str, str]]] = {}
        if self._project_id is None or not rids:
            return result
        with self._get_connection() as conn:
            for i in range(0, len(rids), self._IN_CHUNK):
                chunk = rids[i : i + self._IN_CHUNK]
                placeholders = ",".join("?" * len(chunk))
                # Filtered in Python for the reason `get_uuid_owners` gives.
                for row in conn.execute(
                    f"""SELECT _request_id, _uuid, session_id FROM messages
                        WHERE project_id = ? AND _request_id IN ({placeholders})""",
                    (self._project_id, *chunk),
                ):
                    if row["session_id"] is not None:
                        result.setdefault(row["_request_id"], set()).add(
                            (row["_uuid"] or "", row["session_id"])
                        )
        return result

    def get_session_request_ids(self, session_ids: List[str]) -> set[str]:
        """Every requestId carried by entries of the named sessions."""
        result: set[str] = set()
        if self._project_id is None or not session_ids:
            return result
        with self._get_connection() as conn:
            for i in range(0, len(session_ids), self._IN_CHUNK):
                chunk = session_ids[i : i + self._IN_CHUNK]
                placeholders = ",".join("?" * len(chunk))
                for row in conn.execute(
                    f"""SELECT DISTINCT _request_id FROM messages
                        WHERE project_id = ? AND session_id IN ({placeholders})
                          AND _request_id IS NOT NULL""",
                    (self._project_id, *chunk),
                ):
                    result.add(row["_request_id"])
        return result

    def get_metadata_target_files(self) -> List[Tuple[str, Optional[str], str]]:
        """Summary / ai-title rows as ``(type, target, file_name)``.

        ``target`` is the summary's leafUuid (resolve to a session via
        ``get_uuid_owners``) or the ai-title's session_id. The refresh
        uses this to pull files holding cross-file metadata for closure
        sessions, so a partial ``prepare_session_summaries`` sees the
        same rows the full load would.
        """
        result: List[Tuple[str, Optional[str], str]] = []
        if self._project_id is None:
            return result
        with self._get_connection() as conn:
            for row in conn.execute(
                """SELECT m.type, m._leaf_uuid, m.session_id, cf.file_name
                   FROM messages m JOIN cached_files cf ON m.file_id = cf.id
                   WHERE m.project_id = ? AND m.type IN ('summary', 'ai-title')""",
                (self._project_id,),
            ):
                target = (
                    row["_leaf_uuid"] if row["type"] == "summary" else row["session_id"]
                )
                result.append((row["type"], target, row["file_name"]))
        return result

    def get_all_session_rows(self) -> Dict[str, SessionCacheData]:
        """Every persisted session row, hidden ones included.

        The delta basis for the incremental refresh's aggregate
        arithmetic — unlike ``get_cached_project_data``, which serves
        render-facing consumers and filters ``hidden = 0``.
        """
        result: Dict[str, SessionCacheData] = {}
        if self._project_id is None:
            return result
        with self._get_connection() as conn:
            for row in conn.execute(
                "SELECT * FROM sessions WHERE project_id = ?",
                (self._project_id,),
            ):
                result[row["session_id"]] = SessionCacheData(
                    session_id=row["session_id"],
                    summary=row["summary"],
                    ai_title=row["ai_title"] if "ai_title" in row.keys() else None,
                    first_timestamp=row["first_timestamp"],
                    last_timestamp=row["last_timestamp"],
                    message_count=row["message_count"],
                    first_user_message=row["first_user_message"],
                    cwd=row["cwd"],
                    total_input_tokens=row["total_input_tokens"],
                    total_output_tokens=row["total_output_tokens"],
                    total_cache_creation_tokens=row["total_cache_creation_tokens"],
                    total_cache_read_tokens=row["total_cache_read_tokens"],
                    peak_context_tokens=_row_peak(row),
                    team_name=row["team_name"] if "team_name" in row.keys() else None,
                    hidden=bool(row["hidden"]),
                    residual_count=row["residual_count"],
                )
        return result

    def abandon_session_sidecar(self, exc: BaseException) -> None:
        """Handle a sidecar write that failed with ``exc`` during a refresh.

        The failed write rolled back, so the previous sidecar still stands,
        and a refresh that went on to finish would vouch for it. Contention
        re-raises: the refresh fails, and the retry or the next run redoes
        it. Any other failure may recur on
        every run, so instead of failing the project forever this drops
        the ``sidecar_state`` row: every reader then declines to the full
        load, as for a cache that never had a sidecar, until an unfiltered
        full load writes one afresh. If that delete fails too, it raises.
        """
        if is_busy_database_error(exc):
            raise exc
        if self._project_id is None or self._read_only:
            return

        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                "DELETE FROM sidecar_state WHERE project_id = ?", (self._project_id,)
            )

        # Deferred inside an `atomic_refresh` scope like the write it
        # abandons: a refresh that then fails drops nothing either.
        self._write_or_defer(write)

    def merge_session_sidecar(
        self,
        parent_updates: Dict[str, Optional[Tuple[Optional[str], Optional[str]]]],
        junction_replacements: Dict[str, Tuple[str, List[str]]],
        winner_upserts: Dict[str, str],
    ) -> None:
        """Targeted sidecar maintenance for the incremental refresh.

        Unlike ``save_session_sidecar`` (wholesale delete + insert on a
        full load), this touches only the named facts: parent rows are
        replaced per session (None value = ensure absent), junction rows
        are replaced per uuid with the given ordered target list, winner
        rows are upserted per uuid. Everything else stands — the stage-4
        design's argument is that untouched facts remain valid under the
        append-only precondition. One transaction; ``sidecar_state`` is
        refreshed so the marker's timestamp reflects the merge.
        """
        if self._project_id is None or self._read_only:
            return

        def write(conn: sqlite3.Connection) -> None:
            pid = self._project_id
            for sid, value in parent_updates.items():
                conn.execute(
                    "DELETE FROM session_parents"
                    " WHERE project_id = ? AND session_id = ?",
                    (pid, sid),
                )
                if value is not None:
                    conn.execute(
                        """INSERT INTO session_parents
                           (project_id, session_id, parent_session_id,
                            attachment_uuid)
                           VALUES (?, ?, ?, ?)""",
                        (pid, sid, value[0], value[1]),
                    )
            for uuid, (owner_sid, targets) in junction_replacements.items():
                conn.execute(
                    "DELETE FROM junction_uuids WHERE project_id = ? AND uuid = ?",
                    (pid, uuid),
                )
                for seq, target in enumerate(targets):
                    conn.execute(
                        """INSERT INTO junction_uuids
                           (project_id, uuid, session_id, target_session_id, seq)
                           VALUES (?, ?, ?, ?, ?)""",
                        (pid, uuid, owner_sid, target, seq),
                    )
            for uuid, winner in winner_upserts.items():
                conn.execute(
                    """INSERT INTO dedup_winners (project_id, uuid, winner_session_id)
                       VALUES (?, ?, ?)
                       ON CONFLICT(project_id, uuid) DO UPDATE SET
                           winner_session_id = excluded.winner_session_id""",
                    (pid, uuid, winner),
                )
            conn.execute(
                """INSERT INTO sidecar_state (project_id, populated_at)
                   VALUES (?, ?)
                   ON CONFLICT(project_id) DO UPDATE SET
                       populated_at = excluded.populated_at""",
                (pid, datetime.now().isoformat()),
            )

        self._write_or_defer(write, sidecar=True)

    def has_activity_entries(self) -> bool:
        """Whether any cached entry of this project is a user, assistant or
        queue-operation entry (``utils.ACTIVITY_ENTRY_TYPES``): the
        incremental refresh's test for a project whose last activity falls
        back to its newest entry, which it leaves to the full refresh. Scans
        only this project's rows (its ``project_id`` index) and stops at the
        first match, so it is instant for any project with conversation in
        it. By type alone: a compaction's summary counts, which
        ``utils.is_activity_entry`` excludes, but a summary never comes
        without the conversation it summarises."""
        if self._project_id is None:
            return False
        from .utils import ACTIVITY_ENTRY_TYPES

        placeholders = ",".join("?" for _ in ACTIVITY_ENTRY_TYPES)
        with self._get_connection() as conn:
            row = conn.execute(
                f"SELECT 1 FROM messages WHERE project_id = ?"
                f" AND type IN ({placeholders}) LIMIT 1",
                (self._project_id, *sorted(ACTIVITY_ENTRY_TYPES)),
            ).fetchone()
        return row is not None

    def get_working_directories(self) -> List[str]:
        """Get list of working directories associated with this project.

        Queries distinct cwd values from sessions table.
        """
        if self._project_id is None:
            return []

        with self._get_connection() as conn:
            return self._get_working_directories(conn)

    def _get_working_directories(self, conn: sqlite3.Connection) -> List[str]:
        """get_working_directories() on an already-open connection."""
        rows = conn.execute(
            "SELECT DISTINCT cwd FROM sessions"
            " WHERE project_id = ? AND cwd IS NOT NULL AND hidden = 0",
            (self._project_id,),
        ).fetchall()
        return [row["cwd"] for row in rows]

    def get_modified_files(self, jsonl_files: List[Path]) -> List[Path]:
        """Get list of JSONL files that need to be reprocessed.

        Batched equivalent of calling is_file_cached() per file: one SQL
        query fetches every cached row (one connection open instead of
        one per file), and one scandir per parent directory rules out
        subagent-sidecar fingerprints, replacing the per-file query +
        directory probes that dominated freshness-check time on large
        archives (issue #12).
        """
        if not jsonl_files:
            return []
        if self._project_id is None:
            return list(jsonl_files)

        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT file_name, source_mtime, source_size,"
                " subagents_fingerprint, content_version"
                " FROM cached_files WHERE project_id = ?",
                (self._project_id,),
            ).fetchall()
        cached = {row["file_name"]: row for row in rows}

        # A session file's sidecars live under <parent>/<stem>/subagents,
        # so one scandir of the parent tells us which files can have a
        # non-empty fingerprint without any per-file stat probes.
        subdir_names: Dict[Path, set[str]] = {}

        # A flat subagents/ dir is every one of its agent files' sibling
        # dir: scan it once per check, not once per agent file.
        dir_scans: Dict[Path, _DirScan] = {}

        def scan(directory: Path) -> _DirScan:
            found = dir_scans.get(directory)
            if found is None:
                found = dir_scans[directory] = _DirScan(directory)
            return found

        def current_fp(jsonl_file: Path, scope: Optional[frozenset[str]]) -> str:
            parent = jsonl_file.parent
            if parent.name == "subagents":
                # Agent file in a subagents dir: its sidecars sit next to
                # it, so the full fingerprint scan is required.
                return SubagentsSnapshot(jsonl_file, scan).fingerprint(scope)
            names = subdir_names.get(parent)
            if names is None:
                try:
                    with os.scandir(parent) as entries:
                        names = {e.name for e in entries if e.is_dir()}
                except OSError:
                    names = set[str]()
                subdir_names[parent] = names
            return (
                subagents_fingerprint(jsonl_file, scope)
                if jsonl_file.stem in names
                else ""
            )

        modified: List[Path] = []
        for jsonl_file in jsonl_files:
            row = cached.get(jsonl_file.name)
            if row is None:
                modified.append(jsonl_file)
                continue

            try:
                # One stat serves both checks — st_size rides along free.
                source_stat = jsonl_file.stat()
            except OSError:
                # Missing file: same outcome as is_file_cached()'s
                # exists() check returning False.
                modified.append(jsonl_file)
                continue

            if not _cache_row_is_fresh(
                row,
                source_stat.st_mtime,
                lambda scope, file=jsonl_file: current_fp(file, scope),
                source_stat.st_size,
            ):
                modified.append(jsonl_file)

        return modified

    def cached_message_total(self) -> Optional[int]:
        """The project's cached ``total_message_count``; None without a row.

        One query, for a pass's plan: ``get_cached_project_data`` would
        load every session row to answer the same question.
        """
        if self._project_id is None:
            return None
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT total_message_count FROM projects WHERE id = ?",
                (self._project_id,),
            ).fetchone()
        return int(row["total_message_count"]) if row else None

    def get_cached_project_data(self) -> Optional[ProjectCache]:
        """Get the cached project data if available."""
        if self._project_id is None:
            return None

        with self._get_connection() as conn:
            # Get project data
            project_row = conn.execute(
                "SELECT * FROM projects WHERE id = ?", (self._project_id,)
            ).fetchone()

            if not project_row:
                return None

            # Get cached files
            file_rows = conn.execute(
                "SELECT * FROM cached_files WHERE project_id = ?", (self._project_id,)
            ).fetchall()

            cached_files: Dict[str, CachedFileInfo] = {}
            for row in file_rows:
                cached_files[row["file_name"]] = CachedFileInfo(
                    file_path=row["file_path"],
                    source_mtime=row["source_mtime"],
                    cached_mtime=row["cached_mtime"],
                    message_count=row["message_count"],
                )

            # Get sessions
            session_rows = conn.execute(
                "SELECT * FROM sessions WHERE project_id = ? AND hidden = 0",
                (self._project_id,),
            ).fetchall()

            sessions: Dict[str, SessionCacheData] = {}
            for row in session_rows:
                sessions[row["session_id"]] = SessionCacheData(
                    session_id=row["session_id"],
                    summary=row["summary"],
                    ai_title=row["ai_title"] if "ai_title" in row.keys() else None,
                    first_timestamp=row["first_timestamp"],
                    last_timestamp=row["last_timestamp"],
                    message_count=row["message_count"],
                    first_user_message=row["first_user_message"],
                    cwd=row["cwd"],
                    total_input_tokens=row["total_input_tokens"],
                    total_output_tokens=row["total_output_tokens"],
                    total_cache_creation_tokens=row["total_cache_creation_tokens"],
                    total_cache_read_tokens=row["total_cache_read_tokens"],
                    peak_context_tokens=_row_peak(row),
                    team_name=row["team_name"] if "team_name" in row.keys() else None,
                )

            # On the same connection: calling the public method here
            # would open a second connection per call.
            working_directories = self._get_working_directories(conn)

        return ProjectCache(
            version=project_row["version"],
            cache_created=project_row["cache_created"],
            last_updated=project_row["last_updated"],
            project_path=project_row["project_path"],
            cached_files=cached_files,
            total_message_count=project_row["total_message_count"],
            total_input_tokens=project_row["total_input_tokens"],
            total_output_tokens=project_row["total_output_tokens"],
            total_cache_creation_tokens=project_row["total_cache_creation_tokens"],
            total_cache_read_tokens=project_row["total_cache_read_tokens"],
            sessions=sessions,
            working_directories=working_directories,
            earliest_timestamp=project_row["earliest_timestamp"],
            latest_timestamp=project_row["latest_timestamp"],
        )

    def clear_cache(self) -> None:
        """Clear all cache data for this project."""
        if self._project_id is None:
            return

        with self._get_connection() as conn, write_transaction(conn):
            self._clear_project_data(conn)
            self._project_id = self._create_project(conn)

    def _is_cache_version_compatible(self, cache_version: str) -> bool:
        """Check if a cache version is compatible with the current library version."""
        if cache_version == self.library_version:
            return True

        # Define compatibility rules
        breaking_changes: dict[str, str] = {
            # 0.9.0 introduced _compact_ide_tags_for_preview() which transforms
            # first_user_message to use emoji indicators instead of raw IDE tags
            "0.8.0": "0.9.0",
            # 1.3.0 added handling for `ai-title` JSONL entries: existing
            # caches have a NULL `ai_title` column for every session until
            # JSONLs are re-ingested, so the project index keeps showing
            # the old session-id title until the cache is rebuilt.
            "1.2.0": "1.3.0",
            # 1.5.0 filters <local-command-caveat>-wrapped caveat messages
            # (Claude Code ≥ ~2.1) from session previews: caches built
            # earlier have the caveat text baked into first_user_message
            # for affected sessions.
            "1.4.0": "1.5.0",
            # 1.7.0 fixed the teammate prompt-hash fallback, which only
            # looked at ``Task`` tool_uses and so never fired for the
            # ``Agent`` spawn tool current Claude Code uses. Every cache
            # built up to and including 1.6.0 has the *unlinked* entry
            # list baked in — the subagent transcripts are simply absent
            # from them, and nothing about the source files changes to
            # trigger a reparse.
            "1.6.0": "1.7.0",
            # 1.7.1 replaces invalid transcript session/agent ids with a
            # quarantined stand-in where entries are read. Entry rows pass
            # through that check again on load, but the derived rows
            # (sessions, rendered-page records, the search index) of a
            # cache built earlier still hold the original ids.
            "1.7.0": "1.7.1",
        }

        cache_ver = version.parse(cache_version)
        current_ver = version.parse(self.library_version)

        for breaking_version_pattern, min_required in breaking_changes.items():
            min_required_ver = version.parse(min_required)

            if current_ver >= min_required_ver:
                if breaking_version_pattern.endswith(".x"):
                    major_minor = breaking_version_pattern[:-2]
                    if str(cache_ver).startswith(major_minor):
                        return False
                else:
                    breaking_ver = version.parse(breaking_version_pattern)
                    if cache_ver <= breaking_ver:
                        return False

        return True

    def get_cache_stats(self) -> Dict[str, Any]:
        """Get cache statistics for reporting."""
        if self._project_id is None:
            return {"cache_enabled": False}

        with self._get_connection() as conn:
            project_row = conn.execute(
                "SELECT * FROM projects WHERE id = ?", (self._project_id,)
            ).fetchone()

            file_count = conn.execute(
                "SELECT COUNT(*) as cnt FROM cached_files WHERE project_id = ?",
                (self._project_id,),
            ).fetchone()

            session_count = conn.execute(
                "SELECT COUNT(*) as cnt FROM sessions"
                " WHERE project_id = ? AND hidden = 0",
                (self._project_id,),
            ).fetchone()

        if not project_row:
            return {"cache_enabled": False}

        return {
            "cache_enabled": True,
            "cached_files_count": file_count["cnt"] if file_count else 0,
            "total_cached_messages": project_row["total_message_count"],
            "total_sessions": session_count["cnt"] if session_count else 0,
            "cache_created": project_row["cache_created"],
            "last_updated": project_row["last_updated"],
        }

    # ========== HTML Cache Methods ==========

    def get_html_cache(self, html_path: str) -> Optional[HtmlCacheEntry]:
        """Get HTML cache entry for a given path."""
        if self._project_id is None:
            return None

        with self._get_connection() as conn:
            row = conn.execute(
                """SELECT html_path, generated_at, source_session_id, message_count,
                          library_version, combined_linked
                   FROM html_cache
                   WHERE project_id = ? AND html_path = ?""",
                (self._project_id, html_path),
            ).fetchone()

        if not row:
            return None

        return HtmlCacheEntry(
            html_path=row["html_path"],
            generated_at=row["generated_at"],
            source_session_id=row["source_session_id"],
            message_count=row["message_count"] or 0,
            library_version=row["library_version"],
            combined_linked=row["combined_linked"],
        )

    def update_html_cache(
        self,
        html_path: str,
        session_id: Optional[str],
        message_count: int,
        combined_linked: Optional[bool] = None,
    ) -> None:
        """Update or insert HTML cache entry.

        ``combined_linked`` records whether the page was rendered with the
        combined-transcript back-link, so that a later run which changes
        that answer can mark the page stale (migration 013). None leaves
        the column NULL — the pre-013 state, read back as "already
        matching" — and is right for outputs that have no such link.
        """
        if self._project_id is None:
            return

        with self._get_connection() as conn, write_transaction(conn):
            conn.execute(
                """INSERT INTO html_cache
                   (project_id, html_path, generated_at, source_session_id, message_count, library_version, combined_linked)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(project_id, html_path)
                   DO UPDATE SET
                       generated_at = excluded.generated_at,
                       source_session_id = excluded.source_session_id,
                       message_count = excluded.message_count,
                       library_version = excluded.library_version,
                       combined_linked = excluded.combined_linked""",
                (
                    self._project_id,
                    html_path,
                    datetime.now().isoformat(),
                    session_id,
                    message_count,
                    self.library_version,
                    None if combined_linked is None else int(combined_linked),
                ),
            )

    def mark_rendered_from_window(self, html_path: str) -> None:
        """Record that ``html_path`` was just written from a date window.

        A ``--from-date``/``--to-date`` run writes an output file with only
        the messages inside its window, so no message count describes it:
        the file's rows (its ``html_cache`` row, and its ``html_pages`` row
        when it is page 1 of a paginated project, which shares the combined
        file's name) get a count no session or project can have, and the
        next run without a window reads the file as stale. The rows stay,
        rather than being deleted, so the project keeps its page count and
        its pagination.
        """
        if self._project_id is None:
            return

        with self._get_connection() as conn, write_transaction(conn):
            for table in ("html_cache", "html_pages"):
                conn.execute(
                    f"""UPDATE {table} SET message_count = -1
                        WHERE project_id = ? AND html_path = ?""",
                    (self._project_id, html_path),
                )

    def is_transcript_stale(
        self,
        html_path: str,
        session_id: Optional[str] = None,
        output_dir: Optional[Path] = None,
        combined_linked: Optional[bool] = None,
        theme: str = "default",
    ) -> tuple[bool, str]:
        """Check if a rendered output file needs regeneration.

        Despite the historical "html" naming, this works for any output
        format: cache rows are keyed by the variant-specific filename
        (e.g. ``session-abc123.low.compact.md``) and the version sniff
        reads the same ``<!-- Generated by claude-code-log v… -->``
        marker that both the HTML and Markdown renderers emit.

        Args:
            html_path: Output filename (e.g., "session-abc123.html")
            session_id: Session ID for individual session files, None for combined
            output_dir: Directory the rendered file lives in. Defaults to
                the source project directory (legacy in-place layout);
                ``--output`` runs must pass their destination or the file
                check reports ``file_missing`` forever.
            combined_linked: Whether a session page rendered now would
                carry the combined back-link (see
                ``converter.combined_link_available``). A page rendered
                with the other answer is stale. None skips the check.
            theme: The HTML theme a page rendered now would carry
                (``utils.THEME_CHOICES``; Markdown callers pass the
                resolved ``utils.output_theme``). Themes share
                filenames, so the file's generator stamp is what tells
                them apart: a file stamped with another theme reports
                ``file_version_mismatch``.

        Returns:
            Tuple of (is_stale: bool, reason: str)
        """
        from .renderer import is_html_outdated

        if self._project_id is None:
            return True, "no_cache"

        # Get existing HTML cache entry
        html_cache = self.get_html_cache(html_path)
        if html_cache is None:
            return True, "not_cached"

        # Check library version in cache
        if html_cache.library_version != self.library_version:
            return True, "version_mismatch"

        if _combined_link_stale(html_cache.combined_linked, combined_linked):
            return True, "combined_link_changed"

        # Check if file exists and has correct version
        actual_file = (output_dir or self.project_path) / html_path
        if not actual_file.exists():
            return True, "file_missing"
        if is_html_outdated(actual_file, theme):
            return True, "file_version_mismatch"

        with self._get_connection() as conn:
            if session_id is not None:
                # For individual session HTML: check if session message count changed
                row = conn.execute(
                    """SELECT message_count FROM sessions
                       WHERE project_id = ? AND session_id = ? AND hidden = 0""",
                    (self._project_id, session_id),
                ).fetchone()

                if not row:
                    return True, "session_not_found"

                # Compare message counts
                if row["message_count"] != html_cache.message_count:
                    return True, "session_updated"
            else:
                # For combined transcript: check if total message count changed
                # This is more reliable than timestamp comparison, which can
                # trigger false positives when cache metadata is updated
                row = conn.execute(
                    """SELECT total_message_count FROM projects
                       WHERE id = ?""",
                    (self._project_id,),
                ).fetchone()

                if row and row["total_message_count"] != html_cache.message_count:
                    return True, "project_updated"

        return False, "up_to_date"

    def get_stale_sessions(
        self,
        valid_session_ids: Optional[set[str]] = None,
        variant: str = "",
        ext: str = "html",
        output_dir: Optional[Path] = None,
        combined_linked: Optional[bool] = None,
        theme: str = "default",
    ) -> List[tuple[str, str]]:
        """Get list of sessions whose rendered file needs regeneration.

        Args:
            valid_session_ids: If provided, only check sessions in this set.
                Sessions not in this set are considered "archived" (JSONL deleted)
                and are skipped to avoid perpetual staleness.
            variant: Filename variant infix (e.g. ``.low.compact``) and
            ext: extension — together they must reproduce the
                ``session-{id}{variant}.{ext}`` names the generation pass
                writes, or every session cache-misses ("not_cached") on
                every run and the project re-renders forever.
            output_dir: Where the rendered files live (``--output`` runs);
                defaults to the source project directory.
            combined_linked: Whether a session page rendered now would
                carry the combined back-link (see
                ``converter.combined_link_available``). A page rendered
                with the other answer is stale. None skips the check, for
                callers that don't render session pages.
            theme: The HTML theme the session pages would be rendered in
                now; a page stamped with another theme is stale
                (``file_version_mismatch``), as in ``is_transcript_stale``.

        Returns:
            List of (session_id, reason) tuples for sessions needing regeneration
        """
        if self._project_id is None:
            return []

        from .renderer import is_html_outdated

        stale_sessions: List[tuple[str, str]] = []
        base_dir = output_dir or self.project_path

        with self._get_connection() as conn:
            # Both tables are read whole, once, rather than per session.
            # `is_transcript_stale` issues two queries per call, so a
            # project with many sessions spent most of this function in
            # SQLite round-trips for rows it was going to read anyway
            # (work/watch-mode.md, C15). The per-session logic below is a
            # faithful inline of that method — same order of checks, same
            # reason strings — minus the queries.
            session_rows = conn.execute(
                """SELECT session_id, message_count FROM sessions
                   WHERE project_id = ? AND hidden = 0""",
                (self._project_id,),
            ).fetchall()
            html_rows = conn.execute(
                """SELECT html_path, message_count, library_version, combined_linked
                   FROM html_cache WHERE project_id = ?""",
                (self._project_id,),
            ).fetchall()
            html_cache = {
                r["html_path"]: (
                    r["message_count"] or 0,
                    r["library_version"],
                    r["combined_linked"],
                )
                for r in html_rows
            }

            for row in session_rows:
                session_id = row["session_id"]

                # Skip archived sessions (JSONL deleted but cache remains)
                if (
                    valid_session_ids is not None
                    and session_id not in valid_session_ids
                ):
                    continue

                html_path = f"session-{session_id}{variant}.{ext}"
                cached = html_cache.get(html_path)
                if cached is None:
                    stale_sessions.append((session_id, "not_cached"))
                    continue
                cached_count, cached_version, cached_linked = cached
                if cached_version != self.library_version:
                    stale_sessions.append((session_id, "version_mismatch"))
                    continue
                if _combined_link_stale(cached_linked, combined_linked):
                    stale_sessions.append((session_id, "combined_link_changed"))
                    continue
                actual_file = base_dir / html_path
                if not actual_file.exists():
                    stale_sessions.append((session_id, "file_missing"))
                    continue
                if is_html_outdated(actual_file, theme):
                    stale_sessions.append((session_id, "file_version_mismatch"))
                    continue
                # `session_not_found` cannot arise here — the candidate
                # list *is* the sessions table — so only the count check
                # remains of `is_transcript_stale`'s session branch.
                if row["message_count"] != cached_count:
                    stale_sessions.append((session_id, "session_updated"))

        return stale_sessions

    def get_archived_session_count(self, valid_session_ids: set[str]) -> int:
        """Count sessions in cache whose JSONL files have been deleted.

        These are preserved for potential future archiving/restore features.

        Args:
            valid_session_ids: Set of session IDs that currently exist in source data

        Returns:
            Number of archived (orphan) sessions
        """
        if self._project_id is None:
            return 0

        with self._get_connection() as conn:
            cached_rows = conn.execute(
                "SELECT session_id FROM sessions WHERE project_id = ? AND hidden = 0",
                (self._project_id,),
            ).fetchall()

            return sum(
                1 for row in cached_rows if row["session_id"] not in valid_session_ids
            )

    def get_archived_sessions(
        self, valid_session_ids: set[str]
    ) -> Dict[str, SessionCacheData]:
        """Get session data for archived sessions (cached but JSONL deleted).

        Args:
            valid_session_ids: Set of session IDs that currently exist in source data

        Returns:
            Dict mapping session_id to SessionCacheData for archived sessions
        """
        if self._project_id is None:
            return {}

        archived_sessions: Dict[str, SessionCacheData] = {}

        with self._get_connection() as conn:
            session_rows = conn.execute(
                "SELECT * FROM sessions WHERE project_id = ? AND hidden = 0",
                (self._project_id,),
            ).fetchall()

            for row in session_rows:
                session_id = row["session_id"]
                if session_id not in valid_session_ids:
                    archived_sessions[session_id] = SessionCacheData(
                        session_id=session_id,
                        summary=row["summary"],
                        ai_title=row["ai_title"] if "ai_title" in row.keys() else None,
                        first_timestamp=row["first_timestamp"],
                        last_timestamp=row["last_timestamp"],
                        message_count=row["message_count"],
                        first_user_message=row["first_user_message"],
                        cwd=row["cwd"],
                        total_input_tokens=row["total_input_tokens"],
                        total_output_tokens=row["total_output_tokens"],
                        total_cache_creation_tokens=row["total_cache_creation_tokens"],
                        total_cache_read_tokens=row["total_cache_read_tokens"],
                        peak_context_tokens=_row_peak(row),
                        team_name=row["team_name"]
                        if "team_name" in row.keys()
                        else None,
                    )

        return archived_sessions

    def export_session_to_jsonl(self, session_id: str) -> List[str]:
        """Export all message content JSONs for a session, for JSONL restoration.

        Args:
            session_id: The session ID to export

        Returns:
            List of JSON strings (one per line for JSONL file), compact format
        """
        if self._project_id is None:
            return []

        with self._get_connection() as conn:
            rows = conn.execute(
                """SELECT content, image_refs FROM messages
                   WHERE project_id = ? AND session_id = ?
                   ORDER BY timestamp NULLS LAST""",
                (self._project_id, session_id),
            ).fetchall()
            blobs = self._row_blobs(conn, rows)

        # Content is stored as compressed, compact JSON: decompress, and put
        # its images back (`cache_images`) where it has any.
        lines: List[str] = []
        for row in rows:
            text = zlib.decompress(row["content"]).decode("utf-8")
            if _row_has_images(row):
                content = json.loads(text)
                restore_images(content, blobs, missing_ok=True)
                text = json.dumps(content, separators=(",", ":"))
            lines.append(text)
        return lines

    def load_session_entries(self, session_id: str) -> List[TranscriptEntry]:
        """Load transcript entries for a session from cache.

        Used for rendering archived sessions to HTML/Markdown when
        the original JSONL file no longer exists.

        Args:
            session_id: The session ID to load

        Returns:
            List of TranscriptEntry objects for the session
        """
        if self._project_id is None:
            return []

        with self._get_connection() as conn:
            rows = conn.execute(
                """SELECT content, image_refs FROM messages
                   WHERE project_id = ? AND session_id = ?
                   ORDER BY timestamp NULLS LAST""",
                (self._project_id, session_id),
            ).fetchall()

        # An archived session may have no transcript left to parse again:
        # an image gone from the cache renders as a placeholder.
        return [self._deserialize_entry(row) for row in rows]

    # ========== Page Cache Methods (Pagination) ==========

    def get_page_size_config(self) -> Optional[int]:
        """Get the configured page size, if any pages exist.

        All pages in a project share the same page_size_config value.
        """
        if self._project_id is None:
            return None

        with self._get_connection() as conn:
            row = conn.execute(
                """SELECT page_size_config FROM html_pages
                   WHERE project_id = ?
                   LIMIT 1""",
                (self._project_id,),
            ).fetchone()

        return row["page_size_config"] if row else None

    def get_page_data(
        self, page_number: int, variant_suffix: str = ""
    ) -> Optional[PageCacheData]:
        """Get cache data for a specific page.

        Args:
            page_number: Page number (1-indexed).
            variant_suffix: Depth/compact variant infix (e.g. ``""``,
                ``".low"``, ``".low.compact"``). Each variant has its
                own pagination cache row.
        """
        if self._project_id is None:
            return None

        with self._get_connection() as conn:
            # Get page info
            page_row = conn.execute(
                """SELECT * FROM html_pages
                   WHERE project_id = ? AND variant_suffix = ?
                         AND page_number = ?""",
                (self._project_id, variant_suffix, page_number),
            ).fetchone()

            if not page_row:
                return None

            # Get sessions for this page
            session_rows = conn.execute(
                """SELECT session_id FROM page_sessions
                   WHERE page_id = ?
                   ORDER BY session_order ASC""",
                (page_row["id"],),
            ).fetchall()

            session_ids = [row["session_id"] for row in session_rows]

        return PageCacheData(
            page_number=page_row["page_number"],
            html_path=page_row["html_path"],
            page_size_config=page_row["page_size_config"],
            message_count=page_row["message_count"],
            session_ids=session_ids,
            first_session_id=page_row["first_session_id"],
            last_session_id=page_row["last_session_id"],
            first_timestamp=page_row["first_timestamp"],
            last_timestamp=page_row["last_timestamp"],
            total_input_tokens=page_row["total_input_tokens"] or 0,
            total_output_tokens=page_row["total_output_tokens"] or 0,
            total_cache_creation_tokens=page_row["total_cache_creation_tokens"] or 0,
            total_cache_read_tokens=page_row["total_cache_read_tokens"] or 0,
            generated_at=page_row["generated_at"],
            library_version=page_row["library_version"],
        )

    def get_all_pages(self) -> List[PageCacheData]:
        """Get all cached pages for this project."""
        if self._project_id is None:
            return []

        pages: List[PageCacheData] = []
        with self._get_connection() as conn:
            page_rows = conn.execute(
                """SELECT * FROM html_pages
                   WHERE project_id = ?
                   ORDER BY page_number ASC""",
                (self._project_id,),
            ).fetchall()

            for page_row in page_rows:
                session_rows = conn.execute(
                    """SELECT session_id FROM page_sessions
                       WHERE page_id = ?
                       ORDER BY session_order ASC""",
                    (page_row["id"],),
                ).fetchall()

                session_ids = [row["session_id"] for row in session_rows]

                pages.append(
                    PageCacheData(
                        page_number=page_row["page_number"],
                        html_path=page_row["html_path"],
                        page_size_config=page_row["page_size_config"],
                        message_count=page_row["message_count"],
                        session_ids=session_ids,
                        first_session_id=page_row["first_session_id"],
                        last_session_id=page_row["last_session_id"],
                        first_timestamp=page_row["first_timestamp"],
                        last_timestamp=page_row["last_timestamp"],
                        total_input_tokens=page_row["total_input_tokens"] or 0,
                        total_output_tokens=page_row["total_output_tokens"] or 0,
                        total_cache_creation_tokens=page_row[
                            "total_cache_creation_tokens"
                        ]
                        or 0,
                        total_cache_read_tokens=page_row["total_cache_read_tokens"]
                        or 0,
                        generated_at=page_row["generated_at"],
                        library_version=page_row["library_version"],
                    )
                )

        return pages

    def update_page_cache(
        self,
        page_number: int,
        html_path: str,
        page_size_config: int,
        session_ids: List[str],
        message_count: int,
        first_timestamp: Optional[str],
        last_timestamp: Optional[str],
        total_input_tokens: int,
        total_output_tokens: int,
        total_cache_creation_tokens: int,
        total_cache_read_tokens: int,
        variant_suffix: str = "",
    ) -> None:
        """Update or insert page cache entry.

        Args:
            variant_suffix: Depth/compact variant infix (e.g. ``""``,
                ``".low"``). Each variant owns its own cache row; the
                UNIQUE constraint is on (project_id, variant_suffix,
                page_number).
        """
        if self._project_id is None or not session_ids:
            return

        with self._get_connection() as conn, write_transaction(conn):
            # Insert or update page
            conn.execute(
                """INSERT INTO html_pages
                   (project_id, variant_suffix, page_number, html_path,
                    page_size_config, message_count,
                    first_session_id, last_session_id, first_timestamp, last_timestamp,
                    total_input_tokens, total_output_tokens,
                    total_cache_creation_tokens, total_cache_read_tokens,
                    generated_at, library_version)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(project_id, variant_suffix, page_number)
                   DO UPDATE SET
                       html_path = excluded.html_path,
                       page_size_config = excluded.page_size_config,
                       message_count = excluded.message_count,
                       first_session_id = excluded.first_session_id,
                       last_session_id = excluded.last_session_id,
                       first_timestamp = excluded.first_timestamp,
                       last_timestamp = excluded.last_timestamp,
                       total_input_tokens = excluded.total_input_tokens,
                       total_output_tokens = excluded.total_output_tokens,
                       total_cache_creation_tokens = excluded.total_cache_creation_tokens,
                       total_cache_read_tokens = excluded.total_cache_read_tokens,
                       generated_at = excluded.generated_at,
                       library_version = excluded.library_version""",
                (
                    self._project_id,
                    variant_suffix,
                    page_number,
                    html_path,
                    page_size_config,
                    message_count,
                    session_ids[0],
                    session_ids[-1],
                    first_timestamp,
                    last_timestamp,
                    total_input_tokens,
                    total_output_tokens,
                    total_cache_creation_tokens,
                    total_cache_read_tokens,
                    datetime.now().isoformat(),
                    self.library_version,
                ),
            )

            # Get the page ID
            row = conn.execute(
                """SELECT id FROM html_pages
                   WHERE project_id = ? AND variant_suffix = ?
                         AND page_number = ?""",
                (self._project_id, variant_suffix, page_number),
            ).fetchone()
            page_id = row["id"]

            # Delete existing session mappings
            conn.execute("DELETE FROM page_sessions WHERE page_id = ?", (page_id,))

            # Insert session mappings
            for order, session_id in enumerate(session_ids):
                conn.execute(
                    """INSERT INTO page_sessions (page_id, session_id, session_order)
                       VALUES (?, ?, ?)""",
                    (page_id, session_id, order),
                )

    def is_page_stale(
        self,
        page_number: int,
        page_size_config: int,
        variant_suffix: str = "",
        output_dir: Optional[Path] = None,
        expected_session_ids: Optional[List[str]] = None,
        theme: str = "default",
    ) -> tuple[bool, str]:
        """Check if a page needs regeneration.

        Args:
            page_number: The page number to check.
            page_size_config: The current page size configuration.
            variant_suffix: Depth/compact variant infix; each variant's
                cache is checked independently.
            output_dir: Directory the rendered page lives in. Defaults to
                the source project directory (legacy in-place layout);
                ``--output`` runs must pass their destination or the file
                check reports ``file_missing`` forever (mirrors
                ``is_transcript_stale``).
            expected_session_ids: The sessions this page should hold on
                *this* run, in render order. Every other check below reads
                the page's *cached* membership, so without this a page whose
                membership changed while its previously-held sessions stayed
                untouched reports ``up_to_date`` (see ``sessions_changed``).
            theme: The HTML theme the page would be rendered in now; a page
                stamped with another theme is stale
                (``file_version_mismatch``). Page rows are shared between
                themes (themes don't change filenames), so the stamp is the
                only theme-aware check.

        Returns:
            Tuple of (is_stale: bool, reason: str)
        """
        from .renderer import is_html_outdated

        if self._project_id is None:
            return True, "no_cache"

        page_data = self.get_page_data(page_number, variant_suffix)
        if page_data is None:
            return True, "not_cached"

        # Check if page size config changed
        if page_data.page_size_config != page_size_config:
            return True, "page_size_changed"

        # Check library version
        if page_data.library_version != self.library_version:
            return True, "version_mismatch"

        # Check if HTML file exists and has correct version
        actual_file = (output_dir or self.project_path) / page_data.html_path
        if not actual_file.exists():
            return True, "file_missing"
        if is_html_outdated(actual_file, theme):
            return True, "file_version_mismatch"

        # Check if the page's *membership* changed. The caller recomputes the
        # session→page assignment from scratch every run, so a page can gain,
        # lose, or reorder sessions while every session it previously held is
        # byte-for-byte untouched:
        #   - a brand-new session lands on the partially-filled last page;
        #   - a session imported with older timestamps sorts into the middle,
        #     shifting the contents of every page after it.
        # All the checks below (and above) read only the *cached* membership,
        # so they see nothing amiss and report `up_to_date` — the new sessions
        # then never get rendered into any page, and the combined output stays
        # frozen until the HTML is deleted by hand (issue #308).
        if (
            expected_session_ids is not None
            and list(expected_session_ids) != page_data.session_ids
        ):
            return True, "sessions_changed"

        # Check if any session on this page has changed
        with self._get_connection() as conn:
            # Build placeholders for IN clause
            placeholders = ",".join("?" for _ in page_data.session_ids)
            params = [self._project_id, *page_data.session_ids]

            row = conn.execute(
                f"""SELECT COUNT(*) as session_count,
                           COALESCE(SUM(message_count), 0) as total_messages,
                           MAX(last_timestamp) as max_timestamp
                    FROM sessions
                    WHERE project_id = ? AND session_id IN ({placeholders})""",
                params,
            ).fetchone()

            # Check if any sessions are missing
            if row["session_count"] != len(page_data.session_ids):
                return True, "session_missing"

            # Check if message count changed
            if row["total_messages"] != page_data.message_count:
                return True, "message_count_changed"

            # Check if last timestamp changed (session content updated)
            if row["max_timestamp"] != page_data.last_timestamp:
                return True, "timestamp_changed"

        return False, "up_to_date"

    def invalidate_all_pages(self) -> List[str]:
        """Delete all page cache entries for this project.

        Returns:
            List of HTML file paths that were invalidated (for cleanup)
        """
        if self._project_id is None:
            return []

        html_paths: List[str] = []

        with self._get_connection() as conn, write_transaction(conn):
            # Get all page paths before deleting
            rows = conn.execute(
                """SELECT html_path FROM html_pages WHERE project_id = ?""",
                (self._project_id,),
            ).fetchall()
            # The callers delete these files. A row is data from a cache
            # that may have been built elsewhere, so only a bare page name
            # is returned: never a path that could name a file outside the
            # project's output directory.
            html_paths = [
                row["html_path"] for row in rows if _is_bare_page_name(row["html_path"])
            ]

            # Delete all pages (cascade deletes page_sessions)
            conn.execute(
                "DELETE FROM html_pages WHERE project_id = ?", (self._project_id,)
            )

        return html_paths

    def get_page_count(self, variant_suffix: str = "") -> int:
        """Get the number of cached pages for this project and variant.

        Orphan-cleanup loops in the converter must pass the same
        ``variant_suffix`` used for rendering, otherwise they'd count
        pages across variants and delete live pages of another variant.
        """
        if self._project_id is None:
            return 0

        with self._get_connection() as conn:
            row = conn.execute(
                """SELECT COUNT(*) as cnt FROM html_pages
                   WHERE project_id = ? AND variant_suffix = ?""",
                (self._project_id, variant_suffix),
            ).fetchone()

        return row["cnt"] if row else 0

    def delete_session(self, session_id: str) -> bool:
        """Delete a session and its messages from cache.

        Args:
            session_id: The session ID to delete

        Returns:
            True if session was deleted, False if not found
        """
        if self._project_id is None:
            return False

        with self._get_connection() as conn, write_transaction(conn):
            # Check if session exists
            row = conn.execute(
                "SELECT id FROM sessions WHERE project_id = ? AND session_id = ?",
                (self._project_id, session_id),
            ).fetchone()

            if not row:
                return False

            # Delete messages for this session
            conn.execute(
                "DELETE FROM messages WHERE project_id = ? AND session_id = ?",
                (self._project_id, session_id),
            )

            # Delete HTML cache entries for this session
            conn.execute(
                "DELETE FROM html_cache WHERE project_id = ? AND source_session_id = ?",
                (self._project_id, session_id),
            )

            # Delete page_sessions entries referencing this session
            conn.execute(
                """DELETE FROM page_sessions WHERE session_id = ?
                   AND page_id IN (SELECT id FROM html_pages WHERE project_id = ?)""",
                (session_id, self._project_id),
            )

            # Delete cached_files entry for this session's JSONL file
            # File name pattern is {session_id}.jsonl
            conn.execute(
                "DELETE FROM cached_files WHERE project_id = ? AND file_name = ?",
                (self._project_id, f"{session_id}.jsonl"),
            )

            # Delete the session record
            conn.execute(
                "DELETE FROM sessions WHERE project_id = ? AND session_id = ?",
                (self._project_id, session_id),
            )

            self._update_last_updated(conn)

        return True

    def delete_project(self) -> bool:
        """Delete this project and all its data from cache.

        Returns:
            True if project was deleted, False if not found
        """
        if self._project_id is None:
            return False

        with self._get_connection() as conn, write_transaction(conn):
            # Cascade delete handles messages, sessions, cached_files, html_cache, html_pages
            conn.execute("DELETE FROM projects WHERE id = ?", (self._project_id,))

        self._project_id = None
        return True


def get_all_cached_projects(
    projects_dir: Path,
    db_path: Optional[Path] = None,
) -> List[tuple[str, bool]]:
    """Get all projects from cache, indicating which are archived.

    This is a standalone function that queries the cache database directly
    to find all project paths, without needing to instantiate CacheManager
    for each project.

    Args:
        projects_dir: Path to the projects directory (e.g., ~/.claude/projects)
        db_path: Optional explicit path to the cache database. If not provided,
            uses CLAUDE_CODE_LOG_CACHE_PATH env var or default location.

    Returns:
        List of (project_path, is_archived) tuples.
        is_archived is True if the project has no JSONL files but exists in cache.
    """
    # Priority: explicit db_path > env var > default location
    if db_path:
        actual_db_path = db_path
    else:
        actual_db_path = get_cache_db_path(projects_dir)

    if not actual_db_path.exists():
        return []

    result: List[tuple[str, bool]] = []

    try:
        conn = connect_existing_cache(actual_db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT project_path FROM projects ORDER BY project_path"
            ).fetchall()

            for row in rows:
                project_path = Path(row["project_path"])
                # Check if project has JSONL files (non-archived)
                has_jsonl = (
                    bool(list(project_path.glob("*.jsonl")))
                    if project_path.exists()
                    else False
                )
                # is_archived = project exists in cache but has no JSONL files
                is_archived = not has_jsonl
                result.append((row["project_path"], is_archived))
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as e:
        logger.debug("Failed to read cached projects from %s: %s", actual_db_path, e)

    return result


def find_session_in_cache(
    session_id: str,
    projects_dir: Path,
    db_path: Optional[Path] = None,
) -> list[tuple[str, str]]:
    """Find a session by ID or prefix across all projects in cache.

    Standalone function that queries the cache database directly.

    Args:
        session_id: Full session ID or prefix to match.
        projects_dir: Path to the projects directory (for default DB location).
        db_path: Optional explicit path to the cache database.

    Returns:
        List of (project_path, full_session_id) tuples for all matches.
    """
    actual_db_path = db_path or get_cache_db_path(projects_dir)
    if not actual_db_path.exists():
        return []

    try:
        conn = connect_existing_cache(actual_db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """SELECT p.project_path, s.session_id
                   FROM sessions s
                   JOIN projects p ON s.project_id = p.id
                   WHERE s.session_id = ? OR s.session_id LIKE ?
                   ORDER BY s.first_timestamp DESC""",
                (session_id, f"{session_id}%"),
            ).fetchall()
            return [(row["project_path"], row["session_id"]) for row in rows]
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as e:
        logger.debug("Failed to find session in cache: %s", e)
        return []


__all__ = [
    "CacheManager",
    "CachedFileInfo",
    "HtmlCacheEntry",
    "PageCacheData",
    "ProjectCache",
    "SessionCacheData",
    "find_session_in_cache",
    "get_all_cached_projects",
    "get_cache_db_path",
    "get_library_version",
]
