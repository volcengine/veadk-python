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

"""The idle-workspace reaper and how a turn hands work to it.

A pass removes the session workspaces that have been idle for the TTL and are
not used by a running turn. A turn only *submits* a pass to a worker thread,
so its own start never waits for directory removal.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "differential"))

import fake_codex_sdk  # noqa: E402
import test_codex_turn_contract as tc  # noqa: E402

HOUR = 3600
STALE = 7 * HOUR


def _age(path: Path, seconds: float) -> None:
    moment = time.time() - seconds
    os.utime(path, (moment, moment))


def _workspace(root: Path, name: str, *, idle_seconds: float) -> Path:
    path = root / name
    path.mkdir()
    (path / "attachment.png").write_bytes(b"x")
    _age(path, idle_seconds)
    return path


def _names(root: Path) -> list[str]:
    return sorted(path.name for path in root.iterdir())


class _Context:
    """The three attributes ``_prepare_workspace_state`` reads from one."""

    def __init__(self, session_id: str = "session-1") -> None:
        self.session = SimpleNamespace(id=session_id, app_name="app", user_id="user")
        self.agent = SimpleNamespace(name="agent")


class _Clock:
    """A ``time`` stand-in whose ``monotonic`` reads come from a fixed list."""

    def __init__(self, ticks: list[float]) -> None:
        self._ticks = iter(ticks)

    def monotonic(self) -> float:
        return next(self._ticks, 1e9)

    @staticmethod
    def time() -> float:
        return time.time()


@contextlib.contextmanager
def _runtime_logs():
    """Records from the codex runtime's logger (it does not propagate)."""
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collect(level=logging.DEBUG)
    logger = logging.getLogger("veadk.runtime.codex.runtime")
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)


def _messages(records: list[logging.LogRecord], event: str) -> list[str]:
    return [
        record.getMessage()
        for record in records
        if record.getMessage().startswith(event)
    ]


def _warnings(records: list[logging.LogRecord], event: str) -> list[str]:
    """Like ``_messages``, counting only records at warning level or above."""
    return [
        record.getMessage()
        for record in records
        if record.levelno >= logging.WARNING and record.getMessage().startswith(event)
    ]


@pytest.fixture
def reaper(monkeypatch, tmp_path):
    """The runtime module with fresh reaper state and an empty root directory."""
    fake_codex_sdk.install_openai_codex_stub()
    from veadk.runtime.codex import runtime as runtime_module

    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(runtime_module, "_session_workspace_root", str(root))
    monkeypatch.setattr(
        runtime_module, "_last_workspace_reap_at", runtime_module._WORKSPACE_REAP_NEVER
    )
    # `raising=False` lets these tests also run against a runtime that has
    # none of the newer state yet, so each fails on behavior, not on setup.
    monkeypatch.setattr(runtime_module, "_workspace_reap_running", False, raising=False)
    monkeypatch.setattr(
        runtime_module, "_workspace_reap_truncated", False, raising=False
    )
    monkeypatch.setattr(runtime_module, "_workspaces_in_use", {}, raising=False)
    monkeypatch.setattr(
        runtime_module, "_reaping_seq", itertools.count(), raising=False
    )
    return runtime_module, root


# ---------------------------------------------------------------------------
# one pass
# ---------------------------------------------------------------------------


def test_pass_removes_only_workspaces_idle_past_the_ttl(reaper) -> None:
    runtime_module, root = reaper
    stale = [
        _workspace(root, f"stale-{i}", idle_seconds=6 * HOUR + 1) for i in range(3)
    ]
    recent = _workspace(root, "recent", idle_seconds=6 * HOUR - 1)
    untouched = root / "not-a-directory"
    untouched.write_bytes(b"")  # the root's own lock file is one of these

    with _runtime_logs() as records:
        truncated = runtime_module._reap_idle_workspaces(root)

    assert [path.name for path in stale if path.exists()] == []
    assert recent.exists()
    assert untouched.exists()
    assert truncated is False
    assert len(_messages(records, "codex_workspace_reaped")) == 3


def test_pass_leaves_a_workspace_alone_while_a_turn_uses_it(reaper) -> None:
    runtime_module, root = reaper
    held = _workspace(root, "held", idle_seconds=STALE)
    runtime_module._workspaces_in_use[str(held)] = 1

    runtime_module._reap_idle_workspaces(root)

    assert held.exists()
    assert runtime_module._workspaces_in_use == {str(held): 1}


