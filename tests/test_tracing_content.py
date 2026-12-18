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

import json
from dataclasses import dataclass
from enum import Enum

import pytest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from opentelemetry import context as context_api
from opentelemetry.sdk import trace as trace_sdk

from veadk.config import settings
from veadk.tracing.telemetry import telemetry
from veadk.tracing.telemetry.content_tracing import should_trace_content
from veadk.tracing.telemetry.portal_metrics import PortalMetricRecorder


@dataclass
class _FakePart:
    text: str | None = None
    thought: bool | None = None
    function_call: object | None = None
    function_response: object | None = None
    inline_data: object | None = None


class _FakeContent:
    def __init__(self, role: str, parts: list[_FakePart]):
        self.role = role
        self.parts = parts

    def model_dump(self, exclude_none: bool = True):
        return {
            "role": self.role,
            "parts": [{"text": part.text} for part in self.parts if part.text],
        }


class _FakeConfig:
    max_output_tokens = 128
    temperature = 0.5
    top_p = 0.9
    system_instruction = "system secret"


class _FakeUsageMetadata:
    prompt_token_count = 11
    candidates_token_count = 7
    total_token_count = 18
    cached_content_token_count = 0


class _FakeLlmRequest:
    model = "test-model"
    config = _FakeConfig()
    contents = [_FakeContent("user", [_FakePart(text="user secret")])]
    tools_dict = {}

    def model_dump(self, exclude_none: bool = True):
        return {"model": self.model}


class _FakeLlmResponse:
    content = _FakeContent("model", [_FakePart(text="assistant secret")])
    usage_metadata = _FakeUsageMetadata()
    error_code = None

    def model_dump(self, exclude_none: bool = True):
        return {"content": self.content.model_dump(exclude_none=exclude_none)}


class _FakeSession:
    app_name = "app"
    id = "session"


class _FakeAgent:
    name = "agent"
    model_provider = "provider"
    model_name = "model"
    model_api_base = "http://model.test"


class _FakeInvocationContext:
    agent = _FakeAgent()
    app_name = "app"
    user_id = "user"
    session = _FakeSession()
    invocation_id = "invocation"
    run_config = None
    user_content = _FakeContent("user", [_FakePart(text="root user secret")])


class _FakeFunctionResponse:
    def model_dump(self):
        return {
            "id": "call-1",
            "name": "lookup",
            "response": {"result": "tool secret"},
        }


class _FakeFunctionResponseEvent:
    def get_function_responses(self):
        return [_FakeFunctionResponse()]


class _ExplodingFunctionResponseEvent:
    def get_function_responses(self):
        raise AssertionError("tool output content should not be read")


class _FakeTool:
    name = "lookup"
    description = "looks up private data"
    custom_metadata = {}


class _FakeMetricRecorder:
    def __init__(self):
        self.records = []

    def record(self, value, attributes=None):
        self.records.append((value, attributes))


def _start_test_span(name: str):
    provider = trace_sdk.TracerProvider()
    tracer = provider.get_tracer(__name__)
    return tracer.start_as_current_span(name)


def _event_names(span):
    return [event.name for event in span.events]


def _event_count(span, name: str) -> int:
    return _event_names(span).count(name)


def test_trace_call_llm_records_content_by_default(monkeypatch):
    monkeypatch.delenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", raising=False)

    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(),
            "event-id",
            _FakeLlmRequest(),
            _FakeLlmResponse(),
        )

        assert span.attributes["gen_ai.request.model"] == "test-model"
        assert span.attributes["gen_ai.prompt.0.content"] == "user secret"
        assert span.attributes["gen_ai.completion.0.content"] == "assistant secret"
        assert "gen_ai.completion.0.type" not in span.attributes
        assert "gen_ai.system.message" in _event_names(span)
        assert "gen_ai.user.message" in _event_names(span)
        assert "gen_ai.choice" in _event_names(span)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [(types.FinishReason.STOP, "stop"), (types.FinishReason.MAX_TOKENS, "max_tokens")],
)
def test_trace_call_llm_records_response_metadata(monkeypatch, reason, expected):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "false")
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(),
            "event-id",
            _FakeLlmRequest(),
            LlmResponse(model_version="routed-model", finish_reason=reason),
        )

        assert span.attributes["gen_ai.request.model"] == "test-model"
        assert span.attributes["gen_ai.response.model"] == "routed-model"
        assert span.attributes["gen_ai.response.finish_reasons"] == (expected,)
        assert span.attributes["gen_ai.response.finish_reason"] == expected
        assert span.attributes["gen_ai.response.stop_reason"] == expected


