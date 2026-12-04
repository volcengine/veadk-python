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


"""Skill A2A transport using public client APIs and structured ADK parts."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress

import httpx
from a2a.client import ClientConfig, ClientFactory
from a2a.client.card_resolver import parse_agent_card
from a2a.client.errors import A2AClientError
from a2a.types import (
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskState,
)
from google.adk.a2a.converters.part_converter import convert_a2a_part_to_genai_part
from google.genai import types

from veadk.agents._remote_sandbox.timeout import timeout
from veadk.agents._remote_sandbox.code import check_lease, event_for, observation
from veadk.agents.agentkit_remote_sandbox_agent import SandboxAgentError

_ACTIVE = {TaskState.TASK_STATE_SUBMITTED, TaskState.TASK_STATE_WORKING}


def endpoint_path(endpoint, path):
    url = httpx.URL(endpoint)
    if url.scheme not in {"http", "https"} or url.userinfo or url.fragment:
        raise SandboxAgentError("Invalid Skill endpoint")
    return url.copy_with(path=url.path.rstrip("/") + "/" + path.lstrip("/"))


def _is_text(part: Part) -> bool:
    return part.WhichOneof("content") == "text"


def _text_of(parts) -> str:
    return "".join(part.text for part in parts or [] if _is_text(part))


async def skill_events(
    *, agent, ctx, endpoint, headers, binding, turn_key, task, context, lease
):
    async with httpx.AsyncClient(
        headers=headers, timeout=httpx.Timeout(30, connect=10), trust_env=False
    ) as http:
        async with timeout(agent.ready_timeout):
            while True:
                try:
                    response = await http.get(
                        endpoint_path(endpoint, "/.well-known/agent-card.json")
                    )
                    if response.status_code == 200:
                        card = parse_agent_card(response.json())
                        break
                    if response.status_code not in {502, 503, 504}:
                        raise SandboxAgentError(
                            f"Skill Agent Card returned HTTP {response.status_code}"
                        )
                except (httpx.TransportError, ValueError):
                    pass
                await asyncio.sleep(1)
        check_lease(agent, lease)
        # Keep the platform authority/query, using only the Card's RPC path.
        base = httpx.URL(endpoint)
        for interface in card.supported_interfaces:
            if not interface.url:
                continue
            target = httpx.URL(interface.url)
            interface.url = str(base.copy_with(path=target.path or "/", fragment=None))
        client = ClientFactory(
            ClientConfig(
                httpx_client=http,
                streaming=bool(card.capabilities.streaming),
                polling=True,
                supported_protocol_bindings=["JSONRPC"],
                use_client_preference=True,
            )
        ).create(card)
        invocations = context.setdefault("invocations", {})
        if turn_key in invocations:
            raise SandboxAgentError(
                "This A2A invocation was already submitted; do not execute it again"
            )
        if len(invocations) >= 64:
            raise SandboxAgentError(
                "Skill invocation capacity reached for this physical session"
            )
        invocations[turn_key] = {"status": "submitting"}
        message = Message(
            message_id=turn_key,
            role=Role.ROLE_USER,
            parts=[Part(text=task)],
            context_id=context.get("context_id"),
        )
        request = SendMessageRequest(
            message=message,
            metadata={
                "user_id": ctx.user_id,
                "session_id": ctx.session.id,
            },
        )
        remote_task: Task | None = None
        completed = False
        emitted = set()
        final_text = ""
        snapshots = {}

        def convert(parts, *, source):
            nonlocal final_text
            result = []
            for wire in parts or []:
                part = convert_a2a_part_to_genai_part(wire)
                for part in part if isinstance(part, list) else [part]:
                    if part is None:
                        continue
                    if part.function_call or part.function_response:
                        safe = observation(
                            part.model_dump(exclude_none=True), headers.values()
                        )
                        part = types.Part.model_validate(safe)
                        # Replayed Task snapshots repeat call/result parts.
                        identity = json.dumps(safe, sort_keys=True)
                        if identity in emitted:
                            continue
                        emitted.add(identity)
                        result.append(
                            event_for(
                                agent,
                                ctx,
                                [part],
                                metadata={
                                    "remote_sandbox": {
                                        "type": "Skill",
                                        "source": source,
                                    }
                                },
                            )
                        )
                    elif part.text:
                        result.append(
                            event_for(
                                agent,
                                ctx,
                                [part],
                                partial=True,
                                metadata={
                                    "remote_sandbox": {
                                        "type": "Skill",
                                        "source": source,
                                    }
                                },
                            )
                        )
            return result

        def consume_message(message: Message):
            nonlocal final_text, completed
            # A direct Message response is a terminal result, exactly like a
            # completed Task.  Keep that pre-1.4 behavior so message-only
            # Skill servers do not fail the "no terminal task" check below.
            completed = True
            if message.context_id:
                context["context_id"] = message.context_id
            final_text = "\n".join(
                part.text for part in message.parts if _is_text(part)
            )
            return convert(message.parts, source=message.message_id)

        def consume_task(task: Task):
            nonlocal remote_task, final_text
            remote_task = task
            invocations[turn_key] = {
                "status": TaskState.Name(task.status.state),
                "task_id": task.id,
            }
            if task.context_id:
                context["context_id"] = task.context_id
            events = []
            messages = list(task.history or [])
            if task.status.message:
                messages.append(task.status.message)
            for msg in messages:
                if msg.role == Role.ROLE_USER or msg.message_id in emitted:
                    continue
                emitted.add(msg.message_id)
                events.extend(convert(msg.parts, source=msg.message_id))
                if task.status.state not in _ACTIVE:
                    text = _text_of(msg.parts)
                    if text:
                        final_text = text
            # Final/polled snapshots provide authoritative artifacts.
            for artifact in task.artifacts or []:
                snapshots[artifact.artifact_id] = _text_of(artifact.parts)
                tool_parts = [part for part in artifact.parts if not _is_text(part)]
                events.extend(convert(tool_parts, source=artifact.artifact_id))
            return events

        def consume_status_update(update):
            nonlocal remote_task, final_text
            if remote_task is None:
                remote_task = Task(
                    id=update.task_id,
                    context_id=update.context_id,
                    status=update.status,
                )
            else:
                if update.task_id:
                    remote_task.id = update.task_id
                if update.context_id:
                    remote_task.context_id = update.context_id
                remote_task.status.CopyFrom(update.status)
            invocations[turn_key] = {
                "status": TaskState.Name(remote_task.status.state),
                "task_id": remote_task.id,
            }
            if remote_task.context_id:
                context["context_id"] = remote_task.context_id
            events = []
            message = update.status.message
            if message and message.message_id not in emitted:
                emitted.add(message.message_id)
                events.extend(convert(message.parts, source=message.message_id))
                if remote_task.status.state not in _ACTIVE:
                    text = _text_of(message.parts)
                    if text:
                        final_text = text
            return events

        def consume_artifact_update(update):
            artifact = update.artifact
            text = _text_of(artifact.parts)
            snapshots[artifact.artifact_id] = (
                (snapshots.get(artifact.artifact_id, "") + text)
                if update.append
                else text
            )
            return convert(artifact.parts, source=artifact.artifact_id)

        def consume(chunk):
            if chunk.HasField("message"):
                return consume_message(chunk.message)
            if chunk.HasField("task"):
                return consume_task(chunk.task)
            if chunk.HasField("status_update"):
                return consume_status_update(chunk.status_update)
            if chunk.HasField("artifact_update"):
                return consume_artifact_update(chunk.artifact_update)
            return []

        try:
            async with timeout(agent.request_timeout):
                try:
                    async for chunk in client.send_message(request):
                        for event in consume(chunk):
                            yield event
                except (httpx.TransportError, A2AClientError):
                    # An accepted Task can be queried; never send the message twice.
                    if remote_task is None:
                        raise SandboxAgentError(
                            "A2A submission result is unconfirmed; do not resubmit"
                        ) from None
                while remote_task and remote_task.status.state in _ACTIVE:
                    await asyncio.sleep(1)
                    queried = await client.get_task(
                        GetTaskRequest(id=remote_task.id, history_length=20)
                    )
                    for event in consume_task(queried):
                        yield event
                if remote_task:
                    completed = remote_task.status.state not in _ACTIVE
                    if remote_task.status.state != TaskState.TASK_STATE_COMPLETED:
                        raise SandboxAgentError(
                            "Skill task ended with state "
                            f"{TaskState.Name(remote_task.status.state)}"
                        )
                if not completed:
                    raise SandboxAgentError(
                        "Skill stream ended without a terminal task"
                    )
                text = (
                    "\n".join(text for text in snapshots.values() if text)
                    or final_text
                    or "Sandbox task completed."
                )
                yield event_for(
                    agent,
                    ctx,
                    [types.Part(text=text)],
                    metadata={
                        "remote_sandbox": {
                            "type": "Skill",
                            "task_id": remote_task.id if remote_task else None,
                        }
                    },
                )
        finally:
            if remote_task and not completed:
                with suppress(Exception):
                    await asyncio.wait_for(
                        client.cancel_task(CancelTaskRequest(id=remote_task.id)),
                        timeout=10,
                    )
            await client.close()
