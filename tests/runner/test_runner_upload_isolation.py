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

import asyncio
from types import MethodType, SimpleNamespace

import pytest
from google.adk.agents import RunConfig
from google.genai import types

from veadk import runner as runner_module


class _FakeProcessor:
    def process_run(self, runner, message):
        def decorator(func):
            return func

        return decorator


def _inline_image_content(tag: bytes) -> types.Content:
    return types.Content(
        role="user",
        parts=[
            types.Part(
                inline_data=types.Blob(data=tag, mime_type="image/png"),
            )
        ],
    )


def _make_runner(
    *,
    upload_inline_data_to_tos: bool = False,
    uploads: list[tuple[str, bytes]],
    on_run_async,
):
    runner = object.__new__(runner_module.Runner)
    runner.agent = SimpleNamespace(skills=[])
    runner.short_term_memory = None
    runner.app_name = "test-app"
    runner.user_id = "test-user"
    runner.upload_inline_data_to_tos = upload_inline_data_to_tos
    runner.run_processor = _FakeProcessor()
    runner._print_trace_id = lambda: None
    runner.save_tracing_file = lambda session_id: ""

    async def fake_upload(part, app_name, user_id, session_id):
        uploads.append((session_id, part.inline_data.data))

    async def base_run_async(*, user_id, session_id, new_message, **kwargs):
        async for event in on_run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=new_message,
            **kwargs,
        ):
            yield event

    intercepted = runner_module.intercept_new_message(fake_upload)(base_run_async)

    def bound_run_async(self, *args, **kwargs):
        return intercepted(self, *args, **kwargs)

    runner.run_async = MethodType(bound_run_async, runner)
    return runner


@pytest.mark.asyncio
async def test_concurrent_runs_do_not_leak_upload_flag_across_requests(monkeypatch):
    uploads: list[tuple[str, bytes]] = []
    req_a_entered = asyncio.Event()
    release_req_a = asyncio.Event()

    async def on_run_async(*, user_id, session_id, new_message, **kwargs):
        if session_id == "sess-a":
            req_a_entered.set()
            await release_req_a.wait()
        return
        yield

    monkeypatch.setattr(
        runner_module,
        "_convert_messages",
        lambda messages, *args, **kwargs: (
            messages if isinstance(messages, list) else [messages]
        ),
    )

    runner = _make_runner(
        upload_inline_data_to_tos=False,
        uploads=uploads,
        on_run_async=on_run_async,
    )

    task_a = asyncio.create_task(
        runner.run(
            _inline_image_content(b"img-a"),
            session_id="sess-a",
            run_config=RunConfig(),
            upload_inline_data_to_tos=True,
        )
    )
    await req_a_entered.wait()

    # While request A (upload=True) is in flight, request B (upload=False) runs.
    await runner.run(
        _inline_image_content(b"img-b"),
        session_id="sess-b",
        run_config=RunConfig(),
        upload_inline_data_to_tos=False,
    )

    release_req_a.set()
    await task_a

    assert uploads == [("sess-a", b"img-a")]
    assert runner.upload_inline_data_to_tos is False


@pytest.mark.asyncio
async def test_overlapping_true_runs_do_not_drop_uploads_or_corrupt_flag(monkeypatch):
    """Overlapping upload=True runs must not clobber each other or leave flag True."""
    uploads: list[tuple[str, bytes]] = []
    req_a_entered = asyncio.Event()
    req_b_turn1_entered = asyncio.Event()
    release_req_a = asyncio.Event()
    req_a_done = asyncio.Event()
    req_b_turns = 0

    async def on_run_async(*, user_id, session_id, new_message, **kwargs):
        nonlocal req_b_turns
        if session_id == "sess-a":
            req_a_entered.set()
            await release_req_a.wait()
        elif session_id == "sess-b":
            req_b_turns += 1
            if req_b_turns == 1:
                req_b_turn1_entered.set()
                await req_a_done.wait()
        return
        yield

    monkeypatch.setattr(
        runner_module,
        "_convert_messages",
        lambda messages, *args, **kwargs: (
            messages if isinstance(messages, list) else [messages]
        ),
    )

    runner = _make_runner(
        upload_inline_data_to_tos=False,
        uploads=uploads,
        on_run_async=on_run_async,
    )

    # 1. Request A enters first (with upload=True).
    task_a = asyncio.create_task(
        runner.run(
            _inline_image_content(b"a-1"),
            session_id="sess-a",
            run_config=RunConfig(),
            upload_inline_data_to_tos=True,
        )
    )
    await req_a_entered.wait()

    # 2. Request B enters while A is in flight (also upload=True, 2 turns).
    task_b = asyncio.create_task(
        runner.run(
            [_inline_image_content(b"b-1"), _inline_image_content(b"b-2")],
            session_id="sess-b",
            run_config=RunConfig(),
            upload_inline_data_to_tos=True,
        )
    )
    await req_b_turn1_entered.wait()

    # 3. Request A finishes before Request B starts turn 2.
    release_req_a.set()
    await task_a
    req_a_done.set()

    # 4. Request B runs turn 2 and finishes.
    await task_b

    assert ("sess-a", b"a-1") in uploads
    assert ("sess-b", b"b-1") in uploads
    assert ("sess-b", b"b-2") in uploads
    assert runner.upload_inline_data_to_tos is False


