"""Full-archive search over the SQLite cache.

This module is deliberately HTTP-free: it is plain functions over a
`sqlite3.Connection`, so the tests that matter run without a socket and the
server (`server.py`) is only an adapter.

## Why an extracted-text index at all

The cache already holds every message, but the body is
`zlib.compress(json.dumps(entry.model_dump()))` in a BLOB, which SQL cannot
scan. So the searchable text has to be extracted into an FTS5 index.

## Why contentless

`content=''` costs +20% on a real 1.29 GB cache (253 MB) where a
content-stored FTS5 table costs +84% (1,080 MB) — it stores its own copy of
all the text. The price is that `snippet()` and `highlight()` **silently
return NULL** on contentless tables (not an error), so excerpts are built in
Python from the BLOB for the handful of rows in a result page. That costs
~0.3 ms for 20 rows, and it is the reason the BLOB stays in the query path.

## Two invariants that are easy to break

1. **`CROSS JOIN`, always, when filtering** (see `_build_query`). With a
   plain `JOIN` SQLite makes `messages` the outer loop and probes FTS by
   rowid — the FTS5 anti-pattern — and a project-filtered search goes from
   2.4 ms to 2,012 ms. There is a test asserting the query plan.
2. **Base64 never enters the index.** A naive "flatten every JSON value"
   extractor pulls inline image payloads in, inflating the index by 28%
   (253 MB -> 335 MB). `_flatten` drops image sources and long
   base64-shaped strings.
"""

from __future__ import annotations

import functools
import json
import re
import sqlite3
import sys
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator, Optional, Sequence, cast

# Imported at module scope: `cache` does not import `search`, so there is no
# cycle. The name is prefixed to keep it visually separate from the index
# internals defined below — it answers a cache-file question, not an FTS one.
from .cache import is_corrupt_database_error as _is_corrupt_database_error
from .cache import write_transaction

# ---------------------------------------------------------------------------
# Field groups
# ---------------------------------------------------------------------------

#: Every group the extractor can produce, in FTS column order.
SEARCH_FIELDS: tuple[str, ...] = (
    "text",
    "thinking",
    "tool_input",
    "tool_result",
    "attachment",
    "meta",
)

#: How the field groups are named and explained wherever a human sees them
#: — the search page's toggles, and the docs. Kept next to `SEARCH_FIELDS`
#: so a new group can't be added without deciding what to call it.
SEARCH_FIELD_LABELS: dict[str, str] = {
    "text": "Text",
    "thinking": "Thinking",
    "tool_input": "Tool input",
    "tool_result": "Tool results",
    "attachment": "Attachments",
    "meta": "Meta",
}

#: One line each, for the toggles' tooltips.
SEARCH_FIELD_HINTS: dict[str, str] = {
    "text": "What you and Claude wrote to each other",
    "thinking": "Claude's extended-thinking blocks",
    "tool_input": "Tool names and the arguments they were called with",
    "tool_result": (
        "What tools returned — file dumps and tracebacks, roughly 69% of a "
        "typical archive's text"
    ),
    "attachment": "Pasted and attached content",
    "meta": "Session summaries, generated titles and system messages",
}

#: Searched unless told otherwise. `tool_result` is indexed but excluded
#: here: it is 69% of the archive's text and dominates results with file
#: dumps and tracebacks. Users opt into it per-request or by config.
DEFAULT_SEARCH_FIELDS: tuple[str, ...] = (
    "text",
    "thinking",
    "tool_input",
    "attachment",
    "meta",
)

#: Indexed by default — everything, so enabling `tool_result` at search time
#: never requires a reindex.
DEFAULT_INDEX_FIELDS: tuple[str, ...] = SEARCH_FIELDS

#: Message types that never carry searchable text *and* never render a card,
#: so indexing them would only add rows that can't be linked to. `progress`
#: is 10% of a real archive at 0 bytes of text.
SKIP_TYPES: frozenset[str] = frozenset({"progress"})

#: Message types that carry text but render no message card, so results must
#: link at session granularity rather than to a message anchor.
SESSION_ONLY_TYPES: frozenset[str] = frozenset({"ai-title", "queue-operation"})

#: Bump when the extractor's output changes; forces a rebuild.
EXTRACTOR_VERSION = 1

#: Unquoted words at least this long are matched as prefixes (`tokeni` finds
#: `tokenizer`) without the user typing `*`.
#:
#: Three is where the cost stops being free. A prefix query has to merge the
#: doclists of *every* indexed term under the prefix, and `ORDER BY rank`
#: scores all of them — there is no early exit. Measured on a synthetic
#: index at real-archive scale (532,728 rows, 164 MB), top-20 plus the total
#: count:
#:
#:     r*    389 ms      re*   274 ms      ren*   20 ms      rende*  19 ms
#:     t*    501 ms      co*   217 ms      con*   79 ms
#:     s*    389 ms      in*   112 ms      the*   78 ms
#:
#: So 1-2 characters cost 100-500 ms — worse than the pathological
#: stopword-term case this design already tolerates (~150 ms), and they fire
#: on the way to every longer query as the user types. From 3 characters up
#: the worst case is ~110 ms and the typical one 20-40 ms, against 4-50 ms
#: for the same words matched whole: a fraction of the 200 ms input debounce.
#: Below the floor the word is matched whole, which is cheap (`re` exact:
#: 14 ms) and no less useful than a prefix that matched a third of the
#: archive would have been.
IMPLICIT_PREFIX_MIN_LENGTH = 3

FTS_TABLE = "message_fts"
META_TABLE = "search_index_meta"
FILES_TABLE = "search_indexed_files"
ROWS_TABLE = "search_indexed_rows"

