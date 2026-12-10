"""Tests for TaskManager.

Everything runs on a real SQLiteStore in tmp_path, wrapped by FaultStore, which can inject failures and
hooks. Runners are small fakes written here (graph.py is not imported). The wall clock is a fake `Clock`
wherever a test needs to move time; lease renewal and the lease watchdog measure real time, so tests
that exercise them use a short real lease with the real clock. Waiting is done on events with a timeout;
`wait_status` polls a durable status through the store, bounded by the same timeout.
"""

from __future__ import annotations

import contextlib
import copy
import datetime
import functools
import json
import logging
import re
import time
import types
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.shared.exceptions import MCPError

from mcp_extensions_kit import tasks
from mcp_extensions_kit.contracts import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    MISSING_CAPABILITY,
    TASKS,
    CallInfo,
    Completed,
    NeedsInput,
    TaskRecord,
    text_result,
)
from mcp_extensions_kit.elicitation import FormRequest, UrlRequest
from mcp_extensions_kit.store import SQLiteStore
from mcp_extensions_kit.tasks import TaskManager

T0 = 1_000_000.0
TTL_MS = 3_600_000
POLL_MS = 2_500
LEASE = 30.0
WAIT = 10.0  # upper bound for every wait; a healthy run takes milliseconds

TASKS_CAPS = {"extensions": {TASKS: {}}}
FORM_CAPS = {"extensions": {TASKS: {}}, "elicitation": {}}
URL_CAPS = {"extensions": {TASKS: {}}, "elicitation": {"form": {}, "url": {}}}

FORM = FormRequest(
    "Name?", {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
).to_wire()
URL = UrlRequest("Pay here", "https://example.com/pay").to_wire()


def accept(name: str = "Ann") -> dict[str, Any]:
    return {"action": "accept", "content": {"name": name}}


def anyio_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return anyio.run(functools.partial(fn, *args, **kwargs))

    return wrapper


class Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "tasks.db"


@pytest.fixture(autouse=True)
def fast_loops(monkeypatch):
    """Short loop timings so that tests need no long waits."""
    monkeypatch.setattr(tasks, "_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(tasks, "_CLEANUP_INTERVAL", 0.05)
    monkeypatch.setattr(tasks, "_BACKOFF_BASE", 0.01)
    monkeypatch.setattr(tasks, "_BACKOFF_MAX", 0.05)
    monkeypatch.setattr(tasks, "_QUARANTINE_SECONDS", 0.05)


# --- Store wrapper that injects failures --------------------------------------------------------------


@dataclass
class Fault:
    exc: BaseException
    commit: bool  # True: the call is applied first and the error is raised afterwards
    times: int
    when: Callable[..., bool] | None


class Boom(Exception):
    pass


class FaultStore:
    """Delegates to a real store. Can fail a call (before or after it commits), run hooks around it,
    or replace its result."""

    def __init__(self, inner: SQLiteStore) -> None:
        self.inner = inner
        self.args: dict[str, list[tuple]] = defaultdict(list)
        self.results: dict[str, list[Any]] = defaultdict(list)
        self.done: Counter[str] = Counter()
        self.calls: Counter[str] = Counter()
        self.faults: dict[str, list[Fault]] = defaultdict(list)
        self.before: dict[str, Callable[..., Awaitable]] = {}
        self.after: dict[str, Callable[[Any], Awaitable]] = {}
        self.overrides: dict[str, Any] = {}
        self._waiters: list[tuple[str, int, anyio.Event]] = []

    def fail(self, name, exc, *, commit=False, times=1, when=None) -> None:
        self.faults[name].append(Fault(exc, commit, times, when))

    async def wait_done(self, name: str, count: int) -> None:
        """Return once `count` calls of `name` have finished (successfully or not)."""
        if self.done[name] >= count:
            return
        event = anyio.Event()
        self._waiters.append((name, count, event))
        with anyio.fail_after(WAIT):
            await event.wait()

    def _next_fault(self, name, args, kwargs) -> Fault | None:
        for fault in self.faults[name]:
            if fault.times > 0 and (fault.when is None or fault.when(*args, **kwargs)):
                fault.times -= 1
                return fault
        return None

    def __getattr__(self, name: str):
        target = getattr(self.inner, name)

        async def call(*args, **kwargs):
            self.calls[name] += 1
            self.args[name].append(args)
            try:
                hook = self.before.pop(name, None)
                if hook is not None:
                    await hook(*args, **kwargs)
                fault = self._next_fault(name, args, kwargs)
                if fault is not None and not fault.commit:
                    raise fault.exc
                result = self.overrides[name] if name in self.overrides else await target(*args, **kwargs)
                self.results[name].append(result)
                if fault is not None:
                    raise fault.exc
                hook = self.after.pop(name, None)
                if hook is not None:
                    await hook(result)
                return result
            finally:
                self.done[name] += 1
                for waiter in [w for w in self._waiters if w[0] == name and self.done[name] >= w[1]]:
                    self._waiters.remove(waiter)
                    waiter[2].set()

        return call


@contextlib.asynccontextmanager
async def open_store(path: Path, clock: Callable[[], float]):
    inner = SQLiteStore(path, clock=clock)
    try:
        yield FaultStore(inner)
    finally:
        await inner.close()


def make_manager(store, runners, clock, **kwargs) -> TaskManager:
    kwargs.setdefault("ttl_ms", TTL_MS)
    kwargs.setdefault("poll_interval_ms", POLL_MS)
    kwargs.setdefault("lease_seconds", LEASE)
    return TaskManager(store, runners, clock=clock, **kwargs)


def call(tool="job", arguments=None, principal="alice", capabilities=None) -> CallInfo:
    return CallInfo(
        tool,
        {"n": 1} if arguments is None else arguments,
        principal,
        TASKS_CAPS if capabilities is None else capabilities,
    )


def raw_record(task_id: str, tool: str = "job", **changes) -> TaskRecord:
    base = dict(
        task_id=task_id,
        principal="alice",
        tool=tool,
        arguments={},
        status="working",
        created_at=T0,
        updated_at=T0,
        ttl_ms=60_000,
    )
    return TaskRecord(**{**base, **changes})  # type: ignore[arg-type]


def ok(text: str = "done") -> Completed:
    return Completed(
        {"resultType": "complete", "content": [{"type": "text", "text": text}], "isError": False}
    )


def result_text(wire: dict) -> str:
    return wire["result"]["content"][0]["text"]


# --- Fake runners -------------------------------------------------------------------------------------


class Runner:
    """A Runner built from an async function. Records copies of what advance() received."""

    def __init__(self, fn) -> None:
        self.fn = fn
        self.calls: list[tuple[str, dict, dict]] = []

    async def advance(self, run_id, arguments, answers):
        self.calls.append((run_id, copy.deepcopy(arguments), copy.deepcopy(dict(answers))))
        return await self.fn(run_id, arguments, answers)


async def finish_now(run_id, arguments, answers):
    return ok()


async def ask_then_finish(run_id, arguments, answers):
    if "q1" not in answers:
        return NeedsInput({"q1": FORM})
    reply = answers["q1"]
    name = (reply.get("content") or {}).get("name", reply["action"])
    return ok(f"hello {name}")


async def ask_two_then_finish(run_id, arguments, answers):
    if not {"a", "b"} <= set(answers):
        return NeedsInput({"a": FORM, "b": FORM})
    return ok(json.dumps({key: answers[key] for key in sorted(answers)}))


class Hold:
    """Blocks the first call until `release` is set. Later calls finish at once."""

    def __init__(self, *, swallow: bool = False) -> None:
        self.entered = anyio.Event()
        self.release = anyio.Event()
        self.cancelled = anyio.Event()
        self.swallow = swallow
        self.calls = 0

    async def __call__(self, run_id, arguments, answers):
        self.calls += 1
        if self.calls > 1:
            return ok("second")
        self.entered.set()
        try:
            await self.release.wait()
        except anyio.get_cancelled_exc_class():
            self.cancelled.set()
            if not self.swallow:
                raise
            return ok("LATE")  # a runner that swallows its cancellation
        return ok("held")


async def wait_status(store, task_id: str, principal: str, *statuses: str) -> TaskRecord:
    """Poll a durable status through the store. Bounded by WAIT."""
    with anyio.fail_after(WAIT):
        while True:
            record = await store.get_task(task_id, principal)
            if record is not None and record.status in statuses:
                return record
            await anyio.sleep(0.005)


async def error_of(awaitable) -> tuple[int, str, Any]:
    with pytest.raises(MCPError) as info:
        await awaitable
    return info.value.code, info.value.message, info.value.data


ACK = {"resultType": "complete"}
TOOL_FAILED = text_result("The tool failed. It might have done part of its work.", is_error=True)

# --- create -------------------------------------------------------------------------------------------


@anyio_test
async def test_create_returns_flat_task_after_commit(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(Hold())}, clock)
        committed: list[bool] = []
        captured: list[TaskRecord] = []

        async def after_create(result):
            committed.append(True)

        async def before_create(record):
            captured.append(record)

        store.after["create_task"] = after_create
        store.before["create_task"] = before_create
        async with manager.run():
            info = call(arguments={"n": 1, "nested": {"a": [1]}}, capabilities=FORM_CAPS)
            created = await manager.create(info)
            assert committed  # create_task had finished before the id was returned
            assert set(created) == {
                "resultType",
                "taskId",
                "status",
                "createdAt",
                "lastUpdatedAt",
                "ttlMs",
                "pollIntervalMs",
            }
            assert created["resultType"] == "task"
            assert created["status"] == "working"
            assert created["ttlMs"] == TTL_MS
            assert created["pollIntervalMs"] == POLL_MS
            assert created["createdAt"] == created["lastUpdatedAt"] == "1970-01-12T13:46:40.000Z"
            assert re.fullmatch(r"[A-Za-z0-9_-]{43}", created["taskId"])  # token_urlsafe(32)

            record = await store.inner.get_task(created["taskId"], "alice")
            assert record is not None and record.tool == "job" and record.principal == "alice"
            assert record.arguments == info.arguments
            assert record.capabilities == FORM_CAPS
            # The stored copies must not alias the caller's objects.
            assert captured[0].arguments is not info.arguments
            assert captured[0].arguments["nested"] is not info.arguments["nested"]
            assert captured[0].capabilities is not info.capabilities


@anyio_test
async def test_create_ids_are_distinct(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        async with manager.run():
            ids = {(await manager.create(call()))["taskId"] for _ in range(20)}
        assert len(ids) == 20


@anyio_test
async def test_create_without_runner_is_a_server_bug(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        async with manager.run():
            with pytest.raises(ValueError):
                await manager.create(call(tool="other"))
        assert store.calls["create_task"] == 0


@anyio_test
@pytest.mark.parametrize(
    "caps",
    [{}, {"extensions": {}}, {"extensions": {TASKS: {"revision": "1"}}}, {"extensions": {TASKS: None}}],
)
async def test_create_requires_the_tasks_extension_on_this_request(db_path, clock, caps):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        async with manager.run():
            code, _, data = await error_of(manager.create(call(capabilities=caps)))
        assert code == MISSING_CAPABILITY
        assert data == {"requiredCapabilities": {"extensions": {TASKS: {}}}}
        assert store.calls["create_task"] == 0


@anyio_test
async def test_create_accepts_an_empty_declaration(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        async with manager.run():
            created = await manager.create(call(capabilities={"extensions": {TASKS: {}}}))
        assert created["resultType"] == "task"


@anyio_test
async def test_create_needs_an_active_run(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        with pytest.raises(RuntimeError):
            await manager.create(call())
        async with manager.run():
            pass
        with pytest.raises(RuntimeError):
            await manager.create(call())
        assert store.calls["create_task"] == 0


@anyio_test
async def test_create_cancelled_returns_no_id_but_the_task_may_exist(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        entered = anyio.Event()

        async def stuck_after_commit(result):
            entered.set()
            await anyio.sleep_forever()

        store.after["create_task"] = stuck_after_commit
        returned: list[Any] = []

        async def caller():
            returned.append(await manager.create(call()))

        async with manager.run():
            async with anyio.create_task_group() as group:
                group.start_soon(caller)
                with anyio.fail_after(WAIT):
                    await entered.wait()
                group.cancel_scope.cancel()
            assert returned == []
            record = store.args["create_task"][0][0]
            # No id reached the caller, yet the task is stored and may still run.
            assert await store.inner.get_task(record.task_id, "alice") is not None


# --- get ----------------------------------------------------------------------------------------------

BASE_KEYS = {"resultType", "taskId", "status", "createdAt", "lastUpdatedAt", "ttlMs", "pollIntervalMs"}


@anyio_test
async def test_get_working_has_no_payload_field(db_path, clock):
    hold = Hold()
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(hold)}, clock)
        async with manager.run():
            created = await manager.create(call())
            with anyio.fail_after(WAIT):
                await hold.entered.wait()
            wire = await manager.get(created["taskId"], "alice", TASKS_CAPS)
        assert set(wire) == BASE_KEYS
        assert wire["resultType"] == "complete" and wire["status"] == "working"


@anyio_test
async def test_get_completed_inlines_a_valid_call_tool_result(db_path, clock):
    async def no_result_type(run_id, arguments, answers):
        return Completed({"content": [{"type": "text", "text": "x"}], "structuredContent": {"k": 1}})

    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(no_result_type), "other": Runner(finish_now)}, clock)
        async with manager.run():
            first = (await manager.create(call()))["taskId"]
            second = (await manager.create(call(tool="other")))["taskId"]
            await wait_status(store, first, "alice", "completed")
            await wait_status(store, second, "alice", "completed")
            wire = await manager.get(first, "alice", TASKS_CAPS)
            wire2 = await manager.get(second, "alice", TASKS_CAPS)
        assert set(wire) == BASE_KEYS | {"result"}
        # CallToolResult requires resultType (core schema), so the inlined result carries it.
        assert wire["result"] == {
            "resultType": "complete",
            "content": [{"type": "text", "text": "x"}],
            "structuredContent": {"k": 1},
        }
        assert wire2["result"] == ok().result


@anyio_test
async def test_get_failed_carries_the_error(db_path, clock):
    async def broken(run_id, arguments, answers):
        return None  # a contract violation is a server-side protocol failure

    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(broken)}, clock)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            await wait_status(store, task_id, "alice", "failed")
            wire = await manager.get(task_id, "alice", TASKS_CAPS)
        assert set(wire) == BASE_KEYS | {"error", "statusMessage"}
        assert wire["status"] == "failed"
        assert wire["error"] == {"code": INTERNAL_ERROR, "message": tasks._INTERNAL_MESSAGE}
        assert wire["statusMessage"] == tasks._FAILED_STATUS_MESSAGE


