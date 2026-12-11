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

"""What a stored thread record keeps of a Codex rollout.

Codex writes a UI event record (``event_msg`` / ``item_completed``) after
almost every item of a thread's rollout. Such a record only tells a front end
what to display: it carries a copy of the item, and nothing reads it when the
thread is resumed. The runtime leaves these records out of the rollout it
saves; everything else is stored byte for byte.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "differential"))

import fake_codex_sdk  # noqa: E402
import test_codex_turn_contract as tc  # noqa: E402
from veadk.runtime.codex.rollout_io import drop_ui_event_records  # noqa: E402


def _line(kind: str, payload: Any, **extra: Any) -> bytes:
    record = {"timestamp": "2026-12-10T10:00:00.000Z", "type": kind, "payload": payload}
    record.update(extra)
    return json.dumps(record).encode("utf-8")


def _is_ui_event(line: bytes) -> bool:
    try:
        record = json.loads(line)
    except ValueError:
        return False
    payload = record.get("payload") or {}
    return record.get("type") == "event_msg" and payload.get("type") == "item_completed"


def _kinds(data: bytes) -> list[str]:
    """The record types of a rollout, one per line; ``?`` for unparsable lines."""
    kinds = []
    for line in data.splitlines():
        try:
            kinds.append(json.loads(line)["type"])
        except (ValueError, KeyError, TypeError):
            kinds.append("?")
    return kinds


# Everything a real rollout holds except the UI event records.
_MESSAGE = {
    "type": "message",
    "role": "user",
    "content": [{"type": "input_text", "text": "hi"}],
}
_KEPT = [
    _line("session_meta", {"id": "thread-1", "cwd": "/workspace"}),
    _line("response_item", _MESSAGE),
    _line(
        "event_msg",
        {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 3}}},
    ),
    _line("token_usage_record", {"usage": {"input_tokens": 3}}),
    _line(
        "response_item",
        {"type": "function_call", "name": "exec_command", "arguments": "{}"},
    ),
    _line("response_item", {"type": "function_call_output", "output": "ok"}),
    _line("turn_context", {"cwd": "/workspace", "model": "m"}),
    _line("compacted", {"message": "summary"}),
    _line("event_msg", {"type": "agent_message", "message": "done"}),
    _line("task_started", {"turn_id": "t1"}),
]


def _ui_event(item: dict | None = None) -> bytes:
    return _line(
        "event_msg", {"type": "item_completed", "item": item or {"id": "item_1"}}
    )


def test_ui_event_records_are_removed_and_everything_else_is_untouched() -> None:
    rollout = (
        b"\n".join(
            [
                _KEPT[0],
                _ui_event(_MESSAGE),  # a copy of the message that follows it
                _KEPT[1],
                _ui_event({"type": "reasoning", "text": "..."}),
                _KEPT[2],
                _ui_event(),
                _KEPT[3],
                _KEPT[4],
                _ui_event(
                    {"type": "command_execution", "aggregated_output": "x" * 1000}
                ),
                _KEPT[5],
                _ui_event(),
                _KEPT[6],
                _KEPT[7],
                _ui_event(),
                _KEPT[8],
                _KEPT[9],
            ]
        )
        + b"\n"
    )

    trimmed = drop_ui_event_records(rollout)

    assert trimmed == b"\n".join(_KEPT) + b"\n"


def test_line_endings_are_preserved() -> None:
    assert drop_ui_event_records(b"") == b""
    assert drop_ui_event_records(b"\n") == b"\n"
    assert drop_ui_event_records(_ui_event()) == b""
    assert drop_ui_event_records(_KEPT[1]) == _KEPT[1]  # no final newline
    assert drop_ui_event_records(_ui_event() + b"\n" + _KEPT[1]) == _KEPT[1]
    assert drop_ui_event_records(_KEPT[1] + b"\n" + _ui_event()) == _KEPT[1]
    assert drop_ui_event_records(_ui_event() + b"\r\n" + _KEPT[1]) == _KEPT[1]


def test_a_rollout_without_ui_event_records_comes_back_unchanged() -> None:
    rollout = b"\n".join(_KEPT) + b"\n"

    assert drop_ui_event_records(rollout) == rollout


def test_blank_lines_are_kept() -> None:
    assert drop_ui_event_records(b"\n" + _ui_event() + b"\n\n") == b"\n\n"


@pytest.mark.parametrize(
    "line",
    [
        # A line that only quotes the markers is not a UI event record.
        _line(
            "response_item",
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": '{"type":"event_msg","payload":{"type":"item_completed"}}',
                    }
                ],
            },
        ),
        _line(
            "response_item",
            {"type": "function_call_output", "output": "event_msg item_completed"},
        ),
        # The two halves of a UI event record, in records of other kinds.
        _line("event_msg", {"type": "agent_message", "message": "item_completed"}),
        _line("item_completed", {"type": "event_msg"}),
        # The payload of a UI event record inside a record of another kind.
        _line("response_item", {"type": "item_completed", "content": "event_msg"}),
        _line("turn_context", {"type": "item_completed", "model": "event_msg"}),
        _line("event_msg", {"type": "item_completedly_different"}),
        # Not a JSON object, or not JSON the runtime can read.
        b'["event_msg", "item_completed"]',
        b'{"type":"event_msg","payload":{"type":"item_completed"',  # torn write
        b'{"type":"event_msg","payload":{"type":"item_completed"}}\xff',
        b"\xff\xfeevent_msg item_completed",
        "event_msg item_completed".encode("utf-16"),
    ],
)
def test_anything_that_might_not_be_a_ui_event_record_is_kept(line: bytes) -> None:
    assert drop_ui_event_records(line) == line


def test_nested_payloads_do_not_confuse_the_check() -> None:
    """Only the record's own type and its payload's type decide."""
    inner = _ui_event(
        {
            "type": "message",
            "content": [{"type": "event_msg", "payload": {"type": "item_completed"}}],
        }
    )
    outer = _line(
        "response_item", {"type": "function_call_output", "output": inner.decode()}
    )

    assert drop_ui_event_records(outer) == outer
    assert drop_ui_event_records(inner) == b""


@pytest.mark.asyncio
async def test_only_the_lines_that_are_ui_event_records_are_dropped_from_a_mixed_rollout() -> (
    None
):
    mixed = b"\n".join(
        [_KEPT[0], _ui_event(), _KEPT[1], b"not json at all", _ui_event()]
    )

    trimmed = drop_ui_event_records(mixed)

    assert _kinds(trimmed) == ["session_meta", "response_item", "?"]


# ---------------------------------------------------------------------------
# through the runtime
# ---------------------------------------------------------------------------


@pytest.fixture
def ui_event_writing_codex(monkeypatch):
    """A direct-transport Codex whose rollouts carry UI event records.

    Real Codex writes one after almost every item it persists; the offline
    double does not, so its thread is taught to here.
    """
    fake_codex_sdk.install_openai_codex_stub()
    original_persist = fake_codex_sdk._DirectThread.persist
    written: list[int] = []

    def persist_with_ui_events(self: Any, turn_status: Any = None) -> None:
        first_new = self._persisted
        original_persist(self, turn_status)
        if not self._rollout_writable():
            return
        with self._open_rollout() as handle:
            for item in self.history[first_new : self._persisted]:
                handle.write(
                    json.dumps(
                        {
                            "timestamp": "2026-12-10T10:00:00.000Z",
                            "type": "event_msg",
                            "payload": {"type": "item_completed", "item": item},
                        }
                    )
                )
                handle.write("\n")
                written.append(1)

    monkeypatch.setattr(fake_codex_sdk._DirectThread, "persist", persist_with_ui_events)
    return written


@pytest.mark.asyncio
async def test_a_saved_thread_record_holds_no_ui_event_records(
    monkeypatch, ui_event_writing_codex
) -> None:
    """What the store receives is the rollout minus its UI event records."""
    from veadk.runtime.codex import runtime as runtime_module
    from veadk.runtime.codex.mcp_bridge import shutdown_bridge
    from veadk.runtime.codex.thread_store import InMemoryThreadStore

    class _RecordingStore(InMemoryThreadStore):
        saved: list[bytes] = []

        async def save(self, key, thread_id, rollout, instruction_hash, **kwargs):
            type(self).saved.append(rollout.data)
            return await super().save(
                key, thread_id, rollout, instruction_hash, **kwargs
            )

    exported: list[bytes] = []
    original_export = runtime_module.export_rollout

    def recording_export(codex_home: str, thread_id: str):
        rollout = original_export(codex_home, thread_id)
        if rollout is not None:
            exported.append(rollout.data)
        return rollout

    monkeypatch.setattr(runtime_module, "export_rollout", recording_export)
    store = _RecordingStore()
    send, _backend, codex_class, _ = await tc._direct_session(monkeypatch, ())
    tc._use_thread_store(monkeypatch, store)
    try:
        assert await send("hello") is None
    finally:
        await shutdown_bridge()

    (live,) = exported
    (stored,) = _RecordingStore.saved
    assert ui_event_writing_codex, "the double wrote no UI event records"
    assert b"item_completed" in live
    assert b"item_completed" not in stored
    # Everything else is exactly what Codex wrote.
    assert stored == b"\n".join(
        line for line in live.split(b"\n") if not _is_ui_event(line)
    )
    assert len(codex_class.instances[0].threads[0].history) == _kinds(stored).count(
        "response_item"
    )


@pytest.mark.asyncio
async def test_the_next_turn_resumes_from_the_record_without_ui_event_records(
    monkeypatch, ui_event_writing_codex
) -> None:
    from veadk.runtime.codex.mcp_bridge import shutdown_bridge
    from veadk.runtime.codex.thread_store import InMemoryThreadStore

    store = InMemoryThreadStore()
    send, _backend, codex_class, _ = await tc._direct_session(
        monkeypatch,
        (
            tc.Round(text="first answer", usage=(1, 1)),
            tc.Round(text="second answer", usage=(1, 1)),
        ),
    )
    tc._use_thread_store(monkeypatch, store)
    try:
        assert await send("hello") is None
        (record,) = [await store.load(key) for key in list(store._records)]
        assert b"item_completed" not in record.rollout.data
        assert await send("again") is None
    finally:
        await shutdown_bridge()

    # The second turn resumed the thread; the history it resumed is complete.
    assert tc._starts_and_resumes(codex_class) == [(1, 0), (0, 1)]
    first, resumed = (client.threads[0] for client in codex_class.instances)
    assert resumed.history[: len(first.history)] == first.history
    assert len(resumed.history) > len(first.history)