def test_pass_never_follows_a_symlink_out_of_the_root(reaper, tmp_path) -> None:
    runtime_module, root = reaper
    outside = _workspace(tmp_path, "outside", idle_seconds=STALE)
    (root / "link").symlink_to(outside, target_is_directory=True)

    runtime_module._reap_idle_workspaces(root)

    assert outside.exists()
    assert (root / "link").is_symlink()


def test_pass_stops_after_the_maximum_number_of_removals(reaper) -> None:
    runtime_module, root = reaper
    limit = runtime_module._WORKSPACE_REAP_MAX_PER_PASS
    for index in range(limit + 4):
        _workspace(root, f"stale-{index:02d}", idle_seconds=STALE)

    with _runtime_logs() as records:
        truncated = runtime_module._reap_idle_workspaces(root)

    assert len(_names(root)) == 4
    assert truncated is True
    assert len(_messages(records, "codex_workspace_reap_truncated")) == 1


def test_pass_is_not_truncated_when_the_listing_ends_at_the_maximum(reaper) -> None:
    runtime_module, root = reaper
    for index in range(runtime_module._WORKSPACE_REAP_MAX_PER_PASS):
        _workspace(root, f"stale-{index:02d}", idle_seconds=STALE)

    with _runtime_logs() as records:
        truncated = runtime_module._reap_idle_workspaces(root)

    assert _names(root) == []
    assert truncated is False
    assert _messages(records, "codex_workspace_reap_truncated") == []


def test_pass_stops_when_its_time_budget_is_spent(reaper, monkeypatch) -> None:
    runtime_module, root = reaper
    for index in range(3):
        _workspace(root, f"stale-{index}", idle_seconds=STALE)
    # The pass starts at 0.0 s, examines the first entry at 0.5 s and the
    # second at its 1.0 s budget.
    monkeypatch.setattr(runtime_module, "time", _Clock([0.0, 0.5, 1.0]))

    truncated = runtime_module._reap_idle_workspaces(root)

    assert len(_names(root)) == 2
    assert truncated is True


def test_pass_does_not_count_a_workspace_it_cannot_remove(reaper, monkeypatch) -> None:
    runtime_module, root = reaper
    for index in range(3):
        _workspace(root, f"stale-{index}", idle_seconds=STALE)
    monkeypatch.setattr(runtime_module.shutil, "rmtree", lambda *args, **kwargs: None)

    with _runtime_logs() as records:
        truncated = runtime_module._reap_idle_workspaces(root)

    # Nothing was removed, every entry was examined and the pass is over: the
    # next one must wait for the interval instead of running on every turn.
    assert len(_names(root)) == 3
    assert truncated is False
    assert _messages(records, "codex_workspace_reaped") == []


def test_pass_retries_what_an_earlier_pass_could_not_remove(reaper) -> None:
    """A claimed workspace is finished whatever its age; a live one is not touched."""
    runtime_module, root = reaper
    leftover = root / "stale.veadk-reaping-3"
    leftover.mkdir()
    (leftover / "attachment.png").write_bytes(b"x")
    _age(leftover, 0)
    recent = _workspace(root, "recent", idle_seconds=60)

    runtime_module._reap_idle_workspaces(root)

    assert _names(root) == [recent.name]


def test_pass_logs_a_warning_when_the_root_cannot_be_read(reaper) -> None:
    runtime_module, root = reaper

    with _runtime_logs() as records:
        runtime_module._reap_idle_workspaces(root / "missing")

    assert len(_messages(records, "codex_workspace_reap_failed")) == 1


def test_pass_leaves_an_entry_it_cannot_inspect_and_goes_on(
    reaper, monkeypatch
) -> None:
    runtime_module, root = reaper
    unreadable = _workspace(root, "unreadable", idle_seconds=STALE)
    _workspace(root, "stale", idle_seconds=STALE)  # the pass must still get to this one
    is_dir = Path.is_dir

    def failing_is_dir(self: Path) -> bool:
        if self.name == unreadable.name:
            raise PermissionError("simulated: the entry cannot be inspected")
        return is_dir(self)

    monkeypatch.setattr(Path, "is_dir", failing_is_dir)

    runtime_module._reap_idle_workspaces(root)

    assert _names(root) == [unreadable.name]