@pytest.mark.parametrize("reason", [None, types.FinishReason.FINISH_REASON_UNSPECIFIED])
def test_trace_call_llm_omits_unreported_reasons(reason):
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(),
            "event-id",
            _FakeLlmRequest(),
            LlmResponse(finish_reason=reason),
        )

        assert span.attributes["gen_ai.response.model"] == "test-model"
        assert "gen_ai.response.finish_reasons" not in span.attributes
        assert "gen_ai.response.finish_reason" not in span.attributes
        assert "gen_ai.response.stop_reason" not in span.attributes


def test_trace_call_llm_preserves_response_metadata_across_chunks():
    with _start_test_span("call_llm") as span:
        for response in (
            LlmResponse(partial=True),
            LlmResponse(partial=True, model_version="routed-model"),
            LlmResponse(finish_reason=types.FinishReason.STOP),
            LlmResponse(usage_metadata=types.GenerateContentResponseUsageMetadata()),
        ):
            telemetry.trace_call_llm(
                _FakeInvocationContext(), "event-id", _FakeLlmRequest(), response
            )

        assert span.attributes["gen_ai.response.model"] == "routed-model"
        assert span.attributes["gen_ai.response.finish_reasons"] == ("stop",)


def test_invocation_usage_counts_each_model_span_once():
    usage = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=3, candidates_token_count=2, total_token_count=5
    )
    with _start_test_span("invocation") as root:
        root.set_attribute("session.id", "session")
        token = context_api.attach(
            context_api.set_value("invocation_span_instance", root)
        )
        try:
            for _ in range(2):
                with _start_test_span("call_llm") as model:
                    for partial in (True, False, False):
                        telemetry.trace_call_llm(
                            _FakeInvocationContext(),
                            "event-id",
                            _FakeLlmRequest(),
                            LlmResponse(partial=partial, usage_metadata=usage),
                        )
                        assert model.attributes["gen_ai.session.id"] == "session"
            assert root.attributes["gen_ai.usage.input_tokens"] == 6
            assert root.attributes["gen_ai.usage.output_tokens"] == 4
            assert root.attributes["gen_ai.usage.total_tokens"] == 10
        finally:
            context_api.detach(token)


@pytest.mark.parametrize("config", [None, types.GenerateContentConfig()])
def test_missing_system_instruction_has_no_placeholder(config):
    request = _FakeLlmRequest()
    request.config = config
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(), "event", request, LlmResponse()
        )
        assert "gen_ai.system_instructions" not in span.attributes
        assert "gen_ai.system.message" not in _event_names(span)
        assert span.attributes["gen_ai.prompt.0.content"] == "user secret"


def test_system_event_and_inline_image_keep_existing_fields():
    request = _FakeLlmRequest()
    url = "https://example.org/chart.png"
    request.contents = [
        types.UserContent(
            parts=[
                types.Part(
                    inline_data=types.Blob(
                        data=b"abc", mime_type="image/png", display_name=url
                    )
                )
            ]
        )
    ]
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(), "event", request, _FakeLlmResponse()
        )
        events = {event.name: event.attributes for event in span.events}
        assert events["gen_ai.system.message"]["content"] == "system secret"
        assert "gen_ai.system_instructions" not in span.attributes
        assert events["gen_ai.user.message"]["parts.0.image_url.url"] == url
        assert span.attributes["gen_ai.prompt.0.type"] == "image_url"
        assert span.attributes["gen_ai.prompt.0.image_url.name"] == "chart.png"


