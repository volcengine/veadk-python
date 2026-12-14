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

"""Shared ADK content projection for model and agent telemetry."""

from typing import Any
from urllib.parse import urlsplit

from google.genai import types


def _reference(uri: str) -> str | None:
    """Exclude embedded data, user information and signed query parameters."""
    try:
        parsed = urlsplit(uri)
    except ValueError:
        return None
    if parsed.scheme in {"data", "blob"}:
        return None
    host = parsed.netloc.rsplit("@", 1)[-1]
    return parsed._replace(netloc=host, query="", fragment="").geturl() or None


def _media_part(data: types.FileData | types.Blob) -> dict[str, Any]:
    mime_type = getattr(data, "mime_type", None) or ""
    media_type = mime_type.partition("/")[0].lower()
    modality = (
        media_type
        if media_type in {"image", "audio", "video"}
        else (
            "document"
            if mime_type == "application/pdf" or media_type == "text"
            else "other"
        )
    )
    fields: dict[str, Any] = {"modality": modality}
    if mime_type:
        fields["mime_type"] = mime_type
    uri = getattr(data, "file_uri", None)
    # Some adapters store a remote image reference in the blob's display name.
    name = getattr(data, "display_name", None)
    if (
        not uri
        and name
        and name.startswith(
            ("https://", "http://", "tos://", "gs://", "s3://", "file_id://")
        )
    ):
        uri = name
    if uri and (reference := _reference(uri)):
        return {"type": "uri", "uri": reference, **fields}
    payload = getattr(data, "data", None)
    if isinstance(payload, bytes):
        fields["byte_size"] = len(payload)
    return {"type": "blob", **fields}


def content_part(part: types.Part | str) -> dict[str, Any] | None:
    """Return traceable text or media without serializing the entire ADK part."""
    text = part if isinstance(part, str) else getattr(part, "text", None)
    if text:
        kind = "reasoning" if getattr(part, "thought", False) else "text"
        return {"type": kind, "content": text}
    data = getattr(part, "file_data", None) or getattr(part, "inline_data", None)
    return _media_part(data) if data is not None else None


def event_fields(prefix: str, part: dict[str, Any]) -> dict[str, Any]:
    """Flatten a part for legacy OpenTelemetry events."""
    return {
        f"{prefix}.{'text' if key == 'content' else key}": value
        for key, value in part.items()
    }