ENV_SEARCH_FIELDS = "CLAUDE_CODE_LOG_SEARCH_FIELDS"
ENV_INDEX_FIELDS = "CLAUDE_CODE_LOG_INDEX_FIELDS"
#: Set to 0/false to stop conversions maintaining an existing index.
ENV_AUTO_INDEX = "CLAUDE_CODE_LOG_SEARCH_AUTO_INDEX"


# ---------------------------------------------------------------------------
# Field-spec parsing (shared by the CLI flags and the env vars)
# ---------------------------------------------------------------------------


def parse_field_spec(
    spec: Optional[str],
    default: Sequence[str],
    *,
    valid: Sequence[str] = SEARCH_FIELDS,
) -> tuple[str, ...]:
    """Resolve a field spec to a concrete, ordered tuple of field names.

    Accepts an absolute list (``text,thinking``), the words ``all`` /
    ``none``, or additive/subtractive deltas against the default
    (``+tool_result``, ``-thinking``, and combinations). Mixing an absolute
    name with a delta is rejected rather than guessed at.
    """
    if spec is None or not spec.strip():
        return tuple(default)

    tokens = [t.strip() for t in spec.split(",") if t.strip()]
    if not tokens:
        return tuple(default)

    lowered = [t.lower() for t in tokens]
    if lowered == ["all"]:
        return tuple(valid)
    if lowered == ["none"]:
        return ()

    deltas = [t for t in lowered if t[0] in "+-"]
    absolutes = [t for t in lowered if t[0] not in "+-"]
    if deltas and absolutes:
        raise ValueError(
            "Field spec mixes absolute names with +/- deltas "
            f"({spec!r}); use one style or the other."
        )

    if deltas:
        selected = list(default)
        for token in deltas:
            name, op = token[1:], token[0]
            if name not in valid:
                raise ValueError(
                    f"Unknown search field {name!r}. Valid: {', '.join(valid)}"
                )
            if op == "+":
                if name not in selected:
                    selected.append(name)
            elif name in selected:
                selected.remove(name)
        return tuple(f for f in valid if f in selected)

    for name in absolutes:
        if name not in valid:
            raise ValueError(
                f"Unknown search field {name!r}. Valid: {', '.join(valid)}"
            )
    # Normalise to canonical order so the stored index-field list is stable.
    return tuple(f for f in valid if f in absolutes)


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------

# A long run with no whitespace, in the base64 alphabet: an inline payload,
# not prose. Deliberately conservative (512+ chars) so real tokens survive.
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=_\-]{512,}$")

_MAX_DEPTH = 12


def _flatten(value: Any, depth: int = 0) -> str:
    """Flatten an arbitrary JSON value to searchable text.

    Drops image payloads: the `source` / `data` keys of an image block and
    any base64-shaped string. See the module docstring for why this matters.
    """
    if value is None or depth > _MAX_DEPTH:
        return ""
    if isinstance(value, str):
        return "" if _BASE64_RE.match(value) else value
    if isinstance(value, bool):
        # `True`/`False` as words would be noise in every tool input.
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        items = cast("list[Any]", value)
        parts = (_flatten(item, depth + 1) for item in items)
        return "\n".join(p for p in parts if p)
    if isinstance(value, dict):
        mapping = cast("dict[str, Any]", value)
        if mapping.get("type") == "base64":
            return ""
        parts = (
            _flatten(item, depth + 1)
            for key, item in mapping.items()
            if key not in ("data", "source")
        )
        return "\n".join(p for p in parts if p)
    return ""


def _walk_content_items(
    items: Iterable[Any], out: dict[str, list[str]], depth: int = 0
) -> None:
    """Sort a list of content items into field groups.

    Tool results nested in tool results are walked at most ``_MAX_DEPTH``
    deep, like ``_flatten``: a transcript can nest them past the
    interpreter's recursion limit.
    """
    if depth > _MAX_DEPTH:
        return
    for item in items:
        if not isinstance(item, dict):
            out["text"].append(_flatten(item))
            continue
        block = cast("dict[str, Any]", item)
        kind = block.get("type")
        if kind == "text":
            out["text"].append(_flatten(block.get("text")))
        elif kind == "thinking":
            out["thinking"].append(_flatten(block.get("thinking")))
        elif kind == "tool_use":
            out["tool_input"].append(_flatten(block.get("name")))
            out["tool_input"].append(_flatten(block.get("input")))
        elif kind == "tool_result":
            content = block.get("content")
            if isinstance(content, list):
                # A tool result can itself hold text/image blocks. Collect
                # them all under tool_result rather than leaking text blocks
                # into the `text` group, which would make a file dump look
                # like prose the user wrote.
                nested: dict[str, list[str]] = {f: [] for f in SEARCH_FIELDS}
                _walk_content_items(cast("list[Any]", content), nested, depth + 1)
                out["tool_result"].extend(
                    part for group in SEARCH_FIELDS for part in nested[group] if part
                )
            else:
                out["tool_result"].append(_flatten(content))
        elif kind == "image":
            pass  # base64 only, never searchable


def extract_search_text(entry: dict[str, Any]) -> dict[str, str]:
    """Extract searchable text from one decoded transcript entry.

    Returns a dict keyed by every name in `SEARCH_FIELDS` (empty strings for
    groups this entry has nothing for).
    """
    out: dict[str, list[str]] = {name: [] for name in SEARCH_FIELDS}
    entry_type = entry.get("type")

    if entry_type == "summary":
        out["meta"].append(_flatten(entry.get("summary")))
    elif entry_type == "ai-title":
        out["meta"].append(_flatten(entry.get("aiTitle")))
    elif entry_type == "system":
        out["meta"].append(_flatten(entry.get("content")))
    elif entry_type == "attachment":
        out["attachment"].append(_flatten(entry.get("attachment")))
    elif entry_type == "queue-operation":
        content = entry.get("content")
        if isinstance(content, list):
            _walk_content_items(cast("list[Any]", content), out)
        else:
            out["text"].append(_flatten(content))

    message = entry.get("message")
    if isinstance(message, dict):
        message_dict = cast("dict[str, Any]", message)
        content = message_dict.get("content")
        if isinstance(content, str):
            out["text"].append(_flatten(content))
        elif isinstance(content, list):
            _walk_content_items(cast("list[Any]", content), out)

    return {name: "\n".join(p for p in parts if p) for name, parts in out.items()}


