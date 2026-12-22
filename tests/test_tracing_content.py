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
from weakref import ref

import pytest
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.events import Event
from google.adk.models.lite_llm import LiteLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from opentelemetry import context as context_api
from opentelemetry.sdk import trace as trace_sdk
from packaging.version import Version

from veadk.config import settings
from veadk.tracing.telemetry import telemetry
from veadk.tracing.telemetry.content_tracing import should_trace_content
from veadk.tracing.telemetry.portal_metrics import PortalMetricRecorder
from veadk.utils import adk_compat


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


def test_stream_records_only_the_complete_response(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    request = _FakeLlmRequest()
    context = _FakeInvocationContext()
    with _start_test_span("call_llm") as span:
        # Older ADK versions call the hook on every fragment.
        for text in ("Hel", "lo"):
            response = LlmResponse(
                partial=True,
                content=types.ModelContent(parts=[types.Part(text=text)]),
            )
            telemetry.trace_call_llm(context, "event-id", request, response)

        assert span.attributes["gen_ai.prompt.0.content"] == "user secret"
        assert "gen_ai.choice" not in _event_names(span)
        assert not any(k.startswith("gen_ai.completion.") for k in span.attributes)

        final = LlmResponse(
            partial=False,
            content=types.ModelContent(parts=[types.Part(text="Hello")]),
        )
        telemetry.trace_call_llm(context, "event-id", request, final)
        assert _event_count(span, "gen_ai.user.message") == 1
        (choice,) = [e for e in span.events if e.name == "gen_ai.choice"]
        assert choice.attributes["message.content"] == "Hello"
        assert span.attributes["gen_ai.completion.0.content"] == "Hello"


@pytest.fixture
def legacy_litellm(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    monkeypatch.setattr(adk_compat, "get_adk_version", lambda: Version("2.9.2"))
    context = _FakeInvocationContext()
    context.run_config = RunConfig(streaming_mode=StreamingMode.SSE)
    context.agent = _FakeAgent()
    context.agent.canonical_model = LiteLlm(model="openai/test")
    return context


def test_legacy_litellm_joins_final_thoughts_only_in_traces(
    legacy_litellm, monkeypatch
):
    parts = [types.Part(thought=True, text=t) for t in ("look", " ", "up")]
    parts.append(types.Part(text="answer"))
    response = LlmResponse(partial=False, content=types.ModelContent(parts=parts))
    original = response.model_dump()
    metrics = []
    monkeypatch.setattr(
        telemetry, "_upload_call_llm_metrics", lambda *args: metrics.append(args[-1])
    )
    with _start_test_span("invoke_agent") as parent:
        token = context_api.attach(
            context_api.set_value("agent_run_span_instance", parent)
        )
        try:
            with _start_test_span("call_llm") as span:
                for part in parts[:3]:
                    delta = LlmResponse(
                        partial=True, content=types.ModelContent(parts=[part])
                    )
                    telemetry.trace_call_llm(
                        legacy_litellm, "id", _FakeLlmRequest(), delta
                    )
                telemetry.trace_call_llm(
                    legacy_litellm, "id", _FakeLlmRequest(), response
                )
        finally:
            context_api.detach(token)

    assert span.attributes["gen_ai.completion.0.content"] == "look up"
    assert span.attributes["gen_ai.completion.1.content"] == "answer"
    assert "gen_ai.completion.2.content" not in span.attributes
    (choice,) = [e for e in span.events if e.name == "gen_ai.choice"]
    assert choice.attributes["message.parts.0.text"] == "look up"
    assert choice.attributes["message.parts.1.text"] == "answer"
    assert json.loads(parent.attributes["gen_ai.output"])["messages"][0]["parts"] == [
        {"type": "reasoning", "content": "look up"},
        {"type": "text", "content": "answer"},
    ]
    assert response.model_dump() == original
    assert metrics[-1] is response


@pytest.mark.parametrize("source", ["before", "error", "reused_first"])
def test_callback_thoughts_are_not_stream_fragments(legacy_litellm, source):
    parts = [types.Part(thought=True, text=t) for t in ("one", "two")]
    request = _FakeLlmRequest()
    with _start_test_span("call_llm") as span:
        if source != "before":
            first = parts[0] if source == "reused_first" else parts[0].model_copy()
            delta = LlmResponse(partial=True, content=types.ModelContent(parts=[first]))
            telemetry.trace_call_llm(legacy_litellm, "id", request, delta)
        replacement = LlmResponse(
            partial=False, content=types.ModelContent(parts=[*parts, "ok"])
        )
        telemetry.trace_call_llm(legacy_litellm, "id", request, replacement)

    assert span.attributes["gen_ai.completion.0.content"] == "one"
    assert span.attributes["gen_ai.completion.1.content"] == "two"
    (choice,) = [e for e in span.events if e.name == "gen_ai.choice"]
    assert choice.attributes["message.parts.2.text"] == "ok"


@pytest.mark.parametrize("replacement", ["X", "B"])
def test_replaced_middle_thought_keeps_original_boundaries(legacy_litellm, replacement):
    parts = [types.Part(thought=True, text=t) for t in "ABC"]
    with _start_test_span("call_llm") as span:
        for part in parts:
            delta = LlmResponse(partial=True, content=types.ModelContent(parts=[part]))
            telemetry.trace_call_llm(legacy_litellm, "id", _FakeLlmRequest(), delta)
        parts[1] = types.Part(thought=True, text=replacement)
        final = LlmResponse(partial=False, content=types.ModelContent(parts=parts))
        telemetry.trace_call_llm(legacy_litellm, "id", _FakeLlmRequest(), final)
    assert span.attributes["gen_ai.completion.0.content"] == "A"
    assert span.attributes["gen_ai.completion.1.content"] == replacement
    assert span.attributes["gen_ai.completion.2.content"] == "C"


@pytest.mark.parametrize("case", ["edited", "duplicate", "long_history"])
def test_replay_requires_unique_unmodified_thoughts(legacy_litellm, monkeypatch, case):
    context = legacy_litellm
    context.session = _FakeSession()
    context.session.events = []
    parts = [types.Part(thought=True, text=t) for t in "ABC"]
    final = types.ModelContent(parts=parts)
    request = LlmRequest(contents=[])
    with _start_test_span("invoke_agent") as parent:
        token = context_api.attach(
            context_api.set_value("agent_run_span_instance", parent)
        )
        try:
            with _start_test_span("call_llm") as span:
                for part in parts:
                    delta = LlmResponse(
                        partial=True, content=types.ModelContent(parts=[part])
                    )
                    telemetry.trace_call_llm(context, "id", request, delta)
                response = LlmResponse(partial=False, content=final)
                telemetry.trace_call_llm(context, "id", request, response)
            assert span.attributes["gen_ai.completion.0.content"] == "ABC"
        finally:
            context_api.detach(token)

    # An after-model callback can edit the recorded turn before ADK replays it.
    if case == "edited":
        final.parts[1] = types.Part(thought=True, text="X")
    events = [Event(id="id", author="agent", content=final)]
    if case == "long_history":
        for i in range(127):
            other = types.ModelContent(
                parts=[types.Part(thought=True, text=t) for t in ("A", str(i), "C")]
            )
            events.append(Event(id=str(i), author="agent", content=other))
    context.session.events = events
    request.contents = [e.content.model_copy(deep=True) for e in events]
    if case == "duplicate":
        # A before-model callback inserted an equal example into the request.
        request.contents.append(final.model_copy(deep=True))

    comparisons = 0
    equal = types.Part.__eq__

    def count_equal(self, other):
        nonlocal comparisons
        comparisons += 1
        return equal(self, other)

    monkeypatch.setattr(types.Part, "__eq__", count_equal)
    traced = telemetry._trace_litellm_history(
        context, request, getattr(parent, telemetry._STREAMED_REPLIES_ATTR)
    )
    if case == "long_history":
        # Bound comparisons, not wall time, so slow test hosts are reliable.
        assert comparisons <= 3 * len(events)
        assert traced.contents[0].parts[0].text == "ABC"
        assert len(traced.contents[1].parts) == 3
    else:
        assert traced is request


@pytest.mark.parametrize(
    "values,duplicate",
    [
        (("Paris", "Rome"), None),
        (("Paris", "Rome"), "request"),
        (("Paris", "Rome"), "session"),
        ((True, 1), None),
    ],
)
def test_replay_distinguishes_arguments_with_reused_tool_id(
    legacy_litellm, values, duplicate
):
    context = legacy_litellm
    context.session = _FakeSession()
    events = context.session.events = []
    replies = {}
    for i, value in enumerate(values):
        thoughts = [types.Part(thought=True, text=t) for t in ("look", " up")]
        # Legacy LiteLLM can assign the same positional ID in different turns.
        call = types.FunctionCall(
            id="0", name="lookup", args={"query": value, "days": [1]}
        )
        content = types.ModelContent(parts=[*thoughts, types.Part(function_call=call)])
        events.append(Event(id=str(i), author="agent", content=content))
        replies[str(i)] = list(map(ref, thoughts))

    request = LlmRequest(
        contents=[e.content.model_copy(deep=True) for e in reversed(events)]
    )
    request.contents[0].parts[-1].function_call.args = {"days": [1], "query": values[1]}
    if duplicate == "request":
        request.contents.append(request.contents[1].model_copy(deep=True))
    elif duplicate == "session":
        events.append(Event(id="other", author="agent", content=events[0].content))

    traced = telemetry._trace_litellm_history(context, request, replies)
    assert [part.text for part in traced.contents[0].parts] == ["look up", None]
    for content in traced.contents[1:]:
        expected = ["look", " up", None] if duplicate else ["look up", None]
        assert [part.text for part in content.parts] == expected
    assert all(len(content.parts) == 3 for content in request.contents)


def test_replayed_thoughts_match_only_the_traced_model_reply(
    legacy_litellm, monkeypatch
):
    context = legacy_litellm
    context.session = _FakeSession()
    thoughts = [types.Part(thought=True, text=t) for t in ("check", " ", "both")]
    calls = [
        types.Part(function_call=types.FunctionCall(id=name, name=name, args={}))
        for name in ("weather", "time")
    ]
    final = types.ModelContent(parts=[*thoughts, *calls])
    other = types.ModelContent(parts=[*thoughts, "unrelated"])
    user = types.Content(role="user", parts=thoughts)
    context.session.events = [Event(id="other", author="agent", content=other)]
    request = LlmRequest(contents=[user, other])
    with _start_test_span("invoke_agent") as parent:
        token = context_api.attach(
            context_api.set_value("agent_run_span_instance", parent)
        )
        try:
            with _start_test_span("call_llm") as first:
                for part in thoughts:
                    delta = LlmResponse(
                        partial=True, content=types.ModelContent(parts=[part])
                    )
                    telemetry.trace_call_llm(context, "first", request, delta)
                response = LlmResponse(partial=False, content=final)
                telemetry.trace_call_llm(context, "first", request, response)

            context.session.events.append(
                Event(id="first", author="agent", content=final)
            )
            # ADK copies the parts into the request after executing the tools.
            replay = final.model_copy(deep=True)
            results = types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=name, name=name, response={"result": "ok"}
                        )
                    )
                    for name in ("weather", "time")
                ],
            )
            request = LlmRequest(contents=[user, other, replay, results])
            original = request.model_dump()
            with _start_test_span("call_llm") as second:
                for partial in (True, False):
                    reply = LlmResponse(
                        partial=partial, content=types.ModelContent(parts=["done"])
                    )
                    telemetry.trace_call_llm(context, "second", request, reply)

            # Two identical turns cannot be attributed to a unique session event.
            context.session.events.append(
                Event(id="copy", author="agent", content=replay)
            )
            attempts = []
            extract = telemetry.ATTRIBUTES["llm"]["gen_ai.prompt"]

            def count_prompts(params):
                attempts.append(params.event_id)
                return extract(params)

            monkeypatch.setitem(
                telemetry.ATTRIBUTES["llm"], "gen_ai.prompt", count_prompts
            )
            with _start_test_span("call_llm") as ambiguous:
                telemetry.trace_call_llm(context, "ambiguous", request, delta)
                telemetry.trace_call_llm(context, "ambiguous", request, reply)
            assert ambiguous.attributes["gen_ai.prompt.7.content"] == "check"
            assert attempts == ["ambiguous"]
            context.session.events.pop()
        finally:
            context_api.detach(token)

    (choice,) = [e for e in first.events if e.name == "gen_ai.choice"]
    earlier, history = [
        e for e in second.events if e.name == "gen_ai.assistant.message"
    ]
    assert earlier.attributes["parts.0.text"] == "check"
    assert history.attributes["parts.0.text"] == "check both"
    assert dict(history.attributes) == {
        k.removeprefix("message."): v for k, v in choice.attributes.items()
    }
    assert second.attributes["gen_ai.prompt.0.content"] == "check"
    assert second.attributes["gen_ai.prompt.3.content"] == "check"
    assert second.attributes["gen_ai.prompt.7.content"] == "check both"
    assert second.attributes["gen_ai.prompt.9.tool_calls.0.id"] == "time"
    assert "gen_ai.prompt.12.content" not in second.attributes
    assert request.model_dump() == original
    assert len(context.session.events[-1].content.parts) == 5

    # A separate run has no evidence that this history came from a stream.
    with _start_test_span("call_llm") as separate:
        telemetry.trace_call_llm(context, "third", request, reply)
    assert separate.attributes["gen_ai.prompt.7.content"] == "check"


