#!/usr/bin/env python3
"""Convert Claude transcript JSONL files to HTML."""

import bisect
import contextlib
import itertools
import json
import logging
import multiprocessing
import os
import re
import sys
import time
from collections import defaultdict
from collections.abc import Collection, Generator, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
import traceback
from urllib.parse import quote
from typing import Any, Dict, List, Optional, TextIO, TYPE_CHECKING, cast


if TYPE_CHECKING:
    from collections.abc import Iterable

    from .cache import CacheManager, SessionSidecar
    from .entry_store import ParsedEntryStore
    from .fragment_store import RenderFragmentStore
    from .providers.base import ProviderTokenTotals
    from .recent import RecentMemo
    from .render_pool import RenderPool

from .utils import (
    date_window_label,
    DEFAULT_THEME,
    output_theme,
    atomic_write_text,
    real_path_to_project_dirname,
    coalesce_trunk_session_id,
    collect_trunk_session_ids,
    format_timestamp_range,
    get_parent_session_id,
    is_activity_entry,
    get_project_display_name,
    is_agent_session,
    parse_date_bounds,
    turn_context_tokens,
    relative_href,
    resident_bytes,
    resident_transcript_bytes,
    should_use_as_session_starter,
    create_session_preview,
    get_warmup_session_ids,
    trunk_jsonl_files,
)
from .render_pool import RenderUnit, memory_capped_workers, resolve_render_jobs
from .write_queue import (
    WriteTurns,
    as_completed_watching_workers,
    install_write_turns,
)
from .render_dispatch import build_render_pool, dispatch_render_units
from .cache import (
    CacheManager,
    SessionCacheData,
    catch_up_search_index,
    checkpoint_wal,
    compact_cache,
    sweep_image_blobs,
    connection_lease,
    get_all_cached_projects,
    get_cache_db_path,
    get_library_version,
    is_busy_database_error,
    trim_oversized_wal,
)
from .parser import parse_timestamp
from .factories import create_transcript_entry
from .image_store import BASE64_MARK, REF_MARK, releases_what_it_parses, take_images
from .transcript_ids import (
    is_plain_id,
    sanitize_entry_ids,
    session_file_name,
    session_path,
)
from .factories.teammate_factory import find_team_lead_body
from .models import (
    AiTitleTranscriptEntry,
    AttachmentTranscriptEntry,
    BaseTranscriptEntry,
    DEFAULT_DEPTH,
    RenderingDepth,
    PassthroughTranscriptEntry,
    TranscriptEntry,
    AssistantTranscriptEntry,
    QueueOperationTranscriptEntry,
    SummaryTranscriptEntry,
    SystemTranscriptEntry,
    ThinkingContent,
    UserTranscriptEntry,
    ToolResultContent,
    ToolUseContent,
)
from .dag import SessionTree, build_dag_from_entries, traverse_session_tree
from .renderer import (
    get_renderer,
    prepare_session_ai_titles,
    prepare_session_summaries,
)


@contextlib.contextmanager
def _dag_warnings_suppressed(silent: bool) -> Iterator[None]:
    """Temporarily raise the DAG module's log level under ``silent=True``.

    The DAG layer routes its cycle / multi-root / orphan diagnostics
    through ``logging`` (so users running with ``--debug`` still see
    them), but cache rebuilds and silent CLI flows shouldn't surface
    that noise. Bumping the logger level for the duration of the call
    suppresses the warnings without changing call signatures.
    """
    if not silent:
        yield
        return
    dag_logger = logging.getLogger("claude_code_log.dag")
    previous = dag_logger.level
    dag_logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        dag_logger.setLevel(previous)


# Internal Claude Code message types that carry no DAG fields and are
# dropped without warning. Unknown types outside this set are surfaced
# so we notice new kinds worth supporting (see the else branch in
# load_transcript). `progress` is not here because it has uuid+sessionId
# and participates in the DAG as a PassthroughTranscriptEntry.
SILENT_SKIP_TYPES: frozenset[str] = frozenset(
    {
        "file-history-snapshot",  # Internal file backup metadata
        "last-prompt",  # Trailing marker written as the last line of a .jsonl
        # Session metadata snapshots (positional state, no uuid/timestamp).
        # Recorded whenever Claude Code writes a state checkpoint to the
        # transcript; see #94 for the wider "propagate this state to
        # surrounding messages" follow-up.
        "permission-mode",  # {permissionMode: 'acceptEdits'|...}
        "mode",  # {mode: 'normal'|...}
        "custom-title",  # {customTitle: <str>}
        "agent-name",  # {agentName: <str>}
        "agent-color",  # {agentColor: <str>}
        # Written alongside a successful Artifact publish (#257):
        # {path, frameUrl, timestamp} maps the source file to the deployed
        # claude.ai page. No uuid; fully redundant with the Artifact
        # tool_result (same path and URL), which is rendered.
        "frame-link",
        # Written as the process exits: {startTime, totalDuration,
        # totalCostUSD, modelUsage, ...}, no uuid or timestamp. The recent
        # sessions page reads it from the file's tail (recent.session_exit).
        "cost-state",
    }
)


def get_file_extension(format: str) -> str:
    """Get the file extension for a format.

    Normalizes 'markdown' to 'md' for consistent file extensions.
    """
    return "md" if format in ("md", "markdown") else format


def _tracks_version_marker(format: str) -> bool:
    """Whether a format's freshness is tracked via the html_cache path.

    ``CacheManager.is_transcript_stale`` sniffs the shared
    ``<!-- Generated by claude-code-log v… -->`` comment (via
    ``is_html_outdated``) to decide whether an on-disk artifact is current.
    Only HTML and Markdown emit that marker; JSON carries its freshness in a
    top-level ``version`` field instead, checked by ``JsonRenderer.is_outdated``.
    Routing JSON through the marker sniff would report every file "outdated"
    and re-render it on every run — so JSON keeps the renderer-based fallback.
    """
    return format in ("html", "md", "markdown")


def get_index_filename(format: str) -> str:
    """Get the all-projects index filename for a format.

    JSON uses `all-projects-summary.json` so it doesn't collide with the
    per-project JSON exports; other formats use `index.{ext}`.
    """
    ext = get_file_extension(format)
    return "all-projects-summary.json" if ext == "json" else f"index.{ext}"


def _scan_sidechain_uuids(
    directory: Path, session_stems: Optional[list[str]] = None
) -> set[str]:
    """Collect UUIDs from sidechain/subagent files not loaded into the DAG.

    Some subagent files (e.g. aprompt_suggestion) are never referenced
    via agentId in the main session, so they aren't loaded by
    load_transcript(). Their UUIDs are needed to suppress false orphan
    warnings when main-chain entries reference sidechain parents.

    ``session_stems`` restricts the scan to the named sessions' sidecar
    directories — the session-scoped incremental path uses this so a
    partial load doesn't re-read every subagent file in the project just
    to suppress warnings.
    """
    uuids: set[str] = set()
    # ``*/subagents/*.jsonl`` covers ordinary sub-agent/teammate files;
    # ``*/subagents/workflows/*/*.jsonl`` covers dynamic-workflow side-channel
    # transcripts (issue #174) — their agent UUIDs are otherwise unseen and
    # would raise false orphan warnings. ``journal.jsonl`` has no ``uuid`` so
    # scanning it is harmless.
    if session_stems is None:
        workflow_files = directory.glob("*/subagents/workflows/*/*.jsonl")
        scan_files = itertools.chain(
            directory.glob("*/subagents/*.jsonl"), workflow_files
        )
    else:
        scan_files = itertools.chain.from_iterable(
            itertools.chain(
                (directory / stem / "subagents").glob("*.jsonl"),
                (directory / stem / "subagents" / "workflows").glob("*/*.jsonl"),
            )
            for stem in session_stems
        )
    for f in scan_files:
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        raw = json.loads(line)
                        if isinstance(raw, dict):
                            uuid = cast(dict[str, Any], raw).get("uuid")
                            if isinstance(uuid, str):
                                uuids.add(uuid)
                    except json.JSONDecodeError:
                        continue
        except FileNotFoundError:
            pass
    return uuids


# =============================================================================
# Transcript Loading Functions
# =============================================================================


def filter_messages_by_date(
    messages: list[TranscriptEntry], from_date: Optional[str], to_date: Optional[str]
) -> list[TranscriptEntry]:
    """Filter messages based on date range.

    Date parsing is done in UTC to match transcript timestamps which are stored in UTC.
    """
    if not from_date and not to_date:
        return messages

    # Parsed in UTC to match transcript timestamps (which are stored in UTC),
    # the same way the cache's pre-filter reads them.
    from_dt, to_dt = parse_date_bounds(from_date, to_date)

    filtered_messages: list[TranscriptEntry] = []
    for message in messages:
        # Summary / ai-title entries carry no timestamp — keep them so
        # the title/summary survives date filtering.
        if isinstance(message, (SummaryTranscriptEntry, AiTitleTranscriptEntry)):
            filtered_messages.append(message)
            continue

        timestamp_str = message.timestamp
        if not timestamp_str:
            continue

        message_dt = parse_timestamp(timestamp_str)
        if not message_dt:
            continue

        # Naive, like the bounds, for comparison
        if message_dt.tzinfo:
            message_dt = message_dt.replace(tzinfo=None)

        # Check if message falls within date range
        if from_dt and message_dt < from_dt:
            continue
        if to_dt and message_dt > to_dt:
            continue

        filtered_messages.append(message)

    return filtered_messages


def _text_file_lines(f: "TextIO") -> Generator[tuple[int, str], None, None]:
    """The historical line source: iterate an open text file, closing it after."""
    try:
        yield from enumerate(f, 1)  # Start counting from 1
    finally:
        f.close()


@dataclass
class _ByteParse:
    """A byte-level parse that may resume from a previously held prefix.

    Reading bytes rather than text is what makes resumption possible: the
    store pins entries to a byte offset plus a hash of the bytes below it,
    so the next tick can prove the file still *starts* with what it parsed
    before and read only what was appended (work/watch-mode.md, Fix B).

    Splitting on ``b"\\n"`` and decoding per line is equivalent to the
    text read it replaces: a UTF-8 continuation byte is never 0x0A, so no
    multi-byte sequence spans the split, and the same
    ``errors="replace"`` applies either way.
    """

    path: Path
    entries: list[TranscriptEntry]
    agent_ids: set[str]
    tail: bytes
    hasher: Any
    start_offset: int
    start_line: int
    resumed: bool
    held_count: int
    # Characters of the held prefix's lines the parse did not keep
    # (`image_store.take_images`); the parse adds its own lines'.
    held_image_chars: int = 0
    # What the parse had produced when it reached the first line past the
    # prefix cut — i.e. the products of complete lines only. None until
    # that line is reached, which for a newline-terminated tail is the
    # empty string after the last ``\n``, so the common case still holds
    # everything. See :meth:`mark_incomplete` and :meth:`commit`.
    complete_count: Optional[int] = None
    complete_agent_ids: Optional[set[str]] = None
    complete_image_chars: Optional[int] = None

    @property
    def mark_line(self) -> int:
        """Line number of the first line whose bytes fall outside the cut."""
        return (
            self.start_line + self.tail[: self.tail.rfind(b"\n") + 1].count(b"\n") + 1
        )

    def mark_incomplete(
        self, messages: list[TranscriptEntry], agent_ids: set[str], image_chars: int
    ) -> None:
        """Snapshot what complete lines produced, before the trailing fragment."""
        if self.complete_count is None:
            self.complete_count = len(messages)
            self.complete_agent_ids = set(agent_ids)
            self.complete_image_chars = image_chars

    def lines(self) -> Generator[tuple[int, str], None, None]:
        """Yield ``(line_no, text)`` for the bytes past the held prefix."""

        def _iter() -> Generator[tuple[int, str], None, None]:
            for offset, raw in enumerate(self.tail.split(b"\n"), self.start_line + 1):
                yield offset, raw.decode("utf-8", errors="replace")

        return _iter()

    def commit(
        self,
        entry_store: "ParsedEntryStore",
        messages: list[TranscriptEntry],
        agent_ids: set[str],
        image_chars: int,
    ) -> None:
        """Hold the parse for the next tick, up to the last *complete* line.

        A torn final line (mid-append, C12) is parsed as before — it just
        fails and is skipped — but its bytes stay out of the prefix, so
        the next tick re-reads and parses it properly once it lands.

        The cut is on **entries as well as bytes**, and it has to be:
        a final line whose newline hasn't landed yet can be a whole,
        valid record (a flush that split on the newline, or simply a file
        stored without a trailing one). That parses into an entry whose
        bytes are below the cut, so holding it would have the next tick
        parse the same line again and hand back the entry twice.
        """
        complete = self.tail.rfind(b"\n") + 1
        if complete <= 0 and self.start_offset == 0:
            return
        self.hasher.update(self.tail[:complete])
        consumed = self.start_offset + complete
        line_count = self.start_line + self.tail[:complete].count(b"\n")
        if self.complete_count is not None:
            messages = messages[: self.complete_count]
            agent_ids = self.complete_agent_ids or set()
            image_chars = self.complete_image_chars or 0
        entry_store.put_prefix(
            self.path,
            consumed,
            self.hasher.digest(),
            messages,
            agent_ids,
            line_count,
            image_chars=image_chars,
        )


def _appended_rows(
    byte_parse: "Optional[_ByteParse]",
    messages: list[TranscriptEntry],
    parsed_line_count: int,
    any_agent_refs: bool,
    any_subagent_meta: bool,
    spliced_agents: bool,
) -> Optional[list[TranscriptEntry]]:
    """The entries a cache write may append, or None to rewrite the file.

    The cached rows for a transcript are not simply its lines: agent
    transcripts are spliced in at their anchors, and the sidecar passes
    back-patch ``spawnedAgentId`` onto entries parsed long ago. So "the
    file grew by an append" does **not** by itself imply "the rows grew by
    an append" — a subagent running alongside the trunk inserts rows in
    the *middle* of the sequence, which is common in exactly the watch
    scenario this optimises.

    Rather than track every way that can happen, this refuses unless the
    row list is provably just the file's own lines:

    * the parse resumed from a byte-verified prefix, so every entry below
      the resume point came from bytes that have not changed;
    * the file references no agents, has no sidecars, and spliced no agent
      blocks, so none of the whole-file passes could add or alter an
      entry;
    * and nothing appeared in the list except those parsed lines.

    On the reference archive that covers 136 of 185 trunk files. The rest
    take the full rewrite, unchanged.
    """
    if byte_parse is None or not byte_parse.resumed:
        return None
    if any_agent_refs or any_subagent_meta or spliced_agents:
        return None
    if len(messages) != parsed_line_count:
        return None
    held = byte_parse.held_count
    if held <= 0 or held > len(messages):
        return None
    appended = messages[held:]
    return appended or None


def _begin_byte_parse(
    jsonl_path: Path, entry_store: "ParsedEntryStore"
) -> "Optional[_ByteParse]":
    """Read `jsonl_path`, resuming from the store's held prefix if it still fits.

    The held prefix is accepted only when the file's first ``prefix_len``
    bytes hash to the digest recorded with it — a *stronger* check than
    the row-fingerprint prefix comparison it saves, since identical bytes
    imply identical rows. A mismatch (rewound session, replayed history,
    a shorter file) drops the prefix and re-reads from the top, which is
    what the caller would have done anyway.
    """
    from .entry_store import new_hasher, read_prefix_and_tail

    held = entry_store.get_prefix(jsonl_path)
    hasher = new_hasher()
    tail = read_prefix_and_tail(jsonl_path, held.prefix_len if held else 0, hasher)
    if held is not None and (tail is None or hasher.digest() != held.digest):
        entry_store.drop_prefix(jsonl_path)
        entry_store.prefix_misses += 1
        held = None
        hasher = new_hasher()
        tail = read_prefix_and_tail(jsonl_path, 0, hasher)
    if tail is None:
        return None  # unreadable — let the text path report it as before
    if held is not None:
        entry_store.prefix_hits += 1
    return _ByteParse(
        path=jsonl_path,
        entries=held.entries if held else [],
        agent_ids=set(held.agent_ids) if held else set(),
        tail=tail,
        hasher=hasher,
        start_offset=held.prefix_len if held else 0,
        start_line=held.line_count if held else 0,
        resumed=held is not None,
        held_count=len(held.entries) if held else 0,
        held_image_chars=held.image_chars if held else 0,
    )


def load_transcript(
    jsonl_path: Path,
    cache_manager: Optional["CacheManager"] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    silent: bool = False,
    _loaded_files: Optional[set[Path]] = None,
    _meta_maps: Optional[dict[Path, dict[str, str]]] = None,
    entry_store: "Optional[ParsedEntryStore]" = None,
    snapshot: bool = False,
) -> list[TranscriptEntry]:
    """Load and parse JSONL transcript file, using cache if available.

    Args:
        snapshot: The render's load, after this run's cache refresh: serve
            the entries the refresh committed (``load_snapshot_entries``),
            even when the file has grown since, and never parse the file
            or write the cache. A file the cache has no rows for yet is
            left to the next run. Without a cache manager it changes
            nothing: there are no rows to disagree with.
        entry_store: Optional per-conversion store of entries this
            conversion has already materialised (``entry_store.py``).
            Consulted ahead of the cache, which it saves a
            decompress + parse + validate pass over; a store miss or a
            changed file falls through to exactly the path below.
        _loaded_files: Internal parameter to track loaded files and prevent infinite recursion.
        _meta_maps: Internal per-load memo of ``{dir: {toolUseId: agentId}}``
            sidecar maps, so one flat ``subagents/`` family is scanned once
            per top-level load instead of once per recursively loaded file.
    """
    # Initialize loaded files set on first call
    if _loaded_files is None:
        _loaded_files = set()
    if _meta_maps is None:
        _meta_maps = {}

    # Prevent infinite recursion by checking if this file is already being loaded
    if jsonl_path in _loaded_files:
        return []

    _loaded_files.add(jsonl_path)
    # Entries this conversion already parsed beat both the cache and the
    # source. Date filtering is excluded: the store holds whole files,
    # and the filtered read below returns a subset.
    if entry_store is not None and not from_date and not to_date:
        held = entry_store.get(jsonl_path)
        if held is not None:
            if not silent:
                print(f"Loading {jsonl_path} from this run's parsed entries...")
            return held
    if snapshot and cache_manager is not None:
        committed = cache_manager.load_snapshot_entries(jsonl_path, from_date, to_date)
        if committed is None:
            if not silent:
                print(f"Skipping {jsonl_path}: not in the cache yet")
            return []
        if not silent:
            print(f"Loading {jsonl_path} from cache...")
        return committed
    # Try to load from cache first
    if cache_manager is not None:
        # Use filtered loading if date parameters are provided
        if from_date or to_date:
            cached_entries = cache_manager.load_cached_entries_filtered(
                jsonl_path, from_date, to_date
            )
        else:
            cached_entries = cache_manager.load_cached_entries(jsonl_path)

        if cached_entries is not None:
            if not silent:
                print(f"Loading {jsonl_path} from cache...")
            return cached_entries

    # Parse from source file. Capture the sub-agent snapshot FIRST — it
    # must describe the world as-of-the-parse (or older), so a sidecar
    # landing mid-parse mismatches on the next cache read and forces a
    # reparse, instead of being fingerprinted-as-covered without having
    # been scanned (review advisory on PR #218). The fingerprint is built
    # from it after the parse, scoped to what the parse spliced.
    from .cache import SubagentsSnapshot, spliced_agent_scope

    subagents_snapshot = SubagentsSnapshot(jsonl_path)
    # The file's own identity, for the same reason and at the same moment:
    # a session appended to *during* this read must leave the cache
    # stamped with what we parsed, not with what the file reached, or the
    # next run finds a fresh-looking cache missing those lines. Unreadable
    # here means the writers stat it themselves, exactly as before.
    try:
        source_stat: Optional[os.stat_result] = jsonl_path.stat()
    except OSError:
        source_stat = None
    messages: list[TranscriptEntry] = []
    agent_ids: set[str] = set()  # Collect agentId references while parsing
    # Track unrecognized message types already warned about so we emit at
    # most one warning per distinct type per file (these tend to repeat a lot).
    warned_unrecognized_types: set[str | None] = set()
    warned_bad_ids: set[str] = set()

    # With a store, read bytes rather than text: that yields both the
    # offset and the rolling hash a later tick needs to resume from what
    # it already parsed, instead of re-reading the file's whole history
    # (entry_store.py). A decline — no store, date filtering, an
    # unreadable file — falls through to the pre-existing text read,
    # which is left exactly as it was.
    byte_parse = (
        _begin_byte_parse(jsonl_path, entry_store)
        if entry_store is not None and not from_date and not to_date
        else None
    )

    # Characters of this file's own lines the parse does not keep: image
    # base64 held by reference or dropped (`image_store.take_images`),
    # recorded with the file for the memory checks.
    image_chars = 0
    if byte_parse is not None:
        messages = byte_parse.entries
        agent_ids = byte_parse.agent_ids
        image_chars = byte_parse.held_image_chars
        line_source = byte_parse.lines()
        # The first line whose bytes fall outside the prefix cut: reaching
        # it is what tells `commit` where the holdable entries stop.
        mark_line = byte_parse.mark_line
    else:
        try:
            f = open(jsonl_path, "r", encoding="utf-8", errors="replace")
        except FileNotFoundError:
            # Handle race condition: file may have been deleted between glob and open
            # (e.g., Claude Code session cleanup)
            if not silent:
                print(f"Warning: File not found (may have been deleted): {jsonl_path}")
            return []
        line_source = _text_file_lines(f)
        mark_line = -1

    with contextlib.closing(line_source):
        if not silent:
            print(f"Processing {jsonl_path}...")
        for line_no, line in line_source:
            if line_no == mark_line and byte_parse is not None:
                byte_parse.mark_incomplete(messages, agent_ids, image_chars)
            line = line.strip()
            if line:
                try:
                    entry_dict: dict[str, Any] | str = json.loads(line)
                    if not isinstance(entry_dict, dict):
                        print(
                            f"Line {line_no} of {jsonl_path} is not a JSON object: {line}"
                        )
                        continue

                    # Images become references, their bytes held once
                    # each until the cache stores them (`image_store`).
                    if BASE64_MARK in line or REF_MARK in line:
                        image_chars += take_images(entry_dict)

                    # Ids become file names, a `claude --resume` argument
                    # and markup, so an invalid one is replaced before
                    # anything below reads it (transcript_ids.py). The
                    # value itself is never echoed: it may carry escapes.
                    # Shown even in a silent (`--all-projects`) run: it is the
                    # only sign that a transcript carried a crafted id.
                    replaced = sanitize_entry_ids(entry_dict)
                    if replaced:
                        fields = [f for f in replaced if f not in warned_bad_ids]
                        if fields:
                            warned_bad_ids.update(fields)
                            print(
                                f"Warning: line {line_no} of {jsonl_path} has an "
                                f"invalid {', '.join(fields)}; its session is "
                                f"rendered under a quarantined id",
                                file=sys.stderr,
                            )

                    # Check for agentId BEFORE Pydantic parsing
                    # agentId can be at top level OR nested in toolUseResult
                    # For UserTranscriptEntry, we need to copy it to top level so Pydantic preserves it
                    if "agentId" in entry_dict:
                        agent_id = entry_dict.get("agentId")
                        if agent_id:
                            agent_ids.add(agent_id)
                    elif "toolUseResult" in entry_dict:
                        tool_use_result = entry_dict.get("toolUseResult")
                        if (
                            isinstance(tool_use_result, dict)
                            and "agentId" in tool_use_result
                        ):
                            agent_id_value = cast(Any, tool_use_result).get("agentId")
                            if isinstance(agent_id_value, str):
                                agent_ids.add(agent_id_value)
                                # Copy agentId to top level for Pydantic to preserve
                                entry_dict["agentId"] = agent_id_value

                    entry_type: str | None = entry_dict.get("type")

                    if entry_type in [
                        "user",
                        "assistant",
                        "summary",
                        "ai-title",
                        "system",
                        "queue-operation",
                        "attachment",
                    ]:
                        # Parse using Pydantic models. ``attachment`` joined
                        # this list in #128 so the hook payload survives to
                        # the rendering layer at HOOK depth (was a
                        # PassthroughTranscriptEntry before, which threw
                        # the payload away at parse time).
                        entry = create_transcript_entry(entry_dict)
                        messages.append(entry)
                    elif entry_type in SILENT_SKIP_TYPES:
                        # Internal Claude Code entries with no DAG fields.
                        pass
                    elif entry_dict.get("uuid") and entry_dict.get("sessionId"):
                        # Unknown type with DAG-relevant fields — create a
                        # PassthroughTranscriptEntry to preserve DAG chain
                        # continuity (e.g. "progress", "agent-setting",
                        # "pr-link", "ai-title").
                        messages.append(
                            PassthroughTranscriptEntry(
                                uuid=entry_dict["uuid"],
                                parentUuid=entry_dict.get("parentUuid"),
                                sessionId=entry_dict["sessionId"],
                                timestamp=entry_dict.get("timestamp", ""),
                                type=entry_type,
                                isSidechain=entry_dict.get("isSidechain", False),
                                agentId=entry_dict.get("agentId"),
                            )
                        )
                    else:
                        # Unknown type with no DAG fields (e.g. custom-title,
                        # agent-name). Warn so we notice when Claude Code
                        # introduces new metadata worth supporting — add to
                        # SILENT_SKIP_TYPES once confirmed safe to drop.
                        # Only warn on the first occurrence of each distinct
                        # type per file to avoid flooding the output.
                        if not silent and entry_type not in warned_unrecognized_types:
                            warned_unrecognized_types.add(entry_type)
                            print(
                                f"Line {line_no} of {jsonl_path}: unrecognized message type "
                                f"{entry_type!r} - skipping"
                            )
                except json.JSONDecodeError as e:
                    print(
                        f"Line {line_no} of {jsonl_path} | JSON decode error: {str(e)}"
                    )
                except ValueError as e:
                    # Extract a more descriptive error message
                    error_msg = str(e)
                    if "validation error" in error_msg.lower():
                        err_no_url = re.sub(
                            r"    For further information visit https://errors.pydantic(.*)\n?",
                            "",
                            error_msg,
                        )
                        print(f"Line {line_no} of {jsonl_path} | {err_no_url}")
                    else:
                        print(
                            f"Line {line_no} of {jsonl_path} | ValueError: {error_msg}"
                            f"\n{traceback.format_exc()}"
                        )
                except Exception as e:
                    print(
                        f"Line {line_no} of {jsonl_path} | Unexpected error: {str(e)}"
                        f"\n{traceback.format_exc()}"
                    )

    # Hold what we just parsed for the next tick, BEFORE the whole-file
    # passes below — they mutate entries in place (back-patching
    # `spawnedAgentId`) and splice agent blocks in, and a resumed parse
    # must start from the raw per-line products and re-run them.
    if byte_parse is not None and entry_store is not None:
        byte_parse.commit(entry_store, messages, agent_ids, image_chars)

    # How many entries came straight off the file's own lines, before any
    # of the whole-file passes below can add or alter one. The append-only
    # cache write is gated on this being the whole story (see
    # `_appended_rows`).
    parsed_line_count = len(messages)
    had_agent_refs = bool(agent_ids)

    # Sidecar-driven spawn linking (issue #213): resolve each spawning
    # tool_use to its sub-agent via the agent-<id>.meta.json files. This is
    # what makes NESTED spawns discoverable — a sub-agent's own spawn
    # tool_results carry no ``toolUseResult.agentId`` (trunk-only
    # enrichment), and an interrupted spawn has no usable tool_result at
    # all; the sidecar's ``toolUseId`` covers both.
    subagent_meta = _subagent_meta_map(jsonl_path, _meta_maps)
    _apply_subagent_meta_links(messages, subagent_meta, agent_ids, jsonl_path)

    # Prompt-hash fallback: link Task tool_results that lack a structured
    # agentId (common for true teammate subagents) by matching the
    # tool_use's prompt input against the <teammate-message
    # teammate_id="team-lead"> body of each unlinked subagent file's
    # first entry. See issue #91 — also fixes #79 and #90 along the way.
    _link_subagents_by_prompt_hash(messages, jsonl_path, agent_ids)

    # Load agent files if any were referenced
    # Build a map of agentId -> agent messages
    agent_messages_map: dict[str, list[TranscriptEntry]] = {}
    if agent_ids:
        parent_dir = jsonl_path.parent
        session_basename = (
            jsonl_path.stem
        )  # e.g., "29ccd257-68b1-427f-ae5f-6524b7cb6f20"
        for agent_id in agent_ids:
            # The id names a file to read: never one that could leave the
            # session's directories (ingestion replaces invalid ids; this
            # also covers ids reaching here from the sidecar or a cache).
            if not is_plain_id(agent_id):
                continue
            # Try legacy location first (same directory as session file)
            agent_file = parent_dir / f"agent-{agent_id}.jsonl"
            # Skip if the agent file is the same as the current file (self-reference)
            if agent_file == jsonl_path:
                continue
            # Try new subagents directory structure (Claude Code 2.1.2+)
            if not agent_file.exists():
                subagent_file = (
                    parent_dir
                    / session_basename
                    / "subagents"
                    / f"agent-{agent_id}.jsonl"
                )
                if subagent_file.exists():
                    agent_file = subagent_file
            if agent_file.exists():
                if not silent:
                    print(f"Loading agent file {agent_file}...")
                # Recursively load the agent file (it might reference other agents)
                agent_messages = load_transcript(
                    agent_file,
                    cache_manager,
                    from_date,
                    to_date,
                    silent=True,
                    _loaded_files=_loaded_files,
                    _meta_maps=_meta_maps,
                )
                agent_messages_map[agent_id] = agent_messages

    # `agent_messages_map` is drained by the splice below, so record now
    # whether any splicing is about to happen — the append-only cache
    # write needs to know, and by then the map would read as empty.
    spliced_agents = bool(agent_messages_map)

    # Insert agent messages at their point of use (only once per agent)
    if agent_messages_map:
        # Iterate through messages and insert agent messages after the FIRST
        # message that references them. References come in two flavors:
        # ``spawnedAgentId`` (sidecar-linked spawn entries — the only flavor
        # available inside agent transcripts, where ``agentId`` means
        # membership) and bare ``agentId`` on non-sidechain entries (the
        # legacy trunk backpatch from ``toolUseResult``). Because a nested
        # agent's spawn entry sits inside its parent agent's (recursively
        # loaded) message block, this single pass nests sub-sub-agents at
        # the right flat-order position too.
        result_messages: list[TranscriptEntry] = []
        for message in messages:
            result_messages.append(message)

            if not isinstance(message, (UserTranscriptEntry, AssistantTranscriptEntry)):
                continue
            agent_id = message.spawnedAgentId or (
                message.agentId if not message.isSidechain else None
            )
            if agent_id and agent_id in agent_messages_map:
                # Insert agent messages right after this message (pop to insert only once)
                result_messages.extend(agent_messages_map.pop(agent_id))

        messages = result_messages

    subagents_fp = subagents_snapshot.fingerprint(
        spliced_agent_scope(jsonl_path, messages)
    )

    # Save to cache if cache manager is available. When this parse resumed
    # from a verified prefix and nothing but the file's own new lines
    # reached the list, the rows are the old rows plus a tail and only the
    # tail needs writing — which is most of a watch tick (see
    # `_appended_rows` for what has to hold, and `extend_cached_entries`
    # for the row-level check that can still refuse).
    if cache_manager is not None:
        appended = _appended_rows(
            byte_parse,
            messages,
            parsed_line_count,
            had_agent_refs or bool(agent_ids),
            bool(subagent_meta),
            spliced_agents,
        )
        if appended is None or not cache_manager.extend_cached_entries(
            jsonl_path,
            messages,
            appended,
            subagents_fp=subagents_fp,
            source_stat=source_stat,
            image_bytes=image_chars,
        ):
            cache_manager.save_cached_entries(
                jsonl_path,
                messages,
                subagents_fp=subagents_fp,
                source_stat=source_stat,
                image_bytes=image_chars,
            )

    return messages


def _subagent_meta_map(
    jsonl_path: Path, memo: dict[Path, dict[str, str]]
) -> dict[str, str]:
    """``{spawning toolUseId: agentId}`` from ``agent-<id>.meta.json`` sidecars.

    Claude Code (2.1.172+) writes every sub-agent transcript flat into the
    trunk session's ``<sid>/subagents/`` dir — at ANY nesting depth — with a
    sidecar ``agent-<id>.meta.json`` carrying the spawning ``toolUseId``.
    The map covers the whole flat family; callers match it against the
    tool_use ids actually present in their own entries.

    Children of *this* transcript can live in two places: the sibling
    ``<stem>/subagents/`` dir (trunk file) or the transcript's own
    containing dir (agent file — the flat layout puts children next to
    their parent). Scans both, memoized per directory in ``memo`` (scoped
    to one top-level load, so there's no cross-load staleness).
    """
    result: dict[str, str] = {}
    candidates = [jsonl_path.parent / jsonl_path.stem / "subagents", jsonl_path.parent]
    for directory in candidates:
        if directory in memo:
            result.update(memo[directory])
            continue
        dir_map: dict[str, str] = {}
        if directory.is_dir():
            for meta_path in directory.glob("agent-*.meta.json"):
                agent_id = meta_path.name[len("agent-") : -len(".meta.json")]
                if not agent_id:
                    continue
                try:
                    raw: Any = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(raw, dict):
                    continue
                tool_use_id = cast("dict[str, Any]", raw).get("toolUseId")
                if isinstance(tool_use_id, str) and tool_use_id:
                    dir_map[tool_use_id] = agent_id
        memo[directory] = dir_map
        result.update(dir_map)
    return result


def _apply_subagent_meta_links(
    messages: list[TranscriptEntry],
    meta_map: dict[str, str],
    agent_ids: set[str],
    jsonl_path: Path,
) -> None:
    """Stamp ``spawnedAgentId`` on spawn entries resolved via sidecar files.

    For every sidecar ``toolUseId`` whose tool_use appears in *messages*,
    the spawned agent id lands on the spawning tool_result entry (or the
    tool_use's assistant entry when no result exists — interrupted or
    still-running spawns) and joins *agent_ids* so the file loader picks
    the transcript up. On non-sidechain (trunk) entries the legacy
    ``agentId`` reference is backpatched too, so everything keyed on it
    (relocation anchors, task metadata) keeps working; sidechain entries
    keep ``agentId`` as pure membership.
    """
    if not meta_map:
        return
    own_agent_id = (
        jsonl_path.stem[len("agent-") :]
        if jsonl_path.stem.startswith("agent-")
        else None
    )
    use_entries: dict[str, BaseTranscriptEntry] = {}
    result_entries: dict[str, BaseTranscriptEntry] = {}
    for msg in messages:
        if not isinstance(msg, (UserTranscriptEntry, AssistantTranscriptEntry)):
            continue
        for item in msg.message.content:
            if isinstance(item, ToolUseContent) and item.id in meta_map:
                use_entries.setdefault(item.id, msg)
            elif isinstance(item, ToolResultContent) and item.tool_use_id in meta_map:
                result_entries.setdefault(item.tool_use_id, msg)

    for tool_use_id, spawned in sorted(meta_map.items()):
        # Self-guard: an agent can't spawn itself; skip a sidecar that
        # (through data corruption) would claim otherwise.
        if spawned == own_agent_id:
            continue
        anchor = result_entries.get(tool_use_id) or use_entries.get(tool_use_id)
        if anchor is None:
            # Sidecar belongs to another transcript of the flat family.
            continue
        if anchor.spawnedAgentId and anchor.spawnedAgentId != spawned:
            # One anchor entry, two spawns: only reachable when a single
            # entry carries several spawn tool_uses AND more than one of
            # them lacks a tool_result (results anchor 1:1 on their own
            # entries). Claude Code streams one content block per
            # assistant entry, so this doesn't occur in real transcripts
            # — but never silently overwrite: keep the first link and
            # let the extra transcript load anyway (it relocates via the
            # defensive tail-append instead of a spawn anchor).
            agent_ids.add(spawned)
            continue
        anchor.spawnedAgentId = spawned
        if not anchor.isSidechain and not anchor.agentId:
            anchor.agentId = spawned
        agent_ids.add(spawned)