def decode_entry(blob: bytes) -> dict[str, Any]:
    """Decompress a `messages.content` BLOB into its entry dict."""
    decoded: Any = json.loads(zlib.decompress(blob).decode("utf-8"))
    if not isinstance(decoded, dict):
        return {}
    return cast("dict[str, Any]", decoded)


# ---------------------------------------------------------------------------
# Index lifecycle
# ---------------------------------------------------------------------------


@functools.cache
def fts5_available() -> bool:
    """Runtime feature check — FTS5 is standard but not guaranteed.

    Probed on a throwaway in-memory database. The capability question is about
    the SQLite *build*, and it is the same answer for every database that build
    opens — but probing on the cache connection mixes in a second, unrelated
    question, because a database that cannot be read raises the same
    ``sqlite3.Error`` a missing FTS5 does (see #324: a corrupt cache was
    reported as "no FTS5", sending the user to inspect their SQLite build when
    the cache file was the problem). Asking in-memory isolates the capability
    from the file, and costs ~0.1 ms (cached per process).
    """
    probe = sqlite3.connect(":memory:")
    try:
        probe.execute("CREATE VIRTUAL TABLE temp._fts5_probe USING fts5(x, content='')")
        probe.execute("DROP TABLE temp._fts5_probe")
        return True
    except sqlite3.Error:
        return False
    finally:
        probe.close()


def _contentless_delete_supported() -> bool:
    """`contentless_delete=1` needs SQLite >= 3.43."""
    return sqlite3.sqlite_version_info >= (3, 43, 0)


#: `contentless_delete=1` as it appears in a stored `CREATE VIRTUAL TABLE`
#: statement. FTS5 records the options as written, and permits whitespace and
#: quoting around the value.
_CONTENTLESS_DELETE_RE = re.compile(r"contentless_delete\s*=\s*['\"]?1['\"]?")


