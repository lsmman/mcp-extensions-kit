"""Types and protocols shared by every module.

The lead owns this file. Modules depend on it and not on each other, except where
docs/design.md says otherwise.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import mcp_types
from mcp.shared.exceptions import MCPError

PROTOCOL_VERSION = "2026-07-28"
TASKS = "io.modelcontextprotocol/tasks"
SKILLS = "io.modelcontextprotocol/skills"
FILES = "io.modelcontextprotocol/files"
CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"

INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020
MISSING_CAPABILITY = -32021
GRAPH_VERSION_HOLD = "Incompatible graph version. Restore the original registration and retry."

JSON = dict[str, Any]
TaskStatus = Literal["working", "input_required", "completed", "failed", "cancelled"]
TERMINAL: frozenset[str] = frozenset({"completed", "failed", "cancelled"})


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def digest(value: Any) -> str:
    """SHA-256 hex of the canonical JSON form of `value`."""
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _json_value(value: Any) -> Any:
    """`value` with every integral float made an int, so that 1 and 1.0 compare equal.

    JSON has one number type: JSON Schema equality, which the file-upload draft uses to compare
    arguments, ignores how a number is written. Non-finite floats are left as they are, and
    canonical_json rejects them.
    """
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_value(item) for item in value]
    return value


def arguments_digest(arguments: Any) -> str:
    """Digest of tool arguments compared as JSON values: key order and number notation don't count."""
    return digest(_json_value(arguments))


def invalid_params(message: str) -> MCPError:
    return MCPError(INVALID_PARAMS, message)


class GraphVersionHold(RuntimeError):
    def __init__(self) -> None:
        super().__init__(GRAPH_VERSION_HOLD)


def graph_version_error(*, removed: bool = False) -> MCPError:
    return MCPError(INVALID_PARAMS if removed else -32000, GRAPH_VERSION_HOLD, data={"retryable": True})


def missing_capability(message: str, required: JSON) -> MCPError:
    """`required` is a ClientCapabilities object, such as {"extensions": {TASKS: {}}}."""
    return MCPError(MISSING_CAPABILITY, message, {"requiredCapabilities": required})


def text_result(text: str, *, is_error: bool = False) -> JSON:
    """A core `tools/call` result in wire form."""
    return {"resultType": "complete", "content": [{"type": "text", "text": text}], "isError": is_error}


def check_call_tool_result(result: Any) -> None:
    """Raises if `result` is not a valid `CallToolResult`.

    The one check for a tool result: server.py uses it for inline calls and tasks.py for task results,
    so both paths accept and refuse the same results.
    """
    mcp_types.CallToolResult.model_validate(result, by_name=False)


# --- Calls -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CallInfo:
    """The facts about one `tools/call` that the modules need. Rebuilt for every request."""

    tool: str
    arguments: JSON
    principal: str
    capabilities: JSON = field(default_factory=dict)

    @property
    def binding(self) -> Binding:
        return Binding(self.principal, "tools/call", self.tool, arguments_digest(self.arguments))

    def extension(self, identifier: str) -> JSON | None:
        """The client's settings for an extension, or None if this request did not declare it.

        The kit knows no extension `revision`, so a declaration that has one counts as absent.
        An empty settings object means "declared": test for `is not None`, never truthiness.
        """
        extensions = self.capabilities.get("extensions")
        settings = extensions.get(identifier) if isinstance(extensions, Mapping) else None
        if not isinstance(settings, Mapping) or "revision" in settings:
            return None
        return dict(settings)


@dataclass(frozen=True, slots=True)
class Binding:
    """What a sealed state belongs to. Every field must match when the state is opened."""

    principal: str
    method: str
    target: str
    arguments_digest: str


# --- Elicitation -----------------------------------------------------------


class ElicitRequest(Protocol):
    """Implemented by FormRequest and UrlRequest in elicitation.py."""

    def to_wire(self) -> JSON:
        """{"method": "elicitation/create", "params": {...}}"""
        ...


@dataclass(frozen=True, slots=True)
class ElicitAnswer:
    """A validated answer. For URL mode, `accept` is consent to open the URL, not completion."""

    action: Literal["accept", "decline", "cancel"]
    content: JSON | None = None

    @property
    def accepted(self) -> bool:
        return self.action == "accept"

    def to_json(self) -> JSON:
        return {"action": self.action, **({"content": self.content} if self.content is not None else {})}


# --- Resumable work (implemented by graph.py; used by server.py and tasks.py) -


@dataclass(frozen=True, slots=True)
class Completed:
    """Finished. `result` is a core CallToolResult in wire form; it may have isError: true."""

    result: JSON


@dataclass(frozen=True, slots=True)
class NeedsInput:
    """Paused. Maps each question's key to its request in wire form (see ElicitRequest.to_wire).

    A key is never reused during a run, even for the same question.
    """

    requests: dict[str, JSON]


Outcome = Completed | NeedsInput


class Runner(Protocol):
    """Work that survives a process restart. `run_id` identifies one durable run."""

    async def advance(self, run_id: str, arguments: JSON, answers: Mapping[str, JSON]) -> Outcome:
        """Start the run, or continue it from its last durable point, until it pauses or finishes.

        `answers` maps question keys to ElicitAnswer.to_json() values.
        Calling this again with the same values after a crash must be safe:
        - a run that never started starts;
        - an answer whose key is no longer pending is ignored;
        - if any pending question has no answer, return NeedsInput with every pending
          question, and do not run anything;
        - a finished run returns its saved result.
        Work after the last durable point can run again, so side effects must be idempotent.
        Exceptions propagate. The caller decides how to report them.
        """
        ...


