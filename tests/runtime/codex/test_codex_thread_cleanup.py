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

"""Automatic removal of thread records that no session has used for a long time.

The cleanup is opt-in (``VEADK_CODEX_THREAD_CLEANUP``), runs in the background
after a turn saved its thread record, and only ever deletes records that were
last written before the retention time. The database cases run against SQLite
and, when their URLs are set, against real MySQL and PostgreSQL servers.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import sys
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "differential"))

import fake_codex_sdk  # noqa: E402
import test_codex_thread_store as store_tests  # noqa: E402
import test_codex_turn_contract as tc  # noqa: E402
from veadk.runtime.codex import thread_cleanup  # noqa: E402
from veadk.runtime.codex.rollout_io import Rollout  # noqa: E402
from veadk.runtime.codex.thread_cleanup import (  # noqa: E402
    CLEANUP_MODE_ENV,
    DEFAULT_IDLE_TTL_SECONDS,
    IDLE_TTL_SECONDS_ENV,
    CleanupSettings,
    load_settings,
    request_cleanup,
    run_cleanup,
)
from veadk.runtime.codex.thread_store import (  # noqa: E402
    DatabaseThreadStore,
    InMemoryThreadStore,
    ThreadKey,
)


DB_KINDS = store_tests.DB_KINDS
DAY = 24 * 3600
DELETE = CleanupSettings(mode="delete", idle_ttl=DEFAULT_IDLE_TTL_SECONDS)
DRY_RUN = CleanupSettings(mode="dry-run", idle_ttl=DEFAULT_IDLE_TTL_SECONDS)


def _key(name: str) -> ThreadKey:
    return ThreadKey(
        app_name="app", user_id="user", session_id=name, agent_name="agent"
    )


def _relpath(name: str) -> str:
    return f"sessions/2026/09/30/rollout-2026-09-30T10-00-00-{name}.jsonl"


def _rollout(name: str) -> Rollout:
    return Rollout(
        thread_id=name, relpath=_relpath(name), data=b'{"type":"session_meta"}\n'
    )


def _rows(keys: list[ThreadKey], when: dt.datetime) -> list[dict[str, Any]]:
    """Record contents for ``keys``, unreadable but complete, written at ``when``."""
    return [
        {
            "app_name": key.app_name,
            "user_id": key.user_id,
            "session_id": key.session_id,
            "agent_name": key.agent_name,
            "schema_version": 1,
            "thread_id": f"thread-{index}",
            "relpath": "sessions/2026/09/30/rollout-x.jsonl",
            "rollout_gz": b"",
            "rollout_size": 0,
            "rollout_sha256": "",
            "version": 1,
            "instruction_hash": "",
            "updated_at": when,
        }
        for index, key in enumerate(keys)
    ]


async def _seed(
    store: DatabaseThreadStore, keys: list[ThreadKey], when: dt.datetime
) -> None:
    """Write records directly, with ``when`` as their last write time."""
    await store._ensure_table()
    from sqlalchemy import insert

    async with store.engine.begin() as conn:
        await conn.execute(insert(store._table).values(_rows(keys, when)))


async def _age(store: DatabaseThreadStore, key: ThreadKey, when: dt.datetime) -> None:
    """Move a stored record's last write time, as passing time would."""
    from sqlalchemy import update

    async with store.engine.begin() as conn:
        await conn.execute(
            update(store._table).where(store._where(key)).values(updated_at=when)
        )


async def _remaining(store: DatabaseThreadStore) -> list[ThreadKey]:
    from sqlalchemy import select

    await store._ensure_table()
    table = store._table
    async with store.engine.connect() as conn:
        rows = await conn.execute(
            select(
                table.c.app_name,
                table.c.user_id,
                table.c.session_id,
                table.c.agent_name,
            )
        )
        keys = [ThreadKey(*row) for row in rows]
    return sorted(
        keys,
        key=lambda key: (key.app_name, key.user_id, key.session_id, key.agent_name),
    )


def _ago(days: float) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)


class _LogCollector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@contextlib.contextmanager
def _logs():
    collector = _LogCollector()
    logger = logging.getLogger(thread_cleanup.__name__)
    previous = logger.level
    logger.addHandler(collector)
    logger.setLevel(logging.DEBUG)
    try:
        yield collector.messages
    finally:
        logger.removeHandler(collector)
        logger.setLevel(previous)


@pytest.fixture(autouse=True)
def fresh_cleanup_state(monkeypatch):
    """The cleanup module as a freshly started process would have it."""
    monkeypatch.setattr(thread_cleanup, "_last_run_at", None)
    monkeypatch.setattr(thread_cleanup, "_running", None)
    monkeypatch.setattr(thread_cleanup, "_warned", set())
    monkeypatch.delenv(CLEANUP_MODE_ENV, raising=False)
    monkeypatch.delenv(IDLE_TTL_SECONDS_ENV, raising=False)
    monkeypatch.setattr(thread_cleanup, "BATCH_PAUSE_SECONDS", 0.0)