def test_pass_skips_an_entry_that_disappears_while_examined(
    reaper, monkeypatch
) -> None:
    runtime_module, root = reaper
    stale = root / "stale"
    stale.mkdir()
    _age(stale, STALE)
    rename = os.rename

    def vanishing_rename(source: Any, target: Any) -> None:
        Path(source).rmdir()  # another cleaner got there first
        rename(source, target)

    monkeypatch.setattr(runtime_module.os, "rename", vanishing_rename)

    with _runtime_logs() as records:
        runtime_module._reap_idle_workspaces(root)

    assert _names(root) == []
    assert _messages(records, "codex_workspace_reaped") == []


# ---------------------------------------------------------------------------
# handing a pass to the worker thread
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_returns_before_the_pass_finishes(reaper, monkeypatch) -> None:
    runtime_module, root = reaper
    stale = _workspace(root, "stale", idle_seconds=STALE)
    entered, release = threading.Event(), threading.Event()
    original = runtime_module._reap_idle_workspaces

    def slow_pass(base: Path) -> bool:
        entered.set()
        assert release.wait(10)
        return original(base)

    monkeypatch.setattr(runtime_module, "_reap_idle_workspaces", slow_pass)

    future = runtime_module._maybe_reap_workspaces(runtime_module.CodexRuntimeConfig())

    assert future is not None
    assert entered.wait(10)
    assert stale.exists()  # the pass is still running
    # One pass at a time: a second request while it runs starts nothing, even
    # once the interval is over.
    runtime_module._last_workspace_reap_at -= (
        runtime_module._WORKSPACE_REAP_INTERVAL_SECONDS
    )
    assert (
        runtime_module._maybe_reap_workspaces(runtime_module.CodexRuntimeConfig())
        is None
    )
    release.set()
    await future
    assert not stale.exists()
    assert runtime_module._workspace_reap_running is False
    assert runtime_module._workspace_reap_truncated is False


@pytest.mark.asyncio
async def test_request_continues_at_once_only_while_work_is_left(
    reaper, monkeypatch
) -> None:
    runtime_module, root = reaper
    for index in range(5):
        _workspace(root, f"stale-{index}", idle_seconds=STALE)
    monkeypatch.setattr(runtime_module, "_WORKSPACE_REAP_MAX_PER_PASS", 2)
    config = runtime_module.CodexRuntimeConfig()

    async def request_async() -> None:
        future = runtime_module._maybe_reap_workspaces(config)
        assert future is not None
        await future

    await request_async()
    assert len(_names(root)) == 3
    await request_async()  # truncated: no wait for the interval
    assert len(_names(root)) == 1
    await request_async()
    assert _names(root) == []
    # Nothing is left, so the interval applies again.
    assert runtime_module._maybe_reap_workspaces(config) is None
    runtime_module._last_workspace_reap_at -= (
        runtime_module._WORKSPACE_REAP_INTERVAL_SECONDS + 1
    )
    await request_async()
    assert _names(root) == []


@pytest.mark.asyncio
async def test_a_new_process_reaps_at_its_first_turn_whatever_the_clock_reads(
    tmp_path,
) -> None:
    """The state a process really starts with, not the fixture's stand-in.

    ``time.monotonic()`` starts near zero in a freshly started sandbox. On the
    AgentKit runtime it read a few seconds shortly after an instance had
    started, and the first pass waited for the clock itself to reach the
    interval instead of starting at once. A second copy of the module is
    loaded here because the tests above change the shared one's state.
    """
    import importlib.util

    fake_codex_sdk.install_openai_codex_stub()
    from veadk.runtime.codex import runtime as shared

    spec = importlib.util.spec_from_file_location(
        "veadk.runtime.codex._runtime_as_a_new_process_sees_it", shared.__file__
    )
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    root = tmp_path / "root"
    root.mkdir()
    stale = _workspace(root, "stale", idle_seconds=STALE)
    fresh._session_workspace_root = str(root)
    fresh.time = _Clock([5.0] * 16)

    future = fresh._maybe_reap_workspaces(fresh.CodexRuntimeConfig())

    assert future is not None
    await future
    assert not stale.exists()
    # The interval counts from that pass, not from the clock's origin.
    assert fresh._maybe_reap_workspaces(fresh.CodexRuntimeConfig()) is None


