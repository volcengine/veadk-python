# Copyright (c) 2026 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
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

"""Exercise real ADK metric emitters with a local model and a fresh provider."""

import asyncio
import os
import subprocess
import sys
from contextlib import aclosing
from pathlib import Path

import pytest
from google.adk.agents import LlmAgent
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.adk.workflow import START, Edge, Workflow
from google.genai import types
from opentelemetry import context as context_api
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from packaging.version import Version

from veadk import Agent
from veadk.config import settings
from veadk.tracing.telemetry.metric_session import current_metric_session
from veadk.tracing.telemetry.opentelemetry_tracer import OpentelemetryTracer
from veadk.utils.adk_compat import get_adk_version

_AGENT_DURATION = "gen_ai.invoke_agent.duration"
_WORKFLOW_DURATION = "gen_ai.invoke_workflow.duration"


class _LocalModel(BaseLlm):
    async def generate_content_async(self, llm_request, stream=False):
        message = next(
            part.text
            for content in llm_request.contents
            if content.role == "user"
            for part in content.parts
            if part.text
        )
        await asyncio.sleep(0)
        if stream:
            yield LlmResponse(
                partial=True,
                content=types.ModelContent(parts=[types.Part(text="busy")]),
            )
        if message == "error":
            raise RuntimeError("local model failed")
        if message == "cancel":
            # Mark the point at which ADK is awaiting the model in its producer.
            self.cancel_ready.set()
            await asyncio.Event().wait()
        has_tool_result = any(
            part.function_response
            for content in llm_request.contents
            for part in content.parts
        )
        part = (
            types.Part(text="done")
            if has_tool_result
            else types.Part(function_call=types.FunctionCall(name="echo", args={}))
        )
        yield LlmResponse(
            content=types.ModelContent(parts=[part]),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=3, candidates_token_count=2, total_token_count=5
            ),
        )

    cancel_ready: asyncio.Event


async def echo() -> str:
    """Return a local tool result."""
    await asyncio.sleep(0)
    return "ok"


async def _events(runner, session_id, message="run"):
    await runner.session_service.create_session(
        app_name=runner.app_name, user_id="test", session_id=session_id
    )
    return runner.run_async(
        user_id="test",
        session_id=session_id,
        new_message=types.UserContent(parts=[types.Part(text=message)]),
        run_config=RunConfig(streaming_mode=StreamingMode.SSE),
    )


async def _run(runner, session_id, message="run"):
    finished = False
    async with aclosing(await _events(runner, session_id, message)) as events:
        async for event in events:
            # Older ADK yields while the invocation context is still attached.
            if get_adk_version() >= Version("2.11.0"):
                assert current_metric_session() is None
            if event.content:
                finished |= any(part.text == "done" for part in event.content.parts)
    assert current_metric_session() is None
    assert finished


def _native_metrics(reader):
    return {
        metric.name: metric
        for resource in reader.get_metrics_data().resource_metrics
        for scope in resource.scope_metrics
        if scope.scope.name == "gcp.vertex.agent"
        for metric in scope.metrics
    }


async def _exercise(*, workflow):
    model = _LocalModel(model="local", cancel_ready=asyncio.Event())
    root = Agent(
        name="veadk_agent",
        model=model,
        model_api_key="test-only",
        tools=[echo],
        tracers=[OpentelemetryTracer(exporters=[])],
    )
    runner = (
        InMemoryRunner(
            node=Workflow(name="flow", edges=[Edge(from_node=START, to_node=root)])
        )
        if workflow
        else InMemoryRunner(agent=root)
    )
    plain = InMemoryRunner(
        agent=LlmAgent(name="plain_agent", model=model, tools=[echo])
    )
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    metrics.set_meter_provider(provider)
    before = context_api.get_current()
    try:
        await asyncio.gather(_run(runner, "one"), _run(runner, "two"))
        native = _native_metrics(reader)
        assert {
            _AGENT_DURATION,
            _WORKFLOW_DURATION,
            "gen_ai.execute_tool.duration",
        } <= (native.keys())
        for metric in native.values():
            assert {
                point.attributes.get("session_id") for point in metric.data.data_points
            } == {"one", "two"}, (metric.name, metric.data.data_points)
        agent_points = native[_AGENT_DURATION].data.data_points
        assert all(
            point.attributes["gen_ai.agent.name"] == root.name for point in agent_points
        )
        # Each run executes the tool once; attribution must not duplicate samples.
        assert all(
            point.count == 1
            for point in native["gen_ai.execute_tool.duration"].data.data_points
        )
        if get_adk_version() >= Version("2.14.0"):
            inference_counter = native["gen_ai.client.inference.usage.input_tokens"]
            assert all(point.value == 6 for point in inference_counter.data.data_points)

        if not workflow:
            async with aclosing(await _events(runner, "closed")) as events:
                assert (await anext(events)).partial
                if get_adk_version() >= Version("2.11.0"):
                    assert current_metric_session() is None
            assert current_metric_session() is None
            with pytest.raises(RuntimeError, match="local model failed"):
                await _run(runner, "failed", "error")
            task = asyncio.create_task(_run(runner, "cancelled", "cancel"))
            try:
                await asyncio.wait_for(model.cancel_ready.wait(), timeout=5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            native = _native_metrics(reader)
            for name in (_AGENT_DURATION, _WORKFLOW_DURATION):
                assert {
                    p.attributes.get("session_id")
                    for p in native[name].data.data_points
                } == {"one", "two", "closed", "failed", "cancelled"}
            assert any(
                p.attributes.get("session_id") == "failed"
                and "error.type" in p.attributes
                for p in native[_WORKFLOW_DURATION].data.data_points
            )

            await _run(plain, "plain")
            settings.opentelemetry_config.metrics_session_enabled = False
            await _run(runner, "disabled")
            points = _native_metrics(reader)[_AGENT_DURATION].data.data_points
            assert {
                point.attributes["gen_ai.agent.name"]
                for point in points
                if "session_id" not in point.attributes
            } == {"plain_agent", root.name}
            assert all(
                p.attributes.get("session_id") not in {"plain", "disabled"}
                for m in _native_metrics(reader).values()
                for p in m.data.data_points
            )
    finally:
        await runner.close()
        await plain.close()
        provider.shutdown()
    assert context_api.get_current() == before


@pytest.mark.parametrize("entrypoint", ["agent", "workflow"])
def test_adk_native_metrics_are_attributed_to_the_producing_session(
    tmp_path, entrypoint
):
    # ADK registers its instruments at import time. A fresh process also
    # exercises proxies that bind to the host provider after the patch.
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("OTEL_")
    }
    environment.update(
        PYTHONPATH=os.pathsep.join(
            filter(
                None,
                [
                    environment.get("PYTHONPATH"),
                    str(Path(__file__).resolve().parents[1]),
                ],
            )
        ),
        OBSERVABILITY_OPENTELEMETRY_METRICS_SESSION_ENABLED="true",
        ADK_TELEMETRY_SCHEMA_VERSION_OPT_IN="2",
        ENABLE_APMPLUS="false",
        ENABLE_COZELOOP="false",
        ENABLE_TLS="false",
    )
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), entrypoint],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == "__main__":
    asyncio.run(_exercise(workflow=sys.argv[1] == "workflow"))
