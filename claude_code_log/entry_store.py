"""Per-conversion store of parsed transcript entries.

A conversion that refreshes the cache incrementally materialises the same
entries up to three times: ``_incremental_cache_refresh`` parses each
modified file from source, then the closure load
(``_load_sessions_partial``) and the session-scoped render
(``_load_stale_session_transcripts``) each rebuild those same entries
from the rows just written — ``zlib.decompress`` + ``json.loads`` +
Pydantic validation, once per consumer. On a 39.7 MB session file that
was 488 ms + 129 ms + 141 ms of a 1.1 s watch tick, all three
proportional to the *file* rather than to the handful of appended lines
(work/watch-mode.md, C14).

This store keeps the list the first pass already produced and serves it
to the other two.

Scope and lifetime are deliberately narrow — the same posture as
``fragment_store.py``, one layer down:

- **One store per conversion, threaded explicitly.** Never a global and
  never hung off ``CacheManager``, which long-lived hosts (the TUI) keep
  across many conversions. A store cannot outlive the conversion that
  made it.
- **Only the incremental-refresh path fills it.** ``put`` is called from
  ``_incremental_cache_refresh`` alone, with the files it just parsed, so
  a cold or full conversion never stores anything and its residency is
  unchanged. The streaming page loads (application_model.md § 2.13)
  deliberately do *not* get a store: their whole point is that a page's
  entries are dropped before the next page loads, and a store spanning
  pages would pin every one of them. What this holds is therefore bounded
  by *what changed*, not by the archive.
- **Hits are verified against the file.** ``get`` re-stats and compares
  ``(size, mtime_ns)`` — plus the fingerprint of the sub-agent transcripts
  spliced into it — against the stamp captured *before* the parse; any
  mismatch declines to the cache. A stamp taken before the parse can only
  be older than the entries describe, so a file that grew mid-parse
  declines rather than serving a list that does not match its stamp.
- **Handouts are shallow copies.** The pipeline reassigns entries'
  fields in place — ``_integrate_agent_entries`` appends ``#agent-{id}``
  to ``sessionId`` (not idempotent), dedup re-parents around dropped
  copies, sub-agent links set ``spawnedAgentId`` — and each consumer must
  see the entries as parsed. Serving the same objects twice would let one
  consumer's reassignments leak into another's view, so ``get`` hands out
  a new list of new entry objects (``copy.copy``), whose values are the
  held entries' own. The contract that buys: **a consumer may reassign
  an entry's fields but never change a value it holds in place** (a
  message's content list, a tool result's dict). Nothing in the pipeline
  does, and ``TestHandoutContract`` holds every held list against its
  stored state across watch ticks to keep it so. Plugins can't be held to
  it, so ``plugins.apply_transformers`` gives them a deep copy. Handouts used to be
  deep copies, safe by construction and measured at 2.0 ms for a
  207-entry session; but deep-copying is per object, and a 22k-entry
  session took 243 ms a handout, three handouts a tick, against 34 ms
  shallow.

The store is a pure performance feature: a conversion with no store (or
a declined ``put``) behaves exactly as before.
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from hashlib import blake2b
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from .models import TranscriptEntry

FileStamp = tuple[int, int, str]
"""``(size, mtime_ns, sub-agent fingerprint)`` — the identity a stored list
is pinned to (see :func:`stamp_file`)."""

# Prefix hashing reads the file, so the digest is chosen for speed over
# collision margin beyond what a local cache needs: 16 bytes of BLAKE2b
# runs at ~1.2 GB/s, i.e. 32 ms over a 39.7 MB session — against 143 ms
# to re-parse the same bytes, which is what it buys.
_HASH_DIGEST_SIZE = 16
_READ_CHUNK = 1 << 20


def new_hasher() -> Any:
    """A fresh hasher for prefix identity."""
    return blake2b(digest_size=_HASH_DIGEST_SIZE)


def read_prefix_and_tail(path: Path, prefix_len: int, hasher: Any) -> Optional[bytes]:
    """Feed the first ``prefix_len`` bytes into ``hasher``; return the rest.

    None when the file is shorter than ``prefix_len`` (truncated or
    replaced) or unreadable — both of which mean "no usable prefix", and
    the caller re-reads from the top.
    """
    try:
        with path.open("rb") as fh:
            remaining = prefix_len
            while remaining > 0:
                chunk = fh.read(min(_READ_CHUNK, remaining))
                if not chunk:
                    return None
                hasher.update(chunk)
                remaining -= len(chunk)
            return fh.read()
    except OSError:
        return None


@dataclass
class HeldPrefix:
    """Entries covering the first ``prefix_len`` bytes of a source file.

    ``entries`` are the *pre-post-processing* parse products — before
    subagent meta linking, prompt-hash linking and agent-block splicing,
    all of which are whole-file functions re-run over the concatenated
    list. They cost 0.1 ms together on the reference file, so re-running
    them is free; reusing their *output* would not be sound, because a
    new sidecar can relink an entry that was parsed ticks ago.

    ``line_count`` continues the line numbering that parse warnings quote.
    ``image_chars`` is how much of the prefix the entries do not hold
    (`image_store.take_images`): what the parse resuming from it starts
    its count at, and what the store does not charge for.
    """

    prefix_len: int
    digest: bytes
    entries: list["TranscriptEntry"] = field(default_factory=list["TranscriptEntry"])
    agent_ids: set[str] = field(default_factory=set[str])
    line_count: int = 0
    image_chars: int = 0

    @property
    def resident_len(self) -> int:
        """What the store charges for it: the prefix less its images."""
        return max(0, self.prefix_len - self.image_chars)


# Total source bytes the store will hold before evicting in insertion
# order. It only ever holds files a refresh actually parsed, so this is a
# backstop against a pathological closure, not a tuning knob.
DEFAULT_BUDGET_BYTES = 256 * 1024 * 1024

# A parsed transcript costs roughly 3x its bytes on disk in RAM
# (CONTRIBUTING, "A note on memory"). Require headroom well above that
# before holding one, so a tight machine keeps today's footprint instead
# of trading into swap for 270 ms.
MIN_AVAILABLE_MEMORY_PER_FILE_BYTE = 6.0


def entry_store_enabled() -> bool:
    """Whether the entry store may be used, per the environment.

    ``CLAUDE_CODE_LOG_ENTRY_STORE=0`` (or ``off``/``false``) disables it,
    mirroring the branch's other kill switches — for bisecting a
    rendering difference, not for tuning.
    """
    value = os.environ.get("CLAUDE_CODE_LOG_ENTRY_STORE", "").strip().lower()
    return value not in ("0", "off", "false")


def entry_store_forced() -> bool:
    """Whether the environment *explicitly* asks for the store.

    An explicit ``=1`` (or ``on``/``true``) overrides the memory valve in
    :meth:`ParsedEntryStore.put`. Unset means "enabled, but let the valve
    decide".
    """
    value = os.environ.get("CLAUDE_CODE_LOG_ENTRY_STORE", "").strip().lower()
    return value in ("1", "on", "true")


def stamp_file(
    path: Path, scope: Optional[frozenset[str]] = None
) -> Optional[FileStamp]:
    """``(size, mtime_ns, sub-agent fingerprint)`` for ``path``, or None.

    The fingerprint (``cache.subagents_fingerprint``) is part of the
    identity because a parsed trunk is not only its own lines: the parse
    splices its sub-agents' transcripts in. A **running** sub-agent
    appends to ``<stem>/subagents/agent-<id>.jsonl`` while the trunk sits
    still, so a trunk-only stamp kept matching and a held list — kept
    across ``watch`` / ``serve --watch`` ticks — served the agent's block
    as it was one tick earlier, forever behind (work/minimal-theme-dag.md
    P7b). ``scope`` narrows an agent file's sibling transcripts to the
    ones its parse spliced, as the cache row does. None if the file can't
    be stat'd.
    """
    from .cache import subagents_fingerprint

    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns, subagents_fingerprint(path, scope))


@dataclass
class PendingStamp:
    """A stamp taken before a parse, completed once the parse says which
    sibling transcripts it spliced (``cache.SubagentsSnapshot``)."""

    size: int
    mtime_ns: int
    snapshot: Any  # cache.SubagentsSnapshot

    @classmethod
    def take(cls, path: Path) -> Optional[PendingStamp]:
        from .cache import SubagentsSnapshot

        try:
            st = path.stat()
        except OSError:
            return None
        return cls(st.st_size, st.st_mtime_ns, SubagentsSnapshot(path))

    def finish(self, path: Path, entries: list[TranscriptEntry]) -> FileStamp:
        from .cache import spliced_agent_scope

        scope = spliced_agent_scope(path, entries)
        return (self.size, self.mtime_ns, self.snapshot.fingerprint(scope))


def _handout(entries: list["TranscriptEntry"]) -> list["TranscriptEntry"]:
    """New entry objects holding the same values (see the module docstring)."""
    return [copy.copy(entry) for entry in entries]


class ParsedEntryStore:
    """Entries a conversion has already parsed, keyed by source file."""

    def __init__(self, budget_bytes: int = DEFAULT_BUDGET_BYTES) -> None:
        self._budget = budget_bytes
        # path -> (stamp, entries, bytes charged)
        self._held: dict[str, tuple[FileStamp, list["TranscriptEntry"], int]] = {}
        self._prefixes: dict[str, HeldPrefix] = {}
        self._bytes = 0
        self.hits = 0
        self.misses = 0
        self.declines = 0
        self.prefix_hits = 0
        self.prefix_misses = 0

    # ---- prefixes (across ticks) -----------------------------------------

    def put_prefix(
        self,
        path: Path,
        prefix_len: int,
        digest: bytes,
        entries: list["TranscriptEntry"],
        agent_ids: set[str],
        line_count: int,
        *,
        image_chars: int = 0,
    ) -> None:
        """Hold ``entries`` as the parse of ``path``'s first ``prefix_len`` bytes.

        Copied on the way in (shallowly, see the module docstring),
        because the caller goes on to run post-processing that reassigns
        entries' fields and a later tick must resume from the state
        before it.

        Charged against the same budget as :meth:`put`, and for the same
        reason twice over: a ``watch`` owns one store for the life of the
        loop, so every trunk file touched over a long session would
        otherwise pin its parsed entries forever — and the per-file
        memory valve, which only ever sees one file, cannot notice the
        total.
        """
        if prefix_len <= 0 or not entries:
            return
        held = HeldPrefix(
            prefix_len=prefix_len,
            digest=digest,
            agent_ids=set(agent_ids),
            line_count=line_count,
            image_chars=image_chars,
        )
        size = held.resident_len
        if size > self._budget or not self._has_memory_for(size):
            self.declines += 1
            self.drop_prefix(path)
            return
        self.drop_prefix(path)
        held.entries = _handout(entries)
        self._bytes += size
        self._prefixes[str(path)] = held
        self._evict_to_budget()

    def get_prefix(self, path: Path) -> Optional[HeldPrefix]:
        """The held prefix for ``path``, entries copied, or None.

        The digest is **not** checked here — verifying it means hashing
        the file's first ``prefix_len`` bytes, which the caller does
        anyway on its way to reading the tail. The caller compares and
        calls :meth:`drop_prefix` on a mismatch.
        """
        held = self._prefixes.get(str(path))
        if held is None:
            return None
        return HeldPrefix(
            prefix_len=held.prefix_len,
            digest=held.digest,
            entries=_handout(held.entries),
            agent_ids=set(held.agent_ids),
            line_count=held.line_count,
            image_chars=held.image_chars,
        )

    def drop_prefix(self, path: Path) -> None:
        """Forget the held prefix — its file no longer starts with those bytes."""
        dropped = self._prefixes.pop(str(path), None)
        if dropped is not None:
            self._bytes -= dropped.resident_len

    def forget(self, path: Path) -> None:
        """Hold nothing for ``path``: neither its entries nor its prefix.

        For a refresh that failed to commit (see `ensure_fresh_cache`):
        what it put here describes rows the cache never received, and a
        later refresh that trusted it would skip writing them.
        """
        dropped = self._held.pop(str(path), None)
        if dropped is not None:
            self._bytes -= dropped[2]
        self.drop_prefix(path)

    # ---- writing ---------------------------------------------------------

    def put(
        self,
        path: Path,
        stamp: Optional[FileStamp],
        entries: list["TranscriptEntry"],
        *,
        image_chars: int = 0,
    ) -> None:
        """Hold ``entries`` for ``path``, pinned to ``stamp``.

        ``stamp`` must be the file's identity as captured *before* the
        parse (see the module docstring); None — an unstattable file —
        declines, as does an empty list, since there is nothing to save.
        ``image_chars`` is how much of the file the entries do not hold
        (images, `image_store.take_images`), which the store does not
        charge for.
        """
        if stamp is None or not entries:
            return
        size = max(0, stamp[0] - image_chars)
        if size > self._budget:
            self.declines += 1
            return
        if not self._has_memory_for(size):
            self.declines += 1
            return

        key = str(path)
        existing = self._held.pop(key, None)
        if existing is not None:
            self._bytes -= existing[2]
        self._held[key] = (stamp, entries, size)
        self._bytes += size
        self._evict_to_budget()

    def _has_memory_for(self, size: int) -> bool:
        """Whether the machine has room to hold a file of ``size`` bytes."""
        if entry_store_forced():
            return True
        from .render_pool import available_memory_bytes

        available = available_memory_bytes()
        if available is None:  # unreadable probe — don't second-guess it
            return True
        return available >= size * MIN_AVAILABLE_MEMORY_PER_FILE_BYTE

    def _evict_to_budget(self) -> None:
        """Drop oldest entries until the held source bytes fit the budget.

        Whole-file entries go first: they serve the conversion that is
        running now and the cache can rebuild them, whereas a prefix is
        the only thing standing between the next tick and re-parsing a
        file's whole history. Both are pure performance either way.
        """
        while self._bytes > self._budget and self._held:
            _key, (_stamp, _entries, charged) = next(iter(self._held.items()))
            self._held.pop(_key)
            self._bytes -= charged
        while self._bytes > self._budget and self._prefixes:
            key = next(iter(self._prefixes))
            self._bytes -= self._prefixes.pop(key).resident_len

    # ---- reading ---------------------------------------------------------

    def get(self, path: Path) -> Optional[list["TranscriptEntry"]]:
        """The stored entries for ``path``, or None to fall back to the cache.

        Declines whenever the file's current stamp (size, mtime_ns and its
        sub-agents' fingerprint) differs from the one the entries were
        pinned to — the file or a sub-agent transcript spliced into it
        changed under us, so the cache (which the refresh has just
        rewritten) is the authority, not this.
        """
        held = self._held.get(str(path))
        if held is None:
            self.misses += 1
            return None
        stamp, entries, _charged = held
        from .cache import fingerprint_scope

        if stamp_file(path, fingerprint_scope(stamp[2])) != stamp:
            self.misses += 1
            return None
        self.hits += 1
        # Copied, because consumers reassign fields: see the module docstring.
        return _handout(entries)

    # ---- introspection ---------------------------------------------------

    @property
    def held_bytes(self) -> int:
        """Source bytes currently pinned, less their images (the residency
        this store adds)."""
        return self._bytes

    def stats_line(self) -> str:
        return (
            f"entry store: {self.hits} hit(s), {self.misses} miss(es), "
            f"{self.declines} decline(s), {self._bytes / 1e6:.1f} MB held"
        )