def _link_subagents_by_prompt_hash(
    messages: list[TranscriptEntry],
    jsonl_path: Path,
    agent_ids: set[str],
) -> None:
    """Link teammate subagent JSONLs whose agentId isn't in the main transcript.

    Teammate-spawned Tasks/Agents sometimes produce tool_results that don't carry a
    structured ``agentId`` — the linking info only appears in the Markdown
    metadata tail (parsed separately) or is absent altogether. Older
    transcripts predate the tail too. For these we fall back to matching
    the spawn tool_use's ``prompt`` input against each unmatched
    ``subagents/agent-*.jsonl`` file's first-entry content. When the first
    entry wraps the prompt in ``<teammate-message teammate_id="team-lead">``,
    that body is compared; otherwise the raw text is.

    Matching runs in two passes. Teammates routinely share a
    byte-identical prompt, so the prompt alone does not identify one;
    the first pass additionally requires the spawn's ``input.name`` to
    equal the sidecar's ``name``, and only what that leaves over falls
    through to prompt-only matching.

    On a match, the agent id is added to *agent_ids* (so the existing loader
    picks the file up) and the corresponding tool_result entry's ``agentId``
    field is back-patched (so ``_integrate_agent_entries`` anchors the
    subagent DAG-line to the right place).

    No-op when the subagents dir doesn't exist or every spawn is already
    linked; safe to call unconditionally.
    """
    unresolved = _collect_unresolved_task_results(messages)
    if not unresolved:
        return

    subagents_dir = jsonl_path.parent / jsonl_path.stem / "subagents"
    if not subagents_dir.is_dir():
        return

    # Pre-normalize prompts once, and track which result entries are still
    # up for grabs. Without this a second agent file with the same
    # normalized prompt would re-match an already-patched entry, wiping
    # the first match (concrete repro: team-lead sends identical
    # instructions to multiple teammates in parallel).
    remaining: list[tuple[str, Optional[str], UserTranscriptEntry]] = [
        (_normalize_prompt(prompt), name, entry) for prompt, name, entry in unresolved
    ]

    # Collect the candidate files first, so matching can run name-aware
    # before it falls back to prompt-only (see the two passes below).
    candidates: list[tuple[str, str, Optional[str]]] = []
    for agent_file in sorted(subagents_dir.glob("agent-*.jsonl")):
        candidate_agent_id = agent_file.stem[len("agent-") :]
        if not candidate_agent_id or candidate_agent_id in agent_ids:
            continue

        first_text = _read_first_message_text(agent_file)
        if first_text is None:
            continue

        candidate_body = find_team_lead_body(first_text) or first_text
        candidate_norm = _normalize_prompt(candidate_body)
        if not candidate_norm:
            continue

        candidates.append(
            (candidate_agent_id, candidate_norm, _read_sidecar_name(agent_file))
        )

    def _claim(candidate_agent_id: str, index: int) -> None:
        agent_ids.add(candidate_agent_id)
        remaining[index][2].agentId = candidate_agent_id
        remaining.pop(index)

    # Pass 1 — teammate name. A prompt is NOT a discriminator for
    # teammates: a team-lead fanning the same instructions out to N
    # teammates gives every one of them a byte-identical body, and then
    # prompt-only matching pairs them by filename sort order against
    # message order, which is arbitrary. Measured over one real archive:
    # 7 of 12 teammate sessions contained such a group (15 groups, the
    # largest with 11 members), and prompt-only matching anchored 23
    # spawns (~12% of those it linked) to the WRONG teammate — a
    # permutation within each group. That is worse than not linking at
    # all: an absent transcript invites a re-run, a confidently
    # mis-attributed one invites a wrong conclusion.
    #
    # Both sides carry the discriminator. The spawn's ``input.name``
    # (``TaskInput.name``, populated when a team-lead spawns a named
    # teammate) and the sidecar's own ``name`` are the same string.
    unmatched: list[tuple[str, str, Optional[str]]] = []
    for candidate_agent_id, candidate_norm, candidate_name in candidates:
        if candidate_name is None:
            unmatched.append((candidate_agent_id, candidate_norm, candidate_name))
            continue
        for i, (norm_prompt, spawn_name, _entry) in enumerate(remaining):
            if norm_prompt == candidate_norm and spawn_name == candidate_name:
                _claim(candidate_agent_id, i)
                break
        else:
            unmatched.append((candidate_agent_id, candidate_norm, candidate_name))

    # Pass 2 — prompt only, for the cases where a name cannot decide.
    # Covers every spawn that carries no name (plain ``Task`` sub-agents,
    # older transcripts) and every sidecar without one, so those degrade
    # to the previous prompt-only result rather than to no link.
    #
    # **But only when at least one side is nameless.** When both carry a
    # name and pass 1 did not pair them, the names positively DISAGREE —
    # matching anyway would hand a named sidecar to a differently-named
    # spawn on filename order, which is exactly the mis-attribution pass 1
    # exists to prevent. An unlinked transcript invites a re-run; a
    # confidently mislabelled one invites a wrong conclusion, so the
    # ambiguous pair is left unresolved on purpose.
    for candidate_agent_id, candidate_norm, candidate_name in unmatched:
        for i, (norm_prompt, spawn_name, _entry) in enumerate(remaining):
            if norm_prompt == candidate_norm and (
                candidate_name is None or spawn_name is None
            ):
                _claim(candidate_agent_id, i)
                break


def _collect_unresolved_task_results(
    messages: list[TranscriptEntry],
) -> list[tuple[str, Optional[str], UserTranscriptEntry]]:
    """Return (prompt, spawn name, tool_result_entry) for spawn results lacking an agentId.

    Covers both spawn tool names: ``Task`` (sub-agents) and ``Agent``
    (teammates). The teammate flow this fallback exists for is spelled
    ``Agent`` in current Claude Code, so gating on ``Task`` alone turns
    the whole fallback into a no-op for teammate sessions.
    """
    task_prompts: dict[str, tuple[str, Optional[str]]] = {}
    for msg in messages:
        if not isinstance(msg, AssistantTranscriptEntry):
            continue
        for item in msg.message.content:
            if isinstance(item, ToolUseContent) and item.name in ("Task", "Agent"):
                prompt = item.input.get("prompt")
                if isinstance(prompt, str) and prompt:
                    spawn_name = item.input.get("name")
                    task_prompts[item.id] = (
                        prompt,
                        spawn_name
                        if isinstance(spawn_name, str) and spawn_name
                        else None,
                    )

    unresolved: list[tuple[str, Optional[str], UserTranscriptEntry]] = []
    for msg in messages:
        if not isinstance(msg, UserTranscriptEntry):
            continue
        if msg.agentId:
            continue
        for item in msg.message.content:
            if not isinstance(item, ToolResultContent):
                continue
            entry = task_prompts.get(item.tool_use_id)
            if entry is not None:
                prompt, spawn_name = entry
                unresolved.append((prompt, spawn_name, msg))
                break
    return unresolved


def _read_sidecar_name(agent_file: Path) -> Optional[str]:
    """The teammate ``name`` from ``agent-<id>.meta.json``, if present.

    Only the prompt-hash fallback needs this, so it is read here rather
    than widened into the memoized ``_subagent_meta_map`` (whose value
    type the sidecar path depends on). Returns None for a plain
    ``Task`` sub-agent sidecar, which carries ``description`` instead —
    those reach this code only when they also lack a ``toolUseId``, and
    a None simply routes them to the prompt-only pass.
    """
    meta_path = agent_file.with_name(agent_file.stem + ".meta.json")
    try:
        raw: Any = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    name = cast("dict[str, Any]", raw).get("name")
    return name if isinstance(name, str) and name else None


def _read_first_message_text(agent_file: Path) -> Optional[str]:
    """Return the textual content of the first entry's ``message.content``.

    Handles both string-shaped content (teammate flow) and list-shaped
    content (plain prompt flow). Returns None for unreadable files.
    """
    try:
        with agent_file.open("r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                stripped = raw.strip()
                if stripped:
                    line = stripped
                    break
            else:
                return None
        entry: Any = json.loads(line)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(entry, dict):
        return None

    entry_dict = cast(dict[str, Any], entry)
    message = entry_dict.get("message")
    if not isinstance(message, dict):
        return None
    message_dict = cast(dict[str, Any], message)
    content = message_dict.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts: list[str] = []
        for item in cast(list[Any], content):
            if isinstance(item, dict):
                item_dict = cast(dict[str, Any], item)
                if item_dict.get("type") == "text":
                    texts.append(str(item_dict.get("text", "")))
        return "\n".join(texts) if texts else None
    return None


def _normalize_prompt(text: str) -> str:
    """Whitespace-collapsed, lowercase form for equality comparison."""
    return " ".join(text.split()).lower()


def _integrate_agent_entries(messages: list[TranscriptEntry]) -> None:
    """Parent subagent entries and stamp them with a per-agent session id.

    Two adjustments per subagent:
      1. Re-parent the sidechain root (parentUuid=None) to the trunk
         tool_result that referenced this agentId — so the DAG threads
         the subagent's conversation under its spawning Agent/Task call.
      2. Rewrite ``sessionId`` for every sidechain entry of that agent
         to ``{trunk}#agent-{agentId}``. Without this all subagents
         share the trunk's sessionId, and ``_walk_session_with_forks``
         folds subagent UUIDs into the trunk DAG-line — its anchor
         logic then can't separate one subagent's content from another's.
         The synthetic id splits each subagent into its own DAG-line that
         attaches at the anchor uuid, rendering as a sub-session branch.

    Mutates entries in place (Pydantic v2 models are mutable by default).
    """
    # Build agentId -> anchor UUID map.
    # An anchor is any entry whose agentId references a sidechain transcript.
    # Prefer non-sidechain anchors (main session), but also accept sidechain
    # anchors (nested agents: agent A spawns agent B, so B's anchor lives
    # inside A's sidechain).
    #
    # For sidechain anchors we require a *cross-agent boundary* — the
    # candidate's parent must belong to a different agent's transcript.
    # Without that guard, the agent's own root entry (parentUuid=None,
    # agentId=X) gets registered as the anchor for X, and the re-parent
    # step below sets ``parentUuid = uuid``, producing a self-loop and
    # a "Cycle detected" warning at DAG construction. Repros when an
    # orphan subagent transcript is loaded but its trunk session isn't
    # (e.g. warmup-only sessions); see ``test_data/dag_cycle.jsonl``.
    sidechain_agent_by_uuid: dict[str, str] = {}
    for msg in messages:
        if (
            isinstance(msg, (BaseTranscriptEntry, PassthroughTranscriptEntry))
            and msg.isSidechain
            and msg.agentId
        ):
            sidechain_agent_by_uuid[msg.uuid] = msg.agentId

    agent_anchors: dict[str, str] = {}
    agent_anchors_from_sidechain: dict[str, str] = {}
    spawn_anchors: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, (BaseTranscriptEntry, PassthroughTranscriptEntry)):
            continue
        # Sidecar-resolved spawn links (issue #213) are the most precise
        # anchors — they work at any nesting depth and need no boundary
        # heuristics (an entry's own membership can never equal the agent
        # it spawned).
        spawned = getattr(msg, "spawnedAgentId", None)
        if spawned and spawned != msg.agentId:
            spawn_anchors.setdefault(spawned, msg.uuid)
        if not msg.agentId:
            continue
        if msg.isSidechain:
            # Skip entries that are part of agent X's own transcript chain
            # (root with parentUuid=None, or parent shares the same agentId).
            if msg.parentUuid is None:
                continue
            parent_agent_id = sidechain_agent_by_uuid.get(msg.parentUuid)
            if parent_agent_id is None or parent_agent_id == msg.agentId:
                continue
            agent_anchors_from_sidechain.setdefault(msg.agentId, msg.uuid)
        else:
            agent_anchors[msg.agentId] = msg.uuid
    # Merge precedence: sidecar spawn links > non-sidechain agentId
    # references > sidechain cross-boundary heuristics.
    for agent_id, uuid in agent_anchors_from_sidechain.items():
        agent_anchors.setdefault(agent_id, uuid)
    agent_anchors.update(spawn_anchors)

    if not agent_anchors:
        return

    for msg in messages:
        if not isinstance(msg, (BaseTranscriptEntry, PassthroughTranscriptEntry)):
            continue
        if not msg.isSidechain or not msg.agentId:
            continue
        agent_id = msg.agentId
        if msg.parentUuid is None and agent_id in agent_anchors:
            msg.parentUuid = agent_anchors[agent_id]
        msg.sessionId = f"{msg.sessionId}#agent-{agent_id}"


def _splice_queue_ops_chronologically(
    dag_ordered: list[TranscriptEntry],
    queue_ops: list["QueueOperationTranscriptEntry"],
) -> list[TranscriptEntry]:
    """Splice UUID-less queue-operation entries into chronological position
    within their own session's DAG entries (issue #295).

    Queue-ops carry a ``timestamp`` + ``sessionId`` but no ``uuid``, so the DAG
    builder can't place them; they were previously appended at the end of the
    transcript, which rendered a mid-conversation ``remove`` (steering) entry
    *after* the last assistant message — the visible #295 symptom, in both the
    ``--session-id`` export and the default combined directory render.

    A session's DAG entries are NEITHER contiguous in ``dag_ordered`` (forks
    splice other sessions between them) NOR timestamp-monotonic (fork branches
    reorder), so each queue-op is anchored to a specific ENTRY, not a block
    position: the same-session DAG entry with the greatest ``(timestamp,
    index)`` whose timestamp is ``<=`` the queue-op's, inserted immediately
    after it. A queue-op earlier than all of its session's entries is inserted
    before the session's first entry.

    **Timestamp-tie rule (the common path — ~30% of real-archive queue-ops
    share a timestamp with a DAG entry, so this is not an edge case):** because
    the per-session list is sorted by ``(timestamp, index)`` and searched with
    ``bisect_right`` on the timestamp alone, the anchor is the *highest-indexed*
    same-timestamp entry — the queue-op lands after every entry sharing its
    timestamp. Multiple queue-ops resolving to the same anchor keep their
    original (file) order. Deterministic; never relies on unsorted iteration.
    """
    if not queue_ops:
        return dag_ordered

    # Per-session sorted (timestamp, index) of DAG entries + first index.
    sess_stamped: dict[str, list[tuple[str, int]]] = defaultdict(list)
    sess_first: dict[str, int] = {}
    for i, entry in enumerate(dag_ordered):
        s = getattr(entry, "sessionId", None)
        if not isinstance(s, str):
            continue
        sess_first.setdefault(s, i)
        t = getattr(entry, "timestamp", None)
        if isinstance(t, str) and t:
            sess_stamped[s].append((t, i))
    for s in sess_stamped:
        sess_stamped[s].sort()

    # Sentinel index strictly greater than any real index, so that bisecting on
    # ``(timestamp, sentinel)`` lands after every same-timestamp entry — that's
    # the tie-break (anchor to the highest-indexed same-timestamp entry).
    sentinel = len(dag_ordered)

    after: dict[int, list[TranscriptEntry]] = defaultdict(list)
    before_first: dict[int, list[TranscriptEntry]] = defaultdict(list)
    orphans: list[TranscriptEntry] = []  # no same-session DAG anchor
    for qop in queue_ops:  # original (file) order → stable among ties
        s = qop.sessionId  # typed str on QueueOperationTranscriptEntry
        t = qop.timestamp
        stamped = sess_stamped.get(s)
        if not stamped or not t:
            orphans.append(qop)
            continue
        # Last same-session entry with timestamp <= t (ties resolved after all
        # same-timestamp entries via the sentinel index). ``str(t)`` keeps the
        # search key's element type aligned with ``stamped``'s ``tuple[str, int]``
        # (the truthiness guard above otherwise narrows it and trips ty).
        pos = bisect.bisect_right(stamped, (str(t), sentinel)) - 1
        if pos < 0:
            before_first[sess_first[s]].append(qop)
        else:
            after[stamped[pos][1]].append(qop)

    out: list[TranscriptEntry] = []
    for i, entry in enumerate(dag_ordered):
        if i in before_first:
            out.extend(before_first[i])
        out.append(entry)
        if i in after:
            out.extend(after[i])
    out.extend(orphans)  # preserve prior append behaviour for the anchorless
    return out


def load_directory_transcripts(
    directory_path: Path,
    cache_manager: Optional["CacheManager"] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    silent: bool = False,
    persist_sidecar: bool = False,
    sidecar_required: bool = False,
    snapshot: bool = False,
) -> tuple[list[TranscriptEntry], SessionTree]:
    """Load all JSONL transcript files from a directory and combine them.

    Returns (messages, session_tree) — the tree is reused by the renderer
    to avoid rebuilding the DAG.

    ``persist_sidecar`` additionally writes the cross-session sidecar
    (parent linkage, junction points, dedup winners — see
    ``cache.SessionSidecar``) derived from this load's tree, enabling the
    session-scoped incremental path on later runs. Only the conversion's
    Phase-2 load passes it, and only for unfiltered loads — a date-filtered
    subset must never masquerade as the whole project's sidecar.
    ``sidecar_required`` makes a failed sidecar write raise on
    contention or drop the sidecar otherwise, instead of only being
    logged: the cache refresh passes it, see ``_persist_session_sidecar``.
    ``snapshot`` is the render's load: see ``load_transcript``.
    """
    all_messages: list[TranscriptEntry] = []

    # Find all .jsonl files, excluding agent files (they are loaded via load_transcript
    # when a session references them via agentId)
    jsonl_files = trunk_jsonl_files(directory_path)

    # Reuse one connection across all per-file cache reads/writes in this load
    # pass. Nested under an outer batch() (e.g. ensure_fresh_cache) this is a
    # no-op reuse; called standalone (Phase 2 reload) it opens and closes its
    # own shared connection. nullcontext keeps the no-cache path unchanged.
    load_batch = (
        cache_manager.batch() if cache_manager is not None else contextlib.nullcontext()
    )
    with load_batch:
        for jsonl_file in jsonl_files:
            messages = load_transcript(
                jsonl_file,
                cache_manager,
                from_date,
                to_date,
                silent,
                snapshot=snapshot,
            )
            all_messages.extend(messages)

    # Parent agent entries and assign synthetic session IDs so they
    # form separate DAG-lines spliced at their anchor points.
    _integrate_agent_entries(all_messages)

    # Collect UUIDs from unloaded subagent files (e.g. aprompt_suggestion
    # agents never referenced via agentId) to suppress orphan warnings.
    # A silent load raises none, so it skips reading those files.
    unloaded_sidechain_uuids: set[str] = (
        set() if silent else _scan_sidechain_uuids(directory_path)
    )

    # Build DAG and traverse (entries grouped by session, depth-first).
    # Cycle / multi-root / orphan warnings are suppressed under silent
    # so cache rebuilds and quiet CLI flows stay clean.
    with _dag_warnings_suppressed(silent):
        tree = build_dag_from_entries(
            all_messages, sidechain_uuids=unloaded_sidechain_uuids
        )
        dag_ordered = traverse_session_tree(tree)

    # Re-add UUID-less entries excluded from the DAG. They split by whether
    # they carry a timestamp:
    #   * queue-operations have timestamp+sessionId -> splice into chronological
    #     position within their session (#295 — appending them at the end
    #     rendered mid-conversation steering after the last assistant message);
    #   * summaries/ai-titles have no timestamp -> stay appended as session
    #     metadata (the renderer consumes them out-of-band; they are never
    #     rendered as trailing conversation messages).
    queue_ops: list[QueueOperationTranscriptEntry] = [
        e for e in all_messages if isinstance(e, QueueOperationTranscriptEntry)
    ]
    metadata_entries: list[TranscriptEntry] = [
        e
        for e in all_messages
        if isinstance(e, (SummaryTranscriptEntry, AiTitleTranscriptEntry))
    ]

    # Discover + parse any dynamic-workflow runs under this directory and stash
    # them on the tree, keyed by runId, for the renderer to splice in (#174 PR3).
    from .workflow import load_workflow_runs, map_workflow_runs_by_tool_use

    tree.workflow_runs = {
        run.run_id: run for run in load_workflow_runs(directory_path, silent=silent)
    }
    # Resolve {tool_use_id: run} once, at full-session scope (BEFORE the renderer
    # paginates), so a Workflow tool_use links to its run even when its
    # tool_result lands on a different page (#174 PR3, pagination-boundary fix).
    all_entries = (
        _splice_queue_ops_chronologically(dag_ordered, queue_ops) + metadata_entries
    )
    tree.workflow_links = map_workflow_runs_by_tool_use(
        all_entries, list(tree.workflow_runs.values())
    )

    if persist_sidecar and cache_manager is not None:
        _persist_session_sidecar(
            cache_manager, all_messages, tree, required=sidecar_required
        )

    return all_entries, tree


def _persist_session_sidecar(
    cache_manager: "CacheManager",
    all_messages: list[TranscriptEntry],
    tree: SessionTree,
    required: bool = False,
) -> None:
    """Project this load's cross-session facts into the cache sidecar.

    Everything here is a cheap projection of state the full load already
    built; the one extra pass is the duplicate-uuid scan, one dict walk
    over the entries. Winners are read off ``tree.nodes`` — after
    ``build_message_index`` the surviving node's ``session_id`` IS the
    whole-project dedup winner for that uuid.
    """
    from .cache import SessionSidecar

    seen_session_for_uuid: dict[str, str] = {}
    duplicated_uuids: set[str] = set()
    for entry in all_messages:
        if isinstance(
            entry,
            (
                SummaryTranscriptEntry,
                AiTitleTranscriptEntry,
                QueueOperationTranscriptEntry,
            ),
        ):
            continue
        prev = seen_session_for_uuid.get(entry.uuid)
        if prev is None:
            seen_session_for_uuid[entry.uuid] = entry.sessionId
        elif prev != entry.sessionId:
            duplicated_uuids.add(entry.uuid)

    sidecar = SessionSidecar(
        parents={
            sid: (line.parent_session_id, line.attachment_uuid)
            for sid, line in tree.sessions.items()
            if line.parent_session_id is not None
        },
        junctions={
            uuid: (jp.session_id, list(jp.target_sessions))
            for uuid, jp in tree.junction_points.items()
        },
        dedup_winners={
            # The surviving *entry's* raw sessionId, NOT node.session_id:
            # branch splitting rewrites node ids to "{trunk}@{uuid12}", and
            # a branch-qualified winner can never equal any raw
            # entry.sessionId — the partial load's enforcement would then
            # drop every copy of the uuid, silently deleting whole branches
            # from partial renders (caught by the streaming hash runs on
            # the reference archive).
            uuid: winner_sid
            for uuid in duplicated_uuids
            if uuid in tree.nodes
            and (winner_sid := tree.nodes[uuid].entry.sessionId) is not None
        },
    )
    try:
        cache_manager.save_session_sidecar(sidecar)
    except Exception as e:
        # A failed write rolls back and leaves the previous sidecar in
        # place, which later runs keep trusting. During a cache refresh
        # (``required``) the closing aggregate write would vouch for it,
        # so the refresh fails on contention or drops the sidecar
        # (``abandon_session_sidecar``). A rewrite after a complete
        # refresh is safe to lose: the sidecar it would replace already
        # describes the current files.
        if required:
            cache_manager.abandon_session_sidecar(e)
        logging.getLogger(__name__).warning("Failed to persist session sidecar: %s", e)


def _session_scoped_enabled() -> bool:
    """Whether the session-scoped incremental path may be used.

    ``CLAUDE_CODE_LOG_SESSION_SCOPED=0`` (or ``off``/``no``/``false``)
    forces the full-load path — the bisecting knob, mirroring
    ``CLAUDE_CODE_LOG_FRAGMENT_STORE`` / ``CLAUDE_CODE_LOG_RENDER_JOBS``.
    """
    raw = os.getenv("CLAUDE_CODE_LOG_SESSION_SCOPED")
    if raw is None:
        return True
    return raw.strip().lower() not in ("0", "off", "no", "false")


def _load_stale_session_transcripts(
    directory_path: Path,
    cache_manager: "CacheManager",
    stale_session_ids: list[str],
    silent: bool = False,
    entry_store: "Optional[ParsedEntryStore]" = None,
) -> Optional[tuple[list[TranscriptEntry], SessionTree]]:
    """Load only the named trunk sessions, faithful to the full load.

    The session-scoped incremental path: when the cache is fresh and only
    session files are stale, the full pipeline's output for those sessions
    is reproducible from the sessions' own files plus the persisted
    cross-session sidecar — so a one-session change no longer loads the
    whole project. Returns None to decline (missing sidecar or a stale
    session whose JSONL is gone), in which case the caller falls back to
    the full load, whose behaviour is unchanged.

    Fidelity argument, piece by piece (the equivalence tests hold it to
    byte-identity):

    - *Discovery*: sessions map to source files via the cache's messages
      table, not by filename stem — real archives contain files whose
      entries span two sessions (a continuation written into the previous
      session's file) and sessions with no file of their own. Every file
      holding any stale session's entries is loaded whole, in the
      directory's glob order, so per-file completeness and
      ``build_message_index``'s first-encountered tie-break match the
      full run. Co-resident fresh sessions ride along harmlessly — the
      per-session staleness check skips them at render time.
    - *Entries*: ``load_transcript`` per trunk file returns the same
      spliced (agent-inlined) per-file list the full load concatenates,
      and ``_integrate_agent_entries`` only consults anchors that live in
      the same trunk's files.
    - *Cross-session dedup*: every duplicated uuid's winner is enforced
      from the sidecar — losing copies are dropped up front, which is
      exactly the whole-project outcome, without depending on the loaded
      subset's (possibly partial) per-session first-timestamps. Uuids
      duplicated only *within* one session aren't in the winner map and
      dedup identically in any subset (same-session ties keep the first
      occurrence).
    - *Order*: ``traverse_session_tree`` emits a session's subtree
      contiguously, interleaving only child sessions at junctions —
      children outside the loaded set are exactly the entries the
      per-session filter drops from the full master list, so the loaded
      projection's order is unchanged. Queue-op splicing anchors within
      the session; metadata entries append per-file.
    - *Tree facts*: parent linkage / junction targets that cross into
      unloaded sessions are patched from the sidecar; ancestor sessions
      appear as empty stub lines so depth chains resolve as in the full
      tree. Workflow runs load per-session (the single-file loader).
    """
    sidecar = cache_manager.load_session_sidecar()
    if sidecar is None:
        return None

    file_map = cache_manager.get_session_file_map(stale_session_ids)
    needed_files = _resolve_session_source_files(
        directory_path, file_map, stale_session_ids, strict=False
    )
    if needed_files is None:
        return None

    trunk_files = [
        f
        for f in directory_path.glob("*.jsonl")
        if not f.name.startswith("agent-") and f.name in needed_files
    ]
    if {f.name for f in trunk_files} != needed_files:
        return None

    return _load_sessions_partial(
        directory_path,
        cache_manager,
        sidecar,
        trunk_files,
        silent,
        entry_store=entry_store,
        snapshot=True,
    )


def _resolve_session_source_files(
    directory_path: Path,
    file_map: Dict[str, set[str]],
    session_ids: list[str],
    strict: bool,
) -> Optional[set[str]]:
    """Which trunk files hold the named sessions' entries, or None to decline.

    Non-strict (the session-scoped incremental path): an *archived*
    session (cached rows, source gone) is skipped, matching the full
    path's outcome — it loads everything and still renders nothing for
    that session. (Pre-change, archived-stale sessions blocked the
    early exit forever AND full-loaded the project on every run.) A
    session whose stem-named file exists but whose cached rows don't
    point at it is an inconsistency this path declines to reason about.

    Strict (the streaming path's page loads): every named session must
    resolve to a complete, present file set — a partially-missing set
    would silently render a page without that session's messages, where
    the full path (loading whatever is on disk) renders its remnant. Any
    gap declines the whole streaming pass instead.
    """
    needed_files: set[str] = set()
    for sid in session_ids:
        session_files = {
            name for name in file_map.get(sid, set()) if not name.startswith("agent-")
        }
        missing = [
            name for name in session_files if not (directory_path / name).exists()
        ]
        if not session_files:
            if strict or _own_file_exists(directory_path, sid):
                return None
            continue  # archived: no source anywhere, nothing to render
        if missing:
            if strict or len(missing) != len(session_files):
                return None
            if _own_file_exists(directory_path, sid):
                return None
            continue  # archived: every mapped source is gone
        needed_files |= session_files
    return needed_files


def _own_file_exists(directory_path: Path, session_id: str) -> bool:
    """Whether ``<session_id>.jsonl`` exists; never for an id that isn't plain."""
    path = session_path(directory_path, session_id)
    return path is not None and path.exists()


def _load_sessions_partial(
    directory_path: Path,
    cache_manager: "CacheManager",
    sidecar: "SessionSidecar",
    trunk_files: list[Path],
    silent: bool,
    reelect_uuids: Optional[set[str]] = None,
    native_junction_uuids: Optional[set[str]] = None,
    entry_store: "Optional[ParsedEntryStore]" = None,
    snapshot: bool = False,
) -> tuple[list[TranscriptEntry], SessionTree]:
    """Load the given trunk files into a faithful partial (entries, tree).

    The shared core of the session-scoped incremental path and the
    streaming path's page loads — see ``_load_stale_session_transcripts``
    for the piece-by-piece fidelity argument.

    The two optional sets are the incremental cache refresh's deviations
    (work/render-format-once.md, stage 4), where the sidecar predates
    the modified files and is authoritative only for *old* facts:

    - ``reelect_uuids``: uuids whose old dedup-winner row must NOT be
      enforced — new copies changed the candidate set, and the refresh's
      closure guarantees every copy's session is loaded, so
      ``build_message_index`` re-runs the election natively with the
      full run's semantics.
    - ``native_junction_uuids``: junction uuids whose old sidecar row
      must NOT overwrite the locally built junction — a new child
      attached there, and the closure loaded all old targets, so the
      local junction is complete (the old row would erase the new
      target).
    """
    from .dag import (
        JunctionPoint,
        SessionDAGLine,
        build_dag,
        build_message_index,
        build_session_tree,
        extract_session_dag_lines,
    )
    from .workflow import load_session_workflow_runs, map_workflow_runs_by_tool_use

    all_messages: list[TranscriptEntry] = []
    with cache_manager.batch():
        for jsonl_file in trunk_files:
            all_messages.extend(
                load_transcript(
                    jsonl_file,
                    cache_manager,
                    None,
                    None,
                    silent,
                    entry_store=entry_store,
                    snapshot=snapshot,
                )
            )

    # NB: this mutates entries in place and is not idempotent (it appends
    # `#agent-{id}` to sessionId), which is why the store hands out deep
    # copies rather than the objects it holds.
    _integrate_agent_entries(all_messages)

    # Enforce the whole-project dedup outcome: drop every duplicated
    # uuid's losing copies before the DAG sees them. (A co-resident
    # session loaded only partially could otherwise present a skewed
    # first-timestamp and flip an intra-subset winner.)
    _metadata_types = (
        SummaryTranscriptEntry,
        AiTitleTranscriptEntry,
        QueueOperationTranscriptEntry,
    )
    kept_messages: list[TranscriptEntry] = []
    dropped_uuids: set[str] = set()
    surviving_uuids: set[str] = set()
    reelect = reelect_uuids or set()
    for entry in all_messages:
        if isinstance(entry, _metadata_types):
            kept_messages.append(entry)
            continue
        winner = (
            None if entry.uuid in reelect else sidecar.dedup_winners.get(entry.uuid)
        )
        # A winner is a raw sessionId, but sidecars persisted before the
        # branch-winner fix carry "{trunk}@{uuid12}" for uuids whose
        # surviving copy sits on a branch line — normalize to the trunk
        # (== the surviving entry's raw sessionId by construction) so
        # those sidecars enforce correctly instead of dropping every copy.
        if winner is not None and "@" in winner:
            winner = winner.split("@", 1)[0]
        if winner is not None and entry.sessionId != winner:
            dropped_uuids.add(entry.uuid)
        else:
            kept_messages.append(entry)
            surviving_uuids.add(entry.uuid)
    all_messages = kept_messages

    # Orphan-warning suppression: uuids we know exist outside the loaded
    # set (dropped dedup losers whose winner isn't loaded, cross-session
    # attachment points) plus the loaded sessions' own unreferenced
    # subagent files. Over-suppression only quiets a warning; it never
    # changes output — and a silent load raises none, so it skips
    # reading every sub-agent file of the loaded sessions.
    suppression: set[str] = (
        set()
        if silent
        else _scan_sidechain_uuids(directory_path, [f.stem for f in trunk_files])
    )
    suppression |= dropped_uuids - surviving_uuids
    suppression |= {
        attachment
        for (_parent, attachment) in sidecar.parents.values()
        if attachment is not None
    }

    with _dag_warnings_suppressed(silent):
        nodes = build_message_index(all_messages)
        build_dag(nodes, sidechain_uuids=suppression)
        lines = extract_session_dag_lines(nodes)
        tree = build_session_tree(nodes, lines)

    # Patch the cross-session facts the partial build cannot see. A line
    # whose parent resolved locally (both sessions loaded) keeps its local
    # resolution — it matches the full run by construction.
    for sid, line in tree.sessions.items():
        if line.parent_session_id is not None:
            continue
        parent_info = sidecar.parents.get(sid)
        if parent_info is not None:
            line.parent_session_id, line.attachment_uuid = parent_info

    # Ancestor stub lines (empty, never traversed from roots) so
    # depth chains walk to the same root the full tree has.
    for sid in list(tree.sessions.keys()):
        seen_chain: set[str] = set()
        current = tree.sessions[sid].parent_session_id
        while current is not None and current not in seen_chain:
            seen_chain.add(current)
            if current in tree.sessions:
                current = tree.sessions[current].parent_session_id
                continue
            parent_of_current = sidecar.parents.get(current, (None, None))
            tree.sessions[current] = SessionDAGLine(
                session_id=current,
                uuids=[],
                first_timestamp="",
                parent_session_id=parent_of_current[0],
                attachment_uuid=parent_of_current[1],
            )
            current = parent_of_current[0]

    # Junction points carry the full run's complete, ordered target list —
    # including targets in unloaded sessions the local build can't know.
    # (Refresh mode: native_junction_uuids keep their locally built
    # junction — a new child attached there and every target is loaded.)
    for uuid, (junction_sid, targets) in sidecar.junctions.items():
        if uuid in nodes and uuid not in (native_junction_uuids or set()):
            tree.junction_points[uuid] = JunctionPoint(
                uuid=uuid, session_id=junction_sid, target_sessions=list(targets)
            )

    # Workflow runs, scoped per loaded session (the single-file loader).
    tree.workflow_runs = {}
    for jsonl_file in trunk_files:
        for run in load_session_workflow_runs(jsonl_file, silent=silent):
            tree.workflow_runs[run.run_id] = run

    dag_ordered = traverse_session_tree(tree)
    queue_ops: list[QueueOperationTranscriptEntry] = [
        e for e in all_messages if isinstance(e, QueueOperationTranscriptEntry)
    ]
    metadata_entries: list[TranscriptEntry] = [
        e
        for e in all_messages
        if isinstance(e, (SummaryTranscriptEntry, AiTitleTranscriptEntry))
    ]
    all_entries = (
        _splice_queue_ops_chronologically(dag_ordered, queue_ops) + metadata_entries
    )
    tree.workflow_links = map_workflow_runs_by_tool_use(
        all_entries, list(tree.workflow_runs.values())
    )

    return all_entries, tree


# =============================================================================
# Deduplication
# =============================================================================


def _is_empty_thinking(entry: TranscriptEntry) -> bool:
    """True for assistant entries whose content is only empty thinking blocks.

    Interleaved-thinking streaming (Claude 5 family) routinely emits these
    signature-only entries; they carry nothing renderable.
    """
    if not isinstance(entry, AssistantTranscriptEntry):
        return False
    content = entry.message.content
    return bool(content) and all(
        isinstance(c, ThinkingContent) and not c.thinking.strip() for c in content
    )


def _resolve_survivor(uuid: str, remap: dict[str, str]) -> str:
    """Follow a dropped→survivor chain to its live end.

    Chains are at most a few hops (a run member remapped to a head that was
    itself a stutter survivor); the visited guard is a cheap cycle backstop.
    """
    visited: set[str] = set()
    while uuid in remap and uuid not in visited:
        visited.add(uuid)
        uuid = remap[uuid]
    return uuid


def deduplicate_messages(messages: list[TranscriptEntry]) -> list[TranscriptEntry]:
    """Remove duplicate messages based on (type, timestamp, sessionId, content_key).

    Messages with the exact same timestamp are duplicates by definition -
    the differences (like IDE selection tags) are just logging artifacts.

    We need a content-based key to handle two cases:
    1. Version stutter: Same message logged twice during Claude Code upgrade
       -> Same timestamp, same message.id or tool_use_id -> SHOULD deduplicate
    2. Concurrent tool results: Multiple tool results with same timestamp
       -> Same timestamp, different tool_use_ids -> should NOT deduplicate
    3. User text messages with same timestamp but different UUIDs (branch switch artifacts)
       -> Same timestamp, no tool_use_id -> SHOULD deduplicate, keep the one with most content

    A dropped entry can be a distinct DAG node whose children reference it by
    parentUuid (issue #259: consecutive empty-thinking entries within the same
    millisecond share the assistant dedup key). Dropping is recorded in a
    dropped→survivor map and dangling parentUuid/leafUuid references are
    rewritten to the survivor, so children re-parent instead of orphaning.
    Consecutive empty-thinking entries are additionally merged even across
    distinct timestamps — they render nothing and essentially never become
    fork points a posteriori.

    Args:
        messages: List of transcript entries to deduplicate

    Returns:
        List of deduplicated messages, preserving order (first occurrence kept,
        but replaced in-place if a better version is found later). Entries
        whose parent was dropped are mutated in place to point at the survivor.
    """
    # Track seen dedup_key -> index in deduplicated list (for in-place replacement)
    seen: dict[tuple[str, str, bool, str, str], int] = {}
    deduplicated: list[TranscriptEntry] = []
    # dropped uuid -> surviving uuid, for re-parenting children of dropped
    # entries (issue #259). Replacement cases (user text, ai-title) never
    # land here: their content_key is the uuid itself (or they have none).
    dropped_to_survivor: dict[str, str] = {}

    for message in messages:
        # Get basic message type
        message_type = getattr(message, "type", "unknown")

        # For system messages, include level to differentiate info/warning/error
        if isinstance(message, SystemTranscriptEntry):
            level = message.level or "info"
            message_type = f"system-{level}"

        # Get timestamp
        timestamp = getattr(message, "timestamp", "")

        # Get isMeta flag (slash command prompts have isMeta=True with same timestamp as parent)
        is_meta = getattr(message, "isMeta", False)

        # Get sessionId for multi-session report deduplication
        session_id = getattr(message, "sessionId", "")

        # Get content key for differentiating concurrent messages
        # - For assistant messages: use message.id + content block types
        #   (stutters share the same message.id AND content types;
        #   split content blocks share message.id but have distinct types)
        # - For user messages with tool results: use first tool_use_id
        # - For user text messages: use uuid (DAG parent references must stay valid)
        # - For summary messages: use leafUuid (summaries have no timestamp/uuid)
        # - For system messages: use uuid (different system events can share a timestamp)
        # - For passthrough entries: use uuid (DAG chain nodes)
        content_key = ""
        is_user_text = False
        if isinstance(message, AssistantTranscriptEntry):
            block_types = ":".join(c.type for c in message.message.content)
            content_key = f"{message.message.id}:{block_types}"
        elif isinstance(message, UserTranscriptEntry):
            # For user messages, check for tool results
            for item in message.message.content:
                if isinstance(item, ToolResultContent):
                    content_key = item.tool_use_id
                    break
            else:
                # No tool result found - this is a user text message.
                is_user_text = True
                content_key = message.uuid
        elif isinstance(message, SummaryTranscriptEntry):
            # Summaries have no timestamp or uuid - use leafUuid to keep them distinct
            content_key = message.leafUuid
        elif isinstance(message, AiTitleTranscriptEntry):
            # ai-title entries have no timestamp/uuid; collapse duplicates
            # per session so we don't carry the same title 12x downstream.
            # The last entry wins via prepare_session_ai_titles either way,
            # but deduping here keeps message lists tidy.
            session_id = message.sessionId
            content_key = "ai-title"
        elif isinstance(
            message,
            (
                SystemTranscriptEntry,
                PassthroughTranscriptEntry,
                AttachmentTranscriptEntry,
            ),
        ):
            content_key = message.uuid

        # Create deduplication key
        dedup_key = (message_type, timestamp, is_meta, session_id, content_key)

        if dedup_key in seen:
            # For user text messages, replace if new one has more content items
            if is_user_text and isinstance(message, UserTranscriptEntry):
                idx = seen[dedup_key]
                existing = deduplicated[idx]
                if isinstance(existing, UserTranscriptEntry) and len(
                    message.message.content
                ) > len(existing.message.content):
                    deduplicated[idx] = message  # Replace with better version
            elif isinstance(message, AiTitleTranscriptEntry):
                # Always keep the most recent ai-title per session — Claude
                # Code may refine the curated title across the session.
                deduplicated[seen[dedup_key]] = message
            else:
                # Skip duplicate — but remember which entry survived so
                # children of the dropped copy can be re-parented.
                dropped_uuid = getattr(message, "uuid", None)
                survivor_uuid = getattr(deduplicated[seen[dedup_key]], "uuid", None)
                if dropped_uuid and survivor_uuid and dropped_uuid != survivor_uuid:
                    dropped_to_survivor[dropped_uuid] = survivor_uuid
        else:
            seen[dedup_key] = len(deduplicated)
            deduplicated.append(message)

    deduplicated = _merge_empty_thinking_runs(deduplicated, dropped_to_survivor)

    if dropped_to_survivor:
        for entry in deduplicated:
            parent_uuid = getattr(entry, "parentUuid", None)
            if parent_uuid in dropped_to_survivor:
                # Safe cast: only BaseTranscriptEntry subclasses have parentUuid
                entry.parentUuid = _resolve_survivor(  # type: ignore[union-attr]
                    parent_uuid, dropped_to_survivor
                )
            elif (
                isinstance(entry, SummaryTranscriptEntry)
                and entry.leafUuid in dropped_to_survivor
            ):
                entry.leafUuid = _resolve_survivor(entry.leafUuid, dropped_to_survivor)

    return deduplicated