def _index_delete_supported(conn: sqlite3.Connection) -> bool:
    """Whether the FTS table *on disk* accepts DELETE.

    Not the same question as `_contentless_delete_supported`, which reports
    what the SQLite linked into *this* interpreter can create. The layout is
    baked into the table at creation time and `_create_tables` uses
    `IF NOT EXISTS`, so an index built under an older SQLite keeps its
    delete-less schema forever — including after the interpreter is upgraded.
    Asking the stored DDL is the only answer that stays true across that.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (FTS_TABLE,),
    ).fetchone()
    if row is None or not row[0]:
        return False
    return _CONTENTLESS_DELETE_RE.search(str(row[0])) is not None


@dataclass
class IndexStatus:
    """What `index_status` reports and `ensure_index` returns."""

    available: bool
    ready: bool
    fields: tuple[str, ...] = ()
    indexed_messages: int = 0
    total_messages: int = 0
    built_at: Optional[str] = None
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "ready": self.ready,
            "fields": list(self.fields),
            "indexed_messages": self.indexed_messages,
            "total_messages": self.total_messages,
            "built_at": self.built_at,
            "reason": self.reason,
        }


def _create_tables(conn: sqlite3.Connection, fields: Sequence[str]) -> None:
    columns = ", ".join(fields)
    options = ["content=''"]
    if _contentless_delete_supported():
        # Without this, deleting from a contentless table requires supplying
        # the original column values back, which we don't keep.
        options.append("contentless_delete=1")
    options.append("tokenize='unicode61 remove_diacritics 2'")
    conn.execute(
        f"CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} "
        f"USING fts5({columns}, {', '.join(options)})"
    )
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {META_TABLE} "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {FILES_TABLE} ("
        "  file_id INTEGER PRIMARY KEY,"
        "  indexed_at TEXT NOT NULL,"
        "  message_count INTEGER NOT NULL DEFAULT 0,"
        # The cache stamps cached_files.cached_mtime every time it rewrites a
        # file's messages, so comparing it is how we notice that an
        # already-indexed file has *changed*. Without it, `ensure_index`
        # skips the file (its id is known) and search serves stale hits.
        "  cached_mtime REAL NOT NULL DEFAULT 0"
        ")"
    )
    # Which FTS rowids came from which file. This has to be tracked here
    # rather than re-derived from `messages`, because both of the paths that
    # delete rows run *after* the messages are already gone: the cache
    # replaces a file's rows before we reindex it, and a removed file has no
    # rows left to look up. Deriving the list from `messages` orphans every
    # row in exactly those two cases. It also makes the index self-contained,
    # so it can be dropped and rebuilt without consulting anything else.
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {ROWS_TABLE} ("
        "  rowid INTEGER PRIMARY KEY,"
        "  file_id INTEGER NOT NULL"
        ")"
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{ROWS_TABLE}_file ON {ROWS_TABLE}(file_id)"
    )


def _meta_get(conn: sqlite3.Connection, key: str) -> Optional[str]:
    try:
        row = conn.execute(
            f"SELECT value FROM {META_TABLE} WHERE key = ?", (key,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return str(row[0]) if row else None


def _meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        f"INSERT INTO {META_TABLE}(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _index_exists(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (FTS_TABLE,),
    ).fetchone()
    return row is not None


def drop_index(conn: sqlite3.Connection) -> None:
    """Remove the index entirely. It is derived data; rebuilding is cheap."""
    conn.execute(f"DROP TABLE IF EXISTS {FTS_TABLE}")
    conn.execute(f"DROP TABLE IF EXISTS {ROWS_TABLE}")
    conn.execute(f"DROP TABLE IF EXISTS {FILES_TABLE}")
    conn.execute(f"DROP TABLE IF EXISTS {META_TABLE}")
    conn.commit()


def _refresh_indexed_count(conn: sqlite3.Connection) -> None:
    """Record the row count so `index_status` never has to count rows.

    Called only when the index changes, so the 57 ms `count(*)` is paid at
    build time rather than per request.
    """
    count = conn.execute(f"SELECT count(*) FROM {ROWS_TABLE}").fetchone()[0]
    _meta_set(conn, "indexed_messages", str(int(count)))


def indexed_fields(conn: sqlite3.Connection) -> tuple[str, ...]:
    """The field columns the existing index was built with.

    The column set is baked into the virtual table at build time and can be
    narrower than `SEARCH_FIELDS` (`CLAUDE_CODE_LOG_INDEX_FIELDS`), so a
    request must not assume every searchable field exists: an FTS5 column
    filter naming a missing column is an OperationalError, not an empty
    result. Cheap — one indexed meta lookup, safe on the request path.
    """
    raw = _meta_get(conn, "index_fields") or ""
    return tuple(f for f in raw.split(",") if f)


def index_ready(conn: sqlite3.Connection) -> bool:
    """Cheap readiness check for the request path.

    `index_status` is comparatively expensive and must not be called per
    request; this is two indexed lookups.
    """
    return _index_exists(conn) and _meta_get(conn, "index_fields") is not None


def index_status(conn: sqlite3.Connection) -> IndexStatus:
    """Report the index's state without building anything.

    Both counts come from small aggregate tables rather than `messages`.
    Counting `messages` directly costs ~1.8 s on a real archive, because the
    content BLOB is stored inline and a full scan therefore reads ~930 MB;
    `count(*)` on the FTS table is 57 ms. Neither is acceptable on a request
    path, so the indexed total is recorded at build time instead.
    """
    if not fts5_available():
        return IndexStatus(
            available=False, ready=False, reason="SQLite was built without FTS5"
        )
    try:
        return _index_status(conn)
    except sqlite3.DatabaseError as exc:
        # The database, not the build, is what failed — reads below touch the
        # file, and a damaged file is the one thing the FTS5 probe above
        # cannot see (it runs in-memory now, see `fts5_available`). Report
        # "unreadable" instead of letting the raw DatabaseError escape: the
        # caller renders `reason`, and a crash here loses the fact that the
        # fix is to rebuild the cache, not to inspect the SQLite build (#324).
        if _is_corrupt_database_error(exc):
            return IndexStatus(
                available=True,
                ready=False,
                reason=f"cache database is unreadable ({exc})",
            )
        raise


def _index_status(conn: sqlite3.Connection) -> IndexStatus:
    """Read the index's recorded state. Assumes the FTS5 surface exists."""

    if not _index_exists(conn):
        return IndexStatus(available=True, ready=False, reason="not built yet")

    fields_raw = _meta_get(conn, "index_fields") or ""
    indexed_raw = _meta_get(conn, "indexed_messages")
    if indexed_raw is None:
        # Only when the meta row is missing (an interrupted first build).
        indexed = int(conn.execute(f"SELECT count(*) FROM {FTS_TABLE}").fetchone()[0])
    else:
        indexed = int(indexed_raw)
    total_row = conn.execute(
        "SELECT coalesce(sum(message_count), 0) FROM cached_files"
    ).fetchone()
    return IndexStatus(
        available=True,
        ready=True,
        fields=tuple(f for f in fields_raw.split(",") if f),
        indexed_messages=indexed,
        total_messages=int(total_row[0]) if total_row else 0,
        built_at=_meta_get(conn, "built_at"),
    )


def _rows_for_file(
    conn: sqlite3.Connection,
    file_id: int,
    fields: Sequence[str],
    undecodable: list[int],
) -> Iterator[tuple[Any, ...]]:
    """Yield insertable FTS rows for one cached file.

    A blob that does not decode (not zlib data, not UTF-8, not JSON) is
    skipped and its row id appended to ``undecodable``: one damaged row
    must not keep the rest of the file, or the whole index, from building.
    """
    skip = tuple(SKIP_TYPES)
    placeholders = ",".join("?" * len(skip))
    cursor = conn.execute(
        "SELECT id, content FROM messages "
        f"WHERE file_id = ? AND type NOT IN ({placeholders})",
        (file_id, *skip),
    )
    for row_id, blob in cursor:
        # ValueError covers what decoding raises past zlib: UnicodeDecodeError
        # and JSONDecodeError are both subclasses, neither a zlib.error. The
        # JSON decoder raises RecursionError on nesting deeper than the C
        # stack allows (8 MB by default on Linux, 1 MB on Windows).
        try:
            entry = decode_entry(blob)
        except (zlib.error, ValueError, RecursionError):
            undecodable.append(int(row_id))
            continue
        extracted = extract_search_text(entry)
        yield (row_id, *[extracted[name] for name in fields])


def _report_undecodable(conn: sqlite3.Connection, file_id: int, count: int) -> None:
    """Name a file whose cached messages could not all be indexed.

    The file is still recorded as indexed, so it is not revisited, and this
    is not repeated, until the cache rewrites it; that rewrite re-extracts
    every message, the damaged ones included.
    """
    row = conn.execute(
        "SELECT file_path FROM cached_files WHERE id = ?", (file_id,)
    ).fetchone()
    name = row[0] if row and row[0] else f"cached file {file_id}"
    print(
        f"Warning: {name}: {count} cached message(s) could not be decoded and "
        "are left out of the search index until the file is rewritten.",
        file=sys.stderr,
    )