def test_reasoning_is_distinct_from_answers_and_tool_calls():
    request = _FakeLlmRequest()
    thought = types.Part(text="plan", thought=True)
    request.contents = [types.ModelContent(parts=[thought, types.Part(text="answer")])]
    response = LlmResponse(
        content=types.ModelContent(
            parts=[thought, types.Part.from_function_call(name="lookup", args={})]
        )
    )
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(_FakeInvocationContext(), "event", request, response)
        events = {event.name: event.attributes for event in span.events}
        assert span.attributes["gen_ai.prompt.0.type"] == "reasoning"
        assert span.attributes["gen_ai.completion.0.type"] == "reasoning"
        assert span.attributes["gen_ai.completion.0.content"] == "plan"
        assert (
            span.attributes["gen_ai.completion.1.tool_calls.0.function.name"]
            == "lookup"
        )
        assert events["gen_ai.assistant.message"]["parts.0.type"] == "reasoning"
        assert events["gen_ai.assistant.message"]["parts.1.type"] == "text"
        assert events["gen_ai.choice"]["message.parts.0.type"] == "reasoning"
        assert events["gen_ai.choice"]["message.tool_calls.0.function.name"] == "lookup"


def test_trace_call_llm_records_request_events_once_per_span(monkeypatch):
    monkeypatch.delenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", raising=False)

    with _start_test_span("call_llm") as span:
        for _ in range(2):
            telemetry.trace_call_llm(
                _FakeInvocationContext(),
                "event-id",
                _FakeLlmRequest(),
                _FakeLlmResponse(),
            )

        assert _event_count(span, "gen_ai.system.message") == 1
        assert _event_count(span, "gen_ai.user.message") == 1
        assert _event_count(span, "gen_ai.choice") == 2


def test_non_recording_parents_do_not_drop_model_attributes():
    parent = telemetry.trace.INVALID_SPAN
    ctx = context_api.set_value("invocation_span_instance", parent)
    token = context_api.attach(
        context_api.set_value("agent_run_span_instance", parent, ctx)
    )
    try:
        with _start_test_span("call_llm") as span:
            telemetry.trace_call_llm(
                _FakeInvocationContext(), "event", _FakeLlmRequest(), _FakeLlmResponse()
            )
            assert span.attributes["gen_ai.session.id"] == "session"
    finally:
        context_api.detach(token)


def test_invocation_usage_allows_zero_to_be_corrected_once():
    with _start_test_span("invocation") as root, _start_test_span("call_llm") as model:
        root.set_attribute("gen_ai.usage.total_tokens", True)
        for count in (0, 5, 5):
            usage = types.GenerateContentResponseUsageMetadata(
                prompt_token_count=3, candidates_token_count=0, total_token_count=count
            )
            telemetry._accumulate_invocation_usage(
                root, model, LlmResponse(usage_metadata=usage)
            )
        assert root.attributes["gen_ai.usage.input_tokens"] == 3
        assert root.attributes["gen_ai.usage.output_tokens"] == 0
        assert root.attributes["gen_ai.usage.total_tokens"] == 5


def test_finish_reason_accepts_enum_with_string_value():
    class Reason(Enum):
        STOP = "STOP"

    response = _FakeLlmResponse()
    response.finish_reason = Reason.STOP
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(), "event", _FakeLlmRequest(), response
        )
        assert span.attributes["gen_ai.response.finish_reasons"] == ("stop",)


@pytest.mark.parametrize("partial", [True, False])
def test_answer_replacing_a_thought_does_not_inherit_its_type(partial):
    context, request = _FakeInvocationContext(), _FakeLlmRequest()
    thought = LlmResponse(
        content=types.ModelContent(parts=[types.Part(text="plan", thought=True)]),
        partial=True,
    )
    answer = LlmResponse(
        content=types.ModelContent(parts=[types.Part(text="42")]), partial=partial
    )
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(context, "event", request, thought, span)
        assert span.attributes["gen_ai.completion.0.type"] == "reasoning"
        telemetry.trace_call_llm(context, "event", request, answer, span)
        assert span.attributes["gen_ai.completion.0.content"] == "42"
        assert span.attributes["gen_ai.completion.0.type"] == "text"


