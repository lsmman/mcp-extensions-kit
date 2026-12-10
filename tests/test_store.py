"""Tests for SQLiteStore. Time is controlled with a fake clock; races use real threads and files."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import math
import os
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import pytest

from mcp_extensions_kit.contracts import TaskRecord
from mcp_extensions_kit.store import SQLiteStore

T0 = 1_000_000.0
TTL_MS = 60_000
LEASE = 30.0


class Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def anyio_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return anyio.run(functools.partial(fn, *args, **kwargs))

    return wrapper


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "tasks.db"


@contextlib.asynccontextmanager
async def open_store(path: Path, clock: Callable[[], float]):
    store = SQLiteStore(path, clock=clock)
    try:
        yield store
    finally:
        await store.close()


def record(task_id: str = "t1", principal: str = "alice", **changes) -> TaskRecord:
    base = TaskRecord(
        task_id=task_id,
        principal=principal,
        tool="tool",
        arguments={"a": 1},
        status="working",
        created_at=T0,
        updated_at=T0,
        ttl_ms=TTL_MS,
    )
    return dataclasses.replace(base, **changes)


async def gather(*calls: Callable[[], Awaitable]) -> list:
    """Start every call at the same moment and return the results in order."""
    results: list = [None] * len(calls)
    gate = anyio.Event()

    async def run_one(index: int, call: Callable[[], Awaitable]) -> None:
        await gate.wait()
        results[index] = await call()

    async with anyio.create_task_group() as group:
        for index, call in enumerate(calls):
            group.start_soon(run_one, index, call)
        gate.set()
    return results


async def started(store: SQLiteStore, owner: str = "o1", task_id: str = "t1") -> TaskRecord:
    """Create a task and claim it."""
    await store.create_task(record(task_id))
    claimed = await store.claim_task(task_id, owner, LEASE)
    assert claimed is not None
    return claimed


# --- create / get / persistence ------------------------------------------------


@anyio_test
async def test_create_and_get_round_trip(db_path, clock):
    async with open_store(db_path, clock) as store:
        original = record(
            arguments={"nested": {"list": [1, 2.5, None, "é"]}},
            capabilities={"extensions": {"x": {}}},
            status_message="hello",
        )
        await store.create_task(original)
        assert await store.get_task("t1", "alice") == original


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "input_required"},
        {"status": "completed"},
        {"status": "failed"},
        {"status": "cancelled"},
        {"answers": {"k": {"action": "accept"}}},
        {"input_requests": {"k": {}}},
        {"result": {}},
        {"error": {}},
    ],
    ids=["input_required", "completed", "failed", "cancelled", "answers", "requests", "result", "error"],
)
@anyio_test
async def test_create_rejects_anything_but_a_fresh_working_record(db_path, clock, changes):
    async with open_store(db_path, clock) as store:
        with pytest.raises(ValueError):
            await store.create_task(record(**changes))
        assert await store.get_task("t1", "alice") is None


@anyio_test
async def test_create_rejects_duplicate_id_and_keeps_the_original(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record())
        with pytest.raises(ValueError):
            await store.create_task(record(principal="mallory", arguments={"a": 2}))
        kept = await store.get_task("t1", "alice")
        assert kept is not None and kept.arguments == {"a": 1}
        assert await store.get_task("t1", "mallory") is None


@anyio_test
async def test_principal_isolation_looks_like_unknown_id(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        await store.pause_task("t1", "o1", {"q": {"message": "?"}})
        before = await store.get_task("t1", "alice")
        assert await store.get_task("t1", "mallory") is None
        assert await store.get_task("nope", "alice") is None
        assert await store.add_answers("t1", "mallory", {"q": {"action": "accept"}}) is None
        assert await store.add_answers("nope", "alice", {"q": {"action": "accept"}}) is None
        assert await store.cancel_task("t1", "mallory") is None
        assert await store.cancel_task("nope", "alice") is None
        assert await store.get_task("t1", "alice") == before


@anyio_test
async def test_sql_is_parameterized(db_path, clock):
    evil = "x' OR '1'='1"
    async with open_store(db_path, clock) as store:
        await store.create_task(record(task_id=evil, principal=evil, tool="'; DROP TABLE tasks; --"))
        await store.create_task(record(task_id="t2", principal="bob"))
        assert await store.get_task("t1", evil) is None
        assert await store.get_task(evil, "bob") is None
        got = await store.get_task(evil, evil)
        assert got is not None and got.tool == "'; DROP TABLE tasks; --"
        assert await store.consume_once(evil, T0 + 10)
        assert not await store.consume_once(evil, T0 + 10)
        assert sorted(await store.claimable_tasks()) == sorted([evil, "t2"])


@anyio_test
async def test_data_survives_closing_and_reopening(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store, "o1")
        await store.create_task(record("t2"))
        await store.pause_task("t1", "o1", {"q1": {"message": "one"}, "q2": {"message": "two"}})
        await store.add_answers("t1", "alice", {"q1": {"action": "accept"}})
        assert await store.consume_once("tok", T0 + 100)
        await store.claim_task("t2", "o2", LEASE)
        saved_t1 = await store.get_task("t1", "alice")

    async with open_store(db_path, clock) as store:
        assert await store.get_task("t1", "alice") == saved_t1
        assert not await store.consume_once("tok", T0 + 100)  # token survived
        assert await store.claim_task("t2", "o3", LEASE) is None  # lease survived
        assert await store.renew_lease("t2", "o2", LEASE)
        # the used keys survived: q1 and q2 were used in the first round
        await store.add_answers("t1", "alice", {"q2": {"action": "accept"}})
        assert await store.claim_task("t1", "o4", LEASE) is not None
        with pytest.raises(ValueError):
            await store.pause_task("t1", "o4", {"q1": {"message": "again"}})
        assert await store.pause_task("t1", "o4", {"q3": {"message": "three"}})


@anyio_test
async def test_database_is_owner_only_even_with_a_permissive_umask(tmp_path, clock):
    path = tmp_path / "nested" / "deeper" / "tasks.db"
    old = os.umask(0)
    try:
        async with open_store(path, clock) as store:
            await store.create_task(record())
            await store.claim_task("t1", "o", LEASE)
            files = sorted(path.parent.glob("tasks.db*"))
            assert path in files
            for file in files:  # includes the -wal and -shm side files
                assert stat.S_IMODE(file.stat().st_mode) & 0o077 == 0, file
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        os.umask(old)


@anyio_test
async def test_existing_database_with_wide_permissions_is_tightened(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record())
    db_path.chmod(0o666)
    async with open_store(db_path, clock) as store:
        assert await store.get_task("t1", "alice") is not None
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX record locks")
@anyio_test
async def test_opening_a_second_store_keeps_the_first_connections_file_lock(
    db_path, clock, lock_seen_from_another_process
):
    # POSIX record locks belong to the process: closing any descriptor of the file drops them all.
    async with open_store(db_path, clock) as one, open_store(db_path, clock) as two:
        await one.consume_once("a", T0 + 60)  # opens the first connection
        assert lock_seen_from_another_process(db_path) == "locked"
        await two.is_consumed("b")  # first use of the second store opens its connection
        assert lock_seen_from_another_process(db_path) == "locked"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need extra rights on Windows")
@anyio_test
async def test_a_dangling_symlink_as_the_database_path_is_refused_clearly(tmp_path, clock):
    target = tmp_path / "volume" / "tasks.db"
    target.parent.mkdir()
    link = tmp_path / "tasks.db"
    link.symlink_to(target)
    async with open_store(link, clock) as store:
        with pytest.raises(ValueError, match="symlink"):
            await store.delete_expired()
    assert not target.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need extra rights on Windows")
@anyio_test
async def test_a_symlink_to_an_existing_database_file_still_works(tmp_path, clock):
    target = tmp_path / "volume" / "tasks.db"
    target.parent.mkdir()
    target.touch(mode=0o644)
    link = tmp_path / "tasks.db"
    link.symlink_to(target)
    async with open_store(link, clock) as store:
        await store.create_task(record())
        assert await store.get_task("t1", "alice") is not None
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@anyio_test
async def test_connection_settings(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record())
        conn = store._conn  # white-box: the pragmas are per connection
        assert conn is not None
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] > 0
        assert not conn.in_transaction


@anyio_test
async def test_close_is_idempotent_and_blocks_later_use(db_path, clock):
    store = SQLiteStore(db_path, clock=clock)
    await store.close()  # never used
    await store.close()
    store = SQLiteStore(db_path, clock=clock)
    await store.create_task(record())
    await store.close()
    await store.close()
    with pytest.raises(RuntimeError):
        await store.get_task("t1", "alice")


@anyio_test
async def test_json_is_stored_with_allow_nan_false(db_path, clock):
    async with open_store(db_path, clock) as store:
        with pytest.raises(ValueError):
            await store.create_task(record(arguments={"x": math.nan}))
        with pytest.raises(ValueError):
            await store.create_task(record(capabilities={"x": math.inf}))
        assert await store.get_task("t1", "alice") is None

        await started(store)
        with pytest.raises(ValueError):
            await store.finish_task("t1", "o1", result={"x": math.nan})
        with pytest.raises(ValueError):
            await store.finish_task("t1", "o1", error={"x": -math.inf})
        with pytest.raises(ValueError):
            await store.pause_task("t1", "o1", {"q": {"x": math.nan}})
        current = await store.get_task("t1", "alice")
        assert current is not None and current.status == "working"
        assert await store.renew_lease("t1", "o1", LEASE)  # lease is still held

        await store.pause_task("t1", "o1", {"q": {"message": "?"}})
        with pytest.raises(ValueError):
            await store.add_answers("t1", "alice", {"q": {"x": math.nan}})
        current = await store.get_task("t1", "alice")
        assert current is not None and current.status == "input_required" and current.answers == {}


# --- claim / renew / lease ---------------------------------------------------


@anyio_test
async def test_claim_gives_one_live_lease_at_a_time(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record())
        first = await store.claim_task("t1", "o1", LEASE)
        assert first is not None and first.status == "working"
        assert await store.claim_task("t1", "o2", LEASE) is None
        assert await store.claim_task("t1", "o1", LEASE) is None  # not even the holder
        clock.advance(LEASE - 1)
        assert await store.claim_task("t1", "o2", LEASE) is None
        clock.advance(1)  # lease_until > now is required to be live, so now == lease_until is free
        assert await store.claim_task("t1", "o2", LEASE) is not None


@anyio_test
async def test_claim_only_takes_working_tasks(db_path, clock):
    async with open_store(db_path, clock) as store:
        assert await store.claim_task("missing", "o", LEASE) is None
        await started(store)
        await store.pause_task("t1", "o1", {"q": {}})
        assert await store.claim_task("t1", "o2", LEASE) is None  # input_required

        await store.create_task(record("done"))
        await store.claim_task("done", "o", LEASE)
        await store.finish_task("done", "o", result={})
        assert await store.claim_task("done", "o2", LEASE) is None

        await store.create_task(record("gone"))
        await store.cancel_task("gone", "alice")
        assert await store.claim_task("gone", "o2", LEASE) is None


@pytest.mark.parametrize("lease", [0, -1, math.nan, math.inf])
@anyio_test
async def test_lease_seconds_must_be_positive_and_finite(db_path, clock, lease):
    async with open_store(db_path, clock) as store:
        await store.create_task(record())
        with pytest.raises(ValueError):
            await store.claim_task("t1", "o", lease)
        assert await store.claim_task("t1", "o", LEASE) is not None
        with pytest.raises(ValueError):
            await store.renew_lease("t1", "o", lease)
        assert await store.renew_lease("t1", "o", LEASE)


@anyio_test
async def test_renew_extends_the_lease_without_touching_updated_at(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        clock.advance(LEASE - 1)
        assert await store.renew_lease("t1", "o1", LEASE)
        clock.advance(LEASE - 1)  # past the original lease, inside the renewed one
        assert await store.claim_task("t1", "o2", LEASE) is None
        assert await store.renew_lease("t1", "o1", LEASE)
        task = await store.get_task("t1", "alice")
        assert task is not None and task.updated_at == T0


@anyio_test
async def test_claim_does_not_touch_updated_at(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record())
        clock.advance(5)
        task = await store.claim_task("t1", "o1", LEASE)
        assert task is not None and task.updated_at == T0


@anyio_test
async def test_renew_rejects_wrong_owner_unknown_task_and_wrong_status(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        assert not await store.renew_lease("t1", "other", LEASE)
        assert not await store.renew_lease("missing", "o1", LEASE)
        await store.pause_task("t1", "o1", {"q": {}})
        assert not await store.renew_lease("t1", "o1", LEASE)
        await store.create_task(record("t2"))
        assert not await store.renew_lease("t2", "o1", LEASE)  # never claimed


@anyio_test
async def test_stale_owner_cannot_renew_pause_or_finish_after_expiry(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store, "old")
        clock.advance(LEASE)  # lease ended, nobody took over yet
        before = await store.get_task("t1", "alice")
        assert not await store.renew_lease("t1", "old", LEASE)
        assert not await store.pause_task("t1", "old", {"q": {}})
        assert not await store.finish_task("t1", "old", result={"late": True})
        assert await store.get_task("t1", "alice") == before


@anyio_test
async def test_stale_owner_cannot_act_after_takeover(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store, "old")
        clock.advance(LEASE)
        assert await store.claim_task("t1", "new", LEASE) is not None
        before = await store.get_task("t1", "alice")
        assert not await store.renew_lease("t1", "old", LEASE)
        assert not await store.pause_task("t1", "old", {"q": {}})
        assert not await store.finish_task("t1", "old", result={"late": True})
        assert await store.get_task("t1", "alice") == before
        # the new owner is unaffected
        assert await store.renew_lease("t1", "new", LEASE)
        assert await store.finish_task("t1", "new", result={"ok": True})


@anyio_test
async def test_claimable_tasks_lists_free_working_tasks_oldest_first(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record("c", created_at=T0 + 3))
        await store.create_task(record("a", created_at=T0 + 1))
        await store.create_task(record("b", created_at=T0 + 2))
        await store.create_task(record("leased", created_at=T0))
        await store.claim_task("leased", "o", LEASE)
        await store.create_task(record("paused", created_at=T0))
        await store.claim_task("paused", "p", LEASE)
        await store.pause_task("paused", "p", {"q": {}})
        await store.create_task(record("done", created_at=T0))
        await store.claim_task("done", "d", LEASE)
        await store.finish_task("done", "d", result={})
        assert await store.claimable_tasks() == ["a", "b", "c"]
        assert await store.claimable_tasks(limit=2) == ["a", "b"]
        assert await store.claimable_tasks(limit=0) == []
        clock.advance(LEASE)  # the lease on "leased" ended
        assert await store.claimable_tasks() == ["leased", "a", "b", "c"]


# --- pause -------------------------------------------------------------------


@anyio_test
async def test_pause_moves_to_input_required_and_releases_the_lease(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        clock.advance(5)
        requests = {"q1": {"method": "elicitation/create", "params": {"message": "a"}}, "q2": {"x": 1}}
        assert await store.pause_task("t1", "o1", requests) is True
        task = await store.get_task("t1", "alice")
        assert task is not None
        assert task.status == "input_required"
        assert task.input_requests == requests
        assert task.answers == {}
        assert task.updated_at == T0 + 5
        assert await store.claimable_tasks() == []
        assert not await store.renew_lease("t1", "o1", LEASE)  # the lease is released


@anyio_test
async def test_pause_rejects_empty_requests_and_changes_nothing(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        before = await store.get_task("t1", "alice")
        with pytest.raises(ValueError):
            await store.pause_task("t1", "o1", {})
        assert await store.get_task("t1", "alice") == before
        assert await store.renew_lease("t1", "o1", LEASE)


@anyio_test
async def test_pause_rejects_wrong_owner_status_and_unknown_task(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        before = await store.get_task("t1", "alice")
        assert not await store.pause_task("t1", "other", {"q": {}})
        assert not await store.pause_task("missing", "o1", {"q": {}})
        assert await store.get_task("t1", "alice") == before
        await store.pause_task("t1", "o1", {"q": {}})
        assert not await store.pause_task("t1", "o1", {"q2": {}})  # already input_required


@anyio_test
async def test_pause_rejects_keys_used_in_any_round_even_after_answers_are_cleared(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store, "o1")
        await store.pause_task("t1", "o1", {"k1": {"n": 1}})
        await store.add_answers("t1", "alice", {"k1": {"action": "accept"}})
        await store.claim_task("t1", "o2", LEASE)
        assert await store.pause_task("t1", "o2", {"k2": {"n": 2}})  # clears the k1 answer
        task = await store.get_task("t1", "alice")
        assert task is not None and task.answers == {}
        await store.add_answers("t1", "alice", {"k2": {"action": "accept"}})
        await store.claim_task("t1", "o3", LEASE)

        before = await store.get_task("t1", "alice")
        for reused in ({"k1": {}}, {"k2": {}}, {"k3": {}, "k1": {}}):
            with pytest.raises(ValueError):
                await store.pause_task("t1", "o3", reused)
        assert await store.get_task("t1", "alice") == before  # nothing changed, k3 not recorded
        assert await store.renew_lease("t1", "o3", LEASE)  # lease untouched

        assert await store.pause_task("t1", "o3", {"k3": {"n": 3}})  # k3 was never recorded


@anyio_test
async def test_pause_with_stale_lease_returns_false_before_the_key_check(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store, "o1")
        await store.pause_task("t1", "o1", {"k1": {}})
        await store.add_answers("t1", "alice", {"k1": {}})
        await store.claim_task("t1", "o2", LEASE)
        clock.advance(LEASE)
        assert await store.pause_task("t1", "o2", {"k1": {}}) is False


@anyio_test
async def test_used_keys_are_per_task(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store, "o1", "t1")
        await started(store, "o2", "t2")
        assert await store.pause_task("t1", "o1", {"k": {}})
        assert await store.pause_task("t2", "o2", {"k": {}})


# --- add_answers -------------------------------------------------------------


async def paused(store: SQLiteStore, keys: list[str], task_id: str = "t1") -> None:
    await started(store, "o1", task_id)
    assert await store.pause_task(task_id, "o1", {key: {"ask": key} for key in keys})


@anyio_test
async def test_partial_answers_are_saved_and_the_last_one_resumes_the_task(db_path, clock):
    async with open_store(db_path, clock) as store:
        await paused(store, ["a", "b"])
        clock.advance(2)
        partial = await store.add_answers("t1", "alice", {"a": {"action": "accept", "content": {"v": 1}}})
        assert partial is not None
        assert partial.status == "input_required"
        assert partial.answers == {"a": {"action": "accept", "content": {"v": 1}}}
        assert set(partial.input_requests) == {"b"}
        assert partial.updated_at == T0 + 2
        assert await store.claimable_tasks() == []

        clock.advance(1)
        done = await store.add_answers("t1", "alice", {"b": {"action": "decline"}})
        assert done is not None
        assert done.status == "working"
        assert done.input_requests == {}
        assert done.answers == {"a": {"action": "accept", "content": {"v": 1}}, "b": {"action": "decline"}}
        assert done.updated_at == T0 + 3
        assert await store.get_task("t1", "alice") == done
        assert await store.claimable_tasks() == ["t1"]


@anyio_test
async def test_input_requests_shrink_as_answers_arrive(db_path, clock):
    keys = ["a", "b", "c"]
    requests = {key: {"ask": key} for key in keys}
    async with open_store(db_path, clock) as store:
        await paused(store, keys)
        clock.advance(1)
        first = await store.add_answers("t1", "alice", {"b": {"action": "accept", "n": 1}})
        assert first is not None
        assert first.input_requests == {"a": requests["a"], "c": requests["c"]}
        assert await store.get_task("t1", "alice") == first

        clock.advance(1)
        # answering an answered key again changes neither the first answer nor updated_at
        again = await store.add_answers("t1", "alice", {"b": {"action": "decline"}})
        assert again == first and again.updated_at == T0 + 1

        clock.advance(1)
        second = await store.add_answers("t1", "alice", {"a": {"action": "accept", "n": 2}})
        assert second is not None and second.status == "input_required"
        assert second.input_requests == {"c": requests["c"]}  # the remaining question is unchanged
        assert await store.get_task("t1", "alice") == second

    async with open_store(db_path, clock) as store:  # same after reopening the file
        assert await store.get_task("t1", "alice") == second
        clock.advance(1)
        last = await store.add_answers("t1", "alice", {"c": {"action": "accept", "n": 3}})
        assert last is not None and last.status == "working" and last.input_requests == {}
        assert last.answers == {
            "a": {"action": "accept", "n": 2},
            "b": {"action": "accept", "n": 1},
            "c": {"action": "accept", "n": 3},
        }
        assert await store.get_task("t1", "alice") == last
        # used keys still block reuse
        await store.claim_task("t1", "o2", LEASE)
        with pytest.raises(ValueError):
            await store.pause_task("t1", "o2", {"b": {}})


@anyio_test
async def test_first_answer_wins_and_unknown_keys_are_ignored(db_path, clock):
    async with open_store(db_path, clock) as store:
        await paused(store, ["a", "b"])
        await store.add_answers("t1", "alice", {"a": {"action": "accept", "content": {"v": 1}}})
        clock.advance(4)
        again = await store.add_answers(
            "t1", "alice", {"a": {"action": "decline"}, "zzz": {"action": "accept"}}
        )
        assert again is not None
        assert again.answers == {"a": {"action": "accept", "content": {"v": 1}}}  # no zzz, no overwrite
        assert again.status == "input_required"
        assert again.updated_at == T0  # nothing changed, so updated_at did not move

        mixed = await store.add_answers("t1", "alice", {"b": {"action": "cancel"}, "zzz": {}, "a": {}})
        assert mixed is not None
        assert mixed.answers == {"a": {"action": "accept", "content": {"v": 1}}, "b": {"action": "cancel"}}
        assert mixed.status == "working"


@anyio_test
async def test_answers_after_the_round_ends_are_ignored(db_path, clock):
    async with open_store(db_path, clock) as store:
        await paused(store, ["a"])
        first = await store.add_answers("t1", "alice", {"a": {"action": "accept"}})
        late = await store.add_answers("t1", "alice", {"a": {"action": "decline"}})
        assert late == first  # the task is working, so a duplicate changes nothing


@anyio_test
async def test_answers_to_tasks_that_are_not_waiting_change_nothing(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        working = await store.get_task("t1", "alice")
        assert await store.add_answers("t1", "alice", {"a": {"action": "accept"}}) == working
        await store.finish_task("t1", "o1", result={"ok": 1})
        done = await store.get_task("t1", "alice")
        assert await store.add_answers("t1", "alice", {"a": {"action": "accept"}}) == done


@anyio_test
async def test_answers_stay_until_the_next_pause_then_clear(db_path, clock):
    async with open_store(db_path, clock) as store:
        await paused(store, ["a"])
        await store.add_answers("t1", "alice", {"a": {"action": "accept"}})
        claimed = await store.claim_task("t1", "o2", LEASE)
        assert claimed is not None and claimed.answers == {"a": {"action": "accept"}}
        await store.renew_lease("t1", "o2", LEASE)
        again = await store.get_task("t1", "alice")
        assert again is not None and again.answers == {"a": {"action": "accept"}}
        await store.pause_task("t1", "o2", {"b": {}})
        cleared = await store.get_task("t1", "alice")
        assert cleared is not None and cleared.answers == {} and set(cleared.input_requests) == {"b"}


# --- finish ------------------------------------------------------------------


@anyio_test
async def test_finish_with_result_completes_and_clears_state(db_path, clock):
    async with open_store(db_path, clock) as store:
        await paused(store, ["a"])
        await store.add_answers("t1", "alice", {"a": {"action": "accept"}})
        await store.claim_task("t1", "o2", LEASE)
        clock.advance(7)
        assert await store.finish_task("t1", "o2", result={"content": []}, message="all done")
        task = await store.get_task("t1", "alice")
        assert task is not None
        assert task.status == "completed"
        assert task.result == {"content": []}
        assert task.error is None
        assert task.status_message == "all done"
        assert task.answers == {} and task.input_requests == {}
        assert task.updated_at == T0 + 7
        assert await store.claimable_tasks() == []
        assert not await store.renew_lease("t1", "o2", LEASE)


@anyio_test
async def test_finish_with_error_fails_the_task(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        assert await store.finish_task("t1", "o1", error={"code": -32603, "message": "boom"})
        task = await store.get_task("t1", "alice")
        assert task is not None and task.status == "failed"
        assert task.error == {"code": -32603, "message": "boom"} and task.result is None


@anyio_test
async def test_finish_accepts_empty_dict_as_a_value(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        assert await store.finish_task("t1", "o1", result={})
        task = await store.get_task("t1", "alice")
        assert task is not None and task.status == "completed" and task.result == {}


@anyio_test
async def test_finish_requires_exactly_one_of_result_and_error(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        before = await store.get_task("t1", "alice")
        with pytest.raises(ValueError):
            await store.finish_task("t1", "o1")
        with pytest.raises(ValueError):
            await store.finish_task("t1", "o1", result={}, error={})
        with pytest.raises(ValueError):  # checked before the lease, so a stale owner learns the same
            await store.finish_task("missing", "o1")
        assert await store.get_task("t1", "alice") == before
        assert await store.renew_lease("t1", "o1", LEASE)


@anyio_test
async def test_finish_rejects_wrong_owner_unknown_wrong_status_and_second_finish(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        assert not await store.finish_task("t1", "other", result={})
        assert not await store.finish_task("missing", "o1", result={})
        assert await store.finish_task("t1", "o1", result={"n": 1})
        assert not await store.finish_task("t1", "o1", result={"n": 2})
        task = await store.get_task("t1", "alice")
        assert task is not None and task.result == {"n": 1}

        await store.create_task(record("t2"))
        assert not await store.finish_task("t2", "o1", result={})  # never claimed
        await paused(store, ["a"], "t3")
        assert not await store.finish_task("t3", "o1", result={})  # input_required


# --- cancel ------------------------------------------------------------------


@anyio_test
async def test_cancel_a_working_task_releases_the_lease(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        clock.advance(3)
        task = await store.cancel_task("t1", "alice")
        assert task is not None
        assert task.status == "cancelled"
        assert task.updated_at == T0 + 3
        assert not await store.renew_lease("t1", "o1", LEASE)
        assert not await store.finish_task("t1", "o1", result={})
        assert not await store.pause_task("t1", "o1", {"q": {}})
        assert await store.claimable_tasks() == []


@anyio_test
async def test_cancel_an_input_required_task_clears_answers_and_requests(db_path, clock):
    async with open_store(db_path, clock) as store:
        await paused(store, ["a", "b"])
        await store.add_answers("t1", "alice", {"a": {"action": "accept"}})
        task = await store.cancel_task("t1", "alice")
        assert task is not None
        assert task.status == "cancelled" and task.answers == {} and task.input_requests == {}
        assert await store.add_answers("t1", "alice", {"b": {"action": "accept"}}) == task


@anyio_test
async def test_cancel_leaves_terminal_tasks_alone(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store)
        await store.finish_task("t1", "o1", result={"n": 1})
        done = await store.get_task("t1", "alice")
        clock.advance(5)
        assert await store.cancel_task("t1", "alice") == done

        await store.create_task(record("t2"))
        first = await store.cancel_task("t2", "alice")
        clock.advance(5)
        assert await store.cancel_task("t2", "alice") == first  # idempotent, updated_at unchanged

        await started(store, "o", "t3")
        await store.finish_task("t3", "o", error={"message": "x"})
        failed = await store.get_task("t3", "alice")
        assert await store.cancel_task("t3", "alice") == failed


# --- expiry ------------------------------------------------------------------


@anyio_test
async def test_expired_tasks_are_invisible_to_every_method_but_delete_expired(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record())
        await store.claim_task("t1", "o1", 10 * TTL_MS)  # the lease outlives the task
        await store.create_task(record("t2"))
        await paused(store, ["a"], "t3")
        clock.advance(TTL_MS / 1000 - 1)
        assert await store.get_task("t1", "alice") is not None  # still alive one second before
        clock.advance(1)  # now == created_at + ttl: expired

        assert await store.get_task("t1", "alice") is None
        assert await store.claim_task("t2", "o2", LEASE) is None
        assert not await store.renew_lease("t1", "o1", LEASE)
        assert not await store.pause_task("t1", "o1", {"q": {}})
        assert not await store.finish_task("t1", "o1", result={})
        assert await store.cancel_task("t1", "alice") is None
        assert await store.add_answers("t3", "alice", {"a": {"action": "accept"}}) is None
        assert await store.claimable_tasks() == []


@anyio_test
async def test_expiry_uses_each_tasks_own_ttl(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record("short", ttl_ms=1000))
        await store.create_task(record("long", ttl_ms=5000))
        clock.advance(1)
        assert await store.get_task("short", "alice") is None
        assert await store.get_task("long", "alice") is not None


@anyio_test
async def test_delete_expired_removes_only_expired_tasks(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record("old1", ttl_ms=1000))
        await store.create_task(record("old2", ttl_ms=2000))
        await store.create_task(record("fresh", ttl_ms=TTL_MS))
        assert await store.delete_expired() == []
        clock.advance(2)
        assert sorted(await store.delete_expired()) == ["old1", "old2"]
        assert await store.delete_expired() == []
        assert await store.get_task("fresh", "alice") is not None
        await store.create_task(record("old1"))  # the id is free again


@anyio_test
async def test_delete_expired_keeps_a_task_while_its_lease_is_live(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record("t1", ttl_ms=10_000))
        await store.claim_task("t1", "o1", 100)
        clock.advance(20)  # task expired, lease still live for 80 more seconds
        assert await store.delete_expired() == []
        clock.advance(79)
        assert await store.delete_expired() == []
        clock.advance(1)  # lease_until == now: no longer live
        assert await store.delete_expired() == ["t1"]


@anyio_test
async def test_delete_expired_also_deletes_used_keys(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record("t1", ttl_ms=10_000))
        await store.claim_task("t1", "o1", LEASE)
        await store.pause_task("t1", "o1", {"k": {}})
        clock.advance(20)
        assert await store.delete_expired() == ["t1"]
        await store.create_task(record("t1", created_at=clock.now))  # same id, fresh task
        await store.claim_task("t1", "o2", LEASE)
        assert await store.pause_task("t1", "o2", {"k": {}})  # the old key is forgotten


# --- consume_once ------------------------------------------------------------


@anyio_test
async def test_consume_once_has_one_winner_per_token(db_path, clock):
    async with open_store(db_path, clock) as store:
        assert await store.consume_once("a", T0 + 10) is True
        assert await store.consume_once("a", T0 + 10) is False
        assert await store.consume_once("a", T0 + 99) is False  # a later expiry doesn't reopen it
        assert await store.consume_once("b", T0 + 10) is True


@anyio_test
async def test_consume_once_refuses_tokens_that_are_already_expired(db_path, clock):
    async with open_store(db_path, clock) as store:
        assert await store.consume_once("a", T0 - 1) is False
        assert await store.consume_once("a", T0) is False  # expires_at <= now
        assert await store.consume_once("a", T0 + 5) is True  # the refusal left no row behind


@anyio_test
async def test_consume_once_row_is_never_reused_before_its_expiry(db_path, clock):
    async with open_store(db_path, clock) as store:
        assert await store.consume_once("a", T0 + 10)
        clock.advance(9)
        assert await store.delete_expired() == []  # cleanup must not free a live token
        assert not await store.consume_once("a", T0 + 100)
        clock.advance(1)  # expires_at == now: the first use has expired
        assert await store.consume_once("a", clock.now + 10)  # allowed again, with the new expiry
        assert not await store.consume_once("a", clock.now + 10)


@anyio_test
async def test_delete_expired_removes_expired_tokens_only(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.consume_once("short", T0 + 5)
        await store.consume_once("long", T0 + 50)
        clock.advance(5)
        await store.delete_expired()
        assert not await store.consume_once("long", T0 + 100)
        assert await store.consume_once("short", T0 + 100)


@anyio_test
async def test_is_consumed_reports_live_consumed_tokens_only(db_path, clock):
    async with open_store(db_path, clock) as store:
        assert await store.is_consumed("a") is False  # unknown token
        assert await store.consume_once("a", T0 + 10)
        assert await store.is_consumed("a") is True
        assert await store.is_consumed("b") is False
        clock.advance(10 - 1)
        assert await store.is_consumed("a") is True
        clock.advance(1)  # expires_at == now: no longer live
        assert await store.is_consumed("a") is False


@anyio_test
async def test_is_consumed_sees_another_instances_commit_at_once(db_path, clock):
    async with open_store(db_path, clock) as one, open_store(db_path, clock) as two:
        assert await one.is_consumed("a") is False  # opens the first connection
        assert await two.is_consumed("a") is False
        assert await two.consume_once("a", T0 + 10)
        assert await one.is_consumed("a") is True


@anyio_test
async def test_is_consumed_is_false_after_delete_expired(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.consume_once("a", T0 + 5)
        await store.consume_once("b", T0 + 50)
        clock.advance(5)
        await store.delete_expired()
        assert await store.is_consumed("a") is False
        assert await store.is_consumed("b") is True


@anyio_test
async def test_is_consumed_stays_false_for_a_refused_expired_token(db_path, clock):
    async with open_store(db_path, clock) as store:
        assert await store.consume_once("a", T0) is False  # already expired
        assert await store.is_consumed("a") is False


@anyio_test
async def test_is_consumed_does_not_insert_or_extend_anything(db_path, clock):
    async with open_store(db_path, clock) as store:
        assert await store.is_consumed("a") is False
        assert await store.consume_once("a", T0 + 10)  # the earlier check did not take the token
        assert await store.is_consumed("a") is True
        assert await store.is_consumed("a") is True
        clock.advance(10)
        assert await store.is_consumed("a") is False  # repeated checks did not extend the expiry
        assert await store.consume_once("a", clock.now + 10)  # and the row is free to reuse


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
@anyio_test
async def test_consume_once_rejects_non_finite_expiry(db_path, clock, bad):
    async with open_store(db_path, clock) as store:
        with pytest.raises(ValueError):
            await store.consume_once("a", bad)
        assert await store.consume_once("a", T0 + 10)


# --- races: real threads, two stores on one file --------------------------------


@anyio_test
async def test_claim_task_has_exactly_one_winner(db_path, clock):
    async with open_store(db_path, clock) as one, open_store(db_path, clock) as two:
        await one.create_task(record())
        stores = [one, two]
        calls = [
            functools.partial(stores[i % 2].claim_task, "t1", f"owner-{i}", LEASE) for i in range(40)
        ]
        results = await gather(*calls)
        winners = [r for r in results if r is not None]
        assert len(winners) == 1


@anyio_test
async def test_consume_once_has_exactly_one_winner(db_path, clock):
    async with open_store(db_path, clock) as one, open_store(db_path, clock) as two:
        stores = [one, two]
        calls = [functools.partial(stores[i % 2].consume_once, "tok", T0 + 100) for i in range(40)]
        results = await gather(*calls)
        assert results.count(True) == 1
        assert results.count(False) == 39


@anyio_test
async def test_concurrent_partial_answers_lose_nothing(db_path, clock):
    keys = [f"k{i}" for i in range(16)]
    async with open_store(db_path, clock) as one, open_store(db_path, clock) as two:
        await paused(one, keys)
        stores = [one, two]
        calls = [
            functools.partial(
                stores[i % 2].add_answers, "t1", "alice", {key: {"action": "accept", "content": {"i": i}}}
            )
            for i, key in enumerate(keys)
        ]
        results = await gather(*calls)
        assert all(r is not None for r in results)
        # the one call that saved the last answer saw the task move to working
        assert sum(r.status == "working" for r in results) == 1
        final = await one.get_task("t1", "alice")
        assert final is not None
        assert final.status == "working" and final.input_requests == {}
        assert final.answers == {key: {"action": "accept", "content": {"i": i}} for i, key in enumerate(keys)}


@anyio_test
async def test_concurrent_duplicate_answers_keep_exactly_the_first(db_path, clock):
    async with open_store(db_path, clock) as one, open_store(db_path, clock) as two:
        await paused(one, ["a", "b"])
        stores = [one, two]
        calls = [
            functools.partial(stores[i % 2].add_answers, "t1", "alice", {"a": {"action": "accept", "n": i}})
            for i in range(20)
        ]
        results = await gather(*calls)
        final = await one.get_task("t1", "alice")
        assert final is not None and set(final.answers) == {"a"}
        winner = final.answers["a"]["n"]
        for r in results:  # every caller saw that same winner
            assert r is not None and r.answers["a"]["n"] == winner


@anyio_test
async def test_cancel_racing_finish_leaves_one_consistent_terminal_state(db_path, clock):
    async with open_store(db_path, clock) as one, open_store(db_path, clock) as two:
        for i in range(30):
            task_id = f"t{i}"
            await one.create_task(record(task_id))
            await one.claim_task(task_id, "o", LEASE)
            finished, cancelled = await gather(
                functools.partial(one.finish_task, task_id, "o", result={"i": i}),
                functools.partial(two.cancel_task, task_id, "alice"),
            )
            final = await one.get_task(task_id, "alice")
            assert final is not None
            assert cancelled is not None and cancelled.status in {"completed", "cancelled"}
            assert final.answers == {} and final.input_requests == {}
            assert not await one.renew_lease(task_id, "o", LEASE)  # no lease survives either way
            if finished:
                assert final.status == "completed" and final.result == {"i": i}
            else:
                assert final.status == "cancelled" and final.result is None and final.error is None
            assert cancelled.status == final.status


@anyio_test
async def test_many_mixed_callers_on_one_store_do_not_collide(db_path, clock):
    async with open_store(db_path, clock) as store:
        for i in range(10):
            await store.create_task(record(f"t{i}"))
        calls: list[Callable[[], Awaitable]] = []
        for i in range(10):
            calls.append(functools.partial(store.claim_task, f"t{i}", f"o{i}", LEASE))
            calls.append(functools.partial(store.get_task, f"t{i}", "alice"))
            calls.append(functools.partial(store.claimable_tasks))
            calls.append(functools.partial(store.consume_once, f"tok{i}", T0 + 10))
        await gather(*calls)
        assert await store.claimable_tasks() == []
        assert not store._conn.in_transaction  # type: ignore[union-attr]


def _hold_write_lock(path: Path) -> sqlite3.Connection:
    """Take the database write lock from outside the store, as another process would."""
    blocker = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    blocker.execute("BEGIN IMMEDIATE")
    return blocker


@anyio_test
async def test_the_clock_is_read_after_the_write_lock_is_acquired(db_path, clock):
    async with open_store(db_path, clock) as store:
        await started(store, "o1")
        blocker = _hold_write_lock(db_path)

        async def release_after_the_lease_ended() -> None:
            await anyio.sleep(0.3)
            clock.advance(LEASE + 1)  # time passes while the store waits for the lock
            await anyio.to_thread.run_sync(blocker.execute, "COMMIT")

        async with anyio.create_task_group() as group:
            group.start_soon(release_after_the_lease_ended)
            # called while the lease is live, but the lock is only granted after it ended
            assert await store.renew_lease("t1", "o1", LEASE) is False
        blocker.close()


@anyio_test
async def test_database_work_does_not_block_the_event_loop(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record())
        blocker = _hold_write_lock(db_path)
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            while True:
                await anyio.sleep(0.01)
                ticks += 1

        async def release() -> None:
            await anyio.sleep(0.4)
            await anyio.to_thread.run_sync(blocker.execute, "COMMIT")

        async with anyio.create_task_group() as group:
            group.start_soon(ticker)
            group.start_soon(release)
            claimed = await store.claim_task("t1", "o1", LEASE)  # waits ~0.4s for the lock
            group.cancel_scope.cancel()
        blocker.close()
        assert claimed is not None
        assert ticks >= 5


@anyio_test
async def test_a_cancelled_caller_leaves_the_store_consistent_and_usable(db_path, clock):
    """Cancelling the await does not stop the thread: the write may still commit afterwards."""
    async with open_store(db_path, clock) as store:
        await started(store, "o1")
        blocker = _hold_write_lock(db_path)

        async def release() -> None:
            await anyio.sleep(0.4)
            await anyio.to_thread.run_sync(blocker.execute, "COMMIT")

        async with anyio.create_task_group() as group:
            group.start_soon(release)
            with anyio.move_on_after(0.05) as scope:
                await store.finish_task("t1", "o1", result={"ok": True})
        blocker.close()
        assert scope.cancel_called

        # the write committed even though its caller was cancelled, and the record is whole
        task = await store.get_task("t1", "alice")
        assert task is not None and task.status == "completed" and task.result == {"ok": True}
        # the connection is not left inside a transaction and keeps working
        assert not store._conn.in_transaction  # type: ignore[union-attr]
        await store.create_task(record("t2"))
        assert await store.claim_task("t2", "o2", LEASE) is not None


@anyio_test
async def test_a_caller_cancelled_before_its_turn_does_nothing(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record())
        with anyio.CancelScope() as scope:
            scope.cancel()
            await store.claim_task("t1", "o1", LEASE)
        # either outcome is legal (the thread may not have started), but the store must be coherent
        claimed_by_first = await store.claim_task("t1", "o2", LEASE)
        assert claimed_by_first is not None or await store.renew_lease("t1", "o1", LEASE)
        assert not store._conn.in_transaction  # type: ignore[union-attr]


_RACER = """
import sys, time
import anyio
from mcp_extensions_kit.store import SQLiteStore

