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

import json

from veadk.runtime.piagent.tool_runtime import _tool_result_to_pi_result
from veadk.runtime.piagent.tools_bridge import (
    MAX_TOOL_RESULT_BYTES,
    _coerce_tool_result,
)


def _json_bytes(value: object) -> int:
    return len(
        json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def test_string_tool_result_truncates_by_utf8_bytes():
    result = _coerce_tool_result("汉" * 20_000)

    assert isinstance(result, str)
    assert len(result.encode("utf-8")) <= MAX_TOOL_RESULT_BYTES
    assert result.endswith("\n...[truncated]")
    result.encode("utf-8").decode("utf-8")


def test_structured_tool_result_is_bounded_for_pi():
    value = {
        "results": ["汉" * 20_000],
        "summary": "x" * 50_000,
    }

    result = _tool_result_to_pi_result(value)

    assert _json_bytes(result) <= MAX_TOOL_RESULT_BYTES
    assert result["isError"] is False
    assert isinstance(result["content"][0]["text"], str)


def test_pi_shaped_tool_result_is_bounded_and_preserves_error_flag():
    value = {
        "content": [{"type": "text", "text": "汉" * 20_000}],
        "structuredContent": {"items": ["x" * 20_000]},
        "isError": True,
    }

    result = _tool_result_to_pi_result(value)

    assert _json_bytes(result) <= MAX_TOOL_RESULT_BYTES
    assert result["isError"] is True


def test_small_tool_result_is_unchanged():
    value = {"weather": "sunny in Beijing"}

    result = _tool_result_to_pi_result(value)

    assert result == {
        "content": [{"type": "text", "text": '{"weather": "sunny in Beijing"}'}],
        "structuredContent": {"weather": "sunny in Beijing"},
        "details": {},
        "isError": False,
    }