@anyio_test
async def test_a_runner_exception_completes_the_task_with_an_error_result(db_path, clock):
    async def broken(run_id, arguments, answers):
        raise RuntimeError("EXC-SECRET")

    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(broken)}, clock)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            await wait_status(store, task_id, "alice", "completed")
            wire = await manager.get(task_id, "alice", TASKS_CAPS)
        assert set(wire) == BASE_KEYS | {"result"}
        assert wire["status"] == "completed"
        assert wire["result"] == TOOL_FAILED
        assert "EXC-SECRET" not in json.dumps(wire)


@anyio_test
async def test_get_cancelled_has_no_payload_field(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        await store.inner.create_task(raw_record("t1"))
        async with manager.run():
            await manager.cancel("t1", "alice")
            wire = await manager.get("t1", "alice", TASKS_CAPS)
        assert set(wire) == BASE_KEYS and wire["status"] == "cancelled"


@anyio_test
async def test_get_input_required_lists_only_unanswered_questions_in_wire_form(db_path, clock):
    async with open_store(db_path, clock) as store:
        runner = Runner(ask_two_then_finish)
        manager = make_manager(store, {"job": runner}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            wire = await manager.get(task_id, "alice", FORM_CAPS)
            assert set(wire) == BASE_KEYS | {"inputRequests"}
            assert wire["inputRequests"] == {"a": FORM, "b": FORM}
            await manager.update(task_id, "alice", {"a": accept()})
            wire = await manager.get(task_id, "alice", FORM_CAPS)
            assert wire["status"] == "input_required"
            assert wire["inputRequests"] == {"b": FORM}


@anyio_test
async def test_get_checks_the_polling_request_declares_the_needed_modes(db_path, clock):
    async def ask_url(run_id, arguments, answers):
        return NeedsInput({"u": URL})

    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_url)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=URL_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            for caps in ({}, {"elicitation": {}}):
                code, message, data = await error_of(manager.get(task_id, "alice", caps))
                assert code == MISSING_CAPABILITY
                assert data == {"requiredCapabilities": {"elicitation": {"url": {}}}}
                assert "pay" not in (message + json.dumps(data)).lower()  # no question text leaks
            wire = await manager.get(task_id, "alice", {"elicitation": {"url": {}}})
        assert wire["inputRequests"] == {"u": URL}


@anyio_test
async def test_get_unknown_expired_and_foreign_tasks_look_the_same(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_then_finish)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            unknown = "nope"
            reference = await error_of(manager.get(unknown, "alice", {}))
            assert reference[0] == INVALID_PARAMS
            # bob gets the same -32602, not -32021, even though he declared no elicitation support.
            assert await error_of(manager.get(task_id, "bob", {})) == reference
            assert await error_of(manager.get(task_id, "bob", FORM_CAPS)) == reference
            clock.advance(TTL_MS / 1000 + 1)
            assert await error_of(manager.get(task_id, "alice", FORM_CAPS)) == reference


@anyio_test
async def test_update_and_cancel_foreign_tasks_look_like_unknown_ones(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_then_finish)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            reference = await error_of(manager.update("nope", "alice", {"q1": accept()}))
            assert reference[0] == INVALID_PARAMS
            assert await error_of(manager.update(task_id, "bob", {"q1": accept()})) == reference
            ref_cancel = await error_of(manager.cancel("nope", "alice"))
            assert ref_cancel == reference
            assert await error_of(manager.cancel(task_id, "bob")) == ref_cancel
            # bob changed nothing.
            record = await store.inner.get_task(task_id, "alice")
            assert record is not None and record.status == "input_required" and record.answers == {}


@anyio_test
async def test_timestamps_follow_the_clock(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_then_finish)}, clock)
        async with manager.run():
            created = await manager.create(call(capabilities=FORM_CAPS))
            await wait_status(store, created["taskId"], "alice", "input_required")
            clock.advance(61.5)
            wire = await manager.get(created["taskId"], "alice", FORM_CAPS)
        assert wire["createdAt"] == "1970-01-12T13:46:40.000Z"
        stamp = datetime.datetime.fromisoformat(wire["lastUpdatedAt"].replace("Z", "+00:00"))
        assert stamp.tzinfo is not None and stamp.timestamp() == T0  # the pause happened at T0