@pytest.mark.parametrize(
    "boundary",
    [
        types.Part(thought=True, text="signed", thought_signature=b"signature"),
        types.Part(thought=True, thought_signature=b"signature"),
        types.Part(thought=True, text="tagged", part_metadata={}),
        types.Part(text="answer"),
        types.Part.from_function_call(name="lookup", args={}),
        types.Part.from_bytes(data=b"image", mime_type="image/png"),
    ],
    ids=["signed-text", "signature", "metadata", "answer", "tool", "media"],
)
def test_legacy_litellm_preserves_thought_boundaries(legacy_litellm, boundary):
    thoughts = [types.Part(thought=True, text=t) for t in ("a", "b")]
    response = LlmResponse(
        partial=False,
        content=types.ModelContent(parts=[*thoughts, boundary, *thoughts]),
    )
    traced = telemetry._merge_thought_prefix(
        response.content, len(response.content.parts)
    )
    assert traced.parts == [
        types.Part(thought=True, text="ab"),
        boundary,
        *thoughts,
    ]


@pytest.mark.parametrize(
    "version, mode, lite",
    [
        ("2.10.0", StreamingMode.SSE, True),
        ("0.0.0", StreamingMode.SSE, True),
        ("2.7.1", StreamingMode.NONE, True),
        ("2.7.1", StreamingMode.BIDI, True),
        ("2.7.1", StreamingMode.SSE, False),
    ],
)
def test_preserve_thoughts_outside_legacy_litellm_sse(
    legacy_litellm, monkeypatch, version, mode, lite
):
    monkeypatch.setattr(adk_compat, "get_adk_version", lambda: Version(version))
    legacy_litellm.run_config.streaming_mode = mode
    if not lite:
        legacy_litellm.agent.canonical_model = object()
    response = LlmResponse(
        partial=False,
        content=types.ModelContent(
            parts=[types.Part(thought=True, text=t) for t in ("a", "b")]
        ),
    )
    with _start_test_span("call_llm") as span:
        delta = response.model_copy(update={"partial": True})
        telemetry.trace_call_llm(legacy_litellm, "id", _FakeLlmRequest(), delta)
        telemetry.trace_call_llm(legacy_litellm, "id", _FakeLlmRequest(), response)
    assert span.attributes["gen_ai.completion.0.content"] == "a"
    assert span.attributes["gen_ai.completion.1.content"] == "b"


