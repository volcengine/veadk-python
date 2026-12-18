# Copyright (c) 2025 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Native Context tool contracts over real HTTP."""

import asyncio
import importlib
import json
import threading
from collections.abc import Callable, Coroutine
from typing import Any, cast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from veadk.tools import get_builtin_tool


def _context_search() -> Callable[[str], Coroutine[Any, Any, dict]]:
    return cast(
        Callable[[str], Coroutine[Any, Any, dict]], get_builtin_tool("context_search")
    )


@pytest.fixture
def provider(monkeypatch):
    module = importlib.import_module("veadk.tools.builtin_tools.context_search")
    state = {"status": 200, "body": {"results": []}, "requests": [], "broken": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            state["requests"].append((self.path, self.headers, json.loads(raw)))
            self.send_response(state["status"])
            self.send_header("Content-Type", "application/json")
            if state["broken"]:
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"{")
                self.close_connection = True
                return
            self.end_headers()
            if state.get("hold"):
                state["hold"].wait(timeout=2)
            body = state["body"]
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            try:
                self.wfile.write(data)
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.01), daemon=True
    )
    worker.start()
    monkeypatch.setattr(
        module, "_SEARCH_URL", f"http://127.0.0.1:{server.server_port}/v1/search"
    )
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("CONTEXT_DEV_API_KEY", "synthetic-fixture-value")
    yield state
    server.shutdown()
    server.server_close()
    worker.join(timeout=2)


def test_native_registry_and_studio_declaration():
    from google.adk.tools.function_tool import FunctionTool

    from frontend.server.studio_tools.veadk_builtin_tools import (
        _deferred_schema,
        _schema,
        _schemas_match,
    )

    function = _context_search()
    assert _schemas_match(
        _schema(FunctionTool(func=function)), _deferred_schema("context_search")
    )


@pytest.mark.asyncio
async def test_actual_function_tool_request_and_highlights(provider):
    from google.adk.agents import Agent
    from google.adk.agents.invocation_context import InvocationContext
    from google.adk.sessions import InMemorySessionService, Session
    from google.adk.tools.function_tool import FunctionTool
    from google.adk.tools.tool_context import ToolContext

    provider["body"] = {
        "results": [
            {
                "title": "Guide",
                "url": "https://example.com/guide",
                "description": "Summary",
                "highlights": ["Relevant passage"],
            }
        ]
    }
    context = ToolContext(
        InvocationContext(
            agent=Agent(name="native_fixture"),
            session_service=InMemorySessionService(),
            session=Session(id="session", app_name="fixture", user_id="user"),
            invocation_id="request",
        )
    )
    result = await FunctionTool(func=_context_search()).run_async(
        args={"query": 'Unicode 中文 and "quoted"  words'}, tool_context=context
    )
    assert result["results"][0]["content"] == "Relevant passage"
    assert result["results"][0]["content_source"] == "highlights"
    path, headers, body = provider["requests"][0]
    assert path == "/v1/search"
    assert headers["Authorization"] == "Bearer synthetic-fixture-value"
    assert body == {
        "query": 'Unicode 中文 and "quoted"  words',
        "index": {"id": "web", "highlights": {"maxCharacters": 4000}},
        "limit": 5,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "  ", "x" * 501, "\ud800", None, True])
async def test_invalid_query_never_sends(provider, query):
    result = await _context_search()(query)
    assert "error" in result and not provider["requests"]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "  "])
async def test_missing_key_never_sends(provider, monkeypatch, key):
    if key is None:
        monkeypatch.delenv("CONTEXT_DEV_API_KEY")
    else:
        monkeypatch.setenv("CONTEXT_DEV_API_KEY", key)
    result = await _context_search()("query")
    assert "CONTEXT_DEV_API_KEY" in result["error"] and not provider["requests"]


@pytest.mark.asyncio
async def test_empty_and_partial_hit_responses(provider):
    tool = _context_search()
    assert await tool("query") == {"results": []}
    provider["body"] = {
        "results": [
            None,
            {"url": ""},
            {"url": "javascript:alert(1)"},
            {"url": "https://user:pass@example.com"},
            {
                "title": None,
                "url": "https://example.com",
                "description": "Fallback",
                "highlights": None,
            },
            {
                "title": "Healthy",
                "url": "https://example.org",
                "highlights": ["Passage"],
            },
        ]
    }
    rows = (await tool("query"))["results"]
    assert len(rows) == 2
    assert (
        rows[0]["content"] == "Fallback" and rows[0]["content_source"] == "description"
    )
    assert rows[1]["content"] == "Passage"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [{}, {"results": None}, {"results": "bad"}, b"not json", b"x" * 2_000_001]
)
async def test_invalid_envelope_and_body_bound(provider, body):
    provider["body"] = body
    assert "error" in await _context_search()("query")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 401, 402, 403, 429, 500])
async def test_http_failure_is_safe_and_no_redirect(provider, status, caplog, capsys):
    provider["status"] = status
    provider["body"] = {"error": 'synthetic-fixture-value untrusted "diagnostic"'}
    result = await _context_search()("query")
    assert "error" in result and len(provider["requests"]) == 1
    rendered = json.dumps(result) + caplog.text + capsys.readouterr().out
    assert "synthetic-fixture-value" not in rendered and "diagnostic" not in rendered


@pytest.mark.asyncio
async def test_broken_body_is_safe(provider):
    provider["broken"] = True
    result = await _context_search()("query")
    assert "error" in result and "Traceback" not in result["error"]


@pytest.mark.asyncio
async def test_output_bound(provider):
    provider["body"] = {
        "results": [
            {
                "url": "https://example.com/",
                "title": "T" * 10000,
                "highlights": ["x" * 10000],
            }
            for _ in range(20)
        ]
    }
    rows = (await _context_search()("query"))["results"]
    assert len(rows) == 5
    assert all(len(row["content"]) <= 4000 and len(row["title"]) <= 512 for row in rows)


@pytest.mark.asyncio
async def test_total_deadline(provider, monkeypatch):
    module = importlib.import_module("veadk.tools.builtin_tools.context_search")
    monkeypatch.setattr(module, "_TIMEOUT_SECONDS", 0.05)
    provider["hold"] = threading.Event()
    try:
        result = await _context_search()("query")
        assert "timed out" in result["error"].lower()
    finally:
        provider["hold"].set()


@pytest.mark.asyncio
async def test_cancellation_propagates(provider):
    provider["hold"] = threading.Event()
    task = asyncio.create_task(_context_search()("query"))
    try:
        for _ in range(200):
            if provider["requests"]:
                break
            await asyncio.sleep(0.01)
        assert provider["requests"]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        provider["hold"].set()