# --- update -------------------------------------------------------------------------------------------


@anyio_test
async def test_update_answers_resume_the_task(db_path, clock):
    async with open_store(db_path, clock) as store:
        runner = Runner(ask_then_finish)
        manager = make_manager(store, {"job": runner}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            assert await manager.update(task_id, "alice", {"q1": accept("Luca")}) == ACK
            await wait_status(store, task_id, "alice", "completed")
            wire = await manager.get(task_id, "alice", FORM_CAPS)
        assert result_text(wire) == "hello Luca"
        assert [calls[2] for calls in runner.calls] == [{}, {"q1": accept("Luca")}]


@anyio_test
async def test_update_partial_answers_wait_for_the_rest(db_path, clock):
    async with open_store(db_path, clock) as store:
        runner = Runner(ask_two_then_finish)
        manager = make_manager(store, {"job": runner}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            await manager.update(task_id, "alice", {"a": accept("A")})
            record = await store.inner.get_task(task_id, "alice")
            assert record is not None and record.status == "input_required"
            assert set(record.input_requests) == {"b"} and set(record.answers) == {"a"}
            assert len(runner.calls) == 1  # not resumed yet
            await manager.update(task_id, "alice", {"b": accept("B")})
            await wait_status(store, task_id, "alice", "completed")
        assert set(runner.calls[1][2]) == {"a", "b"}


@anyio_test
async def test_update_with_one_invalid_answer_saves_nothing(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_two_then_finish)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            bad = {"action": "accept", "content": {"name": 5}}
            code, message, _ = await error_of(manager.update(task_id, "alice", {"a": accept(), "b": bad}))
            assert code == INVALID_PARAMS
            code2, message2, _ = await error_of(manager.update(task_id, "alice", {"b": bad, "a": accept()}))
            assert (code2, message2) == (code, message)
            record = await store.inner.get_task(task_id, "alice")
            assert record is not None and record.answers == {} and set(record.input_requests) == {"a", "b"}
            assert store.calls["add_answers"] == 0


@anyio_test
async def test_update_ignores_unknown_and_invalid_answers_for_keys_not_outstanding(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_two_then_finish)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            garbage = {"zzz": 12345, "also-unknown": {"action": "bogus"}}
            assert await manager.update(task_id, "alice", {**garbage, "a": accept("A")}) == ACK
            record = await store.inner.get_task(task_id, "alice")
            assert record is not None and set(record.answers) == {"a"}
            # Only unknown keys: acknowledged, nothing written.
            writes = store.calls["add_answers"]
            assert await manager.update(task_id, "alice", garbage) == ACK
            assert store.calls["add_answers"] == writes


@anyio_test
async def test_update_requires_a_mapping(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_then_finish)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            for bad in (None, [], "q1", [("q1", accept())], 7):
                code, _, _ = await error_of(manager.update(task_id, "alice", bad))  # type: ignore[arg-type]
                assert code == INVALID_PARAMS


@anyio_test
async def test_update_an_outstanding_answer_must_be_a_valid_answer(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_then_finish)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            wrong = {"action": "accept", "content": {"name": ["x"]}}
            for bad in ("accept", None, {"action": "maybe"}, {"action": "accept"}, wrong):
                code, _, _ = await error_of(manager.update(task_id, "alice", {"q1": bad}))
                assert code == INVALID_PARAMS


@anyio_test
async def test_duplicate_update_keeps_the_first_answer(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_two_then_finish)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            await manager.update(task_id, "alice", {"a": accept("first")})
            assert await manager.update(task_id, "alice", {"a": accept("second")}) == ACK
            record = await store.inner.get_task(task_id, "alice")
            assert record is not None and record.answers == {"a": accept("first")}


@anyio_test
async def test_update_of_a_working_or_finished_task_does_nothing(db_path, clock):
    hold = Hold()
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(hold)}, clock)
        async with manager.run():
            working = (await manager.create(call()))["taskId"]
            with anyio.fail_after(WAIT):
                await hold.entered.wait()
            assert await manager.update(working, "alice", {"q1": accept()}) == ACK
            hold.release.set()
            await wait_status(store, working, "alice", "completed")
            assert await manager.update(working, "alice", {"q1": {"action": "bogus"}}) == ACK
        assert store.calls["add_answers"] == 0
        record = await store.inner.get_task(working, "alice")
        assert record is not None and record.status == "completed" and record.answers == {}