def test_legacy_litellm_skips_model_lookup_without_a_traceable_final(
    legacy_litellm, monkeypatch
):
    lookups = []

    class Agent(_FakeAgent):
        @property
        def canonical_model(self):
            lookups.append(True)
            raise RuntimeError("model unavailable")

    legacy_litellm.agent = Agent()
    content = types.ModelContent(
        parts=[types.Part(thought=True, text=t) for t in ("a", "b")]
    )
    with _start_test_span("call_llm") as span:
        for response in (
            LlmResponse(content=content, partial=True),
            LlmResponse(content=content, partial=False, interrupted=True),
        ):
            telemetry.trace_call_llm(legacy_litellm, "id", _FakeLlmRequest(), response)
        assert "gen_ai.choice" not in _event_names(span)
        # Callback short circuits can omit the partial flag.
        telemetry.trace_call_llm(
            legacy_litellm, "id", _FakeLlmRequest(), LlmResponse(content=content)
        )
        assert span.attributes["gen_ai.completion.0.content"] == "a"

    final = LlmResponse(content=content, partial=False)
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "false")
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(legacy_litellm, "id", _FakeLlmRequest(), final)
        assert "gen_ai.choice" not in _event_names(span)
    assert not lookups

    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    with _start_test_span("call_llm") as span:
        delta = LlmResponse(partial=True, content=content)
        telemetry.trace_call_llm(legacy_litellm, "id", _FakeLlmRequest(), delta)
        telemetry.trace_call_llm(legacy_litellm, "id", _FakeLlmRequest(), final)
        assert lookups
        assert span.attributes["gen_ai.completion.0.content"] == "a"
        assert span.attributes["gen_ai.completion.1.content"] == "b"