path, start, name = sys.argv[1], float(sys.argv[2]), sys.argv[3]

async def main():
    store = SQLiteStore(path, clock=lambda: 1_000_000.0)
    await store.get_task("warm-up", "nobody")  # open the connection before the starting gun
    while time.time() < start:
        await anyio.sleep(0.0005)
    claimed = await store.claim_task("t1", "owner-" + name, 30)
    consumed = await store.consume_once("tok", 1_000_100.0)
    await store.close()
    print(int(claimed is not None), int(consumed))

anyio.run(main)
"""


def test_separate_processes_agree_on_one_winner(db_path):
    async def prepare() -> None:
        async with open_store(db_path, Clock()) as store:
            await store.create_task(record())

    anyio.run(prepare)
    start = time.time() + 1.5
    procs = [
        subprocess.Popen(
            [sys.executable, "-I", "-c", _RACER, str(db_path), repr(start), str(i)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(6)
    ]
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err
        outputs.append(out.split())
    assert sum(int(claimed) for claimed, _ in outputs) == 1
    assert sum(int(consumed) for _, consumed in outputs) == 1


@anyio_test
async def test_first_versioned_task_migrates_and_inserts_atomically(db_path, clock):
    async with open_store(db_path, clock) as store:
        await store.create_task(record("old"))
        with sqlite3.connect(db_path) as db:
            db.execute("""
                CREATE TRIGGER reject_example BEFORE INSERT ON tasks WHEN NEW.task_id = 'reject'
                BEGIN SELECT RAISE(ABORT, 'rejected'); END
            """)
        with pytest.raises(sqlite3.IntegrityError, match="rejected"):
            await store.create_task(record("reject", graph_version="v1"))
        with sqlite3.connect(db_path) as db:
            assert "graph_version" not in {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
        await store.create_task(record("new", graph_version="v1"))
        with sqlite3.connect(db_path) as db:
            assert dict(db.execute("SELECT task_id, graph_version FROM tasks")) == {"old": None, "new": "v1"}