@anyio_test
async def test_update_race_another_writer_answers_first(db_path, clock):
    """The outstanding set changes between our read and our write: the first answer wins."""
    async with open_store(db_path, clock) as store:
        runner = Runner(ask_two_then_finish)
        manager = make_manager(store, {"job": runner}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")

            async def other_writer(task_id_, principal, answers):
                await store.inner.add_answers(task_id_, principal, {"a": {"action": "decline"}})

            store.before["add_answers"] = other_writer
            assert await manager.update(task_id, "alice", {"a": accept("A"), "b": accept("B")}) == ACK
            await wait_status(store, task_id, "alice", "completed")
        assert runner.calls[1][2]["a"] == {"action": "decline"}
        assert runner.calls[1][2]["b"] == accept("B")


@anyio_test
async def test_update_race_every_key_answered_meanwhile(db_path, clock):
    async with open_store(db_path, clock) as store:
        runner = Runner(ask_then_finish)
        manager = make_manager(store, {"job": runner}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")

            async def other_writer(task_id_, principal, answers):
                await store.inner.add_answers(task_id_, principal, {"q1": accept("other")})

            store.before["add_answers"] = other_writer
            assert await manager.update(task_id, "alice", {"q1": accept("mine")}) == ACK
            wire_status = await wait_status(store, task_id, "alice", "completed")
        assert wire_status.result is not None and result_text({"result": wire_status.result}) == "hello other"


@anyio_test
async def test_update_race_task_expires_between_read_and_write(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_then_finish)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            reference = await error_of(manager.update("nope", "alice", {"q1": accept()}))

            async def expire(*args):
                clock.advance(TTL_MS / 1000 + 1)

            store.before["add_answers"] = expire
            assert await error_of(manager.update(task_id, "alice", {"q1": accept()})) == reference


# --- cancel -------------------------------------------------------------------------------------------


@anyio_test
async def test_cancel_stops_a_task_that_has_not_started(db_path, clock):
    runner = Runner(finish_now)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": runner}, clock)
        await store.inner.create_task(raw_record("t1"))
        await store.inner.create_task(raw_record("t2"))
        assert await manager.cancel("t1", "alice") == ACK
        async with manager.run():
            await wait_status(store, "t2", "alice", "completed")
        record = await store.inner.get_task("t1", "alice")
        assert record is not None and record.status == "cancelled"
        assert [c[0] for c in runner.calls] == ["t2"]


@anyio_test
async def test_cancel_an_input_required_task(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_then_finish)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            assert await manager.cancel(task_id, "alice") == ACK
            record = await store.inner.get_task(task_id, "alice")
            assert record is not None and record.status == "cancelled" and record.input_requests == {}


@anyio_test
async def test_cancel_a_finished_task_changes_nothing(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            before = await wait_status(store, task_id, "alice", "completed")
            assert await manager.cancel(task_id, "alice") == ACK
            assert await store.inner.get_task(task_id, "alice") == before


@anyio_test
async def test_cancel_during_a_run_cancels_the_runner_and_stores_nothing_else(db_path, clock):
    hold = Hold()
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(hold)}, clock)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            with anyio.fail_after(WAIT):
                await hold.entered.wait()
            assert await manager.cancel(task_id, "alice") == ACK
            with anyio.fail_after(WAIT):
                await hold.cancelled.wait()
            record = await store.inner.get_task(task_id, "alice")
            assert record is not None and record.status == "cancelled"
            # The slot is free again: another task runs.
            other = (await manager.create(call()))["taskId"]
            await wait_status(store, other, "alice", "completed")
        assert store.calls["finish_task"] == 1 and store.calls["pause_task"] == 0
        record = await store.inner.get_task(task_id, "alice")
        assert record is not None and record.status == "cancelled" and record.result is None


@anyio_test
async def test_cancel_while_claiming_prevents_first_graph_node(db_path, clock, monkeypatch):
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph

    from mcp_extensions_kit.graph import GraphRunner

    monkeypatch.setattr(tasks, "_MAX_CONCURRENT_RUNS", 1)
    claimed = anyio.Event()
    release = anyio.Event()
    node_calls = []

    async def hold_claim(record):
        assert record is not None
        claimed.set()
        with anyio.fail_after(WAIT):
            await release.wait()

    async def increment(state):
        node_calls.append(state["n"])
        return {"n": state["n"] + 1}

    graph = StateGraph(dict)
    graph.add_node("increment", increment)
    graph.add_edge(START, "increment")
    graph.add_edge("increment", END)
    runner = GraphRunner(graph, InMemorySaver(), name="job")

    async with open_store(db_path, clock) as store:
        store.after["claim_task"] = hold_claim
        manager = make_manager(store, {"job": runner}, clock)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            with anyio.fail_after(WAIT):
                await claimed.wait()
            assert await manager.cancel(task_id, "alice") == ACK
            assert (await manager.get(task_id, "alice", TASKS_CAPS))["status"] == "cancelled"
            assert node_calls == []

            release.set()
            other = (await manager.create(call(arguments={"n": 2})))["taskId"]
            await wait_status(store, other, "alice", "completed")
            assert node_calls == [2]
            assert (await manager.get(task_id, "alice", TASKS_CAPS))["status"] == "cancelled"


@anyio_test
async def test_cancel_racing_completion_keeps_the_cancel(db_path, clock):
    hold = Hold()
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(hold)}, clock)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            with anyio.fail_after(WAIT):
                await hold.entered.wait()

            async def cancel_just_before_finish(*args, **kwargs):
                assert await manager.cancel(task_id, "alice") == ACK

            store.before["finish_task"] = cancel_just_before_finish
            hold.release.set()
            await store.wait_done("finish_task", 1)
        assert store.results["finish_task"] == [False]  # the lease was gone: nothing was written
        record = await store.inner.get_task(task_id, "alice")
        assert record is not None and record.status == "cancelled" and record.result is None


@anyio_test
async def test_cancel_through_another_manager_stops_the_remote_run(db_path):
    hold = Hold()
    async with open_store(db_path, time.time) as store_a, open_store(db_path, time.time) as store_b:
        a = make_manager(store_a, {"job": Runner(hold)}, time.time, lease_seconds=0.3)
        b = make_manager(store_b, {"job": Runner(finish_now)}, time.time, lease_seconds=0.3)
        async with a.run():
            task_id = (await a.create(call()))["taskId"]
            with anyio.fail_after(WAIT):
                await hold.entered.wait()
            async with b.run():
                await b.cancel(task_id, "alice")
                # Manager A only learns of it when its next lease renewal fails.
                with anyio.fail_after(WAIT):
                    await hold.cancelled.wait()
        record = await store_a.inner.get_task(task_id, "alice")
        assert record is not None and record.status == "cancelled"


# --- worker: running tasks ----------------------------------------------------------------------------


@anyio_test
async def test_runner_gets_copies_of_arguments_and_answers(db_path, clock):
    seen: list[tuple[dict, dict]] = []

    async def mutating(run_id, arguments, answers):
        seen.append((copy.deepcopy(arguments), copy.deepcopy(dict(answers))))
        arguments["extra"] = 1
        if isinstance(answers, dict):
            answers["junk"] = 1
        if "q1" not in answers:
            return NeedsInput({"q1": FORM})
        return ok()

    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(mutating)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(arguments={"n": 1}, capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            await manager.update(task_id, "alice", {"q1": accept()})
            await wait_status(store, task_id, "alice", "completed")
        record = await store.inner.get_task(task_id, "alice")
        assert record is not None and record.arguments == {"n": 1}
        assert seen[1][0] == {"n": 1} and seen[1][1] == {"q1": accept()}


@anyio_test
async def test_runs_use_the_task_id_as_run_id(db_path, clock):
    runner = Runner(finish_now)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": runner}, clock)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            await wait_status(store, task_id, "alice", "completed")
        assert runner.calls[0][0] == task_id


@anyio_test
async def test_concurrent_runs_are_limited(db_path, clock, monkeypatch):
    monkeypatch.setattr(tasks, "_MAX_CONCURRENT_RUNS", 2)
    release = anyio.Event()
    third = anyio.Event()
    active = 0
    peak = 0
    entered_count = 0

    async def work(run_id, arguments, answers):
        nonlocal active, peak, entered_count
        active += 1
        entered_count += 1
        peak = max(peak, active)
        if entered_count >= 3:
            third.set()
        try:
            await release.wait()
        finally:
            active -= 1
        return ok()

    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(work)}, clock)
        async with manager.run():
            ids = [(await manager.create(call()))["taskId"] for _ in range(6)]
            # The third run must not start while two are busy. (An absence needs a bounded wait.)
            with anyio.move_on_after(0.3):
                await third.wait()
            assert not third.is_set() and peak == 2
            release.set()
            for task_id in ids:
                await wait_status(store, task_id, "alice", "completed")
        assert peak == 2


@anyio_test
async def test_wake_ups_are_not_lost(db_path, clock, monkeypatch):
    """With a very long poll interval only wake-ups can start work."""
    monkeypatch.setattr(tasks, "_POLL_INTERVAL", 60.0)
    monkeypatch.setattr(tasks, "_MAX_CONCURRENT_RUNS", 1)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_then_finish)}, clock)
        async with manager.run():
            # create() wakes the worker; a finished run frees a slot and wakes it again.
            ids = [(await manager.create(call(capabilities=FORM_CAPS)))["taskId"] for _ in range(3)]
            for task_id in ids:
                await wait_status(store, task_id, "alice", "input_required")
            for task_id in ids:  # update() wakes the worker as well
                await manager.update(task_id, "alice", {"q1": accept()})
            for task_id in ids:
                await wait_status(store, task_id, "alice", "completed")