def _merge_empty_thinking_runs(
    entries: list[TranscriptEntry], dropped_to_survivor: dict[str, str]
) -> list[TranscriptEntry]:
    """Collapse consecutive empty-thinking entries onto the run's head.

    An empty-thinking entry whose (survivor-resolved) parent is another
    surviving empty-thinking entry in the same session is dropped, its uuid
    remapped to that parent, so children re-parent to the run head (issue
    #259 follow-up). Session boundaries block the merge — a cross-session
    parent link is a fork attachment point that must stay addressable.
    """
    surviving_by_uuid: dict[str, TranscriptEntry] = {}
    merged: list[TranscriptEntry] = []
    for entry in entries:
        if _is_empty_thinking(entry):
            assert isinstance(entry, AssistantTranscriptEntry)
            parent_uuid = (
                _resolve_survivor(entry.parentUuid, dropped_to_survivor)
                if entry.parentUuid
                else None
            )
            parent = surviving_by_uuid.get(parent_uuid) if parent_uuid else None
            if (
                parent is not None
                and _is_empty_thinking(parent)
                and getattr(parent, "sessionId", None) == entry.sessionId
            ):
                assert parent_uuid is not None
                dropped_to_survivor[entry.uuid] = parent_uuid
                continue
        merged.append(entry)
        uuid = getattr(entry, "uuid", None)
        if uuid:
            surviving_by_uuid[uuid] = entry
    return merged


@dataclass
class GenerationStats:
    """Track statistics for HTML generation across a project."""

    # Cache statistics
    files_loaded_from_cache: int = 0
    files_updated: int = 0

    # HTML generation statistics
    sessions_total: int = 0
    sessions_regenerated: int = 0
    combined_regenerated: bool = False

    # Timing (seconds)
    cache_time: float = 0.0
    render_time: float = 0.0
    total_time: float = 0.0

    # Errors/warnings collected during processing
    warnings: List[str] = field(default_factory=lambda: [])
    errors: List[str] = field(default_factory=lambda: [])

    def add_warning(self, msg: str) -> None:
        """Add a warning message."""
        self.warnings.append(msg)

    def add_error(self, msg: str) -> None:
        """Add an error message."""
        self.errors.append(msg)

    def summary(self, project_name: str) -> str:
        """Generate a concise summary line for this project."""
        parts: List[str] = [f"Project: {project_name}"]

        # Cache info
        cache_parts: List[str] = []
        if self.files_loaded_from_cache > 0:
            cache_parts.append(f"{self.files_loaded_from_cache} cached")
        if self.files_updated > 0:
            cache_parts.append(f"{self.files_updated} updated")
        if cache_parts:
            parts.append(f"  Cache: {', '.join(cache_parts)}")

        # HTML info
        html_parts: List[str] = []
        if self.sessions_total > 0:
            html_parts.append(
                f"{self.sessions_regenerated}/{self.sessions_total} sessions"
            )
        if self.combined_regenerated:
            html_parts.append("combined")
        if html_parts:
            parts.append(f"  HTML: {', '.join(html_parts)} regenerated")
        elif self.sessions_total > 0:
            parts.append("  HTML: up to date")

        # Timing
        if self.total_time > 0:
            time_str = f"  Time: {self.total_time:.1f}s"
            if self.cache_time > 0 or self.render_time > 0:
                time_str += (
                    f" (cache: {self.cache_time:.1f}s, render: {self.render_time:.1f}s)"
                )
            parts.append(time_str)

        return "\n".join(parts)


@dataclass
class RegenerationReport:
    """What ``convert_jsonl_to`` actually (re)wrote on a call.

    Combined output and per-session files are independent axes, so the CLI
    needs both to report accurately — e.g. it must not claim to have
    "combined" anything when only session files were rewritten and the
    combined transcript was skipped as current. Passed in by the caller and
    populated in place (the ``Path`` return contract is unchanged).
    """

    combined_regenerated: bool = False
    sessions_regenerated: int = 0


def _get_page_html_path(page_number: int, variant_suffix: str = "") -> str:
    """Get the HTML filename for a given page number.

    Page 1 is combined_transcripts{suffix}.html, page 2+ are
    combined_transcripts{suffix}_N.html. The `variant_suffix` encodes
    ``--detail``/``--compact`` variants (see `utils.variant_suffix`)
    so each variant owns its own page files and cache rows.
    """
    base = f"combined_transcripts{variant_suffix}"
    if page_number == 1:
        return f"{base}.html"
    return f"{base}_{page_number}.html"


def combined_link_available(
    output_dir: Path, variant_suffix: str, ext: str, write_combined: bool
) -> bool:
    """Whether a session page should carry the combined-transcript back-link.

    It should iff the file it points at will be there to receive the click:
    this run's combined output when we're writing one, and otherwise
    whatever a previous run left on disk.

    Deliberately not just ``write_combined``. Keying the *rendered page* on
    the run's mode made its content depend on something the freshness check
    knows nothing about, so the state stuck: a page rendered by a
    ``--combined no`` run (every watch tick) kept no link for good, and
    later full runs saw a current file and skipped it. An archive ended up
    with some session pages linking and some not, decided by which run
    happened to render each. Under `serve --watch` the combined page is not
    rewritten but is still on disk and still served, so the link stays good
    and the divergence never arises.

    Paginated projects name page 1 ``combined_transcripts{suffix}.{ext}``
    too (see ``_get_page_html_path``), so one check covers both layouts.
    """
    if write_combined:
        return True
    return (output_dir / f"combined_transcripts{variant_suffix}.{ext}").exists()


def combined_output_outdated(
    output_dir: Path, variant_suffix: str, ext: str, theme: str
) -> bool:
    """Is an existing combined output stamped by another version or theme?

    A ``--combined no`` run (every ``watch`` tick and ``serve --watch`` by
    default) never rewrites the combined output, yet its session pages
    carry a back-link to it (``combined_link_available``). Left alone, a
    theme switch would strand a combined page in the old theme next to
    session pages in the new one, and an upgrade would leave it in the old
    rendering (inline base64 images before 1.9, say) for as long as only
    watches run. Callers use this to promote such a run to writing the
    combined output once; after that it carries the current stamp and the
    run goes back to skipping it. ``False`` when there is no combined file,
    no stamp (not ours) or a format without one (JSON). Paginated projects
    name page 1 like the single file, and the paginated pass then
    re-checks every page's stamp itself.
    """
    from .html.renderer import check_html_version, html_generator_stamp

    if ext not in ("html", "md"):
        return False
    # Markdown carries the same generator comment, without a theme.
    found = check_html_version(
        output_dir / f"combined_transcripts{variant_suffix}.{ext}"
    )
    if found is None:
        return False
    current = html_generator_stamp(theme) if ext == "html" else get_library_version()
    return found != current


def _variant_label_from_suffix(suffix: str) -> str:
    """Human-readable label for a filename suffix (e.g. '.agent.compact')."""
    if not suffix:
        # The empty suffix is the default level — tool/TOOL since #159, NOT
        # full (which is now the ``.hook`` variant).
        return "Tool"
    parts = [p for p in suffix.split(".") if p]
    # Capitalise each segment; "compact" stays lowercased as the adverb.
    # Replace hyphens with spaces so "user-only" renders as "User only"
    # rather than "User-only" in the UI.
    nice = [p.capitalize().replace("-", " ") if p != "compact" else p for p in parts]
    return " · ".join(nice)


def _enumerate_project_variants(
    project_dir: Path, project_name: str
) -> List[Dict[str, str]]:
    """List variant entry files present in a project directory.

    Looks for top-level `combined_transcripts*.html` entries (page 1 of
    each variant), sorted so the default (tool, empty-suffix) variant
    comes first.
    Paginated `_N` trailers are excluded by the regex.

    Returns a list of ``{"file": relative-path, "label": human-name,
    "suffix": variant-suffix-string}`` dicts the index template can
    iterate over.
    """
    from .utils import VARIANT_ENTRY_RE

    variants: List[Dict[str, str]] = []
    if not project_dir.is_dir():
        return variants
    for entry in sorted(project_dir.glob("combined_transcripts*.html")):
        m = VARIANT_ENTRY_RE.match(entry.name)
        if m is None:
            continue
        suffix = m.group(1) or ""
        variants.append(
            {
                "file": f"{project_name}/{entry.name}",
                "label": _variant_label_from_suffix(suffix),
                "suffix": suffix,
            }
        )
    # Default (empty suffix) first, others alphabetical.
    variants.sort(key=lambda v: (v["suffix"] != "", v["suffix"]))
    return variants


# Regex pattern to match and update the next link marker block
_NEXT_LINK_PATTERN = re.compile(
    r'(<!-- PAGINATION_NEXT_LINK_START -->.*?class="page-nav-link next) last-page(".*?<!-- PAGINATION_NEXT_LINK_END -->)',
    re.DOTALL,
)

# Closing delimiter of the block above, as a plain string. Finding it in a
# prefix of the file proves the whole nav block is in that prefix, which is
# what lets `_enable_next_link_on_previous_page` answer from a bounded read.
_NEXT_LINK_END_MARKER = "<!-- PAGINATION_NEXT_LINK_END -->"

# How much of a page to read before deciding whether it needs the edit.
#
# `transcript.html` emits the nav block exactly once, in the page header
# directly after the inlined stylesheet, so its offset is bounded by the
# template's own preamble rather than by the transcript: across a 22-page
# 253MB archive it never ended past 110KB. 512KB is a wide margin on that,
# and being wrong is not a correctness problem — a page whose block falls
# outside the prefix takes the full read below, exactly as before.
_NAV_BLOCK_PREFIX_CHARS = 512 * 1024


def _enable_next_link_on_previous_page(
    output_dir: Path, page_number: int, variant_suffix: str = ""
) -> bool:
    """Enable the next link on a previous page by removing the last-page class.

    When a new page is created, the previous page's "Next" link (which was hidden
    with the last-page CSS class) needs to be revealed. This function performs
    an in-place edit to remove that class.

    Args:
        output_dir: Directory containing the HTML files
        page_number: The page number whose next link should be enabled
        variant_suffix: Variant infix for path resolution.

    Returns:
        True if the file was modified, False otherwise
    """
    if page_number < 1:
        return False

    page_path = output_dir / _get_page_html_path(page_number, variant_suffix)
    if not page_path.exists():
        return False

    # Decide from a bounded prefix whether this page needs the edit at all.
    #
    # The obvious guard -- `if "last-page" not in content` -- cannot ever
    # fire: every page inlines the rule that hides the link,
    # `.page-nav-link.next.last-page { display: none }`, so the bare
    # substring is always present. The result was that each call read the
    # whole page back and ran a DOTALL backtracking `subn` over it, on
    # every page, on every conversion. On a watched project that is the
    # dominant per-tick cost -- 253MB re-read and ~5.2s of regex per tick
    # over a 22-page archive, to change nothing on 21 of the 22.
    #
    # The delimiters are what distinguish the real nav block both from
    # that CSS rule and from transcript content quoting the class name, so
    # a prefix containing the closing delimiter can answer for the file.
    # ``errors="replace"`` guards against lone surrogates that may have
    # been written here previously (issue #139): pre-fix runs encoded
    # JSON-decoded surrogates straight into the HTML, and a strict
    # read-back would crash on revisit. Replacing them here lets older
    # corrupt pages still rewrite cleanly.
    with page_path.open(encoding="utf-8", errors="replace") as handle:
        prefix = handle.read(_NAV_BLOCK_PREFIX_CHARS)
    if _NEXT_LINK_END_MARKER in prefix and not _NEXT_LINK_PATTERN.search(prefix):
        return False

    content = page_path.read_text(encoding="utf-8", errors="replace")

    # Replace the pattern to remove last-page class
    new_content, count = _NEXT_LINK_PATTERN.subn(r"\1\2", content)

    if count > 0:
        atomic_write_text(page_path, new_content)
        return True

    return False


def _assign_sessions_to_pages(
    sessions: Dict[str, SessionCacheData], page_size: int
) -> List[List[str]]:
    """Assign sessions to pages, never splitting sessions across pages.

    Args:
        sessions: Dict mapping session_id to SessionCacheData
        page_size: Maximum messages per page (overflow allowed to keep sessions intact)

    Returns:
        List of pages, each containing a list of session_ids
    """
    pages: List[List[str]] = []
    current_page: List[str] = []
    current_count = 0

    # Sort sessions chronologically by first_timestamp
    sorted_sessions = sorted(sessions.values(), key=lambda s: s.first_timestamp or "")

    for session in sorted_sessions:
        # Add session to current page (never split sessions)
        current_page.append(session.session_id)
        current_count += session.message_count

        # If page now exceeds limit, close it and start fresh
        if current_count > page_size:
            pages.append(current_page)
            current_page = []
            current_count = 0

    # Don't forget the last page
    if current_page:
        pages.append(current_page)

    return pages


def compute_session_data(
    messages: List[TranscriptEntry],
    *,
    include_cwd: bool = True,
    warmup_session_ids: Optional[set[str]] = None,
) -> Dict[str, SessionCacheData]:
    """Compute per-session ``SessionCacheData`` from a flat message list.

    Shared by every site that needs per-session metadata — the cache
    writer (``_update_cache_with_session_data``), the pagination
    cache-miss fallback (``_build_session_data_from_messages``), and
    the projects-index nav builder (``_collect_project_sessions``).
    All three previously inlined slight variants of this loop; the
    divergences were deliberately consolidated onto two locked rules:

    - **D1** (count un-keyed assistant usage): assistant entries with
      a ``requestId`` are deduped via ``seen_request_ids`` (a retried
      entry is counted exactly once); assistant entries *without* a
      ``requestId`` are always counted. Both the cache and fallback
      paths previously used distinct rules — the cache truthy-guard
      (``request_id and request_id not in seen``) silently zeroed
      un-keyed usage; the fallback already counted it. Unified here
      to "count un-keyed everywhere".

    - **D2** (include ``PassthroughTranscriptEntry`` in
      ``message_count``): Passthrough entries
      (``type: progress``, ``agent-setting``, …) participate in the
      DAG chain and contribute to project size. The cache path
      already counted them today; the fallback excluded them. Unified
      here to "count Passthrough everywhere".

    Other invariants preserved:

    - ``get_parent_session_id`` coalesces agent synthetic sessionIds
      (``{trunk}#agent-{id}``) into their parent trunk session.
    - ``warmup_session_ids`` (caller-supplied; typically from
      ``get_warmup_session_ids``) is filtered upfront — the entry is
      never recorded if its coalesced sessionId is a warmup id. Pass
      ``None`` to skip the filter; callers that need cache-style
      end-of-loop filtering can prune the returned dict themselves.
    - ``Summary`` / ``AiTitle`` / ``Attachment`` entries are skipped
      (they carry no session-content fields; ``Summary`` / ``AiTitle``
      contribute via ``prepare_session_summaries`` /
      ``prepare_session_ai_titles`` instead).
    - The first non-empty ``teamName`` per session wins.
    - The first user entry whose text passes
      ``should_use_as_session_starter`` provides the preview.
    - ``cwd`` is captured from whichever entry first creates the
      session record (only when ``include_cwd=True``; the
      pagination fallback historically left ``cwd=None`` and still
      may, since it's only used by the cache write path).
    """
    from .parser import extract_text_content

    warmup = warmup_session_ids or set()
    session_summaries = prepare_session_summaries(messages)
    session_ai_titles = prepare_session_ai_titles(messages)

    result: Dict[str, SessionCacheData] = {}
    # Token-dedup is global across the whole projects-worth of
    # messages: a retried assistant entry shares its ``requestId``
    # regardless of which session it ended up in. Mirrors
    # ``compute_project_aggregates``.
    seen_request_ids: set[str] = set()
    # Each session's newest activity entry: it replaces the newest-entry
    # ``last_timestamp`` at the end, so only a session without any
    # activity keeps that (is_activity_entry).
    last_activity: Dict[str, str] = {}

    for message in messages:
        if not hasattr(message, "sessionId") or isinstance(
            message,
            (
                SummaryTranscriptEntry,
                AiTitleTranscriptEntry,
                AttachmentTranscriptEntry,
            ),
        ):
            continue

        session_id = coalesce_trunk_session_id(message, warmup)
        if not session_id:
            continue

        if session_id not in result:
            kwargs: Dict[str, Any] = {
                "session_id": session_id,
                "summary": session_summaries.get(session_id),
                "ai_title": session_ai_titles.get(session_id),
                "first_timestamp": getattr(message, "timestamp", ""),
                "last_timestamp": getattr(message, "timestamp", ""),
                "message_count": 0,
                "first_user_message": "",
            }
            if include_cwd:
                kwargs["cwd"] = getattr(message, "cwd", None)
            result[session_id] = SessionCacheData(**kwargs)

        cache = result[session_id]
        cache.message_count += 1
        current_timestamp = getattr(message, "timestamp", "")
        # The latest, not the last: the order is the DAG's, not the clock's.
        if current_timestamp > cache.last_timestamp:
            cache.last_timestamp = current_timestamp
        if is_activity_entry(message) and current_timestamp > (
            last_activity.get(session_id, "")
        ):
            last_activity[session_id] = current_timestamp

        # Teammates: first non-None teamName per session wins.
        if not cache.team_name:
            tn = getattr(message, "teamName", None)
            if tn:
                cache.team_name = tn

        # First user-entry text becomes the preview (gated by
        # should_use_as_session_starter to skip warmup/system-y
        # openers).
        if (
            isinstance(message, UserTranscriptEntry)
            and not cache.first_user_message
            and hasattr(message, "message")
        ):
            first_user_content = extract_text_content(message.message.content)
            if should_use_as_session_starter(first_user_content):
                cache.first_user_message = create_session_preview(first_user_content)

        # Assistant token usage — D1: count un-keyed always, dedup
        # repeats of a present ``requestId``.
        if isinstance(message, AssistantTranscriptEntry) and hasattr(
            message, "message"
        ):
            msg_data = message.message
            if hasattr(msg_data, "usage") and msg_data.usage:
                request_id = getattr(message, "requestId", None)
                if request_id is not None and request_id in seen_request_ids:
                    continue  # repeat of a credited id — skip
                if request_id is not None:
                    seen_request_ids.add(request_id)
                usage = msg_data.usage
                cache.total_input_tokens += getattr(usage, "input_tokens", 0) or 0
                cache.total_output_tokens += getattr(usage, "output_tokens", 0) or 0
                cache.total_cache_creation_tokens += (
                    getattr(usage, "cache_creation_input_tokens", 0) or 0
                )
                cache.total_cache_read_tokens += (
                    getattr(usage, "cache_read_input_tokens", 0) or 0
                )
                if not getattr(message, "isSidechain", False):
                    context = turn_context_tokens(usage)
                    if context > (cache.peak_context_tokens or 0):
                        cache.peak_context_tokens = context

    for session_id, timestamp in last_activity.items():
        result[session_id].last_timestamp = timestamp
    return result


def session_token_fields(data: Optional[SessionCacheData]) -> Dict[str, Any]:
    """A session's token figures for an index or nav row.

    The minimal theme's meta lines read these (peak · new · out); the
    classic theme reads none of them.
    """
    if data is None:
        return {}
    return {
        "total_input_tokens": data.total_input_tokens,
        "total_output_tokens": data.total_output_tokens,
        "total_cache_creation_tokens": data.total_cache_creation_tokens,
        "peak_context_tokens": data.peak_context_tokens,
    }


def _provider_session_token_fields(
    totals: "Optional[ProviderTokenTotals]",
) -> Dict[str, Any]:
    """``session_token_fields`` for a provider that reports only cumulative
    session totals (Codex): the same keys, the peak unknown."""
    return {
        "total_input_tokens": totals.input_tokens if totals else 0,
        "total_output_tokens": totals.output_tokens if totals else 0,
        "total_cache_creation_tokens": 0,
        "peak_context_tokens": None,
    }


def compute_session_residuals(messages: List[TranscriptEntry]) -> Dict[str, int]:
    """Per-session count of traversed entries ``compute_session_data`` skips.

    The complement of ``compute_session_data``'s ``message_count`` over
    the same entry list: entries a session owns that that function
    deliberately does not count — ``attachment`` and ``ai-title`` — so
    that together the two account for every entry with a session
    attribution. ``Summary`` entries carry no sessionId and are handled
    project-wide instead (they bypass DAG traversal entirely, so a count
    of their cached rows is exact).

    This exists because ``projects.total_message_count`` is
    ``len(messages)`` of the *traversed* list, while cached message rows
    are the *parsed* list, and attachments can be dropped in between —
    so the incremental refresh (§ 2.14) cannot derive the total from row
    counts. Persisted per session (migration 010), it makes the identity

        total = Σ(message_count + residual_count) + #summary rows

    hold exactly, which is what lets the refresh move the total by delta.
    """
    residuals: Dict[str, int] = {}
    for message in messages:
        if not hasattr(message, "sessionId") or not isinstance(
            message,
            (
                SummaryTranscriptEntry,
                AiTitleTranscriptEntry,
                AttachmentTranscriptEntry,
            ),
        ):
            continue
        session_id = coalesce_trunk_session_id(message, set())
        if not session_id:
            continue
        residuals[session_id] = residuals.get(session_id, 0) + 1
    return residuals


def compute_project_aggregates(messages: List[TranscriptEntry]) -> Dict[str, Any]:
    """Compute project-wide aggregates (token totals + bookend timestamps).

    Single source of truth for the four token totals and the
    earliest/latest timestamp pair that appear on project cards in
    the projects index. Applies the same D1 rule as
    ``compute_session_data`` (count un-keyed assistant usage,
    dedup repeats of a present ``requestId``).

    ``total_message_count`` is ``len(messages)`` — the raw count
    including ``PassthroughTranscriptEntry`` and every other entry
    type. The cache path always reported this; per D2 the projects
    index now agrees.

    ``latest_timestamp`` is the project's last activity, by the rule
    ``compute_session_data`` applies to its sessions: the newest
    ``is_activity_entry`` entry, else the newest entry.
    """
    total_input_tokens = 0
    total_output_tokens = 0
    total_cache_creation_tokens = 0
    total_cache_read_tokens = 0
    earliest_timestamp = ""
    latest_timestamp = ""
    latest_activity = ""
    seen_request_ids: set[str] = set()

    for message in messages:
        if hasattr(message, "timestamp"):
            ts = getattr(message, "timestamp", "")
            if ts:
                if not latest_timestamp or ts > latest_timestamp:
                    latest_timestamp = ts
                if not earliest_timestamp or ts < earliest_timestamp:
                    earliest_timestamp = ts
                if is_activity_entry(message) and ts > latest_activity:
                    latest_activity = ts

        if message.type == "assistant" and hasattr(message, "message"):
            assistant_message = getattr(message, "message")
            if not (hasattr(assistant_message, "usage") and assistant_message.usage):
                continue
            request_id = getattr(message, "requestId", None)
            if request_id is not None and request_id in seen_request_ids:
                continue
            if request_id is not None:
                seen_request_ids.add(request_id)
            usage = assistant_message.usage
            total_input_tokens += usage.input_tokens or 0
            total_output_tokens += usage.output_tokens or 0
            if usage.cache_creation_input_tokens:
                total_cache_creation_tokens += usage.cache_creation_input_tokens
            if usage.cache_read_input_tokens:
                total_cache_read_tokens += usage.cache_read_input_tokens

    return {
        "total_message_count": len(messages),
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "total_cache_creation_tokens": total_cache_creation_tokens,
        "total_cache_read_tokens": total_cache_read_tokens,
        "earliest_timestamp": earliest_timestamp,
        "latest_timestamp": latest_activity or latest_timestamp,
    }


def _build_session_data_from_messages(
    messages: List[TranscriptEntry],
) -> Dict[str, SessionCacheData]:
    """Build session data from messages when cache is unavailable.

    Pagination cache-miss fallback. Thin delegate to
    ``compute_session_data``; mirrors the cache writer's
    warmup-filter shape so the two paths produce identical session
    sets. The ``cwd`` field was historically unset on this path and
    remains so (``include_cwd=False``) — only the cache writer needs
    it and adding it would mean rebuilding the cache on every
    fallback render.
    """
    warmup = get_warmup_session_ids(messages)
    return compute_session_data(messages, include_cwd=False, warmup_session_ids=warmup)