@pytest.mark.parametrize("partial", [True, False])
def test_tool_call_replaces_only_the_thought_at_the_same_index(partial):
    context, request = _FakeInvocationContext(), _FakeLlmRequest()
    thought = types.Part(text="plan", thought=True)
    tool = types.Part.from_function_call(name="lookup", args={"city": "Oslo"})
    with _start_test_span("call_llm") as span:
        for parts, is_partial in (([thought], True), ([tool], partial)):
            response = LlmResponse(
                content=types.ModelContent(parts=parts), partial=is_partial
            )
            telemetry.trace_call_llm(context, "event", request, response, span)

        attrs = span.attributes
        assert "gen_ai.completion.0.type" not in attrs
        assert "gen_ai.completion.0.content" not in attrs
        assert attrs["gen_ai.completion.0.tool_calls.0.type"] == "function"
        assert attrs["gen_ai.completion.0.tool_calls.0.function.name"] == "lookup"
        choices = [event for event in span.events if event.name == "gen_ai.choice"]
        assert choices[0].attributes["message.parts.0.type"] == "reasoning"
        assert choices[-1].attributes["message.tool_calls.0.function.name"] == "lookup"


def test_single_thought_is_not_a_plain_answer():
    response = LlmResponse(
        content=types.Content(
            role="model", parts=[types.Part(text="plan", thought=True)]
        )
    )
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(), "event", _FakeLlmRequest(), response
        )
        choice = next(event for event in span.events if event.name == "gen_ai.choice")
        assert choice.attributes["message.parts.0.type"] == "reasoning"
        assert "message.content" not in choice.attributes


def test_response_model_is_omitted_without_either_name():
    request = _FakeLlmRequest()
    request.model = None
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(), "event", request, LlmResponse()
        )
        assert "gen_ai.response.model" not in span.attributes


def test_trace_call_llm_request_sentinel_does_not_require_system_event(monkeypatch):
    monkeypatch.delenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", raising=False)
    monkeypatch.setattr(
        telemetry,
        "get_attributes",
        lambda kind: {
            "gen_ai.messages": lambda params: telemetry.ExtractorResponse(
                type="event_list",
                content=[{"gen_ai.user.message": {"role": "user"}}],
            ),
            "gen_ai.choice": lambda params: telemetry.ExtractorResponse(
                type="event", content={"role": "assistant"}
            ),
        },
    )

    with _start_test_span("call_llm") as span:
        for _ in range(2):
            telemetry.trace_call_llm(
                _FakeInvocationContext(),
                "event-id",
                _FakeLlmRequest(),
                _FakeLlmResponse(),
            )

        assert _event_count(span, "gen_ai.system.message") == 0
        assert _event_count(span, "gen_ai.user.message") == 1
        assert _event_count(span, "gen_ai.choice") == 2


