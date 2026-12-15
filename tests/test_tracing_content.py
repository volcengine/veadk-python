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


@pytest.mark.parametrize("capture", [True, False])
def test_multimodal_parts_and_system_instructions_respect_content_policy(
    monkeypatch, capture
):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", str(capture))
    request = _FakeLlmRequest()
    request.config = types.GenerateContentConfig(
        system_instruction=types.Content(
            parts=[types.Part(text="guide"), types.Part(text="rules")]
        )
    )
    content = types.Content(
        role="user",
        parts=[
            types.Part(text="prompt"),
            types.Part.from_uri(
                file_uri="tos://bucket/report.pdf", mime_type="application/pdf"
            ),
            types.Part.from_bytes(data=b"audio-bytes", mime_type="audio/wav"),
        ],
    )
    request.contents = [content]
    context = _FakeInvocationContext()
    context.user_content = content
    response = LlmResponse(
        content=types.Content(
            role="model",
            parts=[
                types.Part(text="thought", thought=True),
                types.Part(text="answer"),
                types.Part.from_uri(file_uri="file_id://movie", mime_type="video/mp4"),
                types.Part.from_bytes(data=b"image-bytes", mime_type="image/png"),
            ],
        )
    )
    with _start_test_span("invocation") as root, _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(context, "event", request, response)
        telemetry._set_agent_input_attribute(root, context)
        telemetry._set_agent_output_attribute(root, response)
        if not capture:
            assert not root.events and not span.events
            assert "gen_ai.input" not in root.attributes
            assert "gen_ai.output" not in root.attributes
            assert "gen_ai.system_instructions" not in span.attributes
            assert "gen_ai.prompt.2.uri" not in span.attributes
            assert "gen_ai.completion.2.uri" not in span.attributes
            return
        assert json.loads(span.attributes["gen_ai.system_instructions"]) == [
            {"type": "text", "content": "guide"},
            {"type": "text", "content": "rules"},
        ]
        assert span.attributes["gen_ai.prompt.1.modality"] == "audio"
        assert span.attributes["gen_ai.prompt.2.uri"] == "tos://bucket/report.pdf"
        assert span.attributes["gen_ai.completion.0.type"] == "reasoning"
        assert span.attributes["gen_ai.completion.2.mime_type"] == "video/mp4"
        events = {event.name: event.attributes for event in span.events}
        assert events["gen_ai.user.message"]["parts.2.type"] == "blob"
        choice = events["gen_ai.choice"]
        assert choice["message.parts.0.type"] == "reasoning"
        assert choice["message.parts.1.text"] == "answer"
        assert choice["message.parts.2.uri"] == "file_id://movie"
        assert choice["message.parts.3.byte_size"] == 11
        assert (
            json.loads(root.attributes["gen_ai.input"])["parts"][2]["mime_type"]
            == "audio/wav"
        )
        parts = json.loads(root.attributes["gen_ai.output"])["parts"]
        assert [part["type"] for part in parts] == ["reasoning", "text", "uri", "blob"]
        for traced in (root, span):
            payload = traced.to_json()
            assert "audio-bytes" not in payload
            assert "image-bytes" not in payload
            assert "unknown_image" not in payload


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


def test_media_references_omit_embedded_data_and_private_url_components():
    response = LlmResponse(
        content=types.Content(
            role="model",
            parts=[
                types.Part.from_uri(
                    file_uri="https://example.org/path?private-query#private-fragment",
                    mime_type="image/jpeg",
                ),
                types.Part.from_uri(
                    file_uri="data:image/png;base64,QUJD", mime_type="image/png"
                ),
                types.Part(
                    inline_data=types.Blob(
                        data=b"abc",
                        mime_type="image/png",
                        display_name="https://example.org/chart.png?private-query",
                    )
                ),
                types.Part(
                    inline_data=types.Blob(
                        data=b"abc", mime_type="audio/wav", display_name="recording.wav"
                    )
                ),
                types.Part.from_function_call(name="lookup", args={"value": 1}),
            ],
        )
    )
    with _start_test_span("invocation") as root, _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(), "event", _FakeLlmRequest(), response
        )
        telemetry._set_agent_output_attribute(root, response)
        parts = json.loads(root.attributes["gen_ai.output"])["parts"]
        assert parts[0]["uri"] == "https://example.org/path"
        assert "uri" not in parts[1]
        assert parts[2]["uri"] == "https://example.org/chart.png"
        assert "uri" not in parts[3]
        assert parts[4]["function_call"]["name"] == "lookup"
        assert span.attributes["gen_ai.completion.2.uri"] == parts[2]["uri"]
        for traced in (root, span):
            payload = traced.to_json()
            assert "private-query" not in payload
            assert "private-fragment" not in payload
            assert "QUJD" not in payload


def test_file_first_preserves_legacy_prompt_indexes_and_event_order():
    request = _FakeLlmRequest()
    request.contents = [
        types.UserContent(
            parts=[
                types.Part.from_uri(
                    file_uri="gs://bucket/doc.pdf", mime_type="application/pdf"
                ),
                types.Part(text="question"),
            ]
        ),
        types.ModelContent(parts=[types.Part(text="previous answer")]),
    ]
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(), "event", request, _FakeLlmResponse()
        )
        assert span.attributes["gen_ai.prompt.0.content"] == "question"
        assert span.attributes["gen_ai.prompt.1.content"] == "previous answer"
        assert span.attributes["gen_ai.prompt.2.uri"] == "gs://bucket/doc.pdf"
        assert span.attributes["gen_ai.prompt.2.role"] == "user"
        user = next(e for e in span.events if e.name == "gen_ai.user.message")
        assert user.attributes["parts.0.uri"] == "gs://bucket/doc.pdf"
        assert user.attributes["parts.1.text"] == "question"


def test_single_text_history_keeps_indexed_assistant_event():
    request = _FakeLlmRequest()
    request.contents = [types.ModelContent(parts=[types.Part(text="previous answer")])]
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(), "event", request, _FakeLlmResponse()
        )
        history = next(e for e in span.events if e.name == "gen_ai.assistant.message")
        assert history.attributes == {
            "role": "model",
            "parts.0.type": "text",
            "parts.0.text": "previous answer",
        }


def test_agent_keeps_code_execution_result_alongside_media():
    content = types.Content(
        role="model",
        parts=[
            types.Part(
                code_execution_result=types.CodeExecutionResult(
                    outcome="OUTCOME_OK", output="42"
                )
            ),
            types.Part.from_bytes(data=b"private-media", mime_type="image/png"),
        ],
    )
    context = _FakeInvocationContext()
    context.user_content = types.Content(role="user", parts=content.parts)
    with _start_test_span("invocation") as root:
        telemetry._set_agent_input_attribute(root, context)
        telemetry._set_agent_output_attribute(root, LlmResponse(content=content))
        for key in ("gen_ai.input", "gen_ai.output"):
            parts = json.loads(root.attributes[key])["parts"]
            assert parts[0]["code_execution_result"]["output"] == "42"
            assert parts[1]["byte_size"] == len(b"private-media")
            assert "inline_data" not in root.attributes[key]
            assert "private-media" not in root.attributes[key]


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