def _index_file(
    conn: sqlite3.Connection, file_id: int, fields: Sequence[str], insert_sql: str
) -> int:
    """Index one file's messages, recording the rowid->file mapping.

    Materialised per file (a few thousand rows at most) so the rowids can be
    written to ROWS_TABLE alongside the FTS insert.
    """
    undecodable: list[int] = []
    rows = list(_rows_for_file(conn, file_id, fields, undecodable))
    if undecodable:
        _report_undecodable(conn, file_id, len(undecodable))
    if not rows:
        return 0
    conn.executemany(insert_sql, rows)
    conn.executemany(
        f"INSERT OR REPLACE INTO {ROWS_TABLE}(rowid, file_id) VALUES(?, ?)",
        [(row[0], file_id) for row in rows],
    )
    return len(rows)


def _delete_file_rows(conn: sqlite3.Connection, file_id: int) -> None:
    """Remove every FTS row belonging to a cached file.

    Uses the ROWS_TABLE mapping rather than `messages`, because callers run
    after the messages have already been replaced or deleted.
    """
    ids = [
        int(row[0])
        for row in conn.execute(
            f"SELECT rowid FROM {ROWS_TABLE} WHERE file_id = ?", (file_id,)
        )
    ]
    if not ids:
        return
    conn.executemany(f"DELETE FROM {FTS_TABLE} WHERE rowid = ?", [(i,) for i in ids])
    conn.execute(f"DELETE FROM {ROWS_TABLE} WHERE file_id = ?", (file_id,))


