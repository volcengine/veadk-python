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

"""Async JSONL RPC client for ``pi --mode rpc``."""

from __future__ import annotations

import asyncio
import json
import math
import os
import uuid
from collections import deque
from typing import Any, AsyncIterator

from veadk.runtime.piagent.config import PiAgentConfig
from veadk.utils.logger import get_logger

logger = get_logger(__name__)

_RPC_READ_CHUNK_BYTES = 64 * 1024
_MAX_RPC_LINE_BYTES = 32 * 1024 * 1024
_MAX_STDERR_LINE_CHARS = 2_000
_MAX_STDERR_PENDING_BYTES = 64 * 1024


class PiAgentRpcError(RuntimeError):
    """Raised when the Pi RPC process or protocol fails."""


class _LineReader:
    """Read newline-delimited bytes without StreamReader's 64 KiB line limit."""

    def __init__(
        self,
        stream: asyncio.StreamReader,
        *,
        max_line_bytes: int = _MAX_RPC_LINE_BYTES,
        chunk_bytes: int = _RPC_READ_CHUNK_BYTES,
    ) -> None:
        if max_line_bytes <= 0:
            raise ValueError("max_line_bytes must be positive")
        if chunk_bytes <= 0:
            raise ValueError("chunk_bytes must be positive")
        self._stream = stream
        self._buffer = bytearray()
        self._scan_from = 0
        self._eof = False
        self._max_line_bytes = max_line_bytes
        self._chunk_bytes = chunk_bytes

    def _reset(self) -> None:
        self._buffer.clear()
        self._scan_from = 0

    def _line_limit_error(self) -> PiAgentRpcError:
        return PiAgentRpcError(
            f"Pi RPC line exceeds the {self._max_line_bytes}-byte safety limit"
        )

    async def readline(self, *, timeout: float | None) -> bytes:
        """Return one newline-terminated frame, or b"" at EOF."""
        loop = asyncio.get_running_loop()
        deadline = (
            None if timeout is None or math.isinf(timeout) else loop.time() + timeout
        )
        while True:
            newline = self._buffer.find(b"\n", self._scan_from)
            if newline >= 0:
                if newline > self._max_line_bytes:
                    self._reset()
                    raise self._line_limit_error()
                line = bytes(self._buffer[: newline + 1])
                del self._buffer[: newline + 1]
                self._scan_from = 0
                return line

            if len(self._buffer) > self._max_line_bytes:
                self._reset()
                raise self._line_limit_error()

            if self._eof:
                if not self._buffer:
                    return b""
                line = bytes(self._buffer)
                self._buffer.clear()
                self._scan_from = 0
                return line

            self._scan_from = len(self._buffer)
            wait_timeout = (
                None if deadline is None else max(0.0, deadline - loop.time())
            )
            if wait_timeout == 0.0:
                raise TimeoutError
            try:
                chunk = await asyncio.wait_for(
                    self._stream.read(self._chunk_bytes),
                    timeout=wait_timeout,
                )
            except asyncio.TimeoutError as exc:
                raise TimeoutError from exc
            if not chunk:
                self._eof = True
            else:
                self._buffer.extend(chunk)