def test_trace_call_llm_does_not_replay_partially_written_requests(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")

    with _start_test_span("call_llm") as span:
        add_event = span.add_event
        attempts = []

        def fail_user_once(name, *args, **kwargs):
            if name == "gen_ai.user.message":
                attempts.append(name)
                if len(attempts) == 1:
                    raise ValueError("event write failed")
            return add_event(name, *args, **kwargs)

        monkeypatch.setattr(span, "add_event", fail_user_once)
        for _ in range(2):
            telemetry.trace_call_llm(
                _FakeInvocationContext(),
                "event-id",
                _FakeLlmRequest(),
                _FakeLlmResponse(),
            )

        assert attempts == ["gen_ai.user.message"]
        assert _event_count(span, "gen_ai.system.message") == 1
        assert _event_count(span, "gen_ai.choice") == 2


def test_trace_call_llm_retries_request_extraction_before_any_write(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    extract = telemetry.ATTRIBUTES["llm"]["gen_ai.messages"]
    attempts = []

    def fail_first(params):
        attempts.append(params.event_id)
        if len(attempts) == 1:
            raise ValueError("request extraction failed")
        return extract(params)

    monkeypatch.setitem(telemetry.ATTRIBUTES["llm"], "gen_ai.messages", fail_first)
    with _start_test_span("call_llm") as span:
        for event_id in ("first", "second", "third"):
            telemetry.trace_call_llm(
                _FakeInvocationContext(),
                event_id,
                _FakeLlmRequest(),
                _FakeLlmResponse(),
            )

        assert attempts == ["first", "second"]
        assert _event_count(span, "gen_ai.system.message") == 1
        assert _event_count(span, "gen_ai.user.message") == 1
        assert _event_count(span, "gen_ai.choice") == 3


def test_trace_call_llm_records_request_events_for_each_span(monkeypatch):
    monkeypatch.delenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", raising=False)

    spans = []
    for name in ("call_llm.first", "call_llm.second"):
        with _start_test_span(name) as span:
            spans.append(span)
            telemetry.trace_call_llm(
                _FakeInvocationContext(),
                "event-id",
                _FakeLlmRequest(),
                _FakeLlmResponse(),
            )

    for span in spans:
        assert _event_count(span, "gen_ai.system.message") == 1
        assert _event_count(span, "gen_ai.user.message") == 1
        assert _event_count(span, "gen_ai.choice") == 1


def test_trace_call_llm_prefers_explicit_adk_span(monkeypatch):
    """ADK 1.24+ calls the hook while a nested inference span is current."""
    monkeypatch.delenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", raising=False)

    provider = trace_sdk.TracerProvider()
    tracer = provider.get_tracer(__name__)
    with tracer.start_as_current_span("call_llm") as call_llm_span:
        with tracer.start_as_current_span("generate_content") as inference_span:
            for _ in range(2):
                telemetry.trace_call_llm(
                    _FakeInvocationContext(),
                    "event-id",
                    _FakeLlmRequest(),
                    _FakeLlmResponse(),
                    call_llm_span,
                )

    assert call_llm_span.attributes["gen_ai.request.model"] == "test-model"
    assert _event_count(call_llm_span, "gen_ai.system.message") == 1
    assert _event_count(call_llm_span, "gen_ai.user.message") == 1
    assert _event_count(call_llm_span, "gen_ai.choice") == 2
    assert "gen_ai.request.model" not in inference_span.attributes
    assert not inference_span.events


def test_content_tracing_uses_veadk_config_when_env_missing(monkeypatch):
    monkeypatch.delenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", raising=False)
    monkeypatch.setattr(settings.opentelemetry_config, "trace_content", False)

    assert should_trace_content() is False


def test_trace_call_llm_skips_content_when_env_false(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "false")

    with _start_test_span("call_llm") as span:
        for _ in range(2):
            telemetry.trace_call_llm(
                _FakeInvocationContext(),
                "event-id",
                _FakeLlmRequest(),
                _FakeLlmResponse(),
            )

        assert span.attributes["gen_ai.request.model"] == "test-model"
        assert span.attributes["gen_ai.usage.total_tokens"] == 18
        assert not any(k.startswith("gen_ai.prompt.") for k in span.attributes)
        assert not any(k.startswith("gen_ai.completion.") for k in span.attributes)
        assert "gen_ai.system.message" not in _event_names(span)
        assert "gen_ai.user.message" not in _event_names(span)
        assert "gen_ai.tool.message" not in _event_names(span)
        assert "gen_ai.assistant.message" not in _event_names(span)
        assert "gen_ai.choice" not in _event_names(span)


def test_tool_common_attribute_failure_preserves_later_fields_and_tokens(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    usage = _FakeMetricRecorder()
    monkeypatch.setattr(
        telemetry.portal_metrics.portal_metric_recorder,
        "apmplus_tool_token_usage",
        usage,
    )
    with _start_test_span("invocation") as parent:
        parent.set_attribute("gen_ai.user.id", "user")
        parent.set_attribute("gen_ai.session.id", "session")
        token = context_api.attach(
            context_api.set_value("invocation_span_instance", parent)
        )
        try:
            with _start_test_span("execute_tool lookup") as span:
                set_attribute = span.set_attribute

                def fail_user_id(key, value):
                    if key == "gen_ai.user.id":
                        raise ValueError("attribute write failed")
                    set_attribute(key, value)

                monkeypatch.setattr(span, "set_attribute", fail_user_id)
                telemetry.trace_tool_call(_FakeTool(), {}, _FakeFunctionResponseEvent())
        finally:
            context_api.detach(token)

    assert "gen_ai.user.id" not in span.attributes
    assert span.attributes["gen_ai.session.id"] == "session"
    assert span.attributes["gen_ai.span.kind"] == "tool"
    assert span.attributes["gen_ai.tool.name"] == "lookup"
    assert {attrs["token_type"] for _, attrs in usage.records} == {"input", "output"}


def test_trace_tool_call_skips_content_when_env_false(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "false")

    with _start_test_span("execute_tool lookup") as span:
        telemetry.trace_tool_call(
            _FakeTool(),
            {"query": "tool input secret"},
            _FakeFunctionResponseEvent(),
        )

        assert span.attributes["gen_ai.operation.name"] == "execute_tool"
        assert span.attributes["gen_ai.tool.name"] == "lookup"
        assert span.attributes["gen_ai.span.kind"] == "tool"
        assert "gen_ai.tool.input" not in span.attributes
        assert "gen_ai.tool.output" not in span.attributes
        assert "cozeloop.input" not in span.attributes
        assert "cozeloop.output" not in span.attributes
        assert "gen_ai.input" not in span.attributes
        assert "gen_ai.output" not in span.attributes


def test_apmplus_tool_metrics_skip_token_usage_when_tool_content_missing():
    metric_recorder = object.__new__(PortalMetricRecorder)
    metric_recorder.apmplus_span_latency = _FakeMetricRecorder()
    metric_recorder.apmplus_tool_token_usage = _FakeMetricRecorder()

    with _start_test_span("execute_tool lookup"):
        metric_recorder.record_tool_call(
            _FakeTool(),
            {"query": "tool input secret"},
            _ExplodingFunctionResponseEvent(),
        )

    assert len(metric_recorder.apmplus_span_latency.records) == 1
    assert metric_recorder.apmplus_tool_token_usage.records == []


def test_agent_root_span_skips_content_when_env_false(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "false")

    with _start_test_span("invocation") as span:
        telemetry._set_agent_input_attribute(span, _FakeInvocationContext())
        telemetry._set_agent_output_attribute(span, _FakeLlmResponse())

        assert "gen_ai.input" not in span.attributes
        assert "gen_ai.output" not in span.attributes
        assert "gen_ai.user.message" not in _event_names(span)
        assert "gen_ai.choice" not in _event_names(span)


def test_agent_output_serializes_reasoning_for_apmplus():
    response = _FakeLlmResponse()
    response.content = _FakeContent(
        "model",
        [
            _FakePart(text="thinking", thought=True),
            _FakePart(text="answer"),
        ],
    )

    with _start_test_span("invocation") as span:
        telemetry._set_agent_output_attribute(span, response)

        assert span.events[0].attributes["message.parts.0.type"] == "reasoning"
        assert json.loads(span.attributes["gen_ai.output"]) == {
            "messages": [
                {
                    "role": "model",
                    "parts": [
                        {"type": "reasoning", "content": "thinking"},
                        {"type": "text", "content": "answer"},
                    ],
                }
            ]
        }


def test_agent_output_serializes_plain_text_for_apmplus():
    with _start_test_span("invocation") as span:
        telemetry._set_agent_output_attribute(span, _FakeLlmResponse())

        assert json.loads(span.attributes["gen_ai.output"]) == {
            "messages": [
                {
                    "role": "model",
                    "parts": [
                        {"type": "text", "content": "assistant secret"},
                    ],
                }
            ]
        }


def test_content_tracing_context_override_allows_content(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "false")
    token = context_api.attach(
        context_api.set_value("override_enable_content_tracing", True)
    )
    try:
        with _start_test_span("call_llm") as span:
            telemetry.trace_call_llm(
                _FakeInvocationContext(),
                "event-id",
                _FakeLlmRequest(),
                _FakeLlmResponse(),
            )

            assert span.attributes["gen_ai.prompt.0.content"] == "user secret"
            assert span.attributes["gen_ai.completion.0.content"] == "assistant secret"
    finally:
        context_api.detach(token)
