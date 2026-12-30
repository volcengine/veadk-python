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
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.function_tool import FunctionTool
from google.genai import types
from opentelemetry.sdk.trace import SpanLimits, TracerProvider

from veadk.tracing.telemetry.attributes.extractors.llm_attributes_extractors import (
    llm_gen_ai_choice,
    llm_gen_ai_messages,
    llm_gen_ai_request_functions,
    llm_gen_ai_usage_cache_creation_input_tokens,
    llm_gen_ai_usage_cache_read_input_tokens,
    llm_gen_ai_usage_output_tokens,
)
from veadk.tracing.telemetry.attributes.extractors.types import ExtractorResponse


def _model_events(parts, limit=128):
    content = types.ModelContent(parts=parts)
    params = SimpleNamespace(
        llm_response=LlmResponse(content=content),
        llm_request=LlmRequest(contents=[content]),
    )
    provider = TracerProvider(span_limits=SpanLimits(max_event_attributes=limit))
    try:
        with provider.get_tracer(__name__).start_as_current_span("call_llm") as span:
            ExtractorResponse.update_span(
                span, "gen_ai.choice", llm_gen_ai_choice(params)
            )
            ExtractorResponse.update_span(
                span, "gen_ai.messages", llm_gen_ai_messages(params)
            )
        return {e.name: dict(e.attributes) for e in span.events}
    finally:
        provider.shutdown()


@pytest.mark.parametrize(
    "part,kind,mime",
    [
        (
            types.Part.from_bytes(data=b"image", mime_type="image/png"),
            "image",
            "image/png",
        ),
        (
            types.Part.from_bytes(data=b"audio", mime_type="audio/wav"),
            "audio",
            "audio/wav",
        ),
        (
            types.Part.from_uri(file_uri="gs://example/clip", mime_type="video/mp4"),
            "video",
            "video/mp4",
        ),
        (
            types.Part.from_uri(
                file_uri="gs://example/doc", mime_type="application/pdf"
            ),
            "file",
            "application/pdf",
        ),
        (types.Part(inline_data=types.Blob(data=b"data")), "file", None),
        (
            types.Part(executable_code=types.ExecutableCode(code="print(42)")),
            "executable_code",
            None,
        ),
        (
            types.Part(code_execution_result=types.CodeExecutionResult(output="42")),
            "code_execution_result",
            None,
        ),
        (
            types.Part(
                code_execution_result=types.CodeExecutionResult(
                    outcome=types.Outcome.OUTCOME_OK, output=""
                )
            ),
            "code_execution_result",
            None,
        ),
        (
            types.Part(
                function_response=types.FunctionResponse(
                    name="stream", response={}, will_continue=False
                )
            ),
            "function_response",
            None,
        ),
        (
            types.Part(
                function_response=types.FunctionResponse(
                    name="image",
                    parts=[
                        types.FunctionResponsePart.from_bytes(
                            data=b"abc", mime_type="image/png"
                        )
                    ],
                )
            ),
            "function_response",
            None,
        ),
        (
            types.Part(tool_call=types.ToolCall(id="server-call")),
            "server_tool_call",
            None,
        ),
        (
            types.Part(tool_response=types.ToolResponse(response={"output": "42"})),
            "server_tool_response",
            None,
        ),
    ],
)
def test_non_text_choice_and_history_only_describe_the_payload(part, kind, mime):
    events = _model_events([part])
    expected = {"role": "model", "parts.0.type": kind}
    if mime:
        expected["parts.0.mime_type"] = mime
    assert events["gen_ai.choice"] == {
        f"message.{key}": value for key, value in expected.items()
    }
    assert events["gen_ai.assistant.message"] == expected


@pytest.mark.parametrize(
    "part",
    [
        types.Part(),
        types.Part(text="", thought_signature=b"signature"),
        types.Part(inline_data=types.Blob(mime_type="image/png")),
        types.Part(file_data=types.FileData(mime_type="application/pdf")),
        types.Part(
            executable_code=types.ExecutableCode(
                code="", language=types.Language.PYTHON
            )
        ),
        types.Part(code_execution_result=types.CodeExecutionResult()),
        types.Part(code_execution_result=types.CodeExecutionResult(output=None)),
        types.Part(code_execution_result=types.CodeExecutionResult(output="")),
        types.Part(
            code_execution_result=types.CodeExecutionResult(
                outcome=types.Outcome.OUTCOME_UNSPECIFIED
            )
        ),
        types.Part(function_response=types.FunctionResponse(response=None)),
        types.Part(
            function_response=types.FunctionResponse(
                name="image",
                parts=[
                    types.FunctionResponsePart(
                        inline_data=types.FunctionResponseBlob(mime_type="image/png")
                    )
                ],
            )
        ),
        types.Part(tool_call=types.ToolCall(id="", args=None)),
        types.Part(tool_response=types.ToolResponse(response=None)),
    ],
)
def test_metadata_without_a_payload_is_not_a_choice(part):
    events = _model_events([part])
    assert "gen_ai.choice" not in events
    assert "parts.0.type" not in events["gen_ai.assistant.message"]