def ensure_index(
    conn: sqlite3.Connection,
    *,
    index_fields: Sequence[str] = DEFAULT_INDEX_FIELDS,
    progress: Optional[Callable[[int, int], None]] = None,
    rebuild: bool = False,
) -> IndexStatus:
    """Create and populate the index, doing only the work that's missing.

    A full backfill of a 532k-message archive takes ~31 s; keeping an
    already-built index current costs ~180 ms for the largest file in that
    archive, because only changed `cached_files` are re-extracted.

    `progress` is called as `(files_done, files_total)`.
    """
    if not fts5_available():
        return IndexStatus(
            available=False, ready=False, reason="SQLite was built without FTS5"
        )

    fields = tuple(index_fields)
    if not fields:
        raise ValueError("index_fields must not be empty")

    stored_version = _meta_get(conn, "extractor_version")
    stored_fields = _meta_get(conn, "index_fields")
    stale = (
        rebuild
        or not _index_exists(conn)
        or stored_version != str(EXTRACTOR_VERSION)
        or stored_fields != ",".join(fields)
        # An index built under SQLite < 3.43 has no `contentless_delete=1`,
        # and `_create_tables` won't add it to a table that already exists.
        # Once the interpreter can create one, rebuild once so every later
        # incremental update — here and in `reindex_files` — can DELETE.
        or (_contentless_delete_supported() and not _index_delete_supported(conn))
    )
    if stale:
        # The index is derived data and the column set is baked into the
        # virtual table, so a field or extractor change means a fresh table.
        drop_index(conn)
        _create_tables(conn, fields)
        indexed_files: dict[int, float] = {}
    else:
        _create_tables(conn, fields)
        indexed_files = {
            int(row[0]): float(row[1] or 0.0)
            for row in conn.execute(f"SELECT file_id, cached_mtime FROM {FILES_TABLE}")
        }

    current_files = {
        int(row[0]): (int(row[1] or 0), float(row[2] or 0.0))
        for row in conn.execute(
            "SELECT id, message_count, cached_mtime FROM cached_files"
        )
    }

    # A contentless FTS5 table only accepts DELETE when created with
    # `contentless_delete=1` (SQLite >= 3.43; see `_create_tables`). Without
    # it, an incremental update that needs to remove rows — a vanished file,
    # or a rewritten one — would die in `_delete_file_rows` with "cannot
    # DELETE from contentless fts5 table", so fall back to a full rebuild
    # instead: correct on every SQLite, just slower. Ask the table, not the
    # interpreter: the staleness check above has already rebuilt an old table
    # if this SQLite can do better, so reaching here means it genuinely can't.
    if indexed_files and not _index_delete_supported(conn):
        needs_delete = bool(set(indexed_files) - set(current_files)) or any(
            file_id in indexed_files and abs(indexed_files[file_id] - mtime) >= 1e-6
            for file_id, (_, mtime) in current_files.items()
        )
        if needs_delete:
            drop_index(conn)
            _create_tables(conn, fields)
            indexed_files = {}

    # Files that vanished from the cache take their rows with them.
    for gone in set(indexed_files) - set(current_files):
        _delete_file_rows(conn, gone)
        conn.execute(f"DELETE FROM {FILES_TABLE} WHERE file_id = ?", (gone,))

    # New files, plus already-indexed ones the cache has rewritten since.
    todo = [
        file_id
        for file_id, (_, mtime) in current_files.items()
        if file_id not in indexed_files or abs(indexed_files[file_id] - mtime) >= 1e-6
    ]
    total = len(todo)
    now = datetime.now(timezone.utc).isoformat()
    placeholders = ",".join("?" * (len(fields) + 1))
    insert_sql = (
        f"INSERT INTO {FTS_TABLE}(rowid, {', '.join(fields)}) VALUES({placeholders})"
    )

    for done, file_id in enumerate(todo, start=1):
        # Clear the file's old rows first — unconditionally, not only when
        # the snapshot above knew the file: another process may have
        # indexed it since, and a contentless FTS5 table accepts the
        # duplicate rowids without a word. A no-op when there are none.
        _delete_file_rows(conn, file_id)
        _index_file(conn, file_id, fields, insert_sql)
        conn.execute(
            f"INSERT INTO {FILES_TABLE}"
            "(file_id, indexed_at, message_count, cached_mtime) "
            "VALUES(?, ?, ?, ?) ON CONFLICT(file_id) DO UPDATE SET "
            "indexed_at = excluded.indexed_at, "
            "message_count = excluded.message_count, "
            "cached_mtime = excluded.cached_mtime",
            (file_id, now, current_files[file_id][0], current_files[file_id][1]),
        )
        if progress is not None:
            progress(done, total)
        # Commit per file so an interrupted backfill resumes rather than
        # restarting: the files already recorded are simply skipped.
        conn.commit()

    _meta_set(conn, "extractor_version", str(EXTRACTOR_VERSION))
    _meta_set(conn, "index_fields", ",".join(fields))
    _meta_set(conn, "built_at", now)
    _refresh_indexed_count(conn)
    conn.commit()

    if total:
        conn.execute(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES('optimize')")
        conn.commit()

    return index_status(conn)


def auto_index_enabled() -> bool:
    """Whether a conversion should keep an existing index current.

    Maintaining it costs ~25% on a re-conversion in which *every* file
    changed (measured: 3.3 s -> 4.1 s over 7,516 messages); a normal run
    touches a handful of files and the difference is unnoticeable. The cost
    only applies once an index exists at all. Set the env var to 0 to opt
    out and let `serve` catch up instead.
    """
    import os

    value = os.getenv(ENV_AUTO_INDEX)
    if value is None:
        return True
    return value.strip().lower() not in ("0", "false", "no", "off")


# Depth of `deferred_index_maintenance` scopes in this process. A pool
# worker's initializer sets it for the worker's whole life.
_deferred_depth = 0


def index_maintenance_deferred() -> bool:
    """Whether entry writes should leave the index to a later `catch_up_index`.

    Inside a hierarchy pass the answer is yes, in the parent and in every
    project worker: re-indexing a file means decompressing and tokenising
    its messages, and done inside the entry write it runs under the cache
    database's single write lock — the longest thing any writer did while
    holding it (3.4 s of an 11.2 s save on the largest session measured),
    and in a pool it lengthened every sibling's wait. The pass catches up
    once at its end instead, on the parent's connection, with the pool
    gone. Outside a pass (a single-file conversion, the TUI) nothing is
    deferred and the entry write maintains the index as before.
    """
    return _deferred_depth > 0


def defer_index_maintenance() -> None:
    """Defer index maintenance for the rest of this process's life.

    For a pool worker's initializer: the worker only ever runs pass
    conversions, and the parent's catch-up covers them all.
    """
    global _deferred_depth
    _deferred_depth += 1


@contextmanager
def deferred_index_maintenance() -> Iterator[None]:
    """Defer index maintenance for the scope (nests; the outermost restores)."""
    global _deferred_depth
    _deferred_depth += 1
    try:
        yield
    finally:
        _deferred_depth -= 1


def catch_up_index(conn: sqlite3.Connection) -> int:
    """Bring an existing index up to date with `cached_files`; return the
    number of files touched (re-indexed, added or removed).

    The end-of-pass counterpart of `reindex_files`: every file the pass
    rewrote has a new `cached_files.cached_mtime`, so the same comparison
    `ensure_index` makes finds them, and vanished files take their rows
    with them. Builds nothing when no index exists, and leaves an index
    whose table cannot DELETE to the next `ensure_index`, which rebuilds
    it (the same rule `reindex_files` follows).

    One transaction per file, opened with the cache's `write_transaction`
    so each hold on the write lock is one file's tokenising and an
    interrupted catch-up resumes where it stopped.
    """
    if not _index_exists(conn) or not _index_delete_supported(conn):
        return 0
    fields = indexed_fields(conn)
    if not fields:
        return 0

    indexed_files = {
        int(row[0]): float(row[1] or 0.0)
        for row in conn.execute(f"SELECT file_id, cached_mtime FROM {FILES_TABLE}")
    }
    current_files = {
        int(row[0]): (int(row[1] or 0), float(row[2] or 0.0))
        for row in conn.execute(
            "SELECT id, message_count, cached_mtime FROM cached_files"
        )
    }
    gone = set(indexed_files) - set(current_files)
    todo = [
        file_id
        for file_id, (_, mtime) in current_files.items()
        if file_id not in indexed_files or abs(indexed_files[file_id] - mtime) >= 1e-6
    ]
    if not gone and not todo:
        return 0

    placeholders = ",".join("?" * (len(fields) + 1))
    insert_sql = (
        f"INSERT INTO {FTS_TABLE}(rowid, {', '.join(fields)}) VALUES({placeholders})"
    )
    now = datetime.now(timezone.utc).isoformat()
    if gone:
        with write_transaction(conn):
            for file_id in gone:
                _delete_file_rows(conn, file_id)
                conn.execute(f"DELETE FROM {FILES_TABLE} WHERE file_id = ?", (file_id,))
    for file_id in todo:
        with write_transaction(conn):
            # Inside the transaction and unconditional: the snapshot above
            # is stale by the time the lock is held, and a file another
            # process indexed meanwhile would otherwise get its rowids
            # inserted twice (which a contentless table does not refuse).
            _delete_file_rows(conn, file_id)
            _index_file(conn, file_id, fields, insert_sql)
            message_count, mtime = current_files[file_id]
            conn.execute(
                f"INSERT INTO {FILES_TABLE}"
                "(file_id, indexed_at, message_count, cached_mtime) "
                "VALUES(?, ?, ?, ?) ON CONFLICT(file_id) DO UPDATE SET "
                "indexed_at = excluded.indexed_at, "
                "message_count = excluded.message_count, "
                "cached_mtime = excluded.cached_mtime",
                (file_id, now, message_count, mtime),
            )
    with write_transaction(conn):
        _refresh_indexed_count(conn)
    return len(todo) + len(gone)


def reindex_files(
    conn: sqlite3.Connection,
    file_ids: Sequence[int],
    *,
    commit: bool = True,
) -> None:
    """Refresh specific files in place — the incremental maintenance hook.

    Called from `CacheManager.save_cached_entries`, so a plain
    `claude-code-log` run keeps an existing index current without anyone
    asking. Returns immediately when no index exists, so users who never
    run `serve` pay one `sqlite_master` lookup and nothing else.

    Cheap enough for that path: ~180 ms for the largest file in an 8 GB
    archive, and only files the cache actually rewrote are touched. Not
    for a hierarchy pass, though: there the entry write holds the
    database's single write lock, so the pass defers to `catch_up_index`
    (see `index_maintenance_deferred`).

    Pass `commit=False` to join the caller's transaction rather than
    committing on its own.
    """
    if not file_ids or not _index_exists(conn):
        return
    if not _index_delete_supported(conn):
        # Refreshing a file in place means deleting its old rows first, which
        # this table's layout forbids (see `_index_delete_supported`). Leave
        # it alone rather than raising in the middle of someone's conversion:
        # the `cached_mtime` stays as it was, so the next `ensure_index` sees
        # the file as changed and rebuilds the whole index — the same fallback
        # it already takes for a vanished file.
        return
    fields_raw = _meta_get(conn, "index_fields")
    if not fields_raw:
        return
    fields = tuple(f for f in fields_raw.split(",") if f)
    placeholders = ",".join("?" * (len(fields) + 1))
    insert_sql = (
        f"INSERT INTO {FTS_TABLE}(rowid, {', '.join(fields)}) VALUES({placeholders})"
    )
    now = datetime.now(timezone.utc).isoformat()
    for file_id in file_ids:
        _delete_file_rows(conn, file_id)
        _index_file(conn, file_id, fields, insert_sql)
        row = conn.execute(
            "SELECT message_count, cached_mtime FROM cached_files WHERE id = ?",
            (file_id,),
        ).fetchone()
        conn.execute(
            f"INSERT INTO {FILES_TABLE}"
            "(file_id, indexed_at, message_count, cached_mtime) "
            "VALUES(?, ?, ?, ?) ON CONFLICT(file_id) DO UPDATE SET "
            "indexed_at = excluded.indexed_at, "
            "message_count = excluded.message_count, "
            "cached_mtime = excluded.cached_mtime",
            (
                file_id,
                now,
                int(row[0] or 0) if row else 0,
                float(row[1] or 0.0) if row else 0.0,
            ),
        )
    _refresh_indexed_count(conn)
    if commit:
        conn.commit()


# ---------------------------------------------------------------------------
# Querying
# ---------------------------------------------------------------------------


def fts_escape(user_query: str) -> str:
    """Turn arbitrary user text into a valid FTS5 MATCH expression.

    Without this, ordinary input is a hard error: `vis-timeline` raises
    `OperationalError: no such column: timeline`, because a bare hyphen
    reads as FTS5 column-filter/NOT syntax.

    Unquoted words get an **implicit prefix match** (`tokeni` finds
    `tokenizer`), so a half-typed word behaves the way people expect from a
    search box; see `IMPLICIT_PREFIX_MIN_LENGTH` for why short ones don't.
    Double-quoting a word opts out and matches it whole, and double-quoted
    runs are still phrases.
    """
    tokens: list[str] = []
    for raw in re.findall(r'"[^"]*"\*?|\S+', user_query):
        if raw.startswith('"'):
            closing = raw.rfind('"')
            phrase = raw[1:closing]
            suffix = "*" if raw.endswith("*") else ""
            if phrase.strip():
                tokens.append('"' + phrase.replace('"', '""') + '"' + suffix)
            continue
        explicit_prefix = raw.endswith("*") and len(raw) > 1
        term = raw[:-1] if explicit_prefix else raw
        if not term.strip():
            continue
        prefix = explicit_prefix or len(term) >= IMPLICIT_PREFIX_MIN_LENGTH
        tokens.append('"' + term.replace('"', '""') + '"' + ("*" if prefix else ""))
    return " ".join(tokens)


@dataclass
class SearchResult:
    """One hit, already resolved to something the frontend can link to."""

    message_id: int
    project_path: str
    project_slug: str
    session_id: Optional[str]
    message_uuid: Optional[str]
    timestamp: Optional[str]
    type: str
    field: str
    snippet: str
    link: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "project": self.project_slug,
            "project_path": self.project_path,
            "session_id": self.session_id,
            "message_uuid": self.message_uuid,
            "timestamp": self.timestamp,
            "type": self.type,
            "field": self.field,
            "snippet": self.snippet,
            "link": self.link,
        }