def test_stream_records_parallel_tool_calls_in_one_choice_and_replays_them(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    context = _FakeInvocationContext()
    request = _FakeLlmRequest()
    calls = [
        types.FunctionCall(id="a", name="weather", args={"place": "Tokyo"}),
        types.FunctionCall(id="b", name="time", args={}),
    ]
    parts = [types.Part(function_call=call) for call in calls]
    with _start_test_span("call_llm") as span:
        for part in parts:
            response = LlmResponse(
                partial=True, content=types.ModelContent(parts=[part])
            )
            telemetry.trace_call_llm(context, "event-id", request, response)
        final = LlmResponse(
            partial=False,
            content=types.ModelContent(parts=[types.Part(text="Checking"), *parts]),
        )
        telemetry.trace_call_llm(context, "event-id", request, final)

        (choice,) = [event for event in span.events if event.name == "gen_ai.choice"]
        assert choice.attributes["message.parts.0.text"] == "Checking"
        for index, call in enumerate(calls):
            prefix = f"message.tool_calls.{index}"
            assert choice.attributes[f"{prefix}.id"] == call.id
            assert choice.attributes[f"{prefix}.type"] == "function"
            assert choice.attributes[f"{prefix}.function.name"] == call.name
            assert (
                json.loads(choice.attributes[f"{prefix}.function.arguments"])
                == call.args
            )

    # The next request replays the previous assistant turn and both tool results.
    results = types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=call.id, name=call.name, response={"result": "ok"}
                )
            )
            for call in calls
        ],
    )
    request.contents = [*request.contents, final.content, results]
    with _start_test_span("call_llm") as next_span:
        reply = LlmResponse(content=types.ModelContent(parts=["done"]))
        telemetry.trace_call_llm(context, "next-id", request, reply)

    (history,) = [e for e in next_span.events if e.name == "gen_ai.assistant.message"]
    assert dict(history.attributes) == {
        key.removeprefix("message."): value for key, value in choice.attributes.items()
    }
    assert [
        e.attributes["id"] for e in next_span.events if e.name == "gen_ai.tool.message"
    ] == ["a", "b"]


