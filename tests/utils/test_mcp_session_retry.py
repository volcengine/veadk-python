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

from unittest.mock import AsyncMock

import pytest

from veadk.utils.patches import (
    _is_dead_mcp_session,
    _is_safe_mcp_tool_retry,
    _retry_once_on_dead_mcp_session,
    patch_mcp_session_retry,
)


class BrokenResourceError(Exception):
    pass


class ClosedResourceError(Exception):
    pass


class EndOfStream(Exception):
    pass


class ReadError(Exception):
    pass


class RemoteProtocolError(Exception):
    pass


class ConnectError(Exception):
    pass


@pytest.mark.parametrize(
    "error, dead",
    [
        (RuntimeError("Session terminated"), True),
        (RuntimeError("Invalid session ID: abc"), True),
        (ConnectionError("boom"), True),
        (BrokenResourceError("x"), True),
        (ValueError("bad argument"), False),
    ],
)
def test_is_dead_session(error, dead):
    assert _is_dead_mcp_session(error) is dead


@pytest.mark.parametrize(
    "error, safe",
    [
        (RuntimeError("Session terminated"), True),
        (RuntimeError("Invalid session ID: abc"), True),
        (RuntimeError("Session may have expired or does not exist"), True),
        (ConnectionError("Failed to create MCP session: connect refused"), True),
        (ConnectionError("MCP session task has not been started"), True),
        (
            ConnectionError(
                "MCP session task has already terminated: connection lost"
            ),
            True,
        ),
        (ConnectError("connection refused"), True),
        (ConnectionError("MCP session connection lost: EOF"), False),
        (
            ConnectionError("MCP session connection lost: Session terminated"),
            False,
        ),
        (ConnectionError("boom"), False),
        (ReadError("reset by peer"), False),
        (RemoteProtocolError("peer closed connection"), False),
        (EndOfStream("eof"), False),
        (BrokenResourceError("broken"), False),
        (ClosedResourceError("closed"), False),
    ],
)
def test_is_safe_mcp_tool_retry(error, safe):
    assert _is_safe_mcp_tool_retry(error) is safe


class _Fake:
    """Minimal stand-in exposing `_mcp_session_manager` like McpTool/McpToolset."""

    def __init__(self, fail_times, error=None):
        self._fail_times = fail_times
        self._error = error or RuntimeError("Session terminated")
        self.calls = 0
        self._mcp_session_manager = AsyncMock()

    async def run(self, *args, **kwargs):
        self.calls += 1
        if self.calls <= self._fail_times:
            raise self._error
        return "ok"


