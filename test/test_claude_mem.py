"""Tests for the opt-in Claude-Mem worker client and built-in MCP plugin."""

from __future__ import annotations

import http.server
import json
import sys
import threading
import time
import urllib.parse
from contextlib import nullcontext
from pathlib import Path
from typing import Any, cast
from unittest import mock

import pytest

from claude_code_log.builtin_plugins.claude_mem import (
    ClaudeMemInputMessage,
    ClaudeMemResultMessage,
    parse_claude_mem_tool_name,
)
from claude_code_log.claude_mem import (
    HOSTED_MCP_URL,
    HOSTED_OAUTH_REGISTER_URL,
    PINNED_MCP_PACKAGE,
    USER_AGENT,
    ClaudeMemClient,
    ClaudeMemConfig,
    ClaudeMemError,
    pinned_mcp_servers,
    project_from_directory,
    redact_secrets,
    redact_value,
    strip_private_tags,
    validate_worker_url,
)
from claude_code_log.factories.tool_factory import (
    create_tool_result_message,
    create_tool_use_message,
)
from claude_code_log.html.renderer import HtmlRenderer
from claude_code_log.markdown.renderer import MarkdownRenderer
from claude_code_log.models import (
    MessageMeta,
    ToolResultContent,
    ToolUseContent,
    ToolUseMessage,
)
from claude_code_log.plugins import reset_cache
from claude_code_log.renderer import TemplateMessage


class _RecordedRequest:
    def __init__(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        headers: dict[str, str],
        body: Any,
    ) -> None:
        self.method = method
        self.path = path
        self.query = query
        self.headers = headers
        self.body = body


class _MockWorkerState:
    def __init__(self) -> None:
        self.requests: list[_RecordedRequest] = []
        self.redirect_hits: int = 0
        self.mode: str = "normal"
        self.batch_shape: str = "dict"
        self.timeline_payload: dict[str, Any] = {
            "text": "User Prompt #999: ignored prompt\n#12 Observation twelve\n#45 Observation forty-five",
            "observations": [
                {"id": 12, "project": "proj-a", "title": "Obs 12"},
                {"id": 45, "project": "proj-a", "title": "Obs 45"},
                {"id": 88, "project": "other-proj", "title": "Leaked 88"},
            ],
        }
        self.save_response: dict[str, Any] = {"success": True, "saved": True, "id": 77}
        self.semantic_payload: dict[str, Any] = {
            "observations": [
                {"id": 21, "project": "proj-a", "title": "Semantic A"},
                {"id": 22, "project": "proj-b", "title": "Semantic B"},
            ]
        }


