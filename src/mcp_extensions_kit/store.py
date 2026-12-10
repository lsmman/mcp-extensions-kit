"""SQLite implementation of the `Store` protocol in contracts.py.

Every state change reads, checks and writes inside one `BEGIN IMMEDIATE` transaction, so several
SQLiteStore instances (in one process or several) can share one database file. The clock is read
after the write lock is acquired: time spent waiting for the lock must not revive an expired lease.

Threading: each instance owns one connection. All database work runs in a worker thread, and a
lock lets only one thread use the connection at a time.

Cancellation: the worker thread cannot be stopped from the event loop. The thread call is not
abandoned on cancellation, so the caller's cancellation is delivered after the thread has finished.
A cancelled caller therefore never leaves a connection inside a transaction, but its write may still
have committed. Callers must treat a cancelled call as "outcome unknown", and every state transition
here is safe to observe after the fact.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

import anyio.to_thread

from .contracts import JSON, TERMINAL, TaskRecord

T = TypeVar("T")

# How long a writer waits for another writer's lock before sqlite gives up.
_BUSY_TIMEOUT_SECONDS = 30.0

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY,
        principal TEXT NOT NULL,
        tool TEXT NOT NULL,
        arguments TEXT NOT NULL,
        capabilities TEXT NOT NULL,
        status TEXT NOT NULL CHECK (
            status IN ('working', 'input_required', 'completed', 'failed', 'cancelled')
        ),
        status_message TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        ttl_ms INTEGER NOT NULL,
        expires_at REAL NOT NULL,
        input_requests TEXT NOT NULL,
        answers TEXT NOT NULL,
        result TEXT,
        error TEXT,
        lease_owner TEXT,
        lease_until REAL,
        CHECK ((lease_owner IS NULL) = (lease_until IS NULL)),
        CHECK (lease_owner IS NULL OR status = 'working')
    )
    """,
    "CREATE INDEX IF NOT EXISTS tasks_by_status ON tasks (status, created_at)",
    "CREATE INDEX IF NOT EXISTS tasks_by_expiry ON tasks (expires_at)",
    # Every question key a task has ever asked. A key is never reused, even after its answer is gone.
    """
    CREATE TABLE IF NOT EXISTS used_keys (
        task_id TEXT NOT NULL REFERENCES tasks (task_id) ON DELETE CASCADE,
        key TEXT NOT NULL,
        PRIMARY KEY (task_id, key)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS tokens (
        token_id TEXT PRIMARY KEY,
        expires_at REAL NOT NULL
    ) WITHOUT ROWID
    """,
    "CREATE INDEX IF NOT EXISTS tokens_by_expiry ON tokens (expires_at)",
)

_COLUMNS = (
    "task_id, principal, tool, arguments, capabilities, status, status_message, created_at, updated_at, "
    "ttl_ms, input_requests, answers, result, error, lease_owner, lease_until"
)


def _dumps(value: Any) -> str:
    return json.dumps(value, allow_nan=False)


def _loads_optional(text: str | None) -> JSON | None:
    return None if text is None else json.loads(text)


def _check_finite(value: float, name: str) -> None:
    if not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")


def _check_lease_seconds(lease_seconds: float) -> None:
    _check_finite(lease_seconds, "lease_seconds")
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")


def _to_record(row: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        task_id=row["task_id"],
        principal=row["principal"],
        tool=row["tool"],
        arguments=json.loads(row["arguments"]),
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        ttl_ms=row["ttl_ms"],
        capabilities=json.loads(row["capabilities"]),
        status_message=row["status_message"],
        input_requests=json.loads(row["input_requests"]),
        answers=json.loads(row["answers"]),
        result=_loads_optional(row["result"]),
        error=_loads_optional(row["error"]),
        graph_version=row["graph_version"] if "graph_version" in row.keys() else None,
    )


def _holds_lease(row: sqlite3.Row | None, owner: str, now: float) -> bool:
    return (
        row is not None
        and row["status"] == "working"
        and row["lease_owner"] == owner
        and row["lease_until"] is not None
        and row["lease_until"] > now
    )


_PREPARE_LOCK = threading.Lock()


def prepare_owner_only_file(path: Path) -> None:
    """Create `path` as 0600 so it is never readable by others, or tighten an existing file.

    POSIX record locks belong to the process: closing any descriptor of a file drops every lock
    this process holds on it, including those of open SQLite connections. So an existing file is
    changed by path and never opened. A new file is created and closed under a lock, and callers
    connect only after this returns, so no other caller can connect to the new file before the
    close. A connection opened some other way is not covered.

    A symlink to an existing file is followed. A symlink whose target does not exist raises
    `ValueError`: the file is never created through a symlink, as elsewhere in this library.
    """
    with _PREPARE_LOCK:
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # O_EXCL fails on any symlink, even one whose target is missing.
            if os.path.islink(path) and not os.path.exists(path):
                raise ValueError(
                    f"{path} is a symlink to a file that does not exist; "
                    "create the target file first or use a plain path"
                ) from None
            os.chmod(path, 0o600)
            return
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)