@anyio_test
async def test_a_wake_up_during_a_scan_is_not_lost(db_path, clock, monkeypatch):
    monkeypatch.setattr(tasks, "_POLL_INTERVAL", 60.0)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        created: list[str] = []
        created_event = anyio.Event()

        async def create_after_the_scan_looked(result):
            created.append((await manager.create(call()))["taskId"])
            created_event.set()

        store.after["claimable_tasks"] = create_after_the_scan_looked
        async with manager.run():
            with anyio.fail_after(WAIT):
                await created_event.wait()
            await wait_status(store, created[0], "alice", "completed")


@anyio_test
async def test_tasks_present_before_run_are_picked_up(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        await store.inner.create_task(raw_record("t1"))
        async with manager.run():
            await wait_status(store, "t1", "alice", "completed")


@anyio_test
async def test_more_claimable_tasks_than_the_batch_do_not_starve_later_ones(db_path, clock, monkeypatch):
    monkeypatch.setattr(tasks, "_CLAIM_BATCH", 2)
    monkeypatch.setattr(tasks, "_QUARANTINE_SECONDS", 60.0)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        for index in range(4):
            await store.inner.create_task(raw_record(f"t{index}", created_at=T0 + index))
        store.fail(
            "claim_task", Boom("SECRET"), times=10_000, when=lambda task_id, *a: task_id in ("t0", "t1")
        )
        async with manager.run():
            await wait_status(store, "t2", "alice", "completed")
            await wait_status(store, "t3", "alice", "completed")
        for stuck in ("t0", "t1"):
            record = await store.inner.get_task(stuck, "alice")
            assert record is not None and record.status == "working"


@anyio_test
async def test_a_task_without_a_runner_is_failed_once_not_retried(db_path, clock):
    runner = Runner(finish_now)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": runner}, clock)
        for index in range(3):
            await store.inner.create_task(raw_record(f"gone{index}", tool="removed-tool"))
        await store.inner.create_task(raw_record("ok1"))
        async with manager.run():
            await wait_status(store, "ok1", "alice", "completed")
            for index in range(3):
                record = await wait_status(store, f"gone{index}", "alice", "failed")
                assert record.error == {"code": INTERNAL_ERROR, "message": tasks._INTERNAL_MESSAGE}
            await store.wait_done("claimable_tasks", store.done["claimable_tasks"] + 3)
        claimed = Counter(args[0] for args in store.args["claim_task"])
        assert [claimed[f"gone{index}"] for index in range(3)] == [1, 1, 1]


@anyio_test
async def test_a_temporary_store_error_does_not_stop_the_worker(db_path, clock, caplog):
    caplog.set_level(logging.DEBUG)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        store.fail("claimable_tasks", Boom("SECRET-LIST"), times=3)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            await wait_status(store, task_id, "alice", "completed")
        assert store.calls["claimable_tasks"] >= 4
    assert "Boom" in caplog.text and "SECRET-LIST" not in caplog.text


@anyio_test
async def test_one_failing_claim_does_not_affect_other_tasks(db_path, clock, caplog):
    caplog.set_level(logging.DEBUG)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        await store.inner.create_task(raw_record("t0", created_at=T0))
        await store.inner.create_task(raw_record("t1", created_at=T0 + 1))
        store.fail("claim_task", Boom("SECRET-CLAIM"), when=lambda task_id, *a: task_id == "t0")
        async with manager.run():
            await wait_status(store, "t1", "alice", "completed")
            await wait_status(store, "t0", "alice", "completed")  # retried after its backoff
    assert "Boom" in caplog.text and "SECRET-CLAIM" not in caplog.text


@anyio_test
async def test_run_cannot_be_entered_twice_but_can_be_reentered(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        async with manager.run():
            with pytest.raises(RuntimeError):
                async with manager.run():
                    pass
            task_id = (await manager.create(call()))["taskId"]  # the first run is unaffected
            await wait_status(store, task_id, "alice", "completed")
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            await wait_status(store, task_id, "alice", "completed")


@anyio_test
async def test_an_exception_in_the_body_propagates_unwrapped_and_stops_the_runs(db_path, clock):
    hold = Hold()
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(hold)}, clock)
        with pytest.raises(KeyError):
            async with manager.run():
                await manager.create(call())
                with anyio.fail_after(WAIT):
                    await hold.entered.wait()
                raise KeyError("body")
        assert hold.cancelled.is_set()


# --- leases -------------------------------------------------------------------------------------------


@anyio_test
async def test_every_claim_uses_a_new_owner(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(ask_then_finish)}, clock)
        async with manager.run():
            ids = [(await manager.create(call(capabilities=FORM_CAPS)))["taskId"] for _ in range(5)]
            for task_id in ids:
                await wait_status(store, task_id, "alice", "input_required")
                await manager.update(task_id, "alice", {"q1": accept()})
            for task_id in ids:
                await wait_status(store, task_id, "alice", "completed")
        owners = [args[1] for args in store.args["claim_task"]]
        assert len(owners) >= 10 and len(set(owners)) == len(owners)


@anyio_test
async def test_two_managers_never_run_one_task_twice_at_once(db_path):
    active: set[str] = set()
    overlaps: list[str] = []
    runs: Counter[str] = Counter()

    async def work(run_id, arguments, answers):
        if run_id in active:
            overlaps.append(run_id)
        active.add(run_id)
        runs[run_id] += 1
        await anyio.sleep(0.003)  # stands in for work
        active.discard(run_id)
        return ok()

    async with open_store(db_path, time.time) as store_a, open_store(db_path, time.time) as store_b:
        a = make_manager(store_a, {"job": Runner(work)}, time.time)
        b = make_manager(store_b, {"job": Runner(work)}, time.time)
        async with a.run(), b.run():
            ids = []
            for index in range(40):
                ids.append((await (a if index % 2 else b).create(call()))["taskId"])
            for task_id in ids:
                await wait_status(store_a, task_id, "alice", "completed")
        assert overlaps == []
        assert all(runs[task_id] == 1 for task_id in ids)
        owners = [args[1] for args in store_a.args["claim_task"] + store_b.args["claim_task"]]
        assert len(set(owners)) == len(owners)


@anyio_test
async def test_a_live_lease_is_renewed_and_keeps_other_managers_away(db_path, clock, monkeypatch):
    """Both clocks are fake and move a third of a lease per renewal, so a slow machine cannot expire it.

    The store's lease (wall clock) and A's watchdog (monotonic clock) only see time that the test
    advances, and the test advances it only after a renewal has finished.
    """
    monkeypatch.setattr(tasks, "time", types.SimpleNamespace(time=clock, monotonic=clock))
    hold = Hold()
    other_runner = Runner(finish_now)
    async with open_store(db_path, clock) as store_a, open_store(db_path, clock) as store_b:
        a = make_manager(store_a, {"job": Runner(hold)}, clock, lease_seconds=0.3)
        b = make_manager(store_b, {"job": other_runner}, clock, lease_seconds=0.3)
        async with a.run():
            task_id = (await a.create(call()))["taskId"]
            with anyio.fail_after(WAIT):
                await hold.entered.wait()
            async with b.run():
                for count in range(1, 10):  # 0.9 s of fake time: three lease lengths
                    await store_a.wait_done("renew_lease", count)
                    clock.advance(0.1)
                assert store_a.results["renew_lease"][:9] == [True] * 9
                assert not other_runner.calls and not hold.cancelled.is_set()
                hold.release.set()
                await wait_status(store_a, task_id, "alice", "completed")
        assert not other_runner.calls


@anyio_test
async def test_lost_lease_cancels_the_runner_and_writes_nothing(db_path):
    hold = Hold()
    async with open_store(db_path, time.time) as store:
        manager = make_manager(store, {"job": Runner(hold)}, time.time, lease_seconds=0.3)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            with anyio.fail_after(WAIT):
                await hold.entered.wait()
            store.overrides["renew_lease"] = False
            with anyio.fail_after(WAIT):
                await hold.cancelled.wait()
            store.overrides.pop("renew_lease")
            # The task is neither failed nor completed: it is recovered when the lease ends.
            record = await wait_status(store, task_id, "alice", "completed")
        assert result_text({"result": record.result}) == "second"
        assert store.calls["finish_task"] == 1 and store.calls["pause_task"] == 0