@pytest.mark.skipif(
    "audio_transcription" not in types.Part.model_fields,
    reason="This google-genai version has no audio transcription parts",
)
@pytest.mark.parametrize(
    "transcription,has_payload",
    [
        ({"text": ""}, False),
        ({"text": None, "finished": True}, False),
        ({"text": "hello"}, True),
        ({"words": [{"word": ""}]}, False),
        ({"words": [{"word": "hello"}]}, True),
    ],
)
def test_transcription_choice_requires_content(transcription, has_payload):
    if "words" in transcription and "words" not in types.Transcription.model_fields:
        pytest.skip("This google-genai version has no word-level transcriptions")
    part = types.Part(audio_transcription=types.Transcription(**transcription))
    events = _model_events([part])
    if has_payload:
        assert events["gen_ai.choice"] == {
            "message.role": "model",
            "message.parts.0.type": "audio_transcription",
        }
    else:
        assert "gen_ai.choice" not in events


@pytest.mark.parametrize("count", [31, 32, 33])
@pytest.mark.parametrize("limit", [128, 4096])
def test_tool_event_attribute_limits_apply_equally_to_choice_and_history(count, limit):
    calls = [
        types.Part(function_call=types.FunctionCall(id=str(i), name="search", args={}))
        for i in range(count)
    ]
    events = _model_events(calls, limit)
    choice = {k.removeprefix("message."): v for k, v in events["gen_ai.choice"].items()}
    assert len(choice) == min(limit, 1 + 4 * count)
    assert choice == events["gen_ai.assistant.message"]
    if limit >= 1 + 4 * count:
        assert choice["role"] == "model"
        for index in range(count):
            assert choice[f"tool_calls.{index}.id"] == str(index)


def test_request_functions_reuses_adk_request_declaration(monkeypatch):
    def search(query: str) -> str:
        """Search indexed documents."""
        return query

    tool = FunctionTool(search)
    request = LlmRequest()
    request.append_tools([tool])

    def fail_if_declaration_is_rebuilt():
        raise AssertionError("request declaration should be reused")

    monkeypatch.setattr(tool, "_get_declaration", fail_if_declaration_is_rebuilt)

    response = llm_gen_ai_request_functions(SimpleNamespace(llm_request=request))

    function = response.content[0]
    parameters = json.loads(function["gen_ai.request.functions.0.parameters"])
    assert function["gen_ai.request.functions.0.name"] == "search"
    assert function["gen_ai.request.functions.0.description"] == (
        "Search indexed documents."
    )
    assert parameters["type"] == "object"
    assert "query" in parameters["properties"]


def test_request_functions_supports_legacy_parameters_schema():
    parameters = Mock()
    parameters.model_dump_json.return_value = '{"type":"object"}'
    declaration = SimpleNamespace(name="search", parameters=parameters)
    tool = SimpleNamespace(
        name="search",
        description="Search documents.",
        _get_declaration=Mock(side_effect=AssertionError("unexpected rebuild")),
    )
    request = SimpleNamespace(
        config=SimpleNamespace(
            tools=[SimpleNamespace(function_declarations=[declaration])]
        ),
        tools_dict={"search": tool},
    )

    response = llm_gen_ai_request_functions(SimpleNamespace(llm_request=request))

    assert response.content[0]["gen_ai.request.functions.0.parameters"] == (
        '{"type":"object"}'
    )
    parameters.model_dump_json.assert_called_once_with(exclude_none=True)
    tool._get_declaration.assert_not_called()


def test_request_functions_builds_missing_declaration_once():
    declaration = SimpleNamespace(
        name="search",
        parameters=None,
        parameters_json_schema={"type": "object"},
    )
    get_declaration = Mock(return_value=declaration)
    tool = SimpleNamespace(
        name="search",
        description="Search documents.",
        _get_declaration=get_declaration,
    )
    request = SimpleNamespace(
        config=SimpleNamespace(tools=[]),
        tools_dict={"search": tool},
    )

    response = llm_gen_ai_request_functions(SimpleNamespace(llm_request=request))

    parameters = json.loads(
        response.content[0]["gen_ai.request.functions.0.parameters"]
    )
    assert parameters == {"type": "object"}
    get_declaration.assert_called_once_with()