class PiAgentRpcClient:
    """Drive a local Pi RPC subprocess."""

    def __init__(self, config: PiAgentConfig):
        self.config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_reader: _LineReader | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=50)

    async def __aenter__(self) -> "PiAgentRpcClient":
        await self.start()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    async def start(self) -> None:
        if self._proc is not None:
            return

        args = [
            self.config.binary_path,
            "--mode",
            "rpc",
            "--no-session",
            "--provider",
            self.config.model.provider_id,
            "--model",
            self.config.model.model,
        ]
        if self.config.disable_tools:
            args.append("--no-tools")
        else:
            if self.config.disable_builtin_tools:
                args.append("--no-builtin-tools")
            if self.config.tool_allowlist:
                args.extend(["--tools", ",".join(self.config.tool_allowlist)])
            if self.config.exclude_tools:
                args.extend(["--exclude-tools", ",".join(self.config.exclude_tools)])
        if self.config.disable_extension_discovery:
            args.append("--no-extensions")
        for extension in self.config.extensions:
            args.extend(["--extension", extension])
        if self.config.project_trust == "deny":
            args.append("--no-approve")
        elif self.config.project_trust == "approve":
            args.append("--approve")
        if self.config.disable_skill_discovery:
            args.append("--no-skills")
        for skill_path in self.config.skill_paths:
            args.extend(["--skill", skill_path])

        env = os.environ.copy()
        env["PI_CODING_AGENT_DIR"] = str(self.config.agent_dir)
        env[self.config.model.api_key_env] = self.config.model.api_key
        env.setdefault("PI_SKIP_VERSION_CHECK", "1")

        logger.info(
            "piagent runtime: starting pi rpc "
            f"provider={self.config.model.provider_id} "
            f"model={self.config.model.model} "
            f"skills={len(self.config.skill_paths)}"
        )
        self._proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.config.workdir),
            env=env,
        )
        if self._proc.stdout is not None:
            self._stdout_reader = _LineReader(self._proc.stdout)
        self._stderr_task = asyncio.create_task(self._collect_stderr())

    async def prompt(self, message: str) -> AsyncIterator[dict[str, Any]]:
        request_id = f"veadk-{uuid.uuid4().hex}"
        await self._write(
            {
                "id": request_id,
                "type": "prompt",
                "message": message,
            }
        )

        response_seen = False
        saw_agent_end = False
        while True:
            timeout = 1.0 if saw_agent_end else self.config.timeout_seconds
            try:
                item = await self._read(timeout=timeout)
            except TimeoutError:
                if saw_agent_end:
                    return
                await self.abort()
                raise

            if item.get("type") == "response" and item.get("id") == request_id:
                response_seen = True
                if not item.get("success", False):
                    raise PiAgentRpcError(
                        f"Pi rejected prompt: {item.get('error') or item}"
                    )
                continue

            yield item

            event_type = item.get("type")
            if event_type == "agent_settled":
                return
            if event_type == "agent_end":
                # Retry backoff can exceed the grace period for older Pi versions.
                saw_agent_end = not item.get("willRetry", False)
            elif event_type in ("agent_start", "auto_retry_start"):
                saw_agent_end = False
            if (
                event_type == "response"
                and not response_seen
                and not item.get("success", False)
            ):
                raise PiAgentRpcError(f"Pi command failed: {item.get('error') or item}")

    async def abort(self) -> None:
        if self._proc is None or self._proc.stdin is None:
            return
        try:
            await self._write({"type": "abort"})
        except Exception as e:  # noqa: BLE001
            logger.debug(f"piagent runtime: abort failed: {e}")

    async def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        self._proc = None

        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                proc.kill()
                await proc.wait()

        if self._stderr_task is not None:
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except asyncio.CancelledError:
                pass
            self._stderr_task = None
        self._stdout_reader = None

    async def _write(self, payload: dict[str, Any]) -> None:
        proc = self._require_proc()
        if proc.stdin is None:
            raise PiAgentRpcError("Pi RPC stdin is not available.")
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        proc.stdin.write(line.encode("utf-8"))
        await proc.stdin.drain()

    async def _read(self, *, timeout: float) -> dict[str, Any]:
        proc = self._require_proc()
        if proc.stdout is None or self._stdout_reader is None:
            raise PiAgentRpcError("Pi RPC stdout is not available.")
        line = await self._stdout_reader.readline(timeout=timeout)
        if not line:
            stderr = "\n".join(self._stderr_tail)
            raise PiAgentRpcError(
                f"Pi RPC process exited before completion. stderr tail: {stderr}"
            )
        text = line.decode("utf-8").rstrip("\n")
        if text.endswith("\r"):
            text = text[:-1]
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            preview = text if len(text) <= 512 else f"{text[:512]}...[truncated]"
            raise PiAgentRpcError(f"Invalid JSONL from Pi RPC: {preview}") from e

    def _require_proc(self) -> asyncio.subprocess.Process:
        if self._proc is None:
            raise PiAgentRpcError("Pi RPC process has not been started.")
        return self._proc

    async def _collect_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        pending = bytearray()
        while True:
            chunk = await proc.stderr.read(_RPC_READ_CHUNK_BYTES)
            if not chunk:
                break
            pending.extend(chunk)
            while (newline := pending.find(b"\n")) >= 0:
                line = bytes(pending[:newline])
                del pending[: newline + 1]
                self._append_stderr(line.decode("utf-8", errors="replace"))
            if len(pending) > _MAX_STDERR_PENDING_BYTES:
                del pending[: len(pending) - _MAX_STDERR_PENDING_BYTES]
        if pending:
            self._append_stderr(bytes(pending).decode("utf-8", errors="replace"))

    def _append_stderr(self, line: str) -> None:
        text = line.rstrip()
        if not text:
            return
        if len(text) > _MAX_STDERR_LINE_CHARS:
            suffix = "...[truncated]"
            keep = _MAX_STDERR_LINE_CHARS - len(suffix)
            text = suffix + text[-keep:]
        self._stderr_tail.append(text)
        logger.debug(f"piagent stderr: {text}")
