"""Antigravity CLI (agy) session provider."""

from collections import deque
import json
import logging
import re
from pathlib import Path
from typing import Any, Iterator, Optional, cast

from claude_code_log.models import (
    AssistantTranscriptEntry,
    SystemTranscriptEntry,
    ToolResultContent,
    TranscriptEntry,
    UsageInfo,
)

from .base import (
    BaseProvider,
    SessionInfo,
    extract_text,
    file_mtime_iso,
    make_assistant_entry,
    make_thinking_entry,
    make_tool_result_entry,
    make_tool_use_entry,
    make_user_entry,
)

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "antigravity"
_TOOL_ERROR_STATUSES = frozenset({"ERROR", "CANCELED", "INVALID"})


def _as_optional_int(value: Any) -> Optional[int]:
    """Return an int token count, rejecting booleans and non-integers."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _reject_json_constant(token: str) -> Any:
    """Reject non-standard JSON constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"Non-standard JSON constant: {token}")


def _decode_arg_value(value: Any) -> Any:
    """Decode Antigravity's JSON-encoded scalar/container argument strings.

    Antigravity transcripts serialize each tool argument value as a JSON string
    (e.g. ``Path: '"/tmp/a.py"'``, ``StartLine: '1'``). Decoding valid JSON
    values recovers clean native types for tool renderers while leaving plain,
    non-standard (NaN/Infinity), or truncated strings intact.
    """
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped:
        return value
    try:
        return json.loads(stripped, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError):
        return value


def _decode_tool_args(args_raw: Any) -> dict[str, Any]:
    if not isinstance(args_raw, dict):
        return {}
    raw_dict = cast(dict[str, Any], args_raw)
    return {str(k): _decode_arg_value(v) for k, v in raw_dict.items()}


def _make_system_entry(
    session_id: str,
    uuid: str,
    timestamp: str,
    content: str,
    *,
    level: str = "info",
    parent_uuid: Optional[str] = None,
) -> SystemTranscriptEntry:
    return SystemTranscriptEntry(
        type="system",
        parentUuid=parent_uuid,
        isSidechain=False,
        userType="external",
        cwd="",
        sessionId=session_id,
        version="",
        uuid=uuid,
        timestamp=timestamp,
        content=content,
        level=level,
    )


