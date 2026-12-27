"""Opt-in client bridge for the local Claude-Mem (:37777) worker and MCP config.

Implements verified ``thedotmack/claude-mem`` HTTP worker routes with:
- Loopback-only URL validation (unless ``allow_remote=True`` is explicitly set).
- Disabled HTTP redirects, disabled environment proxies, zero browser headers,
  and ``User-Agent: claude-mem-claude-code-log/0.1.0``.
- Recursive ``<private>`` tag and secret redaction prior to opt-in memory saves.
- Fail-closed project isolation and read-side ``project`` filtering.
- Graceful offline / truncation / non-2xx degradation on read and save routes.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Optional, cast

USER_AGENT = "claude-mem-claude-code-log/0.1.0"
DEFAULT_WORKER_URL = "http://127.0.0.1:37777"
DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_ALLOWED_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MiB

PINNED_MCP_PACKAGE = "claude-mem@17.18.1"
HOSTED_MCP_URL = "https://cmem.ai/api/mcp"
HOSTED_OAUTH_REGISTER_URL = "https://cmem.ai/oauth/register"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CONTROL_CHARS_RE = re.compile(r"[\r\n\x00]")
_USER_PROMPT_HEADING_RE = re.compile(r"User Prompt #\d+", re.IGNORECASE)
_OBS_ID_HASH_RE = re.compile(r"(?<![A-Za-z0-9_])#(\d+)\b")

# <private> tag scanner tokens and secret redaction patterns.
# Non-alphanumeric boundaries (?<![A-Za-z0-9]) / (?![A-Za-z0-9]) catch
# Markdown-wrapped secrets like _sk-..._.
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_BEARER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])Bearer\s+[A-Za-z0-9._~+/=-]+(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_API_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    r"sk-[A-Za-z0-9_-]{7,}[A-Za-z0-9]"
    r"|gh[pousr]_[A-Za-z0-9_]{7,}[A-Za-z0-9]"
    r"|github_pat_[A-Za-z0-9_]{7,}[A-Za-z0-9]"
    r"|AIza[A-Za-z0-9_-]{15,}[A-Za-z0-9_-]"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[bpas]-[A-Za-z0-9-]{7,}[A-Za-z0-9]"
    r")(?![A-Za-z0-9])"
)


class ClaudeMemError(ValueError):
    """Raised on fail-closed configuration or validation violations."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP 3xx redirects without following them."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> Optional[urllib.request.Request]:
        del newurl
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"HTTP redirect refused ({code}: {msg})",
            headers,
            fp,
        )


def _reject_control_chars(value: str, field_name: str) -> str:
    if _CONTROL_CHARS_RE.search(value):
        raise ClaudeMemError(f"{field_name} must not contain CR, LF, or NUL bytes")
    return value


def validate_project(project: Optional[str]) -> str:
    """Validate and return a non-empty project name, failing closed."""
    if not isinstance(project, str):
        raise ClaudeMemError("project is required and must be a non-empty string")
    _reject_control_chars(project, "project")
    cleaned = project.strip()
    if not cleaned:
        raise ClaudeMemError("project must not be empty or whitespace-only")
    return cleaned


def project_from_directory(path: str | Path) -> str:
    """Derive a collision-resistant project slug ``<basename>-<sha256_8>``."""
    resolved = Path(path).resolve()
    base = resolved.name or "root"
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:8]
    return f"{base}-{digest}"


