"""Rich built-in rendering for Claude-Mem MCP tool calls in session logs."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import TYPE_CHECKING, Any, ClassVar, Optional, cast

from ..factories.priorities import TOOL_INPUT_GENERIC, TOOL_OUTPUT_GENERIC
from ..html.tool_formatters import render_params_table
from ..models import (
    MessageContent,
    MessageMeta,
    RenderingDepth,
    ToolResultContent,
    ToolResultMessage,
    ToolUseContent,
    ToolUseMessage,
)
from ..plugins import (
    MessageTransformer,
    escape_html,
    render_markdown_collapsible,
    safe_markdown_inline,
)

if TYPE_CHECKING:
    from ..renderer import Renderer, TemplateMessage


_CLAUDE_MEM_MCP_RE = re.compile(
    r"^mcp__(?:claude-mem|plugin_claude-mem_.+?|cmem(?:_cmem)?|plugin_cmem_.+?)__"
    r"(?P<action>[A-Za-z0-9_.-]+)$"
)

_ACTION_TITLES: dict[str, str] = {
    "search": "🧠 Claude-Mem Search",
    "smart_search": "🧠 Claude-Mem Search",
    "timeline": "🧠 Claude-Mem Timeline",
    "get_observations": "🧠 Claude-Mem Observations",
    "save_memory": "🧠 Claude-Mem Save",
    "smart_outline": "🧠 Claude-Mem Outline",
    "smart_unfold": "🧠 Claude-Mem Unfold",
    "important_workflow": "🧠 Claude-Mem Workflow",
    "__IMPORTANT": "🧠 Claude-Mem Workflow",
}


def parse_claude_mem_tool_name(tool_name: Optional[str]) -> Optional[str]:
    """Return the Claude-Mem MCP action name if ``tool_name`` matches, else ``None``."""
    if not tool_name:
        return None
    match = _CLAUDE_MEM_MCP_RE.match(tool_name)
    if match is None:
        return None
    return match.group("action")


def _input_params(content: ToolUseMessage) -> Optional[dict[str, Any]]:
    if not isinstance(content.input, ToolUseContent):
        return None
    if parse_claude_mem_tool_name(content.tool_name) is None:
        return None
    raw = content.input.input
    return dict(raw)


def _result_body(content: ToolResultMessage) -> Optional[str]:
    if parse_claude_mem_tool_name(content.tool_name) is None:
        return None
    if not isinstance(content.output, ToolResultContent):
        return None
    raw = content.output.content
    if isinstance(raw, str):
        return raw if raw.strip() else None
    parts: list[str] = []
    for block in raw:
        if block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
        else:
            return None
    joined = "\n".join(parts)
    return joined if joined.strip() else None


def _format_scalar_markdown(value: Any) -> str:
    if isinstance(value, str):
        return safe_markdown_inline(value)
    if isinstance(value, list):
        items = cast(list[Any], value)
        return ", ".join(safe_markdown_inline(str(v)) for v in items)
    if isinstance(value, dict):
        return safe_markdown_inline(json.dumps(value, ensure_ascii=False))
    return safe_markdown_inline(str(value))


def _format_observation_entry(entry: dict[str, Any]) -> str:
    obs_id = entry.get("id")
    prefix = (
        f"#{obs_id}"
        if isinstance(obs_id, int) and not isinstance(obs_id, bool)
        else "•"
    )
    obs_type = entry.get("obs_type") or entry.get("type")
    type_tag = (
        f"[{safe_markdown_inline(str(obs_type))}] "
        if isinstance(obs_type, str) and obs_type
        else ""
    )
    title_val = entry.get("title") or entry.get("name")
    title_str = (
        safe_markdown_inline(str(title_val))
        if isinstance(title_val, str) and title_val
        else "(untitled)"
    )
    project_val = entry.get("project")
    project_tag = (
        f" *(project: {safe_markdown_inline(str(project_val))})*"
        if isinstance(project_val, str) and project_val
        else ""
    )
    lines = [f"- **{prefix}** {type_tag}{title_str}{project_tag}"]
    body_val = (
        entry.get("narrative")
        or entry.get("text")
        or entry.get("snippet")
        or entry.get("summary")
    )
    if isinstance(body_val, str) and body_val.strip():
        for raw_line in body_val.strip().splitlines():
            lines.append(f"  {safe_markdown_inline(raw_line)}" if raw_line else "")
    return "\n".join(lines)


def _format_result_markdown(content: ToolResultMessage) -> Optional[str]:
    body = _result_body(content)
    if body is None:
        return None

    stripped = body.strip()
    if stripped.startswith(("{", "[")):
        try:
            decoded: Any = json.loads(stripped)
        except (ValueError, RecursionError):
            decoded = None
        if isinstance(decoded, list):
            entries = [
                cast(dict[str, Any], item)
                for item in cast(list[Any], decoded)
                if isinstance(item, dict)
            ]
            if entries:
                return "\n".join(_format_observation_entry(e) for e in entries)
            return "No Claude-Mem entries returned."
        if isinstance(decoded, dict):
            obj = cast(dict[str, Any], decoded)
            if obj.get("isError") is True:
                err_msg = obj.get("error") or obj.get("message") or obj.get("text")
                detail = (
                    safe_markdown_inline(str(err_msg))
                    if err_msg is not None
                    else "Worker returned an error."
                )
                return f"**Error:** {detail}"
            for key in ("observations", "results", "items", "timeline"):
                val = obj.get(key)
                if isinstance(val, list):
                    entries = [
                        cast(dict[str, Any], item)
                        for item in cast(list[Any], val)
                        if isinstance(item, dict)
                    ]
                    if entries:
                        return "\n".join(_format_observation_entry(e) for e in entries)
                    return "No Claude-Mem entries returned."
            if "saved" in obj or "success" in obj:
                saved_flag = obj.get("saved", obj.get("success"))
                status = "Saved" if saved_flag else "Not saved"
                parts = [f"**{status}**"]
                obs_id = obj.get("id") or obj.get("observationId")
                if isinstance(obs_id, int) and not isinstance(obs_id, bool):
                    parts.append(f"#{obs_id}")
                project_val = obj.get("project")
                if isinstance(project_val, str) and project_val:
                    parts.append(f"in `{safe_markdown_inline(project_val)}`")
                return " ".join(parts)
    return body


@dataclass
class ClaudeMemInputMessage(ToolUseMessage):
    """Claude-Mem MCP tool invocation with structured parameters."""

    depth_visibility: ClassVar[RenderingDepth] = RenderingDepth.AGENT

    def format_html(self, _renderer: Renderer, _message: TemplateMessage) -> str:
        return render_params_table(_input_params(self) or {})

    def format_markdown(self, _renderer: Renderer, _message: TemplateMessage) -> str:
        params = _input_params(self) or {}
        action = parse_claude_mem_tool_name(self.tool_name) or self.tool_name
        lines = [f"Action: `{safe_markdown_inline(action)}`"]
        for key, value in params.items():
            lines.append(
                f"- **{safe_markdown_inline(str(key))}:** "
                f"{_format_scalar_markdown(value)}"
            )
        return "\n".join(lines)

    def title(self, _renderer: Renderer, _message: TemplateMessage) -> str:
        action = parse_claude_mem_tool_name(self.tool_name)
        if action and action in _ACTION_TITLES:
            return _ACTION_TITLES[action]
        label = action or self.tool_name
        return f"🧠 Claude-Mem: {escape_html(label)}"


@dataclass
class ClaudeMemResultMessage(ToolResultMessage):
    """Claude-Mem MCP tool result rendered as structured collapsible Markdown."""

    depth_visibility: ClassVar[RenderingDepth] = RenderingDepth.AGENT

    @property
    def has_markdown(self) -> bool:
        return True

    def format_html(self, _renderer: Renderer, _message: TemplateMessage) -> str:
        markdown = _format_result_markdown(self)
        if markdown is None:
            return ""
        return render_markdown_collapsible(
            raw_content=markdown,
            css_class="claude-mem-result",
            line_threshold=20,
            preview_line_count=5,
        )

    def format_markdown(self, _renderer: Renderer, _message: TemplateMessage) -> str:
        return _format_result_markdown(self) or ""

    def title(self, _renderer: Renderer, _message: TemplateMessage) -> str:
        return "Error" if self.is_error else ""


class ClaudeMemInputTransformer:
    name: ClassVar[str] = "builtin.claude-mem.input"
    priority: ClassVar[int] = TOOL_INPUT_GENERIC - 490
    applies_to: ClassVar[tuple[type[MessageContent], ...]] = (ToolUseMessage,)

    def transform(
        self, content: MessageContent, meta: MessageMeta
    ) -> Optional[MessageContent]:
        del meta
        if not isinstance(content, ToolUseMessage) or _input_params(content) is None:
            return None
        return ClaudeMemInputMessage(
            meta=content.meta,
            input=content.input,
            tool_use_id=content.tool_use_id,
            tool_name=content.tool_name,
            skill_body=content.skill_body,
        )


class ClaudeMemResultTransformer:
    name: ClassVar[str] = "builtin.claude-mem.result"
    priority: ClassVar[int] = TOOL_OUTPUT_GENERIC - 490
    applies_to: ClassVar[tuple[type[MessageContent], ...]] = (ToolResultMessage,)

    def transform(
        self, content: MessageContent, meta: MessageMeta
    ) -> Optional[MessageContent]:
        del meta
        if (
            not isinstance(content, ToolResultMessage)
            or _format_result_markdown(content) is None
        ):
            return None
        return ClaudeMemResultMessage(
            meta=content.meta,
            tool_use_id=content.tool_use_id,
            output=content.output,
            is_error=content.is_error,
            tool_name=content.tool_name,
            file_path=content.file_path,
        )


def builtin_transformers() -> tuple[MessageTransformer, ...]:
    """Return fresh built-in Claude-Mem transformer instances for loader reloads."""
    return (
        ClaudeMemInputTransformer(),
        ClaudeMemResultTransformer(),
    )


__all__ = [
    "ClaudeMemInputMessage",
    "ClaudeMemResultMessage",
    "builtin_transformers",
    "parse_claude_mem_tool_name",
]