@anyio_test
async def test_a_runner_that_swallows_its_cancellation_cannot_store_a_result(db_path):
    hold = Hold(swallow=True)
    async with open_store(db_path, time.time) as store:
        manager = make_manager(store, {"job": Runner(hold)}, time.time, lease_seconds=0.3)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            with anyio.fail_after(WAIT):
                await hold.entered.wait()
            store.overrides["renew_lease"] = False
            with anyio.fail_after(WAIT):
                await hold.cancelled.wait()
            store.overrides.pop("renew_lease")
            record = await wait_status(store, task_id, "alice", "completed")
        assert result_text({"result": record.result}) == "second"  # never "LATE"
        assert store.calls["finish_task"] == 1


@anyio_test
async def test_failing_renewals_cancel_the_run_before_the_lease_could_have_expired(db_path):
    """The wall clock is frozen, so only the monotonic clock can notice that the lease ran out."""
    hold = Hold()
    clock = Clock()
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(hold)}, clock, lease_seconds=0.3)
        store.fail("renew_lease", Boom("SECRET-RENEW"), times=10_000)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            with anyio.fail_after(WAIT):
                await hold.entered.wait()
            with anyio.fail_after(WAIT):
                await hold.cancelled.wait()
            record = await store.inner.get_task(task_id, "alice")
            assert record is not None and record.status == "working"
            assert store.calls["finish_task"] == 0 and store.calls["pause_task"] == 0


@anyio_test
async def test_takeover_after_the_lease_is_lost_and_the_old_run_cannot_write(db_path, clock):
    hold = Hold()
    async with open_store(db_path, clock) as store_a, open_store(db_path, clock) as store_b:
        a = make_manager(store_a, {"job": Runner(hold)}, clock)

        async def second(run_id, arguments, answers):
            return ok("from B")

        b = make_manager(store_b, {"job": Runner(second)}, clock)
        async with a.run():
            task_id = (await a.create(call()))["taskId"]
            with anyio.fail_after(WAIT):
                await hold.entered.wait()
            async with b.run():
                clock.advance(LEASE + 1)  # A's lease runs out without a renewal
                record = await wait_status(store_b, task_id, "alice", "completed")
                assert result_text({"result": record.result}) == "from B"
                hold.release.set()  # A's runner now returns "held"
                await store_a.wait_done("finish_task", 1)
        assert store_a.results["finish_task"] == [False]
        final = await store_a.inner.get_task(task_id, "alice")
        assert final is not None and result_text({"result": final.result}) == "from B"


@anyio_test
async def test_shutdown_is_quick_and_leaves_the_task_to_the_next_server(db_path, clock):
    hold = Hold()
    async with open_store(db_path, clock) as store_a, open_store(db_path, clock) as store_b:
        a = make_manager(store_a, {"job": Runner(hold)}, clock)
        with anyio.fail_after(3):
            async with a.run():
                task_id = (await a.create(call()))["taskId"]
                with anyio.fail_after(WAIT):
                    await hold.entered.wait()
        assert hold.cancelled.is_set()
        record = await store_a.inner.get_task(task_id, "alice")
        assert record is not None and record.status == "working" and record.error is None
        assert store_a.calls["finish_task"] == 0 and store_a.calls["pause_task"] == 0
        # Recovery: once the lease ends, another server finishes the task.
        b = make_manager(store_b, {"job": Runner(finish_now)}, clock)
        async with b.run():
            await anyio.sleep(0.05)  # the lease is still alive, so nothing may start
            assert (await store_b.get_task(task_id, "alice")).status == "working"  # type: ignore[union-attr]
            clock.advance(LEASE + 1)
            await wait_status(store_b, task_id, "alice", "completed")


# --- outcomes -----------------------------------------------------------------------------------------


async def run_one(db_path, clock, fn, *, capabilities=None, tool="job"):
    """Run one task through `fn` and return (record, runner)."""
    runner = Runner(fn)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": runner}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=capabilities or FORM_CAPS)))["taskId"]
            record = await wait_status(store, task_id, "alice", "completed", "failed", "input_required")
        return record, runner, store


INTERNAL = {"code": INTERNAL_ERROR, "message": "placeholder"}


@anyio_test
@pytest.mark.parametrize(
    "result",
    [
        "text",
        None,
        {},
        {"content": "text"},
        {"content": [], "extra": {1, 2}},
        {"content": [], "extra": float("nan")},
        {"content": [], "extra": b"bytes"},
        {"content": [], "extra": (1, 2)},
        {"content": [], 1: "int key"},
        {"content": [], "resultType": "input_required"},
        {"content": [], "isError": "yes"},
    ],
)
async def test_an_invalid_completed_result_fails_the_task(db_path, clock, result):
    async def fn(run_id, arguments, answers):
        return Completed(result)  # type: ignore[arg-type]

    record, runner, _ = await run_one(db_path, clock, fn)
    assert record.status == "failed" and record.result is None
    assert record.error == {"code": INTERNAL_ERROR, "message": tasks._INTERNAL_MESSAGE}
    assert record.status_message == tasks._FAILED_STATUS_MESSAGE
    assert len(runner.calls) == 1


@anyio_test
@pytest.mark.parametrize(
    "result", [{"content": []}, {"content": [], "isError": True}, {"resultType": "complete", "content": []}]
)
async def test_a_valid_completed_result_completes_the_task(db_path, clock, result):
    async def fn(run_id, arguments, answers):
        return Completed(result)

    record, _, _ = await run_one(db_path, clock, fn)
    assert record.status == "completed" and record.result == result  # isError: true is still `completed`


@anyio_test
@pytest.mark.parametrize(
    "outcome",
    [
        None,
        "done",
        {"content": []},
        NeedsInput({}),
        NeedsInput(None),  # type: ignore[arg-type]
        NeedsInput({"q": "not a request"}),  # type: ignore[dict-item]
        NeedsInput({"q": {"method": "elicitation/create"}}),
        NeedsInput({"q": {"method": "elicitation/create", "params": {"mode": "form", "message": "x"}}}),
        NeedsInput({"": FORM}),
        NeedsInput({1: FORM}),  # type: ignore[dict-item]
    ],
)
async def test_an_outcome_that_breaks_the_runner_contract_fails_the_task(db_path, clock, outcome):
    async def fn(run_id, arguments, answers):
        return outcome

    record, runner, _ = await run_one(db_path, clock, fn)
    assert record.status == "failed"
    assert record.error == {"code": INTERNAL_ERROR, "message": tasks._INTERNAL_MESSAGE}
    assert len(runner.calls) == 1  # failed once, not retried


@anyio_test
async def test_needs_input_whose_keys_are_all_answered_already_fails_the_task(db_path, clock):
    async def fn(run_id, arguments, answers):
        return NeedsInput({"q1": FORM})  # asks the same key again, also after it was answered

    async with open_store(db_path, clock) as store:
        runner = Runner(fn)
        manager = make_manager(store, {"job": runner}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            await manager.update(task_id, "alice", {"q1": accept()})
            record = await wait_status(store, task_id, "alice", "failed")
        assert record.error == {"code": INTERNAL_ERROR, "message": tasks._INTERNAL_MESSAGE}
        assert store.calls["pause_task"] == 1  # the repeat was rejected before it reached the store


@anyio_test
async def test_needs_input_that_reuses_an_old_key_fails_the_task(db_path, clock):
    async def fn(run_id, arguments, answers):
        if not answers:
            return NeedsInput({"q1": FORM})
        if "q1" in answers:
            return NeedsInput({"q2": FORM})
        return NeedsInput({"q1": FORM})  # q1 was used in round one

    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(fn)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store, task_id, "alice", "input_required")
            await manager.update(task_id, "alice", {"q1": accept()})
            await store.wait_done("pause_task", 2)
            await manager.update(task_id, "alice", {"q2": accept()})
            record = await wait_status(store, task_id, "alice", "failed")
        assert record.error == {"code": INTERNAL_ERROR, "message": tasks._INTERNAL_MESSAGE}
        assert store.calls["pause_task"] == 3


@anyio_test
async def test_needs_input_is_stored_in_canonical_wire_form(db_path, clock):
    omitted_mode = {
        "method": "elicitation/create",
        "params": {"message": "Name?", "requestedSchema": FORM["params"]["requestedSchema"]},
    }

    async def fn(run_id, arguments, answers):
        return NeedsInput({"q": omitted_mode})

    record, _, _ = await run_one(db_path, clock, fn)
    assert record.status == "input_required" and record.input_requests == {"q": FORM}