# --- Persistence (implemented by store.py) ----------------------------------


@dataclass(frozen=True, slots=True)
class TaskRecord:
    task_id: str
    principal: str
    tool: str
    arguments: JSON
    status: TaskStatus
    created_at: float
    updated_at: float
    ttl_ms: int
    capabilities: JSON = field(default_factory=dict)
    status_message: str | None = None
    # Questions still waiting for an answer. Empty unless status is input_required.
    input_requests: dict[str, JSON] = field(default_factory=dict)
    # Answers saved for the current round. They stay until the next pause or the end, so that
    # a crash after the last answer cannot lose them.
    answers: dict[str, JSON] = field(default_factory=dict)
    result: JSON | None = None
    error: JSON | None = None
    graph_version: str | None = None


class Store(Protocol):
    """Durable state. Every method is atomic across threads and processes.

    Times are Unix seconds. A task expires at created_at + ttl_ms / 1000. Expired tasks are
    invisible to every method except delete_expired.
    """

    async def create_task(self, record: TaskRecord) -> None:
        """Commit before returning. Raises if the id exists."""
        ...

    async def get_task(self, task_id: str, principal: str) -> TaskRecord | None:
        """None for an unknown task and for another principal's task alike."""
        ...

    async def claim_task(
        self, task_id: str, owner: str, lease_seconds: float, *,
        graph_versions: Mapping[str, str] | None = None,
    ) -> TaskRecord | None:
        """Take the lease on a `working` task whose lease is free or expired.

        The recorded graph version must match the registration before the lease is taken.
        `owner` is unique for each claim, so a live lease can never be claimed again.
        """
        ...

    async def renew_lease(self, task_id: str, owner: str, lease_seconds: float) -> bool:
        """False if the task is no longer `working` or `owner` no longer holds a live lease."""
        ...

    async def pause_task(self, task_id: str, owner: str, requests: Mapping[str, JSON]) -> bool:
        """working -> input_required, clear old answers, release the lease.

        Returns False, changing nothing, unless `owner` holds a live lease. Raises ValueError
        if `requests` is empty or any key was already used by this task.
        """
        ...

    async def add_answers(
        self, task_id: str, principal: str, answers: Mapping[str, JSON]
    ) -> TaskRecord | None:
        """Save answers for outstanding keys, and ignore all other keys. The first answer wins.

        When nothing is outstanding, input_required -> working. Returns the current record,
        or None as get_task does.
        """
        ...

    async def finish_task(
        self,
        task_id: str,
        owner: str,
        *,
        result: JSON | None = None,
        error: JSON | None = None,
        message: str | None = None,
    ) -> bool:
        """working -> completed (with `result`) or failed (with `error`): pass exactly one.

        Returns False, changing nothing, unless `owner` holds a live lease.
        """
        ...

    async def cancel_task(self, task_id: str, principal: str) -> TaskRecord | None:
        """Make a non-terminal task `cancelled` and release its lease. Terminal tasks don't change.

        Returns the current record, or None as get_task does.
        """
        ...

    async def claimable_tasks(
        self, limit: int = 100, *, graph_versions: Mapping[str, str] | None = None
    ) -> list[str]:
        """Ids of `working` tasks with a matching registration and a free or expired lease, oldest first."""
        ...

    async def delete_expired(self) -> list[str]:
        """Delete expired tasks and expired consume_once tokens. Returns the deleted task ids.

        A task with a live lease is kept until that lease ends.
        """
        ...

    async def consume_once(self, token_id: str, expires_at: float) -> bool:
        """True only for the first caller. Keep the token until `expires_at`."""
        ...

    async def is_consumed(self, token_id: str) -> bool:
        """Whether consume_once succeeded for this token, and the token has not expired. Read-only.

        Use this only to choose an error. Only consume_once decides who may proceed.
        """
        ...


# --- Files (the storage is implemented by storage.py; the flow by files.py) ---


@dataclass(frozen=True, slots=True)
class StoredFile:
    size: int
    sha256: str  # base64url without padding, as in the protocol's `digest.value`


class FileStorage(Protocol):
    """Immutable blobs. Keys are server-generated and URL-safe."""

    async def upload_target(
        self, key: str, *, size: int, mime_type: str, expires_at: float
    ) -> JSON:
        """The url, method, headers and credentials of an `uploads` entry (no fileId).

        The target must accept one write of exactly `size` bytes, and never an overwrite.
        """
        ...

    async def download_url(self, key: str, *, name: str, mime_type: str, expires_at: float) -> str: ...

    async def put(self, key: str, data: bytes) -> StoredFile:
        """Raises FileExistsError if the key exists."""
        ...

    async def stat(self, key: str) -> StoredFile | None:
        """None until the complete file is stored."""
        ...

    async def read(self, key: str) -> bytes: ...

    async def delete(self, key: str) -> None:
        """Does nothing if the key doesn't exist."""
        ...

    async def delete_older_than(self, cutoff: float) -> int:
        """Delete files stored before `cutoff` (Unix seconds), and abandoned partial uploads.

        Returns the number of complete files deleted.
        """
        ...
