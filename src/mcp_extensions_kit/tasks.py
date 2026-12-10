"""Task execution, recovery and the `tasks/*` methods of the Tasks extension.

`TaskManager` depends only on the `Store` and `Runner` protocols. A task is created in the store and
is executed by whichever manager claims it. Every run holds a lease with its own owner, renews it
while it works and gives up when the lease is lost. The store checks the lease on every write, so a
run that lost its lease cannot store anything.

What a crash can leave behind
-----------------------------
* Shutdown cancels the runs and leaves their tasks `working`. The store cannot release a lease, so
  another server (or this one, after a restart) recovers them once the lease has expired. Shutdown is
  never stored as a failure.
* If `pause_task` or `finish_task` fails with a temporary error, the task stays `working` and is
  recovered the same way. The Runner contract makes the repeat safe: a runner that paused again returns
  the same questions with keys the store has never seen, and a finished run returns its saved result.
* Expired tasks are deleted first and `on_expired` is called afterwards, so a crash in between leaves
  that run's checkpoints behind. Cleanup is best effort.

Security notes: a task id is a credential for anonymous callers, so logs hold at most a 6 character
prefix of it, the type name of an exception and nothing else. Exception messages and tracebacks can
contain user data and are never logged or stored. Cancellation is cooperative: work that already
happened outside the process cannot be undone.
"""

from __future__ import annotations

import copy
import datetime
import json
import logging
import math
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import anyio
from mcp.shared.exceptions import MCPError

from .contracts import (
    GRAPH_VERSION_HOLD,
    INTERNAL_ERROR,
    JSON,
    TASKS,
    CallInfo,
    Completed,
    GraphVersionHold,
    NeedsInput,
    Runner,
    Store,
    TaskRecord,
    check_call_tool_result,
    graph_version_error,
    invalid_params,
    missing_capability,
    text_result,
)
from .elicitation import parse_answer, parse_request, require_modes
from .graph import GraphRunner, _check_graph_version

logger = logging.getLogger(__name__)

# Timings and limits. Tests change them.
_POLL_INTERVAL = 0.5  # seconds between looks for claimable tasks when nothing wakes the worker
_MAX_CONCURRENT_RUNS = 8
_CLAIM_BATCH = 100  # tasks looked at per pass
_QUARANTINE_SECONDS = 5.0  # a task that could not be started is skipped for this long
_CLEANUP_INTERVAL = 60.0
_BACKOFF_BASE = 0.5  # after a failed pass the worker waits base * 2**failures, up to the maximum
_BACKOFF_MAX = 30.0

# The only text a client ever sees about a failed run.
_INTERNAL_MESSAGE = "Internal error"
_FAILED_STATUS_MESSAGE = "The task failed"

_ACK: JSON = {"resultType": "complete"}
_TOOL_FAILED_TEXT = "The tool failed. It might have done part of its work."
_ABANDONED = object()  # what a run yields when its lease was lost or the user cancelled it


def _not_found() -> MCPError:
    # One error for unknown, expired and other users' tasks, so that ids cannot be probed.
    return invalid_params("Task not found")


def _tool_failed_result() -> JSON:
    return text_result(_TOOL_FAILED_TEXT, is_error=True)


def _internal_error() -> JSON:
    return {"code": INTERNAL_ERROR, "message": _INTERNAL_MESSAGE}


