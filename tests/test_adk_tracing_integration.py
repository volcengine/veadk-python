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

"""Exercise real ADK scope lifetimes without model or exporter network calls."""

import asyncio
import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.models.base_llm import BaseLlm
from google.adk.models.lite_llm import LiteLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.genai import types
from opentelemetry import context as context_api
from opentelemetry import trace as trace_api
from opentelemetry.context import set_value
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.util._once import Once
from packaging.version import Version

from veadk import Agent
from veadk.config import settings
from veadk.tracing.telemetry import telemetry
from veadk.tracing.telemetry.telemetry import set_common_attributes_on_tool_span
from veadk.tracing.telemetry.opentelemetry_tracer import OpentelemetryTracer
from veadk.utils.patches import patch_tracer


class _ToolModel(BaseLlm):
    async def generate_content_async(self, llm_request, stream=False):
        await asyncio.sleep(0)
        if stream:
            yield LlmResponse(
                content=types.ModelContent(parts=[types.Part(text="working")]),
                partial=True,
            )
        responses = [
            part.function_response.response
            for content in llm_request.contents
            for part in content.parts or []
            if part.function_response is not None
        ]
        if responses:
            assert responses == [{"result": "ok"}]
            part = types.Part(text="done")
        else:
            part = types.Part(
                function_call=types.FunctionCall(id="echo-1", name="echo", args={})
            )
        yield LlmResponse(
            content=types.ModelContent(parts=[part]),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=3, candidates_token_count=2, total_token_count=5
            ),
        )


@pytest.fixture(params=["", "otel_semconv_1_36"], ids=["default", "legacy"])
def tracing(monkeypatch, request):
    monkeypatch.setenv("ADK_TELEMETRY_SCHEMA_VERSION_OPT_IN", request.param)
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    monkeypatch.setenv("ENABLE_APMPLUS", "false")
    monkeypatch.setenv("ENABLE_COZELOOP", "false")
    monkeypatch.setenv("ENABLE_TLS", "false")
    monkeypatch.setattr(settings.opentelemetry_config, "inmemory_enabled", True)
    monkeypatch.setattr(trace_api, "_TRACER_PROVIDER", None)
    monkeypatch.setattr(trace_api, "_TRACER_PROVIDER_SET_ONCE", Once())
    provider = TracerProvider()
    exported = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exported))
    trace_api.set_tracer_provider(provider)
    tracer = OpentelemetryTracer()
    # ADK's module-level tracers must follow this test's replacement provider.
    patch_tracer()
    yield tracer, exported
    provider.shutdown()


def _runner(model, tracer, tools=()):
    agent = Agent(
        name="tracing_agent",
        model=model,
        model_api_key="test-key",
        tools=list(tools),
        tracers=[tracer],
    )
    return InMemoryRunner(agent=agent, app_name="tracing-test")


def test_tool_span_common_attributes_ignore_non_recording_parent_span():
    context = trace_api.SpanContext(trace_id=1, span_id=1, is_remote=False)
    parent = trace_api.NonRecordingSpan(context)
    current = trace_api.NonRecordingSpan(context)
    token = context_api.attach(
        set_value("invocation_span_instance", parent, context=context_api.get_current())
    )
    try:
        set_common_attributes_on_tool_span(current)
    finally:
        context_api.detach(token)