@pytest.mark.asyncio
async def test_retry_reconnects_and_succeeds():
    wrapped = _retry_once_on_dead_mcp_session(_Fake.run)
    obj = _Fake(fail_times=1)
    assert await wrapped(obj) == "ok"
    assert obj.calls == 2  # failed once, retried once
    obj._mcp_session_manager.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_non_dead_error_not_retried():
    async def boom(self, *a, **k):
        raise ValueError("nope")

    wrapped = _retry_once_on_dead_mcp_session(boom)
    obj = _Fake(fail_times=0)
    with pytest.raises(ValueError):
        await wrapped(obj)
    obj._mcp_session_manager.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_only_once_then_reraises():
    wrapped = _retry_once_on_dead_mcp_session(_Fake.run)
    obj = _Fake(fail_times=2)  # fails on both attempts
    with pytest.raises(RuntimeError, match="Session terminated"):
        await wrapped(obj)
    assert obj.calls == 2  # original + one retry, no more


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("MCP session connection lost: remote closed"),
        ReadError("connection reset"),
        RemoteProtocolError("Server disconnected without sending a response"),
        EndOfStream("stream ended"),
        BrokenResourceError("broken pipe"),
        ClosedResourceError("stream closed"),
    ],
)
async def test_tool_call_drops_session_without_replaying_ambiguous_error(error):
    wrapped = _retry_once_on_dead_mcp_session(
        _Fake.run, retry_on_ambiguous_error=False
    )
    obj = _Fake(fail_times=1, error=error)
    with pytest.raises(type(error)):
        await wrapped(obj)
    assert obj.calls == 1  # must not replay side-effecting tool call
    obj._mcp_session_manager.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("Session terminated"),
        RuntimeError("Invalid session ID: stale"),
        ConnectionError("Failed to create MCP session: connect timeout"),
        ConnectionError("MCP session task has already terminated: eof"),
        ConnectError("connection refused"),
    ],
)
async def test_tool_call_still_retries_pre_execution_errors(error):
    wrapped = _retry_once_on_dead_mcp_session(
        _Fake.run, retry_on_ambiguous_error=False
    )
    obj = _Fake(fail_times=1, error=error)
    assert await wrapped(obj) == "ok"
    assert obj.calls == 2
    obj._mcp_session_manager.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_tool_call_preserves_original_error_if_close_fails():
    wrapped = _retry_once_on_dead_mcp_session(
        _Fake.run, retry_on_ambiguous_error=False
    )
    obj = _Fake(
        fail_times=1, error=ConnectionError("MCP session connection lost: reset")
    )
    obj._mcp_session_manager.close.side_effect = RuntimeError("teardown failed")
    with pytest.raises(ConnectionError, match="MCP session connection lost"):
        await wrapped(obj)
    assert obj.calls == 1
    obj._mcp_session_manager.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_tools_still_retries_ambiguous_transport_errors():
    wrapped = _retry_once_on_dead_mcp_session(
        _Fake.run, retry_on_ambiguous_error=True
    )
    obj = _Fake(
        fail_times=1, error=ConnectionError("MCP session connection lost: reset")
    )
    assert await wrapped(obj) == "ok"
    assert obj.calls == 2
    obj._mcp_session_manager.close.assert_awaited_once()


def test_apply_patch_idempotent_and_wraps():
    from google.adk.tools.mcp_tool.mcp_tool import McpTool
    from google.adk.tools.mcp_tool.mcp_toolset import McpToolset

    patch_mcp_session_retry()
    patch_mcp_session_retry()  # second call is a no-op
    assert McpTool._veadk_mcp_retry_patched is True
    assert McpToolset._veadk_mcp_retry_patched is True
    assert hasattr(McpTool._run_async_impl, "__wrapped__")
    assert hasattr(McpToolset.get_tools, "__wrapped__")


@pytest.mark.asyncio
async def test_patch_wires_tool_no_replay_and_toolset_retry(monkeypatch):
    from google.adk.tools.mcp_tool.mcp_tool import McpTool
    from google.adk.tools.mcp_tool.mcp_toolset import McpToolset

    tool_calls = 0
    toolset_calls = 0

    async def fake_tool_run(self, *args, **kwargs):
        nonlocal tool_calls
        tool_calls += 1
        raise ConnectionError("MCP session connection lost: reset")

    async def fake_get_tools(self, *args, **kwargs):
        nonlocal toolset_calls
        toolset_calls += 1
        if toolset_calls == 1:
            raise ConnectionError("MCP session connection lost: reset")
        return ["ok"]

    monkeypatch.setattr(McpTool, "_run_async_impl", fake_tool_run)
    monkeypatch.setattr(McpTool, "_veadk_mcp_retry_patched", False, raising=False)
    monkeypatch.setattr(McpToolset, "get_tools", fake_get_tools)
    monkeypatch.setattr(McpToolset, "_veadk_mcp_retry_patched", False, raising=False)

    patch_mcp_session_retry()

    tool_stub = _Fake(fail_times=0)
    with pytest.raises(ConnectionError, match="MCP session connection lost"):
        await McpTool._run_async_impl(tool_stub)
    assert tool_calls == 1
    tool_stub._mcp_session_manager.close.assert_awaited_once()

    toolset_stub = _Fake(fail_times=0)
    assert await McpToolset.get_tools(toolset_stub) == ["ok"]
    assert toolset_calls == 2
    toolset_stub._mcp_session_manager.close.assert_awaited_once()