@anyio_test
async def test_needs_input_a_mode_the_client_never_declared_fails_with_32021(db_path, clock):
    async def fn(run_id, arguments, answers):
        return NeedsInput({"u": URL})

    for index, caps in enumerate((FORM_CAPS, TASKS_CAPS)):
        record, _, _ = await run_one(db_path.with_name(f"caps{index}.db"), clock, fn, capabilities=caps)
        assert record.status == "failed"
        assert record.error is not None
        assert record.error["code"] == MISSING_CAPABILITY
        assert record.error["data"] == {"requiredCapabilities": {"elicitation": {"url": {}}}}
        assert record.status_message


@anyio_test
async def test_runner_exceptions_become_a_generic_error_result_and_are_logged_safely(db_path, clock, caplog):
    caplog.set_level(logging.DEBUG)
    markers = ("ARG-SECRET-1", "ANS-SECRET-2", "EXC-SECRET-3")

    async def fn(run_id, arguments, answers):
        if not answers:
            return NeedsInput({"q1": FORM})
        try:
            raise ValueError(f"cause {markers[2]}")
        except ValueError as cause:
            raise RuntimeError(f"{markers[0]} {markers[1]} {markers[2]}") from cause

    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(fn)}, clock)
        async with manager.run():
            task_id = (await manager.create(call(arguments={"k": markers[0]}, capabilities=FORM_CAPS)))[
                "taskId"
            ]
            await wait_status(store, task_id, "alice", "input_required")
            await manager.update(task_id, "alice", {"q1": accept(markers[1])})
            await wait_status(store, task_id, "alice", "completed")
            wire = await manager.get(task_id, "alice", FORM_CAPS)
    assert wire["status"] == "completed" and wire["result"] == TOOL_FAILED
    assert "error" not in wire
    shown = json.dumps(wire) + caplog.text
    for marker in markers:
        assert marker not in shown
    assert "RuntimeError" in caplog.text
    assert task_id[:7] not in caplog.text  # at most 6 characters of the id are logged
    ours = [r for r in caplog.records if r.name == tasks.logger.name]
    assert ours and all(r.exc_info is None for r in ours)
    assert "Traceback" not in caplog.text


@anyio_test
async def test_mcp_errors_from_the_runner_are_not_passed_on(db_path, clock, caplog):
    caplog.set_level(logging.DEBUG)

    async def fn(run_id, arguments, answers):
        raise MCPError(-32000, "EXC-SECRET-MCP", {"leak": "EXC-SECRET-MCP"})

    record, _, _ = await run_one(db_path, clock, fn)
    assert record.status == "completed" and record.error is None
    assert record.result == TOOL_FAILED
    assert "EXC-SECRET-MCP" not in caplog.text and "EXC-SECRET-MCP" not in str(record)


@anyio_test
async def test_a_runner_raising_cancelled_on_its_own_completes_with_an_error_and_the_worker_lives(
    db_path, clock
):
    async def fn(run_id, arguments, answers):
        if len(runner.calls) == 1:
            raise anyio.get_cancelled_exc_class()()
        return ok()

    runner = Runner(fn)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": runner}, clock)
        async with manager.run():
            first = (await manager.create(call()))["taskId"]
            record = await wait_status(store, first, "alice", "completed")
            second = (await manager.create(call()))["taskId"]
            await wait_status(store, second, "alice", "completed")
        assert record.result == TOOL_FAILED and record.error is None
        assert len(runner.calls) == 2


# --- crash windows and temporary store errors -----------------------------------------------------------


@anyio_test
async def test_a_pause_that_never_committed_is_redone_after_recovery(db_path, clock):
    """The runner paused and saved its checkpoint, then the process died before pause_task."""
    runner = Runner(ask_then_finish)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": runner}, clock)
        store.fail("pause_task", Boom("SECRET-PAUSE"))
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            await store.wait_done("pause_task", 1)
            record = await store.inner.get_task(task_id, "alice")
            assert record is not None and record.status == "working"  # not failed
            clock.advance(LEASE + 1)  # the lease ends: the task is recovered
            record = await wait_status(store, task_id, "alice", "input_required")
            await manager.update(task_id, "alice", {"q1": accept()})
            await wait_status(store, task_id, "alice", "completed")
        assert record.input_requests == {"q1": FORM}  # the same question, with keys the store never saw
        assert len(runner.calls) == 3


@anyio_test
async def test_a_pause_that_committed_before_the_error_is_kept(db_path, clock):
    runner = Runner(ask_then_finish)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": runner}, clock)
        store.fail("pause_task", Boom("x"), commit=True)
        async with manager.run():
            task_id = (await manager.create(call(capabilities=FORM_CAPS)))["taskId"]
            record = await wait_status(store, task_id, "alice", "input_required")
            await store.wait_done("pause_task", 1)
            assert record.input_requests == {"q1": FORM}
            assert len(runner.calls) == 1
            await manager.update(task_id, "alice", {"q1": accept()})
            await wait_status(store, task_id, "alice", "completed")


@anyio_test
async def test_a_finish_that_never_committed_is_redone_after_recovery(db_path, clock):
    runner = Runner(finish_now)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": runner}, clock)
        store.fail("finish_task", Boom("SECRET-FINISH"))
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            await store.wait_done("finish_task", 1)
            record = await store.inner.get_task(task_id, "alice")
            assert (
                record is not None and record.status == "working"
            )  # a good run is not turned into a failure
            clock.advance(LEASE + 1)
            record = await wait_status(store, task_id, "alice", "completed")
        assert len(runner.calls) == 2 and record.error is None


@anyio_test
async def test_a_finish_that_committed_before_the_error_is_final(db_path, clock):
    runner = Runner(finish_now)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": runner}, clock)
        store.fail("finish_task", Boom("x"), commit=True)
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            before = await wait_status(store, task_id, "alice", "completed")
            await store.wait_done("finish_task", 1)
            clock.advance(LEASE + 1)
            # A retry by the old owner, or by anyone, changes nothing.
            owner = store.args["claim_task"][0][1]
            assert (
                await store.inner.finish_task(task_id, owner, result={"content": [], "x": "other"}) is False
            )
            assert await store.inner.finish_task(task_id, owner, error={"code": 1, "message": "m"}) is False
            assert await store.inner.get_task(task_id, "alice") == before
        assert len(runner.calls) == 1


@anyio_test
async def test_an_error_result_that_cannot_be_stored_leaves_the_task_working(db_path, clock):
    async def broken(run_id, arguments, answers):
        raise RuntimeError("x")

    runner = Runner(broken)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": runner}, clock)
        store.fail("finish_task", Boom("x"))
        async with manager.run():
            task_id = (await manager.create(call()))["taskId"]
            await store.wait_done("finish_task", 1)
            record = await store.inner.get_task(task_id, "alice")
            assert record is not None and record.status == "working"
            clock.advance(LEASE + 1)
            await wait_status(store, task_id, "alice", "completed")
        assert len(runner.calls) == 2


@anyio_test
async def test_restart_while_waiting_for_input_then_answer_through_the_new_manager(db_path, clock):
    async with open_store(db_path, clock) as store_one:
        manager_one = make_manager(store_one, {"job": Runner(ask_then_finish)}, clock)
        async with manager_one.run():
            task_id = (await manager_one.create(call(capabilities=FORM_CAPS)))["taskId"]
            await wait_status(store_one, task_id, "alice", "input_required")
    # The first server is gone. A new one starts on the same database.
    new_runner = Runner(ask_then_finish)
    async with open_store(db_path, clock) as store_two:
        manager_two = make_manager(store_two, {"job": new_runner}, clock)
        async with manager_two.run():
            wire = await manager_two.get(task_id, "alice", FORM_CAPS)
            assert wire["status"] == "input_required" and wire["inputRequests"] == {"q1": FORM}
            assert await manager_two.update(task_id, "alice", {"q1": accept("Zoe")}) == ACK
            await wait_status(store_two, task_id, "alice", "completed")
            assert result_text(await manager_two.get(task_id, "alice", FORM_CAPS)) == "hello Zoe"
        assert [c[2] for c in new_runner.calls] == [{"q1": accept("Zoe")}]