@pytest.mark.parametrize("recording", ["neither", "invoke_agent", "call_llm"])
def test_stream_keeps_non_recording_spans_stateless(monkeypatch, recording):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    monkeypatch.setattr(
        telemetry.adk_compat, "get_adk_version", lambda: Version("2.7.1")
    )
    metrics = Mock()
    monkeypatch.setattr(
        telemetry.portal_metrics.portal_metric_recorder, "record_call_llm", metrics
    )
    # A disabled SDK can reuse INVALID_SPAN across unrelated requests.
    shared = trace_api.NonRecordingSpan(trace_api.INVALID_SPAN_CONTEXT)
    # Use a separate provider so processors cannot attach an implicit parent.
    tracer = TracerProvider(shutdown_on_exit=False).get_tracer(__name__)

    def span(name):
        return tracer.start_span(name) if recording == name else nullcontext(shared)

    context = SimpleNamespace(
        agent=SimpleNamespace(
            name="agent", canonical_model=LiteLlm(model="openai/test")
        ),
        app_name="app",
        user_id="user",
        invocation_id="invocation",
        user_content=types.UserContent(parts=["run"]),
        run_config=RunConfig(streaming_mode=StreamingMode.SSE),
    )
    for i in range(3):
        context.session = SimpleNamespace(id=str(i), app_name="app", events=[])
        request = LlmRequest(contents=[context.user_content])
        parts = [types.Part(thought=True, text=t) for t in ("look", " up")]
        with span("invoke_agent") as agent, span("call_llm") as call:
            token = context_api.attach(
                set_value(
                    "agent_run_span_instance",
                    agent,
                    context=set_value("invocation_span_instance", shared),
                )
            )
            try:
                for part in parts:
                    delta = LlmResponse(
                        partial=True, content=types.ModelContent(parts=[part])
                    )
                    telemetry.trace_call_llm(context, str(i), request, delta, call)
                final = LlmResponse(
                    partial=False, content=types.ModelContent(parts=[*parts, "answer"])
                )
                telemetry.trace_call_llm(context, str(i), request, final, call)
            finally:
                context_api.detach(token)
            if recording == "invoke_agent":
                output = json.loads(agent.attributes["gen_ai.output"])
                assert output["messages"][0]["parts"][-1]["content"] == "answer"
            if recording == "call_llm":
                assert call.attributes["gen_ai.completion.0.content"] == "look up"
    assert metrics.call_count == 9
    assert not [key for key in vars(shared) if key.startswith("_veadk_")]


