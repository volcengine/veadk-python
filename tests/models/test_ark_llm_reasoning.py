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

from types import SimpleNamespace

import pytest
from volcenginesdkarkruntime.types.responses import (
    ResponseCreatedEvent,
    ResponseFunctionToolCall,
    ResponseReasoningItem,
    ResponseReasoningSummaryTextDeltaEvent,
)

from veadk.models.ark_llm import event_to_generate_content_response


@pytest.mark.parametrize(
    "event",
    [
        ResponseReasoningSummaryTextDeltaEvent(
            type="response.reasoning_summary_text.delta",
            delta=" step",
            item_id="item",
            output_index=0,
            summary_index=0,
        ),
        # Older Ark SDKs deserialize unknown event types into ResponseCreatedEvent.
        ResponseCreatedEvent.model_construct(
            type="response.reasoning_text.delta", delta=" step"
        ),
    ],
)
def test_reasoning_delta_preserves_text(event):
    response = event_to_generate_content_response(event, is_partial=True)
    assert response.partial
    (part,) = response.content.parts
    assert part.thought and part.text == " step"


@pytest.mark.parametrize("delta", ["", None])
def test_empty_reasoning_delta_is_ignored(delta):
    event = SimpleNamespace(type="response.reasoning_summary_text.delta", delta=delta)
    assert event_to_generate_content_response(event, is_partial=True) is None


@pytest.mark.parametrize(
    ("summary", "texts", "expected"),
    [
        ("summary", ["full"], "summary"),
        ("", ["first", "second"], "first\nsecond"),
        (None, ["full"], "full"),
        (None, [], None),
    ],
)
def test_reasoning_item_with_tool_call(summary, texts, expected):
    reasoning = ResponseReasoningItem.model_construct(
        id="item",
        type="reasoning",
        summary=[SimpleNamespace(text=summary)] if summary is not None else [],
        content=[
            {"type": "other", "text": "ignore"},
            *[{"type": "reasoning_text", "text": text} for text in texts],
        ],
    )
    tool = ResponseFunctionToolCall.model_construct(
        type="function_call", call_id="call", name="lookup", arguments="{}"
    )
    response = event_to_generate_content_response(
        SimpleNamespace(output=[reasoning, tool])
    )
    *thoughts, call = response.content.parts
    assert [part.text for part in thoughts] == ([expected] if expected else [])
    assert all(part.thought for part in thoughts)
    assert call.function_call.name == "lookup"
    assert call.function_call.id == "call"
