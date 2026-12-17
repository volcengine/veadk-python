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

import importlib

from google.adk.agents.llm_agent import ToolUnion

from veadk.tools.demo_tools import get_city_weather, get_location_weather

# Common built-in tools addressable by name, for dynamic mounting (e.g. a
# harness spec listing tool names). Values are "module:attr" import paths so
# importing this package does NOT eagerly pull each tool's dependencies. They
# are resolved lazily on first use via get_builtin_tool().
_BUILTIN_TOOLS: dict[str, str] = {
    # Web
    "web_search": "veadk.tools.builtin_tools.web_search:web_search",
    "context_search": "veadk.tools.builtin_tools.context_search:context_search",
    "web_fetch": "veadk.tools.builtin_tools.web_fetch:web_fetch",
    "parallel_web_search": "veadk.tools.builtin_tools.parallel_web_search:parallel_web_search",
    "vesearch": "veadk.tools.builtin_tools.vesearch:vesearch",
    "link_reader": "veadk.tools.builtin_tools.link_reader:link_reader",
    "http_request": "veadk.tools.builtin_tools.http_request:http_request",
    # Code
    "run_code": "veadk.tools.builtin_tools.run_code:run_code",
    "coding": "veadk.tools.builtin_tools.coding:coding",
    # Image / video / speech
    "image_generate": "veadk.tools.builtin_tools.image_generate:image_generate",
    "image_edit": "veadk.tools.builtin_tools.image_edit:image_edit",
    "image_transform": "veadk.tools.builtin_tools.image_transform:image_transform",
    "image_understand": "veadk.tools.builtin_tools.image_understand:image_understand",
    "ocr": "veadk.tools.builtin_tools.ocr:ocr",
    "video_generate": "veadk.tools.builtin_tools.video_generate:video_generate",
    "video_task_query": "veadk.tools.builtin_tools.video_generate:video_task_query",
    "ppt_generate": "veadk.tools.builtin_tools.ppt_generate:ppt_generate",
    "text_to_speech": "veadk.tools.builtin_tools.tts:text_to_speech",
    "speech_to_text": "veadk.tools.builtin_tools.speech_to_text:speech_to_text",
    # Documents and office
    "document_parse": "veadk.tools.builtin_tools.document_parse:document_parse",
    "doc_generate": "veadk.tools.builtin_tools.doc_generate:doc_generate",
    "mindmap_generate": "veadk.tools.builtin_tools.mindmap_generate:mindmap_generate",
    "qrcode_generate": "veadk.tools.builtin_tools.qrcode_generate:qrcode_generate",
    # Utility
    "calculator": "veadk.tools.builtin_tools.calculator:calculator",
    "datetime": "veadk.tools.builtin_tools.datetime_tool:datetime",
    # Demo / example tools
    "get_city_weather": "veadk.tools.demo_tools:get_city_weather",
    "get_location_weather": "veadk.tools.demo_tools:get_location_weather",
}


def list_builtin_tools() -> list[str]:
    """Names of the built-in tools that can be referenced by name."""
    return sorted(_BUILTIN_TOOLS)


def get_builtin_tool(name: str) -> ToolUnion:
    """Resolve a built-in tool by name to its callable.

    Raises:
        KeyError: if ``name`` is not a known built-in tool.
    """
    if name not in _BUILTIN_TOOLS:
        raise KeyError(
            f"Unknown built-in tool '{name}'. "
            f"Available: {', '.join(list_builtin_tools())}"
        )
    module_path, attr = _BUILTIN_TOOLS[name].split(":")
    module = importlib.import_module(module_path)
    return getattr(module, attr)


__all__ = [
    "get_city_weather",
    "get_location_weather",
    "get_builtin_tool",
    "list_builtin_tools",
]