@contextlib.asynccontextmanager
async def _sqlite_store(tmp_path: Path):
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cleanup.sqlite'}")
    try:
        yield DatabaseThreadStore(engine)
    finally:
        await engine.dispose()


def _batches(
    store: DatabaseThreadStore,
    monkeypatch,
    *,
    calls: list[Any],
    before_delete=None,
    after_delete=None,
):
    """Record every ``delete_idle`` call the cleanup makes on ``store``.

    ``before_delete`` runs after the batch is handed over and before it is
    deleted; ``after_delete`` once its deletion is committed.
    """
    original = store.delete_idle

    async def recording(keys, before):
        calls.append(list(keys))
        if before_delete is not None:
            await before_delete(keys)
        deleted = await original(keys, before)
        if after_delete is not None:
            await after_delete(keys)
        return deleted

    monkeypatch.setattr(store, "delete_idle", recording)


# ---------------------------------------------------------------------------
# the store: selecting and deleting records by last write time
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_store_counts_and_lists_only_records_idle_since_before(kind, tmp_path):
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        idle = [_key(f"old-{index}") for index in range(3)]
        await _seed(store, idle, _ago(40))
        await _seed(store, [_key("recent")], _ago(2))
        await _seed(store, [_key("future")], _ago(-2))
        before = _ago(30)

        assert await store.count_idle(before) == 3
        assert await store.list_idle(before, limit=10) == idle
        assert await store.list_idle(before, limit=2) == idle[:2]
        assert await store.list_idle(before, limit=0) == []
        assert await store.list_idle(_ago(60), limit=10) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_store_takes_no_key_for_a_limit_of_zero_when_the_first_record_is_idle(
    kind, tmp_path
):
    """The limit is heeded before a key is taken, not after the first one.

    SQLite reads record by record, so a key that comes first and is idle is
    the case that tells the two orders of checking apart.
    """
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        await _seed(store, [_key("a-idle"), _key("b-idle")], _ago(40))

        assert await store.list_idle(_ago(30), limit=0) == []
        assert await store.list_idle(_ago(30), limit=1) == [_key("a-idle")]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_store_lists_an_empty_table_as_having_no_idle_records(kind, tmp_path):
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        before = _ago(30)

        assert await store.count_idle(before) == 0
        assert await store.list_idle(before, limit=10) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_store_pages_idle_records_by_key_without_repeats_or_gaps(kind, tmp_path):
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        idle = [_key(f"k{2 * index:02d}") for index in range(7)]
        # Records that are not idle, between the idle ones in key order.
        await _seed(
            store, [_key(f"k{2 * index + 1:02d}") for index in range(7)], _ago(1)
        )
        await _seed(store, idle, _ago(40))
        before = _ago(30)

        pages = []
        after = None
        for _ in range(10):  # a third page ends the listing; more means it is stuck
            page = await store.list_idle(before, after=after, limit=3)
            pages.append(page)
            if len(page) < 3:
                break
            after = page[-1]
        else:
            pytest.fail("listing does not move on to the next page")

        assert pages == [idle[:3], idle[3:6], idle[6:]]
        assert [key for page in pages for key in page] == idle


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_store_paging_moves_past_every_column_of_the_key(kind, tmp_path):
    """A page boundary inside one session, user or app must not skip its records."""
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        keys = sorted(
            [
                ThreadKey("app", "u1", "s1", "a1"),
                ThreadKey("app", "u1", "s1", "a2"),
                ThreadKey("app", "u1", "s2", "a1"),
                ThreadKey("app", "u2", "s1", "a1"),
                ThreadKey("app2", "u1", "s1", "a1"),
            ],
            key=lambda key: (key.app_name, key.user_id, key.session_id, key.agent_name),
        )
        await _seed(store, keys, _ago(40))

        listed = []
        after = None
        for _ in range(10):  # five records; one more (empty) page ends the listing
            page = await store.list_idle(_ago(30), after=after, limit=1)
            if not page:
                break
            listed += page
            after = page[-1]
        else:
            pytest.fail("listing does not move on to the next page")

        assert listed == keys


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_store_deletes_only_the_listed_records_that_are_idle(kind, tmp_path):
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        first, second, unlisted = _key("first"), _key("second"), _key("unlisted")
        live = _key("live")
        await _seed(store, [first, second, unlisted], _ago(40))
        await _seed(store, [live], _ago(1))

        deleted = await store.delete_idle(
            [first, second, live, _key("never-stored")], _ago(30)
        )

        assert deleted == 2
        assert await _remaining(store) == sorted(
            [unlisted, live],
            key=lambda key: (key.app_name, key.user_id, key.session_id, key.agent_name),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_store_deletes_nothing_for_an_empty_list(kind, tmp_path):
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        await _seed(store, [_key("old")], _ago(40))

        assert await store.delete_idle([], _ago(30)) == 0
        assert await _remaining(store) == [_key("old")]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_store_checks_the_write_time_again_when_deleting(kind, tmp_path):
    """A record written after it was listed must survive the deletion."""
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        keys = [_key("a"), _key("b"), _key("c")]
        await _seed(store, keys, _ago(40))
        listed = await store.list_idle(_ago(30), limit=10)
        # The session of ``b`` returned and saved a new rollout after the listing.
        async with store.engine.begin() as conn:
            await conn.execute(
                store._table.update()
                .where(store._where(keys[1]))
                .values(updated_at=_ago(0), version=2)
            )

        deleted = await store.delete_idle(listed, _ago(30))

        assert deleted == 2
        assert await _remaining(store) == [_key("b")]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_store_accepts_a_cutoff_in_any_timezone(kind, tmp_path):
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        # Written at 2026-01-02 20:00 UTC.
        written = dt.datetime(2026, 1, 2, 20, 0, 0, tzinfo=dt.timezone.utc)
        await _seed(store, [_key("one")], written)
        east_of_utc = dt.timezone(dt.timedelta(hours=8))

        assert await store.count_idle(written) == 0
        assert await store.count_idle(written.astimezone(east_of_utc)) == 0
        assert await store.count_idle(written + dt.timedelta(seconds=1)) == 1
        assert (
            await store.count_idle(
                (written + dt.timedelta(seconds=1)).astimezone(east_of_utc)
            )
            == 1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_store_reads_sqlite_in_short_steps(kind, tmp_path):
    """SQLite is walked 50 rows at a time; the other databases use one statement.

    On SQLite, selecting by the write time reads most of every row (see
    `DatabaseThreadStore._walk`), so no single read may be a long one.
    """
    steps = {"database": 3, "mysql": 1, "postgresql": 1}[kind]
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        await store.count_idle(
            _ago(30)
        )  # the table exists; only the reads below are counted
        # Expired records come last in key order, after 120 that are in use.
        await _seed(store, [_key(f"live-{index:03d}") for index in range(120)], _ago(1))
        old = [_key(f"old-{index:02d}") for index in range(10)]
        await _seed(store, old, _ago(40))
        from sqlalchemy import event

        selects: list[str] = []
        event.listen(
            store.engine.sync_engine,
            "before_cursor_execute",
            lambda conn, cursor, statement, *rest: selects.append(statement)
            if statement.lstrip().upper().startswith("SELECT")
            else None,
        )

        assert await store.count_idle(_ago(30)) == 10
        assert len(selects) == steps
        selects.clear()
        assert await store.list_idle(_ago(30), limit=5) == old[:5]
        assert len(selects) == steps
        selects.clear()
        assert await store.list_idle(_ago(30), after=old[4], limit=5) == old[5:]
        assert len(selects) == 1  # the records sought follow the cursor directly


@pytest.mark.asyncio
async def test_store_reads_idle_records_while_a_write_is_open(tmp_path) -> None:
    """On the session service's SQLite engine a transaction takes the write lock.

    The reads of the cleanup mark themselves read-only, so they neither wait
    for a save that is in progress nor hold one up.
    """
    from sqlalchemy import insert

    from google.adk.sessions import DatabaseSessionService

    service = DatabaseSessionService(
        db_url=f"sqlite+aiosqlite:///{tmp_path / 'sessions.db'}"
    )
    store = DatabaseThreadStore(service.db_engine)

    async def read_while_the_write_is_open() -> None:
        async with store.engine.begin() as pending_write:
            await pending_write.execute(
                insert(store._table).values(_rows([_key("pending")], _ago(40))[0])
            )
            assert await store.count_idle(_ago(30)) == 1
            assert await store.list_idle(_ago(30), limit=10) == [_key("old")]

    try:
        await _seed(store, [_key("old")], _ago(40))
        # ``asyncio.wait_for`` rather than ``asyncio.timeout``: Python 3.10,
        # which the tests also run on, has no ``asyncio.timeout``.
        await asyncio.wait_for(read_while_the_write_is_open(), 10)
        assert await store.count_idle(_ago(30)) == 2  # the save has gone through
    finally:
        await store.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_cleanup_leaves_concurrent_writes_untouched(kind, tmp_path):
    """Deleting in small batches must not hold up saves going on at the same time."""
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        await _seed(store, [_key(f"old-{index:04d}") for index in range(600)], _ago(40))
        saves: list[float] = []
        failures: list[BaseException] = []
        stop = asyncio.Event()

        async def writer() -> None:
            index = 0
            while not stop.is_set() and index < 400:
                started = time.monotonic()
                try:
                    await store.save(
                        _key(f"written-{index:04d}"),
                        f"thread-{index}",
                        _rollout(f"thread-{index}"),
                        "hash",
                        expected_version=None,
                    )
                except Exception as e:  # noqa: BLE001 - recorded, asserted below
                    failures.append(e)
                    return
                saves.append(time.monotonic() - started)
                index += 1
                await asyncio.sleep(0)

        writing = asyncio.create_task(writer())
        try:
            await run_cleanup(store, DELETE)
        finally:
            stop.set()
            await writing

        assert failures == []
        assert len(saves) >= 5, "the saves did not overlap the cleanup"
        assert max(saves) < 5.0, f"a save waited {max(saves):.2f}s behind the cleanup"
        remaining = await _remaining(store)
        assert all(key.session_id.startswith("written-") for key in remaining)
        assert len(remaining) == len(saves)


# ---------------------------------------------------------------------------
# the switch and the retention time
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("fresh_cleanup_state")
@pytest.mark.parametrize(
    ("mode", "ttl", "expected"),
    [
        (None, None, None),
        ("", None, None),
        ("off", None, None),
        (" OFF ", "nonsense", None),  # off stays off, whatever the retention time says
        ("dry-run", None, CleanupSettings("dry-run", 30 * DAY)),
        ("DELETE", "", CleanupSettings("delete", 30 * DAY)),
        ("dry-run", "86400", CleanupSettings("dry-run", DAY)),
        ("delete", str(45 * DAY), CleanupSettings("delete", 45 * DAY)),
        ("delete", " 2592000 ", CleanupSettings("delete", 30 * DAY)),
        ("nonsense", None, None),
        ("true", None, None),
        ("dry-run", "86399", None),  # under 24 hours is a configuration error
        ("delete", "0", None),
        ("delete", "-86400", None),
        ("dry-run", "1.5", None),
        ("dry-run", "two-days", None),
        ("delete", "", CleanupSettings("delete", 30 * DAY)),
    ],
)
def test_settings_come_from_the_environment(monkeypatch, mode, ttl, expected) -> None:
    if mode is not None:
        monkeypatch.setenv(CLEANUP_MODE_ENV, mode)
    if ttl is not None:
        monkeypatch.setenv(IDLE_TTL_SECONDS_ENV, ttl)

    assert load_settings() == expected


@pytest.mark.usefixtures("fresh_cleanup_state")
def test_settings_are_read_again_on_every_request(monkeypatch) -> None:
    assert load_settings() is None
    monkeypatch.setenv(CLEANUP_MODE_ENV, "dry-run")
    assert load_settings() == DRY_RUN
    monkeypatch.setenv(CLEANUP_MODE_ENV, "delete")
    assert load_settings() == DELETE
    monkeypatch.setenv(CLEANUP_MODE_ENV, "off")
    assert load_settings() is None


@pytest.mark.usefixtures("fresh_cleanup_state")
def test_an_invalid_setting_is_reported_once_per_value(monkeypatch) -> None:
    monkeypatch.setenv(CLEANUP_MODE_ENV, "purge")
    with _logs() as messages:
        assert load_settings() is None
        assert load_settings() is None
        monkeypatch.setenv(CLEANUP_MODE_ENV, "1")
        assert load_settings() is None
        monkeypatch.setenv(CLEANUP_MODE_ENV, "delete")
        monkeypatch.setenv(IDLE_TTL_SECONDS_ENV, "3600")
        assert load_settings() is None
        assert load_settings() is None
        monkeypatch.setenv(IDLE_TTL_SECONDS_ENV, "abc")
        assert load_settings() is None

    warnings = [
        m for m in messages if m.startswith("codex_thread_cleanup_config_invalid")
    ]
    assert len(warnings) == 4
    assert [m.split("name=")[1].split()[0] for m in warnings] == [
        CLEANUP_MODE_ENV,
        CLEANUP_MODE_ENV,
        IDLE_TTL_SECONDS_ENV,
        IDLE_TTL_SECONDS_ENV,
    ]
    # The rejected value is not echoed: a value pasted into the wrong variable
    # could be anything.
    assert all("purge" not in m and "abc" not in m for m in warnings)


# ---------------------------------------------------------------------------
# one cleanup run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_dry_run_counts_and_deletes_nothing(tmp_path, monkeypatch) -> None:
    async with _sqlite_store(tmp_path) as store:
        await _seed(store, [_key(f"old-{index}") for index in range(3)], _ago(40))
        await _seed(store, [_key("recent")], _ago(2))
        touched: list[Any] = []
        monkeypatch.setattr(store, "list_idle", lambda *a, **k: touched.append(1))
        monkeypatch.setattr(store, "delete_idle", lambda *a, **k: touched.append(1))

        with _logs() as messages:
            await run_cleanup(store, DRY_RUN)

        assert touched == []
        assert len(await _remaining(store)) == 4
    assert [
        m.split(" duration_ms=")[0]
        for m in messages
        if m.startswith("codex_thread_cleanup ")
    ] == ["codex_thread_cleanup mode=dry-run expired=3 deleted=0"]
    assert not [m for m in messages if m.startswith("codex_thread_cleanup_failed")]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_a_run_deletes_in_batches_of_100_with_a_pause_after_each(
    tmp_path, monkeypatch, kind
):
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        old = [_key(f"old-{index:04d}") for index in range(250)]
        await _seed(store, old, _ago(40))
        await _seed(store, [_key("recent")], _ago(2))
        calls: list[Any] = []
        committed: list[int] = []
        paused_at: list[int] = []

        async def after_batch(keys) -> None:
            committed.append(len(await _remaining(store)))

        async def pause() -> None:
            paused_at.append(len(await _remaining(store)))

        _batches(store, monkeypatch, calls=calls, after_delete=after_batch)
        monkeypatch.setattr(thread_cleanup, "_pause", pause)
        with _logs() as messages:
            await run_cleanup(store, DELETE)

        assert [len(call) for call in calls] == [100, 100, 50]
        # Each batch is committed on its own, and the pause follows the commit.
        assert committed == [151, 51, 1]
        assert paused_at == committed
        assert await _remaining(store) == [_key("recent")]
        assert [
            m.split(" duration_ms=")[0]
            for m in messages
            if m.startswith("codex_thread_cleanup ")
        ] == ["codex_thread_cleanup mode=delete expired=250 deleted=250"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", DB_KINDS)
async def test_a_run_stops_after_1000_records(tmp_path, kind):
    async with store_tests._make_store(kind, tmp_path) as store:
        assert isinstance(store, DatabaseThreadStore)
        await _seed(
            store, [_key(f"old-{index:04d}") for index in range(1200)], _ago(40)
        )

        with _logs() as messages:
            await run_cleanup(store, DELETE)

        assert len(await _remaining(store)) == 200
        assert [
            m.split(" duration_ms=")[0]
            for m in messages
            if m.startswith("codex_thread_cleanup ")
        ] == ["codex_thread_cleanup mode=delete expired=1200 deleted=1000"]


@pytest.mark.asyncio
async def test_a_run_ends_with_the_last_short_page(tmp_path, monkeypatch) -> None:
    async with _sqlite_store(tmp_path) as store:
        await _seed(store, [_key(f"old-{index}") for index in range(60)], _ago(40))
        calls: list[Any] = []
        listings: list[Any] = []
        original = store.list_idle

        async def recording_list(before, *, after=None, limit=500):
            listings.append(after)
            return await original(before, after=after, limit=limit)

        monkeypatch.setattr(store, "list_idle", recording_list)
        _batches(store, monkeypatch, calls=calls)
        with _logs() as messages:
            await run_cleanup(store, DELETE)

        assert [len(call) for call in calls] == [60]
        assert listings == [None]  # a short page is the end: nothing more is read
        assert await _remaining(store) == []
        assert [
            m.split(" duration_ms=")[0]
            for m in messages
            if m.startswith("codex_thread_cleanup ")
        ] == ["codex_thread_cleanup mode=delete expired=60 deleted=60"]


@pytest.mark.asyncio
async def test_a_run_deletes_nothing_when_another_process_got_there_first(
    tmp_path, monkeypatch
) -> None:
    async with _sqlite_store(tmp_path) as store:
        await _seed(store, [_key(f"old-{index}") for index in range(3)], _ago(40))
        original_list = store.list_idle
        original_delete = store.delete_idle

        async def emptied(before, *, after=None, limit=500):
            await original_delete(
                await original_list(before, after=after, limit=limit), before
            )
            return await original_list(before, after=after, limit=limit)

        monkeypatch.setattr(store, "list_idle", emptied)
        calls: list[Any] = []
        _batches(store, monkeypatch, calls=calls)
        with _logs() as messages:
            await run_cleanup(store, DELETE)

        assert calls == []
        assert [
            m.split(" duration_ms=")[0]
            for m in messages
            if m.startswith("codex_thread_cleanup ")
        ] == ["codex_thread_cleanup mode=delete expired=3 deleted=0"]


@pytest.mark.asyncio
async def test_a_run_keeps_a_record_written_after_it_was_listed(
    tmp_path, monkeypatch
) -> None:
    async with _sqlite_store(tmp_path) as store:
        keys = [_key(f"old-{index}") for index in range(5)]
        await _seed(store, keys, _ago(40))
        calls: list[Any] = []
        resumed = keys[2]

        async def session_returns(keys_of_batch) -> None:
            # Between the listing and the deletion its session saved a new rollout.
            await _age(store, resumed, _ago(0))

        _batches(store, monkeypatch, calls=calls, before_delete=session_returns)
        with _logs() as messages:
            await run_cleanup(store, DELETE)

        assert await _remaining(store) == [resumed]
        assert "codex_thread_cleanup mode=delete expired=5 deleted=4" in [
            m.split(" duration_ms=")[0]
            for m in messages
            if m.startswith("codex_thread_cleanup ")
        ]


@pytest.mark.asyncio
async def test_a_run_does_not_count_what_another_process_deleted_first(
    tmp_path, monkeypatch
) -> None:
    async with _sqlite_store(tmp_path) as store:
        keys = [_key("a"), _key("b"), _key("c")]
        await _seed(store, keys, _ago(40))
        calls: list[Any] = []

        async def other_process(keys_of_batch) -> None:
            await store.delete(keys_of_batch[0])

        _batches(store, monkeypatch, calls=calls, before_delete=other_process)
        with _logs() as messages:
            await run_cleanup(store, DELETE)

        assert await _remaining(store) == []
        assert "codex_thread_cleanup mode=delete expired=3 deleted=2" in [
            m.split(" duration_ms=")[0]
            for m in messages
            if m.startswith("codex_thread_cleanup ")
        ]


@pytest.mark.asyncio
async def test_a_failing_step_stops_the_run_with_a_warning(
    tmp_path, monkeypatch
) -> None:
    async with _sqlite_store(tmp_path) as store:
        await _seed(store, [_key(f"old-{index}") for index in range(150)], _ago(40))
        original = store.delete_idle
        state = {"batches": 0}

        async def failing_on_the_second_batch(keys, before):
            state["batches"] += 1
            if state["batches"] == 2:
                raise RuntimeError("simulated database failure")
            return await original(keys, before)

        monkeypatch.setattr(store, "delete_idle", failing_on_the_second_batch)
        with _logs() as messages:
            await run_cleanup(store, DELETE)

        # Batches are committed one by one: the first stays deleted.
        assert len(await _remaining(store)) == 50
        assert not [m for m in messages if m.startswith("codex_thread_cleanup ")]
        assert (
            messages.count(
                "codex_thread_cleanup_failed mode=delete error_type=RuntimeError"
            )
            == 1
        )


@pytest.mark.asyncio
async def test_a_failing_count_stops_a_dry_run_with_a_warning(
    tmp_path, monkeypatch
) -> None:
    async with _sqlite_store(tmp_path) as store:
        await _seed(store, [_key("old")], _ago(40))

        async def failing_count(before):
            raise OSError("simulated database failure")

        monkeypatch.setattr(store, "count_idle", failing_count)
        touched: list[Any] = []
        monkeypatch.setattr(store, "delete_idle", lambda *a, **k: touched.append(1))
        with _logs() as messages:
            await run_cleanup(store, DRY_RUN)

        assert touched == []
        assert len(await _remaining(store)) == 1
        assert (
            messages.count(
                "codex_thread_cleanup_failed mode=dry-run error_type=OSError"
            )
            == 1
        )


@pytest.mark.asyncio
async def test_the_retention_time_decides_what_is_idle(tmp_path) -> None:
    async with _sqlite_store(tmp_path) as store:
        await _seed(store, [_key("ten-days")], _ago(10))
        await _seed(store, [_key("forty-days")], _ago(40))

        await run_cleanup(store, CleanupSettings(mode="delete", idle_ttl=30 * DAY))

        assert await _remaining(store) == [_key("ten-days")]


# ---------------------------------------------------------------------------
# when a run starts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_run_is_requested_at_most_once_per_interval(
    tmp_path, monkeypatch
) -> None:
    async with _sqlite_store(tmp_path) as store:
        monkeypatch.setenv(CLEANUP_MODE_ENV, "delete")

        first = request_cleanup(store)

        assert first is not None
        await first
        assert request_cleanup(store) is None  # the interval has not passed
        thread_cleanup._last_run_at -= thread_cleanup.RUN_INTERVAL_SECONDS
        second = request_cleanup(store)
        assert second is not None
        await second


@pytest.mark.asyncio
async def test_only_one_run_at_a_time(tmp_path, monkeypatch) -> None:
    async with _sqlite_store(tmp_path) as store:
        monkeypatch.setenv(CLEANUP_MODE_ENV, "delete")
        entered, release = asyncio.Event(), asyncio.Event()
        original = thread_cleanup.run_cleanup

        async def slow_run(store_arg, settings):
            entered.set()
            await release.wait()
            await original(store_arg, settings)

        monkeypatch.setattr(thread_cleanup, "run_cleanup", slow_run)

        running = request_cleanup(store)
        assert running is not None
        await asyncio.wait_for(entered.wait(), 30)
        assert request_cleanup(store) is None
        thread_cleanup._last_run_at -= thread_cleanup.RUN_INTERVAL_SECONDS
        assert request_cleanup(store) is None
        release.set()
        await running
        thread_cleanup._last_run_at -= thread_cleanup.RUN_INTERVAL_SECONDS
        assert request_cleanup(store) is not None


@pytest.mark.asyncio
async def test_nothing_is_requested_while_the_switch_is_off(
    tmp_path, monkeypatch
) -> None:
    async with _sqlite_store(tmp_path) as store:
        ran: list[Any] = []
        monkeypatch.setattr(thread_cleanup, "run_cleanup", lambda *a: ran.append(1))

        assert request_cleanup(store) is None
        monkeypatch.setenv(CLEANUP_MODE_ENV, "bogus")
        assert request_cleanup(store) is None
        monkeypatch.setenv(CLEANUP_MODE_ENV, "dry-run")
        monkeypatch.setenv(IDLE_TTL_SECONDS_ENV, "60")
        assert request_cleanup(store) is None
        assert ran == []


@pytest.mark.asyncio
async def test_only_the_database_store_is_cleaned(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(CLEANUP_MODE_ENV, "delete")
    ran: list[Any] = []
    monkeypatch.setattr(thread_cleanup, "run_cleanup", lambda *a: ran.append(1))

    assert request_cleanup(InMemoryThreadStore()) is None  # type: ignore[arg-type]
    assert ran == []


@pytest.mark.asyncio
async def test_a_failed_run_is_not_repeated_before_the_interval(
    tmp_path, monkeypatch
) -> None:
    async with _sqlite_store(tmp_path) as store:
        monkeypatch.setenv(CLEANUP_MODE_ENV, "delete")

        async def failing_run(store_arg, settings):
            raise RuntimeError("simulated failure outside the run's own error handling")

        monkeypatch.setattr(thread_cleanup, "run_cleanup", failing_run)
        with contextlib.suppress(RuntimeError):
            await request_cleanup(store)

        assert request_cleanup(store) is None
        monkeypatch.setattr(thread_cleanup, "run_cleanup", lambda *a: asyncio.sleep(0))
        thread_cleanup._last_run_at -= thread_cleanup.RUN_INTERVAL_SECONDS
        later = request_cleanup(store)
        assert later is not None
        await later


# ---------------------------------------------------------------------------
# through the runtime
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_starts_the_cleanup_once_its_thread_record_is_saved(
    tmp_path, monkeypatch
) -> None:
    from veadk.runtime.codex.mcp_bridge import shutdown_bridge

    async with _sqlite_store(tmp_path) as store:
        send, _backend, _codex_class, _ = await tc._direct_session(
            monkeypatch, (tc.Round(text="answer", usage=(1, 1)),)
        )
        tc._use_thread_store(monkeypatch, store)
        monkeypatch.setenv(CLEANUP_MODE_ENV, "delete")
        expired = [_key(f"expired-{index}") for index in range(3)]
        await _seed(store, expired, _ago(40))
        try:
            assert await send("hello") is None
            running = thread_cleanup._running
            assert running is not None, "saving the thread record requested no cleanup"
            await running
        finally:
            await shutdown_bridge()

        remaining = await _remaining(store)
        assert len(remaining) == 1
        assert await store.current_version(remaining[0]) == 1


@pytest.mark.asyncio
async def test_a_turn_does_not_wait_for_the_cleanup_it_starts(
    tmp_path, monkeypatch
) -> None:
    from veadk.runtime.codex.mcp_bridge import shutdown_bridge

    async with _sqlite_store(tmp_path) as store:
        send, _backend, _codex_class, _ = await tc._direct_session(
            monkeypatch, (tc.Round(text="answer", usage=(1, 1)),)
        )
        tc._use_thread_store(monkeypatch, store)
        monkeypatch.setenv(CLEANUP_MODE_ENV, "delete")
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow_run(store_arg, settings):
            started.set()
            await finish.wait()

        monkeypatch.setattr(thread_cleanup, "run_cleanup", slow_run)
        try:
            assert await send("hello") is None  # the turn ends, the run unfinished
            running = thread_cleanup._running
            assert running is not None and not running.done()
            await asyncio.wait_for(started.wait(), 30)
        finally:
            finish.set()
            await shutdown_bridge()
        await running


@pytest.mark.asyncio
async def test_a_turn_with_an_in_memory_store_starts_no_cleanup(
    tmp_path, monkeypatch
) -> None:
    from veadk.runtime.codex.mcp_bridge import shutdown_bridge

    send, _backend, _codex_class, _ = await tc._direct_session(
        monkeypatch, (tc.Round(text="answer", usage=(1, 1)),)
    )
    tc._use_thread_store(monkeypatch, InMemoryThreadStore())
    monkeypatch.setenv(CLEANUP_MODE_ENV, "delete")
    requested: list[Any] = []
    monkeypatch.setattr(
        thread_cleanup, "request_cleanup", lambda store: requested.append(store)
    )
    try:
        assert await send("hello") is None
    finally:
        await shutdown_bridge()

    assert len(requested) == 1
    assert isinstance(requested[0], InMemoryThreadStore)


@pytest.mark.asyncio
async def test_a_session_returning_during_a_cleanup_run_starts_a_new_thread_next(
    tmp_path, monkeypatch
) -> None:
    """The one loss the cleanup can cause, and how the runtime behaves in it.

    A session whose record is listed as idle comes back before the deletion,
    and its turn is still running when the deletion lands. The turn itself is
    not disturbed; only its rollout is not saved. The turn after it starts a
    new thread, as any session without a record does.
    """
    from veadk.runtime.codex.mcp_bridge import shutdown_bridge

    fake_codex_sdk.install_openai_codex_stub()
    # Armed for one resume: the turn that is to be caught in the middle.
    armed, resumed, go_on = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class _PausingCodex(fake_codex_sdk.DirectDrivingCodex.configured()):
        async def thread_resume(self, thread_id: str, **kwargs: Any) -> Any:
            thread = await super().thread_resume(thread_id, **kwargs)
            if armed.is_set():
                armed.clear()
                resumed.set()
                await go_on.wait()
            return thread

    async with _sqlite_store(tmp_path) as store:
        send, _backend, codex_class, _ = await tc._direct_session(
            monkeypatch,
            tuple(tc.Round(text=f"answer {index}", usage=(1, 1)) for index in range(4)),
            codex_class=_PausingCodex,
        )
        tc._use_thread_store(monkeypatch, store)
        monkeypatch.setenv(CLEANUP_MODE_ENV, "delete")
        try:
            assert await send("first") is None
            assert await send("second") is None
            (key,) = await _remaining(store)
            await _age(store, key, _ago(40))  # the session then stayed away

            listed = asyncio.Event()
            proceed = asyncio.Event()
            original_list = store.list_idle

            async def pausing_list(before, *, after=None, limit=500):
                page = await original_list(before, after=after, limit=limit)
                if after is None:
                    listed.set()
                    await proceed.wait()
                return page

            monkeypatch.setattr(store, "list_idle", pausing_list)
            # Six hours on from the run the saves above requested.
            thread_cleanup._last_run_at -= thread_cleanup.RUN_INTERVAL_SECONDS
            cleanup = request_cleanup(store)
            assert cleanup is not None
            await asyncio.wait_for(listed.wait(), 30)

            armed.set()
            third = asyncio.create_task(send("third"))
            # The turn resumed the thread; its save is still ahead.
            await asyncio.wait_for(resumed.wait(), 30)
            proceed.set()
            await cleanup
            assert await _remaining(store) == []

            go_on.set()
            with tc._captured_runtime_logs() as records:
                assert await third is None
            messages = [record.getMessage() for record in records]
            assert (
                len([m for m in messages if m.startswith("codex_thread_save_conflict")])
                == 1
            )
            assert await send("fourth") is None
        finally:
            go_on.set()
            await shutdown_bridge()

        assert tc._starts_and_resumes(codex_class) == [(1, 0), (0, 1), (0, 1), (1, 0)]
        assert (
            await store.current_version(key) == 1
        )  # a fresh record, for the new thread


@pytest.mark.asyncio
async def test_a_session_returning_before_the_deletion_keeps_its_record(
    tmp_path, monkeypatch
) -> None:
    """A session that saved again after the listing is left alone by the deletion."""
    from veadk.runtime.codex.mcp_bridge import shutdown_bridge

    async with _sqlite_store(tmp_path) as store:
        send, _backend, codex_class, _ = await tc._direct_session(
            monkeypatch,
            (
                tc.Round(text="answer", usage=(1, 1)),
                tc.Round(text="again", usage=(1, 1)),
            ),
        )
        tc._use_thread_store(monkeypatch, store)
        monkeypatch.setenv(CLEANUP_MODE_ENV, "delete")
        try:
            assert await send("first") is None
            (key,) = await _remaining(store)
            await _age(store, key, _ago(40))
            listed = await store.list_idle(_ago(30), limit=10)
            assert listed == [key]

            assert await send("second") is None  # the session came back
            await store.delete_idle(listed, _ago(30))
        finally:
            await shutdown_bridge()

        assert await store.current_version(key) == 2
        assert tc._starts_and_resumes(codex_class) == [(1, 0), (0, 1)]