def _iso(timestamp: float) -> str:
    moment = datetime.datetime.fromtimestamp(timestamp, tz=datetime.UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json_copy(value: Any) -> Any:
    """A deep copy made of plain JSON types. Raises if `value` is not exactly representable in JSON."""
    copied = json.loads(json.dumps(value, allow_nan=False))
    if copied != value:  # tuples, non-string keys and the like change in a round trip
        raise ValueError("not JSON-safe")
    return copied


class _ContractViolation(Exception):
    """The runner broke its contract. `reason` is fixed text, safe to log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(slots=True)
class _RunnerFailed:
    kind: str  # exception type name, safe to log


@dataclass(slots=True)
class _Run:
    """A run that this process is claiming or executing."""

    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    reason: str | None = None  # why the run was abandoned; set at most once
    lease_deadline: float = 0.0  # time.monotonic() value after which the lease may be gone

    def abandon(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason
            self.scope.cancel()


def _checked_result(result: Any) -> JSON:
    """A copy of `result` if it can be stored as the result of a task, else _ContractViolation."""
    if not isinstance(result, dict) or not isinstance(result.get("content"), list):
        raise _ContractViolation("result is not a CallToolResult")
    if result.get("resultType", "complete") != "complete":
        raise _ContractViolation("result has an unexpected resultType")
    if not isinstance(result.get("isError", False), bool):
        raise _ContractViolation("result.isError is not a boolean")
    try:
        copied = _json_copy(result)
    except (ValueError, TypeError, RecursionError):
        raise _ContractViolation("result is not JSON-safe") from None
    try:
        check_call_tool_result(copied)  # the same check as an inline call in server.py
    except Exception:
        raise _ContractViolation("result is not a CallToolResult") from None
    return copied


class TaskManager:
    """Creates tasks, runs them with the matching Runner and serves `tasks/get|update|cancel`.

    `create` works only while `run()` is active. If its caller is cancelled while the task is being
    stored, no id is returned but the task may exist and may still run.
    """

    def __init__(
        self,
        store: Store,
        runners: Mapping[str, Runner],
        *,
        graph_versions: Mapping[str, str] | None = None,
        ttl_ms: int = 86_400_000,
        poll_interval_ms: int = 1000,
        lease_seconds: float = 30,
        clock: Callable[[], float] = time.time,
        on_expired: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be a positive number")
        self._store = store
        self._runners = dict(runners)
        # A directly registered GraphRunner declares its version here. Servers pass their tool registry.
        if graph_versions is None:
            graph_versions = {name: r.graph_version for name, r in runners.items()
                              if isinstance(r, GraphRunner) and r.graph_version is not None}
        self._graph_versions = dict(graph_versions)
        self._claim_options = {"graph_versions": self._graph_versions} if self._graph_versions else {}
        for version in self._graph_versions.values():
            _check_graph_version(version)
        self._ttl_ms = ttl_ms
        self._poll_interval_ms = poll_interval_ms
        self._lease_seconds = lease_seconds
        self._clock = clock
        self._on_expired = on_expired

        self._entered = False  # run() is active (or shutting down)
        self._group: anyio.abc.TaskGroup | None = None  # set only while new work is accepted
        self._wake_event: anyio.Event | None = None
        self._runs: dict[str, _Run] = {}  # runs of this process, by task id
        self._quarantine: dict[str, float] = {}  # task id -> time.monotonic() until which it is skipped

    # --- running ------------------------------------------------------------------------------------

    def run(self) -> AbstractAsyncContextManager[None]:
        """Execute and recover tasks while the context is open. It may not be entered twice at once."""
        return self._run()

    @asynccontextmanager
    async def _run(self):
        if self._entered:
            raise RuntimeError("run() is already active")
        self._entered = True
        try:
            self._wake_event = anyio.Event()
            try:
                async with anyio.create_task_group() as group:
                    self._group = group
                    group.start_soon(self._worker)
                    group.start_soon(self._cleanup_loop)
                    try:
                        yield
                    finally:
                        self._group = None
                        group.cancel_scope.cancel()
            except BaseExceptionGroup as errors:
                # The task group wraps what the body raised. Callers should see the original.
                if len(errors.exceptions) == 1:
                    raise errors.exceptions[0] from None
                raise
        finally:
            self._group = None
            self._wake_event = None
            self._runs.clear()
            self._quarantine.clear()
            self._entered = False

    def _wake(self) -> None:
        if self._wake_event is not None:
            self._wake_event.set()

    async def _worker(self) -> None:
        failures = 0
        while True:
            # A fresh event first, then the scan: a wake-up that arrives during the scan finds the
            # event already set when the worker waits, so none is lost.
            wake = self._wake_event = anyio.Event()
            delay = _POLL_INTERVAL
            try:
                had_errors = await self._claim_available()
            except Exception as exc:
                self._log_error("claim pass failed", None, exc)
                had_errors = True
            if had_errors:
                failures += 1
                delay = min(_BACKOFF_BASE * 2 ** min(failures, 16), _BACKOFF_MAX)
            else:
                failures = 0
            with anyio.move_on_after(delay):
                await wake.wait()

    async def _claim_available(self) -> bool:
        """Start runs for claimable tasks while there is room. Returns True if anything went wrong."""
        free = _MAX_CONCURRENT_RUNS - len(self._runs)
        if free <= 0:
            return False
        now = time.monotonic()
        self._quarantine = {i: until for i, until in self._quarantine.items() if until > now}
        # Skipped tasks come first in the list, so the list must be long enough to reach past them.
        limit = _CLAIM_BATCH + len(self._quarantine) + len(self._runs)
        had_errors = False
        for task_id in await self._store.claimable_tasks(limit, **self._claim_options):
            if free <= 0:
                break
            if task_id in self._runs or task_id in self._quarantine:
                continue
            try:
                started = await self._start(task_id)
            except Exception as exc:
                self._log_error("could not start", task_id, exc)
                self._quarantine[task_id] = time.monotonic() + _QUARANTINE_SECONDS
                had_errors = True
                continue
            if started:
                free -= 1
        return had_errors

    async def _start(self, task_id: str) -> bool:
        owner = secrets.token_urlsafe(16)  # unique for every claim
        claimed_at = time.monotonic()  # before the claim, so the deadline is never too late
        run = _Run()
        # A local cancellation can arrive while the store is returning a successful claim.
        self._runs[task_id] = run
        started = False
        try:
            record = await self._store.claim_task(task_id, owner, self._lease_seconds, **self._claim_options)
            if record is None or run.reason is not None:
                return False
            runner = self._runners.get(record.tool)
            if runner is None:
                # Retrying could never help (for example after a redeploy), so fail it once.
                await self._finish_error(record, owner, _internal_error(), _FAILED_STATUS_MESSAGE)
                return False
            assert self._group is not None
            self._group.start_soon(self._run_task, record, owner, runner, run, claimed_at)
            started = True
            return True
        finally:
            if not started:
                self._runs.pop(task_id, None)

    # --- one run ------------------------------------------------------------------------------------

    async def _run_task(self, record: TaskRecord, owner: str, runner: Runner, run: _Run, claimed_at: float):
        try:
            outcome = await self._drive(record, owner, runner, run, claimed_at)
            if outcome is not _ABANDONED:
                await self._settle(record, owner, outcome)
        except Exception as exc:  # one task must never take the worker down
            self._log_error("run ended with an error", record.task_id, exc)
        finally:
            self._runs.pop(record.task_id, None)
            self._wake()  # a slot is free

    async def _drive(
        self, record: TaskRecord, owner: str, runner: Runner, run: _Run, claimed_at: float
    ) -> Any:
        """Call the runner. Returns its outcome, a _RunnerFailed, or _ABANDONED."""
        if run.reason is not None:
            return _ABANDONED
        run.lease_deadline = claimed_at + self._lease_seconds
        result: Any = None
        with run.scope:
            async with anyio.create_task_group() as group:
                group.start_soon(self._watch_lease, run)
                group.start_soon(self._renew_lease, record.task_id, owner, run)
                try:
                    args = (record.task_id, copy.deepcopy(record.arguments), copy.deepcopy(record.answers))
                    if type(runner) is GraphRunner:
                        result = await runner._advance(*args, managed=True)  # version checked at claim
                    else:
                        result = await runner.advance(*args)
                except GraphVersionHold:
                    result = _ABANDONED
                except anyio.get_cancelled_exc_class():
                    # Ours (lease lost, user cancel) or an outer scope's (shutdown): let it through.
                    # Anything else is the runner raising CancelledError by itself: a failure.
                    if run.reason is not None or anyio.current_effective_deadline() == -math.inf:
                        raise
                    result = _RunnerFailed("CancelledError")
                except Exception as exc:
                    result = _RunnerFailed(type(exc).__name__)
                group.cancel_scope.cancel()  # stops the renewal tasks
        if run.reason is not None:
            # Lease lost or cancelled by the user: write nothing, even if the runner swallowed it.
            logger.info("task %s: run abandoned (%s)", record.task_id[:6], run.reason)
            return _ABANDONED
        if isinstance(result, _RunnerFailed):
            logger.error("task %s: the runner failed (%s)", record.task_id[:6], result.kind)
        return result

    async def _watch_lease(self, run: _Run) -> None:
        """Gives up when no renewal has succeeded for a whole lease, however the store behaves."""
        while True:
            remaining = run.lease_deadline - time.monotonic()
            if remaining <= 0:
                run.abandon("lease expired")
                return
            await anyio.sleep(remaining)

    async def _renew_lease(self, task_id: str, owner: str, run: _Run) -> None:
        interval = self._lease_seconds / 3
        while True:
            await anyio.sleep(interval)
            started = time.monotonic()
            try:
                renewed = await self._store.renew_lease(task_id, owner, self._lease_seconds)
            except Exception as exc:
                self._log_error("lease renewal failed", task_id, exc)
                continue  # the watchdog decides when it is too late
            if not renewed:
                run.abandon("lease lost")
                return
            run.lease_deadline = started + self._lease_seconds

    # --- storing the outcome ------------------------------------------------------------------------

    async def _settle(self, record: TaskRecord, owner: str, outcome: Any) -> None:
        # A store error here propagates to _run_task, which leaves the task `working`. It is recovered
        # when the lease ends, and the Runner contract makes running it again safe.
        try:
            if isinstance(outcome, _RunnerFailed):
                # A tool that raised is a tool error, not a JSON-RPC error: the spec reserves `failed`
                # for the latter. Same text as the inline path in server.py.
                await self._store.finish_task(record.task_id, owner, result=_tool_failed_result())
            elif isinstance(outcome, Completed):
                result = _checked_result(outcome.result)
                await self._store.finish_task(record.task_id, owner, result=result)
            elif isinstance(outcome, NeedsInput):
                await self._pause(record, owner, outcome)
            else:
                raise _ContractViolation("the runner returned neither Completed nor NeedsInput")
        except _ContractViolation as violation:
            logger.error("task %s: contract violation (%s)", record.task_id[:6], violation.reason)
            await self._finish_error(record, owner, _internal_error(), _FAILED_STATUS_MESSAGE)

    async def _pause(self, record: TaskRecord, owner: str, outcome: NeedsInput) -> None:
        requests = outcome.requests
        if not isinstance(requests, Mapping) or not requests:
            raise _ContractViolation("NeedsInput has no questions")
        wires: dict[str, JSON] = {}
        for key, wire in requests.items():
            if not isinstance(key, str) or not key:
                raise _ContractViolation("a question key is not a non-empty string")
            try:
                wires[key] = parse_request(wire).to_wire()  # stored in canonical form
            except Exception:
                raise _ContractViolation("a question is not a valid elicitation request") from None
        if set(wires) <= set(record.answers):
            raise _ContractViolation("every returned question was already answered")
        try:
            require_modes(record.capabilities, wires.values())  # what the client declared at creation
        except MCPError as exc:
            error: JSON = {"code": exc.code, "message": exc.message}
            if exc.data is not None:
                error["data"] = copy.deepcopy(exc.data)
            await self._finish_error(record, owner, error, exc.message)
            return
        try:
            await self._store.pause_task(record.task_id, owner, wires)
        except ValueError:
            raise _ContractViolation("a question key was used before") from None

    async def _finish_error(self, record: TaskRecord, owner: str, error: JSON, message: str) -> None:
        await self._store.finish_task(record.task_id, owner, error=error, message=message)

    def _log_error(self, what: str, task_id: str | None, exc: Exception) -> None:
        # Type name only: messages and tracebacks can hold user data.
        prefix = "" if task_id is None else f"task {task_id[:6]}: "
        logger.warning("%s%s (%s)", prefix, what, type(exc).__name__)

    # --- cleanup ------------------------------------------------------------------------------------

    async def _cleanup_loop(self) -> None:
        while True:
            try:
                await self._cleanup_once()
            except Exception as exc:
                self._log_error("cleanup failed", None, exc)
            await anyio.sleep(_CLEANUP_INTERVAL)

    async def _cleanup_once(self) -> None:
        for task_id in await self._store.delete_expired():
            if self._on_expired is None:
                continue
            try:
                await self._on_expired(task_id)
            except Exception as exc:
                self._log_error("on_expired failed", task_id, exc)

    # --- tasks/* ------------------------------------------------------------------------------------

    def _eligible(self, record: TaskRecord) -> bool:
        version = self._graph_versions.get(record.tool)
        return version == record.graph_version

    def _fields(self, record: TaskRecord) -> JSON:
        fields: JSON = {
            "taskId": record.task_id,
            "status": record.status,
            "createdAt": _iso(record.created_at),
            "lastUpdatedAt": _iso(record.updated_at),
            "ttlMs": record.ttl_ms,
            "pollIntervalMs": self._poll_interval_ms,
        }
        if record.status_message is not None:
            fields["statusMessage"] = record.status_message
        if record.status in ("working", "input_required") and not self._eligible(record):
            fields["statusMessage"] = GRAPH_VERSION_HOLD
        return fields

    async def create(self, call: CallInfo) -> JSON:
        """Store a new task and return its `CreateTaskResult`. The id exists only after the commit."""
        if call.tool not in self._runners:
            raise ValueError("no runner is registered for this tool")  # a server bug, not a client error
        if self._group is None:
            raise RuntimeError("run() is not active")
        if call.extension(TASKS) is None:
            raise missing_capability("The Tasks extension is required", {"extensions": {TASKS: {}}})
        now = self._clock()
        record = TaskRecord(
            task_id=secrets.token_urlsafe(32),
            principal=call.principal,
            tool=call.tool,
            graph_version=self._graph_versions.get(call.tool),
            arguments=copy.deepcopy(call.arguments),
            status="working",
            created_at=now,
            updated_at=now,
            ttl_ms=self._ttl_ms,
            capabilities=copy.deepcopy(call.capabilities),
        )
        try:
            await self._store.create_task(record)
        finally:
            self._wake()  # also when cancelled: the task may exist and should not wait for a poll
        return {"resultType": "task", **self._fields(record)}

    async def get(self, task_id: str, principal: str, capabilities: JSON) -> JSON:
        record = await self._lookup(task_id, principal)
        wire: JSON = {"resultType": "complete", **self._fields(record)}
        if record.status == "input_required":
            # The polling request must be able to answer what is asked. Checked after the lookup, so
            # that another user's task cannot be told apart from an unknown one.
            require_modes(capabilities, record.input_requests.values())
            wire["inputRequests"] = copy.deepcopy(record.input_requests)
        elif record.status == "completed":
            # A CallToolResult always carries resultType (core schema), also when inlined.
            wire["result"] = {"resultType": "complete", **copy.deepcopy(record.result or {})}
        elif record.status == "failed":
            wire["error"] = copy.deepcopy(record.error)
        return wire

    async def update(self, task_id: str, principal: str, responses: Mapping[str, Any]) -> JSON:
        if not isinstance(responses, Mapping):
            raise invalid_params("inputResponses must be an object")
        record = await self._lookup(task_id, principal)
        if record.status != "input_required":
            return dict(_ACK)  # working or finished: nothing to answer
        if not self._eligible(record):
            raise graph_version_error()
        # Validate every answer for an outstanding key before saving any. Keys are never reused, so
        # an answer that is valid for a key stays valid even if the outstanding set changes meanwhile.
        answers: dict[str, JSON] = {}
        for key, answer in responses.items():
            request = record.input_requests.get(key) if isinstance(key, str) else None
            if request is not None:
                answers[key] = parse_answer(request, answer).to_json()
        if answers:
            updated = await self._store.add_answers(task_id, principal, answers)
            if updated is None:
                raise _not_found()
            if updated.status == "working":
                self._wake()
        return dict(_ACK)

    async def cancel(self, task_id: str, principal: str) -> JSON:
        record = await self._store.cancel_task(task_id, principal)
        if record is None:
            raise _not_found()
        if record.status == "cancelled":
            run = self._runs.get(task_id)  # stored first; the local run is stopped afterwards
            if run is not None:
                run.abandon("cancelled")
        return dict(_ACK)

    async def _lookup(self, task_id: str, principal: str) -> TaskRecord:
        record = await self._store.get_task(task_id, principal) if isinstance(task_id, str) else None
        if record is None:
            raise _not_found()
        return record