def _match_expression(escaped: str, fields: Sequence[str]) -> str:
    """Apply an FTS5 column filter when searching a subset of fields."""
    if not escaped:
        return escaped
    if not fields or set(fields) == set(SEARCH_FIELDS):
        return escaped
    return "{" + " ".join(fields) + "} : (" + escaped + ")"


def _build_query(
    *,
    project_id: Optional[int],
    session_id: Optional[str],
    message_type: Optional[str],
    date_from: Optional[str],
    date_to: Optional[str],
) -> tuple[str, list[Any]]:
    """Build the SELECT, preserving the FTS-outer-loop invariant.

    The `CROSS JOIN` is load-bearing, not stylistic: with a plain JOIN the
    planner drives from `messages` and probes FTS by rowid, which turns a
    2.4 ms project-filtered search into 2,012 ms. `test_search.py` asserts
    the plan.

    Returns the SQL and the filter parameters in placeholder order; the
    caller prepends the MATCH expression and appends LIMIT/OFFSET.
    """
    where: list[str] = [f"f.{FTS_TABLE} MATCH ?"]
    params: list[Any] = []
    if project_id is not None:
        where.append("m.project_id = ?")
        params.append(project_id)
    if session_id is not None:
        where.append("m.session_id = ?")
        params.append(session_id)
    if message_type is not None:
        where.append("m.type = ?")
        params.append(message_type)
    if date_from is not None:
        where.append("m.timestamp >= ?")
        params.append(date_from)
    if date_to is not None:
        where.append("m.timestamp <= ?")
        params.append(date_to)

    sql = (
        "SELECT f.rowid, m.type, m.timestamp, m.session_id, m._uuid, "
        "       m.content, p.project_path "
        f"  FROM {FTS_TABLE} f "
        "  CROSS JOIN messages m ON m.id = f.rowid "
        "  JOIN projects p ON p.id = m.project_id "
        f" WHERE {' AND '.join(where)} "
        " ORDER BY f.rank LIMIT ? OFFSET ?"
    )
    return sql, params