@pytest.mark.asyncio
async def test_upload_flag_not_leaked_after_exception(monkeypatch):
    uploads: list[tuple[str, bytes]] = []

    async def on_run_async(*, user_id, session_id, new_message, **kwargs):
        if session_id == "sess-fail":
            raise RuntimeError("boom")
        return
        yield

    monkeypatch.setattr(
        runner_module,
        "_convert_messages",
        lambda messages, *args, **kwargs: (
            messages if isinstance(messages, list) else [messages]
        ),
    )

    runner = _make_runner(
        upload_inline_data_to_tos=False,
        uploads=uploads,
        on_run_async=on_run_async,
    )

    with pytest.raises(RuntimeError, match="boom"):
        await runner.run(
            _inline_image_content(b"img-fail"),
            session_id="sess-fail",
            run_config=RunConfig(),
            upload_inline_data_to_tos=True,
        )

    await runner.run(
        _inline_image_content(b"img-after"),
        session_id="sess-after",
        run_config=RunConfig(),
        upload_inline_data_to_tos=False,
    )
    assert uploads == [("sess-fail", b"img-fail")]
    assert runner.upload_inline_data_to_tos is False


@pytest.mark.asyncio
async def test_upload_flag_not_leaked_after_cancellation(monkeypatch):
    uploads: list[tuple[str, bytes]] = []
    entered = asyncio.Event()

    async def on_run_async(*, user_id, session_id, new_message, **kwargs):
        if session_id == "sess-cancel":
            entered.set()
            await asyncio.Future()
        return
        yield

    monkeypatch.setattr(
        runner_module,
        "_convert_messages",
        lambda messages, *args, **kwargs: (
            messages if isinstance(messages, list) else [messages]
        ),
    )

    runner = _make_runner(
        upload_inline_data_to_tos=False,
        uploads=uploads,
        on_run_async=on_run_async,
    )

    task = asyncio.create_task(
        runner.run(
            _inline_image_content(b"img-cancel"),
            session_id="sess-cancel",
            run_config=RunConfig(),
            upload_inline_data_to_tos=True,
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await runner.run(
        _inline_image_content(b"img-after"),
        session_id="sess-after",
        run_config=RunConfig(),
        upload_inline_data_to_tos=False,
    )
    assert uploads == [("sess-cancel", b"img-cancel")]
    assert runner.upload_inline_data_to_tos is False


@pytest.mark.asyncio
async def test_nested_different_runner_does_not_inherit_upload_override(monkeypatch):
    uploads: list[tuple[str, bytes]] = []

    monkeypatch.setattr(
        runner_module,
        "_convert_messages",
        lambda messages, *args, **kwargs: (
            messages if isinstance(messages, list) else [messages]
        ),
    )

    async def inner_run_async(*, user_id, session_id, new_message, **kwargs):
        return
        yield

    inner_runner = _make_runner(
        upload_inline_data_to_tos=False,
        uploads=uploads,
        on_run_async=inner_run_async,
    )

    async def outer_run_async(*, user_id, session_id, new_message, **kwargs):
        await inner_runner.run(
            _inline_image_content(b"inner-img"),
            session_id="sess-inner",
            run_config=RunConfig(),
            upload_inline_data_to_tos=False,
        )
        return
        yield

    outer_runner = _make_runner(
        upload_inline_data_to_tos=False,
        uploads=uploads,
        on_run_async=outer_run_async,
    )

    await outer_runner.run(
        _inline_image_content(b"outer-img"),
        session_id="sess-outer",
        run_config=RunConfig(),
        upload_inline_data_to_tos=True,
    )

    assert uploads == [("sess-outer", b"outer-img")]
    assert outer_runner.upload_inline_data_to_tos is False
    assert inner_runner.upload_inline_data_to_tos is False


@pytest.mark.asyncio
async def test_global_upload_flag_preserved_when_per_run_is_false(monkeypatch):
    uploads: list[tuple[str, bytes]] = []

    async def on_run_async(*, user_id, session_id, new_message, **kwargs):
        return
        yield

    monkeypatch.setattr(
        runner_module,
        "_convert_messages",
        lambda messages, *args, **kwargs: (
            messages if isinstance(messages, list) else [messages]
        ),
    )

    runner = _make_runner(
        upload_inline_data_to_tos=True,
        uploads=uploads,
        on_run_async=on_run_async,
    )

    await runner.run(
        _inline_image_content(b"global-img"),
        session_id="sess-global",
        run_config=RunConfig(),
        upload_inline_data_to_tos=False,
    )

    assert uploads == [("sess-global", b"global-img")]
    assert runner.upload_inline_data_to_tos is True