def validate_worker_url(
    worker_url: str, *, allow_remote: bool = False, has_credentials: bool = False
) -> str:
    """Validate that ``worker_url`` is http(s) and loopback unless ``allow_remote``."""
    if not worker_url.strip():
        raise ClaudeMemError("worker_url must be a non-empty URL string")
    _reject_control_chars(worker_url, "worker_url")
    raw = worker_url.strip()
    parsed = urllib.parse.urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ClaudeMemError(f"worker_url scheme must be http or https, got {scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ClaudeMemError("worker_url must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ClaudeMemError("worker_url must not contain query or fragment")

    hostname = parsed.hostname
    if not hostname:
        raise ClaudeMemError("worker_url must include a valid hostname")

    host_lower = hostname.lower()
    is_loopback = host_lower in _LOOPBACK_HOSTS
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(host_lower).is_loopback
        except ValueError:
            is_loopback = False

    if not allow_remote and not is_loopback:
        raise ClaudeMemError(
            f"non-loopback worker_url {hostname!r} rejected unless allow_remote=True"
        )
    if has_credentials and not is_loopback and scheme != "https":
        raise ClaudeMemError(
            "non-loopback worker_url with credentials requires https://"
        )

    path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit((scheme, parsed.netloc, path, "", ""))


def _validate_token(token: Optional[str]) -> Optional[str]:
    if token is None:
        return None
    _reject_control_chars(token, "token")
    stripped = token.strip()
    return stripped or None


@dataclass(frozen=True)
class _PrivateTagToken:
    kind: str  # "open", "self_close", or "close"
    start: int
    end: int
    closed_angle: bool


def _scan_private_tags(text: str) -> list[_PrivateTagToken]:
    """Scan ``<private ...>`` and ``</private ...>`` tags in linear time.

    Tracks single/double quotes inside tag attributes so quoted ``<`` or ``>``
    characters (e.g. ``<private reason="x<y">``) never break tag matching.
    Searches directly on ``text`` so Unicode case-expansion (e.g. ``İ``)
    never shifts character offsets.
    """
    n = len(text)
    tokens: list[_PrivateTagToken] = []
    i = 0
    while i < n:
        idx = text.find("<", i)
        if idx == -1:
            break
        open_cand = text[idx : idx + 8]
        close_cand = text[idx : idx + 9]
        if open_cand.isascii() and open_cand.lower() == "<private":
            kind_base = "open"
            after_name = idx + 8
        elif close_cand.isascii() and close_cand.lower() == "</private":
            kind_base = "close"
            after_name = idx + 9
        else:
            i = idx + 1
            continue

        if after_name < n and not (
            text[after_name].isspace() or text[after_name] in (">", "/")
        ):
            i = idx + 1
            continue

        j = after_name
        quote: Optional[str] = None
        closed_angle = False
        self_closing = False
        while j < n:
            ch = text[j]
            if quote is not None:
                if ch == quote:
                    quote = None
                j += 1
            elif ch in ('"', "'"):
                quote = ch
                j += 1
            elif ch == ">":
                closed_angle = True
                self_closing = (
                    kind_base == "open" and j > after_name and text[j - 1] == "/"
                )
                j += 1
                break
            elif ch == "<":
                break
            else:
                j += 1

        kind = "self_close" if self_closing else kind_base
        tokens.append(
            _PrivateTagToken(kind=kind, start=idx, end=j, closed_angle=closed_angle)
        )
        i = j
    return tokens


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _apply_removals(text: str, spans: list[tuple[int, int]]) -> str:
    merged = _merge_spans(spans)
    if not merged:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end in merged:
        if cursor < start:
            parts.append(text[cursor:start])
        cursor = max(cursor, end)
    if cursor < len(text):
        parts.append(text[cursor:])
    return "".join(parts)


def _stray_may_bridge_split_tag(text: str, start: int) -> bool:
    window = text[max(0, start - 16) : start]
    lt_pos = window.rfind("<")
    if lt_pos == -1:
        return False
    gt_pos = window.rfind(">")
    return lt_pos > gt_pos


def strip_private_tags(text: str) -> str:
    """Iteratively strip nested, stray-closing, and unclosed ``<private>`` tags."""
    current = text
    max_stray_iters = 32
    for iteration in range(max_stray_iters + 4):
        tokens = _scan_private_tags(current)
        if not tokens:
            break

        open_stack: list[int] = []
        matched_spans: list[tuple[int, int]] = []
        stray_closes: list[tuple[int, int]] = []
        unclosed_start: Optional[int] = None

        for tok in tokens:
            if tok.kind == "self_close":
                matched_spans.append((tok.start, tok.end))
            elif tok.kind == "open":
                if tok.closed_angle:
                    open_stack.append(tok.start)
                else:
                    if unclosed_start is None:
                        unclosed_start = tok.start
                    break
            else:  # "close"
                if open_stack:
                    open_pos = open_stack.pop()
                    matched_spans.append((open_pos, tok.end))
                else:
                    stray_closes.append((tok.start, tok.end))

        if unclosed_start is None and open_stack:
            unclosed_start = open_stack[0]

        if unclosed_start is not None:
            matched_spans.append((unclosed_start, len(current)))

        if matched_spans:
            updated = _apply_removals(current, matched_spans)
            if updated == current:
                break
            current = updated
            continue

        if stray_closes:
            if iteration < max_stray_iters:
                bridging = next(
                    (
                        span
                        for span in stray_closes
                        if _stray_may_bridge_split_tag(current, span[0])
                    ),
                    None,
                )
                to_remove = [bridging] if bridging is not None else stray_closes
            else:
                to_remove = stray_closes
            updated = _apply_removals(current, to_remove)
            if updated == current:
                break
            current = updated
            continue

        break
    else:
        if _scan_private_tags(current):
            raise ClaudeMemError(
                "private-tag redaction exceeded maximum iterations; refusing potentially unredacted content"
            )
    return current


def redact_secrets(text: str) -> str:
    """Strip ``<private>`` tags and scrub Bearer tokens, API keys, and PEM blocks."""
    cleaned = strip_private_tags(text)
    cleaned = _PEM_PRIVATE_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", cleaned)
    cleaned = _BEARER_TOKEN_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _API_KEY_RE.sub("[REDACTED]", cleaned)
    return cleaned


def redact_value(value: Any) -> Any:
    """Recursively redact strings, dict keys, and dict/list/tuple values."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        mapping = cast(Mapping[Any, Any], value)
        redacted: dict[Any, Any] = {}
        for k, v in mapping.items():
            clean_key = redact_secrets(k) if isinstance(k, str) else k
            redacted[clean_key] = redact_value(v)
        return redacted
    if isinstance(value, list):
        items = cast(list[Any], value)
        return [redact_value(item) for item in items]
    if isinstance(value, tuple):
        items_tuple = cast(tuple[Any, ...], value)
        return tuple(redact_value(item) for item in items_tuple)
    return value


def _filter_items_by_project(
    items: Sequence[Any], project: str
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        item = cast(dict[str, Any], raw)
        item_project = item.get("project")
        if not isinstance(item_project, str) or item_project.strip() != project:
            continue
        filtered.append(item)
    return filtered


def _extract_observation_ids(
    payload: Any, *, project: Optional[str] = None
) -> list[int]:
    """Extract observation IDs while ignoring ``User Prompt #<n>`` headings."""
    ids: list[int] = []
    seen: set[int] = set()

    def _add(val: Any) -> None:
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            if val not in seen:
                seen.add(val)
                ids.append(val)

    def _matches_project(entry: dict[str, Any]) -> bool:
        if project is None:
            return True
        item_project = entry.get("project")
        return item_project is None or str(item_project) == project

    def _scan_text(text: str) -> None:
        cleaned = _USER_PROMPT_HEADING_RE.sub("", text)
        for match in _OBS_ID_HASH_RE.finditer(cleaned):
            digits = match.group(1)
            if len(digits) > 19:
                continue
            try:
                _add(int(digits))
            except ValueError:
                continue

    if isinstance(payload, dict):
        obj = cast(dict[str, Any], payload)
        for key in ("observations", "items", "results", "timeline"):
            entries = obj.get(key)
            if isinstance(entries, list):
                for entry in cast(list[Any], entries):
                    if isinstance(entry, dict):
                        entry_dict = cast(dict[str, Any], entry)
                        entry_type = str(entry_dict.get("type", "")).lower()
                        if entry_type in ("prompt", "user_prompt"):
                            continue
                        if not _matches_project(entry_dict):
                            continue
                        _add(entry_dict.get("id"))
        for text_key in ("text", "markdown", "summary", "content"):
            val = obj.get(text_key)
            if isinstance(val, str):
                _scan_text(val)
            elif isinstance(val, list):
                for block in cast(list[Any], val):
                    if isinstance(block, dict):
                        block_text = cast(dict[str, Any], block).get("text")
                        if isinstance(block_text, str):
                            _scan_text(block_text)
    elif isinstance(payload, list):
        for entry in cast(list[Any], payload):
            if isinstance(entry, dict):
                entry_dict = cast(dict[str, Any], entry)
                entry_type = str(entry_dict.get("type", "")).lower()
                if entry_type not in ("prompt", "user_prompt") and _matches_project(
                    entry_dict
                ):
                    _add(entry_dict.get("id"))
    elif isinstance(payload, str):
        _scan_text(payload)
    return ids


@dataclass(frozen=True)
class ClaudeMemConfig:
    """Configuration for connecting to a local Claude-Mem worker."""

    project: str
    worker_url: str = DEFAULT_WORKER_URL
    token: Optional[str] = None
    allow_save: bool = False
    allow_remote: bool = False
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES

    def __post_init__(self) -> None:
        object.__setattr__(self, "project", validate_project(self.project))
        validated_token = _validate_token(self.token)
        object.__setattr__(self, "token", validated_token)
        object.__setattr__(
            self,
            "worker_url",
            validate_worker_url(
                self.worker_url,
                allow_remote=self.allow_remote,
                has_credentials=validated_token is not None,
            ),
        )
        if self.timeout_seconds <= 0:
            raise ClaudeMemError("timeout_seconds must be positive")
        if (
            self.max_response_bytes <= 0
            or self.max_response_bytes > MAX_ALLOWED_RESPONSE_BYTES
        ):
            raise ClaudeMemError(
                f"max_response_bytes must be between 1 and {MAX_ALLOWED_RESPONSE_BYTES}"
            )


@dataclass(frozen=True)
class ClaudeMemHealth:
    """Structured result from ``GET /api/health``."""

    ok: bool
    offline: bool = False
    status_code: Optional[int] = None
    status: str = ""
    raw: dict[str, Any] = field(default_factory=lambda: dict[str, Any]())
    error: Optional[str] = None


@dataclass(frozen=True)
class ClaudeMemSearchResult:
    """Structured result from ``GET /api/search`` or ``POST /api/context/semantic``."""

    ok: bool
    offline: bool = False
    items: list[dict[str, Any]] = field(default_factory=lambda: list[dict[str, Any]]())
    context: str = ""
    observation_ids: list[int] = field(default_factory=lambda: list[int]())
    raw: Any = None
    error: Optional[str] = None


@dataclass(frozen=True)
class ClaudeMemTimelineResult:
    """Structured result from ``GET /api/timeline``."""

    ok: bool
    offline: bool = False
    observation_ids: list[int] = field(default_factory=lambda: list[int]())
    items: list[dict[str, Any]] = field(default_factory=lambda: list[dict[str, Any]]())
    raw: Any = None
    error: Optional[str] = None


@dataclass(frozen=True)
class ClaudeMemBatchResult:
    """Structured result from ``POST /api/observations/batch``."""

    ok: bool
    offline: bool = False
    observations: list[dict[str, Any]] = field(
        default_factory=lambda: list[dict[str, Any]]()
    )
    raw: Any = None
    error: Optional[str] = None


@dataclass(frozen=True)
class ClaudeMemSaveResult:
    """Structured result from opt-in ``POST /api/memory/save``."""

    ok: bool
    saved: bool
    skipped: bool = False
    offline: bool = False
    observation_id: Optional[int] = None
    raw: Any = None
    error: Optional[str] = None


@dataclass(frozen=True)
class _HttpResponse:
    ok: bool
    offline: bool
    status_code: Optional[int]
    payload: Any
    error: Optional[str]


class ClaudeMemClient:
    """Opt-in HTTP client for the local Claude-Mem (:37777) worker API."""

    def __init__(self, config: ClaudeMemConfig) -> None:
        self.config = config
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )

    def _build_headers(self, *, include_auth: bool, has_body: bool) -> dict[str, str]:
        headers: dict[str, str] = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        if include_auth and self.config.token:
            headers["X-Claude-Mem-Token"] = self.config.token
            headers["Authorization"] = f"Bearer {self.config.token}"
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Any]] = None,
        body: Optional[Mapping[str, Any]] = None,
        include_auth: bool = True,
    ) -> _HttpResponse:
        url = f"{self.config.worker_url}{path}"
        if query:
            clean_params: dict[str, str] = {
                str(k): str(v) for k, v in query.items() if v is not None
            }
            if clean_params:
                url = f"{url}?{urllib.parse.urlencode(clean_params)}"

        data_bytes: Optional[bytes] = None
        if body is not None:
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")

        headers = self._build_headers(
            include_auth=include_auth, has_body=data_bytes is not None
        )
        req = urllib.request.Request(
            url, data=data_bytes, headers=headers, method=method
        )

        try:
            with self._opener.open(req, timeout=self.config.timeout_seconds) as resp:
                status_code = cast(Optional[int], getattr(resp, "status", None))
                if status_code is not None and not (200 <= status_code < 300):
                    return _HttpResponse(
                        ok=False,
                        offline=False,
                        status_code=status_code,
                        payload=None,
                        error=f"Unexpected HTTP status {status_code}",
                    )
                resp_headers = cast(
                    Optional[http.client.HTTPMessage], getattr(resp, "headers", None)
                )
                raw_cl_values: list[str] = (
                    [str(val) for val in (resp_headers.get_all("Content-Length") or [])]
                    if resp_headers is not None
                    else []
                )
                expected_content_length: Optional[int] = None
                if raw_cl_values:
                    parsed_lengths: set[int] = set()
                    for raw_cl in raw_cl_values:
                        for part in raw_cl.split(","):
                            part_stripped = part.strip()
                            if not part_stripped or not part_stripped.isdigit():
                                return _HttpResponse(
                                    ok=False,
                                    offline=False,
                                    status_code=status_code,
                                    payload=None,
                                    error=f"Invalid Content-Length header: {raw_cl!r}",
                                )
                            normalized_cl = part_stripped.lstrip("0") or "0"
                            if len(normalized_cl) > 20:
                                return _HttpResponse(
                                    ok=False,
                                    offline=False,
                                    status_code=status_code,
                                    payload=None,
                                    error=f"Invalid Content-Length header: {raw_cl!r}",
                                )
                            try:
                                parsed_lengths.add(int(normalized_cl))
                            except ValueError:
                                return _HttpResponse(
                                    ok=False,
                                    offline=False,
                                    status_code=status_code,
                                    payload=None,
                                    error=f"Invalid Content-Length header: {raw_cl!r}",
                                )
                    if len(parsed_lengths) != 1:
                        return _HttpResponse(
                            ok=False,
                            offline=False,
                            status_code=status_code,
                            payload=None,
                            error="Conflicting Content-Length headers",
                        )
                    expected_content_length = next(iter(parsed_lengths))
                    if expected_content_length > self.config.max_response_bytes:
                        return _HttpResponse(
                            ok=False,
                            offline=False,
                            status_code=status_code,
                            payload=None,
                            error="Response exceeded maximum size limit",
                        )

                raw_bytes = resp.read(self.config.max_response_bytes + 1)
                if len(raw_bytes) > self.config.max_response_bytes:
                    return _HttpResponse(
                        ok=False,
                        offline=False,
                        status_code=status_code,
                        payload=None,
                        error="Response exceeded maximum size limit",
                    )
                if (
                    expected_content_length is not None
                    and len(raw_bytes) < expected_content_length
                ):
                    return _HttpResponse(
                        ok=False,
                        offline=True,
                        status_code=status_code,
                        payload=None,
                        error=(
                            f"Truncated HTTP response: expected "
                            f"{expected_content_length} bytes, got {len(raw_bytes)}"
                        ),
                    )
        except urllib.error.HTTPError as exc:
            is_redirect = 300 <= exc.code < 400
            err_msg = (
                f"HTTP redirect refused ({exc.code})"
                if is_redirect
                else f"HTTP error {exc.code}: {exc.reason}"
            )
            return _HttpResponse(
                ok=False,
                offline=False,
                status_code=exc.code,
                payload=None,
                error=err_msg,
            )
        except (
            urllib.error.URLError,
            http.client.IncompleteRead,
            http.client.HTTPException,
            OSError,
            TimeoutError,
        ) as exc:
            return _HttpResponse(
                ok=False,
                offline=True,
                status_code=None,
                payload=None,
                error=str(exc) or type(exc).__name__,
            )

        try:
            text = raw_bytes.decode("utf-8")
            parsed: Any = json.loads(text) if text.strip() else cast(dict[str, Any], {})
        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValueError,
            RecursionError,
        ) as exc:
            return _HttpResponse(
                ok=False,
                offline=False,
                status_code=status_code,
                payload=None,
                error=f"Invalid JSON response: {exc}",
            )

        return _HttpResponse(
            ok=True,
            offline=False,
            status_code=status_code,
            payload=parsed,
            error=None,
        )

    def health(self) -> ClaudeMemHealth:
        """Check ``GET /api/health`` without sending auth headers."""
        resp = self._request_json("GET", "/api/health", include_auth=False)
        if not resp.ok:
            return ClaudeMemHealth(
                ok=False,
                offline=resp.offline,
                status_code=resp.status_code,
                error=resp.error,
            )
        raw_payload: Any = resp.payload
        raw: dict[str, Any] = (
            cast(dict[str, Any], raw_payload) if isinstance(raw_payload, dict) else {}
        )
        status_str = str(raw.get("status", "ok"))
        ok_val = raw.get("ok")
        is_ok = (
            bool(ok_val)
            if isinstance(ok_val, bool)
            else status_str.lower() in ("ok", "healthy", "ready", "true", "")
        )
        return ClaudeMemHealth(
            ok=is_ok,
            offline=False,
            status_code=resp.status_code,
            status=status_str,
            raw=raw,
        )

    def search(
        self,
        query: str = "",
        *,
        obs_type: Optional[str] = None,
        result_type: Optional[str] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
    ) -> ClaudeMemSearchResult:
        """Query ``GET /api/search?format=json`` with project isolation."""
        params: dict[str, Any] = {
            "format": "json",
            "project": self.config.project,
        }
        if query:
            params["query"] = query
        if obs_type:
            params["obs_type"] = obs_type
        if result_type:
            params["type"] = result_type
        if limit is not None:
            params["limit"] = limit
        if offset is not None:
            params["offset"] = offset

        resp = self._request_json("GET", "/api/search", query=params)
        if not resp.ok:
            return ClaudeMemSearchResult(
                ok=False, offline=resp.offline, error=resp.error
            )

        items = _extract_items_list(resp.payload)
        filtered = _filter_items_by_project(items, self.config.project)
        return ClaudeMemSearchResult(
            ok=True, offline=False, items=filtered, raw=resp.payload
        )

    def semantic_context(
        self,
        query: str,
        *,
        limit: Optional[int] = None,
        obs_type: Optional[str] = None,
    ) -> ClaudeMemSearchResult:
        """Query ``POST /api/context/semantic`` if ``len(query.strip()) >= 20``.

        The pinned ``claude-mem@17.18.1`` worker requires at least 20 characters
        for semantic search (returning empty ``{context: "", count: 0}`` below
        that threshold). Shorter non-empty queries fall back cleanly to
        ``GET /api/search?format=json``, and blank queries return an empty
        result without network calls.
        """
        stripped = query.strip()
        if not stripped:
            return ClaudeMemSearchResult(ok=True, offline=False, items=[], raw={})
        if len(stripped) < 20:
            return self.search(stripped, obs_type=obs_type, limit=limit)

        body: dict[str, Any] = {
            "q": stripped,
            "project": self.config.project,
        }
        if limit is not None:
            body["limit"] = limit
        if obs_type:
            body["obs_type"] = obs_type

        resp = self._request_json("POST", "/api/context/semantic", body=body)
        if not resp.ok:
            return ClaudeMemSearchResult(
                ok=False, offline=resp.offline, error=resp.error
            )

        raw_payload: Any = resp.payload
        items = _filter_items_by_project(
            _extract_items_list(raw_payload), self.config.project
        )
        context_text = ""
        obs_ids: list[int] = []
        if isinstance(raw_payload, dict):
            payload_dict = cast(dict[str, Any], raw_payload)
            raw_ctx = payload_dict.get("context")
            if isinstance(raw_ctx, str):
                context_text = raw_ctx
                if context_text.strip():
                    obs_ids = _extract_observation_ids(
                        {"text": context_text}, project=self.config.project
                    )
        return ClaudeMemSearchResult(
            ok=True,
            offline=False,
            items=items,
            context=context_text,
            observation_ids=obs_ids,
            raw=raw_payload,
        )

    def timeline(
        self,
        *,
        anchor: Optional[int] = None,
        query: Optional[str] = None,
        depth_before: Optional[int] = None,
        depth_after: Optional[int] = None,
    ) -> ClaudeMemTimelineResult:
        """Query ``GET /api/timeline`` enforcing ``anchor`` XOR ``query``."""
        has_anchor = anchor is not None
        has_query = query is not None and bool(query.strip())
        if has_anchor == has_query:
            raise ClaudeMemError(
                "timeline requires exactly one of 'anchor' or non-empty 'query'"
            )
        if anchor is not None and (isinstance(anchor, bool) or anchor <= 0):
            raise ClaudeMemError("anchor must be a positive integer")

        params: dict[str, Any] = {"project": self.config.project}
        if has_anchor:
            params["anchor"] = anchor
        else:
            params["query"] = query.strip() if query is not None else ""
        if depth_before is not None:
            params["depth_before"] = depth_before
        if depth_after is not None:
            params["depth_after"] = depth_after

        resp = self._request_json("GET", "/api/timeline", query=params)
        if not resp.ok:
            return ClaudeMemTimelineResult(
                ok=False, offline=resp.offline, error=resp.error
            )

        raw_payload: Any = resp.payload
        if isinstance(raw_payload, dict) and (
            cast(dict[str, Any], raw_payload).get("isError") is True
        ):
            return ClaudeMemTimelineResult(
                ok=False,
                offline=False,
                observation_ids=[],
                items=[],
                raw=raw_payload,
                error="Worker reported timeline error (isError: true)",
            )

        items = _filter_items_by_project(
            _extract_items_list(raw_payload), self.config.project
        )
        obs_ids = _extract_observation_ids(raw_payload, project=self.config.project)
        return ClaudeMemTimelineResult(
            ok=True,
            offline=False,
            observation_ids=obs_ids,
            items=items,
            raw=raw_payload,
        )

    def get_observations(self, ids: Sequence[int]) -> ClaudeMemBatchResult:
        """Fetch full observations via ``POST /api/observations/batch``."""
        clean_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in ids:
            if not isinstance(raw_id, bool) and raw_id > 0:
                if raw_id not in seen:
                    seen.add(raw_id)
                    clean_ids.append(raw_id)
        if not clean_ids:
            return ClaudeMemBatchResult(ok=True, offline=False, observations=[], raw=[])

        body: dict[str, Any] = {
            "ids": clean_ids,
            "countAccess": False,
            "project": self.config.project,
        }
        resp = self._request_json("POST", "/api/observations/batch", body=body)
        if not resp.ok:
            return ClaudeMemBatchResult(
                ok=False, offline=resp.offline, error=resp.error
            )

        items = _extract_items_list(resp.payload)
        filtered = _filter_items_by_project(items, self.config.project)
        return ClaudeMemBatchResult(
            ok=True, offline=False, observations=filtered, raw=resp.payload
        )

    def save_memory(
        self,
        text: str,
        *,
        title: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        allow_save: Optional[bool] = None,
    ) -> ClaudeMemSaveResult:
        """Opt-in ``POST /api/memory/save`` with recursive pre-save redaction."""
        effective_allow = self.config.allow_save if allow_save is None else allow_save
        if not effective_allow:
            raise ClaudeMemError(
                "Memory saving is opt-in; set allow_save=True to enable POST /api/memory/save"
            )

        redacted_text = redact_secrets(text).strip()
        if not redacted_text:
            return ClaudeMemSaveResult(
                ok=True, saved=False, skipped=True, offline=False
            )

        payload: dict[str, Any] = {
            "text": redacted_text,
            "project": self.config.project,
        }
        if title is not None:
            clean_title = redact_secrets(title).strip()
            if clean_title:
                payload["title"] = clean_title
        if metadata is not None:
            payload["metadata"] = redact_value(dict(metadata))

        resp = self._request_json("POST", "/api/memory/save", body=payload)
        if not resp.ok:
            return ClaudeMemSaveResult(
                ok=False, saved=False, offline=resp.offline, error=resp.error
            )

        raw: Any = resp.payload
        if isinstance(raw, dict):
            obj = cast(dict[str, Any], raw)
            if obj.get("success") is False or obj.get("saved") is False:
                err_val: Any = (
                    obj.get("error") or obj.get("message") or "Save refused by worker"
                )
                return ClaudeMemSaveResult(
                    ok=False,
                    saved=False,
                    offline=False,
                    raw=raw,
                    error=str(err_val),
                )
            obs_id_val: Any = obj.get("id")
            if obs_id_val is None:
                obs_id_val = obj.get("observationId")
            obs_id: Optional[int] = (
                obs_id_val
                if isinstance(obs_id_val, int) and not isinstance(obs_id_val, bool)
                else None
            )
            return ClaudeMemSaveResult(
                ok=True, saved=True, offline=False, observation_id=obs_id, raw=raw
            )

        return ClaudeMemSaveResult(ok=True, saved=True, offline=False, raw=raw)


