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

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path

import pytest

from veadk.runtime.piagent.client import (
    PiAgentRpcClient,
    PiAgentRpcError,
    _LineReader,
)
from veadk.runtime.piagent.config import PiAgentConfig, PiAgentModelConfig
from veadk.runtime.piagent.installer import resolve_or_install_piagent_binary


def _model() -> PiAgentModelConfig:
    return PiAgentModelConfig(
        provider_id="veadk",
        model="model-a",
        base_url="https://ark.example.com/api/v3/",
        api_key="test-key",
        api="openai-completions",
        api_key_env="VEADK_PI_MODEL_API_KEY",
    )


def _config(tmp_path: Path, binary: Path, *, timeout: float = 5) -> PiAgentConfig:
    agent_dir = tmp_path / "agent"
    model = _model()
    config = PiAgentConfig(
        binary_path=str(binary),
        agent_dir=agent_dir,
        workdir=tmp_path,
        timeout_seconds=timeout,
        model=model,
    )
    agent_dir.mkdir(exist_ok=True)
    config.models_path.write_text(json.dumps(model.to_models_json()), encoding="utf-8")
    return config


def _write_fake_pi(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="fake Pi uses a POSIX shebang")
@pytest.mark.parametrize("use_cache", [False, True], ids=["configured", "cached"])
async def test_relative_binary_with_different_workdir(tmp_path, monkeypatch, use_cache):
    monkeypatch.chdir(tmp_path)
    install_dir = Path("local-runtime")
    binary = install_dir / "pi" / "pi"
    binary.parent.mkdir(parents=True)
    _write_fake_pi(
        binary,
        "import json, sys\n"
        "sys.stdin.readline()\n"
        "print(json.dumps({'type': 'agent_settled'}), flush=True)\n",
    )
    if use_cache:
        monkeypatch.delenv("PIAGENT_BINARY", raising=False)
        monkeypatch.setenv("PIAGENT_INSTALL_DIR", str(install_dir))
    else:
        monkeypatch.setenv("PIAGENT_BINARY", str(binary))

    workdir = tmp_path / "workspace"
    workdir.mkdir()
    config = _config(workdir, Path(resolve_or_install_piagent_binary()))
    async with PiAgentRpcClient(config) as client:
        assert [event async for event in client.prompt("ping")] == [
            {"type": "agent_settled"}
        ]


@pytest.mark.asyncio
async def test_line_reader_handles_large_and_multiline_utf8_frames():
    stream = asyncio.StreamReader(limit=64 * 1024)
    reader = _LineReader(stream, chunk_bytes=32)
    large = "汉" * 30_000
    first = {"type": "message_update", "delta": large}
    second = {"type": "agent_settled", "note": "ok"}
    payload = (
        json.dumps(first, ensure_ascii=False)
        + "\n"
        + json.dumps(second, ensure_ascii=False)
        + "\n"
    ).encode("utf-8")
    for offset in range(0, len(payload), 4093):
        stream.feed_data(payload[offset : offset + 4093])
    stream.feed_eof()

    line1 = await reader.readline(timeout=1)
    line2 = await reader.readline(timeout=1)
    eof = await reader.readline(timeout=1)

    assert json.loads(line1) == first
    assert json.loads(line2) == second
    assert eof == b""


@pytest.mark.asyncio
async def test_line_reader_rejects_line_over_safety_limit():
    stream = asyncio.StreamReader(limit=64 * 1024)
    stream.feed_data(b"x" * 512 + b"\n")
    stream.feed_eof()
    reader = _LineReader(stream, max_line_bytes=256, chunk_bytes=64)

    with pytest.raises(PiAgentRpcError, match="safety limit"):
        await reader.readline(timeout=1)


class _TrickleStream:
    async def read(self, _: int) -> bytes:
        await asyncio.sleep(0.02)
        return b"x"


@pytest.mark.asyncio
async def test_line_reader_timeout_uses_total_deadline():
    reader = _LineReader(_TrickleStream(), chunk_bytes=1)  # type: ignore[arg-type]

    with pytest.raises(TimeoutError):
        await reader.readline(timeout=0.05)


@pytest.mark.asyncio
async def test_piagent_rpc_client_reads_large_jsonl_event(tmp_path):
    large = "汉" * 30_000
    binary = _write_fake_pi(
        tmp_path / "pi",
        """
import json
import sys

for raw in sys.stdin:
    command = json.loads(raw)
    if command.get("type") == "prompt":
        print(json.dumps({
            "id": command.get("id"),
            "type": "response",
            "command": "prompt",
            "success": True,
        }), flush=True)
        payload = json.dumps({
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "text_delta",
                "delta": chr(0x6C49) * 30_000,
            },
        }, ensure_ascii=False).encode("utf-8") + b"\\n"
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()
        print(json.dumps({"type": "agent_settled"}), flush=True)
        break
""",
    )
    config = _config(tmp_path, binary)

    async with PiAgentRpcClient(config) as client:
        events = [event async for event in client.prompt("ping")]

    assert [event["type"] for event in events] == [
        "message_update",
        "agent_settled",
    ]
    assert events[0]["assistantMessageEvent"]["delta"] == large


@pytest.mark.asyncio
async def test_piagent_rpc_client_survives_oversized_stderr_line(tmp_path):
    binary = _write_fake_pi(
        tmp_path / "pi",
        """
import json
import sys
import time

for raw in sys.stdin:
    command = json.loads(raw)
    if command.get("type") == "prompt":
        sys.stderr.write("e" * 100_000 + "\\n")
        sys.stderr.flush()
        time.sleep(0.1)
        print(json.dumps({
            "id": command.get("id"),
            "type": "response",
            "command": "prompt",
            "success": True,
        }), flush=True)
        print(json.dumps({"type": "agent_settled"}), flush=True)
        break
""",
    )
    config = _config(tmp_path, binary)

    async with PiAgentRpcClient(config) as client:
        events = [event async for event in client.prompt("ping")]

    assert [event["type"] for event in events] == ["agent_settled"]