class AgyProvider(BaseProvider):
    def get_provider_name(self) -> str:
        return "agy"

    def get_session_format(self) -> str:
        return "jsonl"

    def get_data_dir(self) -> Optional[Path]:
        data_dir = Path.home() / ".gemini" / "antigravity-cli"
        return data_dir if data_dir.exists() else None

    def discover_sessions(self) -> Iterator[SessionInfo]:
        data_dir = self.get_data_dir()
        if data_dir is None:
            return

        brain_dir = data_dir / "brain"
        if not brain_dir.exists():
            return

        for session_dir in sorted(brain_dir.iterdir()):
            if not session_dir.is_dir():
                continue
            transcript_file = self._resolve_transcript_file(session_dir)
            if transcript_file is None:
                continue
            yield SessionInfo(
                provider="agy",
                session_id=session_dir.name,
                created_at=file_mtime_iso(transcript_file),
            )

    def load_session(
        self, session_id: str, max_messages: Optional[int] = None
    ) -> Iterator[TranscriptEntry]:
        if not self._is_valid_session_id(session_id):
            raise ValueError(f"Invalid session_id: {session_id}")

        data_dir = self.get_data_dir()
        if data_dir is None:
            raise ValueError("Antigravity CLI data directory not found")

        session_dir = data_dir / "brain" / session_id
        transcript_file = self._resolve_transcript_file(session_dir)
        if transcript_file is None:
            expected = session_dir / ".system_generated" / "logs" / "transcript.jsonl"
            raise FileNotFoundError(
                f"Transcript for session {session_id} not found at {expected}"
            )

        prev_uuid: Optional[str] = None
        message_count = 0
        pending_tool_calls: deque[tuple[str, str]] = deque()

        with open(transcript_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue

                try:
                    raw_entry: Any = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning(
                        "Skipping malformed JSON line in %s", transcript_file
                    )
                    continue

                if isinstance(raw_entry, dict):
                    entry = cast(dict[str, Any], raw_entry)
                    for transcript_entry in self._parse_entry(
                        entry,
                        session_id,
                        message_count,
                        prev_uuid,
                        pending_tool_calls,
                    ):
                        if max_messages is not None and message_count >= max_messages:
                            return
                        if hasattr(transcript_entry, "uuid"):
                            prev_uuid = cast(Any, transcript_entry).uuid
                        yield transcript_entry
                        message_count += 1

    def _parse_entry(
        self,
        entry: dict[str, Any],
        session_id: str,
        index: int,
        parent_uuid: Optional[str],
        pending_tool_calls: deque[tuple[str, str]],
    ) -> Iterator[TranscriptEntry]:
        entry_type = str(entry.get("type") or "")
        timestamp = str(entry.get("created_at") or "")
        raw_content = entry.get("content")
        content: Any = "" if raw_content is None else raw_content

        if entry_type == "USER_INPUT":
            pending_tool_calls.clear()
            yield from self._parse_user_input(
                content, session_id, index, timestamp, parent_uuid
            )

        elif entry_type == "PLANNER_RESPONSE":
            yield from self._parse_planner_response(
                entry,
                content,
                session_id,
                index,
                timestamp,
                parent_uuid,
                pending_tool_calls,
            )

        elif entry_type == "CHECKPOINT":
            pending_tool_calls.clear()
            yield from self._parse_checkpoint(
                content, session_id, index, timestamp, parent_uuid
            )

        elif entry_type == "SYSTEM_MESSAGE":
            yield from self._parse_system_message(
                content, session_id, index, timestamp, parent_uuid
            )

        elif entry_type == "ERROR_MESSAGE":
            yield from self._parse_error_message(
                entry, content, session_id, index, timestamp, parent_uuid
            )

        elif entry_type == "LIST_DIRECTORY":
            yield from self._make_legacy_tool_pair(
                "list_dir", {}, content, session_id, index, timestamp, parent_uuid
            )

        elif entry_type == "GENERIC":
            yield from self._parse_generic(
                entry,
                content,
                session_id,
                index,
                timestamp,
                parent_uuid,
                pending_tool_calls,
            )

        elif entry_type == "RUN_COMMAND":
            yield from self._parse_run_command(
                entry, content, session_id, index, timestamp, parent_uuid
            )

        elif entry_type == "VIEW_FILE":
            yield from self._parse_view_file(
                entry, content, session_id, index, timestamp, parent_uuid
            )

        elif entry_type == "CODE_ACTION":
            yield from self._parse_code_action(
                entry, content, session_id, index, timestamp, parent_uuid
            )

        # CONVERSATION_HISTORY entries are internal bookkeeping, skip them

    # -- Entry type parsers --

    def _parse_user_input(
        self,
        content: Any,
        session_id: str,
        index: int,
        timestamp: str,
        parent_uuid: Optional[str],
    ) -> Iterator[TranscriptEntry]:
        content_str = content if isinstance(content, str) else json.dumps(content)
        text = self._extract_user_request(content_str)
        if text:
            uid = f"agy-{session_id}-{index}"
            entry = make_user_entry(session_id, uid, timestamp, text)
            entry.parentUuid = parent_uuid
            yield entry

    def _parse_planner_response(
        self,
        raw_entry: dict[str, Any],
        content: Any,
        session_id: str,
        index: int,
        timestamp: str,
        parent_uuid: Optional[str],
        pending_tool_calls: deque[tuple[str, str]],
    ) -> Iterator[TranscriptEntry]:
        model = self._extract_model(raw_entry)
        usage = self._extract_usage(raw_entry)
        thinking_raw = raw_entry.get("thinking")
        thinking = thinking_raw.strip() if isinstance(thinking_raw, str) else ""
        text = content if isinstance(content, str) else json.dumps(content)
        tool_calls = self._coerce_tool_calls(raw_entry.get("tool_calls", []))

        emitted: list[AssistantTranscriptEntry] = []
        last_uuid = parent_uuid

        # A new planner turn supersedes any unclosed tool calls from earlier turns.
        pending_tool_calls.clear()

        if thinking:
            uid = f"agy-{session_id}-{index}-thinking"
            thinking_entry = make_thinking_entry(
                session_id, uid, timestamp, model, thinking
            )
            thinking_entry.parentUuid = last_uuid
            last_uuid = uid
            emitted.append(thinking_entry)

        if tool_calls:
            for tc_index, tc in enumerate(tool_calls):
                name = str(tc.get("name", "unknown"))
                decoded_args = _decode_tool_args(tc.get("args"))
                tool_id = f"agy-{session_id}-{index}-{tc_index}-{name}"
                tool_entry = make_tool_use_entry(
                    session_id,
                    tool_id,
                    timestamp,
                    model,
                    tool_id,
                    name,
                    decoded_args,
                )
                tool_entry.parentUuid = last_uuid
                last_uuid = tool_id
                pending_tool_calls.append((tool_id, name))
                emitted.append(tool_entry)

            if text and not text.startswith("[tool:"):
                uid = f"agy-{session_id}-{index}-response"
                text_entry = make_assistant_entry(
                    session_id, uid, timestamp, model, text
                )
                text_entry.parentUuid = last_uuid
                last_uuid = uid
                emitted.append(text_entry)
        elif text:
            uid = f"agy-{session_id}-{index}"
            text_entry = make_assistant_entry(session_id, uid, timestamp, model, text)
            text_entry.parentUuid = last_uuid
            last_uuid = uid
            emitted.append(text_entry)

        # Attach token usage to exactly one entry per PLANNER_RESPONSE so
        # session totals are accurate without double counting. Choosing the
        # final entry puts usage on the visible assistant text when present.
        if usage is not None and emitted:
            emitted[-1].message.usage = usage

        yield from emitted

    def _parse_checkpoint(
        self,
        content: Any,
        session_id: str,
        index: int,
        timestamp: str,
        parent_uuid: Optional[str],
    ) -> Iterator[TranscriptEntry]:
        """CHECKPOINT entries are compaction summaries — render as system info."""
        text = content if isinstance(content, str) else json.dumps(content)
        if text:
            uid = f"agy-{session_id}-{index}"
            yield _make_system_entry(
                session_id,
                uid,
                timestamp,
                f"[checkpoint]\n{text}",
                level="info",
                parent_uuid=parent_uuid,
            )

    def _parse_system_message(
        self,
        content: Any,
        session_id: str,
        index: int,
        timestamp: str,
        parent_uuid: Optional[str],
    ) -> Iterator[TranscriptEntry]:
        """SYSTEM_MESSAGE entries are harness notices injected into the loop."""
        text = extract_text(content).strip()
        if text:
            uid = f"agy-{session_id}-{index}"
            yield _make_system_entry(
                session_id,
                uid,
                timestamp,
                text,
                level="info",
                parent_uuid=parent_uuid,
            )

    def _parse_error_message(
        self,
        raw_entry: dict[str, Any],
        content: Any,
        session_id: str,
        index: int,
        timestamp: str,
        parent_uuid: Optional[str],
    ) -> Iterator[TranscriptEntry]:
        """ERROR_MESSAGE entries record API/transport errors in the `error` field."""
        error_raw = raw_entry.get("error")
        text = (
            extract_text(error_raw).strip()
            if error_raw is not None
            else extract_text(content).strip()
        )
        if text:
            uid = f"agy-{session_id}-{index}"
            yield _make_system_entry(
                session_id,
                uid,
                timestamp,
                text,
                level="error",
                parent_uuid=parent_uuid,
            )

    def _parse_generic(
        self,
        raw_entry: dict[str, Any],
        content: Any,
        session_id: str,
        index: int,
        timestamp: str,
        parent_uuid: Optional[str],
        pending_tool_calls: deque[tuple[str, str]],
    ) -> Iterator[TranscriptEntry]:
        """GENERIC entries carry tool execution results for preceding tool_calls.

        Antigravity emits one GENERIC record per tool call in FIFO order. When
        a matching pending tool_call exists, emit a structured ToolResultContent
        so depth filtering (`--depth assistant`) and tool pairing work properly.
        Fall back to plain assistant text only for orphaned GENERIC records.
        """
        text = extract_text(content)
        if pending_tool_calls:
            tool_use_id, _tool_name = pending_tool_calls.popleft()
            uid = f"agy-{session_id}-{index}"
            result_entry = make_tool_result_entry(
                session_id, uid, timestamp, tool_use_id, text
            )
            result_entry.parentUuid = parent_uuid
            status = str(raw_entry.get("status", "")).upper()
            if status in _TOOL_ERROR_STATUSES:
                first_item = result_entry.message.content[0]
                if isinstance(first_item, ToolResultContent):
                    first_item.is_error = True
            yield result_entry
            return

        if text:
            uid = f"agy-{session_id}-{index}"
            entry = make_assistant_entry(
                session_id, uid, timestamp, _DEFAULT_MODEL, text
            )
            entry.parentUuid = parent_uuid
            yield entry

    def _parse_run_command(
        self,
        raw_entry: dict[str, Any],
        content: Any,
        session_id: str,
        index: int,
        timestamp: str,
        parent_uuid: Optional[str],
    ) -> Iterator[TranscriptEntry]:
        """RUN_COMMAND entries are legacy shell command executions."""
        command = str(raw_entry.get("command") or "")
        tool_input: dict[str, Any] = {"command": command} if command else {}
        yield from self._make_legacy_tool_pair(
            "run_command",
            tool_input,
            content,
            session_id,
            index,
            timestamp,
            parent_uuid,
        )

    def _parse_view_file(
        self,
        raw_entry: dict[str, Any],
        content: Any,
        session_id: str,
        index: int,
        timestamp: str,
        parent_uuid: Optional[str],
    ) -> Iterator[TranscriptEntry]:
        """VIEW_FILE entries are legacy file reads."""
        file_path = str(raw_entry.get("file_path") or raw_entry.get("path") or "")
        tool_input: dict[str, Any] = {"file_path": file_path} if file_path else {}
        yield from self._make_legacy_tool_pair(
            "view_file", tool_input, content, session_id, index, timestamp, parent_uuid
        )

    def _parse_code_action(
        self,
        raw_entry: dict[str, Any],
        content: Any,
        session_id: str,
        index: int,
        timestamp: str,
        parent_uuid: Optional[str],
    ) -> Iterator[TranscriptEntry]:
        """CODE_ACTION entries are legacy code modifications (edits, writes)."""
        action = str(raw_entry.get("action") or "")
        file_path = str(raw_entry.get("file_path") or raw_entry.get("path") or "")
        tool_input: dict[str, Any] = {}
        if action:
            tool_input["action"] = action
        if file_path:
            tool_input["file_path"] = file_path
        yield from self._make_legacy_tool_pair(
            "code_action",
            tool_input,
            content,
            session_id,
            index,
            timestamp,
            parent_uuid,
        )

    # -- Helpers --

    def _make_legacy_tool_pair(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        content: Any,
        session_id: str,
        index: int,
        timestamp: str,
        parent_uuid: Optional[str],
    ) -> Iterator[TranscriptEntry]:
        text = content if isinstance(content, str) else json.dumps(content)
        if not tool_input and not text:
            return
        tool_id = f"agy-{session_id}-{index}-{tool_name}"
        use_entry = make_tool_use_entry(
            session_id,
            tool_id,
            timestamp,
            _DEFAULT_MODEL,
            tool_id,
            tool_name,
            tool_input,
        )
        use_entry.parentUuid = parent_uuid
        yield use_entry

        if text:
            res_uid = f"{tool_id}-result"
            res_entry = make_tool_result_entry(
                session_id, res_uid, timestamp, tool_id, text
            )
            res_entry.parentUuid = tool_id
            yield res_entry

    def _extract_model(self, raw_entry: dict[str, Any]) -> str:
        model = raw_entry.get("model")
        if isinstance(model, str) and model.strip():
            return model.strip()
        return _DEFAULT_MODEL

    def _extract_usage(self, raw_entry: dict[str, Any]) -> Optional[UsageInfo]:
        input_tokens = _as_optional_int(raw_entry.get("input_tokens"))
        output_tokens = _as_optional_int(raw_entry.get("output_tokens"))
        cache_read_tokens = _as_optional_int(raw_entry.get("cache_read_tokens"))
        if input_tokens is None and output_tokens is None and cache_read_tokens is None:
            return None
        return UsageInfo(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read_tokens,
        )

    def _coerce_tool_calls(self, tool_calls_raw: Any) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        if not isinstance(tool_calls_raw, list):
            return result
        for tc_raw in cast(list[Any], tool_calls_raw):
            if isinstance(tc_raw, dict):
                result.append(cast(dict[str, Any], tc_raw))
            else:
                result.append({"name": "unknown", "args": {"raw": str(tc_raw)}})
        return result

    def _extract_user_request(self, content: str) -> str:
        match = re.search(
            r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL
        )
        if match:
            return match.group(1).strip()
        return content.strip() if content else ""

    def _resolve_transcript_file(self, session_dir: Path) -> Optional[Path]:
        """Prefer untruncated ``transcript_full.jsonl`` when present."""
        logs_dir = session_dir / ".system_generated" / "logs"
        for filename in ("transcript_full.jsonl", "transcript.jsonl"):
            candidate = logs_dir / filename
            if candidate.exists():
                return candidate
        return None

    def _is_valid_session_id(self, session_id: str) -> bool:
        return bool(re.fullmatch(r"[a-f0-9\-]+", session_id))
