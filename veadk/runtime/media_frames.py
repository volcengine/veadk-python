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

"""Present temporal media as ordered images to image-only runtime protocols."""

from __future__ import annotations

from io import BytesIO

from PIL import Image

_VIDEO_FORMATS = {
    "video/mp4": "mov",
    "video/quicktime": "mov",
    "video/webm": "matroska",
}
_FRAME_LIMIT = 8


def is_video_input(mime_type: str) -> bool:
    return mime_type.lower() in _VIDEO_FORMATS


def _indices(count: int) -> set[int]:
    if count <= _FRAME_LIMIT:
        return set(range(count))
    return {round(i * (count - 1) / (_FRAME_LIMIT - 1)) for i in range(_FRAME_LIMIT)}


def _append_frame(frames: list[bytes], image: Image.Image) -> None:
    image.thumbnail((1280, 1280))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    png = buffer.getvalue()
    if not frames or frames[-1] != png:
        frames.append(png)


def sampled_frames(data: bytes, mime_type: str) -> list[bytes] | None:
    """Return visual samples including the first and last frame, or None for stills."""
    mime_type = mime_type.lower()
    frames: list[bytes] = []
    if mime_type == "image/gif":
        with Image.open(BytesIO(data)) as image:
            if not image.is_animated:
                return None
            for index in sorted(_indices(image.n_frames)):
                image.seek(index)
                _append_frame(frames, image.convert("RGBA"))
        return frames
    if not is_video_input(mime_type):
        return None

    try:
        import av
    except ModuleNotFoundError as exc:
        if exc.name != "av":
            raise
        raise ImportError(
            'Video input requires PyAV. Install "veadk-python[piagent]" '
            'or "veadk-python[codex]".'
        ) from exc

    def open_video():
        # The input is an in-memory upload. MOV external data references stay disabled.
        return av.open(
            BytesIO(data),
            format=_VIDEO_FORMATS[mime_type],
            options={"protocol_whitelist": "pipe"},
        )

    with open_video() as container:
        if not container.streams.video:
            raise ValueError("Video attachment contains no video stream")
        count = container.streams.video[0].frames
        if not count:
            # WebM frequently omits the frame count. Count without retaining decoded frames.
            count = sum(1 for _ in container.decode(video=0))
    indices = _indices(count)
    with open_video() as container:
        last = None
        last_index = -1
        for last_index, last in enumerate(container.decode(video=0)):
            if last_index in indices:
                _append_frame(frames, last.to_image())
        if last is None:
            raise ValueError("Video attachment contains no decodable frames")
        if last_index not in indices:
            # A container can under-report its frame count. Reserve the last slot.
            if len(frames) == _FRAME_LIMIT:
                frames.pop()
            _append_frame(frames, last.to_image())
    return frames