# --- cleanup ------------------------------------------------------------------------------------------


@anyio_test
async def test_expired_tasks_are_deleted_at_startup_and_periodically(db_path, clock):
    expired: list[str] = []
    got = {"t0": anyio.Event(), "t1": anyio.Event(), "late": anyio.Event()}

    async def on_expired(task_id: str) -> None:
        expired.append(task_id)
        got[task_id].set()

    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(Hold())}, clock, on_expired=on_expired)
        await store.inner.create_task(raw_record("t0"))
        await store.inner.create_task(raw_record("t1"))
        clock.advance(120)  # both are past their 60 s ttl
        async with manager.run():
            with anyio.fail_after(WAIT):
                await got["t0"].wait()
                await got["t1"].wait()
            first_passes = store.done["delete_expired"]
            await store.inner.create_task(raw_record("late", created_at=clock(), updated_at=clock()))
            clock.advance(120)
            with anyio.fail_after(WAIT):
                await got["late"].wait()
        assert first_passes >= 1 and store.done["delete_expired"] > first_passes
        assert sorted(expired) == ["late", "t0", "t1"]


@anyio_test
async def test_a_failing_expiry_callback_does_not_stop_the_others(db_path, clock, caplog):
    caplog.set_level(logging.DEBUG)
    called: list[str] = []
    finished = anyio.Event()

    async def on_expired(task_id: str) -> None:
        called.append(task_id)
        if task_id == "t0":
            raise Boom("SECRET-CALLBACK")
        if len(called) == 3:
            finished.set()

    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock, on_expired=on_expired)
        for index in range(3):
            await store.inner.create_task(raw_record(f"t{index}"))
        clock.advance(120)
        async with manager.run():
            with anyio.fail_after(WAIT):
                await finished.wait()
    assert called == ["t0", "t1", "t2"]
    assert "Boom" in caplog.text and "SECRET-CALLBACK" not in caplog.text


@anyio_test
async def test_a_failing_cleanup_pass_does_not_stop_the_loop(db_path, clock, caplog):
    caplog.set_level(logging.DEBUG)
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        store.fail("delete_expired", Boom("SECRET-DELETE"), times=2)
        async with manager.run():
            await store.wait_done("delete_expired", 4)
            task_id = (await manager.create(call()))["taskId"]
            await wait_status(store, task_id, "alice", "completed")
    assert "Boom" in caplog.text and "SECRET-DELETE" not in caplog.text


@anyio_test
async def test_cleanup_works_without_a_callback(db_path, clock):
    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(finish_now)}, clock)
        await store.inner.create_task(raw_record("t0"))
        clock.advance(120)
        async with manager.run():
            await store.wait_done("delete_expired", 2)
        assert store.results["delete_expired"][0] == ["t0"]


# --- secrets ------------------------------------------------------------------------------------------


@anyio_test
async def test_logs_and_responses_do_not_contain_user_data(db_path, clock, caplog):
    caplog.set_level(logging.DEBUG)
    argument_marker, answer_marker = "ARG-MARK-77", "ANS-MARK-88"
    seen: list[str] = []

    async def fn(run_id, arguments, answers):
        if not answers:
            return NeedsInput({"q1": FORM})
        if answers["q1"]["action"] == "accept":
            raise RuntimeError(f"{argument_marker}{answer_marker}")
        return NeedsInput({"q1": FORM})  # a contract violation: the key was answered

    async with open_store(db_path, clock) as store:
        manager = make_manager(store, {"job": Runner(fn)}, clock)
        async with manager.run():
            ids = []
            for _ in range(2):
                created = await manager.create(call(arguments={"k": argument_marker}, capabilities=FORM_CAPS))
                seen.append(json.dumps(created))
                ids.append(created["taskId"])
            for task_id in ids:
                await wait_status(store, task_id, "alice", "input_required")
            await manager.update(ids[0], "alice", {"q1": accept(answer_marker)})
            await manager.update(ids[1], "alice", {"q1": {"action": "decline"}})
            await wait_status(store, ids[0], "alice", "completed")
            await wait_status(store, ids[1], "alice", "failed")
            for task_id in ids:
                seen.append(json.dumps(await manager.get(task_id, "alice", FORM_CAPS)))
            seen.append(json.dumps(await manager.cancel(ids[0], "alice")))
    everything = "\n".join(seen) + caplog.text
    assert argument_marker not in everything and answer_marker not in everything
    for task_id in ids:
        assert task_id[:7] not in caplog.text


def test_held_tasks_do_not_hide_compatible_work(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "_CLAIM_BATCH", 1)

    async def main():
        clock = Clock()
        runner = Runner(finish_now)
        async with open_store(tmp_path / "tasks.db", clock) as store:
            for i in range(12):
                await store.create_task(raw_record(str(i), graph_version="old"))
            await store.create_task(raw_record("new", graph_version="current"))
            manager = make_manager(store, {"job": runner}, clock, graph_versions={"job": "current"})
            async with manager.run():
                await store.wait_done("claimable_tasks", 1)
                assert store.results["claimable_tasks"][0] == ["new"]
                await wait_status(store, "new", "alice", "completed")
            assert [args[0] for args in runner.calls] == ["new"]

    anyio.run(main)


@pytest.mark.parametrize("explicit", [False, True], ids=["registered-runner", "version-map"])
def test_direct_graph_registration_keeps_runner_hold_nonterminal(tmp_path, explicit):
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph

    from mcp_extensions_kit.graph import GraphRunner, ask_user

    async def main():
        saver = InMemorySaver()
        clock = Clock()
        graph = StateGraph(dict)
        def review(state):
            question = FormRequest("Name?", FORM["params"]["requestedSchema"])
            return {"ok": ask_user(question).accepted}

        graph.add_node("review", review)
        graph.add_edge(START, "review")
        graph.add_edge("review", END)
        async with open_store(tmp_path / "tasks.db", clock) as store:
            def registered(version):
                runner = GraphRunner(graph, saver, name="job", graph_version="other" if explicit else version)
                options = {"graph_versions": {"job": version}} if explicit else {}
                return make_manager(store, {"job": runner}, clock, **options)

            original = registered("v1")
            async with original.run():
                tid = (await original.create(call(capabilities=FORM_CAPS)))["taskId"]
                paused = await wait_status(store, tid, "alice", "input_required")
            changed = registered("v2")
            answers = {next(iter(paused.input_requests)): accept()}
            async with changed.run():
                with pytest.raises(MCPError, match="graph version"):
                    await changed.update(tid, "alice", answers)
                assert (await changed.get(tid, "alice", FORM_CAPS))["status"] == "input_required"
            async with original.run():
                await original.update(tid, "alice", answers)
                done = await wait_status(store, tid, "alice", "completed")
                assert done.result["structuredContent"] == {"ok": True}

    anyio.run(main)


def test_runner_version_hold_is_never_stored_as_a_tool_error(tmp_path, monkeypatch):
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph

    from mcp_extensions_kit.graph import GraphRunner, ask_user

    monkeypatch.setattr(tasks, "_POLL_INTERVAL", 60)

    async def main():
        graph = StateGraph(dict)
        graph.add_node("ask", lambda state: ask_user(FormRequest("Name?", FORM["params"]["requestedSchema"])))
        graph.add_edge(START, "ask")
        graph.add_edge("ask", END)
        saver = InMemorySaver()
        original = GraphRunner(graph, saver, name="job", graph_version="v1")
        await original.advance("t", {}, {})
        changed = GraphRunner(graph, saver, name="job", graph_version="v2")
        # The task row passes the registration check, but the delegated checkpoint belongs to v1.
        async with open_store(tmp_path / "tasks.db", Clock()) as store:
            await store.create_task(raw_record("t", graph_version="v2"))
            delegated = Runner(changed.advance)
            manager = make_manager(store, {"job": delegated}, Clock(), graph_versions={"job": "v2"})
            async with manager.run():
                await store.wait_done("claim_task", 1)
                # The worker scans again after releasing the slot, even when it wrote no result.
                await store.wait_done("claimable_tasks", 2)
                assert delegated.calls and not manager._runs
                record = await store.get_task("t", "alice")
                assert record.status == "working" and record.result is None

    anyio.run(main)