def _plan_page(
    page_num: int,
    total_pages: int,
    page_session_ids: List[str],
    session_data: Dict[str, SessionCacheData],
    page_size: int,
    suffix: str,
    title: str,
    page_message_count: int,
) -> tuple[str, Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """Plan one combined page from cached session data alone.

    Returns ``(page_title, page_info, page_stats, page_cache_args)`` —
    everything the render and the parent's cache write need, none of it
    derived from loaded entries except ``page_message_count`` (the count
    of entries actually rendered, which the caller measures from its own
    message grouping). Shared by ``_generate_paginated_html`` and the
    streaming path so the two can never drift.
    """
    from .utils import format_timestamp

    html_path = _get_page_html_path(page_num, suffix)
    first_timestamp = None
    last_timestamp = None
    total_input_tokens = 0
    total_output_tokens = 0
    total_cache_creation_tokens = 0
    total_cache_read_tokens = 0
    peak_context_tokens: Optional[int] = None
    # The cached count must be the sessions-table sum, because
    # is_page_stale() compares it against SUM(sessions.message_count)
    # on the next run. len(page_messages) counts what's rendered
    # (including Summary/AiTitle/Attachment entries that
    # compute_session_data skips), so caching it left any page where
    # the two rules diverge permanently "message_count_changed" —
    # regenerating on every single run.
    page_sessions_message_count = 0

    for session_id in page_session_ids:
        if session_id in session_data:
            s = session_data[session_id]
            page_sessions_message_count += s.message_count
            if s.first_timestamp and (
                first_timestamp is None or s.first_timestamp < first_timestamp
            ):
                first_timestamp = s.first_timestamp
            if s.last_timestamp and (
                last_timestamp is None or s.last_timestamp > last_timestamp
            ):
                last_timestamp = s.last_timestamp
            total_input_tokens += s.total_input_tokens
            total_output_tokens += s.total_output_tokens
            total_cache_creation_tokens += s.total_cache_creation_tokens
            total_cache_read_tokens += s.total_cache_read_tokens
            if s.peak_context_tokens is not None:
                peak_context_tokens = max(
                    peak_context_tokens or 0, s.peak_context_tokens
                )

    # Build page_info for navigation
    has_prev = page_num > 1
    is_last_page = page_num == total_pages

    page_info = {
        "page_number": page_num,
        "prev_link": _get_page_html_path(page_num - 1, suffix) if has_prev else None,
        "next_link": _get_page_html_path(page_num + 1, suffix),
        "is_last_page": is_last_page,
    }

    # Build page_stats
    date_range = ""
    if first_timestamp and last_timestamp:
        first_fmt = format_timestamp(first_timestamp)
        last_fmt = format_timestamp(last_timestamp)
        if first_fmt == last_fmt:
            date_range = first_fmt
        else:
            date_range = f"{first_fmt} - {last_fmt}"
    elif first_timestamp:
        date_range = format_timestamp(first_timestamp)

    token_parts: List[str] = []
    if total_input_tokens:
        token_parts.append(f"Input: {total_input_tokens:,}")
    if total_output_tokens:
        token_parts.append(f"Output: {total_output_tokens:,}")
    if total_cache_creation_tokens:
        token_parts.append(f"Cache Creation: {total_cache_creation_tokens:,}")
    if total_cache_read_tokens:
        token_parts.append(f"Cache Read: {total_cache_read_tokens:,}")
    token_summary = " | ".join(token_parts) if token_parts else None

    page_stats = {
        "message_count": page_message_count,
        "date_range": date_range,
        "token_summary": token_summary,
        # The figures behind ``token_summary``, for the minimal theme's
        # header (peak · new · out); the peak is the page's largest.
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "total_cache_creation_tokens": total_cache_creation_tokens,
        "peak_context_tokens": peak_context_tokens,
    }

    page_title = f"{title} - Page {page_num}" if page_num > 1 else title
    page_cache_args = {
        "page_number": page_num,
        "html_path": html_path,
        "page_size_config": page_size,
        "session_ids": page_session_ids,
        "message_count": page_sessions_message_count,
        "first_timestamp": first_timestamp,
        "last_timestamp": last_timestamp,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "total_cache_creation_tokens": total_cache_creation_tokens,
        "total_cache_read_tokens": total_cache_read_tokens,
        "variant_suffix": suffix,
    }
    return page_title, page_info, page_stats, page_cache_args


def _render_page_unit_inline(
    unit: RenderUnit,
    output_dir: Path,
    *,
    image_export_mode: Optional[str],
    depth: RenderingDepth,
    compact: bool,
    no_recaps: bool,
    theme: str,
    fragment_store: "Optional[RenderFragmentStore]",
    session_tree: Optional[SessionTree],
    archive_search_link: Optional[str],
) -> None:
    """Render one combined-page unit in-process and write its file."""
    from .html.renderer import HtmlRenderer

    assert unit.entries is not None  # every page unit is planned with them
    page_renderer = HtmlRenderer(image_export_mode=image_export_mode or "referenced")
    page_renderer.depth = depth
    page_renderer.compact = compact
    page_renderer.no_recaps = no_recaps
    page_renderer.theme = theme
    page_renderer.fragment_store = fragment_store
    html_content = page_renderer.generate(
        unit.entries,
        unit.title,
        output_dir=output_dir,
        page_info=unit.page_info,
        page_stats=unit.page_stats,
        session_tree=session_tree,
        archive_search_link=archive_search_link,
    )
    # errors="replace": surrogateescape-decoded bytes from upstream
    # JSONL may carry lone surrogates (issue #139); strict UTF-8
    # encoding crashes here. Replace with U+FFFD so output stays
    # valid UTF-8.
    atomic_write_text(output_dir / unit.file_name, html_content)


def _generate_paginated_html(
    messages: List[TranscriptEntry],
    output_dir: Path,
    title: str,
    page_size: int,
    cache_manager: "CacheManager",
    session_data: Dict[str, SessionCacheData],
    working_directories: List[str],
    silent: bool = False,
    session_tree: Optional[SessionTree] = None,
    depth: RenderingDepth = DEFAULT_DEPTH,
    compact: bool = False,
    no_recaps: bool = False,
    theme: str = DEFAULT_THEME,
    archive_search_link: Optional[str] = None,
    render_pool: "Optional[RenderPool]" = None,
    fragment_store: "Optional[RenderFragmentStore]" = None,
    image_export_mode: Optional[str] = None,
) -> tuple[Path, bool]:
    """Generate paginated HTML files for combined transcript.

    Args:
        render_pool: Optional pool to fan the stale pages out over. None
            (the default) renders them inline, one at a time.
        image_export_mode: The conversion's image mode (None → embedded),
            honored per page so a referenced-mode run writes
            ``images/`` files instead of silently embedding.
        fragment_store: Optional per-conversion fragment store shared with
            the per-session pass, so inline page renders reuse (and seed)
            each message's formatted fragment.
        messages: All messages (deduplicated)
        output_dir: Directory to write HTML files
        title: Base title for the pages
        page_size: Maximum messages per page
        cache_manager: Cache manager for the project
        session_data: Session metadata from cache
        working_directories: Working directories for project display name
        silent: Suppress verbose output
        archive_search_link: Relative href to the archive-search page; see
            ``convert_jsonl_to``. Every page of a paginated project gets it.
        theme: HTML theme. Pages share filenames and cache rows across
            themes; ``is_page_stale`` reads the theme from each page's stamp.

    Returns:
        ``(first_page_path, wrote_any)`` — the path to the first page
        (combined_transcripts.html) and whether at least one page was
        actually (re)written (False when every page was current/skipped), so
        the caller can report regeneration accurately.
    """
    from .utils import variant_suffix as _variant_suffix

    suffix = _variant_suffix(depth, compact, "html", no_recaps=no_recaps)

    # Check if page size changed - if so, invalidate all pages
    cached_page_size = cache_manager.get_page_size_config()
    if cached_page_size is not None and cached_page_size != page_size:
        if not silent:
            print(
                f"Page size changed from {cached_page_size} to {page_size}, regenerating all pages"
            )
        old_paths = cache_manager.invalidate_all_pages()
        # Delete old page files
        for html_path in old_paths:
            page_file = output_dir / html_path
            if page_file.exists():
                page_file.unlink()

    # Assign sessions to pages
    pages: List[List[str]] = _assign_sessions_to_pages(session_data, page_size)

    if not pages:
        # No sessions, generate empty page
        pages = [[]]

    # Clean up orphan pages if page count decreased — scoped to this
    # variant so we don't delete another variant's live pages.
    old_page_count = cache_manager.get_page_count(suffix)
    new_page_count = len(pages)
    if old_page_count > new_page_count:
        for orphan_page_num in range(new_page_count + 1, old_page_count + 1):
            orphan_path = output_dir / _get_page_html_path(orphan_page_num, suffix)
            if orphan_path.exists():
                orphan_path.unlink()

    # Group messages by session for fast lookup (agent messages grouped
    # under their parent session since they don't have their own pages).
    # Each message's master-list ordinal is grouped alongside it: stale
    # page units carry their slice of entries *and* those ordinals, so a
    # render worker's fragment-store keys name the same positions the
    # parent's do (see RenderUnit.entries / entry_ordinals).
    messages_by_session: Dict[str, List[TranscriptEntry]] = {}
    ordinals_by_session: Dict[str, List[int]] = {}
    for ordinal, msg in enumerate(messages):
        session_id = getattr(msg, "sessionId", None)
        if session_id:
            key = get_parent_session_id(session_id)
            messages_by_session.setdefault(key, []).append(msg)
            ordinals_by_session.setdefault(key, []).append(ordinal)

    first_page_path = output_dir / _get_page_html_path(1, suffix)

    # Track whether any page was actually (re)written this call — pages that
    # are current are skipped individually, so a run can write nothing.
    wrote_any = False

    # Stale pages, collected before any rendering starts so they can be
    # dispatched together, plus the cache-write arguments to replay per page
    # once its file lands (the parent owns every DB write).
    stale_units: list[RenderUnit] = []
    page_cache_args: dict[int, dict[str, Any]] = {}

    # Plan each page
    for page_num, page_session_ids in enumerate(pages, start=1):
        html_path = _get_page_html_path(page_num, suffix)
        page_file = output_dir / html_path

        # Check if page is stale (resolve against the real output_dir so an
        # --output run doesn't report file_missing on every page forever).
        is_stale, reason = cache_manager.is_page_stale(
            page_num,
            page_size,
            suffix,
            output_dir=output_dir,
            expected_session_ids=page_session_ids,
            theme=theme,
        )

        if not is_stale and page_file.exists():
            if not silent:
                print(f"Page {page_num} is current, skipping regeneration")
            continue

        if not silent:
            print(f"Generating page {page_num} ({reason})...")

        # Collect messages for this page (and their master-list ordinals,
        # dispatched with the unit so workers never load the transcript)
        page_messages: List[TranscriptEntry] = []
        page_ordinals: List[int] = []
        for session_id in page_session_ids:
            if session_id in messages_by_session:
                page_messages.extend(messages_by_session[session_id])
                page_ordinals.extend(ordinals_by_session[session_id])

        # Queue this page. Rendering is deferred so the whole stale set can
        # be dispatched together; the cache write below is replayed from
        # `page_cache_args` in the parent once the file lands.
        page_title, page_info, page_stats, cache_args = _plan_page(
            page_num,
            len(pages),
            page_session_ids,
            session_data,
            page_size,
            suffix,
            title,
            len(page_messages),
        )
        stale_units.append(
            RenderUnit(
                kind="page",
                key=page_num,
                file_name=html_path,
                title=page_title,
                entries=page_messages,
                entry_ordinals=page_ordinals,
                session_ids=page_session_ids,
                page_info=page_info,
                page_stats=page_stats,
            )
        )
        page_cache_args[page_num] = cache_args

    def _render_page_inline(unit: RenderUnit) -> None:
        _render_page_unit_inline(
            unit,
            output_dir,
            image_export_mode=image_export_mode,
            depth=depth,
            compact=compact,
            no_recaps=no_recaps,
            theme=theme,
            fragment_store=fragment_store,
            session_tree=session_tree,
            archive_search_link=archive_search_link,
        )

    def _record_page(unit: RenderUnit) -> None:
        nonlocal wrote_any
        wrote_any = True
        cache_manager.update_page_cache(**page_cache_args[unit.key])

    dispatch_render_units(
        stale_units,
        render_pool,
        _render_page_inline,
        _record_page,
        label=lambda unit: f"page {unit.key}",
        fragment_store=fragment_store,
    )

    # Reveal the "Next" link on every page that is no longer last. This
    # used to run per-page, before rendering page N, which made page N's
    # generation edit page N-1's file — a write ordering the parallel path
    # can't honour. Doing it once, after all pages have landed, is both
    # order-independent and idempotent: the helper is a no-op on a page
    # that has no `last-page` class left to strip.
    for page_num in range(1, len(pages)):
        _enable_next_link_on_previous_page(output_dir, page_num, suffix)

    return first_page_path, wrote_any


def convert_jsonl_to_html(
    input_path: Path,
    output_path: Optional[Path] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    generate_individual_sessions: bool = True,
    use_cache: bool = True,
    silent: bool = False,
    page_size: int = 2000,
    depth: RenderingDepth = DEFAULT_DEPTH,
    force: bool = False,
) -> Path:
    """Convert JSONL transcript(s) to HTML file(s).

    Convenience wrapper around convert_jsonl_to() for HTML format. The
    ``depth`` default matches the CLI (``DEFAULT_DEPTH`` == TOOL /
    ``--depth tool``); pass ``RenderingDepth.HOOK`` to render everything.
    """
    return convert_jsonl_to(
        "html",
        input_path,
        output_path,
        from_date,
        to_date,
        generate_individual_sessions,
        use_cache,
        silent,
        page_size=page_size,
        depth=depth,
        force=force,
    )


def _is_paginated(
    *, total_message_count: int, page_size: int, existing_page_count: int
) -> bool:
    """Does this project's combined output come out as pages, not one file?

    The rule three passes have to agree on, so it is written once:
    ``convert_jsonl_to``'s ``use_pagination`` (which decides for real,
    routing to ``_generate_paginated_html``), the Phase-1b staleness
    replay in ``_combined_output_is_stale``, and the Phase-1c streaming
    gate. The latter two plan work on the assumption that the pagination
    pass will reach the same answer, and a divergence would show up as
    pages silently not regenerating.

    The second clause is what keeps an already-paginated project
    paginated after its message count drops back under ``page_size``:
    the pages exist on disk and in the cache, so the pass must keep
    maintaining them rather than switch to a single combined file and
    strand them.

    Callers supply the counts because they source them differently (a
    cache row, a loaded message list, or both), but the predicate they
    feed them to is the same one.
    """
    return total_message_count > page_size or existing_page_count > 1


def _combined_output_is_stale(
    cache_manager: "CacheManager",
    output_path: Path,
    effective_output_dir: Path,
    format: str,
    page_size: int,
    suffix: str,
    theme: str = DEFAULT_THEME,
) -> bool:
    """Cache-only combined-output staleness, pagination-aware.

    The Phase-1b early exit used to ask ``is_transcript_stale`` about
    ``combined_transcripts.html`` only — a name a *paginated* project has
    no cache row for, so every paginated project read "stale" and
    full-loaded on every direct conversion even when nothing changed.
    This helper reproduces the actual decision: for a paginated project
    it replays the pagination pass's plan (same session→page assignment
    from cached session data, same ``is_page_stale`` per page, same
    page-size / page-count invalidation triggers) without loading a
    single entry. Any deviation the plan would act on — page-size change,
    page-count change, a stale or missing page — reports stale, which
    routes to the full path exactly as before.

    Only sound when the cache is fresh (the caller's gate): the cached
    session table then matches the source tree, so the recomputed
    assignment is the one the pagination pass would compute after a load.
    """
    cached_data = cache_manager.get_cached_project_data()
    existing_page_count = cache_manager.get_page_count(suffix)
    paginated = (
        format == "html"
        and cached_data is not None
        and _is_paginated(
            total_message_count=cached_data.total_message_count,
            page_size=page_size,
            existing_page_count=existing_page_count,
        )
    )
    if not paginated:
        stale, _reason = cache_manager.is_transcript_stale(
            output_path.name, None, output_dir=effective_output_dir, theme=theme
        )
        return stale

    cached_page_size = cache_manager.get_page_size_config()
    if cached_page_size is not None and cached_page_size != page_size:
        return True

    # The pagination pass assigns cached sessions ∩ sessions-on-disk (it
    # intersects with the loaded transcripts; with a fresh cache, "some
    # source file on disk holds this session's entries" is the same set).
    assert cached_data is not None
    on_disk = {
        f.name
        for f in cache_manager.project_path.glob("*.jsonl")
        if not f.name.startswith("agent-")
    }
    file_map = cache_manager.get_session_file_map()
    session_data = {
        sid: data
        for sid, data in cached_data.sessions.items()
        if any(
            name in on_disk
            for name in file_map.get(sid, set())
            if not name.startswith("agent-")
        )
    }
    pages: List[List[str]] = _assign_sessions_to_pages(session_data, page_size)
    if not pages:
        pages = [[]]
    if existing_page_count != len(pages):
        return True
    for page_num, page_session_ids in enumerate(pages, start=1):
        page_file = effective_output_dir / _get_page_html_path(page_num, suffix)
        is_stale, _reason = cache_manager.is_page_stale(
            page_num,
            page_size,
            suffix,
            output_dir=effective_output_dir,
            expected_session_ids=page_session_ids,
            theme=theme,
        )
        if is_stale or not page_file.exists():
            return True
    return False


# The memory knee both of the conversion's RAM-for-CPU trades decline at,
# as a multiple of the project's transcript bytes. Two things read it, and
# they are deliberately the *same* number so the degradation ladder is
# continuous — which is why it is one constant: two that must move
# together would eventually drift apart.
#
# Where the number comes from: measured serial peaks on the largest real
# project (803MB of transcripts) are 1252MB with the fragment store off
# (~1.56x bytes on disk) and 1521MB with it on (~1.9x — the +269MB is the
# fragment text plus per-entry overhead, work/render-format-once.md § 4.9).
# 2.4x is that store-on peak plus a ~25% margin.
#
# Beneath it, in order:
#
# - ``_make_fragment_store`` declines the store, so the conversion runs at
#   its pre-store footprint instead of trading its last RAM for CPU.
#   Whenever that happens the render pool's own memory cap (a far higher
#   bar, ~10x bytes) has already declined too, so a store-less conversion
#   is always a serial one and needs no worker-side coordination.
# - ``_should_stream`` makes a paginated conversion stream page-by-page
#   rather than full-load, picking up exactly where that ladder left off
#   and bounding peak residency at one page.
#
# Above it, roomier machines keep the fanned full-load path untouched.
_MIN_AVAILABLE_MEMORY_PER_TRANSCRIPT_BYTE = 2.4


def _streaming_mode() -> str:
    """``CLAUDE_CODE_LOG_STREAMING``: ``force`` | ``off`` | ``auto``.

    ``1``/``on``/``true`` forces the streaming path wherever it is
    structurally eligible; ``0``/``off``/``false`` disables it (the
    bisecting knob, mirroring the branch's other kill-switches); unset
    lets the memory valve decide.
    """
    raw = os.getenv("CLAUDE_CODE_LOG_STREAMING", "").strip().lower()
    if raw in ("1", "on", "yes", "true"):
        return "force"
    if raw in ("0", "off", "no", "false"):
        return "off"
    return "auto"


# On a roomy machine, streaming still wins whenever the work is
# page-sparse, because per-page partial loads replace the whole-project
# load that dominates an incremental run. Measured on the 8-core/16GB VM
# against a 137MB/26-page archive (scripts/bench_render.py): incremental
# (1 page + 3 sessions stale) streamed at 2.0s/276MB vs the fan-out full
# path's 3.3s/542MB, while a full rebuild streamed at 11.1s vs the
# fan-out's 6.7s — the crossover sits near 36% of pages stale (streamed
# wall scales ~linearly with stale pages; the full path pays the full
# load regardless and fans the rendering out). 1/3 keeps a margin under
# that crossover, which moves only weakly with core count because the
# full load, not rendering, is the fixed cost.
_STREAMING_MAX_SPARSE_FRACTION = 1.0 / 3.0


def _resident_project_bytes(
    input_path: Path, cache_manager: "Optional[CacheManager]"
) -> int:
    """The project's transcript bytes less the images a parse doesn't hold
    (`utils.resident_transcript_bytes`), as far as the cache has counted
    them: what every memory check sizes a conversion from."""
    image_bytes = cache_manager.image_bytes_by_file() if cache_manager else {}
    return resident_transcript_bytes(input_path, image_bytes)


def _should_stream(transcript_bytes: int) -> Optional[str]:
    """How this conversion should stream page-by-page, if at all.

    Returns ``None`` (don't stream), ``"always"`` (stream every eligible
    page pass), or ``"sparse"`` (stream only if the pass turns out
    page-sparse — see ``_STREAMING_MAX_SPARSE_FRACTION``; the count of
    pages needing work only exists once the pass has planned its pages,
    so the final decision lives in ``_stream_paginated_conversion``).

    Auto mode is a memory valve with a sparse fallback: under
    ``_MIN_AVAILABLE_MEMORY_PER_TRANSCRIPT_BYTE`` times the project's
    transcript bytes — the regime where the serial full load (~1.56x bytes
    store-less, ~1.9x with the store) is at risk and every fan-out has
    already declined — the pass always streams, bounding peak residency
    at one page's sessions instead of the project. With more memory than
    that (or none measurable), streaming is still the wall-clock winner
    for page-sparse work, so the pass runs in sparse mode and declines
    itself when the work turns out dense (falling through to the full
    load + fan-out, which wins dense rebuilds on a roomy machine).
    """
    mode = _streaming_mode()
    if mode == "off":
        return None
    if mode == "force":
        return "always"
    if transcript_bytes <= 0:
        return None
    from .render_pool import available_memory_bytes

    available = available_memory_bytes()
    if (
        available is not None
        and available < transcript_bytes * _MIN_AVAILABLE_MEMORY_PER_TRANSCRIPT_BYTE
    ):
        return "always"
    return "sparse"


def _stream_paginated_conversion(
    input_path: Path,
    effective_output_dir: Path,
    cache_manager: "CacheManager",
    title: str,
    page_size: int,
    *,
    depth: RenderingDepth,
    compact: bool,
    no_timestamps: bool,
    no_recaps: bool,
    theme: str,
    image_export_mode: Optional[str],
    archive_search_link: Optional[str],
    generate_individual_sessions: bool,
    write_combined: bool,
    silent: bool,
    sparse_only: bool = False,
) -> Optional[tuple[Path, bool, int]]:
    """Convert a paginated project page-by-page, never loading it whole.

    ``sparse_only`` is the roomy-machine mode (``_should_stream`` →
    ``"sparse"``): once the pages needing work are known, the pass
    declines itself unless they are at most
    ``_STREAMING_MAX_SPARSE_FRACTION`` of the plan — dense rebuilds
    belong to the full load + fan-out there.

    Streaming stage 3 (work/render-format-once.md): the page plan is
    computed from cached session data alone (the same assignment
    ``_generate_paginated_html`` makes), then each page needing work —
    a stale page, or stale session files on it — loads only the source
    files holding that page's sessions through the stage-2 partial-load
    machinery, renders the page and its stale session files together
    against a per-page fragment store, and drops it all before the next
    page. Peak residency becomes max(page, co-resident files) instead of
    the whole project, which is what lets a machine under ~2x its largest
    project convert it at all.

    Fidelity leans entirely on already-verified pieces: page membership
    and stats are cache-derived exactly as the full pagination pass
    derives them; each page's entries are the same per-trunk projections
    the stage-2 loader was proven byte-identical on; and cross-page
    couplings (anchors, tool pairing) are already severed by pagination
    itself in the full path. Rendering is inline/serial — this path runs
    precisely where every fan-out has already declined for memory.

    Returns ``(first_page_path, combined_regenerated,
    sessions_regenerated)``, or None to decline — a missing sidecar or
    project data, or any session whose source-file set is incomplete —
    in which case the caller falls through to the full-load path,
    unchanged. Cache writes made before a mid-loop decline are exactly
    the writes the full path would make for those pages, so a partial
    pass never leaves inconsistent state.
    """
    from .utils import variant_suffix as _variant_suffix

    page_suffix = _variant_suffix(depth, compact, "html", no_recaps=no_recaps)
    session_suffix = _variant_suffix(depth, compact, "html", no_timestamps, no_recaps)

    sidecar = cache_manager.load_session_sidecar()
    if sidecar is None:
        return None
    cached_data = cache_manager.get_cached_project_data()
    if cached_data is None:
        return None
    file_map = cache_manager.get_session_file_map()

    # The pagination pass assigns cached sessions ∩ sessions-on-disk (it
    # intersects with the loaded transcripts; with a fresh cache, "some
    # source file on disk holds this session's entries" is the same set —
    # the _combined_output_is_stale equivalence).
    on_disk = {
        f.name for f in input_path.glob("*.jsonl") if not f.name.startswith("agent-")
    }
    session_data = {
        sid: data
        for sid, data in cached_data.sessions.items()
        if any(
            name in on_disk
            for name in file_map.get(sid, set())
            if not name.startswith("agent-")
        )
    }
    if not session_data:
        return None

    first_page_path = effective_output_dir / _get_page_html_path(1, page_suffix)
    wrote_any = False
    sessions_regenerated = 0

    with cache_manager.batch():
        # Page-size change and orphan cleanup, exactly as the full
        # pagination pass does them (idempotent: a mid-loop decline hands
        # the full path the same state it would have produced itself).
        cached_page_size = cache_manager.get_page_size_config()
        if cached_page_size is not None and cached_page_size != page_size:
            if not silent:
                print(
                    f"Page size changed from {cached_page_size} to {page_size}, "
                    "regenerating all pages"
                )
            for html_path in cache_manager.invalidate_all_pages():
                page_file = effective_output_dir / html_path
                if page_file.exists():
                    page_file.unlink()

        pages: List[List[str]] = _assign_sessions_to_pages(session_data, page_size)
        if not pages:
            return None

        old_page_count = cache_manager.get_page_count(page_suffix)
        if old_page_count > len(pages):
            for orphan_page_num in range(len(pages) + 1, old_page_count + 1):
                orphan_path = effective_output_dir / _get_page_html_path(
                    orphan_page_num, page_suffix
                )
                if orphan_path.exists():
                    orphan_path.unlink()

        stale_session_ids: set[str] = set()
        if generate_individual_sessions:
            stale_session_ids = {
                sid
                for sid, _reason in cache_manager.get_stale_sessions(
                    variant=session_suffix,
                    ext="html",
                    output_dir=effective_output_dir,
                    combined_linked=combined_link_available(
                        effective_output_dir, session_suffix, "html", write_combined
                    ),
                    theme=theme,
                )
            }

        # Plan the work before rendering any of it: which pages are stale
        # (or missing), and which carry stale session files. Pure cache
        # and stat queries — cheap enough to run before the sparse gate.
        page_work: List[tuple[int, List[str], bool, str, set[str]]] = []
        for page_num, page_session_ids in enumerate(pages, start=1):
            page_file = effective_output_dir / _get_page_html_path(
                page_num, page_suffix
            )
            is_stale, reason = cache_manager.is_page_stale(
                page_num,
                page_size,
                page_suffix,
                output_dir=effective_output_dir,
                expected_session_ids=page_session_ids,
                theme=theme,
            )
            page_needs_render = is_stale or not page_file.exists()
            page_stale_sessions = stale_session_ids & set(page_session_ids)
            if page_needs_render or page_stale_sessions:
                page_work.append(
                    (
                        page_num,
                        page_session_ids,
                        page_needs_render,
                        reason,
                        page_stale_sessions,
                    )
                )

        # The sparse gate: on a roomy machine the streamed pass only wins
        # while the work is a small slice of the plan; a dense pass
        # declines to the full load + fan-out. Cache writes so far
        # (page-size invalidation, orphan cleanup) are exactly what the
        # full path would have done itself.
        if sparse_only and len(page_work) > len(pages) * _STREAMING_MAX_SPARSE_FRACTION:
            return None
        # Each page's fragment-store valve sizes from its files less
        # their images (`utils.resident_bytes`).
        image_bytes = cache_manager.image_bytes_by_file()

        if not silent:
            print(
                f"Streaming conversion for {input_path.name}: "
                f"{len(page_work)} of {len(pages)} page(s) need work"
            )

        for (
            page_num,
            page_session_ids,
            page_needs_render,
            reason,
            page_stale_sessions,
        ) in page_work:
            html_path = _get_page_html_path(page_num, page_suffix)

            # Load just this page's sessions (plus whatever co-resides in
            # their files), faithful to the full load via the sidecar.
            needed_files = _resolve_session_source_files(
                input_path, file_map, list(page_session_ids), strict=True
            )
            if needed_files is None:
                return None
            trunk_files = [
                f
                for f in input_path.glob("*.jsonl")
                if not f.name.startswith("agent-") and f.name in needed_files
            ]
            if {f.name for f in trunk_files} != needed_files:
                return None
            page_entries, page_tree = _load_sessions_partial(
                input_path, cache_manager, sidecar, trunk_files, silent, snapshot=True
            )
            page_entries = deduplicate_messages(page_entries)

            # One fragment store per page: the page render seeds it, the
            # page's session files reuse it, and it dies with the page —
            # so its keys (this load's entry ordinals) never cross loads,
            # and its memory is bounded by the page. The valve compares
            # against the page's own source bytes.
            page_bytes = resident_bytes(trunk_files, image_bytes)
            fragment_store = _make_fragment_store("html", transcript_bytes=page_bytes)
            if fragment_store is not None:
                fragment_store.set_entry_ordinals(page_entries)

            if page_needs_render:
                if not silent:
                    print(f"Generating page {page_num} ({reason})...")
                messages_by_session: Dict[str, List[TranscriptEntry]] = {}
                for msg in page_entries:
                    msg_sid = getattr(msg, "sessionId", None)
                    if msg_sid:
                        messages_by_session.setdefault(
                            get_parent_session_id(msg_sid), []
                        ).append(msg)
                page_messages: List[TranscriptEntry] = []
                for session_id in page_session_ids:
                    page_messages.extend(messages_by_session.get(session_id, []))

                page_title, page_info, page_stats, cache_args = _plan_page(
                    page_num,
                    len(pages),
                    page_session_ids,
                    session_data,
                    page_size,
                    page_suffix,
                    title,
                    len(page_messages),
                )
                unit = RenderUnit(
                    kind="page",
                    key=page_num,
                    file_name=html_path,
                    title=page_title,
                    entries=page_messages,
                    session_ids=list(page_session_ids),
                    page_info=page_info,
                    page_stats=page_stats,
                )
                _render_page_unit_inline(
                    unit,
                    effective_output_dir,
                    image_export_mode=image_export_mode,
                    depth=depth,
                    compact=compact,
                    no_recaps=no_recaps,
                    theme=theme,
                    fragment_store=fragment_store,
                    session_tree=page_tree,
                    archive_search_link=archive_search_link,
                )
                cache_manager.update_page_cache(**cache_args)
                wrote_any = True

            if generate_individual_sessions and page_stale_sessions:
                sessions_regenerated += _generate_individual_session_files(
                    "html",
                    page_entries,
                    effective_output_dir,
                    None,
                    None,
                    cache_manager,
                    False,
                    image_export_mode,
                    silent=silent,
                    session_tree=page_tree,
                    depth=depth,
                    compact=compact,
                    write_combined=write_combined,
                    no_timestamps=no_timestamps,
                    no_recaps=no_recaps,
                    theme=theme,
                    render_pool=None,
                    fragment_store=fragment_store,
                    restrict_to_sessions=page_stale_sessions,
                )

        # Reveal the "Next" link on every page that is no longer last —
        # the same idempotent post-pass the full pagination path runs.
        for page_num in range(1, len(pages)):
            _enable_next_link_on_previous_page(
                effective_output_dir, page_num, page_suffix
            )

    return first_page_path, wrote_any, sessions_regenerated


# ===== convert_jsonl_to's partial paths =====
#
# Two ways a directory conversion can finish without loading the whole
# project, tried in order before the full load. Both have the same shape,
# which is this branch's central contract: check preconditions, attempt a
# partial path, and return the conversion's ``Path`` if it handled the
# work or ``None`` to fall through to the next path (ultimately the
# unchanged full load). A decline must be indistinguishable from never
# having been attempted, so neither writes output or mutates ``report``
# on any path that returns ``None``.


def _try_current_or_session_scoped(
    *,
    input_path: Path,
    output_path: Path,
    effective_output_dir: Path,
    cache_manager: Optional["CacheManager"],
    cache_refresh: "CacheRefresh",
    format: str,
    ext: str,
    suffix: str,
    page_size: int,
    from_date: Optional[str],
    to_date: Optional[str],
    force_regenerate: bool,
    write_combined: bool,
    generate_individual_sessions: bool,
    image_export_mode: Optional[str],
    depth: RenderingDepth,
    compact: bool,
    no_timestamps: bool,
    no_recaps: bool,
    theme: str,
    silent: bool,
    report: Optional["RegenerationReport"],
    entry_store: "Optional[ParsedEntryStore]" = None,
) -> Optional[Path]:
    """Finish from the cache alone, when the combined output is current.

    Covers the two outcomes that share those preconditions, in order:

    - **Nothing is stale.** Return without loading anything.
    - **Only session files are stale.** Their bytes are reproducible from
      those sessions' own JSONL plus the persisted cross-session sidecar,
      so regenerate just those — no whole-project load
      (work/render-format-once.md, streaming stage 2).

    Both need the same staleness answers, which is why they are one
    function rather than two: splitting them would compute
    ``_combined_output_is_stale`` and ``get_stale_sessions`` twice.

    **On ``cache_refresh``.** This used to refuse outright whenever the
    cache had been updated, which made the path unreachable for the case
    it helps most: a live session gaining messages, where every run has
    new bytes by definition. The refusal was really about one risk — the
    staleness check here is per-session *message counts*, so a session
    whose content changed without its count changing would be missed.

    An INCREMENTAL refresh rules that out. It only succeeds after
    proving every modified file's cached rows are an exact prefix of its
    current rows (``_incremental_cache_refresh``), i.e. the change was a
    pure append; with append-only sources a changed session always
    changes its count. It also keeps the cross-session sidecar current
    (``merge_session_sidecar``), which is the other thing the partial
    load needs. A FULL refresh carries neither guarantee, so it still
    refuses.

    Note this mostly unlocks ``--combined no``: when a combined output
    exists, the session's growth makes it stale and
    ``_combined_output_is_stale`` bails us out to the streaming path
    anyway.

    Returns ``None`` when the preconditions don't hold, when the combined
    output is stale, or when the session-scoped load declines.
    """
    if (
        cache_manager is None
        or cache_refresh is CacheRefresh.FULL
        or from_date is not None
        or to_date is not None
        or force_regenerate
    ):
        return None

    # Check if the combined output is stale — unless it isn't produced at
    # all (`--combined no`), in which case its absence must not veto the
    # early exit. For a single-file combined, `is_transcript_stale` runs
    # the version-marker sniff on the same resolved file; for a
    # *paginated* project (which has no `combined_transcripts.html` cache
    # row, so that check would read "stale" on every run and this early
    # exit never fired for them at all) the helper replays the pagination
    # pass's own per-page staleness plan from cached session data alone.
    if write_combined:
        combined_stale = _combined_output_is_stale(
            cache_manager,
            output_path,
            effective_output_dir,
            format,
            page_size,
            suffix,
            theme,
        )
    else:
        combined_stale = False
    if combined_stale:
        return None

    # Check if any session file of this variant is stale
    stale_sessions = cache_manager.get_stale_sessions(
        variant=suffix,
        ext=ext,
        output_dir=effective_output_dir,
        combined_linked=combined_link_available(
            effective_output_dir, suffix, ext, write_combined
        ),
        theme=theme,
    )
    if not stale_sessions or not generate_individual_sessions:
        # Nothing needs regeneration - skip loading
        if not silent:
            print(
                f"All HTML files are current for {input_path.name}, "
                "skipping regeneration"
            )
        # Nothing regenerated: report defaults (False / 0) stand.
        return output_path

    if not _session_scoped_enabled():
        return None
    partial = _load_stale_session_transcripts(
        input_path,
        cache_manager,
        [sid for sid, _reason in stale_sessions],
        silent,
        entry_store=entry_store,
    )
    if partial is None:
        return None

    partial_messages, partial_tree = partial
    partial_messages = deduplicate_messages(partial_messages)
    if not silent:
        print(
            f"Regenerating {len(stale_sessions)} stale "
            f"session file(s) for {input_path.name} "
            "(session-scoped, combined output current)"
        )
    sessions_regenerated = _generate_individual_session_files(
        format,
        partial_messages,
        effective_output_dir,
        None,
        None,
        cache_manager,
        False,
        image_export_mode,
        silent=silent,
        session_tree=partial_tree,
        depth=depth,
        compact=compact,
        write_combined=write_combined,
        no_timestamps=no_timestamps,
        no_recaps=no_recaps,
        theme=theme,
        render_pool=None,
        fragment_store=None,
    )
    if report is not None:
        report.combined_regenerated = False
        report.sessions_regenerated = sessions_regenerated
    return output_path


def _try_streaming(
    *,
    input_path: Path,
    effective_output_dir: Path,
    cache_manager: Optional["CacheManager"],
    format: str,
    page_size: int,
    from_date: Optional[str],
    to_date: Optional[str],
    force_regenerate: bool,
    write_combined: bool,
    generate_individual_sessions: bool,
    image_export_mode: Optional[str],
    archive_search_link: Optional[str],
    depth: RenderingDepth,
    compact: bool,
    no_timestamps: bool,
    no_recaps: bool,
    theme: str,
    silent: bool,
    report: Optional["RegenerationReport"],
) -> Optional[Path]:
    """Convert a paginated project page-by-page, if this run should.

    Streaming stage 3 (work/render-format-once.md). On a memory-tight
    machine (or when forced by ``CLAUDE_CODE_LOG_STREAMING=1``) a
    paginated project converts from cache-planned partial loads instead
    of loading whole; a roomy machine streams too when the pass turns out
    page-sparse (the daily-run shape), where partial loads beat the
    whole-project load the full path would pay. The sidecar
    ``ensure_fresh_cache`` just (re)persisted makes the partial loads
    faithful even right after a cache update.

    Returns ``None`` when the preconditions don't hold, when the project
    isn't paginated, when ``_should_stream`` declines, or when the pass
    itself declines (sparse mode meeting dense work).
    """
    if (
        format != "html"
        or cache_manager is None
        or from_date is not None
        or to_date is not None
        or force_regenerate
        or not write_combined
    ):
        return None

    from .utils import variant_suffix as _page_variant_suffix

    stream_page_suffix = _page_variant_suffix(
        depth, compact, "html", no_recaps=no_recaps
    )
    stream_cached = cache_manager.get_cached_project_data()
    stream_paginated = stream_cached is not None and _is_paginated(
        total_message_count=stream_cached.total_message_count,
        page_size=page_size,
        existing_page_count=cache_manager.get_page_count(stream_page_suffix),
    )
    if not stream_paginated:
        return None
    stream_decision = _should_stream(_resident_project_bytes(input_path, cache_manager))
    if stream_decision is None:
        return None

    stream_dirs = cache_manager.get_working_directories()
    stream_title = (
        f"Claude Transcripts - {get_project_display_name(input_path.name, stream_dirs)}"
    )
    streamed = _stream_paginated_conversion(
        input_path,
        effective_output_dir,
        cache_manager,
        stream_title,
        page_size,
        depth=depth,
        compact=compact,
        no_timestamps=no_timestamps,
        no_recaps=no_recaps,
        theme=theme,
        image_export_mode=image_export_mode,
        archive_search_link=archive_search_link,
        generate_individual_sessions=(
            generate_individual_sessions and input_path.is_dir()
        ),
        write_combined=write_combined,
        silent=silent,
        sparse_only=stream_decision == "sparse",
    )
    if streamed is None:
        return None

    streamed_path, streamed_combined, streamed_sessions = streamed
    if report is not None:
        report.combined_regenerated = streamed_combined
        report.sessions_regenerated = streamed_sessions
    return streamed_path


@releases_what_it_parses
def convert_jsonl_to(
    format: str,
    input_path: Path,
    output_path: Optional[Path] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    generate_individual_sessions: bool = True,
    use_cache: bool = True,
    silent: bool = False,
    image_export_mode: Optional[str] = None,
    page_size: int = 2000,
    depth: RenderingDepth = DEFAULT_DEPTH,
    compact: bool = False,
    update_cache: bool = True,
    output_root: Optional[Path] = None,
    write_combined: bool = True,
    no_timestamps: bool = False,
    no_recaps: bool = False,
    theme: str = DEFAULT_THEME,
    force_regenerate: bool = False,
    report: Optional["RegenerationReport"] = None,
    archive_search_link: Optional[str] = None,
    render_jobs: Optional[int] = None,
    entry_store: "Optional[ParsedEntryStore]" = None,
    force: bool = False,
    window_sessions: Optional[frozenset[str]] = None,
) -> Path:
    """Convert JSONL transcript(s) to the specified format.

    Args:
        format: Output format ("html", "md", or "markdown").
        input_path: Path to JSONL file or directory.
        output_path: Optional output path.
        from_date: Optional start date filter.
        to_date: Optional end date filter.
        generate_individual_sessions: Whether to generate individual session files.
        use_cache: Whether to use caching.
        silent: Whether to suppress output.
        image_export_mode: Image export mode ("placeholder", "embedded", "referenced").
        page_size: Maximum messages per page for combined transcript pagination.
            If None, uses format default (embedded for HTML, referenced for Markdown).
        depth: Output depth level (full, high, low, minimal).
        force_regenerate: Always (re)generate, bypassing the version-marker
            staleness skip. The CLI sets this for an explicit ``--output``
            (issue #221): the staleness heuristic only knows the embedded
            version, not which source produced the file, so a same-version
            file at a user-chosen path was kept even when a different
            transcript was requested — silent stale content. The tool's own
            managed ``combined_transcripts*`` artifacts still use the skip.
        report: Optional out-parameter (a ``RegenerationReport``). When
            provided, it is populated in place with what was actually
            (re)written: ``combined_regenerated`` (the combined transcript /
            paginated pages) and ``sessions_regenerated`` (count of individual
            session files). Kept separate so the CLI can report accurately —
            it must gate the word "combined" on ``combined_regenerated`` and
            not claim to have combined anything when only session files were
            written (e.g. ``--combined no``, or a current combined alongside a
            regenerated session). Leaves the ``Path`` return contract (that
            ~20 callers rely on) unchanged.
        archive_search_link: Relative href from this project's output
            directory to the archive-search page, e.g. ``../search.html``.
            HTML only, and only passed by the hierarchy conversion — that is
            the caller that writes a ``search.html`` for it to point at, and
            the only one that knows how deep the project sits below the
            index root. None leaves the link out of the rendered page.
        render_jobs: Worker processes for rendering this project's own
            output files (combined pages + per-session files), which are
            independent of one another. ``None`` (the default) consults
            ``$CLAUDE_CODE_LOG_RENDER_JOBS``: unset (or ``auto``) resolves
            to the CPU count — the fan-out is on by default — while ``1``
            or ``off`` opts out into inline rendering, the historical
            single-threaded behaviour. An explicit int overrides the
            environment. See ``build_render_pool`` for the further
            conditions under which a pool is actually created.
        force: With a date window, write over the files of the view that
            already exist at the destination. Without it a windowed run
            raises ``WindowOutputExists`` before writing anything when one
            does (see ``window_session_ids`` for which session pages it
            writes). Nothing is removed either way.
        window_sessions: With a date window, the sessions the caller read
            the window as showing (``process_projects_hierarchy`` links
            these from its index and checked their pages): no other
            session page is written, even for a session that gained a
            message in the window since.
        theme: HTML theme: ``"classic"``, ``"minimal"``, or ``"default"``
            (the built-in default, ``utils.DEFAULT_THEME``). Ignored for
            Markdown/JSON. Themes overwrite the same filenames; every
            staleness check compares the theme in each file's generator
            stamp, so switching theme regenerates every output this run
            writes. Under ``write_combined=False`` an
            existing combined output in another theme is rewritten too (see
            ``combined_output_outdated``), so no archive is left mixed.
    """
    if not input_path.exists():
        raise FileNotFoundError(f"Input path not found: {input_path}")

    # Initialize cache manager for directory mode
    cache_manager = None
    if use_cache and input_path.is_dir():
        try:
            library_version = get_library_version()
            cache_manager = CacheManager(input_path, library_version)
        except Exception as e:
            print(f"Warning: Failed to initialize cache manager: {e}")

    ext = get_file_extension(format)
    theme = output_theme(format, theme)

    # Initialize working_directories for both branches (used by pagination in directory mode)
    working_directories: List[str] = []

    # session_tree is populated in directory mode (DAG already built);
    # None in single-file mode (renderer builds it on demand)
    session_tree: Optional[SessionTree] = None

    from .utils import variant_suffix as _variant_suffix

    suffix = _variant_suffix(depth, compact, format, no_timestamps, no_recaps)

    # Output destination decoupled from `input_path` (#151). Both
    # branches below assign to `effective_output_dir`; declare it
    # upfront so pyright sees it as defined unconditionally.
    effective_output_dir: Path = output_root if output_root is not None else input_path

    if input_path.is_file():
        # Single file mode - cache only available for directory mode
        if output_path is None:
            output_path = input_path.with_suffix(f"{suffix}.{ext}")
            if output_root is not None:
                output_root.mkdir(parents=True, exist_ok=True)
                output_path = output_root / output_path.name
        messages = load_transcript(input_path, silent=silent)
        # Parent agent entries and assign synthetic session IDs (same as
        # directory mode) so DAG-based ordering handles sidechain placement.
        _integrate_agent_entries(messages)
        title = f"Claude Transcript - {input_path.stem}"
        cache_refresh = CacheRefresh.NONE  # No cache in single file mode
        cache_was_updated = False

        # Single-file workflow support (#174 PR3): a lone ``<SID>.jsonl`` still
        # has its run data in the sibling ``<SID>/subagents/workflows/`` dir, so
        # discover + link it exactly like directory mode and splice the tree.
        # Only build a SessionTree when runs exist — otherwise leave
        # ``session_tree=None`` so the no-workflow single-file path (the common
        # case) is byte-identical to before.
        from .workflow import (
            load_session_workflow_runs,
            map_workflow_runs_by_tool_use,
        )

        single_file_runs = load_session_workflow_runs(input_path, silent=silent)
        if single_file_runs:
            session_tree = build_dag_from_entries(messages)
            session_tree.workflow_runs = {r.run_id: r for r in single_file_runs}
            session_tree.workflow_links = map_workflow_runs_by_tool_use(
                messages, single_file_runs
            )
    else:
        # Directory mode - Cache-First Approach
        # `output_root` (#151) decouples the output destination from
        # the source `input_path` so we can write under e.g.
        # ~/Documents/Obsidian/<expanded-path>/ while still reading
        # from ~/.claude/projects/<flat>/. (`effective_output_dir`
        # is declared above the if/else; this branch only ensures the
        # destination dir exists and supplies the default output_path.)
        if output_root is not None:
            effective_output_dir.mkdir(parents=True, exist_ok=True)
        if output_path is None:
            output_path = effective_output_dir / f"combined_transcripts{suffix}.{ext}"

        # Never leave a combined output of another version or theme behind
        # for this run's session pages to link back to: rewrite it once.
        # Not for a date window: its combined page would replace the full
        # one with the window's view.
        if (
            not write_combined
            and generate_individual_sessions
            and from_date is None
            and to_date is None
            and combined_output_outdated(effective_output_dir, suffix, ext, theme)
        ):
            if not silent:
                print(
                    f"Combined output in {effective_output_dir.name} was "
                    "rendered by another version or theme; regenerating it"
                )
            write_combined = True

        # A store holds whatever the cache refresh parses, so Phase 1b
        # doesn't rebuild it from the rows the refresh just wrote
        # (entry_store.py). Deliberately not handed to the streaming path
        # below, whose bounded residency depends on dropping each page's
        # entries before the next page loads.
        #
        # A caller may own one instead — `watch` does, so that a tick can
        # resume its parse from the bytes the previous tick already read.
        # Ownership decides lifetime: ours dies with this call, theirs
        # doesn't, which is the whole point of a resident loop having one.
        caller_owned = entry_store is not None
        if entry_store is None:
            entry_store = _make_entry_store()

        # Phase 1: Ensure cache is fresh and populated
        cache_refresh = ensure_fresh_cache_detailed(
            input_path,
            cache_manager,
            silent,
            entry_store=entry_store,
        )
        cache_was_updated = bool(cache_refresh)

        # Phase 1b: finish without loading the project at all, if the
        # cache says we can.
        settled = _try_current_or_session_scoped(
            input_path=input_path,
            output_path=output_path,
            effective_output_dir=effective_output_dir,
            cache_manager=cache_manager,
            cache_refresh=cache_refresh,
            format=format,
            ext=ext,
            suffix=suffix,
            page_size=page_size,
            from_date=from_date,
            to_date=to_date,
            force_regenerate=force_regenerate,
            write_combined=write_combined,
            generate_individual_sessions=generate_individual_sessions,
            image_export_mode=image_export_mode,
            depth=depth,
            compact=compact,
            no_timestamps=no_timestamps,
            no_recaps=no_recaps,
            theme=theme,
            silent=silent,
            report=report,
            entry_store=entry_store,
        )
        if settled is not None:
            return settled

        # Past Phase 1b nothing reuses the store, and what it holds is a
        # whole session's entries — stop referencing it before the paths
        # that load the project (or stream it page by page) start
        # allocating. A caller-owned store outlives us either way; this
        # only drops *our* reference.
        if not caller_owned:
            entry_store = None

        # Phase 1c: convert a paginated project page-by-page instead of
        # loading it whole.
        streamed_path = _try_streaming(
            input_path=input_path,
            effective_output_dir=effective_output_dir,
            cache_manager=cache_manager,
            format=format,
            page_size=page_size,
            from_date=from_date,
            to_date=to_date,
            force_regenerate=force_regenerate,
            write_combined=write_combined,
            generate_individual_sessions=generate_individual_sessions,
            image_export_mode=image_export_mode,
            archive_search_link=archive_search_link,
            depth=depth,
            compact=compact,
            no_timestamps=no_timestamps,
            no_recaps=no_recaps,
            theme=theme,
            silent=silent,
            report=report,
        )
        if streamed_path is not None:
            return streamed_path

        # Phase 2: Load messages (will use fresh cache when available)
        messages, session_tree = load_directory_transcripts(
            input_path,
            cache_manager,
            from_date,
            to_date,
            silent,
            # A full unfiltered load is the moment the cross-session
            # sidecar can be (re)derived for the session-scoped path.
            persist_sidecar=(from_date is None and to_date is None),
            snapshot=True,
        )

        # Get working directories from cache
        working_directories = (
            cache_manager.get_working_directories() if cache_manager else []
        )

        project_title = get_project_display_name(input_path.name, working_directories)
        title = f"Claude Transcripts - {project_title}"

    # Apply date filtering
    loaded = messages
    messages = filter_messages_by_date(messages, from_date, to_date)

    # Deduplicate messages (removes version stutters while preserving concurrent tool results)
    messages = deduplicate_messages(messages)

    # A date window is a view of its own: its session pages are the
    # window's sessions, it goes only where none of its files exists yet
    # (or over them, forced), and it is recorded in the render cache only
    # when written in place, where it replaced pages of the full view.
    windowed = from_date is not None or to_date is not None
    shown_sessions: Optional[set[str]] = None
    session_rows: Optional[Dict[str, SessionCacheData]] = None
    record_window = True
    if windowed:
        assert output_path is not None
        if input_path.is_dir():
            session_rows = _window_session_rows(cache_manager, loaded)
            shown_sessions = window_session_ids(messages, session_rows)
            if window_sessions is not None:
                shown_sessions &= window_sessions
            record_window = (
                Path(effective_output_dir).resolve() == Path(input_path).resolve()
            )
        if not force:
            view_files = [output_path] if write_combined else []
            if generate_individual_sessions and shown_sessions:
                view_files += [
                    effective_output_dir / session_file_name(sid, f"{suffix}.{ext}")
                    for sid in sorted(shown_sessions)
                ]
            existing = _first_existing(view_files)
            if existing is not None:
                raise WindowOutputExists(
                    existing,
                    project_pages=input_path.is_dir()
                    and generate_individual_sessions
                    and record_window
                    and bool(shown_sessions),
                    combined=write_combined,
                )
    elif input_path.is_dir() and cache_manager is None and generate_individual_sessions:
        # The session writer writes a page only for a session with a row,
        # and there is no cache to read the rows from (#406).
        session_rows = _build_session_data_from_messages(loaded)

    # Update title to include date range if specified
    if from_date or to_date:
        date_range_parts: list[str] = []
        if from_date:
            date_range_parts.append(f"from {from_date}")
        if to_date:
            date_range_parts.append(f"to {to_date}")
        date_range_str = " ".join(date_range_parts)
        title += f" ({date_range_str})"

    # Generate combined output file (check if regeneration needed)
    assert output_path is not None
    renderer = get_renderer(
        format,
        image_export_mode,
        depth=depth,
        compact=compact,
        no_timestamps=no_timestamps,
        no_recaps=no_recaps,
        theme=theme,
        from_date=from_date,
        to_date=to_date,
    )

    # One fragment store per conversion, shared by the combined pages and
    # the per-session files, so each entry-derived message is formatted
    # once rather than once per output file that contains it (step 3,
    # work/render-format-once.md). Scoped to this call: it dies with the
    # conversion, so nothing about it needs invalidating. The byte count
    # feeds the store's memory valve (same source-size measure as
    # build_render_pool's cap: top-level JSONL, agent files excluded, less
    # the images a parse doesn't hold).
    if input_path.is_dir():
        source_bytes = _resident_project_bytes(input_path, cache_manager)
    else:
        source_bytes = input_path.stat().st_size
    fragment_store = _make_fragment_store(format, transcript_bytes=source_bytes)
    if fragment_store is not None:
        # Store keys are per-entry ordinals in this master list — stable
        # across the differently-filtered subsets each render tree gets,
        # unlike the id(entry) the stamping code has to work with (the
        # store translates at its boundary, see stable_key()).
        fragment_store.set_entry_ordinals(messages)
        from .html.renderer import HtmlRenderer as _HtmlRenderer

        if isinstance(renderer, _HtmlRenderer):
            renderer.fragment_store = fragment_store

    # Decide whether to use pagination (HTML only, directory mode, no date filter)
    use_pagination = False
    cached_data = cache_manager.get_cached_project_data() if cache_manager else None
    total_message_count = (
        cached_data.total_message_count if cached_data else len(messages)
    )
    existing_page_count = cache_manager.get_page_count(suffix) if cache_manager else 0

    if (
        format == "html"
        and cache_manager is not None
        and input_path.is_dir()
        and from_date is None
        and to_date is None
    ):
        use_pagination = _is_paginated(
            total_message_count=total_message_count,
            page_size=page_size,
            existing_page_count=existing_page_count,
        )

    # `write_combined=False` (#151 follow-up: --combined no) skips
    # combined-transcript generation entirely. Per-session files (if
    # requested) are still produced by `_generate_individual_session_files`
    # below. The function still returns `output_path` for the caller's
    # index linking, but the file at that path is not (re-)written.
    # Tracks whether the combined output was actually (re)written this call,
    # reported via the `report` out-parameter for the CLI's message.
    # One render pool per conversion, shared by the combined pages and
    # the per-session files: starting a second pool would pay `spawn` +
    # import all over again. Creation is cheap — no worker starts until
    # the first unit is submitted.
    render_pool = build_render_pool(
        format=format,
        input_path=input_path,
        effective_output_dir=effective_output_dir,
        cache_manager=cache_manager,
        message_count=len(messages),
        from_date=from_date,
        to_date=to_date,
        depth=depth,
        compact=compact,
        no_timestamps=no_timestamps,
        no_recaps=no_recaps,
        theme=theme,
        image_export_mode=image_export_mode,
        archive_search_link=archive_search_link,
        render_jobs=render_jobs,
        session_tree=session_tree,
    )
    try:
        did_regenerate = False
        if not write_combined:
            pass
        elif use_pagination:
            # Use paginated HTML generation
            assert cache_manager is not None  # Ensured by use_pagination condition
            # Use cached session data if available, otherwise build from messages
            if cached_data is not None:
                current_session_ids = collect_trunk_session_ids(
                    messages, get_warmup_session_ids(messages)
                )
                session_data = {
                    session_id: session_cache
                    for session_id, session_cache in cached_data.sessions.items()
                    if session_id in current_session_ids
                }
            else:
                session_data = _build_session_data_from_messages(messages)
            output_path, did_regenerate = _generate_paginated_html(
                messages,
                effective_output_dir,
                title,
                page_size,
                cache_manager,
                session_data,
                working_directories,
                silent=silent,
                session_tree=session_tree,
                depth=depth,
                compact=compact,
                no_recaps=no_recaps,
                theme=theme,
                archive_search_link=archive_search_link,
                render_pool=render_pool,
                fragment_store=fragment_store,
                image_export_mode=image_export_mode,
            )
        else:
            # Use single-file generation for small projects or filtered views
            # Use incremental regeneration via html_cache when available
            if cache_manager is not None and input_path.is_dir():
                is_stale, _reason = cache_manager.is_transcript_stale(
                    output_path.name,
                    None,
                    output_dir=output_path.parent,
                    theme=theme,
                )
                should_regenerate = (
                    # force_regenerate first so the is_outdated() sniff is
                    # short-circuited for an explicit --output (issue #221, and
                    # avoids touching a /dev/stdout destination for #223).
                    force_regenerate
                    or is_stale
                    or renderer.is_outdated(output_path)
                    or from_date is not None
                    or to_date is not None
                    or not output_path.exists()
                )
            else:
                # Fallback: old logic for single file mode or no cache.
                #
                # is_outdated() only compares the embedded tool version, not the
                # source's freshness, so a source that grows between runs (e.g. an
                # in-progress session re-exported with the same tool version) would
                # be wrongly skipped as "current" and serve stale HTML (issues #221,
                # #254). Mirror the cached directory path's source-tracking intent
                # with an mtime check: regenerate when a source is newer than the
                # existing output.
                #
                # This branch is taken for a single file (which never has a cache)
                # and for a directory run WITHOUT a cache (e.g. --no-cache); the
                # cached directory path handles freshness via `is_transcript_stale`
                # above and doesn't reach here. There's no DB tracking per-source
                # mtimes, so the *output* file's own mtime is the natural,
                # persistence-free basis:
                #   - single file  → the source file's own mtime;
                #   - directory     → the NEWEST source .jsonl in the directory
                #                     (the directory analogue; non-recursive, like
                #                     how directory mode discovers sessions).
                # This is sufficient because the output is always written after its
                # sources are read, so `output.mtime >= source.mtime` holds
                # post-write; a later append bumps the source past it. It shares the
                # cache's filesystem-mtime granularity limit (a sub-tick append
                # racing the prior write resolves on the next run) and, for a
                # directory, the same non-recursive scope — a subagent transcript
                # under `<stem>/subagents/` growing without its top-level parent
                # .jsonl being touched isn't caught (rare: the parent session
                # records the spawning tool_use and usually grows too).
                source_is_newer = False
                if output_path.exists():
                    output_mtime = output_path.stat().st_mtime
                    if input_path.is_file():
                        source_is_newer = input_path.stat().st_mtime > output_mtime
                    elif input_path.is_dir():
                        source_mtimes = [
                            f.stat().st_mtime for f in input_path.glob("*.jsonl")
                        ]
                        source_is_newer = bool(source_mtimes) and (
                            max(source_mtimes) > output_mtime
                        )
                should_regenerate = (
                    force_regenerate
                    or renderer.is_outdated(output_path)
                    or source_is_newer
                    or from_date is not None
                    or to_date is not None
                    or not output_path.exists()
                    or (input_path.is_dir() and cache_was_updated)
                )

            did_regenerate = should_regenerate
            if should_regenerate:
                # For referenced images, pass the output directory
                output_dir = output_path.parent
                generate_kwargs: dict[str, Any] = {}
                # Markdown/JSON renderers share the `generate` signature only up
                # to the common arguments; the archive-search link is HTML-only.
                if format == "html" and archive_search_link:
                    generate_kwargs["archive_search_link"] = archive_search_link
                content = renderer.generate(
                    messages,
                    title,
                    output_dir=output_dir,
                    session_tree=session_tree,
                    **generate_kwargs,
                )
                assert content is not None
                # See issue #139: errors="replace" for lone-surrogate safety.
                atomic_write_text(output_path, content)

                # Update html_cache for the combined transcript. Written for the
                # marker-tracked formats (HTML + Markdown); JSON tracks its own
                # freshness via its `version` field, so a marker-keyed row would
                # always read stale (see `_tracks_version_marker`).
                # Skip when the caller explicitly disabled cache writes — the
                # CLI does this for `-o custom.html` exports so a user's
                # one-off destination doesn't occupy a cache slot keyed by
                # their arbitrary path.
                if (
                    cache_manager is not None
                    and update_cache
                    and record_window
                    and _tracks_version_marker(format)
                ):
                    if from_date is not None or to_date is not None:
                        cache_manager.mark_rendered_from_window(output_path.name)
                    else:
                        cache_manager.update_html_cache(
                            output_path.name, None, total_message_count
                        )
            elif not silent:
                print(
                    f"{format.upper()} file {output_path.name} is current, skipping regeneration"
                )

        # Generate individual session files if requested and in directory mode.
        # Its return count feeds the `report` below: per-session output is an
        # independent axis from the combined write, so a run that rewrites session
        # files while the combined stays current (or `--combined no`, which never
        # writes a combined) still counts as work done — otherwise the CLI would
        # fall silent on it. Kept separate from `did_regenerate` so the CLI can
        # confirm session work without falsely claiming to have "combined".
        sessions_regenerated = 0
        if generate_individual_sessions and input_path.is_dir():
            sessions_regenerated = _generate_individual_session_files(
                format,
                messages,
                effective_output_dir,
                from_date,
                to_date,
                cache_manager,
                cache_was_updated,
                image_export_mode,
                silent=silent,
                session_tree=session_tree,
                depth=depth,
                compact=compact,
                write_combined=write_combined,
                no_timestamps=no_timestamps,
                no_recaps=no_recaps,
                theme=theme,
                render_pool=render_pool,
                fragment_store=fragment_store,
                restrict_to_sessions=shown_sessions,
                session_rows=session_rows,
                record_rendered=record_window,
            )

    finally:
        if render_pool is not None:
            render_pool.close()

    if report is not None:
        report.combined_regenerated = did_regenerate
        report.sessions_regenerated = sessions_regenerated

    return output_path


def _incremental_refresh_enabled() -> bool:
    """Whether the incremental cache refresh may be used.

    ``CLAUDE_CODE_LOG_INCREMENTAL_CACHE=0`` (or ``off``/``no``/``false``)
    forces the full-load refresh — the bisecting knob, mirroring the
    branch's other kill-switches.
    """
    raw = os.getenv("CLAUDE_CODE_LOG_INCREMENTAL_CACHE")
    if raw is None:
        return True
    return raw.strip().lower() not in ("0", "off", "no", "false")


def _incremental_cache_refresh(
    project_dir: Path,
    cache_manager: CacheManager,
    session_jsonl_files: list[Path],
    modified_files: list[Path],
    silent: bool,
    entry_store: "Optional[ParsedEntryStore]" = None,
) -> bool:
    """Refresh the cache from the modified files alone, never loading whole.

    Streaming stage 4 (work/render-format-once.md): the full-load
    refresh exists to recompute per-session rows, project aggregates,
    and the sidecar — all three are recomputable from a bounded
    *closure* of the modified files. Modified files are re-parsed
    per-file (their message rows rewritten as always); every
    cross-session fact a new entry can touch — dedup partners of its
    uuids, owners of its attachment points, entries that reference its
    uuids, the complete old target list of any junction it attaches to,
    cross-file metadata for its
    sessions — pulls those sessions' files into the closure, which is
    then loaded through the proven partial-load machinery with two
    refresh-mode deviations (re-election of modified uuids, native
    junctions at touched attachment points). Facts are persisted only
    for closure sessions (all complete by strict resolution); aggregates
    move by delta over the hidden-inclusive session rows plus the
    per-file residual counts (summary/ai-title/attachment); bookends
    extend monotonically (append-only).

    Returns True when the cache was refreshed; False *declines* to the
    unchanged full-load refresh. Decline ladder: missing sidecar or
    project data, deleted source files (archival is the full path's
    business), a shrunk/rewritten file (the old ordered rows must be an
    exact prefix of the new rows), a pre-migration-009 cache (a closure
    session with prior entries but no session row), attachment entries involved in
    cross-session dedup, a requestId with independent surviving copies
    on both sides of the closure boundary (D1 attribution would need
    global order), any structural gap in file resolution, or a closure
    exceeding a third of the project's files (past which the full load
    is competitive anyway). Message rows written before a decline are
    exactly what the full path would write for those files, so a
    declined attempt never leaves inconsistent state: the caller runs
    both inside one ``atomic_refresh`` scope, where the attempt's rows
    wait in the spool for the full load to pick up, and nothing commits
    until the refresh that finishes does, whole.
    """
    from .cache import CachedFileState
    from .entry_store import PendingStamp

    if not modified_files:
        return False
    sidecar = cache_manager.load_session_sidecar()
    if sidecar is None:
        return False
    cached_project = cache_manager.get_cached_project_data()
    if cached_project is None or cached_project.total_message_count <= 0:
        return False
    # A project without conversation has its newest entry as its last
    # activity (compute_project_aggregates), and whether the cached
    # latest_timestamp is that fallback or real activity decides how new
    # entries move it. Only such a project leaves it in doubt, and it is
    # small: the full path settles it.
    if not cache_manager.has_activity_entries():
        return False

    # Deleted source files mean archival semantics — full path's job.
    on_disk_names = {f.name for f in session_jsonl_files}
    cached_trunk_names = {
        n for n in cache_manager.get_cached_file_names() if not n.startswith("agent-")
    }
    if cached_trunk_names - on_disk_names:
        return False

    # Early size gate on the modified set itself; the closure can only
    # be larger, and past a third of the project the full load competes.
    # The floor keeps small projects eligible — their full load is cheap
    # either way, and coupling scenarios routinely span 2-4 files.
    closure_limit = max(4, len(session_jsonl_files) // 3)
    if len(modified_files) > closure_limit:
        return False

    modified_names = [f.name for f in modified_files]

    with cache_manager.batch():
        # Old identity state must be captured before the parse replaces
        # each file's rows; the old session rows likewise (pre-009 check).
        old_states = cache_manager.get_file_states(modified_names)
        old_rows = cache_manager.get_all_session_rows()

        def image_bytes_after(path: Path) -> int:
            # What the parse just recorded for the file (the scope's
            # overlay reads the spool): the store charges for the rest.
            return cache_manager.image_bytes_by_file().get(path.name, 0)

        for f in modified_files:
            # Stamp BEFORE the parse: a file that grows while we read it
            # must make the store decline (its stamp would then be older
            # than the file), never serve a list its stamp misdescribes.
            pending = PendingStamp.take(f)
            parsed = load_transcript(
                f, cache_manager, None, None, silent, entry_store=entry_store
            )
            if entry_store is not None:
                entry_store.put(
                    f,
                    pending.finish(f, parsed) if pending else None,
                    parsed,
                    image_chars=image_bytes_after(f),
                )
        new_states = cache_manager.get_file_states(modified_names)

        closure: set[str] = set()
        exempt_uuids: set[str] = set()
        parent_uuids: set[str] = set()
        summary_leafs: set[str] = set()
        for name in modified_names:
            new = new_states.get(name)
            if new is None:
                return False
            old = old_states.get(name, CachedFileState())
            old_count = len(old.row_fingerprints)
            if old.row_fingerprints != new.row_fingerprints[:old_count]:
                return False  # not an exact append: existing history changed
            closure |= new.sessions | old.sessions
            exempt_uuids |= new.uuids | old.uuids
            parent_uuids |= new.parent_uuids | old.parent_uuids
            summary_leafs |= new.summary_leaf_uuids | old.summary_leaf_uuids
            # A modified file's ai-title / summary entries title OTHER
            # sessions (a summary routinely lives in a different
            # session's file); those rows must be recomputed even though
            # none of their own entries changed. Summary leafUuids
            # resolve to owner sessions below; every owner joins, since
            # which copy of a duplicated leaf wins the attribution is
            # settled by the loaded set.
            closure |= new.ai_title_sessions | old.ai_title_sessions
        for _leaf, owner_set in cache_manager.get_uuid_owners(
            sorted(summary_leafs)
        ).items():
            closure |= {s for s, _t in owner_set}

        # Dedup partners: every session holding a copy of a modified
        # uuid joins the closure so re-election runs on the full
        # candidate set. Attachments in dedup are declined outright —
        # their post-DAG residual count would stop being per-file linear.
        owners = cache_manager.get_uuid_owners(sorted(exempt_uuids))
        for _uuid, owner_set in owners.items():
            sess = {s for s, _t in owner_set}
            if len(sess) > 1:
                if any(t == "attachment" for _s, t in owner_set):
                    return False
                closure |= sess

        # Inverse attachment edges: an untouched orphan may already name a
        # UUID that was just appended in a modified file. Loading only the
        # UUID's owner misses the newly resolved child session and therefore
        # its parent/junction sidecar updates.
        inverse_attachments = cache_manager.get_parent_uuid_dependents(
            sorted(exempt_uuids)
        )
        inverse_attachment_uuids: set[str] = set()
        for uuid, dependent_sessions in inverse_attachments.items():
            if dependent_sessions:
                closure |= dependent_sessions
                inverse_attachment_uuids.add(uuid)

        # Attachment-point owners: a modified entry whose parentUuid
        # lives elsewhere attaches there — the owning session (the dedup
        # winner's, when duplicated) must be loaded for the DAG to build
        # the junction natively.
        external_parents = sorted(parent_uuids - exempt_uuids)
        touched_attachments: set[str] = set()
        for uuid, owner_set in cache_manager.get_uuid_owners(external_parents).items():
            sess = {s for s, _t in owner_set}
            if not sess:
                continue  # globally dangling parent — orphan, as in full
            if len(sess) > 1:
                winner = sidecar.dedup_winners.get(uuid)
                if winner is None:
                    return False
                if "@" in winner:
                    winner = winner.split("@", 1)[0]
                closure.add(winner)
            else:
                closure |= sess
            touched_attachments.add(uuid)

        # Old junctions that may gain a child (a modified entry attaches
        # at their uuid) or whose node may move (the uuid is re-elected):
        # pull the complete old target list so the native junction is
        # rebuilt from every child, in the full run's chronological
        # target order, and mark it native so the sidecar patch doesn't
        # overwrite the new target away. New junctions (no old row) need
        # no prediction — the tree builds them from the loaded entries.
        # Sidecar junction owners/targets can be branch-qualified line
        # ids ("{trunk}@{uuid12}") — the closure holds trunk sessionIds
        # (what the file map and messages table key on), so normalize.
        # Integrated subagents similarly use "{trunk}#agent-{id}" DAG-line
        # ids even though their cached source rows retain the trunk id.
        def _trunk(sid: str) -> str:
            return sid.split("@", 1)[0].split("#agent-", 1)[0]

        native_junction_uuids: set[str] = set()
        for u in (
            touched_attachments
            | inverse_attachment_uuids
            | (exempt_uuids & sidecar.junctions.keys())
        ):
            j = sidecar.junctions.get(u)
            if j is not None:
                closure.add(_trunk(j[0]))
                closure |= {_trunk(t) for t in j[1]}
                native_junction_uuids.add(u)

        # Only the closure's sessions are resolved, so only theirs are read.
        file_map = cache_manager.get_session_file_map(sorted(closure))

        # Pre-009 caches lack hidden rows: a closure session with prior
        # entries but no row has an unknown old contribution — decline
        # (the full refresh backfills). Genuinely new sessions are fine.
        # It had prior entries if a modified file's old rows held it, or
        # if another trunk file holds it now: the parse rewrote only the
        # modified files and their sub-agent files, and a trunk's rows
        # carry its sub-agents' spliced entries, so a session an agent
        # file names is named by its trunk file too.
        old_sessions: set[str] = set()
        for state in old_states.values():
            old_sessions |= state.sessions
        modified_set = set(modified_names)
        for sid in closure:
            if sid in old_rows:
                continue
            other_trunks = {
                name
                for name in file_map.get(sid, set())
                if not name.startswith("agent-") and name not in modified_set
            }
            if sid in old_sessions or other_trunks:
                return False

        # Resolve the closure to files (strict: an archived dedup
        # partner or any gap declines), plus files holding cross-file
        # metadata (summaries by leafUuid, ai-titles by session) for
        # closure sessions, so the partial metadata view matches the
        # full one.
        needed = _resolve_session_source_files(
            project_dir, file_map, sorted(closure), strict=True
        )
        if needed is None:
            return False
        meta_rows = cache_manager.get_metadata_target_files()
        leaf_uuids = sorted({t for typ, t, _f in meta_rows if typ == "summary" and t})
        leaf_owners = cache_manager.get_uuid_owners(leaf_uuids)
        for typ, target, fname in meta_rows:
            if fname.startswith("agent-"):
                continue
            if typ == "summary":
                owner_sess = {s for s, _t in leaf_owners.get(target or "", set())}
                if owner_sess & closure:
                    needed.add(fname)
            elif target in closure:
                needed.add(fname)

        if len(needed) > closure_limit:
            return False

        # Token-attribution guard: a requestId with independent
        # surviving copies inside AND outside the closure would need the
        # global traversal order to attribute (D1). Same-uuid spans are
        # dedup-resolved (only the winner survives) and safe.
        def _survives(uuid: str, sess: str) -> bool:
            if uuid in exempt_uuids:
                # A modified uuid's copies all sit inside the closure and
                # at least one survives re-election there — so it counts
                # as an inside survivor, never an outside one.
                return sess in closure
            winner = sidecar.dedup_winners.get(uuid)
            if winner is not None and "@" in winner:
                winner = winner.split("@", 1)[0]
            return winner is None or winner == sess

        closure_rids = cache_manager.get_session_request_ids(sorted(closure))
        for _rid, pairs in cache_manager.get_request_id_entries(
            sorted(closure_rids)
        ).items():
            inside = any(s in closure for u, s in pairs if _survives(u, s))
            outside = any(s not in closure for u, s in pairs if _survives(u, s))
            if inside and outside:
                return False

        trunk_files = [
            f
            for f in project_dir.glob("*.jsonl")
            if not f.name.startswith("agent-") and f.name in needed
        ]
        if {f.name for f in trunk_files} != needed:
            return False

        if not silent:
            print(
                f"Incrementally refreshing cache for {project_dir.name}: "
                f"{len(modified_files)} changed file(s), "
                f"{len(needed)} of {len(session_jsonl_files)} file(s) loaded"
            )

        partial_entries, partial_tree = _load_sessions_partial(
            project_dir,
            cache_manager,
            sidecar,
            trunk_files,
            silent,
            reelect_uuids=exempt_uuids,
            native_junction_uuids=native_junction_uuids,
            entry_store=entry_store,
        )

        # Compute every write, validate, then write — no fact lands
        # before all decline checks have passed.
        warmup = get_warmup_session_ids(partial_entries)
        session_data = compute_session_data(
            partial_entries, include_cwd=True, warmup_session_ids=None
        )
        _attach_session_residuals(session_data, partial_entries)
        for sid, data in session_data.items():
            data.hidden = sid in warmup or not data.first_user_message
        p_rows = {sid: d for sid, d in session_data.items() if sid in closure}

        # Junction rows to write: every junction the tree holds whose
        # owner is a closure session. Sidecar-patched ones rewrite their
        # old rows byte-identically (harmless); native ones (new
        # attachments, re-elected nodes) carry the new truth. Junctions
        # owned by partially-loaded co-resident sessions are excluded
        # with the rest of their facts.
        junction_replacements: Dict[str, tuple[str, List[str]]] = {}
        for u, jp in partial_tree.junction_points.items():
            if _trunk(jp.session_id) in closure:
                junction_replacements[u] = (jp.session_id, list(jp.target_sessions))
        for u in native_junction_uuids:
            if u not in junction_replacements:
                return False  # predicted junction absent — bail before writes

        parent_updates: Dict[str, Optional[tuple[Optional[str], Optional[str]]]] = {}
        for sid, line in partial_tree.sessions.items():
            # Parent rows are keyed by DAG-line id, so synthetic agent and
            # branch lines have no corresponding SessionCacheData row. Their
            # owning trunk is nevertheless complete whenever it is in the
            # closure and its sidecar facts must be refreshed with it.
            if _trunk(sid) not in closure:
                continue
            parent_updates[sid] = (
                (line.parent_session_id, line.attachment_uuid)
                if line.parent_session_id is not None
                else None
            )

        winner_upserts: Dict[str, str] = {}
        for u in exempt_uuids:
            sess = {s for s, _t in owners.get(u, set())}
            # owners predates nothing for exempt uuids: modified files'
            # rows were already rewritten when it was queried.
            if len(sess) > 1 and u in partial_tree.nodes:
                winner_sid = partial_tree.nodes[u].entry.sessionId
                if winner_sid is not None:
                    winner_upserts[u] = winner_sid

        d_count = d_in = d_out = d_cc = d_cr = 0
        for sid, new_row in p_rows.items():
            old_row = old_rows.get(sid)
            if old_row is not None and old_row.residual_count is None:
                # Pre-migration-010 row: its residual contribution is
                # unknown (NULL is not a zero), so the delta has no
                # basis. The full refresh backfills every row.
                return False
            d_count += (new_row.message_count + (new_row.residual_count or 0)) - (
                (old_row.message_count + (old_row.residual_count or 0))
                if old_row
                else 0
            )
            d_in += new_row.total_input_tokens - (
                old_row.total_input_tokens if old_row else 0
            )
            d_out += new_row.total_output_tokens - (
                old_row.total_output_tokens if old_row else 0
            )
            d_cc += new_row.total_cache_creation_tokens - (
                old_row.total_cache_creation_tokens if old_row else 0
            )
            d_cr += new_row.total_cache_read_tokens - (
                old_row.total_cache_read_tokens if old_row else 0
            )
        # Summaries are the only entries with no session attribution.
        # They bypass DAG traversal (appended wholesale), so their cached
        # rows are an exact count — unlike attachments, which a session
        # row now accounts for precisely because traversal can drop them.
        d_residual = 0
        for name in modified_names:
            old_state = old_states.get(name, CachedFileState())
            d_residual += new_states[name].type_counts.get(
                "summary", 0
            ) - old_state.type_counts.get("summary", 0)

        # Bookends extend from the loaded entries' own timestamp strings
        # (the DB normalizes timestamps, so row-derived strings can
        # differ byte-wise from what compute_project_aggregates yields).
        # Every new timestamp is in a modified file, and modified files
        # are all in the closure, so partial_entries covers the
        # extension candidates — attachments included. The latest is last
        # activity (compute_project_aggregates), and a project here has
        # some (the decline above), so only an activity entry extends it.
        earliest = cached_project.earliest_timestamp
        latest = cached_project.latest_timestamp
        for e in partial_entries:
            ts = getattr(e, "timestamp", "")
            if ts:
                if not earliest or ts < earliest:
                    earliest = ts
                if is_activity_entry(e) and ts > latest:
                    latest = ts

        cache_manager.update_session_cache(p_rows)
        try:
            cache_manager.merge_session_sidecar(
                parent_updates, junction_replacements, winner_upserts
            )
        except Exception as e:
            cache_manager.abandon_session_sidecar(e)
            logging.getLogger(__name__).warning(
                "Failed to merge session sidecar, dropped it: %s", e
            )
        cache_manager.update_project_aggregates(
            total_message_count=cached_project.total_message_count
            + d_count
            + d_residual,
            total_input_tokens=cached_project.total_input_tokens + d_in,
            total_output_tokens=cached_project.total_output_tokens + d_out,
            total_cache_creation_tokens=cached_project.total_cache_creation_tokens
            + d_cc,
            total_cache_read_tokens=cached_project.total_cache_read_tokens + d_cr,
            earliest_timestamp=earliest,
            latest_timestamp=latest,
        )
    return True


class CacheRefresh(Enum):
    """How `ensure_fresh_cache` brought the cache up to date.

    The distinction that matters to callers is INCREMENTAL vs FULL, not
    "did anything change". The incremental path only runs after proving
    that every modified file's cached rows are an exact *prefix* of its
    current rows — i.e. the change was a pure append and no existing
    entry was rewritten (`_incremental_cache_refresh`). That proof is
    what lets the session-scoped render path trust a per-session
    staleness check based on message counts: with append-only sources a
    changed session always changes its count, so nothing can change
    underneath a count that stayed the same.

    A FULL refresh carries no such proof — it is the fallback for
    rewritten history, deleted files, and everything else hairy — so
    callers that need the guarantee must treat it like a cold cache.
    """

    NONE = "none"
    INCREMENTAL = "incremental"
    FULL = "full"

    def __bool__(self) -> bool:
        return self is not CacheRefresh.NONE


def ensure_fresh_cache(
    project_dir: Path,
    cache_manager: Optional[CacheManager],
    silent: bool = False,
) -> bool:
    """Ensure cache is fresh and populated. Returns True if cache was updated.

    Thin bool wrapper over `ensure_fresh_cache_detailed` for callers that
    only need "did anything change".
    """
    return bool(ensure_fresh_cache_detailed(project_dir, cache_manager, silent=silent))


def ensure_fresh_cache_detailed(
    project_dir: Path,
    cache_manager: Optional[CacheManager],
    silent: bool = False,
    entry_store: "Optional[ParsedEntryStore]" = None,
) -> CacheRefresh:
    """Ensure cache is fresh and populated, reporting *how*.

    This does the heavy lifting of loading and parsing files.

    Takes no date range: the cache describes the source files, whatever
    window the run renders. A ``--from-date``/``--to-date`` run refreshes
    exactly as an unfiltered one would and applies its window afterwards,
    so the session rows, the aggregates and the sidecar it leaves are the
    ones the next unfiltered run can trust.

    ``entry_store`` is the caller's per-conversion store
    (``entry_store.py``); the incremental refresh fills it with the files
    it parses, so the conversion's later loads can reuse them instead of
    rebuilding them from the rows just written.
    """
    if cache_manager is None:
        return CacheRefresh.NONE

    # Check if cache needs updating
    # Exclude agent files from direct check - they are loaded via session references
    # Note: If only an agent file changes (session unchanged), cache won't detect it.
    # This is acceptable since agent files typically change alongside their sessions.
    session_jsonl_files = trunk_jsonl_files(project_dir)
    if not session_jsonl_files:
        return CacheRefresh.NONE

    # Reuse one connection for the invalidation reads AND the whole populate
    # pass (per-file load + save + the session/aggregate writes) instead of
    # opening one per call. batch() closes the shared connection on scope exit
    # (incl. on exception), so the cache files are unlocked before any caller
    # tears down a temp dir.
    with cache_manager.batch():
        # Get cached project data
        cached_project_data = cache_manager.get_cached_project_data()

        # Check various invalidation conditions
        modified_files = cache_manager.get_modified_files(session_jsonl_files)
        needs_update = (
            cached_project_data is None
            or bool(modified_files)  # Session files changed
            or (
                cached_project_data.total_message_count == 0 and session_jsonl_files
            )  # Stale cache
        )

        if not needs_update:
            return CacheRefresh.NONE  # Cache is already fresh

        # Over rows the cache already holds, the refresh is one scope
        # (`atomic_refresh`), whichever path it takes: the per-file
        # entry writes go to a spool, the session rows, sidecar and
        # aggregates derived from them are deferred, and the scope's
        # end merges all of it, in one transaction or, when the rows
        # are spread over many files, one per file under a mark that
        # the next run heals. A refresh that stops anywhere never
        # leaves a file recorded as current over derived rows that
        # predate it.
        #
        # A cold build (no cached file for the project) needs no
        # spool: there are no derived rows to fall out of step with,
        # and the project's total stays 0 until the aggregates, its
        # last write, so a build that stops reads as unfinished and the
        # next run completes it. Its files commit one by one as they
        # are parsed, which keeps the lock hold of a large project's
        # first build to its largest file, and its disk to the cache.
        #
        # Either scope reads the project's file records as it opens,
        # after the gate above and before any read the derived rows
        # come from, and writes them only if no other refresh has moved
        # a file since (`CacheManager._moved_files`).
        scope = (
            cache_manager.atomic_refresh()
            if cache_manager.has_cached_files()
            else cache_manager.cold_build()
        )
        with _forget_on_failure(entry_store, modified_files), scope:
            # Streaming stage 4: when the update is driven purely by
            # changed files over a populated cache, refresh from those
            # files' bounded closure instead of loading the whole
            # project. Declines (False) fall through to the full load
            # below, in the same scope: the files the attempt parsed
            # are in the spool, where the full load finds them current
            # and loads them from, so a decline costs no second parse.
            if (
                modified_files
                and cached_project_data is not None
                and cached_project_data.total_message_count > 0
                and _incremental_refresh_enabled()
            ):
                if _incremental_cache_refresh(
                    project_dir,
                    cache_manager,
                    session_jsonl_files,
                    modified_files,
                    silent,
                    entry_store=entry_store,
                ):
                    return CacheRefresh.INCREMENTAL

            # Load and process messages to populate cache
            if not silent:
                print(f"Updating cache for {project_dir.name}...")
            messages, _tree = load_directory_transcripts(
                project_dir,
                cache_manager,
                silent=silent,
                # The refresh is a full load of the current tree, so
                # persist the cross-session sidecar here too (same
                # transaction as the per-file writes). This is what lets
                # the streaming path run right after a cache update
                # without a second full load.
                persist_sidecar=True,
                sidecar_required=True,
            )
            _update_cache_with_session_data(cache_manager, messages)
    return CacheRefresh.FULL


@contextlib.contextmanager
def _forget_on_failure(
    entry_store: "Optional[ParsedEntryStore]", files: list[Path]
) -> Iterator[None]:
    """Drop ``files`` from a caller's store if the refresh scope fails.

    The incremental refresh puts each modified file's parse (entries and
    resumable prefix) in the store before the scope's merge commits the
    rows it parsed. When the merge fails, the cache is as it was, but a
    store a watch keeps across ticks would still hold the parse; the
    retry, the pass's own or the next tick's, would take it, return
    before writing rows, and leave the file current with its new lines
    missing.
    """
    try:
        yield
    except BaseException:
        if entry_store is not None:
            for path in files:
                entry_store.forget(path)
        raise


def _update_cache_with_session_data(
    cache_manager: CacheManager,
    messages: list[TranscriptEntry],
) -> None:
    """Update cache with session and project aggregate data.

    Thin writer wrapper over the two shared computation helpers
    (``compute_session_data`` + ``compute_project_aggregates``).
    Historically the warmup + empty-session sets were filtered before
    persisting; since migration 009 they are persisted too, flagged
    ``hidden`` — the incremental cache refresh computes aggregate
    deltas over per-session rows, so every session's contribution must
    be on record. Read sites filter ``hidden = 0``, so the visible set
    is unchanged.

    One unfiltered pass replaces the filtered one. For visible
    sessions the result is identical except in one theoretical corner:
    a warmup session's assistant ``requestId`` reappearing in a
    visible session would shift D1 token attribution between the two
    computations. Never observed across the 78-project survey corpus
    (work/render-format-once.md, stage-4 design); warmup requests are
    their own API calls.
    """
    warmup = get_warmup_session_ids(messages)
    sessions_cache_data = compute_session_data(
        messages, include_cwd=True, warmup_session_ids=None
    )
    _attach_session_residuals(sessions_cache_data, messages)
    for sid, data in sessions_cache_data.items():
        data.hidden = sid in warmup or not data.first_user_message
    cache_manager.update_session_cache(sessions_cache_data)

    aggregates = compute_project_aggregates(messages)
    cache_manager.update_project_aggregates(**aggregates)


def _attach_session_residuals(
    sessions: Dict[str, SessionCacheData], messages: List[TranscriptEntry]
) -> None:
    """Set ``residual_count`` on every row, adding residual-only rows.

    A session can own attachments or an ai-title without owning a single
    entry ``compute_session_data`` counts; it gets a row here so the
    total identity has somewhere to put those entries. Such a row has no
    first user message, so it is hidden and invisible to every
    render-facing read site — the same treatment as an agent-only
    session.
    """
    for sid, count in compute_session_residuals(messages).items():
        data = sessions.get(sid)
        if data is None:
            data = SessionCacheData(
                session_id=sid,
                first_timestamp="",
                last_timestamp="",
                message_count=0,
                first_user_message="",
            )
            sessions[sid] = data
        data.residual_count = count
    for data in sessions.values():
        if data.residual_count is None:
            data.residual_count = 0


def _collect_project_sessions(messages: list[TranscriptEntry]) -> list[dict[str, Any]]:
    """Project per-session metadata into the dict shape used by the
    projects-index nav template.

    Pure adapter over ``compute_session_data`` (the shared computation
    used by the cache writer and the pagination fallback). The nav
    template exposes a single ``summary`` display field per session
    rather than the ``SessionCacheData`` model's separate ``summary``
    / ``ai_title`` pair, so the projection collapses them here with
    ai_title taking precedence — preserving the original loop's
    ``session_summaries.update(prepare_session_ai_titles(messages))``
    semantics. Empty sessions (no ``first_user_message``) are filtered
    out because they're never user-navigable; the ``[No user message
    found in session.]`` placeholder is the surviving fallback for the
    rare case where ``first_user_message`` is present but empty
    (defensive — current code paths can't actually hit this).
    """
    warmup = get_warmup_session_ids(messages)
    sessions = compute_session_data(
        messages, include_cwd=False, warmup_session_ids=warmup
    )

    # Collapse summary + ai_title for nav display. Using
    # ``dict.update`` last-write-wins per sessionId matches
    # ``prepare_session_ai_titles``'s own last-entry-wins shape.
    nav_summaries = prepare_session_summaries(messages)
    nav_summaries.update(prepare_session_ai_titles(messages))

    session_list: list[dict[str, Any]] = []
    for sid, data in sessions.items():
        # Skip empty (agent-only) sessions — they have no
        # navigable content.
        if not data.first_user_message:
            continue
        session_list.append(
            {
                "id": sid,
                "summary": nav_summaries.get(sid),
                "timestamp_range": format_timestamp_range(
                    data.first_timestamp,
                    data.last_timestamp,
                ),
                "message_count": data.message_count,
                "first_user_message": data.first_user_message
                if data.first_user_message
                else "[No user message found in session.]",
                **session_token_fields(data),
            }
        )

    return sorted(
        session_list, key=lambda s: s.get("timestamp_range", ""), reverse=False
    )


class WindowOutputExists(Exception):
    """A date-filtered run found one of its files already at its destination.

    A window view goes into a destination that holds none of the files it
    writes, or over them when forced: written over a full view, it would
    leave that view's other pages beside its own, linked from nowhere, and
    mixed with it. Raised before anything is written; ``path`` is the
    first such file.
    """

    def __init__(
        self, path: Path, *, project_pages: bool = False, combined: bool = True
    ) -> None:
        self.path = path
        # For one project, an --output *file* names the combined page only:
        # its session pages go into the project. Without a combined page,
        # nothing is left for such an --output to move.
        if not project_pages:
            way_out = ", or choose another --output"
        elif combined:
            way_out = (
                ", or choose an --output directory, or write the combined page "
                "alone elsewhere, with --combined only and an --output file"
            )
        else:
            way_out = (
                ", or choose an --output directory: a project's session pages "
                "are written into it otherwise"
            )
        super().__init__(
            f"{path} already exists. A date-filtered run writes only into a "
            "destination that holds none of the files it writes: pass --force "
            f"to overwrite them (nothing is removed){way_out}."
        )


def _first_existing(paths: "Iterator[Path] | list[Path]") -> Optional[Path]:
    """The first of ``paths`` that exists, if any."""
    for path in paths:
        if path.exists():
            return path
    return None


def window_session_ids(
    messages: list[TranscriptEntry], session_rows: Dict[str, SessionCacheData]
) -> set[str]:
    """The sessions a date window shows, given its messages.

    A trunk session with a message in the window, among the sessions the
    index lists (a row with a first user message, not a warmup, not an
    agent's). Its window part need not hold a user message of its own, and
    first and last stamps that straddle the window do not make it one.

    The one reading of the window for the three that must agree: the
    session pages a windowed run writes, the ones its index links, and
    the files its destination may not already hold.
    """
    shown = {
        sid
        for sid, row in session_rows.items()
        if row.first_user_message
        and row.first_user_message != "Warmup"
        and not is_agent_session(sid)
    }
    return collect_trunk_session_ids(messages, get_warmup_session_ids(messages)) & shown


def _window_session_rows(
    cache_manager: Optional[CacheManager], loaded: List[TranscriptEntry]
) -> Dict[str, SessionCacheData]:
    """The whole-session rows a date window's sessions are chosen among.

    The cache's rows when there is a cache. Without one (``--no-cache``)
    the same rows are computed from ``loaded``, the project's load before
    the window's filter: a load without a cache parses the whole files,
    and a session's row (its first user message, its title) is the whole
    session's, wherever the window cuts it.
    """
    if cache_manager is not None:
        cached = cache_manager.get_cached_project_data()
        return dict(cached.sessions) if cached is not None else {}
    return _build_session_data_from_messages(loaded)


@dataclass
class _WindowView:
    """What a date window shows of one project, for the master index."""

    session_ids: frozenset[str]
    # The index's session entries, without their ``file`` link.
    sessions: List[Dict[str, Any]]
    aggregates: Dict[str, Any]
    # Whether the project has a session to show.
    shown: bool


def _project_window_view(
    project_dir: Path,
    cache_manager: Optional[CacheManager],
    from_date: Optional[str],
    to_date: Optional[str],
) -> _WindowView:
    """Read what the window shows of ``project_dir``, from a fresh cache.

    The same load and filter as the conversion's (``convert_jsonl_to``),
    so its sessions are the ones the conversion writes pages for. Each
    session keeps its whole-session title, with the window's message count
    and time range.
    """
    messages, _tree = load_directory_transcripts(
        project_dir,
        cache_manager,
        from_date,
        to_date,
        silent=True,
        snapshot=cache_manager is not None,
    )
    rows = _window_session_rows(cache_manager, messages)
    messages = deduplicate_messages(
        filter_messages_by_date(messages, from_date, to_date)
    )
    ids = window_session_ids(messages, rows)
    window_data = compute_session_data(
        messages,
        include_cwd=False,
        warmup_session_ids=get_warmup_session_ids(messages),
    )
    sessions: List[Dict[str, Any]] = []
    for sid in ids:
        row = rows[sid]
        part = window_data.get(sid)
        first = part.first_timestamp if part else row.first_timestamp
        last = part.last_timestamp if part else row.last_timestamp
        sessions.append(
            {
                "id": sid,
                "summary": row.ai_title or row.summary,
                "timestamp_range": format_timestamp_range(first, last),
                "first_timestamp": first,
                "last_timestamp": last,
                "message_count": part.message_count if part else 0,
                "first_user_message": row.first_user_message,
                "team_name": row.team_name,
                # The window's own figures, like its message count.
                **session_token_fields(part),
            }
        )
    sessions.sort(key=lambda s: (s["first_timestamp"] or "", s["id"]))
    return _WindowView(
        session_ids=frozenset(ids),
        sessions=sessions,
        aggregates=compute_project_aggregates(messages),
        shown=bool(ids),
    )


def build_session_title(
    project_title: str,
    session_id: str,
    session_cache: Optional[SessionCacheData],
) -> str:
    """Build a display title for a session.

    Priority: Claude Code's curated ``ai_title`` (if any), then the
    session summary, then a 50-char-truncated first-user-message preview,
    finally "Session {id[:8]}".
    """
    if session_cache:
        if session_cache.ai_title:
            return f"{project_title}: {session_cache.ai_title}"
        if session_cache.summary:
            return f"{project_title}: {session_cache.summary}"
        preview = session_cache.first_user_message
        if preview:
            if len(preview) > 50:
                preview = preview[:50] + "..."
            return f"{project_title}: {preview}"
    return f"{project_title}: Session {session_id[:8]}"


def _make_entry_store() -> "Optional[ParsedEntryStore]":
    """Create the per-conversion parsed-entry store, unless disabled.

    ``CLAUDE_CODE_LOG_ENTRY_STORE=0`` opts out, for bisecting. There is
    no memory valve here because an empty store costs nothing and the
    only thing that can fill it — ``_incremental_cache_refresh`` — checks
    available memory per file at ``put`` time, where the file's size is
    actually known.
    """
    from .entry_store import ParsedEntryStore, entry_store_enabled

    if not entry_store_enabled():
        return None
    return ParsedEntryStore()


def _make_fragment_store(
    format: str, transcript_bytes: int = 0
) -> "Optional[RenderFragmentStore]":
    """Create the per-conversion fragment store, or None when it can't help.

    HTML only — the fragment triple it caches is exactly what
    ``HtmlRenderer._annotate_tree_for_render`` computes, and no other
    renderer consults it. ``CLAUDE_CODE_LOG_FRAGMENT_STORE=0`` disables it
    for bisecting rendering differences; an explicit ``=1`` forces it past
    the memory valve below, which otherwise skips the store when available
    memory is under ``_MIN_AVAILABLE_MEMORY_PER_TRANSCRIPT_BYTE`` times the
    project's transcript bytes (the store is a RAM-for-CPU trade, and on a
    machine that tight the RAM matters more). ``transcript_bytes`` of 0
    (unknown) skips the valve, as does an unreadable memory probe.
    """
    if format != "html":
        return None
    from .fragment_store import (
        RenderFragmentStore,
        fragment_store_enabled,
        fragment_store_forced,
    )

    if not fragment_store_enabled():
        return None
    if transcript_bytes > 0 and not fragment_store_forced():
        from .render_pool import available_memory_bytes

        available = available_memory_bytes()
        if (
            available is not None
            and available < transcript_bytes * _MIN_AVAILABLE_MEMORY_PER_TRANSCRIPT_BYTE
        ):
            return None
    return RenderFragmentStore()


def _generate_individual_session_files(
    format: str,
    messages: list[TranscriptEntry],
    output_dir: Path,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    cache_manager: Optional["CacheManager"] = None,
    cache_was_updated: bool = False,
    image_export_mode: Optional[str] = None,
    silent: bool = False,
    session_tree: Optional[SessionTree] = None,
    depth: RenderingDepth = DEFAULT_DEPTH,
    compact: bool = False,
    write_combined: bool = True,
    no_timestamps: bool = False,
    no_recaps: bool = False,
    theme: str = DEFAULT_THEME,
    render_pool: "Optional[RenderPool]" = None,
    fragment_store: "Optional[RenderFragmentStore]" = None,
    restrict_to_sessions: Optional[set[str]] = None,
    session_rows: Optional[Dict[str, SessionCacheData]] = None,
    record_rendered: bool = True,
) -> int:
    """Generate individual files for each session in the specified format.

    Args:
        render_pool: Optional pool to fan the stale sessions out over. None
            (the default) renders them inline, one at a time.
        fragment_store: Optional per-conversion fragment store (HTML only)
            shared with the combined-page pass, so inline session renders
            reuse the fragments that pass already formatted.
        restrict_to_sessions: Only consider these trunk session ids. The
            streaming path passes each page's session set here because its
            page loads can carry a *partially loaded* co-resident session
            from another page (a source file spanning two sessions) —
            rendering that remnant would silently truncate the session's
            file. Restricted out, it renders complete when its own page's
            load comes around. A date-filtered conversion passes the
            window's sessions (``window_session_ids``). None considers all.
        session_rows: The session rows to use when there is no cache. An
            uncached directory conversion passes the ones it built from the
            loaded messages; a date-filtered one, those it chose the
            window's sessions among (``_window_session_rows``). Without a
            cache and without them, no session has a row, so none is
            written.
        record_rendered: Whether to record the files written in the
            render cache. A date-filtered view written outside the
            project's own directory is not: the rows are keyed by file
            name, and are the full view's.

    Returns:
        Number of sessions regenerated
    """
    from .utils import variant_suffix as _variant_suffix

    ext = get_file_extension(format)
    theme = output_theme(format, theme)
    suffix = _variant_suffix(depth, compact, format, no_timestamps, no_recaps)
    combined_available = combined_link_available(
        output_dir, suffix, ext, write_combined
    )
    # Find all unique session IDs, excluding warmup sessions and
    # coalescing agent sessionIds to their trunk — same rule as
    # compute_session_data() when it writes the sessions table.
    # Dropping (rather than coalescing) agent ids left agent-sidechain-
    # only sessions in the sessions table but never rendered, so
    # get_stale_sessions() flagged them "not_cached" on every run —
    # regenerating the project forever without ever writing the file.
    session_ids = collect_trunk_session_ids(messages, get_warmup_session_ids(messages))
    if restrict_to_sessions is not None:
        session_ids = session_ids & restrict_to_sessions

    # Get session data from cache for better titles
    session_data: dict[str, Any] = {}
    working_directories: list[str] = []
    if cache_manager is not None:
        project_cache = cache_manager.get_cached_project_data()
        if project_cache:
            session_data = {s.session_id: s for s in project_cache.sessions.values()}
        # Get working directories for project title
        working_directories = cache_manager.get_working_directories()
    elif session_rows is not None:
        session_data = dict(session_rows)

    # Only generate HTML for sessions that are tracked in the sessions table
    # (filters out warmup-only and sessions without user messages)
    session_ids = session_ids & set(session_data.keys())

    project_title = get_project_display_name(output_dir.name, working_directories)

    # Get renderer once outside the loop
    renderer = get_renderer(
        format,
        image_export_mode,
        depth=depth,
        compact=compact,
        no_timestamps=no_timestamps,
        no_recaps=no_recaps,
        theme=theme,
        from_date=from_date,
        to_date=to_date,
    )
    if fragment_store is not None:
        from .html.renderer import HtmlRenderer as _HtmlRenderer

        if isinstance(renderer, _HtmlRenderer):
            renderer.fragment_store = fragment_store
    regenerated_count = 0
    # Stale sessions, collected before any rendering starts so they can be
    # dispatched together (inline or over the render pool).
    stale_units: list[RenderUnit] = []

    # Reuse one connection for every per-session staleness check + html_cache
    # write, plus the per-session cache reads inside renderer.generate_session.
    # Without this each session reopens the DB several times. nullcontext keeps
    # the no-cache path unchanged; nested under an outer batch it's a no-op
    # reuse, and the shared connection is closed on scope exit.
    session_batch = (
        cache_manager.batch() if cache_manager is not None else contextlib.nullcontext()
    )
    with session_batch:
        # Generate HTML file for each session
        for session_id in session_ids:
            # Create session-specific title using cache data if available
            session_title = build_session_title(
                project_title,
                session_id,
                session_data.get(session_id),
            )

            # Add date range if specified
            if from_date or to_date:
                date_range_parts: list[str] = []
                if from_date:
                    date_range_parts.append(f"from {from_date}")
                if to_date:
                    date_range_parts.append(f"to {to_date}")
                date_range_str = " ".join(date_range_parts)
                session_title += f" ({date_range_str})"

            # Check if session file needs regeneration
            session_page_name = session_file_name(session_id, f"{suffix}.{ext}")
            session_file_path = output_dir / session_page_name

            # Use incremental regeneration: check per-session staleness via
            # html_cache. Works for the marker-tracked formats (HTML +
            # Markdown) — rows are keyed by the variant-specific filename
            # (session_page_name) and the check compares against the file's
            # real location (issue: keying on the default "session-{id}.html"
            # name / source dir made every Markdown or --output run
            # "not_cached" forever, re-rendering each session on every run).
            # JSON falls through to the renderer-based fallback below, which
            # reads its own `version` field (see `_tracks_version_marker`).
            if cache_manager is not None and _tracks_version_marker(format):
                is_stale, _reason = cache_manager.is_transcript_stale(
                    session_page_name,
                    session_id,
                    output_dir=output_dir,
                    combined_linked=combined_available,
                    theme=theme,
                )
                should_regenerate_session = (
                    is_stale
                    or renderer.is_outdated(session_file_path)
                    or from_date is not None
                    or to_date is not None
                    or not session_file_path.exists()
                )
            else:
                # Fallback: no cache, or a format that tracks its own
                # freshness (JSON) rather than the shared version marker.
                # Without a cache nothing records which source an existing
                # page was rendered from, and its version marker says nothing
                # about appended messages, so it is always rewritten.
                should_regenerate_session = (
                    cache_manager is None
                    or renderer.is_outdated(session_file_path)
                    or from_date is not None
                    or to_date is not None
                    or not session_file_path.exists()
                    or cache_was_updated
                )

            if should_regenerate_session:
                # Collect rather than render: the whole stale set is
                # gathered first so it can be fanned out over the render
                # pool. Staleness checks and cache writes stay here in the
                # parent, which keeps the DB single-writer.
                stale_units.append(
                    RenderUnit(
                        kind="session",
                        key=session_id,
                        file_name=session_page_name,
                        title=session_title,
                        # No combined file to point at — the back-link
                        # would 404, so leave it out. See
                        # `combined_available` above for why this is not
                        # simply `not write_combined`.
                        suppress_combined_link=not combined_available,
                    )
                )
            elif not silent:
                print(
                    f"Session file {session_file_path.name} is current, skipping regeneration"
                )

        def _render_session_inline(unit: RenderUnit) -> None:
            session_content = renderer.generate_session(
                messages,
                unit.key,
                unit.title,
                cache_manager,
                output_dir,
                session_tree=session_tree,
                suppress_combined_link=unit.suppress_combined_link,
            )
            assert session_content is not None
            # See issue #139: errors="replace" for lone-surrogate safety.
            atomic_write_text(output_dir / unit.file_name, session_content)

        def _record_session(unit: RenderUnit) -> None:
            """Cache bookkeeping for one written session file."""
            nonlocal regenerated_count
            regenerated_count += 1
            # Update html_cache to track this generation (marker-tracked
            # formats only; JSON uses its own version-field freshness).
            if (
                cache_manager is None
                or not record_rendered
                or not _tracks_version_marker(format)
            ):
                return
            if from_date is not None or to_date is not None:
                cache_manager.mark_rendered_from_window(unit.file_name)
                return
            # Use message count from cache (pre-deduplication) to match
            # the count used in is_transcript_stale()
            if unit.key in session_data:
                session_message_count = session_data[unit.key].message_count
            else:
                # Fallback: count from messages list (less accurate due to dedup)
                session_message_count = sum(
                    1
                    for m in messages
                    if hasattr(m, "sessionId") and getattr(m, "sessionId") == unit.key
                )
            cache_manager.update_html_cache(
                unit.file_name,
                unit.key,
                session_message_count,
                combined_linked=not unit.suppress_combined_link,
            )

        # Feed each pooled session unit everything its worker renders from:
        #
        # 1. Its *entries* — the session's slice of this conversion's master
        #    list (trunk + integrated agent messages), with their master-
        #    list ordinals. Workers never load the transcript; the trunk
        #    grouping here selects exactly the set generate_session's own
        #    filter would (sessionId == trunk or a "{trunk}#agent-" child),
        #    so the worker's re-filter of the slice is idempotent.
        # 2. Its slice of the fragment store — by now the combined-page
        #    pass has completed (pages dispatch and drain before this
        #    function runs), so the store holds a fragment for essentially
        #    every message, whether the pages rendered inline or in workers
        #    (whose deltas the page dispatch absorbed). A worker seeds its
        #    own store from the slice and skips re-formatting everything
        #    that verifies; anything stale or mis-keyed digests into a
        #    conflict and is formatted fresh, so the fragment feed is
        #    purely a CPU saver, never a correctness dependency.
        if render_pool is not None and stale_units:
            from .utils import get_parent_session_id as _trunk_of

            entries_by_trunk: dict[str, list[TranscriptEntry]] = {}
            ordinals_by_trunk: dict[str, list[int]] = {}
            trunk_of_ordinal: dict[int, str] = {}
            for ordinal, msg in enumerate(messages):
                msg_sid = getattr(msg, "sessionId", None)
                if msg_sid:
                    trunk = _trunk_of(msg_sid)
                    entries_by_trunk.setdefault(trunk, []).append(msg)
                    ordinals_by_trunk.setdefault(trunk, []).append(ordinal)
                    trunk_of_ordinal[ordinal] = trunk
            for unit in stale_units:
                unit.entries = entries_by_trunk.get(unit.key, [])
                unit.entry_ordinals = ordinals_by_trunk.get(unit.key, [])

            if fragment_store is not None:
                all_fragments = fragment_store.export_fragments()
                keys_by_session: dict[str, list[Any]] = {}
                for store_key in all_fragments:
                    key_session = trunk_of_ordinal.get(cast(int, store_key[0]))
                    if key_session is not None:
                        keys_by_session.setdefault(key_session, []).append(store_key)
                for unit in stale_units:
                    unit_keys = keys_by_session.get(unit.key)
                    if unit_keys:
                        unit.fed_fragments = {k: all_fragments[k] for k in unit_keys}

        dispatch_render_units(
            stale_units,
            render_pool,
            _render_session_inline,
            _record_session,
            label=lambda unit: f"session {str(unit.key)[:8]}",
            fragment_store=fragment_store,
        )

    return regenerated_count


def generate_single_session_file(
    format: str,
    input_path: Path,
    session_id: str,
    output: Optional[Path] = None,
    use_cache: bool = True,
    image_export_mode: Optional[str] = None,
    depth: RenderingDepth = DEFAULT_DEPTH,
    compact: bool = False,
    no_timestamps: bool = False,
    no_recaps: bool = False,
    theme: str = DEFAULT_THEME,
) -> Path:
    """Generate a single session output file for the given session ID.

    Args:
        format: Output format ('html', 'md', 'markdown')
        input_path: Project directory containing JSONL files
        session_id: Full or 8-char prefix session ID
        output: Optional output file path (defaults to session-{id}.{ext} in input_path)
        use_cache: Whether to use caching
        image_export_mode: Image export mode
        depth: Output depth level.
        compact: Whether to merge consecutive same-type headings (Markdown only).
        theme: HTML theme (ignored for other formats).

    Returns:
        Path to the generated file

    Raises:
        ValueError: If session ID not found or ambiguous
        FileNotFoundError: If input_path doesn't exist or is not a directory
    """
    if not input_path.exists() or not input_path.is_dir():
        raise FileNotFoundError(f"Project directory not found: {input_path}")

    # Setup cache
    cache_manager = None
    if use_cache:
        try:
            cache_manager = CacheManager(input_path, get_library_version())
        except Exception as e:
            print(f"Warning: Failed to initialize cache manager: {e}")

    # Ensure fresh cache
    ensure_fresh_cache(input_path, cache_manager, silent=True)

    # Render what the refresh committed (see ``load_transcript``).
    messages, _session_tree = load_directory_transcripts(
        input_path, cache_manager, snapshot=True
    )

    # Collect all known session IDs: from loaded messages + cache metadata
    all_session_ids: set[str] = {
        getattr(msg, "sessionId")
        for msg in messages
        if hasattr(msg, "sessionId") and getattr(msg, "sessionId")
    }
    if cache_manager:
        project_cache = cache_manager.get_cached_project_data()
        if project_cache:
            all_session_ids |= set(project_cache.sessions.keys())

    # Resolve short ID prefix to full ID
    matched_id: Optional[str] = None
    if session_id in all_session_ids:
        matched_id = session_id
    else:
        matches = [sid for sid in all_session_ids if sid.startswith(session_id)]
        if len(matches) == 1:
            matched_id = matches[0]
        elif len(matches) > 1:
            raise ValueError(
                f"Ambiguous session ID prefix '{session_id}' matches multiple sessions: "
                + ", ".join(sorted(m[:8] for m in matches))
            )

    if matched_id is None:
        raise ValueError(f"Session '{session_id}' not found in {input_path}")

    # For archived sessions, load messages from cache if not in JSONL files
    session_messages = [
        m
        for m in messages
        if hasattr(m, "sessionId") and getattr(m, "sessionId") == matched_id
    ]
    if not session_messages and cache_manager:
        archived = cache_manager.load_session_entries(matched_id)
        if archived:
            session_messages = archived

    session_messages = deduplicate_messages(session_messages)

    if not session_messages:
        raise ValueError(f"No messages found for session '{matched_id[:8]}'")

    # Build session title from cache metadata
    session_data: dict[str, Any] = {}
    working_directories: list[str] = []
    if cache_manager:
        project_cache = cache_manager.get_cached_project_data()
        if project_cache:
            session_data = {s.session_id: s for s in project_cache.sessions.values()}
        working_directories = cache_manager.get_working_directories()

    project_title = get_project_display_name(input_path.name, working_directories)

    session_title = build_session_title(
        project_title,
        matched_id,
        session_data.get(matched_id),
    )

    # Determine output path
    from .utils import variant_suffix as _variant_suffix

    ext = get_file_extension(format)
    suffix = _variant_suffix(depth, compact, format, no_timestamps, no_recaps)
    output_dir = input_path
    if output is not None:
        # User's explicit path wins; no suffix appended.
        output_file = output
        output_dir = output.parent
    else:
        output_file = input_path / session_file_name(matched_id, f"{suffix}.{ext}")

    # Generate content and write
    renderer = get_renderer(
        format,
        image_export_mode,
        depth=depth,
        compact=compact,
        no_timestamps=no_timestamps,
        no_recaps=no_recaps,
        theme=theme,
    )
    session_content = renderer.generate_session(
        session_messages, matched_id, session_title, cache_manager, output_dir
    )
    assert session_content is not None
    # See issue #139: errors="replace" for lone-surrogate safety.
    atomic_write_text(output_file, session_content)

    return output_file


def render_normalized_session_file(
    messages: list[TranscriptEntry],
    session_id: str,
    output: Path,
    format: str = "html",
    title: Optional[str] = None,
    image_export_mode: Optional[str] = None,
    depth: RenderingDepth = DEFAULT_DEPTH,
    compact: bool = False,
    no_timestamps: bool = False,
    no_recaps: bool = False,
    suppress_combined_link: bool = False,
    theme: str = DEFAULT_THEME,
) -> Path:
    """Render already-normalized provider entries to one output file.

    Unlike :func:`generate_single_session_file`, this helper has no Claude
    project-directory or cache assumptions. Providers own discovery and
    normalization; the shared renderer only needs transcript entries.

    ``suppress_combined_link`` omits the per-session "Back to combined
    transcript" affordance — set it when no combined page is written for the
    project (``--combined no``) so the back-link can't 404.
    """
    renderer = get_renderer(
        format,
        image_export_mode,
        depth=depth,
        compact=compact,
        no_timestamps=no_timestamps,
        no_recaps=no_recaps,
        theme=theme,
    )
    content = renderer.generate_session(
        messages,
        session_id,
        title or f"Session {session_id[:8]}",
        cache_manager=None,
        output_dir=output.parent,
        suppress_combined_link=suppress_combined_link,
    )
    assert content is not None
    output.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(output, content)
    return output


def _provider_project_dirname(cwd: Optional[Path]) -> str:
    """Stable per-cwd output subdir name, mirroring Claude's dashed encoding
    (``/proj/a`` → ``-proj-a``). Sessions without a cwd share one bucket so the
    index always has a home for them (DECIDED #3)."""
    if cwd is None:
        return "no-project"
    return real_path_to_project_dirname(cwd)


def _entry_timestamp_range(
    messages: List[TranscriptEntry],
) -> tuple[Optional[str], Optional[str]]:
    """Earliest/latest ISO timestamp across entries (ignoring blanks)."""
    stamps = sorted(ts for m in messages if (ts := getattr(m, "timestamp", None)))
    return (stamps[0], stamps[-1]) if stamps else (None, None)


def _first_user_text(messages: List[TranscriptEntry]) -> Optional[str]:
    """First user message's text, for the index card summary/preview."""
    for message in messages:
        if getattr(message, "type", None) != "user":
            continue
        content = getattr(getattr(message, "message", None), "content", None)
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for item in cast(List[Any], content):
                text = getattr(item, "text", None)
                if isinstance(text, str) and text:
                    return text
    return None


def _wholesale_should_render(
    cache: Optional[CacheManager],
    output_name: str,
    session_id: Optional[str],
    dest_dir: Path,
    source_changed: bool,
    theme: str = DEFAULT_THEME,
) -> bool:
    """Whether a wholesale output file must be (re)written.

    Conservative render-skip: with no cache, always render. Otherwise render on
    ANY staleness signal — the source rollout changed since the last run, or
    ``is_transcript_stale`` reports the on-disk file missing / version-stale /
    message-count-drifted. Skip only when both agree the file is current; a skip
    leaves the byte-identical file in place (rendering is deterministic, so
    warm output equals cold output either way).
    """
    if cache is None:
        return True
    if source_changed:
        return True
    stale, _reason = cache.is_transcript_stale(
        output_name, session_id=session_id, output_dir=dest_dir, theme=theme
    )
    return stale


def _sum_provider_token_totals(
    totals: "Iterable[Optional[ProviderTokenTotals]]",
) -> dict[str, int]:
    """Sum per-session cumulative totals into the four index-summary token
    keys. ``None`` sessions (no ``token_count``) contribute nothing.

    Each :class:`ProviderTokenTotals` is ALREADY a whole-session cumulative
    figure, so summing across the DISTINCT sessions of a project is correct —
    what must never be summed is the per-step deltas WITHIN one session, which
    is why the provider returns one cumulative value per session, not a stream.

    ``total_cache_creation_tokens`` is kept at 0 purely so the emitted dict is
    shape-identical to the Claude path (the drift pin's contract). Codex has no
    cache-creation concept and the renderer omits a zero column, so nothing
    labelled "Cache Creation" ever renders — absent, not "0".
    """
    total_input = 0
    total_output = 0
    total_cache_read = 0
    for totals_item in totals:
        if totals_item is None:
            continue
        total_input += totals_item.input_tokens
        total_output += totals_item.output_tokens
        total_cache_read += totals_item.cache_read_tokens
    return {
        "total_input_tokens": total_input,
        "total_output_tokens": total_output,
        "total_cache_creation_tokens": 0,
        "total_cache_read_tokens": total_cache_read,
    }


# The four token keys a project card carries, in the shape
# ``_sum_provider_token_totals`` emits. Named once so the provider path and
# the per-message fallback cannot drift apart.
_PROJECT_TOKEN_KEYS = (
    "total_input_tokens",
    "total_output_tokens",
    "total_cache_creation_tokens",
    "total_cache_read_tokens",
)


def _project_token_totals_from_messages(
    messages: List[TranscriptEntry],
) -> dict[str, int]:
    """Per-message project token totals, in the project-card key shape.

    The fallback for a provider with no cumulative ``session_token_totals``
    seam: its usage lives on the messages, exactly as Claude's does, so the
    ordinary accumulator is the right source. Kept to the four token keys so
    it can be spread into the card dict interchangeably with
    ``_sum_provider_token_totals``.
    """
    aggregates = compute_project_aggregates(messages)
    return {key: int(aggregates.get(key, 0) or 0) for key in _PROJECT_TOKEN_KEYS}


def render_provider_wholesale(
    provider_name: str,
    sessions_root: Optional[Path],
    output_root: Path,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    output_format: str = "html",
    image_export_mode: Optional[str] = None,
    depth: RenderingDepth = DEFAULT_DEPTH,
    compact: bool = False,
    no_timestamps: bool = False,
    no_recaps: bool = False,
    theme: str = DEFAULT_THEME,
    write_combined: bool = True,
    write_individual: bool = True,
    use_cache: bool = True,
    expand_paths: bool = False,
    filter_path: Optional[str] = None,
    silent: bool = False,
    show_temp_projects: bool = False,
) -> Path:
    """Render every session of one provider under ``sessions_root`` into a
    project hierarchy — per-session pages, a per-project combined page, and a
    master index — reusing the shared renderers.

    Provider-neutral: discovery and loading come from the provider's
    root-scoped seams (:meth:`BaseProvider.discover_sessions_under` /
    :meth:`load_session_under`); sessions are grouped into "projects" by their
    ``cwd`` (DECIDED #3). ``sessions_root`` ``None`` walks the provider's own
    data-dir sessions root; a directory selects a mini sessions root (an
    INPUT_PATH). Output lands under ``output_root`` (the caller resolves the
    default ``<provider_home>/claude-code-log/`` and any ``-o`` override).

    With ``use_cache`` the run participates in a SQLite cache under
    ``output_root`` (``claude-code-log-cache.db``, honoring
    ``CLAUDE_CODE_LOG_CACHE_PATH``): unchanged sessions/combined pages are
    skipped by source mtime + output staleness, keyed on the synthetic output
    project dir so the pristine sessions tree is never touched. Paginated
    combined pages remain out of scope (the combined page is a single
    unpaginated document); byte-stability across warm/cold runs is guaranteed
    by deterministic rendering regardless.

    ``expand_paths`` / ``filter_path`` apply Obsidian-mode projection (#151):
    because provider projects are synthetic group-by-cwd, the flat project name
    IS an encoded real cwd, so ``project_destination`` projects it under
    ``output_root`` (and ``filter_path`` trims/excludes) exactly as the Claude
    path does. The no-cwd bucket has no path to expand — it stays flat, and is
    skipped under ``filter_path``. Expanding changes the destination dirs, hence
    the cache keys, so the first expanded run re-renders every session (by
    design — the cache identity is the output dir, not the source).
    """
    from .providers import SessionInfo, discover_providers

    registry = discover_providers()
    provider = registry.get_provider(provider_name)
    if provider is None:
        raise ValueError(f"Unknown provider: {provider_name}")

    if sessions_root is None:
        data_dir = provider.get_data_dir()
        if data_dir is None:
            raise FileNotFoundError(
                f"No {provider_name} data directory found; set the provider home "
                "or pass a directory to render."
            )
        sessions_root = data_dir / "sessions"

    infos = list(provider.discover_sessions_under(sessions_root))
    if not infos:
        # No sessions discovered under an explicitly-targeted root. Fail LOUDLY
        # rather than write an empty index and exit 0 — a silent empty-success
        # here is indistinguishable from "rendered a rollout as nothing", the
        # exact gap the modalities work closes. (A non-empty tree that is merely
        # filtered to nothing by --from/--to still renders an empty index; that
        # is a deliberate, legible filter result, not this.)
        raise FileNotFoundError(
            f"No {provider_name} sessions found under {sessions_root}."
        )

    # Group by cwd (DECIDED #3). The no-cwd bucket (key None) sorts last.
    groups: dict[Optional[str], list[SessionInfo]] = {}
    for info in infos:
        key = str(info.project_path) if info.project_path is not None else None
        groups.setdefault(key, []).append(info)

    from .utils import project_destination, variant_suffix as _variant_suffix

    ext = get_file_extension(output_format)
    theme = output_theme(output_format, theme)
    suffix = _variant_suffix(depth, compact, output_format, no_timestamps, no_recaps)
    library_version = get_library_version()
    cache_db_path = get_cache_db_path(output_root) if use_cache else None
    # The cache DB lives directly under output_root, so the root must exist
    # before the first CacheManager opens it (also where the index is written).
    output_root.mkdir(parents=True, exist_ok=True)

    project_summaries: list[dict[str, Any]] = []

    for group_key in sorted(groups, key=lambda k: (k is None, k or "")):
        group_infos = sorted(groups[group_key], key=lambda i: i.session_id)
        cwd = Path(group_key) if group_key is not None else None
        project_dirname = _provider_project_dirname(cwd)
        working_directories = [group_key] if group_key is not None else []

        # Destination resolution (Obsidian projection, #151 semantics reused).
        # The no-cwd bucket has no real path to expand: keep it flat under
        # --expand-paths, and skip it under --filter-path (it can't satisfy an
        # absolute prefix, and routing "no-project" through the lossy
        # flat-name decode would fabricate a bogus tree). Real cwds route
        # through project_destination, feeding the known cwd as the cached
        # working dir so the decode is authoritative, not a guess.
        if group_key is None:
            if filter_path:
                continue
            dest_dir: Optional[Path] = output_root / project_dirname
        else:
            dest_dir = project_destination(
                Path(project_dirname),
                output_dir=output_root,
                expand_paths=expand_paths,
                filter_path=filter_path,
                cached_working_directories=[group_key],
            )
            if dest_dir is None:
                continue  # --filter-path excluded this project
        # Index links must be relative to the output root; as_posix() keeps the
        # separator stable across platforms (the Windows trap #296 already hit).
        rel_dest = dest_dir.relative_to(output_root).as_posix()
        project_title = get_project_display_name(project_dirname, working_directories)

        # Phase 1 — load every session in the project fresh. v1 always re-parses
        # rollouts (cache-backed load is a documented deferral); only rendering
        # is skipped when unchanged.
        # Entries and cumulative token totals come back from ONE provider call:
        # a provider reading both from the same file (Codex) would otherwise
        # re-parse it for the totals, which measured +118 rollout decodes and
        # +478 MB re-parsed over a 34-rollout archive. The base implementation
        # of the seam is the old call pair, so providers that don't override it
        # behave exactly as before.
        #
        # The totals ride along with the entries rather than being collected
        # separately, because they must stay subject to the SAME survival test:
        # a session emptied by --from-date/--to-date contributes no messages and
        # must likewise contribute no tokens. Hoisting the totals out of this
        # filter would let a filtered-out session inflate the project totals —
        # a behaviour change that no decode count would reveal.
        loaded: list[tuple[SessionInfo, list[TranscriptEntry]]] = []
        loaded_totals: dict[str, Optional[ProviderTokenTotals]] = {}
        for info in group_infos:
            session = provider.load_session_with_totals(sessions_root, info.session_id)
            messages = session.entries
            if from_date or to_date:
                messages = filter_messages_by_date(messages, from_date, to_date)
            if messages:
                loaded.append((info, messages))
                loaded_totals[info.session_id] = session.token_totals

        if not loaded:
            continue  # everything in this project was empty / filtered out

        combined_messages: list[TranscriptEntry] = [
            m for _info, msgs in loaded for m in msgs
        ]

        # Token accounting (#296 deferral). Codex-style providers record
        # cumulative session totals in the rollout rather than per-assistant-
        # message ``usage``, so the message-usage accumulators
        # (compute_session_data / compute_project_aggregates) see zero here.
        # Pull each session's cumulative total from the provider seam and apply
        # it directly — a cumulative figure must bypass that per-message
        # summation, never flow through it (that path would double-count). The
        # default seam returns None, so a provider without session-level totals
        # leaves every surface exactly as before.
        session_totals: dict[str, Optional[ProviderTokenTotals]] = {
            info.session_id: loaded_totals[info.session_id] for info, _ in loaded
        }
        project_token_totals = _sum_provider_token_totals(session_totals.values())
        # Did the provider actually supply cumulative totals? When it did not —
        # every seam returned ``None``, which is the DEFAULT — the sum above is
        # an all-zero dict, and applying it would REPLACE a provider's real
        # per-message aggregates with zeros. The session-level override below
        # is already gated on ``session_total is not None``; the two
        # project-level uses must be gated symmetrically, or a provider that
        # reports usage per message but has no cumulative seam silently loses
        # its project totals.
        has_provider_token_totals = any(
            total is not None for total in session_totals.values()
        )

        # Phase 2 — populate the cache and capture the pre-render modified set.
        cache: Optional[CacheManager] = None
        modified_sources: set[Path] = set()
        session_counts: dict[str, int] = {}
        if use_cache:
            cache = CacheManager(dest_dir, library_version, db_path=cache_db_path)
            source_paths = [
                info.source_path for info, _ in loaded if info.source_path is not None
            ]
            with cache.batch():
                # get_modified_files reads the PRIOR run's mtimes, so it must run
                # before save_cached_entries overwrites them.
                modified_sources = {
                    p.resolve() for p in cache.get_modified_files(source_paths)
                }
                merged_session_data: dict[str, SessionCacheData] = {}
                for info, messages in loaded:
                    if info.source_path is not None:
                        # DEFERRED (tracked in work/codex-backlog.md): populating
                        # the messages table gives schema uniformity and a future
                        # cache-backed-load flip. v1 never LOADS from it — the
                        # walker always re-parses rollouts (cheap, and it avoids a
                        # serialization round-trip fidelity risk). subagents_fp=""
                        # because codex has no sidecar tree, so the fingerprint
                        # stays stable across runs.
                        cache.save_cached_entries(
                            info.source_path, messages, subagents_fp=""
                        )
                    merged_session_data.update(compute_session_data(messages))
                # Replace the zero message-usage token totals with the
                # provider's cumulative session totals (see the seam above).
                # Keyed by session_id — Codex messages carry sessionId, so
                # compute_session_data already keys each session that way.
                for info, _ in loaded:
                    session_total = session_totals.get(info.session_id)
                    session_datum = merged_session_data.get(info.session_id)
                    if session_total is not None and session_datum is not None:
                        session_datum.total_input_tokens = session_total.input_tokens
                        session_datum.total_output_tokens = session_total.output_tokens
                        session_datum.total_cache_creation_tokens = 0
                        session_datum.total_cache_read_tokens = (
                            session_total.cache_read_tokens
                        )
                cache.update_session_cache(merged_session_data)
                project_aggregates = compute_project_aggregates(combined_messages)
                # Cumulative project totals override the (zero) per-message sum
                # — but only when the provider supplied any; see
                # ``has_provider_token_totals``.
                if has_provider_token_totals:
                    project_aggregates.update(project_token_totals)
                cache.update_project_aggregates(**project_aggregates)
            session_counts = {
                sid: sd.message_count for sid, sd in merged_session_data.items()
            }

        # Phase 3 — build index cards and render per-session pages (skipping
        # unchanged ones).
        #
        combined_available = combined_link_available(
            dest_dir, suffix, ext, write_combined
        )
        session_dicts: list[dict[str, Any]] = []
        last_modified = 0.0
        for info, messages in loaded:
            session_key = info.session_id
            session_title = info.title or f"{provider_name.title()}: {session_key}"
            if write_individual:
                output_name = session_file_name(session_key, f"{suffix}.{ext}")
                source_changed = (
                    info.source_path is not None
                    and info.source_path.resolve() in modified_sources
                )
                if _wholesale_should_render(
                    cache, output_name, session_key, dest_dir, source_changed, theme
                ):
                    render_normalized_session_file(
                        messages,
                        session_key,
                        dest_dir / output_name,
                        output_format,
                        session_title,
                        image_export_mode,
                        depth,
                        compact,
                        no_timestamps,
                        no_recaps,
                        suppress_combined_link=not combined_available,
                        theme=theme,
                    )
                    if cache is not None:
                        cache.update_html_cache(
                            output_name,
                            session_key,
                            session_counts.get(session_key, len(messages)),
                            combined_linked=combined_available,
                        )

            first_ts, last_ts = _entry_timestamp_range(messages)
            first_user = _first_user_text(messages)
            if info.updated_at:
                try:
                    last_modified = max(
                        last_modified,
                        datetime.fromisoformat(info.updated_at).timestamp(),
                    )
                except ValueError:
                    pass
            session_dicts.append(
                {
                    "id": session_key,
                    "summary": info.title or first_user or session_key,
                    "timestamp_range": format_timestamp_range(
                        first_ts or "", last_ts or ""
                    ),
                    "first_timestamp": first_ts,
                    "last_timestamp": last_ts,
                    "message_count": len(messages),
                    "first_user_message": first_user
                    or "[No user message found in session.]",
                    "file": f"{rel_dest}/session-{session_key}{suffix}.{ext}",
                    # The same token keys as the Claude path's session rows
                    # (``session_token_fields``) — the drift pin
                    # (test_index_summary_dict_shape_matches_claude_path)
                    # locks the two shapes together. From the cumulative
                    # session totals; no peak, which needs per-turn usage.
                    **_provider_session_token_fields(session_totals.get(session_key)),
                }
            )

        combined_name = f"combined_transcripts{suffix}.{ext}"
        if write_combined:
            # Any changed session in the project invalidates the combined page.
            if _wholesale_should_render(
                cache, combined_name, None, dest_dir, bool(modified_sources), theme
            ):
                combined_renderer = get_renderer(
                    output_format,
                    image_export_mode,
                    depth=depth,
                    compact=compact,
                    no_timestamps=no_timestamps,
                    no_recaps=no_recaps,
                    theme=theme,
                )
                combined_content = combined_renderer.generate(
                    combined_messages,
                    project_title,
                    output_dir=dest_dir,
                )
                assert combined_content is not None
                dest_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_text(dest_dir / combined_name, combined_content)
                if cache is not None:
                    cache.update_html_cache(combined_name, None, len(combined_messages))

        first_ts_all, last_ts_all = _entry_timestamp_range(combined_messages)
        project_summaries.append(
            {
                "name": project_dirname,
                "path": dest_dir,
                "html_file": f"{rel_dest}/{combined_name}",
                "html_variants": [],
                "jsonl_count": len(session_dicts),
                "message_count": len(combined_messages),
                "last_modified": last_modified,
                # Project-card token totals — the cumulative session totals
                # summed across the project's sessions (#296 deferral closed).
                # ``_sum_provider_token_totals`` keeps the dict shape-identical
                # to the Claude path (all four keys, cache_creation pinned 0 and
                # never displayed) so the drift pin's contract still holds.
                # Sibling of the cache-side override above and gated the same
                # way: with no cumulative seam this dict is all zeros, so fall
                # back to the per-message aggregate rather than zeroing the
                # card. Computed lazily — the fallback never runs for Codex.
                **(
                    project_token_totals
                    if has_provider_token_totals
                    else _project_token_totals_from_messages(combined_messages)
                ),
                "latest_timestamp": last_ts_all or "",
                "earliest_timestamp": first_ts_all or "",
                "working_directories": working_directories,
                "is_archived": False,
                "combined_suppressed": not write_combined,
                "sessions": session_dicts,
                "team_names": [],
            }
        )

    # The theme reaches the index too: it is rewritten on every run, so it
    # always matches the pages it links to.
    renderer = get_renderer(output_format, image_export_mode, theme=theme)
    # HTML/Markdown accept title/tree kwargs; JSON keeps a flat structured list
    # and accepts neither. Under --expand-paths (Obsidian mode) the index renders
    # as a nested folder tree mirroring the projected hierarchy; the provider
    # label titles the page for the right provider (not "Claude Code").
    index_kwargs: dict[str, Any] = {}
    if output_format in ("md", "markdown", "html"):
        index_kwargs["provider_label"] = provider_name.title()
        if expand_paths:
            index_kwargs["expand_paths_tree"] = True
        if show_temp_projects:
            index_kwargs["show_temp_projects"] = True
    index_content = renderer.generate_projects_index(
        project_summaries, from_date, to_date, **index_kwargs
    )
    assert index_content is not None
    index_path = output_root / get_index_filename(output_format)
    output_root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(index_path, index_content)

    if not silent:
        print(
            f"Processed {len(project_summaries)} {provider_name} project(s) "
            f"and created index at {index_path}"
        )
    return index_path


def _get_cleanup_period_days() -> Optional[int]:
    """Read cleanupPeriodDays from Claude Code settings.

    Checks ~/.claude/settings.json for the cleanupPeriodDays setting.

    Returns:
        The configured cleanup period in days, or None if not set/readable.
    """
    import json

    settings_path = Path.home() / ".claude" / "settings.json"
    if not settings_path.exists():
        return None

    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            settings = json.load(f)
        return settings.get("cleanupPeriodDays")
    except (json.JSONDecodeError, OSError):
        return None


def _print_archived_sessions_note(total_archived: int) -> None:
    """Print a note about archived sessions and how to restore them.

    Args:
        total_archived: Total number of archived sessions across all projects.
    """
    cleanup_days = _get_cleanup_period_days()
    cleanup_info = (
        f" (cleanupPeriodDays: {cleanup_days})"
        if cleanup_days is not None
        else " (cleanupPeriodDays: 30 default)"
    )

    print(
        f"\nNote: {total_archived} archived session(s) found{cleanup_info}.\n"
        "  These sessions were cached before their JSONL files were deleted.\n"
        "  To restore them or adjust cleanup settings, see:\n"
        "  https://github.com/daaain/claude-code-log/blob/main/docs/restoring-archived-sessions.md"
    )


@dataclass
class _ProjectPlan:
    """Work plan for one project, computed by the sequential planning pass.

    Splitting plan (staleness check) from execute (conversion) lets the
    execute phase run in a process pool: the plan carries everything the
    parent needs to report progress and build the index afterwards, while
    workers re-derive their own state from the project path alone.
    """

    project_dir: Path
    dest_dir: Path
    cache_manager: Optional["CacheManager"]
    output_path: Path
    needs_work: bool
    archived_count: int
    stats: GenerationStats
    source_bytes: int
    # Total message count from the cache row, None when the project has
    # no cache yet (first run). For a stale project it lags reality by
    # one run — fine for the hold-back comparison, which only needs
    # relative magnitudes. Message count predicts conversion cost far
    # better than bytes: see _holdback_plans.
    cached_message_count: Optional[int] = None
    error: Optional[str] = None
    # A date-filtered pass left this project alone: the window shows none
    # of its sessions (``window``).
    outside_window: bool = False
    # A date-filtered pass's view of this project, read before the pool.
    window: "Optional[_WindowView]" = None


# How big a project has to be before holding it out of the project pool
# can pay. Deliberately *not* the render pool's own floor, which is far
# lower: a project only just past that floor does fan out, but at the
# 1.2-1.6x measured for 3-4 page batches, well under the 2.5x
# `_fanned_speedup` promises at 8+ workers. Holding such a project back
# would serialize it after the pool for a win the table over-states,
# which is the expensive direction to be wrong in. 25,000 messages is
# where a lone fanned conversion actually reaches that table (2.7-3.2x
# measured) — the number this floor has always been in practice, kept
# here now that the pool floor has moved out from under it.
_MIN_MESSAGES_FOR_HOLDBACK = 25_000

# Bytes stand-in for _MIN_MESSAGES_FOR_HOLDBACK when the hold-back
# comparison has to rank plans by source bytes (a plan without a cache row
# has no message count). Real projects measure ~3-3.4KB of JSONL per
# message, so 75MB ≈ the 25k-message hold-back floor.
_MIN_SOURCE_BYTES_FOR_HOLDBACK = 75 * 1024 * 1024


def _fanned_speedup(workers: int) -> float:
    """Conservative wall-clock speedup of a lone fanned-out conversion.

    Deliberately under the measured single-project numbers (2.7-3.2x at
    8+ workers, 1.8-1.9x at 4, 1.4x at 2 — work/render-format-once.md):
    an over-estimate here makes ``_holdback_plans`` serialize projects
    that were better off pooled, which is the costly direction, while an
    under-estimate only forgoes part of a win.
    """
    if workers >= 8:
        return 2.5
    if workers >= 4:
        return 1.8
    if workers >= 2:
        return 1.3
    return 1.0


def _holdback_plans(
    plans: "List[_ProjectPlan]", *, job_budget: int, render_budget: int
) -> "List[_ProjectPlan]":
    """The stale projects to hold out of the pool and convert alone, in order.

    Greedy makespan comparison, largest project first: holding a project
    back pays ``fanned(largest)`` *after* the pool instead of hiding
    ``serial(largest)`` inside it, so hold while

        pool_wall(rest) + fanned(largest)  <  wall(pooling everything)

    with the pool wall approximated as ``max(largest member, total /
    workers)`` and the fanned time as serial cost over the conservative
    ``_fanned_speedup`` of the workers a lone conversion would actually
    get (memory-capped against the project's own bytes, so a machine that
    can't fan the project never holds it back). The loop stops at the
    first losing hold, which keeps every known pathology out by
    construction: level-sized projects pool (serializing them wastes the
    concurrency they already saturate), projects under
    ``_MIN_MESSAGES_FOR_HOLDBACK`` never hold (they fan out too weakly for
    the speedup table to be honest about them), and a core-bound pool that
    already dwarfs the largest project keeps it.

    Message count predicts conversion cost far better than bytes — the
    reference archive's 329MB/97k-message giant takes as long as its
    other seven projects combined while being only 1.08x the runner-up's
    *bytes* — so costs compare cached counts when every plan has one and
    fall back to bytes otherwise; mixing the two units in one ranking
    would make the comparison meaningless.

    This generalizes the earlier single-dominant-project hold-back (2x
    the runner-up): the 2x giant still holds, and shapes it missed — a
    large project bounding a pool of small ones without being 2x a level
    twin — now hold too, one at a time, while the numbers keep working.
    """
    if len(plans) < 2 or job_budget <= 1 or render_budget <= 1:
        return []
    if all(plan.cached_message_count for plan in plans):
        eligible_floor = _MIN_MESSAGES_FOR_HOLDBACK

        def cost(plan: "_ProjectPlan") -> int:
            return plan.cached_message_count or 0
    else:
        eligible_floor = _MIN_SOURCE_BYTES_FOR_HOLDBACK

        def cost(plan: "_ProjectPlan") -> int:
            return plan.source_bytes

    remaining = sorted(plans, key=cost, reverse=True)
    held: "List[_ProjectPlan]" = []
    while len(remaining) >= 2:
        largest, rest = remaining[0], remaining[1:]
        if cost(largest) < eligible_floor:
            break
        workers_alone = min(
            render_budget,
            job_budget,
            memory_capped_workers(min(render_budget, job_budget), largest.source_bytes),
        )
        speedup = _fanned_speedup(workers_alone)
        if speedup <= 1.0:
            break
        wall_pool_all = max(
            cost(largest),
            sum(cost(p) for p in remaining) / min(job_budget, len(remaining)),
        )
        wall_pool_rest = max(
            cost(rest[0]),
            sum(cost(p) for p in rest) / min(job_budget, len(rest)),
        )
        if wall_pool_rest + cost(largest) / speedup < wall_pool_all:
            held.append(largest)
            remaining = rest
        else:
            break
    return held


def _window_project_summary(
    plan: _ProjectPlan,
    view: _WindowView,
    *,
    rel_dest: str,
    variant: str,
    combined_ext: str,
    write_combined: bool,
) -> Dict[str, Any]:
    """A project's card on a window view's master index.

    The same shape as the full view's card, with the window's totals and
    sessions.
    """
    jsonl_files = trunk_jsonl_files(plan.project_dir)
    aggregates = view.aggregates
    plan.stats.sessions_total = len(view.sessions)
    return {
        "name": plan.project_dir.name,
        "path": plan.project_dir,
        "html_file": f"{rel_dest}/{plan.output_path.name}",
        "jsonl_count": len(jsonl_files),
        "message_count": aggregates["total_message_count"],
        "last_modified": (
            max(f.stat().st_mtime for f in jsonl_files) if jsonl_files else 0.0
        ),
        "total_input_tokens": aggregates["total_input_tokens"],
        "total_output_tokens": aggregates["total_output_tokens"],
        "total_cache_creation_tokens": aggregates["total_cache_creation_tokens"],
        "total_cache_read_tokens": aggregates["total_cache_read_tokens"],
        "latest_timestamp": aggregates["latest_timestamp"],
        "earliest_timestamp": aggregates["earliest_timestamp"],
        "working_directories": (
            plan.cache_manager.get_working_directories() if plan.cache_manager else []
        ),
        "is_archived": False,
        "combined_suppressed": not write_combined,
        "sessions": [
            {
                **{k: v for k, v in session.items() if k != "team_name"},
                "file": f"{rel_dest}/session-{session['id']}{variant}.{combined_ext}",
            }
            for session in view.sessions
        ],
        "team_names": sorted({s["team_name"] for s in view.sessions if s["team_name"]}),
    }


def _window_view_files(
    plans: List[_ProjectPlan],
    *,
    index_root: Path,
    output_format: str,
    combined_name: str,
    session_suffix: str,
    write_combined: bool,
    generate_individual_sessions: bool,
) -> Iterator[Path]:
    """Every page a date-filtered pass over ``plans`` writes, index first.

    The rendered pages only: the vendored ``assets/`` and referenced
    images are the same bytes in any view, so writing over them loses
    nothing. A session page is ``session-<id><session_suffix>``.
    """
    from .recent import RECENT_DATA, RECENT_PAGE

    yield index_root / get_index_filename(output_format)
    if output_format == "html":
        yield index_root / "search.html"
        yield index_root / RECENT_PAGE
        yield index_root / RECENT_DATA
    for plan in plans:
        if write_combined:
            yield plan.dest_dir / combined_name
        if generate_individual_sessions and plan.window is not None:
            for sid in sorted(plan.window.session_ids):
                yield plan.dest_dir / session_file_name(sid, session_suffix)


def _plan_project(
    project_dir: Path,
    *,
    use_cache: bool,
    library_version: str,
    variant: str,
    combined_ext: str,
    combined_name: str,
    output_dir: Optional[Path],
    expand_paths: bool,
    filter_path: Optional[str],
    write_combined: bool,
    page_size: int,
    theme: str = DEFAULT_THEME,
    generate_individual_sessions: bool = True,
) -> Optional[_ProjectPlan]:
    """Resolve destination and staleness for one project (no rendering).

    Returns None when ``--filter-path`` excludes the project. Runs in
    the parent before any pool worker starts, which also guarantees the
    shared cache DB's schema/migrations and this project's row exist
    before concurrent workers touch the DB.

    A date-filtered pass decides which projects to convert afterwards,
    from what the window shows (``_process_projects_hierarchy``'s window
    phase), so the staleness found here does not decide it.
    """
    from .utils import project_destination

    plan_start = time.monotonic()
    stats = GenerationStats()
    cache_manager: Optional[CacheManager] = None
    if use_cache:
        try:
            cache_manager = CacheManager(project_dir, library_version)
        except Exception as e:
            stats.add_warning(f"Failed to initialize cache: {e}")

    # Per-project destination (#151). When `output_dir` /
    # `expand_paths` / `filter_path` are unset this returns
    # `project_dir` (legacy in-place behaviour). When the
    # filter excludes this project, returns None.
    cached_working_dirs: Optional[list[str]] = None
    if cache_manager is not None:
        try:
            cached_working_dirs = cache_manager.get_working_directories()
        except Exception:
            cached_working_dirs = None
    dest_dir = project_destination(
        project_dir,
        output_dir=output_dir,
        expand_paths=expand_paths,
        filter_path=filter_path,
        cached_working_directories=cached_working_dirs,
    )
    if dest_dir is None:
        return None

    # Fast staleness check (mtime comparison only). Exclude agent
    # files - they are loaded via session references, not directly.
    jsonl_files = trunk_jsonl_files(project_dir)
    # Valid session IDs are from existing JSONL files (file stem = session ID)
    valid_session_ids = {f.stem for f in jsonl_files}
    modified_files = (
        cache_manager.get_modified_files(jsonl_files) if cache_manager else []
    )
    # Pass valid_session_ids to skip archived sessions (JSONL
    # deleted). The variant/ext/output_dir must mirror what
    # _generate_individual_session_files writes, or every
    # session reads as "not_cached" and the project takes the
    # slow path on every run.
    stale_sessions = (
        cache_manager.get_stale_sessions(
            valid_session_ids,
            variant=variant,
            ext=combined_ext,
            output_dir=dest_dir,
            combined_linked=combined_link_available(
                dest_dir, variant, combined_ext, write_combined
            ),
            theme=theme,
        )
        if cache_manager
        else []
    )
    # Count archived sessions (cached but JSONL deleted)
    archived_count = (
        cache_manager.get_archived_session_count(valid_session_ids)
        if cache_manager
        else 0
    )
    output_path = dest_dir / combined_name
    # Check combined_stale using the appropriate cache:
    # - Paginated projects store data in html_pages table (via save_page_cache)
    # - Non-paginated projects store data in html_cache table (via update_html_cache)
    if cache_manager is not None:
        existing_page_count = cache_manager.get_page_count(variant)
        if existing_page_count > 0:
            # Paginated project: check page 1 staleness for the
            # current --format/--detail/--compact variant, resolving
            # the page file against dest_dir (--output) like the
            # non-paginated branch below.
            combined_stale = cache_manager.is_page_stale(
                1, page_size, variant, output_dir=dest_dir, theme=theme
            )[0]
        else:
            # Non-paginated project: check html_cache for the
            # variant-specific filename (e.g.
            # `combined_transcripts.low.compact.md`), not the
            # default `combined_transcripts.html`.
            combined_stale = cache_manager.is_transcript_stale(
                output_path.name, None, output_dir=dest_dir, theme=theme
            )[0]
    else:
        combined_stale = True

    # A populated project whose cached total is zero is a cache to
    # refresh in full, as `ensure_fresh_cache` reads it (migration 016
    # zeroes a project whose derived rows may predate its entries, to
    # keep 015's heal); without this, a run that writes no combined
    # output would never reach that refresh, since no file is modified
    # and no session stale, and the index would count it at zero.
    unrefreshed = (
        cache_manager is not None
        and bool(jsonl_files)
        and cache_manager.cached_message_total() == 0
    )

    # Determine if we need to do any work. With
    # `write_combined=False`, the combined-transcript file
    # isn't produced — its staleness / on-disk presence is
    # irrelevant; only modified sources / stale per-session
    # files matter.
    if write_combined:
        needs_work = (
            bool(modified_files)
            or bool(stale_sessions)
            or combined_stale
            or unrefreshed
            or not output_path.exists()
        )
    else:
        # A combined output left by another version or theme is rewritten
        # even here (convert_jsonl_to promotes the run; see
        # combined_output_outdated).
        needs_work = (
            bool(modified_files)
            or bool(stale_sessions)
            or unrefreshed
            or (cache_manager is None and generate_individual_sessions)
            or (
                generate_individual_sessions
                and combined_output_outdated(dest_dir, variant, combined_ext, theme)
            )
        )

    if needs_work:
        stats.files_updated = len(modified_files) if modified_files else 0
        stats.files_loaded_from_cache = len(jsonl_files) - stats.files_updated
        stats.sessions_regenerated = len(stale_sessions)
    else:
        # Fast path: nothing to do, just collect stats for index
        stats.files_loaded_from_cache = len(jsonl_files)
    stats.total_time = time.monotonic() - plan_start

    cached_message_count: Optional[int] = None
    if cache_manager is not None:
        try:
            cache_stats = cache_manager.get_cache_stats()
            if cache_stats.get("cache_enabled"):
                cached_message_count = cache_stats["total_cached_messages"]
        except Exception:
            cached_message_count = None

    return _ProjectPlan(
        project_dir=project_dir,
        dest_dir=dest_dir,
        cache_manager=cache_manager,
        output_path=output_path,
        needs_work=needs_work,
        archived_count=archived_count,
        stats=stats,
        source_bytes=resident_bytes(
            jsonl_files,
            cache_manager.image_bytes_by_file() if cache_manager is not None else {},
        ),
        cached_message_count=cached_message_count,
    )


def _init_project_worker(turns: Optional[WriteTurns]) -> None:
    """The project pool's initializer: the pass-wide write queue, and no
    search-index work under the write lock (the parent catches up once
    the pool has exited — `catch_up_search_index`)."""
    from .search import defer_index_maintenance

    install_write_turns(turns)
    defer_index_maintenance()


def sweep_project_images(
    input_path: Path,
    output_root: Optional[Path],
    format: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> int:
    """After a project's conversion, remove the images no page shows.

    Once per library version per output directory
    (``image_export.sweep_images_once``): the conversion after an upgrade,
    whose re-rendered pages may no longer reference a previous encoder's
    files. A date window writes a partial view, so it never sweeps; nor
    does a single transcript, whose page shares its directory with others.
    Never raises: a sweep is housekeeping, not part of the conversion.
    """
    from .image_export import sweep_images_once

    if format not in ("html", "md", "markdown") or from_date or to_date:
        return 0
    try:
        if not input_path.is_dir():
            return 0
        return sweep_images_once(output_root or input_path, get_library_version())
    except Exception:  # noqa: BLE001 - housekeeping must not fail a run
        return 0


def _sweep_after(worker_args: Dict[str, Any]) -> None:
    """``sweep_project_images`` for a ``_conversion_kwargs`` argument set."""
    sweep_project_images(
        worker_args["input_path"],
        worker_args.get("output_root"),
        worker_args["format"],
        worker_args.get("from_date"),
        worker_args.get("to_date"),
    )


def _convert_project_worker(
    worker_args: Dict[str, Any],
) -> "tuple[str, float, Optional[str], bool]":
    """Convert one project inside a pool worker process.

    ``worker_args`` is a complete keyword-argument set for
    ``convert_jsonl_to``, built by the parent's ``_conversion_kwargs``
    (which is also what the inline path calls with) — so this function
    holds no knowledge of that signature and cannot fall behind it.

    Module-level, with dict-of-picklables in and primitives out, so it
    works under the ``spawn`` start method. Failures are returned as a
    formatted traceback instead of raised so the parent can attribute
    them to the right project and keep processing the rest. The last
    element says whether the failure was lock contention on the cache
    database, which the parent retries rather than reports.
    """
    start = time.monotonic()
    error: Optional[str] = None
    busy = False
    try:
        convert_jsonl_to(**worker_args)
    except Exception as exc:
        error = traceback.format_exc()
        busy = is_busy_database_error(exc)
    else:
        _sweep_after(worker_args)
    return (str(worker_args["input_path"]), time.monotonic() - start, error, busy)


def process_projects_hierarchy(
    projects_path: Path,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    use_cache: bool = True,
    generate_individual_sessions: bool = True,
    output_format: str = "html",
    image_export_mode: Optional[str] = None,
    silent: bool = True,
    page_size: int = 2000,
    depth: RenderingDepth = DEFAULT_DEPTH,
    compact: bool = False,
    output_dir: Optional[Path] = None,
    expand_paths: bool = False,
    filter_path: Optional[str] = None,
    write_combined: bool = True,
    no_timestamps: bool = False,
    no_recaps: bool = False,
    theme: str = DEFAULT_THEME,
    jobs: Optional[int] = None,
    entry_store: "Optional[ParsedEntryStore]" = None,
    failed_projects: Optional[List[str]] = None,
    force: bool = False,
    show_temp_projects: bool = False,
    recent_memo: "Optional[RecentMemo]" = None,
    only_projects: Optional[Collection[Path]] = None,
) -> Path:
    """Process the entire ~/.claude/projects/ hierarchy and create linked output files.

    Holds one cache connection for the whole pass (``connection_lease``):
    the pass plans every project before converting any, and each plan is
    ~11 short queries — on a 332-project archive that used to be 3,658
    connection open/close cycles, ~90 s of a 96 s no-change pass on
    Windows. See the lease's module comment in ``cache.py`` for the
    mechanism. The lease is released when this returns, so no handle
    outlives the pass. Everything else is documented on the body.

    A project that fails is reported and the pass goes on. Pass a list as
    ``failed_projects`` to have the name of each such project appended to
    it, so a caller can tell a complete pass from one that lost projects
    (the CLI exits non-zero on the latter).

    ``recent_memo`` carries the recent page's session summaries from one
    pass to the next (``recent.RecentMemo``): ``watch --all-projects``
    owns one, so a tick re-reads only the recent sessions that changed.

    ``only_projects`` scopes the pass to those project directories and
    stops before the archive-wide work: the watch tick's entry point. See
    the note on ``_process_projects_hierarchy``.
    """
    from .pass_lock import pass_lock
    from .search import deferred_index_maintenance

    # One pass at a time per cache file (see `pass_lock`): a second pass,
    # or a `serve --watch` tick beside a CLI run, waits here instead of
    # competing for the write lock with a queue of its own. Taken before
    # the lease and the WAL trim, released after the index catch-up and
    # the checkpoint below, so the waiting pass never contends with the
    # serial catch-up and starts on a current index and a reset log.
    lock = (
        pass_lock(get_cache_db_path(projects_path))
        if use_cache
        else contextlib.nullcontext()
    )
    lease = (
        connection_lease(get_cache_db_path(projects_path))
        if use_cache
        else contextlib.nullcontext()
    )
    with lock, lease:
        if use_cache:
            # Inside the lease, so the connection that recovers the log
            # is the one the pass then keeps.
            trim_oversized_wal(get_cache_db_path(projects_path))
            # A refresh killed mid-parse leaves its spool behind (nothing
            # else does); under the pass lock, those of dead processes go.
            from .refresh_spool import sweep_orphan_spools

            sweep_orphan_spools(get_cache_db_path(projects_path))
        # No entry write of this pass re-indexes its file for search —
        # not in the pool (its initializer defers too) and not inline
        # here: that is tokenising under the database's single write
        # lock. The pass catches the index up once, below.
        with deferred_index_maintenance():
            result = _process_projects_hierarchy(
                projects_path=projects_path,
                from_date=from_date,
                to_date=to_date,
                use_cache=use_cache,
                generate_individual_sessions=generate_individual_sessions,
                output_format=output_format,
                image_export_mode=image_export_mode,
                silent=silent,
                page_size=page_size,
                depth=depth,
                compact=compact,
                output_dir=output_dir,
                expand_paths=expand_paths,
                filter_path=filter_path,
                write_combined=write_combined,
                no_timestamps=no_timestamps,
                no_recaps=no_recaps,
                theme=theme,
                jobs=jobs,
                entry_store=entry_store,
                failed_projects=failed_projects,
                force=force,
                show_temp_projects=show_temp_projects,
                recent_memo=recent_memo,
                only_projects=only_projects,
            )
        # A scoped pass leaves the archive-wide housekeeping (search-index
        # catch-up, image sweep, compaction, the WAL reset) to the next
        # full pass, as it leaves the index: a watch runs one every few
        # minutes (watch.ScopedArchiveTicks).
        if use_cache and only_projects is None:
            # The pass's workers have all exited: the files they rewrote
            # are re-indexed for search now, serially, with no sibling
            # waiting on the lock — and then the WAL can be reset, see
            # `checkpoint_wal` (issue #332). The catch-up reports its own
            # failures; the `finally` is for whatever it did not foresee,
            # so the checkpoint is never the casualty of the index.
            db_path = get_cache_db_path(projects_path)
            try:
                catch_up_search_index(db_path)
                sweep_image_blobs(db_path)
                reclaimed = compact_cache(db_path)
                if reclaimed and not silent:
                    print(f"Compacted the cache by {reclaimed / 1e6:.0f} MB")
            finally:
                checkpoint_wal(db_path)
        return result


def _write_recent_page(
    index_dir: Path,
    projects_path: Path,
    project_summaries: List[Dict[str, Any]],
    theme: str,
    session_pages: bool = True,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    show_temp_projects: bool = False,
    memo: "Optional[RecentMemo]" = None,
) -> None:
    """Write ``recent.html`` and its ``recent-data.js`` next to the index.

    The page lists recently active sessions across every project and
    refreshes itself from ``recent-data.js`` (see ``recent.py``). Session
    links come from the index's own per-session ``file`` entries, so they
    follow ``--output`` / ``--expand-paths`` / variant filenames exactly
    as the index does. Without ``session_pages`` (``--combined only``)
    there are none: the index names each session's file all the same,
    but nothing writes it. Under a date window the page lists the
    window's sessions, those of the index's cards, each with the window's
    part of it, and names the window. Sessions run in a temp dir are left
    out unless ``show_temp_projects``, as the index folds their projects.
    ``memo`` keeps unchanged sessions' summaries between passes; a date
    window's summaries hold only the window's part, so it is left alone
    under one. A failure here must never fail the conversion: the page is a
    convenience next to the index, not part of it.
    """
    from .recent import (
        RECENT_DATA,
        RECENT_PAGE,
        RecentWindow,
        build_recent_payload,
        recent_data_js,
    )

    links: Dict[str, str] = {}
    for summary in project_summaries if session_pages else []:
        for session in summary.get("sessions", []):
            if session.get("id") and session.get("file"):
                links[str(session["id"])] = relative_href(str(session["file"]))
    label = date_window_label(from_date, to_date)
    try:
        from .html.renderer import generate_recent_html

        window = (
            RecentWindow(
                label=label,
                sessions={
                    (str(Path(summary["path"])), str(session["id"])): session
                    for summary in project_summaries
                    for session in summary.get("sessions", [])
                },
                keep=lambda entries: filter_messages_by_date(
                    entries, from_date, to_date
                ),
            )
            if label
            else None
        )
        payload = build_recent_payload(
            projects_path,
            href_for=lambda _project, sid: links.get(sid),
            window=window,
            show_temp_projects=show_temp_projects,
            memo=memo if window is None else None,
        )
        atomic_write_text(index_dir / RECENT_DATA, recent_data_js(payload))
        atomic_write_text(index_dir / RECENT_PAGE, generate_recent_html(theme, label))
    except Exception as exc:  # pragma: no cover - defensive
        print(f"Warning: could not write {RECENT_PAGE}: {exc}")


def _untouched_projects_line(
    *, cached: int, outside_window: int, seconds: float
) -> Optional[str]:
    """The one progress line for the projects a pass had nothing to do for.

    ``cached`` projects were current; ``outside_window`` ones had no
    messages in a date-filtered run's window. None when there are neither.
    """

    def projects(n: int) -> str:
        return f"{n} project{'' if n == 1 else 's'}"

    parts: List[str] = []
    if cached:
        parts.append(f"{projects(cached)} cached")
    if outside_window:
        # "3 projects cached, 2 with no ..." -- the noun is said once.
        count = str(outside_window) if cached else projects(outside_window)
        parts.append(f"{count} with no messages in the window")
    if not parts:
        return None
    return f"  {', '.join(parts)} ({seconds:.1f}s)"


def _process_projects_hierarchy(
    projects_path: Path,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    use_cache: bool = True,
    generate_individual_sessions: bool = True,
    output_format: str = "html",
    image_export_mode: Optional[str] = None,
    silent: bool = True,
    page_size: int = 2000,
    depth: RenderingDepth = DEFAULT_DEPTH,
    compact: bool = False,
    output_dir: Optional[Path] = None,
    expand_paths: bool = False,
    filter_path: Optional[str] = None,
    write_combined: bool = True,
    no_timestamps: bool = False,
    no_recaps: bool = False,
    theme: str = DEFAULT_THEME,
    jobs: Optional[int] = None,
    entry_store: "Optional[ParsedEntryStore]" = None,
    failed_projects: Optional[List[str]] = None,
    force: bool = False,
    show_temp_projects: bool = False,
    recent_memo: "Optional[RecentMemo]" = None,
    only_projects: Optional[Collection[Path]] = None,
) -> Path:
    """Process the entire ~/.claude/projects/ hierarchy and create linked output files.

    Args:
        projects_path: Path to the projects directory
        from_date: Optional date filter start
        to_date: Optional date filter end
        use_cache: Whether to use SQLite cache
        generate_individual_sessions: Whether to generate per-session HTML files
        output_format: Output format (html, md, markdown)
        image_export_mode: Image export mode for markdown
        silent: If True, suppress verbose per-file logging (show summary only)
        page_size: Maximum messages per page for combined transcript pagination
        output_dir: Optional destination root for projected outputs (#151).
            When None, outputs land under each source ``project_dir`` as
            before (legacy in-place behaviour).
        expand_paths: When True (and ``output_dir`` is set), expand each
            project's flat encoded dir name to its real on-disk path
            under ``output_dir``.
        filter_path: When set, restrict to projects matching the prefix.
            See ``utils.project_destination`` for the matching semantics.
        jobs: Worker processes for the per-project conversion phase.
            ``None`` (default) uses the CPU count; ``1`` processes
            projects inline in this process (historical behaviour).
            Parallel workers run silent — the parent prints one
            progress line per project as results arrive. Peak memory
            scales with roughly ``jobs ×`` the largest stale project,
            so lower it on memory-constrained machines.
        theme: HTML theme (see ``convert_jsonl_to``). The theme shares
            filenames with every other theme, so it reaches the per-project
            staleness plan (``_plan_project``) as well as the conversion.
        only_projects: When set, convert just these project directories
            (matched by name against ``projects_path``'s children) and
            **stop before phase 3**. This is the watch tick's entry point:
            everything about how a project converts (plan, destination,
            search link, lease) is exactly the full pass's, but phase 3
            aggregates every project so the index, search and recent
            pages can be rewritten, and that is O(archive) work a tick
            scoped to what changed has no use for. The pages on disk keep
            serving until a full pass refreshes them; the caller refreshes
            the recent page's data itself. A named project that has
            vanished or has no transcripts is skipped rather than raising:
            a watch tick must survive a deleted project.
        failed_projects: When given, the names of the projects that failed
            are appended to it (see ``process_projects_hierarchy``).
        force: With a date window, write over the view's files that
            already exist at the destination; without it the pass raises
            ``WindowOutputExists`` before writing anything when one does.
            Nothing is removed either way.
        show_temp_projects: List projects worked on only from temp dirs
            with the rest on the index, and their sessions on the recent
            page, instead of folding them into one index group and leaving
            them off the recent page. Every project is still converted.

    With a date window the pass writes a view of it: the master index
    lists the projects with a session in the window (``window_session_ids``),
    with the window's totals, and each such project's combined page and
    the window's session pages. Archived projects, which have no source
    to render a window from, are left out.
    """
    import time

    start_time = time.monotonic()

    if not projects_path.exists():
        raise FileNotFoundError(f"Projects path not found: {projects_path}")

    # Find all project directories (those with JSONL files). A scoped pass
    # goes straight to the named projects: the watcher already knows which
    # changed, so listing every project directory and its transcripts is
    # the O(archive) work it exists to skip. Matched by name, since the
    # callers hand back children of `projects_path`
    # (`watch.changed_project_dirs`); one that vanished is skipped.
    candidates = (
        sorted(projects_path / p.name for p in only_projects)
        if only_projects is not None
        else projects_path.iterdir()
    )
    project_dirs: list[Path] = [
        child for child in candidates if child.is_dir() and any(child.glob("*.jsonl"))
    ]

    # Find archived projects (projects in cache but without JSONL files).
    # A scoped pass skips them: they have no source files, so they cannot
    # be what changed, and finding them reads every cached project.
    archived_project_dirs: list[Path] = []
    if use_cache and only_projects is None:
        cached_projects = get_all_cached_projects(projects_path)
        active_project_paths = {str(p) for p in project_dirs}
        for project_path_str, is_archived in cached_projects:
            if is_archived and project_path_str not in active_project_paths:
                archived_project_dirs.append(Path(project_path_str))

    if not project_dirs and not archived_project_dirs:
        if only_projects is not None:
            # Every named project vanished (or lost its transcripts)
            # between the change being seen and this pass: a no-op.
            root = output_dir if output_dir is not None else projects_path
            return root / get_index_filename(output_format)
        raise FileNotFoundError(
            f"No project directories with JSONL files found in {projects_path}"
        )

    # Get library version for cache management
    library_version = get_library_version()

    # Process each project directory
    project_summaries: list[dict[str, Any]] = []

    # Aggregated stats
    total_projects = len(project_dirs)
    projects_with_updates = 0
    total_sessions = 0
    total_archived = 0

    # Per-project stats for summary output
    project_stats: List[tuple[str, GenerationStats]] = []

    # `--filter-path` selection happens at the top of the loop
    # (#151). Resolve once per project — using the cache when
    # populated, else a quick JSONL peek — so `_collect_project_sessions`
    # / cache rebuilds are skipped for filtered-out projects entirely.
    from .utils import project_destination, variant_suffix as _variant_suffix

    # Combined-transcript filename. `convert_jsonl_to` writes
    # `combined_transcripts{variant}.{ext}` (e.g.
    # `combined_transcripts.low.compact.md`); the cache lookup keys,
    # `output_path` existence check, and `html_file` index entries
    # all need to use the same name. Hard-coding "combined_transcripts.html"
    # would make non-default --format / --detail / --compact
    # combinations cache-miss forever and link to the wrong file.
    variant = _variant_suffix(depth, compact, output_format, no_timestamps, no_recaps)
    theme = output_theme(output_format, theme)
    combined_ext = get_file_extension(output_format)
    combined_name = f"combined_transcripts{variant}.{combined_ext}"

    # Index page lives at the root of whatever output destination we
    # use (either `--output` if set, or the legacy in-place projects
    # tree). Per-project `html_file` entries are relative to this root.
    index_root = output_dir if output_dir is not None else projects_path

    def _rel_to_index(p: Path) -> str:
        """Posix-form path of `p` relative to the index root.

        Returned as a forward-slash string so downstream f-strings
        (`f"{rel_dest}/..."`) embed cleanly in Markdown links and
        HTML hrefs on Windows too — `str(Path("home/joe"))` is
        `home\\joe` there, which broke the Markdown bullet-tree
        index that splits on `/`.

        The `relative_to` fallback is a paranoia rail: every
        ``project_destination`` shape produces a ``dest_dir`` that
        lives under ``index_root`` (legacy → ``projects_path``;
        ``--output`` modes → ``output_dir``)."""
        try:
            rel = p.relative_to(index_root)
        except ValueError:
            rel = p
        return rel.as_posix()

    def _archive_search_link(plan: "_ProjectPlan") -> Optional[str]:
        """Href from a project's output dir back up to `search.html`.

        The search page is written next to the index (below), so the link is
        the inverse of `_rel_to_index` — usually `../search.html`, but
        `--expand-paths` puts projects several levels down. HTML only: no
        other format has a page to link from.

        Pre-selects the project the reader came from: the source directory
        name is exactly the slug the search API keys projects by (both are
        the basename of the project path the cache stores).
        """
        if output_format != "html":
            return None
        try:
            up = Path(os.path.relpath(index_root, plan.dest_dir))
        except ValueError:
            # Different drives on Windows: no relative path exists.
            return None
        return (up / "search.html").as_posix() + (
            "?project=" + quote(plan.project_dir.name)
        )

    # ---- Phase 1 (plan): sequential, cheap staleness/destination pass.
    # Runs in the parent so the shared cache DB's schema/migrations and
    # every project row exist before any pool worker opens the DB.
    plans: list[_ProjectPlan] = []
    window = (
        parse_date_bounds(from_date, to_date)
        if from_date is not None or to_date is not None
        else None
    )
    for project_dir in sorted(project_dirs):
        try:
            plan = _plan_project(
                project_dir,
                use_cache=use_cache,
                library_version=library_version,
                variant=variant,
                combined_ext=combined_ext,
                combined_name=combined_name,
                output_dir=output_dir,
                expand_paths=expand_paths,
                filter_path=filter_path,
                write_combined=write_combined,
                page_size=page_size,
                theme=theme,
                generate_individual_sessions=generate_individual_sessions,
            )
        except Exception as e:
            stats = GenerationStats()
            stats.add_error(str(e))
            project_stats.append((project_dir.name, stats))
            print(
                f"Warning: Failed to process {project_dir}: {e}\n"
                f"{traceback.format_exc()}"
            )
            continue
        if plan is None:
            # Filter-out: don't process this project at all.
            if not silent:
                print(f"  {project_dir.name}: skipped (filter)")
            continue
        total_archived += plan.archived_count
        plans.append(plan)

    def _archived_suffix(plan: _ProjectPlan) -> str:
        return f", {plan.archived_count} archived" if plan.archived_count > 0 else ""

    def _print_project_done(plan: _ProjectPlan, elapsed: float) -> None:
        plan.stats.total_time = elapsed
        progress_parts: List[str] = []
        if plan.stats.files_updated > 0:
            progress_parts.append(f"{plan.stats.files_updated} files updated")
        if plan.stats.sessions_regenerated > 0:
            progress_parts.append(f"{plan.stats.sessions_regenerated} sessions")
        progress_detail = ", ".join(progress_parts) if progress_parts else "regenerated"
        print(
            f"  {plan.project_dir.name}: {progress_detail}{_archived_suffix(plan)} ({elapsed:.1f}s)"
        )

    def _print_project_failed(plan: _ProjectPlan, error: str) -> None:
        plan.error = error
        last_line = error.strip().splitlines()[-1] if error.strip() else error
        plan.stats.add_error(last_line)
        print(f"Warning: Failed to process {plan.project_dir}:\n{error}")

    # ---- Phase 1w (window): what the window shows, before any output is
    # written. The session rows describe the files only once refreshed, so
    # each project's cache is refreshed here, in the parent and one project
    # at a time (unfiltered, as the conversion would; the conversion then
    # finds it fresh). The view's files are then checked at the
    # destination, all of them, before the first is written.
    if window is not None:
        for plan in plans:
            try:
                ensure_fresh_cache_detailed(
                    plan.project_dir, plan.cache_manager, silent=True
                )
                plan.window = _project_window_view(
                    plan.project_dir, plan.cache_manager, from_date, to_date
                )
            except Exception:
                _print_project_failed(plan, traceback.format_exc())
                continue
            plan.needs_work = plan.window.shown
            plan.outside_window = not plan.window.shown
            # The session pages it writes: the window's, not the stale ones.
            plan.stats.sessions_regenerated = (
                len(plan.window.session_ids) if generate_individual_sessions else 0
            )
        if not force:
            existing = _first_existing(
                _window_view_files(
                    [p for p in plans if p.error is None and not p.outside_window],
                    index_root=index_root,
                    output_format=output_format,
                    combined_name=combined_name,
                    session_suffix=f"{variant}.{combined_ext}",
                    write_combined=write_combined,
                    generate_individual_sessions=generate_individual_sessions,
                )
            )
            if existing is not None:
                raise WindowOutputExists(existing)

    to_convert = [p for p in plans if p.needs_work and p.error is None]
    projects_with_updates = sum(1 for p in to_convert if p.stats.files_updated > 0)

    # Projects with nothing to do are rolled up into one line, reported
    # first; regenerated projects follow, named, as they finish. On a real
    # archive nearly every project is untouched on a given run, and a
    # `watch --all-projects` printed the whole list on every tick.
    untouched = [p for p in plans if not p.needs_work and p.error is None]
    rollup = _untouched_projects_line(
        cached=sum(1 for p in untouched if not p.outside_window),
        outside_window=sum(1 for p in untouched if p.outside_window),
        seconds=sum(p.stats.total_time for p in untouched),
    )
    if rollup is not None:
        print(rollup)

    # ---- Phase 2 (execute): (re)generate stale projects. Rendering is
    # CPU-bound pure Python and projects are independent — each
    # conversion touches only its own project dir and its own rows in
    # the (WAL-mode) cache DB — so stale projects fan out over a
    # process pool. `jobs=1` keeps the historical inline path.
    job_budget = jobs if jobs is not None and jobs > 0 else (os.cpu_count() or 1)
    render_budget = resolve_render_jobs(None)

    # Projects that would bound the pool's wall clock are held out of it
    # and converted afterwards, one at a time, each with the whole render
    # budget. Measured on the reference archive, the full-rebuild wall is
    # within 8% of "how long does the biggest project take", while the
    # static split below grants that project the same share as everything
    # else; a fanned single project runs ~2.5-3x its serial time, so the
    # wall becomes pool(rest) + Σ fanned(held) instead of serial(giant).
    # `_holdback_plans` runs the makespan comparison per candidate and
    # stops at the first losing hold. Only when a pool will actually run
    # and the fan-out is on — with either off, ordering changes nothing
    # and the historical path stays.
    holdbacks = (
        _holdback_plans(to_convert, job_budget=job_budget, render_budget=render_budget)
        if job_budget > 1 and render_budget > 1 and len(to_convert) >= 2
        else []
    )
    held_ids = {id(plan) for plan in holdbacks}
    pooled = [plan for plan in to_convert if id(plan) not in held_ids]
    resolved_jobs = max(1, min(job_budget, len(pooled)))

    # Spare capacity goes to each project's *own* render fan-out (on by
    # default — see `render_pool.resolve_render_jobs`; a project worker
    # with no spare capacity renders inline). `--jobs` only caps that
    # fan-out, so the two pool levels together can't oversubscribe.
    #
    # With fewer stale projects than workers — the shape of every
    # incremental run — the project pool alone leaves most cores idle,
    # because a single project's conversion is single-threaded. Dividing the
    # budget gives one stale project the whole machine and many stale
    # projects the historical one-worker-each.
    #
    # The hold-back above covers the tails a makespan comparison can
    # see (projects that bound the pool and repay a lone fan-out); the
    # split among what stays pooled is still static (a finished small
    # project's share isn't handed back), and making it dynamic needs a
    # single flat pool over render units rather than two nested levels.
    #
    # Memory can bind before cores do. Every *project* worker holds its
    # project's whole master list (~4.5x its transcript bytes on disk with
    # the fragment store); render workers hold only their in-flight unit's
    # slice, but the footprint is still the *product* of the two levels.
    # Left unchecked that is how an `auto` run on a large archive takes a
    # machine into swap and wedges it. Size the render share against the
    # largest stale project, divided across the project workers that will
    # be resident at the same time; each worker re-checks against its own
    # project before actually starting a pool.
    per_project_render_jobs = 1
    if render_budget > 1 and pooled:
        per_project_render_jobs = max(
            1,
            min(
                render_budget,
                job_budget // max(1, len(pooled)),
                memory_capped_workers(
                    render_budget,
                    max(plan.source_bytes for plan in pooled),
                    concurrent_projects=resolved_jobs,
                ),
            ),
        )

    def _conversion_kwargs(
        plan: _ProjectPlan, *, silent: bool, render_jobs: int
    ) -> Dict[str, Any]:
        """The full argument set for converting one project.

        Both execution paths build their call from this: the inline one
        applies it directly, the pool ships the same dict to
        `_convert_project_worker`, which applies it there. Everything in
        it is picklable, which is what lets the pool send it unchanged.

        Written once because it used to be written three times — the
        inline call, the `pool.submit` payload, and the worker's
        unpacking of that payload — so a new `convert_jsonl_to`
        parameter had to be added in all three or pooled projects would
        silently convert differently from inline ones.
        """
        return {
            "format": output_format,
            "input_path": plan.project_dir,
            "output_path": None,
            "from_date": from_date,
            "to_date": to_date,
            "generate_individual_sessions": generate_individual_sessions,
            "use_cache": use_cache,
            "silent": silent,
            "image_export_mode": image_export_mode,
            "page_size": page_size,
            "depth": depth,
            "compact": compact,
            "output_root": (
                plan.dest_dir if plan.dest_dir != plan.project_dir else None
            ),
            "write_combined": write_combined,
            "no_timestamps": no_timestamps,
            "no_recaps": no_recaps,
            "theme": theme,
            "archive_search_link": _archive_search_link(plan),
            # Nested pools: a project worker gets its own share of the job
            # budget for the render fan-out, computed by the parent so the
            # two levels together never exceed `--jobs`.
            "render_jobs": render_jobs,
            # Phase 1w checked the view's files and linked these sessions.
            "force": True,
            "window_sessions": plan.window.session_ids if plan.window else None,
        }

    # Projects that failed only because another process held the cache's
    # write lock past the busy timeout. SQLite has one writer at a time, so
    # with a pool of project workers (plus anything else sharing the cache,
    # such as a TUI) a long write can lock the others out — issue #332 lost
    # 23 of 57 projects that way in one `serve` start. The conversion is
    # idempotent (staleness is re-derived from the cache), so such a
    # project is retried once the pool has drained and nothing else in
    # this pass is writing, instead of being reported as failed.
    locked_out: List[_ProjectPlan] = []

    def _defer_locked_out(plan: _ProjectPlan) -> None:
        locked_out.append(plan)
        print(f"  {plan.project_dir.name}: cache busy, will retry")

    def _convert_plan_inline(
        plan: _ProjectPlan,
        render_jobs: Optional[int] = None,
        *,
        final_attempt: bool = False,
    ) -> None:
        """Convert one project in this process, reporting progress/failure.

        A lock-contention failure is deferred for retry unless this is
        already the ``final_attempt``.
        """
        if render_jobs is None:
            render_jobs = per_project_render_jobs
        project_start_time = time.monotonic()
        try:
            # Generate output for this project (handles cache updates internally)
            #
            # A caller-owned store is handed only to the *inline* path. It
            # holds parsed entries, so it is neither picklable at sensible
            # cost nor useful across a `spawn`: shipping one to a pool
            # worker would cost more than the re-parse it saves, and the
            # worker's copy would die with the task. Deliberately absent
            # from `_conversion_kwargs` for that reason.
            conversion = _conversion_kwargs(
                plan, silent=silent, render_jobs=render_jobs
            )
            convert_jsonl_to(**conversion, entry_store=entry_store)
        except Exception as exc:
            if not final_attempt and is_busy_database_error(exc):
                _defer_locked_out(plan)
                return
            _print_project_failed(plan, traceback.format_exc())
            return
        _sweep_after(conversion)
        _print_project_done(plan, time.monotonic() - project_start_time)

    if resolved_jobs <= 1:
        for plan in pooled:
            _convert_plan_inline(plan)
    elif pooled:
        # Largest projects first: with N workers the wall clock is
        # bounded by the biggest single project, so don't leave it
        # queued behind small ones at the tail.
        by_size = sorted(pooled, key=lambda p: p.source_bytes, reverse=True)
        settled: set[int] = set()
        try:
            # `spawn` on every platform: fork is officially unsafe with
            # threads and inherits arbitrary parent state; macOS/Windows
            # default to spawn already. Workers re-import the package once
            # each and are reused across projects, so the overhead is a
            # one-off ~1s per worker.
            ctx = multiprocessing.get_context("spawn")
            # One fair queue for the database's write lock, shared by every
            # project worker — see `write_queue`. Installed only in the
            # workers: the parent writes nothing while the pool runs, and
            # must not inherit a queue a crashed worker may have left stuck
            # when it falls back to converting inline below.
            with ProcessPoolExecutor(
                max_workers=resolved_jobs,
                mp_context=ctx,
                initializer=_init_project_worker,
                initargs=(WriteTurns(ctx),),
            ) as pool:
                future_to_plan = {
                    pool.submit(
                        _convert_project_worker,
                        # Workers always run silent: per-file progress lines
                        # from N concurrent processes would interleave
                        # illegibly. The parent prints one line per project
                        # as results arrive.
                        _conversion_kwargs(
                            plan,
                            silent=True,
                            render_jobs=per_project_render_jobs,
                        ),
                    ): plan
                    for plan in by_size
                }
                # Not plain `as_completed`: a worker that dies holding its
                # write turn would leave the rest queued behind it, and the
                # executor can miss the death — see `write_queue`.
                for future in as_completed_watching_workers(pool, future_to_plan):
                    plan = future_to_plan[future]
                    _dir, elapsed, error, busy = future.result()
                    settled.add(id(plan))
                    if error is not None and busy:
                        _defer_locked_out(plan)
                    elif error is not None:
                        _print_project_failed(plan, error)
                    else:
                        _print_project_done(plan, elapsed)
        except Exception as e:
            # Pool-level failure — e.g. BrokenProcessPool when workers
            # can't bootstrap because a library caller's script lacks the
            # `if __name__ == "__main__"` guard `spawn` requires. The
            # conversions are idempotent (staleness is re-derived from
            # the cache), so degrade to inline processing of whatever
            # hasn't completed rather than aborting the whole run.
            print(
                f"Warning: parallel processing failed ({e.__class__.__name__}: {e}); "
                f"falling back to sequential processing. If you are calling "
                f"this as a library, run it under `if __name__ == '__main__':` "
                f"or pass jobs=1."
            )
            for plan in pooled:
                if id(plan) not in settled:
                    _convert_plan_inline(plan)

    # The pool has drained and nothing else is resident, so each held-back
    # project gets the whole machine (`--jobs` still caps it; the memory
    # cap re-checks inside `build_render_pool`). Smallest first, so the
    # run ends on the project that dominates the wall.
    for plan in reversed(holdbacks):
        _convert_plan_inline(plan, render_jobs=min(render_budget, job_budget))

    # Everything this pass writes has now finished, so a project locked out
    # above meets only writers from *other* processes on its retry. A
    # second lock-out is reported as the failure it then is.
    for plan in locked_out:
        _convert_plan_inline(
            plan, render_jobs=min(render_budget, job_budget), final_attempt=True
        )

    # ---- A scoped pass is done: phase 3 is the O(archive) part (see
    # `only_projects`). Report as the full pass does, failures included.
    if only_projects is not None:
        for plan in plans:
            project_stats.append((plan.project_dir.name, plan.stats))
            for warning in plan.stats.warnings:
                print(f"  Warning ({plan.project_dir.name}): {warning}")
            for error in plan.stats.errors:
                print(f"  Error ({plan.project_dir.name}): {error}")
        if failed_projects is not None:
            failed_projects.extend(
                name for name, stats in project_stats if stats.errors
            )
        print(
            f"Processed {len(plans)} projects in {time.monotonic() - start_time:.1f}s"
        )
        return index_root / get_index_filename(output_format)

    # ---- Phase 3 (collect): aggregate per-project index data from the
    # now-fresh cache. Sequential — cheap cache reads (the no-cache
    # fallback is the rare exception) — and iteration order follows the
    # sorted `plans` list, so the index and summary output don't depend
    # on worker completion order.
    for plan in plans:
        if plan.error is not None:
            # Conversion failed (already reported). Match the historical
            # behaviour: record stats, leave the project out of the index.
            project_stats.append((plan.project_dir.name, plan.stats))
            continue
        project_dir = plan.project_dir
        cache_manager = plan.cache_manager
        dest_dir = plan.dest_dir
        output_path = plan.output_path
        stats = plan.stats

        if window is not None:
            # A window view lists the projects the window shows, with what
            # it shows of them, and links only the pages this pass wrote.
            project_stats.append((project_dir.name, stats))
            if plan.window is not None and plan.window.shown:
                project_summaries.append(
                    _window_project_summary(
                        plan,
                        plan.window,
                        rel_dest=_rel_to_index(dest_dir),
                        variant=variant,
                        combined_ext=combined_ext,
                        write_combined=write_combined,
                    )
                )
            continue

        try:
            # Get project info for index - use cached data if available
            # Exclude agent files (they are loaded via session references)
            jsonl_files = trunk_jsonl_files(project_dir)
            jsonl_count = len(jsonl_files)
            last_modified: float = (
                max(f.stat().st_mtime for f in jsonl_files) if jsonl_files else 0.0
            )

            # Phase 3: Use fresh cached data for index aggregation
            if cache_manager is not None:
                cached_project_data = cache_manager.get_cached_project_data()
                if cached_project_data is not None:
                    # Track total sessions for stats
                    stats.sessions_total = len(cached_project_data.sessions)
                    # Path the index uses to link to this project's
                    # combined transcript (and to enumerate variants).
                    # Same as `project_dir.name` in legacy mode.
                    rel_dest = _rel_to_index(dest_dir)
                    # Use cached aggregation data
                    project_summaries.append(
                        {
                            "name": project_dir.name,
                            "path": project_dir,
                            "html_file": f"{rel_dest}/{output_path.name}",
                            "html_variants": _enumerate_project_variants(
                                dest_dir, str(rel_dest)
                            ),
                            "jsonl_count": jsonl_count,
                            "message_count": cached_project_data.total_message_count,
                            "last_modified": last_modified,
                            "total_input_tokens": cached_project_data.total_input_tokens,
                            "total_output_tokens": cached_project_data.total_output_tokens,
                            "total_cache_creation_tokens": cached_project_data.total_cache_creation_tokens,
                            "total_cache_read_tokens": cached_project_data.total_cache_read_tokens,
                            "latest_timestamp": cached_project_data.latest_timestamp,
                            "earliest_timestamp": cached_project_data.earliest_timestamp,
                            "working_directories": cache_manager.get_working_directories(),
                            "is_archived": False,
                            "combined_suppressed": not write_combined,
                            "sessions": [
                                {
                                    "id": session_data.session_id,
                                    # Display title: ai_title (Claude Code's
                                    # curated short title) wins over summary.
                                    "summary": session_data.ai_title
                                    or session_data.summary,
                                    "timestamp_range": format_timestamp_range(
                                        session_data.first_timestamp,
                                        session_data.last_timestamp,
                                    ),
                                    "first_timestamp": session_data.first_timestamp,
                                    "last_timestamp": session_data.last_timestamp,
                                    "message_count": session_data.message_count,
                                    "first_user_message": session_data.first_user_message
                                    or "[No user message found in session.]",
                                    **session_token_fields(session_data),
                                    # Per-session link relative to the index
                                    # root. Used by the index renderer when
                                    # `combined_suppressed` is True so the
                                    # index can link directly to the
                                    # `session-{id}{variant}.{ext}` files
                                    # written by ``_generate_individual_session_files``
                                    # — the ``{variant}`` infix (e.g. ``.low``,
                                    # ``.high``) must match or links 404.
                                    "file": (
                                        f"{rel_dest}/session-{session_data.session_id}{variant}.{combined_ext}"
                                    ),
                                }
                                for session_data in cached_project_data.sessions.values()
                                # Filter out warmup-only and empty sessions (agent-only)
                                # AND synthetic agent sessions
                                # (`{sid}#agent-{aid}` — `_integrate_agent_entries`
                                # inlines them into the parent's transcript;
                                # `_generate_individual_session_files` skips them
                                # too, so a link in the index would 404).
                                if session_data.first_user_message
                                and session_data.first_user_message != "Warmup"
                                and not is_agent_session(session_data.session_id)
                            ],
                            # Distinct teamName values across this project's
                            # sessions (teammates feature). Powers the
                            # "Team: …" annotation on the project card.
                            "team_names": sorted(
                                {
                                    s.team_name
                                    for s in cached_project_data.sessions.values()
                                    if s.team_name
                                }
                            ),
                        }
                    )
                    # Add project stats
                    project_stats.append((project_dir.name, stats))
                    continue

            # Fallback for when cache is not available (should be rare)
            print(
                f"Warning: No cached data available for {project_dir.name}, using fallback processing"
            )
            # Unfiltered, so the rows written below describe the files; the
            # window is applied after.
            messages, _tree = load_directory_transcripts(
                project_dir, cache_manager, silent=silent
            )
            # Ensure cache is populated with session data (including working directories)
            if cache_manager:
                _update_cache_with_session_data(cache_manager, messages)
            if from_date or to_date:
                messages = filter_messages_by_date(messages, from_date, to_date)

            # Project-wide token totals + earliest/latest timestamps
            # — single-sourced via the shared ``compute_project_aggregates``
            # helper (same code path the cache writer uses), so the
            # cached and no-cache index paths now agree on D1
            # (count un-keyed assistant usage) without each maintaining
            # its own copy of the dedup logic.
            aggregates = compute_project_aggregates(messages)
            total_input_tokens = aggregates["total_input_tokens"]
            total_output_tokens = aggregates["total_output_tokens"]
            total_cache_creation_tokens = aggregates["total_cache_creation_tokens"]
            total_cache_read_tokens = aggregates["total_cache_read_tokens"]
            earliest_timestamp = aggregates["earliest_timestamp"]
            latest_timestamp = aggregates["latest_timestamp"]

            # Collect session data for this project
            sessions_data = _collect_project_sessions(messages)

            # Distinct teamName values across this project's sessions.
            # Mirror the cached path's filtering: skip warmup-only
            # sessions, coalesce agent synthetic-sessionIds into their
            # parent, and only consider non-summary entries (matches
            # _collect_project_sessions / _update_cache_with_session_data
            # so cached and no-cache paths produce the same annotation).
            warmup_for_teams = get_warmup_session_ids(messages)
            team_name_per_session: dict[str, str] = {}
            for _msg in messages:
                if isinstance(
                    _msg,
                    (
                        SummaryTranscriptEntry,
                        AiTitleTranscriptEntry,
                        AttachmentTranscriptEntry,
                    ),
                ):
                    continue
                _sid = coalesce_trunk_session_id(_msg, warmup_for_teams)
                if not _sid:
                    continue
                _tn = getattr(_msg, "teamName", None)
                if _tn and _sid not in team_name_per_session:
                    team_name_per_session[_sid] = _tn
            team_names_set: set[str] = set(team_name_per_session.values())

            rel_dest = _rel_to_index(dest_dir)
            # Post-decorate `sessions_data` with per-session file links
            # (matches the cached path's shape so the index renderer
            # can use `session.file` uniformly under
            # `combined_suppressed`).
            for _sd in sessions_data:
                if "file" not in _sd:
                    # `{variant}` mirrors the on-disk session filename
                    # (`session-{id}{variant}.{ext}`) so the index link
                    # resolves under `--detail low|high|...`.
                    _sd["file"] = (
                        f"{rel_dest}/session-{_sd['id']}{variant}.{combined_ext}"
                    )
            project_summaries.append(
                {
                    "name": project_dir.name,
                    "path": project_dir,
                    "html_file": f"{rel_dest}/{output_path.name}",
                    "html_variants": _enumerate_project_variants(
                        dest_dir, str(rel_dest)
                    ),
                    "jsonl_count": jsonl_count,
                    "message_count": len(messages),
                    "last_modified": last_modified,
                    "total_input_tokens": total_input_tokens,
                    "total_output_tokens": total_output_tokens,
                    "total_cache_creation_tokens": total_cache_creation_tokens,
                    "total_cache_read_tokens": total_cache_read_tokens,
                    "latest_timestamp": latest_timestamp,
                    "earliest_timestamp": earliest_timestamp,
                    # Without a cache, the cwds the loaded messages record:
                    # the display name and the temp-project fold read them.
                    "working_directories": cache_manager.get_working_directories()
                    if cache_manager
                    else list(
                        dict.fromkeys(
                            cwd for m in messages if (cwd := getattr(m, "cwd", None))
                        )
                    ),
                    "is_archived": False,
                    "combined_suppressed": not write_combined,
                    "sessions": sessions_data,
                    "team_names": sorted(team_names_set),
                }
            )
            # Track session count in stats for fallback path
            stats.sessions_total = len(sessions_data)
            project_stats.append((project_dir.name, stats))

        except Exception as e:
            prev_project = project_summaries[-1] if project_summaries else "(none)"
            stats.add_error(str(e))
            project_stats.append((project_dir.name, stats))
            print(
                f"Warning: Failed to process {project_dir}: {e}\n"
                f"Previous (in alphabetical order) project before error: {prev_project}"
                f"\n{traceback.format_exc()}"
            )
            continue

    # Process archived projects (projects in cache but without JSONL files).
    # Not in a window view: with no source left, the pass renders no window
    # of theirs, and their pages are the full view's.
    archived_project_count = 0
    archived_failures: List[str] = []
    for archived_dir in sorted(archived_project_dirs if window is None else []):
        try:
            # Initialize cache manager for archived project
            cache_manager = CacheManager(archived_dir, library_version)
            cached_project_data = cache_manager.get_cached_project_data()

            if cached_project_data is None:
                continue

            # Apply --filter-path / --expand-paths to archived
            # projects too. Note: archived dirs have no JSONLs to peek,
            # so resolution falls back to cache (which exists for
            # archived projects) or naive last-resort.
            archived_cached_dirs: Optional[list[str]] = None
            try:
                archived_cached_dirs = cache_manager.get_working_directories()
            except Exception:
                archived_cached_dirs = None
            archived_dest = project_destination(
                archived_dir,
                output_dir=output_dir,
                expand_paths=expand_paths,
                filter_path=filter_path,
                cached_working_directories=archived_cached_dirs,
            )
            if archived_dest is None:
                continue

            archived_project_count += 1
            print(
                f"  {archived_dir.name}: [ARCHIVED] ({len(cached_project_data.sessions)} sessions)"
            )

            # Index entry for an archived project; the file may not
            # exist at the projected path until the user re-renders.
            archived_rel = _rel_to_index(archived_dest)
            project_summaries.append(
                {
                    "name": archived_dir.name,
                    "path": archived_dir,
                    "html_file": f"{archived_rel}/{combined_name}",
                    "html_variants": _enumerate_project_variants(
                        archived_dest, str(archived_rel)
                    ),
                    "jsonl_count": 0,
                    "message_count": cached_project_data.total_message_count,
                    "last_modified": 0.0,
                    "total_input_tokens": cached_project_data.total_input_tokens,
                    "total_output_tokens": cached_project_data.total_output_tokens,
                    "total_cache_creation_tokens": cached_project_data.total_cache_creation_tokens,
                    "total_cache_read_tokens": cached_project_data.total_cache_read_tokens,
                    "latest_timestamp": cached_project_data.latest_timestamp,
                    "earliest_timestamp": cached_project_data.earliest_timestamp,
                    "working_directories": cache_manager.get_working_directories(),
                    "is_archived": True,
                    "combined_suppressed": not write_combined,
                    "sessions": [
                        {
                            "id": session_data.session_id,
                            "summary": session_data.ai_title or session_data.summary,
                            "timestamp_range": format_timestamp_range(
                                session_data.first_timestamp,
                                session_data.last_timestamp,
                            ),
                            "first_timestamp": session_data.first_timestamp,
                            "last_timestamp": session_data.last_timestamp,
                            "message_count": session_data.message_count,
                            "first_user_message": session_data.first_user_message
                            or "[No user message found in session.]",
                            **session_token_fields(session_data),
                            # `{variant}` keeps the link in step with
                            # `_generate_individual_session_files`'s
                            # filename (`session-{id}{variant}.{ext}`).
                            "file": (
                                f"{archived_rel}/session-{session_data.session_id}{variant}.{combined_ext}"
                            ),
                        }
                        for session_data in cached_project_data.sessions.values()
                        # Same filter as the live-cached path above:
                        # warmup-only / empty / agent sessions don't
                        # belong in the index.
                        if session_data.first_user_message
                        and session_data.first_user_message != "Warmup"
                        and not is_agent_session(session_data.session_id)
                    ],
                    # Distinct teamName values across this archived project's
                    # cached sessions (teammates feature).
                    "team_names": sorted(
                        {
                            s.team_name
                            for s in cached_project_data.sessions.values()
                            if s.team_name
                        }
                    ),
                }
            )
        except Exception as e:
            print(f"Warning: Failed to process archived project {archived_dir}: {e}")
            archived_failures.append(archived_dir.name)
            continue

    # Update total projects count to include archived
    total_projects = len(project_dirs) + archived_project_count

    # Generate index — always regenerated. Skipping when "nothing
    # changed" would let stale links survive a variant-flag toggle
    # (e.g. `--compact` / `--no-timestamps` / `--detail`), which
    # produces new per-project filenames without touching the cache.
    # The index is built from the already-aggregated
    # `project_summaries` in memory (one template pass + one write),
    # so unconditional regeneration is cheap.
    index_path = index_root / get_index_filename(output_format)
    # The index and the search page are rewritten on every run (no
    # generator-stamp check), so they always take this run's theme.
    renderer = get_renderer(output_format, image_export_mode, theme=theme)
    # Under `--expand-paths` (Obsidian mode), both Markdown and HTML
    # render the index as a nested directory hierarchy that mirrors
    # the projected folder tree. JSON keeps a flat list (structured
    # data — tree shape isn't meaningful) so it does not accept the
    # kwarg.
    index_kwargs: dict[str, Any] = {}
    if expand_paths and output_format in ("md", "markdown", "html"):
        index_kwargs["expand_paths_tree"] = True
    # Temp-dir projects fold into one group at the end of the HTML and
    # Markdown index; JSON lists every project as data.
    if show_temp_projects and output_format in ("md", "markdown", "html"):
        index_kwargs["show_temp_projects"] = True
    index_content = renderer.generate_projects_index(
        project_summaries, from_date, to_date, **index_kwargs
    )
    assert index_content is not None
    # Ensure the index root exists when projecting into a fresh dir.
    index_path.parent.mkdir(parents=True, exist_ok=True)
    # See issue #139: errors="replace" for lone-surrogate safety.
    atomic_write_text(index_path, index_content)

    # The archive-wide search page sits next to the index. It is static and
    # self-contained; it only *works* when served (it needs the API to reach
    # the SQLite cache), but it is written unconditionally so the index
    # page's link never dangles and the page can explain itself.
    if output_format == "html":
        from .html.renderer import generate_archive_search_html

        atomic_write_text(
            index_path.parent / "search.html",
            generate_archive_search_html(theme, date_window_label(from_date, to_date)),
        )
        _write_recent_page(
            index_path.parent,
            projects_path,
            project_summaries,
            theme,
            session_pages=generate_individual_sessions,
            from_date=from_date,
            to_date=to_date,
            show_temp_projects=show_temp_projects,
            memo=recent_memo,
        )

    # Count total sessions from project summaries
    for summary in project_summaries:
        total_sessions += len(summary.get("sessions", []))

    # Print summary
    elapsed = time.monotonic() - start_time

    # Print any errors/warnings that occurred
    for project_name, stats in project_stats:
        for warning in stats.warnings:
            print(f"  Warning ({project_name}): {warning}")
        for error in stats.errors:
            print(f"  Error ({project_name}): {error}")

    # A project can fail at more than one stage; count it once. Failures
    # used to show only as warnings in a long log, under an exit status of
    # 0, so an unattended run lost projects silently (issue #332).
    failed = list(
        dict.fromkeys(
            [name for name, stats in project_stats if stats.errors] + archived_failures
        )
    )
    if failed_projects is not None:
        failed_projects.extend(failed)

    # Global summary
    summary_parts: List[str] = []
    summary_parts.append(f"Processed {total_projects} projects in {elapsed:.1f}s")
    if projects_with_updates > 0:
        summary_parts.append(f"  {projects_with_updates} projects updated")
    if failed:
        summary_parts.append(f"  {len(failed)} projects failed: {', '.join(failed)}")
    print("\n".join(summary_parts))

    # Show archived sessions note if any exist
    if total_archived > 0:
        _print_archived_sessions_note(total_archived)

    return index_path