def test_request_is_ignored_for_a_caller_managed_root_or_no_root(
    reaper, monkeypatch
) -> None:
    runtime_module, root = reaper
    stale = _workspace(root, "stale", idle_seconds=STALE)

    managed = runtime_module.CodexRuntimeConfig(workspace_root=str(root))
    assert runtime_module._maybe_reap_workspaces(managed) is None
    monkeypatch.setattr(runtime_module, "_session_workspace_root", None)
    assert (
        runtime_module._maybe_reap_workspaces(runtime_module.CodexRuntimeConfig())
        is None
    )
    assert stale.exists()


@pytest.mark.asyncio
async def test_request_logs_a_failed_pass_and_frees_the_slot(
    reaper, monkeypatch
) -> None:
    runtime_module, _root = reaper

    def broken_pass(base: Path) -> bool:
        raise RuntimeError("simulated reaper failure")

    monkeypatch.setattr(runtime_module, "_reap_idle_workspaces", broken_pass)
    with _runtime_logs() as records:
        future = runtime_module._maybe_reap_workspaces(
            runtime_module.CodexRuntimeConfig()
        )
        assert future is not None
        await future

    assert len(_messages(records, "codex_workspace_reap_failed")) == 1
    assert runtime_module._workspace_reap_running is False
    # A failed pass is not treated as unfinished work: the interval applies.
    assert (
        runtime_module._maybe_reap_workspaces(runtime_module.CodexRuntimeConfig())
        is None
    )
    runtime_module._last_workspace_reap_at = runtime_module._WORKSPACE_REAP_NEVER
    monkeypatch.setattr(runtime_module, "_reap_idle_workspaces", lambda base: False)
    assert (
        runtime_module._maybe_reap_workspaces(runtime_module.CodexRuntimeConfig())
        is not None
    )


# ---------------------------------------------------------------------------
# workspaces in use
# ---------------------------------------------------------------------------


def test_turn_start_holds_its_workspace_until_the_turn_ends(reaper) -> None:
    runtime_module, root = reaper
    config = runtime_module.CodexRuntimeConfig()

    path, created = runtime_module._prepare_workspace_state(
        config, _Context(), in_use=True
    )

    assert created is True
    _age(Path(path), STALE)  # the turn outlives the idle TTL
    runtime_module._reap_idle_workspaces(root)
    assert Path(path).exists()
    runtime_module._release_workspace(path)
    _age(Path(path), STALE)
    runtime_module._reap_idle_workspaces(root)
    assert not Path(path).exists()
    assert runtime_module._workspaces_in_use == {}


def test_workspace_stays_held_until_every_turn_using_it_ends(reaper) -> None:
    runtime_module, root = reaper
    config = runtime_module.CodexRuntimeConfig()
    context = _Context()
    path, _ = runtime_module._prepare_workspace_state(config, context, in_use=True)
    path_again, created_again = runtime_module._prepare_workspace_state(
        config, context, in_use=True
    )

    assert (path_again, created_again) == (path, False)
    runtime_module._release_workspace(path)
    _age(Path(path), STALE)
    runtime_module._reap_idle_workspaces(root)
    assert Path(path).exists()
    runtime_module._release_workspace(path)
    runtime_module._release_workspace(path)  # one release too many must not underflow
    assert runtime_module._workspaces_in_use == {}


def test_idle_time_counts_from_the_end_of_the_turn(reaper) -> None:
    runtime_module, root = reaper
    config = runtime_module.CodexRuntimeConfig()
    path, _ = runtime_module._prepare_workspace_state(config, _Context(), in_use=True)
    _age(Path(path), STALE)  # the turn ran for longer than the idle TTL

    runtime_module._release_workspace(path)
    runtime_module._reap_idle_workspaces(root)

    assert Path(path).exists()


def test_release_tolerates_a_workspace_removed_by_someone_else(reaper) -> None:
    runtime_module, _root = reaper
    config = runtime_module.CodexRuntimeConfig()
    path, _ = runtime_module._prepare_workspace_state(config, _Context(), in_use=True)
    runtime_module.shutil.rmtree(path)

    runtime_module._release_workspace(path)

    assert runtime_module._workspaces_in_use == {}


def test_workspace_is_not_held_unless_asked(reaper) -> None:
    runtime_module, root = reaper
    path, _ = runtime_module._prepare_workspace_state(
        runtime_module.CodexRuntimeConfig(), _Context()
    )
    _age(Path(path), STALE)

    runtime_module._reap_idle_workspaces(root)

    assert not Path(path).exists()
    assert runtime_module._workspaces_in_use == {}