def test_parallel_tool_calls_keep_legacy_missing_ids(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    names = ["weather", "time"]
    content = types.ModelContent(
        parts=[types.Part.from_function_call(name=name, args={}) for name in names]
    )
    request = _FakeLlmRequest()
    request.contents = [content]
    response = LlmResponse(partial=False, content=content)
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(_FakeInvocationContext(), "id", request, response)

    (choice,) = [e for e in span.events if e.name == "gen_ai.choice"]
    (history,) = [e for e in span.events if e.name == "gen_ai.assistant.message"]
    # Keep the exact legacy wire values, including the placeholder spelling.
    placeholder = "<unkown_function_call_id>"
    for index, name in enumerate(names):
        key = f"tool_calls.{index}"
        assert choice.attributes[f"message.{key}.id"] == placeholder
        assert history.attributes[f"{key}.id"] == "None"
        assert history.attributes[f"{key}.function.name"] == name
        for field in ("prompt", "completion"):
            assert (
                span.attributes[f"gen_ai.{field}.{index}.tool_calls.0.id"]
                == placeholder
            )
        assert content.parts[index].function_call.id is None


@pytest.mark.parametrize(
    "response",
    [
        LlmResponse(partial=True, content=types.ModelContent(parts=["unfinished"])),
        LlmResponse(interrupted=True, content=types.ModelContent(parts=["unfinished"])),
        LlmResponse(partial=False),
        LlmResponse(error_code="unavailable", content=types.Content(parts=[])),
        LlmResponse(content=types.ModelContent(parts=[types.Part(text="")])),
        LlmResponse(
            error_code="unavailable", content=types.Content(parts=[types.Part()])
        ),
    ],
    ids=["partial", "interrupted", "usage-only", "error", "empty-text", "empty-part"],
)
def test_incomplete_or_empty_response_keeps_input_and_usage(monkeypatch, response):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    response.usage_metadata = types.GenerateContentResponseUsageMetadata(
        total_token_count=5
    )
    with _start_test_span("call_llm") as span:
        telemetry.trace_call_llm(
            _FakeInvocationContext(), "event-id", _FakeLlmRequest(), response
        )
        assert span.attributes["gen_ai.usage.total_tokens"] == 5
        assert span.attributes["gen_ai.prompt.0.content"] == "user secret"
        assert _event_count(span, "gen_ai.user.message") == 1
        assert "gen_ai.choice" not in _event_names(span)
        assert not any(k.startswith("gen_ai.completion.") for k in span.attributes)


def test_empty_or_interrupted_response_preserves_parent_tool_call(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_OPENTELEMETRY_TRACE_CONTENT", "true")
    tool = types.Part.from_function_call(name="lookup", args={"key": "a"})
    with _start_test_span("invoke_agent") as span:
        telemetry._set_agent_output_attribute(
            span, LlmResponse(content=types.ModelContent(parts=[tool]))
        )
        previous = span.attributes["gen_ai.output"]
        assert json.loads(previous)["parts"][0]["function_call"]["name"] == "lookup"
        empty_parts = [
            types.Part(text=""),
            types.Part(text="", part_metadata={}),
            types.Part(thought=True, thought_signature=b"signature"),
        ]
        for response in (
            LlmResponse(partial=True, content=types.ModelContent(parts=["working"])),
            LlmResponse(interrupted=True, content=types.ModelContent(parts=["cut"])),
            LlmResponse(content=types.ModelContent(parts=empty_parts)),
        ):
            telemetry._set_agent_output_attribute(span, response)
            assert span.attributes["gen_ai.output"] == previous
            assert "gen_ai.choice" not in _event_names(span)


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