def test_missing_output_token_count_is_not_written_to_span():
    params = SimpleNamespace(
        llm_response=SimpleNamespace(
            usage_metadata=SimpleNamespace(candidates_token_count=None)
        )
    )
    response = llm_gen_ai_usage_output_tokens(params)
    span = Mock()

    ExtractorResponse.update_span(span, "gen_ai.usage.output_tokens", response)

    span.set_attribute.assert_not_called()


@pytest.mark.parametrize("cached_tokens", [600, 0, None])
def test_cached_tokens_are_only_reported_as_cache_reads(cached_tokens):
    params = SimpleNamespace(
        llm_response=LlmResponse(
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                cached_content_token_count=cached_tokens,
            )
        )
    )
    provider = TracerProvider()
    try:
        with provider.get_tracer(__name__).start_as_current_span("cache-usage") as span:
            ExtractorResponse.update_span(
                span,
                "gen_ai.usage.cache_read_input_tokens",
                llm_gen_ai_usage_cache_read_input_tokens(params),
            )
            ExtractorResponse.update_span(
                span,
                "gen_ai.usage.cache_creation_input_tokens",
                llm_gen_ai_usage_cache_creation_input_tokens(params),
            )
            expected = (
                {"gen_ai.usage.cache_read_input_tokens": cached_tokens}
                if cached_tokens is not None
                else {}
            )
            assert dict(span.attributes) == expected
    finally:
        provider.shutdown()


def test_missing_usage_omits_cache_attributes():
    params = SimpleNamespace(llm_response=LlmResponse())

    assert llm_gen_ai_usage_cache_read_input_tokens(params).content is None
    assert llm_gen_ai_usage_cache_creation_input_tokens(params).content is None


def test_falsy_attribute_values_are_written_to_span():
    span = Mock()

    ExtractorResponse.update_span(span, "zero", ExtractorResponse(content=0))
    ExtractorResponse.update_span(span, "false", ExtractorResponse(content=False))

    assert span.set_attribute.call_args_list == [call("zero", 0), call("false", False)]


def test_none_values_in_attribute_mappings_are_not_written_to_span():
    span = Mock()
    response = ExtractorResponse(
        content=[
            {
                "zero": 0,
                "false": False,
                "empty": "",
                "text": "present",
                "missing": None,
            }
        ]
    )

    ExtractorResponse.update_span(span, "unused", response)

    assert span.set_attribute.call_args_list == [
        call("zero", 0),
        call("false", False),
        call("empty", ""),
        call("text", "present"),
    ]


def test_none_values_in_event_mapping_are_not_written_to_span():
    span = Mock()
    response = ExtractorResponse(
        type="event",
        content={
            "zero": 0,
            "false": False,
            "empty": "",
            "text": "present",
            "missing": None,
        },
    )

    ExtractorResponse.update_span(span, "event.name", response)

    span.add_event.assert_called_once_with(
        "event.name",
        {"zero": 0, "false": False, "empty": "", "text": "present"},
    )


def test_none_values_in_event_mapping_list_are_not_written_to_span():
    span = Mock()
    response = ExtractorResponse(
        type="event",
        content=[
            {"zero": 0, "missing": None},
            {"false": False, "empty": "", "text": "present"},
        ],
    )

    ExtractorResponse.update_span(span, "event.name", response)

    assert span.add_event.call_args_list == [
        call("event.name", {"zero": 0}),
        call("event.name", {"false": False, "empty": "", "text": "present"}),
    ]


def test_none_values_in_event_list_mappings_are_not_written_to_span():
    span = Mock()
    response = ExtractorResponse(
        type="event_list",
        content=[
            {
                "event.one": {
                    "zero": 0,
                    "false": False,
                    "empty": "",
                    "missing": None,
                }
            },
            {"event.two": {"text": "present", "missing": None}},
        ],
    )

    ExtractorResponse.update_span(span, "unused", response)

    assert span.add_event.call_args_list == [
        call("event.one", {"zero": 0, "false": False, "empty": ""}),
        call("event.two", {"text": "present"}),
    ]


def test_none_values_are_filtered_before_reaching_real_otel_span():
    provider = TracerProvider()
    span = provider.get_tracer(__name__).start_span("extractor-response")

    ExtractorResponse.update_span(
        span,
        "event.one",
        ExtractorResponse(type="event", content={"zero": 0, "missing": None}),
    )
    ExtractorResponse.update_span(
        span,
        "unused",
        ExtractorResponse(
            type="event_list",
            content=[{"event.two": {"false": False, "missing": None}}],
        ),
    )

    assert [(event.name, dict(event.attributes)) for event in span.events] == [
        ("event.one", {"zero": 0}),
        ("event.two", {"false": False}),
    ]
    span.end()
    provider.shutdown()