def test_shared_workspace_root_is_never_held(reaper) -> None:
    runtime_module, root = reaper
    shared = root / "shared"
    config = runtime_module.CodexRuntimeConfig(
        workspace_root=str(shared), reuse_workspace=True
    )

    path, _ = runtime_module._prepare_workspace_state(config, _Context(), in_use=True)

    assert path == str(shared)
    assert runtime_module._workspaces_in_use == {}


def test_turn_gets_a_fresh_workspace_while_its_old_one_is_being_removed(
    reaper, monkeypatch
) -> None:
    """No turn ever works inside a directory the reaper is deleting."""
    runtime_module, root = reaper
    config = runtime_module.CodexRuntimeConfig()
    path, _ = runtime_module._prepare_workspace_state(config, _Context(), in_use=True)
    runtime_module._release_workspace(path)
    (Path(path) / "note.txt").write_text("written in an earlier turn")
    _age(Path(path), STALE)
    monkeypatch.setattr(runtime_module.shutil, "rmtree", lambda *args, **kwargs: None)

    runtime_module._reap_idle_workspaces(root)  # claims the directory; removal stalls
    again, created = runtime_module._prepare_workspace_state(
        config, _Context(), in_use=True
    )

    assert (again, created) == (path, True)
    assert list(Path(again).iterdir()) == []
    # The claimed copy keeps its content until its removal completes.
    claimed = root / f"{Path(path).name}{runtime_module._REAPING_MARKER}0"
    assert _names(root) == [Path(path).name, claimed.name]
    assert (claimed / "note.txt").read_text(
        encoding="utf-8"
    ) == "written in an earlier turn"


# ---------------------------------------------------------------------------
# through a real turn
# ---------------------------------------------------------------------------


class _WorkspaceProbe(fake_codex_sdk.ShimDrivingCodex):
    """Looks at the turn's own workspace while the turn is running."""

    held_during_turn: dict[str, Any] = {}

    async def thread_start(self, **kwargs: Any) -> Any:
        from veadk.runtime.codex import runtime as runtime_module

        workspace = Path(self.config.cwd)
        _age(workspace, STALE)  # as if the turn had run for longer than the TTL
        runtime_module._reap_idle_workspaces(workspace.parent)
        type(self).held_during_turn = {
            "workspace": str(workspace),
            "in_use": dict(runtime_module._workspaces_in_use),
            "exists": workspace.is_dir(),
        }
        return await super().thread_start(**kwargs)