def _make_handler(state: _MockWorkerState) -> type[http.server.BaseHTTPRequestHandler]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def _record(self, method: str) -> tuple[str, dict[str, list[str]], Any]:
            parsed = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length) if length > 0 else b""
            body: Any = None
            if raw_body:
                body = json.loads(raw_body.decode("utf-8"))
            headers_lower = {k.lower(): v for k, v in self.headers.items()}
            state.requests.append(
                _RecordedRequest(method, parsed.path, query, headers_lower, body)
            )
            return parsed.path, query, body

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path, _, _ = self._record("GET")
            if path == "/redirect-target":
                state.redirect_hits += 1
                self._send_json(200, {"status": "should-not-reach"})
                return
            if state.mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "/redirect-target")
                self.end_headers()
                return
            if state.mode == "oversized":
                payload = b'{"results": "' + b"a" * 4096 + b'"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if state.mode == "truncated":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "500")
                self.end_headers()
                self.wfile.write(b'{"status": "partial')
                self.wfile.flush()
                return
            if state.mode == "truncated_valid_json":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "50")
                self.end_headers()
                self.wfile.write(b"{}")
                self.wfile.flush()
                self.close_connection = True
                return
            if state.mode == "deep_json":
                depth = 20000
                payload = b"[" * depth + b"0" + b"]" * depth
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if state.mode == "huge_int_json":
                payload = b'{"big": ' + (b"9" * 5000) + b"}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if state.mode == "huge_content_length":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "9" * 5000)
                self.end_headers()
                self.wfile.write(b"{}")
                return
            if state.mode == "leading_zero_content_length":
                payload = json.dumps(
                    {"results": [{"id": 12, "project": "proj-a", "title": "Match A"}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", ("0" * 21) + str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if path == "/api/health":
                self._send_json(200, {"status": "ok", "ok": True})
            elif path == "/api/search":
                self._send_json(
                    200,
                    {
                        "results": [
                            {"id": 12, "project": "proj-a", "title": "Match A"},
                            {"id": 99, "project": "proj-b", "title": "Leak B"},
                        ]
                    },
                )
            elif path == "/api/timeline":
                self._send_json(200, state.timeline_payload)
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            path, _, body = self._record("POST")
            if path == "/api/context/semantic":
                body_dict = (
                    cast(dict[str, Any], body) if isinstance(body, dict) else None
                )
                q_val = body_dict.get("q") if body_dict is not None else None
                if not isinstance(q_val, str) or not q_val.strip():
                    self._send_json(400, {"error": "missing q"})
                    return
                self._send_json(200, state.semantic_payload)
            elif path == "/api/observations/batch":
                items = [
                    {"id": 12, "project": "proj-a", "title": "Batch 12"},
                    {"id": 99, "project": "proj-b", "title": "Batch Leak"},
                ]
                if state.batch_shape == "list":
                    self._send_json(200, items)
                else:
                    self._send_json(200, {"observations": items})
            elif path == "/api/memory/save":
                self._send_json(200, state.save_response)
            else:
                self._send_json(404, {"error": "not found"})

    return _Handler


@pytest.fixture()
def mock_worker():
    state = _MockWorkerState()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}"
    try:
        yield url, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


# ---------------------------------------------------------------------------
# Validation, isolation & redaction unit tests
# ---------------------------------------------------------------------------


def test_loopback_and_project_validation_fail_closed() -> None:
    assert validate_worker_url("http://127.0.0.1:37777/") == "http://127.0.0.1:37777"
    assert validate_worker_url("http://localhost:37777") == "http://localhost:37777"
    assert validate_worker_url("http://[::1]:37777") == "http://[::1]:37777"

    with pytest.raises(ClaudeMemError):
        validate_worker_url("https://example.com:37777")
    assert (
        validate_worker_url("https://example.com:37777", allow_remote=True)
        == "https://example.com:37777"
    )
    with pytest.raises(ClaudeMemError):
        validate_worker_url(
            "http://example.com:37777", allow_remote=True, has_credentials=True
        )
    with pytest.raises(ClaudeMemError):
        ClaudeMemConfig(
            project="proj-a",
            worker_url="http://example.com:37777",
            allow_remote=True,
            token="secret-tok",
        )
    with pytest.raises(ClaudeMemError):
        validate_worker_url("http://user:pass@127.0.0.1:37777")
    with pytest.raises(ClaudeMemError):
        validate_worker_url("ftp://127.0.0.1:37777")
    with pytest.raises(ClaudeMemError):
        validate_worker_url("http://127.0.0.1:37777?x=1")

    for bad_project in ("", "   ", "\t\n", "proj\r\nheader"):
        with pytest.raises(ClaudeMemError):
            ClaudeMemConfig(project=bad_project)

    with pytest.raises(ClaudeMemError):
        ClaudeMemConfig(project="proj-a", token="tok\nInjected: 1")

    p1 = project_from_directory(Path("/tmp/alpha/my-app"))
    p2 = project_from_directory(Path("/tmp/beta/my-app"))
    assert p1.startswith("my-app-")
    assert p2.startswith("my-app-")
    assert p1 != p2
    assert len(p1.rsplit("-", 1)[1]) == 8


def test_private_tag_and_secret_redaction_edge_cases() -> None:
    # Nested + case-insensitive + attributes
    assert (
        strip_private_tags(
            "keep <PRIVATE attr='1'>a <private>b</private> c</private> end"
        )
        == "keep  end"
    )
    # Quoted '<' and '>' inside tag attributes must not leak secrets
    assert (
        redact_secrets(
            strip_private_tags('keep <private reason="x<y">SECRET1</private> end')
        )
        == "keep  end"
    )
    assert (
        redact_secrets("keep <private reason=\"x>y\" note='a<b'>SECRET2</private> end")
        == "keep  end"
    )
    assert (
        redact_secrets(
            'keep <private>outer <private reason="x<y">SECRET</private> tail</private> end'
        )
        == "keep  end"
    )
    assert redact_secrets('head <private reason="x<y">SECRET <other>TAIL') == "head "
    assert redact_secrets("head <private attr=1 </private>SECRET") == "head "
    # Stray </private> reconstructed opener cannot leak SECRET
    assert strip_private_tags("<pri</private>vate>SECRET</private> public") == " public"
    assert (
        strip_private_tags('<pri</private>vate reason="x<y">SECRET</private> public')
        == " public"
    )
    # Unclosed tag strips to EOF
    assert strip_private_tags("head <private>SECRET_TAIL") == "head "
    assert strip_private_tags("head <private attr='x' SECRET_TAIL") == "head "

    # Unicode case-expanding characters (e.g. Turkish dotted İ) preserve offsets
    assert strip_private_tags("İ<private>SECRET</private>") == "İ"
    assert redact_secrets("İ<PRIVATE>SECRET</PRIVATE> ok") == "İ ok"

    # Exhausting iteration limit on deeply reconstructed private tags fails closed
    deep_reconstruct = "<private>SECRET</private>"
    for _ in range(36):
        deep_reconstruct = deep_reconstruct.replace(
            "<private>", "<pri<private>x</private>vate>", 1
        )
    with pytest.raises(ClaudeMemError):
        strip_private_tags(deep_reconstruct)

    # Linear-time safety on large malformed <private prefix and repeated </private>
    malformed = "<private " + ("x" * 20000)
    t0 = time.monotonic()
    assert strip_private_tags(malformed) == ""
    assert strip_private_tags("</private>" * 5000) == ""
    assert time.monotonic() - t0 < 0.5

    # Secrets with non-alphanumeric boundaries (including Markdown _sk-..._)
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
    sample = (
        f"bearer tok_abc123.xyz _sk-1234567890abcdef_ ghp_1234567890ab "
        f"github_pat_1234567890ab AIzaSyDummyKey1234567890 "
        f"AKIA1234567890ABCDEF xoxb-12345678-abc {pem}"
    )
    redacted = redact_secrets(sample)
    for leaked in (
        "tok_abc123.xyz",
        "sk-1234567890abcdef",
        "ghp_1234567890ab",
        "github_pat_1234567890ab",
        "AIzaSyDummyKey1234567890",
        "AKIA1234567890ABCDEF",
        "xoxb-12345678-abc",
        "MIIEowIBAAKCAQEA",
    ):
        assert leaked not in redacted
    assert "_[REDACTED]_" in redacted

    nested = redact_value(
        {
            "sk-1234567890abcdef": "Bearer my-secret-token",
            "nested": ["<private>hidden</private>ok", ("gho_1234567890ab",)],
        }
    )
    assert "sk-1234567890abcdef" not in json.dumps(nested)
    assert "my-secret-token" not in json.dumps(nested)
    assert "hidden" not in json.dumps(nested)
    assert "gho_1234567890ab" not in json.dumps(nested)


def test_pinned_mcp_servers() -> None:
    cfg = pinned_mcp_servers()
    assert cfg["claude-mem-local"]["command"] == "npx"
    assert cfg["claude-mem-local"]["args"] == ["-y", PINNED_MCP_PACKAGE, "mcp"]
    assert cfg["claude-mem-hosted"]["url"] == HOSTED_MCP_URL
    assert (
        cfg["claude-mem-hosted"]["oauth_registration_url"] == HOSTED_OAUTH_REGISTER_URL
    )


# ---------------------------------------------------------------------------
# Worker HTTP client integration tests (loopback mock server)
# ---------------------------------------------------------------------------


def test_worker_routes_headers_and_project_isolation(
    mock_worker: tuple[str, _MockWorkerState],
) -> None:
    url, state = mock_worker
    client = ClaudeMemClient(
        ClaudeMemConfig(project="proj-a", worker_url=url, token="secret-tok")
    )

    # 1. /api/health NEVER sends auth headers
    health = client.health()
    assert health.ok is True
    health_req = state.requests[-1]
    assert health_req.path == "/api/health"
    assert health_req.headers["user-agent"] == USER_AGENT
    assert "x-claude-mem-token" not in health_req.headers
    assert "authorization" not in health_req.headers
    for forbidden in ("origin", "referer", "sec-fetch-mode", "sec-fetch-site"):
        assert forbidden not in health_req.headers

    # 2. /api/search?format=json maps obs_type, type, project and filters response
    search_res = client.search(
        "auth", obs_type="decision", result_type="observations", limit=10
    )
    assert search_res.ok is True
    assert [item["id"] for item in search_res.items] == [12]
    s_req = state.requests[-1]
    assert s_req.query["format"] == ["json"]
    assert s_req.query["obs_type"] == ["decision"]
    assert s_req.query["type"] == ["observations"]
    assert s_req.query["project"] == ["proj-a"]
    assert s_req.headers["x-claude-mem-token"] == "secret-tok"
    assert s_req.headers["authorization"] == "Bearer secret-tok"

    # 3. /api/context/semantic only for len(query.strip()) >= 20; 1-19 char queries fall back to /api/search
    for short_query in ("ab", "jwt", "short 19 char query"):
        short_res = client.semantic_context(short_query)
        assert short_res.ok is True
        assert state.requests[-1].path == "/api/search"
    empty_res = client.semantic_context("   ")
    assert empty_res.ok is True and empty_res.items == []

    # 3a. Worker {context, count} payload populates context + observation_ids without un-tagged items
    state.semantic_payload = {
        "context": "## Relevant Past Work\n- #21 Semantic A\nUser Prompt #999: ignored",
        "count": 1,
    }
    sem_ctx_res = client.semantic_context("  jwt authentication token rotation  ")
    assert sem_ctx_res.ok is True
    assert state.requests[-1].path == "/api/context/semantic"
    assert state.requests[-1].body["q"] == "jwt authentication token rotation"
    assert state.requests[-1].body["project"] == "proj-a"
    assert "query" not in state.requests[-1].body
    assert "Semantic A" in sem_ctx_res.context
    assert sem_ctx_res.observation_ids == [21]
    assert sem_ctx_res.items == []

    # 3aa. Oversized numeric ID in semantic context skips malformed #999... without crashing
    state.semantic_payload = {
        "context": "#" + ("9" * 5000) + "\n- #21 Valid Item",
        "count": 1,
    }
    sem_huge_id = client.semantic_context("  jwt authentication token rotation  ")
    assert sem_huge_id.ok is True
    assert sem_huge_id.observation_ids == [21]
    assert "Valid Item" in sem_huge_id.context

    # 3b. Structured observation payloads still filter strictly by project (dropping missing/null/mismatched)
    state.semantic_payload = {
        "observations": [
            {"id": 21, "project": "proj-a", "title": "Semantic A"},
            {"id": 22, "project": "proj-b", "title": "Semantic B"},
            {"id": 23, "project": None, "title": "Null Project"},
            {"id": 24, "title": "Missing Project"},
        ]
    }
    sem_res = client.semantic_context("  jwt authentication token rotation  ")
    assert sem_res.ok is True
    assert [item["id"] for item in sem_res.items] == [21]

    # 4. /api/timeline: anchor XOR query, ignores User Prompt #<n>, handles isError: true
    with pytest.raises(ClaudeMemError):
        client.timeline()
    with pytest.raises(ClaudeMemError):
        client.timeline(anchor=12, query="auth")

    tl_res = client.timeline(anchor=12)
    assert tl_res.ok is True
    assert 999 not in tl_res.observation_ids
    assert tl_res.observation_ids == [12, 45]
    assert [item["id"] for item in tl_res.items] == [12, 45]

    state.timeline_payload = {
        "isError": True,
        "text": "Missing anchor #777 in error text",
    }
    tl_err = client.timeline(query="missing")
    assert tl_err.ok is False
    assert tl_err.observation_ids == []

    # 5. /api/observations/batch always sends countAccess: false; handles dict & list
    batch_dict = client.get_observations([12, 12, 99])
    assert batch_dict.ok is True
    assert [o["id"] for o in batch_dict.observations] == [12]
    assert state.requests[-1].body == {
        "ids": [12, 99],
        "countAccess": False,
        "project": "proj-a",
    }
    state.batch_shape = "list"
    batch_list = client.get_observations([12])
    assert batch_list.ok is True
    assert [o["id"] for o in batch_list.observations] == [12]


def test_save_opt_in_redaction_and_refusals(
    mock_worker: tuple[str, _MockWorkerState],
) -> None:
    url, state = mock_worker
    readonly_client = ClaudeMemClient(ClaudeMemConfig(project="proj-a", worker_url=url))
    with pytest.raises(ClaudeMemError):
        readonly_client.save_memory("should fail closed")
    assert state.requests == []

    writer = ClaudeMemClient(
        ClaudeMemConfig(project="proj-a", worker_url=url, allow_save=True)
    )
    # Empty after redaction skips network call completely
    skipped = writer.save_memory("<private>all secret</private>   ")
    assert skipped.ok is True and skipped.saved is False and skipped.skipped is True
    assert state.requests == []

    # Redacts text, title, and metadata recursively before POST
    saved = writer.save_memory(
        "Keep <private>secret</private> token sk-1234567890abcdef",
        title="Title Bearer mytoken123",
        metadata={"ghp_1234567890ab": "AIzaSyDummyKey1234567890"},
    )
    assert saved.ok is True and saved.saved is True and saved.observation_id == 77
    sent = state.requests[-1].body
    serialized = json.dumps(sent)
    assert "secret" not in serialized
    assert "sk-1234567890abcdef" not in serialized
    assert "mytoken123" not in serialized
    assert "ghp_1234567890ab" not in serialized
    assert "AIzaSyDummyKey1234567890" not in serialized

    # Inspect 2xx refusal shapes
    state.save_response = {"success": False, "error": "quota exceeded"}
    refused1 = writer.save_memory("valid memory")
    assert refused1.ok is False and refused1.saved is False

    state.save_response = {"saved": False, "message": "duplicate"}
    refused2 = writer.save_memory("valid memory")
    assert refused2.ok is False and refused2.saved is False


def test_redirect_proxy_oversized_truncated_and_offline_degradation(
    mock_worker: tuple[str, _MockWorkerState],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url, state = mock_worker
    # Env proxy must be ignored by ProxyHandler({})
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")

    client = ClaudeMemClient(
        ClaudeMemConfig(
            project="proj-a",
            worker_url=url,
            max_response_bytes=512,
            timeout_seconds=1.0,
        )
    )

    state.mode = "redirect"
    redir = client.search("test")
    assert redir.ok is False and redir.items == []
    assert state.redirect_hits == 0

    state.mode = "oversized"
    big = client.search("test")
    assert big.ok is False and big.items == []

    state.mode = "truncated"
    trunc = client.search("test")
    assert trunc.ok is False and trunc.items == []

    state.mode = "truncated_valid_json"
    trunc_health = client.health()
    assert trunc_health.ok is False
    assert trunc_health.error is not None and "Truncated" in trunc_health.error

    state.mode = "deep_json"
    default_limit_client = ClaudeMemClient(
        ClaudeMemConfig(project="proj-a", worker_url=url, timeout_seconds=1.0)
    )
    deep_search = default_limit_client.search("test")
    assert deep_search.ok is False and deep_search.offline is False
    assert deep_search.items == []
    assert deep_search.error is not None and "Invalid JSON" in deep_search.error

    state.mode = "huge_int_json"
    prev_digits = (
        sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else None
    )
    if prev_digits is not None and hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(4300)
        patch_ctx: Any = nullcontext()
    else:
        patch_ctx = mock.patch(
            "claude_code_log.claude_mem.json.loads",
            side_effect=ValueError("Exceeds the limit (4300 digits)"),
        )
    try:
        with patch_ctx:
            huge_search = default_limit_client.search("test")
    finally:
        if prev_digits is not None and hasattr(sys, "set_int_max_str_digits"):
            sys.set_int_max_str_digits(prev_digits)
    assert huge_search.ok is False and huge_search.offline is False
    assert huge_search.items == []
    assert huge_search.error is not None and "Invalid JSON" in huge_search.error

    state.mode = "huge_content_length"
    huge_cl_search = default_limit_client.search("test")
    assert huge_cl_search.ok is False and huge_cl_search.offline is False
    assert huge_cl_search.items == []
    assert (
        huge_cl_search.error is not None
        and "Invalid Content-Length header" in huge_cl_search.error
    )

    state.mode = "leading_zero_content_length"
    lz_search = default_limit_client.search("test")
    assert lz_search.ok is True and lz_search.offline is False
    assert len(lz_search.items) == 1 and lz_search.items[0]["id"] == 12

    # Unreachable loopback port degrades cleanly offline
    offline_client = ClaudeMemClient(
        ClaudeMemConfig(
            project="proj-a", worker_url="http://127.0.0.1:1", timeout_seconds=0.5
        )
    )
    off_health = offline_client.health()
    assert off_health.ok is False and off_health.offline is True
    off_search = offline_client.search("test")
    assert (
        off_search.ok is False and off_search.offline is True and off_search.items == []
    )


# ---------------------------------------------------------------------------
# Built-in MessageTransformer plugin rendering & XSS safety tests
# ---------------------------------------------------------------------------


def test_claude_mem_plugin_tool_name_matching_and_non_interference() -> None:
    reset_cache()
    assert parse_claude_mem_tool_name("mcp__claude-mem__search") == "search"
    assert (
        parse_claude_mem_tool_name("mcp__plugin_claude-mem_mcp-search__timeline")
        == "timeline"
    )
    assert (
        parse_claude_mem_tool_name("mcp__plugin_cmem_cmem__get_observations")
        == "get_observations"
    )
    assert parse_claude_mem_tool_name("mcp__cmem__save_memory") == "save_memory"
    assert (
        parse_claude_mem_tool_name("mcp__openaiDeveloperDocs__fetch_openai_doc") is None
    )
    assert parse_claude_mem_tool_name("mcp__clmail__communicate") is None

    unrelated = ToolUseContent(
        type="tool_use",
        id="u1",
        name="mcp__clmail__communicate",
        input={"action": "list"},
    )
    content = create_tool_use_message(MessageMeta.empty(), unrelated, {}).content
    assert type(content) is ToolUseMessage
    reset_cache()


def test_claude_mem_plugin_renders_html_markdown_and_collapsible() -> None:
    reset_cache()
    meta = MessageMeta.empty()
    context: dict[str, ToolUseContent] = {}
    tool_use = ToolUseContent(
        type="tool_use",
        id="cm1",
        name="mcp__claude-mem__search",
        input={"query": "oauth flow", "project": "demo-app", "obs_type": "decision"},
    )
    use_msg = create_tool_use_message(meta, tool_use, context).content
    assert isinstance(use_msg, ClaudeMemInputMessage)

    long_obs = [
        {
            "id": i,
            "obs_type": "decision",
            "title": f"Observation {i}",
            "project": "demo-app",
            "narrative": f"Line detail for item {i}.",
        }
        for i in range(1, 16)
    ]
    res_msg = create_tool_result_message(
        meta,
        ToolResultContent(
            type="tool_result",
            tool_use_id=tool_use.id,
            content=[{"type": "text", "text": json.dumps({"observations": long_obs})}],
        ),
        context,
    ).content
    assert isinstance(res_msg, ClaudeMemResultMessage)
    assert res_msg.has_markdown is True

    html = HtmlRenderer(image_export_mode="placeholder")
    use_html = html.format_content(TemplateMessage(use_msg))
    use_title = html.title_content(TemplateMessage(use_msg))
    res_html = html.format_content(TemplateMessage(res_msg))
    assert "oauth flow" in use_html
    assert use_title == "🧠 Claude-Mem Search"
    assert "<details" in res_html
    assert "#1" in res_html
    assert "Observation 15" in res_html

    md = MarkdownRenderer()
    use_md = md.format_content(TemplateMessage(use_msg))
    res_md = md.format_content(TemplateMessage(res_msg))
    assert "oauth flow" in use_md
    assert "**#1** [decision] Observation 1" in res_md
    reset_cache()


def test_claude_mem_plugin_escapes_xss_in_html_and_markdown() -> None:
    reset_cache()
    payload = "<img src=x onerror=alert(1)>"
    meta = MessageMeta.empty()
    context: dict[str, ToolUseContent] = {}
    tool_use = ToolUseContent(
        type="tool_use",
        id="xss1",
        name="mcp__claude-mem__search",
        input={"query": payload, "project": payload, payload: payload},
    )
    use_msg = create_tool_use_message(meta, tool_use, context).content
    res_obs = create_tool_result_message(
        meta,
        ToolResultContent(
            type="tool_result",
            tool_use_id=tool_use.id,
            content=json.dumps(
                {
                    "observations": [
                        {
                            "id": 1,
                            "obs_type": payload,
                            "title": payload,
                            "project": payload,
                            "narrative": payload,
                        }
                    ]
                }
            ),
        ),
        context,
    ).content
    res_err = create_tool_result_message(
        meta,
        ToolResultContent(
            type="tool_result",
            tool_use_id=tool_use.id,
            is_error=True,
            content=json.dumps({"isError": True, "error": payload}),
        ),
        context,
    ).content
    direct_msg = ClaudeMemInputMessage(
        meta=meta,
        input=ToolUseContent(type="tool_use", id="xss2", name=payload, input={}),
        tool_use_id="xss2",
        tool_name=payload,
    )
    assert isinstance(use_msg, ClaudeMemInputMessage)
    assert isinstance(res_obs, ClaudeMemResultMessage)
    assert isinstance(res_err, ClaudeMemResultMessage)
    assert res_err.is_error is True

    for renderer in (HtmlRenderer(image_export_mode="placeholder"), MarkdownRenderer()):
        for msg in (use_msg, res_obs, res_err, direct_msg):
            tm = TemplateMessage(msg)
            rendered_body = renderer.format_content(tm)
            rendered_title = renderer.title_content(tm) or ""
            assert "<img" not in rendered_body.lower()
            assert "<img" not in rendered_title.lower()
    reset_cache()


def test_claude_mem_plugin_preserves_nontext_blocks_full_narrative_and_error_title() -> (
    None
):
    reset_cache()
    meta = MessageMeta.empty()
    context: dict[str, ToolUseContent] = {}
    tool_use = ToolUseContent(
        type="tool_use",
        id="cm_edge",
        name="mcp__claude-mem__get_observations",
        input={"ids": [1]},
    )
    create_tool_use_message(meta, tool_use, context)

    # 1. Mixed text + non-text blocks fall back to generic ToolResultMessage
    mixed = create_tool_result_message(
        meta,
        ToolResultContent(
            type="tool_result",
            tool_use_id=tool_use.id,
            content=[
                {"type": "text", "text": "Summary text"},
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": "iVBORw0KGgo=",
                    },
                },
            ],
        ),
        context,
    ).content
    assert not isinstance(mixed, ClaudeMemResultMessage)

    # 2. Multi-line and >240 char narratives are preserved in full in both HTML & Markdown
    long_tail = "TAIL_AFTER_240_" + ("z" * 260)
    full_narrative = f"Reason line 1\nRequired follow-up\n{long_tail}"
    obs_msg = create_tool_result_message(
        meta,
        ToolResultContent(
            type="tool_result",
            tool_use_id=tool_use.id,
            content=[
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "observations": [
                                {
                                    "id": 7,
                                    "title": "Detailed observation",
                                    "narrative": full_narrative,
                                }
                            ]
                        }
                    ),
                }
            ],
        ),
        context,
    ).content
    assert isinstance(obs_msg, ClaudeMemResultMessage)
    html = HtmlRenderer(image_export_mode="placeholder")
    md = MarkdownRenderer()
    obs_html = html.format_content(TemplateMessage(obs_msg))
    obs_md = md.format_content(TemplateMessage(obs_msg))
    assert "Required follow-up" in obs_html
    assert long_tail in obs_html
    assert "Required follow-up" in obs_md
    assert long_tail in obs_md

    # 3. Error results retain "Error" title while successful results keep empty title
    err_msg = create_tool_result_message(
        meta,
        ToolResultContent(
            type="tool_result",
            tool_use_id=tool_use.id,
            is_error=True,
            content="Request rejected",
        ),
        context,
    ).content
    assert isinstance(err_msg, ClaudeMemResultMessage)
    assert md.title_content(TemplateMessage(err_msg)) == "Error"
    assert html.title_content(TemplateMessage(err_msg)) == "Error"
    assert md.title_content(TemplateMessage(obs_msg)) == ""
    reset_cache()