class SQLiteStore:
    """A `Store` kept in one SQLite file (WAL, synchronous=FULL), safe across threads and processes.

    `path` may be a symlink to an existing file. A symlink whose target does not exist is refused
    with `ValueError` on first use.
    """

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self._path = Path(path)
        self._clock = clock
        self._lock = threading.Lock()  # guards _conn and _closed; one thread at a time
        self._conn: sqlite3.Connection | None = None
        self._closed = False

    # --- plumbing ------------------------------------------------------------

    async def _run(self, work: Callable[[], T]) -> T:
        # abandon_on_cancel stays False: an abandoned thread could still be using the connection
        # while the caller moves on.
        return await anyio.to_thread.run_sync(self._locked, work)

    def _locked(self, work: Callable[[], T]) -> T:
        with self._lock:
            if self._closed:
                raise RuntimeError("the store is closed")
            return work()

    def _connection(self) -> sqlite3.Connection:
        """The open connection, created on first use. The caller holds the lock."""
        if self._conn is None:
            self._conn = self._open()
        return self._conn

    def _open(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # SQLite gives the -wal and -shm files the mode of the main file.
        prepare_owner_only_file(self._path)
        conn = sqlite3.connect(
            self._path,
            timeout=_BUSY_TIMEOUT_SECONDS,
            isolation_level=None,  # transactions are explicit
            check_same_thread=False,  # the lock serializes use across worker threads
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA synchronous = FULL")
            self._enable_wal(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in _SCHEMA:
                    conn.execute(statement)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        except BaseException:
            conn.close()
            raise
        return conn

    @staticmethod
    def _enable_wal(conn: sqlite3.Connection) -> None:
        # Switching the journal mode can report "locked" at once when another process is doing the
        # same, without waiting for the busy timeout, so retry for a bounded time.
        deadline = time.monotonic() + _BUSY_TIMEOUT_SECONDS
        while True:
            try:
                mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            except sqlite3.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
                continue
            if str(mode).lower() != "wal":
                raise RuntimeError("the database does not support WAL")
            return

    @contextmanager
    def _tx(self) -> Iterator[tuple[sqlite3.Connection, float]]:
        """A write transaction. Yields the connection and the time, read once the lock is held."""
        conn = self._connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            now = self._clock()
            yield conn, now
            conn.execute("COMMIT")
        except BaseException:
            self._rollback(conn)
            raise

    def _rollback(self, conn: sqlite3.Connection) -> None:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        if conn.in_transaction:
            # Could not leave the transaction: drop the connection so nobody reuses it mid-transaction.
            conn.close()
            self._conn = None

    def _visible(
        self, conn: sqlite3.Connection, task_id: str, now: float, principal: str | None = None
    ) -> sqlite3.Row | None:
        """The task row if it is not expired (and belongs to `principal`, when given)."""
        sql = "SELECT * FROM tasks WHERE task_id = ? AND expires_at > ?"
        params: list[Any] = [task_id, now]
        if principal is not None:
            sql += " AND principal = ?"
            params.append(principal)
        return conn.execute(sql, params).fetchone()

    async def close(self) -> None:
        """Close the connection. Safe to call more than once."""

        def work() -> None:
            with self._lock:
                self._closed = True
                conn, self._conn = self._conn, None
                if conn is not None:
                    conn.close()

        await anyio.to_thread.run_sync(work)

    # --- Store ---------------------------------------------------------------

    async def create_task(self, record: TaskRecord) -> None:
        if (
            record.status != "working"
            or record.answers
            or record.input_requests
            or record.result is not None
            or record.error is not None
        ):
            raise ValueError("a new task must be `working` with no answers, requests, result or error")
        _check_finite(record.created_at, "created_at")
        _check_finite(record.updated_at, "updated_at")
        _check_finite(record.ttl_ms, "ttl_ms")

        def work() -> None:
            arguments = _dumps(record.arguments)
            capabilities = _dumps(record.capabilities)
            with self._tx() as (conn, _now):
                if conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (record.task_id,)).fetchone():
                    raise ValueError("a task with this id already exists")
                version = record.graph_version
                extra_column, extra_value, extra_args = "", "", ()
                if version is not None:
                    # Migrate only when writing the first versioned task, under the same write lock.
                    columns = conn.execute("PRAGMA table_info(tasks)")
                    if "graph_version" not in {col["name"] for col in columns}:
                        conn.execute("ALTER TABLE tasks ADD COLUMN graph_version TEXT")
                    extra_column, extra_value, extra_args = ", graph_version", ", ?", (version,)
                conn.execute(
                    f"INSERT INTO tasks ({_COLUMNS}, expires_at{extra_column}) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', '{}', NULL, NULL, NULL, NULL, ?"
                    f"{extra_value})",
                    (
                        record.task_id,
                        record.principal,
                        record.tool,
                        arguments,
                        capabilities,
                        record.status,
                        record.status_message,
                        record.created_at,
                        record.updated_at,
                        record.ttl_ms,
                        record.created_at + record.ttl_ms / 1000,
                        *extra_args,
                    ),
                )

        await self._run(work)

    async def get_task(self, task_id: str, principal: str) -> TaskRecord | None:
        def work() -> TaskRecord | None:
            conn = self._connection()
            row = self._visible(conn, task_id, self._clock(), principal)
            return None if row is None else _to_record(row)

        return await self._run(work)

    async def claim_task(
        self, task_id: str, owner: str, lease_seconds: float, *,
        graph_versions: Mapping[str, str] | None = None,
    ) -> TaskRecord | None:
        _check_lease_seconds(lease_seconds)

        def work() -> TaskRecord | None:
            with self._tx() as (conn, now):
                row = self._visible(conn, task_id, now)
                if row is None or row["status"] != "working":
                    return None
                if row["lease_until"] is not None and row["lease_until"] > now:
                    return None
                record = _to_record(row)
                if record.graph_version != (graph_versions or {}).get(record.tool):
                    return None
                conn.execute(
                    "UPDATE tasks SET lease_owner = ?, lease_until = ? WHERE task_id = ?",
                    (owner, now + lease_seconds, task_id),
                )
                return record

        return await self._run(work)

    async def renew_lease(self, task_id: str, owner: str, lease_seconds: float) -> bool:
        _check_lease_seconds(lease_seconds)

        def work() -> bool:
            with self._tx() as (conn, now):
                if not _holds_lease(self._visible(conn, task_id, now), owner, now):
                    return False
                # updated_at is deliberately left alone: a renewal is not a change to the task.
                conn.execute(
                    "UPDATE tasks SET lease_until = ? WHERE task_id = ?", (now + lease_seconds, task_id)
                )
                return True

        return await self._run(work)

    async def pause_task(self, task_id: str, owner: str, requests: Mapping[str, JSON]) -> bool:
        if not requests:
            raise ValueError("pause_task needs at least one request")

        def work() -> bool:
            encoded = _dumps(dict(requests))
            with self._tx() as (conn, now):
                if not _holds_lease(self._visible(conn, task_id, now), owner, now):
                    return False  # checked first, so a stale owner is told "no" and not "bad keys"
                used = {
                    r["key"] for r in conn.execute("SELECT key FROM used_keys WHERE task_id = ?", (task_id,))
                }
                if used.intersection(requests):
                    raise ValueError("a question key was already used by this task")
                conn.executemany(
                    "INSERT INTO used_keys (task_id, key) VALUES (?, ?)", [(task_id, key) for key in requests]
                )
                conn.execute(
                    "UPDATE tasks SET status = 'input_required', input_requests = ?, answers = '{}', "
                    "lease_owner = NULL, lease_until = NULL, updated_at = ? WHERE task_id = ?",
                    (encoded, now, task_id),
                )
                return True

        return await self._run(work)

    async def add_answers(
        self, task_id: str, principal: str, answers: Mapping[str, JSON]
    ) -> TaskRecord | None:
        def work() -> TaskRecord | None:
            _dumps(dict(answers))  # reject NaN before taking the lock
            with self._tx() as (conn, now):
                row = self._visible(conn, task_id, now, principal)
                if row is None:
                    return None
                if row["status"] != "input_required":
                    return _to_record(row)
                requests = json.loads(row["input_requests"])
                saved = json.loads(row["answers"])
                fresh = {k: v for k, v in answers.items() if k in requests}
                if not fresh:
                    return _to_record(row)
                saved.update(fresh)
                # input_requests lists only the questions still waiting; `answers` keeps the whole round.
                # The last answer moves the task to working in this same transaction.
                remaining = {key: ask for key, ask in requests.items() if key not in saved}
                status = "input_required" if remaining else "working"
                conn.execute(
                    "UPDATE tasks SET status = ?, input_requests = ?, answers = ?, updated_at = ? "
                    "WHERE task_id = ?",
                    (status, _dumps(remaining), _dumps(saved), now, task_id),
                )
                return _to_record(self._visible(conn, task_id, now, principal))  # type: ignore[arg-type]

        return await self._run(work)

    async def finish_task(
        self,
        task_id: str,
        owner: str,
        *,
        result: JSON | None = None,
        error: JSON | None = None,
        message: str | None = None,
    ) -> bool:
        if (result is None) == (error is None):
            raise ValueError("pass exactly one of result and error")

        def work() -> bool:
            encoded_result = None if result is None else _dumps(result)
            encoded_error = None if error is None else _dumps(error)
            with self._tx() as (conn, now):
                if not _holds_lease(self._visible(conn, task_id, now), owner, now):
                    return False
                conn.execute(
                    "UPDATE tasks SET status = ?, status_message = ?, result = ?, error = ?, "
                    "input_requests = '{}', answers = '{}', lease_owner = NULL, lease_until = NULL, "
                    "updated_at = ? WHERE task_id = ?",
                    (
                        "completed" if result is not None else "failed",
                        message,
                        encoded_result,
                        encoded_error,
                        now,
                        task_id,
                    ),
                )
                return True

        return await self._run(work)

    async def cancel_task(self, task_id: str, principal: str) -> TaskRecord | None:
        def work() -> TaskRecord | None:
            with self._tx() as (conn, now):
                row = self._visible(conn, task_id, now, principal)
                if row is None:
                    return None
                if row["status"] in TERMINAL:
                    return _to_record(row)
                conn.execute(
                    "UPDATE tasks SET status = 'cancelled', input_requests = '{}', answers = '{}', "
                    "lease_owner = NULL, lease_until = NULL, updated_at = ? WHERE task_id = ?",
                    (now, task_id),
                )
                return _to_record(self._visible(conn, task_id, now, principal))  # type: ignore[arg-type]

        return await self._run(work)

    async def claimable_tasks(
        self, limit: int = 100, *, graph_versions: Mapping[str, str] | None = None
    ) -> list[str]:
        def work() -> list[str]:
            if limit <= 0:
                return []
            conn = self._connection()
            now = self._clock()
            # A fresh or main DB has no version column. The first column with this name wins,
            # so the trailing NULL supplies it only until the first versioned insert.
            conn.create_function("registered_version", 1, (graph_versions or {}).get)
            rows = conn.execute(
                "SELECT task_id FROM (SELECT rowid AS seq, *, NULL AS graph_version FROM tasks) "
                "WHERE status = 'working' AND expires_at > ? AND (lease_until IS NULL OR lease_until <= ?) "
                "AND graph_version IS registered_version(tool) ORDER BY created_at, seq LIMIT ?",
                (now, now, limit),
            )
            return [row["task_id"] for row in rows]

        return await self._run(work)

    async def delete_expired(self) -> list[str]:
        def work() -> list[str]:
            with self._tx() as (conn, now):
                conn.execute("DELETE FROM tokens WHERE expires_at <= ?", (now,))
                # A task whose lease is still live stays until the lease ends.
                ids = [
                    row["task_id"]
                    for row in conn.execute(
                        "SELECT task_id FROM tasks WHERE expires_at <= ? "
                        "AND (lease_until IS NULL OR lease_until <= ?) ORDER BY rowid",
                        (now, now),
                    )
                ]
                conn.executemany("DELETE FROM used_keys WHERE task_id = ?", [(i,) for i in ids])
                conn.executemany("DELETE FROM tasks WHERE task_id = ?", [(i,) for i in ids])
                return ids

        return await self._run(work)

    async def consume_once(self, token_id: str, expires_at: float) -> bool:
        _check_finite(expires_at, "expires_at")

        def work() -> bool:
            with self._tx() as (conn, now):
                if expires_at <= now:
                    return False
                row = conn.execute("SELECT expires_at FROM tokens WHERE token_id = ?", (token_id,)).fetchone()
                if row is not None and row["expires_at"] > now:
                    return False  # a live row is never reused
                # Either no row, or the old one has expired and may be replaced.
                conn.execute(
                    "INSERT INTO tokens (token_id, expires_at) VALUES (?, ?) "
                    "ON CONFLICT (token_id) DO UPDATE SET expires_at = excluded.expires_at",
                    (token_id, expires_at),
                )
                return True

        return await self._run(work)

    async def is_consumed(self, token_id: str) -> bool:
        """Read-only: True if a row exists and has not expired. It never inserts or extends a row."""

        def work() -> bool:
            conn = self._connection()
            row = conn.execute(
                "SELECT 1 FROM tokens WHERE token_id = ? AND expires_at > ?", (token_id, self._clock())
            ).fetchone()
            return row is not None

        return await self._run(work)