@pytest.mark.parametrize(
    "stage",
    ["completed", "model_error", "tool_setup_error", "codex_home_error"],
)
@pytest.mark.asyncio
async def test_turn_lets_the_reaper_have_its_workspace_back_on_every_exit(
    reaper, monkeypatch, stage
) -> None:
    runtime_module, root = reaper
    plan = (tc.Round(text="done", usage=(1, 1)),)
    codex_class = _WorkspaceProbe
    if stage == "model_error":
        plan = (tc.Round(raises=RuntimeError("simulated model failure")),)
    elif stage == "tool_setup_error":

        async def fail_tool_setup(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("simulated tool setup failure")

        monkeypatch.setattr(runtime_module, "build_executable_tools", fail_tool_setup)
        codex_class = fake_codex_sdk.ShimDrivingCodex
    elif stage == "codex_home_error":

        def fail_home(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("simulated codex home failure")

        monkeypatch.setattr(runtime_module, "_prepare_codex_home", fail_home)
        codex_class = fake_codex_sdk.ShimDrivingCodex

    _events, _session, _backend, error = await tc._run_turn(
        monkeypatch, plan=plan, codex_class=codex_class
    )

    assert (error is None) == (stage == "completed"), error
    assert len(_names(root)) == 1
    workspace = root / _names(root)[0]
    assert runtime_module._workspaces_in_use == {}
    if codex_class is _WorkspaceProbe:
        assert _WorkspaceProbe.held_during_turn == {
            "workspace": str(workspace),
            "in_use": {str(workspace): 1},
            "exists": True,
        }
    # Idle time counts from the end of the turn, and the turn no longer holds it.
    runtime_module._reap_idle_workspaces(root)
    assert workspace.exists()
    _age(workspace, STALE)
    runtime_module._reap_idle_workspaces(root)
    assert _names(root) == []


@pytest.mark.asyncio
async def test_turn_only_submits_the_reaper_request(reaper, monkeypatch) -> None:
    """The turn's setup must not wait on the worker thread that runs the pass."""
    runtime_module, _root = reaper
    submitted: list[Any] = []
    monkeypatch.setattr(
        runtime_module,
        "_maybe_reap_workspaces",
        lambda config: submitted.append(config) or "not-a-coroutine",
    )

    _events, _session, _backend, error = await tc._run_turn(
        monkeypatch, plan=(tc.Round(text="done", usage=(1, 1)),)
    )

    assert error is None
    assert len(submitted) == 1
    assert isinstance(submitted[0], runtime_module.CodexRuntimeConfig)


def test_a_workspace_that_cannot_be_removed_is_reported(reaper, monkeypatch) -> None:
    """A removal that leaves the directory behind is reported, not passed over.

    The directory stays for a later pass and is not counted as reaped.
    """
    runtime_module, root = reaper
    _workspace(root, "stale-0001", idle_seconds=STALE)
    monkeypatch.setattr(
        runtime_module.shutil, "rmtree", lambda path, ignore_errors: None
    )
    with _runtime_logs() as records:
        assert runtime_module._reap_idle_workspaces(root) is False

    failed = _warnings(records, "codex_workspace_reap_failed")
    assert len(failed) == 1 and "workspace=stale-0001" in failed[0]
    assert _messages(records, "codex_workspace_reaped") == []
    leftover = root / f"stale-0001{runtime_module._REAPING_MARKER}0"
    assert _names(root) == [leftover.name]

    # The leftover is finished by the next pass, whatever its age, and is
    # then reported under the session's own name.
    monkeypatch.undo()
    _age(leftover, 0)
    with _runtime_logs() as records:
        assert runtime_module._reap_idle_workspaces(root) is False
    assert _names(root) == []
    assert _messages(records, "codex_workspace_reaped") == [
        "codex_workspace_reaped workspace=stale-0001"
    ]


def test_a_workspace_that_cannot_be_claimed_is_reported(reaper, monkeypatch) -> None:
    """A stale workspace that cannot even be renamed is reported and kept."""
    runtime_module, root = reaper
    _workspace(root, "stale-0002", idle_seconds=STALE)

    def refuse(*_args: Any) -> None:
        raise PermissionError("simulated refusal")

    monkeypatch.setattr(runtime_module.os, "rename", refuse)
    with _runtime_logs() as records:
        assert runtime_module._reap_idle_workspaces(root) is False

    failed = _warnings(records, "codex_workspace_reap_failed")
    assert len(failed) == 1
    assert (
        "workspace=stale-0002" in failed[0]
        and "error_type=PermissionError" in failed[0]
    )
    assert _names(root) == ["stale-0002"]


@pytest.mark.asyncio
async def test_a_pass_that_cannot_be_started_is_reported_and_frees_the_slot(
    reaper, monkeypatch
) -> None:
    """A pass that cannot be handed to a worker thread must not fail the turn."""
    import concurrent.futures

    runtime_module, _root = reaper
    # Work was left by the pass before: normally the next pass starts at once.
    monkeypatch.setattr(runtime_module, "_workspace_reap_truncated", True)

    class _RefusingExecutor(concurrent.futures.ThreadPoolExecutor):
        def submit(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("cannot schedule new futures after shutdown")

    loop = asyncio.get_running_loop()
    loop.set_default_executor(_RefusingExecutor())
    with _runtime_logs() as records:
        assert (
            runtime_module._maybe_reap_workspaces(runtime_module.CodexRuntimeConfig())
            is None
        )

    failed = _warnings(records, "codex_workspace_reap_failed")
    assert len(failed) == 1 and "error_type=RuntimeError" in failed[0]
    assert runtime_module._workspace_reap_running is False
    assert runtime_module._workspace_reap_truncated is False
    # The failed start counts as a pass: a start that keeps failing is not
    # retried on every request.
    assert (
        runtime_module._maybe_reap_workspaces(runtime_module.CodexRuntimeConfig())
        is None
    )

    # Once a worker thread can be used again, a pass starts as before.
    loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(1))
    runtime_module._last_workspace_reap_at = runtime_module._WORKSPACE_REAP_NEVER
    future = runtime_module._maybe_reap_workspaces(runtime_module.CodexRuntimeConfig())
    assert future is not None
    await future
    assert runtime_module._workspace_reap_running is False
