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

"""Runtime support for Pi custom tools.

This module owns the per-turn localhost bridge and the generated Pi extension
that calls back into it. ADK tool collection/execution lives in tools_bridge.py.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import tempfile
from pathlib import Path
from typing import Any

from typing_extensions import Self

from veadk.runtime.piagent.tools_bridge import (
    MAX_TOOL_RESULT_BYTES,
    PiToolBundle,
    PiToolSpec,
)
from veadk.utils.logger import get_logger

logger = get_logger(__name__)

_MAX_REQUEST_BYTES = 1_000_000


class PiToolRuntime:
    """Per-turn Pi tool bridge plus generated extension file."""

    def __init__(self, bundle: PiToolBundle):
        self.bundle = bundle
        self.url = ""
        self.extension_path = ""
        self.tool_names: list[str] = []
        self._server: asyncio.AbstractServer | None = None
        self._token = secrets.token_urlsafe(24)
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None

    async def __aenter__(self) -> Self:
        if not self.bundle.has_tools:
            return self

        self._server = await asyncio.start_server(
            self._handle_client,
            host="127.0.0.1",
            port=0,
        )
        socket = self._server.sockets[0]
        host, port = socket.getsockname()[:2]
        self.url = f"http://{host}:{port}"

        self._tmpdir = tempfile.TemporaryDirectory(prefix="veadk-piagent-tools-")
        extension = Path(self._tmpdir.name) / "veadk-tools.ts"
        extension.write_text(
            render_extension(self.bundle.specs, self.url, self._token),
            encoding="utf-8",
        )
        self.extension_path = str(extension)
        self.tool_names = [spec.name for spec in self.bundle.specs]
        logger.info(f"piagent: generated tool extension for {self.tool_names}")
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    @property
    def enabled(self) -> bool:
        return bool(self.extension_path and self.tool_names)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request = await _read_http_json(reader)
            status, payload = await self._dispatch(request)
            await _write_json_response(writer, status, payload)
        except Exception as e:  # noqa: BLE001 - bridge protocol failures
            await _write_json_response(writer, 500, {"ok": False, "error": str(e)})
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception as e:  # noqa: BLE001
                logger.debug(
                    "piagent: failed to close tool bridge response writer: %s",
                    type(e).__name__,
                )

    async def _dispatch(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if request["method"] != "POST" or request["path"] != "/call":
            return 404, {"ok": False, "error": "not found"}
        auth = request["headers"].get("authorization", "")
        if auth != f"Bearer {self._token}":
            return 401, {"ok": False, "error": "unauthorized"}

        body = request["body"]
        tool_name = str(body.get("toolName") or "")
        args = body.get("args")
        if not isinstance(args, dict):
            args = {}

        executor = self.bundle.executors.get(tool_name)
        if executor is None:
            return 404, {"ok": False, "error": f"unknown tool: {tool_name}"}

        tool_call_id = str(body.get("toolCallId") or "")
        result = _tool_result_to_pi_result(await executor(args, tool_call_id))
        return 200, {"ok": True, "result": result}


async def _read_http_json(reader: asyncio.StreamReader) -> dict[str, Any]:
    head = await reader.readuntil(b"\r\n\r\n")
    if len(head) > _MAX_REQUEST_BYTES:
        raise ValueError("request headers are too large")
    header_text = head.decode("iso-8859-1")
    lines = header_text.split("\r\n")
    method, path, _version = lines[0].split(" ", 2)
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        headers[key.strip().lower()] = value.strip()

    length = int(headers.get("content-length", "0") or "0")
    if length > _MAX_REQUEST_BYTES:
        raise ValueError("request body is too large")
    raw_body = await reader.readexactly(length) if length else b"{}"
    try:
        body = json.loads(raw_body.decode("utf-8") or "{}")
    except json.JSONDecodeError as e:
        raise ValueError("invalid JSON request body") from e
    if not isinstance(body, dict):
        raise TypeError("request body must be a JSON object")
    return {"method": method, "path": path, "headers": headers, "body": body}


async def _write_json_response(
    writer: asyncio.StreamWriter, status: int, payload: dict[str, Any]
) -> None:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    reason = {
        200: "OK",
        400: "Bad Request",
        401: "Unauthorized",
        404: "Not Found",
        500: "Internal Server Error",
    }.get(status, "OK")
    header = (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(data)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    writer.write(header + data)
    await writer.drain()


def render_extension(specs: list[PiToolSpec], bridge_url: str, token: str) -> str:
    registrations = "\n\n".join(_render_tool(spec) for spec in specs)
    return (
        f"const BRIDGE_URL = {_js(bridge_url)};\n"
        f"const TOKEN = {_js(token)};\n\n"
        "async function callBridge(toolName, toolCallId, params, signal) {\n"
        "  const response = await fetch(`${BRIDGE_URL}/call`, {\n"
        '    method: "POST",\n'
        "    signal,\n"
        "    headers: {\n"
        '      "Authorization": `Bearer ${TOKEN}`,\n'
        '      "Content-Type": "application/json",\n'
        "    },\n"
        "    body: JSON.stringify({ toolName, toolCallId, args: params ?? {} }),\n"
        "  });\n"
        "  let data = {};\n"
        "  try { data = await response.json(); } catch (_) {}\n"
        "  if (!response.ok || !data.ok) {\n"
        "    throw new Error(data.error || `VeADK tool bridge failed: ${response.status}`);\n"
        "  }\n"
        "  return data.result ?? {\n"
        '    content: [{ type: "text", text: String(data.content ?? "") }],\n'
        "    details: data.details ?? {},\n"
        "  };\n"
        "}\n\n"
        "export default function (pi) {\n"
        f"{registrations}\n"
        "}\n"
    )


def _render_tool(spec: PiToolSpec) -> str:
    return (
        "  pi.registerTool({\n"
        f"    name: {_js(spec.name)},\n"
        f"    label: {_js(spec.label)},\n"
        f"    description: {_js(spec.description)},\n"
        f"    parameters: JSON.parse({_js(_js(spec.parameters))}),\n"
        "    async execute(toolCallId, params, signal, _onUpdate, _ctx) {\n"
        f"      return await callBridge({_js(spec.name)}, toolCallId, params, signal);\n"
        "    },\n"
        "  });"
    )


def _js(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _tool_result_to_pi_result(value: Any) -> dict[str, Any]:
    """Normalize ADK tool output into the result shape expected by Pi tools."""

    if isinstance(value, dict) and isinstance(value.get("content"), list):
        result = dict(value)
        result.setdefault("details", {})
        return _cap_pi_tool_result(result)

    if isinstance(value, str):
        text = value
        structured = {"result": value}
    else:
        structured = value
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            text = str(value)

    return _cap_pi_tool_result(
        {
            "content": [{"type": "text", "text": text}],
            "structuredContent": structured,
            "details": {},
            "isError": bool(isinstance(value, dict) and value.get("isError")),
        }
    )


def _json_size(value: Any) -> int:
    return len(
        json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    )


def _fit_json_text(text: str, max_json_bytes: int) -> str:
    """Return a prefix whose JSON-encoded UTF-8 form fits the byte budget."""
    if max_json_bytes <= 0:
        return ""
    if len(json.dumps(text, ensure_ascii=False).encode("utf-8")) <= max_json_bytes:
        return text
    suffix = "\n...[truncated]"
    if len(json.dumps(suffix, ensure_ascii=False).encode("utf-8")) > max_json_bytes:
        return ""
    # JSON escaping never shrinks text, so a longer prefix cannot fit.
    text = text[:max_json_bytes]
    low, high = 0, len(text)
    best = ""
    while low <= high:
        middle = (low + high) // 2
        candidate = text[:middle] + suffix
        if (
            len(json.dumps(candidate, ensure_ascii=False).encode("utf-8"))
            <= max_json_bytes
        ):
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


def _cap_pi_tool_result(
    result: dict[str, Any],
    *,
    max_bytes: int = MAX_TOOL_RESULT_BYTES,
) -> dict[str, Any]:
    """Keep a Pi tool result within the JSONL bridge size budget."""
    if _json_size(result) <= max_bytes:
        return result

    is_error = result.get("isError", False)
    content = result.get("content")
    text_parts: list[str] = []
    non_text_parts: list[Any] = []
    if isinstance(content, list):
        for part in content:
            if (
                isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            ):
                text_parts.append(part["text"])
            else:
                non_text_parts.append(part)

    kept_parts: list[Any] = []
    kept_bytes = 0
    for part in non_text_parts:
        # Keep small images and other non-text parts while reserving most of
        # the budget for the model-visible text.
        part_bytes = _json_size(part)
        if kept_bytes + part_bytes <= max_bytes // 2:
            kept_parts.append(part)
            kept_bytes += part_bytes
        else:
            text_parts.append("[non-text tool result truncated]")

    text = "\n\n".join(text_parts)
    if not text:
        structured = result.get("structuredContent")
        if structured is None:
            text = "[tool result truncated]"
        else:
            text = json.dumps(
                structured,
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            )

    bounded = {
        "content": [*kept_parts, {"type": "text", "text": ""}],
        "structuredContent": {"truncated": True},
        "details": {},
        "isError": is_error,
    }
    text_budget = max_bytes - _json_size(bounded) + 2
    if text_budget > 0:
        bounded["content"][-1]["text"] = _fit_json_text(text, text_budget)
        if _json_size(bounded) <= max_bytes:
            return bounded

    fallback = {
        "content": [{"type": "text", "text": ""}],
        "structuredContent": {"truncated": True},
        "details": {},
        "isError": is_error,
    }
    fallback_budget = max_bytes - _json_size(fallback) + 2
    if fallback_budget > 0:
        fallback["content"][0]["text"] = _fit_json_text(text, fallback_budget)
    return fallback