def _extract_items_list(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return cast(list[Any], payload)
    if isinstance(payload, dict):
        obj = cast(dict[str, Any], payload)
        for key in ("observations", "results", "items", "timeline"):
            val = obj.get(key)
            if isinstance(val, list):
                return cast(list[Any], val)
    return []


def pinned_mcp_servers() -> dict[str, dict[str, Any]]:
    """Return pinned local stdio and hosted Streamable-HTTP MCP configurations."""
    return {
        "claude-mem-local": {
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", PINNED_MCP_PACKAGE, "mcp"],
            "requirements": {
                "node": "^20.19.0 || >=22.12.0",
                "bun": ">=1.2.16",
                "setup": "npx claude-mem install",
            },
        },
        "claude-mem-hosted": {
            "transport": "streamable-http",
            "url": HOSTED_MCP_URL,
            "oauth_registration_url": HOSTED_OAUTH_REGISTER_URL,
            "auth": "oauth2.1-pkce-dcr",
        },
    }


__all__ = [
    "ClaudeMemBatchResult",
    "ClaudeMemClient",
    "ClaudeMemConfig",
    "ClaudeMemError",
    "ClaudeMemHealth",
    "ClaudeMemSaveResult",
    "ClaudeMemSearchResult",
    "ClaudeMemTimelineResult",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_WORKER_URL",
    "HOSTED_MCP_URL",
    "HOSTED_OAUTH_REGISTER_URL",
    "PINNED_MCP_PACKAGE",
    "USER_AGENT",
    "pinned_mcp_servers",
    "project_from_directory",
    "redact_secrets",
    "redact_value",
    "strip_private_tags",
    "validate_project",
    "validate_worker_url",
]
