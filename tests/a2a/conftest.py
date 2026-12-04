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

"""Shared fixtures for the A2A server tests."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from a2a.types import (
    Artifact,
    Part,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)

import veadk.a2a.ve_a2a_server as server_module
from veadk.a2a.ve_a2a_server import VeA2AServer


class StubExecutor:
    """Deterministic agent executor used by the A2A server tests."""

    text = "pong"
    delay = 0.0
    artifact = False

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def execute(self, context, event_queue) -> None:
        task = Task(
            id=context.task_id,
            context_id=context.context_id,
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
        await event_queue.enqueue_event(task)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.artifact:
            await event_queue.enqueue_event(
                TaskArtifactUpdateEvent(
                    task_id=context.task_id,
                    context_id=context.context_id,
                    artifact=Artifact(
                        artifact_id="a-1",
                        name="answer",
                        parts=[Part(text=self.text)],
                    ),
                    last_chunk=True,
                )
            )
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=context.task_id,
                context_id=context.context_id,
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            )
        )

    async def cancel(self, context, event_queue) -> None:
        return None


@pytest.fixture
def stub_executor(monkeypatch):
    """Patch the server to use ``StubExecutor`` instead of ADK."""
    monkeypatch.setattr(server_module, "A2aAgentExecutor", StubExecutor)
    monkeypatch.setattr(server_module, "Runner", lambda **kwargs: None)
    return StubExecutor


@pytest.fixture
def agent():
    return SimpleNamespace(name="agent", description="A test agent")


@pytest.fixture
def make_server(stub_executor, agent):
    """Build a ``VeA2AServer`` with the stub executor."""

    def _make(config=None):
        return VeA2AServer(
            agent=agent,
            url="http://testserver",
            app_name="app",
            short_term_memory=object(),
            config=config,
        )

    return _make


def send_message_body(text="hi", method="SendMessage", message_id="m-1"):
    """Build a 1.0 JSON-RPC ``SendMessage`` body."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": {
            "message": {
                "messageId": message_id,
                "role": "ROLE_USER",
                "parts": [{"text": text}],
            },
            "configuration": {},
        },
    }


V1 = {"A2A-Version": "1.0"}