async def _run(runner, session_id, stream=False):
    await runner.session_service.create_session(
        app_name=runner.app_name, user_id="test-user", session_id=session_id
    )
    return [
        event
        async for event in runner.run_async(
            user_id="test-user",
            session_id=session_id,
            new_message=types.UserContent(parts=[types.Part(text="run")]),
            run_config=RunConfig(
                streaming_mode=StreamingMode.SSE if stream else StreamingMode.NONE
            ),
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["gen_ai.tool.name", "gen_ai.tool.output", "metrics"])
@pytest.mark.parametrize("tool_fails", [False, True])
async def test_tool_telemetry_preserves_tool_outcome(
    tracing, monkeypatch, stage, tool_fails
):
    tracer, exported = tracing
    failures = []
    tool_latencies = []
    tool_error = RuntimeError("tool failed")

    async def echo() -> str:
        if tool_fails:
            raise tool_error
        return "ok"

    def fail(*args, **kwargs):
        failures.append(stage)
        raise ValueError("telemetry failed")

    def record_latency(value, attributes):
        if attributes["gen_ai_operation_type"] == "tool":
            tool_latencies.append(attributes["gen_ai_operation_name"])
            if stage == "metrics":
                fail()

    monkeypatch.setattr(
        telemetry.portal_metrics.portal_metric_recorder,
        "apmplus_span_latency",
        SimpleNamespace(record=record_latency),
    )
    if stage != "metrics":
        monkeypatch.setitem(telemetry.ATTRIBUTES["tool"], stage, fail)

    runner = _runner(_ToolModel(model="local"), tracer, [echo])
    try:
        if tool_fails:
            with pytest.raises(RuntimeError) as exc:
                await _run(runner, "failure")
            assert exc.value is tool_error
        else:
            events = await _run(runner, "success")
            assert any(
                part.text == "done"
                for e in events
                if e.content
                for part in e.content.parts
            )
        assert failures == [stage]
        assert tool_latencies == ["echo"]
        (tool_span,) = [
            span
            for span in exported.get_finished_spans()
            if span.name == "execute_tool echo"
        ]
        assert tool_span.attributes["gen_ai.span.kind"] == "tool"
        if stage == "metrics":
            assert tool_span.attributes["gen_ai.tool.name"] == "echo"
            assert "gen_ai.tool.input" in tool_span.attributes
            assert "gen_ai.tool.output" in tool_span.attributes
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_tool_telemetry_preserves_cancellation(tracing, monkeypatch):
    tracer, _ = tracing
    entered = asyncio.Event()

    async def echo() -> str:
        entered.set()
        await asyncio.Event().wait()
        return "unreachable"

    fail = Mock(side_effect=ValueError("metrics failed"))
    monkeypatch.setattr(
        telemetry.portal_metrics.portal_metric_recorder, "record_tool_call", fail
    )
    runner = _runner(_ToolModel(model="local"), tracer, [echo])
    task = asyncio.create_task(_run(runner, "cancel-tool"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        fail.assert_called_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runner.close()


class _TextModel(BaseLlm):
    interrupt: type[Exception] | None = None

    async def generate_content_async(self, llm_request, stream=False):
        if stream:
            yield LlmResponse(
                content=types.ModelContent(parts=[types.Part(text="working")]),
                partial=True,
            )
            if self.interrupt:
                raise self.interrupt("model interrupted")
        yield LlmResponse(content=types.ModelContent(parts=[types.Part(text="done")]))


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stage", ["setup", "attribute", "metrics"])
async def test_llm_telemetry_preserves_responses(tracing, monkeypatch, stream, stage):
    tracer, exported = tracing
    fail = Mock(side_effect=ValueError("telemetry failed"))
    if stage == "setup":
        monkeypatch.setattr(telemetry, "get_attributes", fail)
    elif stage == "attribute":
        monkeypatch.setitem(telemetry.ATTRIBUTES["llm"], "gen_ai.operation.name", fail)
    metrics = fail if stage == "metrics" else Mock()
    monkeypatch.setattr(
        telemetry.portal_metrics.portal_metric_recorder, "record_call_llm", metrics
    )

    runner = _runner(_TextModel(model="local"), tracer)
    try:
        events = await _run(runner, "model-result", stream)
    finally:
        await runner.close()

    texts = [p.text for e in events if e.content for p in e.content.parts if p.text]
    assert texts == (["working", "done"] if stream else ["done"])
    assert fail.called
    assert metrics.called
    (span,) = [s for s in exported.get_finished_spans() if s.name == "call_llm"]
    assert span.status.is_ok
    if stage != "setup":
        assert span.attributes["gen_ai.span.kind"] == "llm"
        assert span.attributes["gen_ai.completion.0.content"] == "done"
        (choice,) = [e for e in span.events if e.name == "gen_ai.choice"]
        assert choice.attributes["message.content"] == "done"


def _assert_interrupted_stream(exported):
    spans = exported.get_finished_spans()
    (call,) = [s for s in spans if s.name == "call_llm"]
    assert call.attributes["gen_ai.prompt.0.content"] == "run"
    assert not any(k.startswith("gen_ai.completion.") for k in call.attributes)
    for kind in ("workflow", "agent"):
        (parent,) = [s for s in spans if s.attributes.get("gen_ai.span.kind") == kind]
        user_input = json.loads(parent.attributes["gen_ai.input"])
        assert user_input["parts"][0]["text"] == "run"
        assert "gen_ai.output" not in parent.attributes
    assert not any(e.name == "gen_ai.choice" for s in spans for e in s.events)
    return call


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError, TimeoutError])
async def test_llm_telemetry_preserves_interrupted_stream_error(
    tracing, monkeypatch, error
):
    tracer, exported = tracing
    fail = Mock(side_effect=ValueError("metrics failed"))
    monkeypatch.setattr(
        telemetry.portal_metrics.portal_metric_recorder, "record_call_llm", fail
    )
    runner = _runner(_TextModel(model="local", interrupt=error), tracer)
    try:
        with pytest.raises(error, match="model interrupted"):
            await _run(runner, "model-interrupted", stream=True)
        assert fail.called
    finally:
        await runner.close()
    call = _assert_interrupted_stream(exported)
    assert not call.status.is_ok


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_concurrent_runs_keep_complete_session_traces(tracing, tmp_path, stream):
    tracer, exported = tracing

    async def echo() -> str:
        await asyncio.sleep(0)
        return "ok"

    runner = _runner(_ToolModel(model="local"), tracer, [echo])
    before = context_api.get_current()
    try:
        runs = await asyncio.gather(
            _run(runner, "one", stream), _run(runner, "two", stream)
        )
    finally:
        await runner.close()
    assert context_api.get_current() == before
    assert all(
        any(
            part.text == "done" for e in events if e.content for part in e.content.parts
        )
        for events in runs
    )
    assert not any(
        s.name.startswith("generate_content") for s in exported.get_finished_spans()
    )
    trace_ids = []
    for session_id in ("one", "two"):
        spans = tracer._inmemory_exporter._exporter.get_finished_spans(session_id)
        model_spans = [s for s in spans if s.name == "call_llm"]
        assert len(model_spans) == 2
        choices = [
            e.attributes
            for s in model_spans
            for e in s.events
            if e.name == "gen_ai.choice"
        ]
        assert len(choices) == 2
        assert any(
            c.get("message.tool_calls.0.function.name") == "echo" for c in choices
        )
        assert any(c.get("message.content") == "done" for c in choices)
        roots = [s for s in spans if s.attributes.get("gen_ai.span.kind") == "workflow"]
        assert len(roots) == 1
        assert roots[0].attributes["gen_ai.usage.total_tokens"] == 10
        assert all(s.attributes.get("gen_ai.session.id") == session_id for s in spans)
        assert (
            len([s for s in spans if s.attributes.get("gen_ai.span.kind") == "agent"])
            == 1
        )
        assert (
            len([s for s in spans if s.attributes.get("gen_ai.span.kind") == "tool"])
            == 1
        )
        trace_ids.append({s.context.trace_id for s in spans})
        path = tracer.dump(
            user_id="test-user", session_id=session_id, path=str(tmp_path)
        )
        assert json.loads(Path(path).read_text())
    assert trace_ids[0].isdisjoint(trace_ids[1])


class _WaitingModel(BaseLlm):
    entered: asyncio.Event

    async def generate_content_async(self, llm_request, stream=False):
        if stream:
            yield LlmResponse(
                content=types.ModelContent(parts=[types.Part(text="working")]),
                partial=True,
            )
        self.entered.set()
        await asyncio.wait_for(asyncio.Event().wait(), timeout=10)


@pytest.mark.asyncio
async def test_closed_stream_ends_spans_and_restores_context(tracing, caplog):
    tracer, exported = tracing
    # The runner may fetch ahead. Keep the model from finishing before aclose().
    runner = _runner(_WaitingModel(model="local", entered=asyncio.Event()), tracer)
    await runner.session_service.create_session(
        app_name=runner.app_name, user_id="test-user", session_id="closed"
    )
    before = context_api.get_current()
    events = runner.run_async(
        user_id="test-user",
        session_id="closed",
        new_message=types.UserContent(parts=[types.Part(text="run")]),
        run_config=RunConfig(streaming_mode=StreamingMode.SSE),
    )
    try:
        assert (await anext(events)).partial
    finally:
        await events.aclose()
        await runner.close()
    assert context_api.get_current() == before
    _assert_interrupted_stream(exported)
    assert "Failed to detach context" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_cancelled_run_ends_spans_and_restores_context(tracing, caplog, stream):
    tracer, exported = tracing
    entered = asyncio.Event()
    runner = _runner(_WaitingModel(model="local", entered=entered), tracer)
    before = context_api.get_current()
    task = asyncio.create_task(_run(runner, "cancelled", stream=stream))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runner.close()
    assert context_api.get_current() == before
    if stream:
        _assert_interrupted_stream(exported)
    names = [s.name for s in exported.get_finished_spans()]
    assert "call_llm" in names
    assert any(name.startswith("invoke_agent") for name in names)
    assert "Failed to detach context" not in caplog.text


class _FailingModel(BaseLlm):
    async def generate_content_async(self, llm_request, stream=False):
        raise RuntimeError("model failed")
        yield LlmResponse()


@pytest.mark.asyncio
async def test_model_failure_propagates_and_closes_trace(tracing, caplog):
    tracer, exported = tracing
    runner = _runner(_FailingModel(model="local"), tracer)
    before = context_api.get_current()
    try:
        with pytest.raises(RuntimeError, match="model failed"):
            await _run(runner, "failed")
    finally:
        await runner.close()
    assert context_api.get_current() == before
    calls = [s for s in exported.get_finished_spans() if s.name == "call_llm"]
    assert len(calls) == 1
    assert calls[0].status.is_ok is False
    assert "Failed to detach context" not in caplog.text
