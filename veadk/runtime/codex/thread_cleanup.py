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

"""Remove thread records that no session has written to for a long time.

:class:`~veadk.runtime.codex.thread_store.DatabaseThreadStore` keeps one
record per session and agent for as long as the database does, so its table
only grows. This module deletes the records whose last write is older than a
retention time. A deleted record costs a session only its Codex-native
context: the conversation itself is in the session events, and the session's
next turn starts a new thread from them.

The cleanup is off until ``VEADK_CODEX_THREAD_CLEANUP`` asks for it:

* ``off`` (the default): nothing is ever deleted.
* ``dry-run``: counts the expired records and logs the number.
* ``delete``: deletes them, at most :data:`MAX_DELETIONS_PER_RUN` per run.

``VEADK_CODEX_THREAD_IDLE_TTL_SECONDS`` is the retention time
(:data:`DEFAULT_IDLE_TTL_SECONDS`). A value below :data:`MIN_IDLE_TTL_SECONDS`
is a configuration error: the cleanup then stays off and says so in a warning.

A run starts when :func:`request_cleanup` is called right after a turn saved
its thread record. It runs as a background task, at most once per
:data:`RUN_INTERVAL_SECONDS` in a process and never two at a time. The turn
neither waits for it nor hears about its failures, which are logged instead.

Deleting is deliberately small and slow. Records to delete are read in pages
by primary key and deleted in batches of :data:`DELETE_BATCH_SIZE`, each in
its own transaction with a short pause after it. Each batch checks the write
time again, so a session that came back in the meantime keeps its record.
Several processes may clean the same table at once: a record one of them has
already deleted is simply not counted by the others.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import os
import threading
import time
from dataclasses import dataclass

from veadk.runtime.codex.thread_store import (
    CodexThreadStore,
    DatabaseThreadStore,
    ThreadKey,
)
from veadk.utils.logger import get_logger

logger = get_logger(__name__)

#: Switch of the thread record cleanup: ``off``, ``dry-run`` or ``delete``.
CLEANUP_MODE_ENV = "VEADK_CODEX_THREAD_CLEANUP"
#: Retention time of a thread record, in seconds, counted from its last write.
IDLE_TTL_SECONDS_ENV = "VEADK_CODEX_THREAD_IDLE_TTL_SECONDS"

DEFAULT_IDLE_TTL_SECONDS = 30 * 24 * 3600
#: A retention time below this is treated as a configuration error, so that a
#: mistaken value cannot delete records that sessions are still resuming.
MIN_IDLE_TTL_SECONDS = 24 * 3600
#: Least time between two cleanup runs in one process.
RUN_INTERVAL_SECONDS = 6 * 3600
#: Records whose deletion one run takes on. A larger backlog is drained over
#: several runs.
MAX_DELETIONS_PER_RUN = 1000
#: Records deleted by one statement, in one transaction.
DELETE_BATCH_SIZE = 100
#: The most records read from the table at a time.
PAGE_SIZE = 500
#: Wait after every committed batch, to leave the table to its writers.
BATCH_PAUSE_SECONDS = 0.1

# Per process, guarded by `_state_lock`: when the last run started (`None`
# until the first one) and the run that is going on, if any. The task is kept
# here because an event loop holds only weak references to its tasks.
_last_run_at: float | None = None
_running: asyncio.Task[None] | None = None
_state_lock = threading.Lock()
#: (variable, rejected value) pairs already reported, once each.
_warned: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class CleanupSettings:
    """What one cleanup run is to do.

    Attributes:
        mode: ``dry-run`` or ``delete``.
        idle_ttl: The retention time in seconds: a record is expired when its
            last write is older than this.
    """

    mode: str
    idle_ttl: int


def load_settings() -> CleanupSettings | None:
    """Read the switch and the retention time from the environment.

    Both are read on every call, so a changed environment takes effect
    without a restart. An invalid value turns the cleanup off and is reported
    as a warning, once per value.

    Returns:
        CleanupSettings | None: The settings of a run, or None when the
            cleanup is off. Never raises.
    """
    mode = os.getenv(CLEANUP_MODE_ENV, "").strip().lower()
    if mode in ("", "off"):
        return None
    if mode not in ("dry-run", "delete"):
        _report_invalid(CLEANUP_MODE_ENV, mode, "expected off, dry-run or delete")
        return None
    raw_ttl = os.getenv(IDLE_TTL_SECONDS_ENV, "").strip()
    try:
        idle_ttl = int(raw_ttl) if raw_ttl else DEFAULT_IDLE_TTL_SECONDS
        if idle_ttl < MIN_IDLE_TTL_SECONDS:
            raise ValueError(idle_ttl)
    except ValueError:
        _report_invalid(
            IDLE_TTL_SECONDS_ENV,
            raw_ttl,
            f"expected an integer of {MIN_IDLE_TTL_SECONDS} or more",
        )
        return None
    return CleanupSettings(mode=mode, idle_ttl=idle_ttl)


def _report_invalid(name: str, value: str, detail: str) -> None:
    with _state_lock:
        if (name, value) in _warned:
            return
        _warned.add((name, value))
    # The value itself is left out: pasted into the wrong variable, it could
    # be anything.
    logger.warning(
        "codex_thread_cleanup_config_invalid name=%s detail=the cleanup stays off; %s",
        name,
        detail,
    )


def request_cleanup(store: CodexThreadStore) -> asyncio.Task[None] | None:
    """Start a cleanup run in the background, if one is due.

    Call it right after a turn saved its thread record. It returns at once,
    and nothing a run does reaches the caller.

    Args:
        store (CodexThreadStore): The store the record was saved to. Only a
            :class:`DatabaseThreadStore` is ever cleaned.

    Returns:
        asyncio.Task | None: The task of the run that started, or None when
            none did: the store is not a database store, the cleanup is off
            or misconfigured, a run is already going on, or the last one
            started less than :data:`RUN_INTERVAL_SECONDS` ago.
    """
    global _last_run_at, _running
    if not isinstance(store, DatabaseThreadStore):
        return None
    settings = load_settings()
    if settings is None:
        return None
    loop = asyncio.get_running_loop()
    now = time.monotonic()
    with _state_lock:
        if _running is not None and not _running.done():
            return None
        if _last_run_at is not None and now - _last_run_at < RUN_INTERVAL_SECONDS:
            return None
        _running = loop.create_task(run_cleanup(store, settings))
        _last_run_at = now
    return _running


async def run_cleanup(store: DatabaseThreadStore, settings: CleanupSettings) -> None:
    """Count, and in ``delete`` mode remove, the records expired by ``settings``.

    Never raises: when a step fails the run stops there with a warning.
    Batches deleted before it stay deleted, and the rest is left for the next
    run.

    Args:
        store (DatabaseThreadStore): The store to clean.
        settings (CleanupSettings): What this run is to do.
    """
    started = time.monotonic()
    try:
        before = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(
            seconds=settings.idle_ttl
        )
        expired = await store.count_idle(before)
        deleted = (
            await _delete_expired(store, before) if settings.mode == "delete" else 0
        )
    except Exception as e:  # noqa: BLE001 - a background task with no caller
        logger.warning(
            "codex_thread_cleanup_failed mode=%s error_type=%s",
            settings.mode,
            type(e).__name__,
        )
        return
    logger.info(
        "codex_thread_cleanup mode=%s expired=%d deleted=%d duration_ms=%d",
        settings.mode,
        expired,
        deleted,
        round((time.monotonic() - started) * 1000),
    )


async def _delete_expired(store: DatabaseThreadStore, before: _dt.datetime) -> int:
    """Delete expired records in batches; return how many were deleted."""
    deleted = handed_over = 0
    after: ThreadKey | None = None
    while handed_over < MAX_DELETIONS_PER_RUN:
        page = await store.list_idle(
            before,
            after=after,
            limit=min(PAGE_SIZE, MAX_DELETIONS_PER_RUN - handed_over),
        )
        if not page:
            break
        after = page[-1]
        for start in range(0, len(page), DELETE_BATCH_SIZE):
            batch = page[start : start + DELETE_BATCH_SIZE]
            deleted += await store.delete_idle(batch, before)
            handed_over += len(batch)
            await _pause()
        if len(page) < PAGE_SIZE:
            break
    return deleted


async def _pause() -> None:
    await asyncio.sleep(BATCH_PAUSE_SECONDS)