def build_excerpt(text: str, terms: Sequence[str], width: int = 240) -> str:
    """Build a snippet around the first matching term.

    `snippet()` is unavailable on contentless FTS5 tables (it returns NULL
    without erroring), so excerpts are made here from the decompressed BLOB.
    """
    if not text:
        return ""
    lowered = text.lower()
    positions = [
        pos
        for pos in (lowered.find(term.lower()) for term in terms if term)
        if pos >= 0
    ]
    if not positions:
        return text[:width].replace("\n", " ").strip()
    start = max(0, min(positions) - width // 3)
    end = min(len(text), start + width)
    fragment = text[start:end].replace("\n", " ").strip()
    return ("…" if start > 0 else "") + fragment + ("…" if end < len(text) else "")


def project_slug(project_path: str) -> str:
    """The project directory's basename — the only portable part of a path
    stored in the cache.

    Stored paths are `str(Path)` from whatever OS indexed the archive, so a
    Windows archive's paths keep their backslashes. Splitting on '/' alone
    would leave the whole path as the "slug", which then leaks into result
    links as `D:/a/.../projects/-slug/session-….html` — a URL the archive
    server can't resolve.
    """
    return re.split(r"[\\/]", project_path.rstrip("\\/"))[-1]


def _plain_terms(user_query: str) -> list[str]:
    """The literal strings to look for when building an excerpt."""
    terms: list[str] = []
    for raw in re.findall(r'"[^"]*"\*?|\S+', user_query):
        cleaned = raw.strip("*").strip('"').strip()
        if cleaned:
            terms.append(cleaned)
    return terms


def search(
    conn: sqlite3.Connection,
    user_query: str,
    *,
    fields: Sequence[str] = DEFAULT_SEARCH_FIELDS,
    project_id: Optional[int] = None,
    session_id: Optional[str] = None,
    message_type: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 20,
    offset: int = 0,
) -> list[SearchResult]:
    """Run a search and return linkable results with excerpts."""
    escaped = fts_escape(user_query)
    if not escaped:
        return []
    if not _index_exists(conn):
        raise RuntimeError("search index has not been built")

    match = _match_expression(escaped, fields)
    sql, filter_params = _build_query(
        project_id=project_id,
        session_id=session_id,
        message_type=message_type,
        date_from=date_from,
        date_to=date_to,
    )
    params: list[Any] = [match, *filter_params, limit, offset]

    terms = _plain_terms(user_query)
    results: list[SearchResult] = []
    for row in conn.execute(sql, params):
        row_id, msg_type, timestamp, sess_id, uuid, blob, project_path = row
        extracted = extract_search_text(decode_entry(blob))
        matched_field = next(
            (
                name
                for name in fields
                if extracted.get(name)
                and any(t.lower() in extracted[name].lower() for t in terms)
            ),
            # Fall back to whichever group has content: the FTS tokenizer can
            # match where a naive substring scan doesn't (diacritics folding).
            next((name for name in fields if extracted.get(name)), "text"),
        )
        slug = project_slug(project_path)
        results.append(
            SearchResult(
                message_id=int(row_id),
                project_path=project_path,
                project_slug=slug,
                session_id=sess_id,
                message_uuid=uuid,
                timestamp=timestamp,
                type=msg_type,
                field=matched_field,
                snippet=build_excerpt(extracted.get(matched_field, ""), terms),
                link=build_link(slug, sess_id, uuid, msg_type, user_query),
            )
        )
    return results


def count_matches(
    conn: sqlite3.Connection,
    user_query: str,
    *,
    fields: Sequence[str] = DEFAULT_SEARCH_FIELDS,
) -> int:
    """Total matches, ignoring row filters — cheap even on huge result sets."""
    escaped = fts_escape(user_query)
    if not escaped or not _index_exists(conn):
        return 0
    match = _match_expression(escaped, fields)
    row = conn.execute(
        f"SELECT count(*) FROM {FTS_TABLE} WHERE {FTS_TABLE} MATCH ?", (match,)
    ).fetchone()
    return int(row[0]) if row else 0


def build_link(
    project_slug: str,
    session_id: Optional[str],
    message_uuid: Optional[str],
    message_type: str,
    user_query: str,
) -> str:
    """Build the deep link for a hit.

    `?uuid=` anchors the message card and `&q=` lets the page's existing
    search open the collapsed `<details>` the match may sit inside — in a
    sample of real hits, 5 of 8 matched text inside a closed block, so the
    uuid alone lands on the card but not on the match.

    Types that render no message card get a session-level link instead of a
    uuid that would resolve to nothing.
    """
    from urllib.parse import quote

    from .utils import relative_href

    # Both ids come from the archive (a directory name, a transcript's
    # sessionId), so the path is quoted and kept relative: the search
    # page writes it into an href.
    if not session_id:
        return relative_href(f"{project_slug}/")
    base = relative_href(f"{project_slug}/session-{session_id}.html")
    params: list[str] = []
    if message_uuid and message_type not in SESSION_ONLY_TYPES:
        params.append(f"uuid={quote(message_uuid)}")
    if user_query.strip():
        params.append(f"q={quote(user_query)}")
    return base + ("?" + "&".join(params) if params else "")
