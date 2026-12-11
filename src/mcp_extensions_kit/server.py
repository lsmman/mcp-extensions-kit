"""One MCP server with Skills, Tasks, Elicitation and File Uploads.

`ExtensionServer` wires the other modules to the SDK's low-level `Server`. Design notes that are not
obvious from the code:

* Errors. Everything raised by the kit's own code (state checks, capability checks, `-32602`) reaches
  the client as it is. Everything raised by an AUTHOR'S handler is hidden: the handler's exception,
  including an `MCPError`, becomes one fixed `isError` result. The two are told apart by where they
  are raised: the kit raises only outside the handler call, or through control-flow exceptions that
  `ask()` and `once()` raise inside it. The one exception is `FileInputError`, whose message is
  written for the client, and which a handler may raise.
* Control flow. `ask()` pauses a tool by raising `_Pause`, `once()` rejects a replay by raising
  `_OnceRejected`. Both derive from BaseException so that an author's `except Exception` cannot
  swallow them. A handler that swallows them anyway changes nothing: the server remembers the pause
  or the rejection in the run object and acts on it after the handler returns or raises.
* A first call that never asks has no state, so `once()` does nothing there and cannot stop a second,
  new call. Asking before the side effect is what makes a tool safe to repeat.
"""

from __future__ import annotations

import contextlib
import copy
import inspect
import json
import logging
import os
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anyio
import mcp_types as types
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import StateGraph
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.lowlevel import Server
from mcp.server.request_state import authenticated_principal
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.shared.inbound import decode_header_value
from mcp.shared.tool_name_validation import TOOL_NAME_REGEX
from mcp_types.jsonrpc import HEADER_MISMATCH, INVALID_REQUEST, METHOD_NOT_FOUND
from mcp_types.version import is_version_at_least
from pydantic import AnyHttpUrl, AnyUrl, HttpUrl, StrictStr, model_validator
from pydantic_core import MultiHostUrl, Url
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012
from starlette.applications import Starlette
from starlette.types import ASGIApp, Receive, Scope, Send

from .contracts import (
    CLIENT_CAPABILITIES,
    FILES,
    INTERNAL_ERROR,
    JSON,
    PROTOCOL_VERSION,
    SKILLS,
    TASKS,
    Binding,
    CallInfo,
    Completed,
    ElicitAnswer,
    FileStorage,
    NeedsInput,
    canonical_json,
    check_call_tool_result,
    digest,
    graph_version_error,
    invalid_params,
    missing_capability,
    text_result,
)
from .elicitation import FormRequest, UrlRequest, parse_answer, require_modes
from .files import FileInputError, FileManager, FileSpec, OutputFile, ReceivedFile
from .graph import GraphRunner, _check_graph_version
from .skills import SkillCatalog
from .state import InvalidState, StateCodec
from .storage import LocalFileStorage
from .store import SQLiteStore, prepare_owner_only_file
from .tasks import TaskManager

logger = logging.getLogger(__name__)

ANONYMOUS = "anonymous"

# Limits and lifetimes. Tests change the cleanup interval.
_FLOW_TTL = 60 * 60  # an elicitation flow or an inline graph run: fixed when it starts
_TOKEN_GRACE = 5 * 60  # a consume token outlives every state of its flow by this much
_MAX_ROUNDS = 10  # questions in one flow
_MAX_KEY = 128
_MAX_FILE_ARGS = 8
_FILE_RETENTION = 3 * 60 * 60  # longer than every upload state (2 h) and download URL (1 h)
_INLINE_RUN_TTL = _FLOW_TTL
_CLEANUP_INTERVAL = 10 * 60
_CLOSE_TIMEOUT = 10.0
_MAX_LOCATION = 120
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")

ASK_PURPOSE = "server:ask"
GRAPH_PURPOSE = "server:graph"
_INLINE_PREFIX = "inline:"

_INVALID_STATE = "Invalid or expired requestState."
_GENERIC = "The tool failed. It might have done part of its work."
_SCHEMA_2020_12 = "https://json-schema.org/draft/2020-12/schema"


# --- Public types -----------------------------------------------------------------------------------


@dataclass
class ToolOutput:
    """What a tool returns. `structured` may be any JSON value (2026-07-28), but never NaN or tuples."""

    text: str
    structured: Any = None
    files: list[OutputFile] = field(default_factory=list)
    is_error: bool = False


class _Pause(BaseException):
    """Raised by `ask()`. BaseException, so `except Exception` in a tool cannot swallow it."""


class _OnceRejected(BaseException):
    """Raised by `once()` when the flow was already used."""


@dataclass
class _Run:
    """The state of one run of a handler. It outlives the handler only as a closed object."""

    kind: str  # "plain" | "file"
    flow_id: str | None = None
    exp: float = 0.0
    answers: dict[str, JSON] = field(default_factory=dict)
    seen: dict[str, str] = field(default_factory=dict)
    pause: tuple[str, JSON, str] | None = None
    once_done: bool = False
    once_failed: bool = False
    ended: bool = False


class ToolCall:
    """The first argument of a tool function."""

    def __init__(
        self, info: CallInfo, files: dict[str, ReceivedFile], run: _Run, once: Callable[[], Awaitable[bool]]
    ) -> None:
        self.info = info
        self.arguments: JSON = info.arguments
        self.files = files
        self._run = run
        self._consume = once

    def ask(self, key: str, request: FormRequest | UrlRequest) -> ElicitAnswer:
        """The stored answer for `key`, or pause the tool and ask the user (the tool then runs again).

        Not available in a file tool (one registered with `files=`): it raises RuntimeError there.
        """
        run = self._run
        if run.ended:
            raise RuntimeError("ask() was called after the tool run ended")
        if run.kind != "plain":
            raise RuntimeError("ask() cannot be used in a file tool")
        if run.once_done:
            raise RuntimeError("ask() cannot be used after once()")
        if not isinstance(key, str) or not 1 <= len(key) <= _MAX_KEY:
            raise ValueError("a question key must be a non-empty string of limited length")
        if not isinstance(request, FormRequest | UrlRequest):
            raise TypeError("ask() needs a FormRequest or a UrlRequest")
        wire = request.to_wire()
        wire_digest = digest(wire)
        if run.seen.get(key, wire_digest) != wire_digest:
            raise RuntimeError("one question key was used for two different requests")
        if run.pause is not None:
            raise _Pause  # one question per round, whatever the tool did meanwhile
        run.seen[key] = wire_digest
        stored = run.answers.get(key)
        if stored is not None and stored["digest"] == wire_digest:
            answer = stored["answer"]
            return ElicitAnswer(answer["action"], answer.get("content"))
        run.pause = (key, wire, wire_digest)
        raise _Pause

    async def once(self) -> None:
        """Make the flow usable once. Call it after the last ask() and just before the side effect.

        Not available in a file tool (one registered with `files=`): it raises RuntimeError there.
        """
        run = self._run
        if run.ended:
            raise RuntimeError("once() was called after the tool run ended")
        if run.kind != "plain":
            raise RuntimeError("once() cannot be used in a file tool")
        if run.pause is not None:
            raise RuntimeError("once() cannot be used after a question was asked")
        if run.once_done:
            return
        if run.flow_id is not None and not await self._consume():
            run.once_failed = True
            raise _OnceRejected
        run.once_done = True


# --- Validation helpers ----------------------------------------------------------------------------


def _json_safe(value: Any) -> Any:
    """A deep copy made of plain JSON types. Raises for NaN, tuples, non-string keys and the like."""
    copied = json.loads(json.dumps(value, allow_nan=False))
    if copied != value:
        raise ValueError("not JSON-safe")
    return copied


def _collect_refs(schema: Any) -> list[str]:
    """Every `$ref` and `$dynamicRef`. Raises ValueError for anything but a local `#...` reference.

    This looks at every key of the schema, also inside `properties`, `enum` and `default`, so it is
    conservative: a property that is literally named "$ref" is rejected.
    """
    refs: list[str] = []
    stack = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("$ref", "$dynamicRef"):
                    if not isinstance(value, str) or not value.startswith("#"):
                        raise ValueError("only local '#...' references are allowed in a schema")
                    refs.append(value)
                elif key == "$id":
                    raise ValueError("$id is not allowed in a tool schema")
                elif key == "$schema" and value != _SCHEMA_2020_12:
                    raise ValueError("a tool schema must be JSON Schema 2020-12")
                else:
                    stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
    return refs


def _compile_schema(schema: Any) -> tuple[JSON, Draft202012Validator]:
    """Validate a tool input schema, deep-copy it and compile its validator. Nothing is fetched."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError('input_schema must be a JSON object with "type": "object"')
    try:
        schema = _json_safe(schema)
    except (ValueError, TypeError, RecursionError):
        raise ValueError("input_schema must be plain JSON") from None
    refs = _collect_refs(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise ValueError("input_schema is not a valid JSON Schema 2020-12") from None
    if refs:
        # Resolves against the schema itself only: this registry has no way to retrieve anything.
        resolver = Registry().with_resource("urn:kit:root", Resource.from_contents(schema, DRAFT202012))
        resolver = resolver.resolver(base_uri="urn:kit:root")
        for ref in refs:
            try:
                resolver.lookup(ref)
            except Exception:
                raise ValueError("input_schema has a reference that does not resolve") from None
    return schema, Draft202012Validator(schema, registry=Registry())


def _location(error: Any) -> str:
    """Where an argument is wrong, without any client-supplied text.

    A path segment is shown only if the schema itself names it (a declared property) or it is an
    array index. Anything else, such as a key of a free-form map, becomes "*".
    """
    declared = {
        part
        for before, part in zip(
            error.absolute_schema_path, list(error.absolute_schema_path)[1:], strict=False
        )
        if before == "properties" and isinstance(part, str)
    }
    parts = [str(p) if isinstance(p, int) or p in declared else "*" for p in error.absolute_path]
    return ("/" + "/".join(parts))[:_MAX_LOCATION]


def _validate_arguments(validator: Draft202012Validator, arguments: JSON) -> str | None:
    errors = sorted(
        validator.iter_errors(arguments),
        key=lambda e: (len(e.absolute_path), list(map(str, e.absolute_path))),
    )
    if not errors:
        return None
    return f"Invalid arguments at {_location(errors[0])}."


def _annotations(value: Any, default: types.ToolAnnotations | None) -> types.ToolAnnotations | None:
    if value is None:
        return default
    try:
        if isinstance(value, types.ToolAnnotations):
            return value
        return types.ToolAnnotations.model_validate(value)
    except Exception:
        raise ValueError("annotations are not valid ToolAnnotations") from None


def _parse_public_url(value: Any) -> tuple[str, str, str]:
    """(scheme, host without port, netloc) of the public URL. Raises ValueError for anything unsafe."""
    if not isinstance(value, str) or not value.isascii() or not value.isprintable() or " " in value:
        raise ValueError("public_url must be printable ASCII")
    parts = urlsplit(value)
    host = parts.hostname
    if parts.scheme not in ("http", "https") or not host or "@" in parts.netloc:
        raise ValueError("public_url must be an absolute http(s) URL without user information")
    parts.port  # noqa: B018 - raises ValueError for an invalid port
    if parts.scheme == "http" and host not in _LOCAL_HOSTS:
        raise ValueError("public_url may use http only for localhost")
    return parts.scheme, host, parts.netloc


def _is_size_error(exc: ValueError) -> bool:
    """StateCodec.seal's own message for a token that is too long (it has no separate type)."""
    return str(exc) == "state is too large"


def _modern(version: str) -> bool:
    return is_version_at_least(version, PROTOCOL_VERSION)


def _has_cancel(exc: BaseException) -> bool:
    if isinstance(exc, anyio.get_cancelled_exc_class()):
        return True
    return isinstance(exc, BaseExceptionGroup) and any(_has_cancel(e) for e in exc.exceptions)


def _control_only(exc: BaseException) -> bool:
    if isinstance(exc, _Pause | _OnceRejected):
        return True
    return isinstance(exc, BaseExceptionGroup) and all(_control_only(e) for e in exc.exceptions)


_ISSUER_TYPES = (str, AnyUrl, AnyHttpUrl, HttpUrl, Url, MultiHostUrl)


def _valid_id_text(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        str.encode(value, "utf-8")
    except UnicodeEncodeError:
        return False
    return True


# --- Registered tools ---------------------------------------------------------------------------------


@dataclass
class _Tool:
    name: str
    kind: str  # "plain" | "file" | "graph"
    description: str
    schema: JSON
    validator: Draft202012Validator
    annotations: types.ToolAnnotations | None
    handler: Callable[[ToolCall], Awaitable[Any]] | None = None
    files: dict[str, FileSpec] = field(default_factory=dict)
    builder: StateGraph | None = None
    to_input: Callable[[JSON], Any] = dict
    to_result: Callable[[Any], JSON] | None = None
    task: bool = False
    graph_version: str | None = None


@asynccontextmanager
async def _open_checkpointer(path: Path):
    """LangGraph's SQLite saver as a private (0600) file. Its close is shielded from cancellation."""
    prepare_owner_only_file(path)
    cm = AsyncSqliteSaver.from_conn_string(str(path))
    saver = await cm.__aenter__()
    try:
        await saver.setup()
        for suffix in ("-wal", "-shm"):  # created with the mode of the main file; make it certain
            with contextlib.suppress(FileNotFoundError):
                os.chmod(str(path) + suffix, 0o600)
        yield saver
    finally:
        with anyio.move_on_after(_CLOSE_TIMEOUT, shield=True):
            await cm.__aexit__(None, None, None)


class _DisconnectMiddleware:
    """Cancels a `/mcp` request when the client hangs up before the response was sent.

    The SDK in JSON mode does not watch the connection, so without this a hung-up inline graph call
    or tool would run to the end.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") != "/mcp":
            await self.app(scope, receive, send)
            return
        body_done = anyio.Event()
        responded = False

        async def wrapped_receive():
            message = await receive()
            if message["type"] == "http.request" and not message.get("more_body", False):
                body_done.set()
            return message

        async def wrapped_send(message):
            nonlocal responded
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                responded = True
            await send(message)

        async with anyio.create_task_group() as group:

            async def watch() -> None:
                await body_done.wait()
                while (await receive())["type"] != "http.disconnect":
                    pass
                if not responded:
                    group.cancel_scope.cancel()

            group.start_soon(watch)
            await self.app(scope, wrapped_receive, wrapped_send)
            group.cancel_scope.cancel()


class _StrictParams(types.RequestParams):
    """Params that reject unknown keys. (`extra="forbid"` warns on models that carry `_meta`.)"""

    @model_validator(mode="before")
    @classmethod
    def _no_unknown_keys(cls, data: Any) -> Any:
        known = {field.alias or name for name, field in cls.model_fields.items()}
        if not isinstance(data, dict) or set(data) - known:
            raise ValueError("unknown or malformed params")
        return data


class _TaskParams(_StrictParams):
    task_id: StrictStr


class _TaskUpdateParams(_TaskParams):
    input_responses: dict[str, Any]


class _SkillsListParams(_StrictParams):
    cursor: StrictStr | None = None


class _SkillsGetParams(_StrictParams):
    uri: StrictStr


# --- The server ------------------------------------------------------------------------------------------


class ExtensionServer:
    """Create an MCP extension server with a required non-empty `name`.

    Pass `keys` as a non-empty sequence of distinct 32-byte keys for sealing and
    opening state. The first key seals new state. Pass `data_dir` for the SQLite
    databases and default file storage, and `public_url` for the client-facing
    base URL used to build file links. Use HTTPS except on loopback hosts.

    Raises `ValueError` for an invalid name, keys, or URL, `TypeError` if
    `version` is not a string or `instructions` is neither None nor a string,
    and `OSError` if the data directory cannot be created or configured.
    """

    def __init__(
        self,
        name: str,
        *,
        keys: Sequence[bytes],
        data_dir: str | Path,
        public_url: str,
        skills_dir: str | Path | None = None,
        version: str = "0.1.0",
        instructions: str | None = None,
        storage: FileStorage | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(name, str) or not name:
            raise ValueError("name must be a non-empty string")
        if not isinstance(version, str):
            raise TypeError("version must be a string")
        if instructions is not None and not isinstance(instructions, str):
            raise TypeError("instructions must be None or a string")
        self._public_scheme, self._public_host, self._public_netloc = _parse_public_url(public_url)
        self._name, self._version, self._instructions, self._clock = name, version, instructions, clock
        self._codec = StateCodec(keys, clock=clock)
        self._data_dir = Path(data_dir).absolute()
        self._data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self._data_dir, 0o700)
        # Nothing is opened here: SQLiteStore connects on first use, the checkpointer in the lifespan.
        self._store = SQLiteStore(self._data_dir / "tasks.db", clock=clock)
        self._storage: FileStorage = (
            storage if storage is not None else LocalFileStorage(
                self._data_dir / "files", public_url=public_url, codec=self._codec, clock=clock
            )
        )
        self._files = FileManager(self._codec, self._store, self._storage, clock=clock)
        self._catalog = SkillCatalog.from_directory(skills_dir) if skills_dir is not None else None
        self._tools: dict[str, _Tool] = {}
        self._built = False
        self._lifespan_used = False
        self._auth_on = False
        self._identity_warned = False
        self._runners: dict[str, GraphRunner] = {}
        self._tasks: TaskManager | None = None

    # --- registration -----------------------------------------------------------------------------

    def _check_new(self, name: str) -> None:
        if self._built:
            raise RuntimeError("tools cannot be registered after asgi_app() was called")
        if not isinstance(name, str) or not TOOL_NAME_REGEX.fullmatch(name):
            raise ValueError("a tool name must be 1-128 characters of A-Z a-z 0-9 _ - .")
        if name in self._tools:
            raise ValueError("a tool with this name already exists")

    @staticmethod
    def _check_description(description: Any) -> None:
        if description is not None and not isinstance(description, str):
            raise TypeError("description must be None or a string")

    def tool(
        self,
        name: str,
        *,
        description: str,
        input_schema: JSON,
        files: Mapping[str, FileSpec] | None = None,
        annotations: Any = None,
    ):
        """Register an async function `f(call: ToolCall) -> ToolOutput | str`.

        With `files=`, this is a file tool: its handler cannot use `call.ask()` or `call.once()`.
        Registration still succeeds, but each such call raises RuntimeError and the client
        gets only the generic tool error.

        Raises `RuntimeError` after app creation, `TypeError` for a description
        that is neither None nor a string or a handler that is not async, and `ValueError`
        for an invalid or duplicate name, schema, files, or annotations.
        """
        self._check_new(name)
        self._check_description(description)
        schema = copy.deepcopy(input_schema) if isinstance(input_schema, dict) else input_schema
        specs: dict[str, FileSpec] = {}
        default = None
        if files:
            if len(files) > _MAX_FILE_ARGS:
                raise ValueError(f"at most {_MAX_FILE_ARGS} file arguments are allowed")
            if not isinstance(schema, dict) or schema.get("type") != "object":
                raise ValueError('input_schema must be a JSON object with "type": "object"')
            if any(k in schema for k in ("allOf", "anyOf", "oneOf", "x-mcp-file")):
                raise ValueError(
                    "a file tool's schema cannot have allOf, anyOf, oneOf or x-mcp-file at the root"
                )
            properties = schema.get("properties", {})
            if not isinstance(properties, dict):
                raise ValueError("properties must be an object")
            for arg, spec in files.items():
                if not isinstance(arg, str) or not arg or not isinstance(spec, FileSpec):
                    raise ValueError("files must map argument names to FileSpec objects")
                if arg in properties:
                    raise ValueError("a file argument has the same name as a property")
                properties[arg] = spec.input_schema()
                specs[arg] = spec
            schema["properties"] = properties
            default = types.ToolAnnotations(read_only_hint=False, destructive_hint=True)
        compiled, validator = _compile_schema(schema)
        notes = _annotations(annotations, default)

        def decorator(fn: Callable[[ToolCall], Awaitable[Any]]):
            if not inspect.iscoroutinefunction(fn):
                raise TypeError("a tool handler must be an async function")
            self._check_new(name)
            self._tools[name] = _Tool(
                name,
                "file" if specs else "plain",
                description,
                compiled,
                validator,
                notes,
                handler=fn,
                files=specs,
            )
            return fn

        return decorator

    def graph_tool(
        self,
        name: str,
        builder: StateGraph,
        *,
        description: str,
        input_schema: JSON,
        to_input: Callable[[JSON], Any] = dict,
        to_result: Callable[[Any], JSON] | None = None,
        task: bool = True,
        graph_version: str | None = None,
        annotations: Any = None,
    ) -> None:
        """Register a LangGraph builder as a tool before calling `asgi_app()`.

        `to_input` converts a copy of the tool arguments to the graph input.
        `to_result` converts the final graph output to a complete MCP tool
        result dict with a `content` list. The default returns the output as JSON
        text and structured content. Supply `to_result` if the output does not
        serialize to a JSON object. With `task=True`, clients that
        declare Tasks get a Task. Other calls run inline. A node can run again
        from its start when the graph resumes after an interruption.

        Raises `RuntimeError` after app creation, `TypeError` for a non-boolean
        `task`, a builder that is not a `StateGraph`, a description that is not
        a string, a `to_input` that is not callable, or a `to_result` that is
        neither None nor callable, and `ValueError` for an invalid or duplicate
        name, invalid registration options, or a graph that fails to compile.
        """
        self._check_new(name)
        _check_graph_version(graph_version)
        if not isinstance(task, bool):
            raise TypeError("task must be a bool")
        if not isinstance(builder, StateGraph):
            raise TypeError("builder must be a langgraph StateGraph")
        self._check_description(description)
        if not callable(to_input):
            raise TypeError("to_input must be callable")
        if to_result is not None and not callable(to_result):
            raise TypeError("to_result must be None or callable")
        compiled, validator = _compile_schema(input_schema)
        try:
            builder.compile()  # the real checkpointer is added when the app starts
        except Exception:
            raise ValueError("the graph does not compile") from None
        self._tools[name] = _Tool(
            name, "graph", description, compiled, validator, _annotations(annotations, None),
            builder=builder, to_input=to_input, to_result=to_result, task=task, graph_version=graph_version,
        )  # fmt: skip

    # --- the app ---------------------------------------------------------------------------------------

    def asgi_app(
        self,
        *,
        auth: AuthSettings | None = None,
        token_verifier: TokenVerifier | None = None,
        host: str = "127.0.0.1",
        transport_security: TransportSecuritySettings | None = None,
    ) -> Starlette:
        """Build the Starlette app once per server, after registering tools.

        Supply `auth` and `token_verifier` together if either `host` or the host
        in `public_url` is outside loopback (`127.0.0.1`, `localhost`, or `::1`).
        Authentication is optional when both hosts are on loopback.

        Raises `ValueError` for missing or incomplete authentication settings
        or disabled DNS rebinding protection. Raises `RuntimeError` if the
        server has already been built.
        """
        if (auth is None) != (token_verifier is None):
            raise ValueError("auth and token_verifier must be given together")
        authenticated = auth is not None
        if not authenticated:
            # Anonymous means anyone who can reach the port is the same user.
            if host not in _LOCAL_HOSTS:
                raise ValueError("without auth the server can only listen on 127.0.0.1, localhost or ::1")
            if self._public_host not in _LOCAL_HOSTS:
                raise ValueError("a public_url that is not local needs auth: a proxy would expose the server")
        if transport_security is not None and not transport_security.enable_dns_rebinding_protection:
            raise ValueError("DNS rebinding protection cannot be turned off")
        if self._built:
            raise RuntimeError("asgi_app() can be called only once")
        self._built = True
        self._auth_on = authenticated

        security = self._security(transport_security)
        server = self._lowlevel()
        routes = getattr(self._storage, "routes", None)
        app = server.streamable_http_app(
            json_response=True,
            stateless_http=True,
            transport_security=security,
            host=host,
            auth=auth,
            token_verifier=token_verifier,
            custom_starlette_routes=list(routes()) if callable(routes) else None,
        )
        inner = app.router.lifespan_context

        @asynccontextmanager
        async def lifespan(starlette_app):
            async with self._lifespan(starlette_app, inner):
                yield

        app.router.lifespan_context = lifespan
        app.add_middleware(_DisconnectMiddleware)
        return app

    def _security(self, given: TransportSecuritySettings | None) -> TransportSecuritySettings:
        hosts = [self._public_netloc]
        origins = [f"{self._public_scheme}://{self._public_netloc}"]
        if given is None and self._public_host in _LOCAL_HOSTS:
            hosts += ["127.0.0.1:*", "localhost:*", "[::1]:*"]
            origins += ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
        base = given or TransportSecuritySettings()
        copied = base.model_copy(deep=True)  # the caller's object is not changed
        copied.enable_dns_rebinding_protection = True
        for item in hosts:
            if item not in copied.allowed_hosts:
                copied.allowed_hosts.append(item)
        for item in origins:
            if item not in copied.allowed_origins:
                copied.allowed_origins.append(item)
        return copied

    def _lowlevel(self) -> Server:
        kwargs: dict[str, Any] = {}
        if self._catalog is not None:
            kwargs.update(
                on_list_resources=self._guard(lambda ctx, p: self._catalog.list_resources(p.cursor)),
                on_read_resource=self._guard(lambda ctx, p: self._catalog.read(p.uri)),
                on_list_resource_templates=self._guard(
                    lambda ctx, p: {
                        "resultType": "complete",
                        "resourceTemplates": [],
                        "ttlMs": 0,
                        "cacheScope": "private",
                    }
                ),
            )
        server = Server(
            self._name,
            version=self._version,
            instructions=self._instructions,
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
            **kwargs,
        )
        tools = list(self._tools.values())
        extensions: dict[str, JSON] = {}
        task_tools = any(t.kind == "graph" and t.task for t in tools)
        if task_tools:
            extensions[TASKS] = {}
        if self._catalog is not None:
            extensions[SKILLS] = {}
        if any(t.kind == "file" for t in tools):
            extensions[FILES] = {"upload": {}}
        elif any(t.kind in ("plain", "file") for t in tools):
            # Every plain tool may return files, so the extension is advertised for returning only.
            extensions[FILES] = {}
        server.extensions.update(extensions)
        if task_tools:
            for method, model in (
                ("tasks/get", _TaskParams),
                ("tasks/update", _TaskUpdateParams),
                ("tasks/cancel", _TaskParams),
            ):
                server.add_request_handler(method, model, self._task_method(method))
        if self._catalog is not None:
            server.add_request_handler(
                "skills/list",
                _SkillsListParams,
                self._modern_only("skills/list", lambda ctx, p: self._catalog.list(p.cursor)),
            )
            server.add_request_handler(
                "skills/get",
                _SkillsGetParams,
                self._modern_only("skills/get", lambda ctx, p: self._catalog.get(p.uri)),
            )
        return server

    def _guard(self, fn: Callable[[Any, Any], JSON]):
        """A synchronous catalog call: kit errors pass, any other exception becomes -32603."""

        async def handler(ctx, params):
            try:
                return fn(ctx, params)
            except MCPError:
                raise
            except Exception as exc:
                logger.error("a skills request failed (%s)", type(exc).__name__)
                raise MCPError(INTERNAL_ERROR, "Internal error") from None

        return handler

    def _modern_only(self, method: str, fn: Callable[[Any, Any], JSON]):
        guarded = self._guard(fn)

        async def handler(ctx, params):
            if not _modern(ctx.protocol_version):
                raise MCPError(METHOD_NOT_FOUND, "Method not found", data=method)
            return await guarded(ctx, params)

        return handler

    # --- lifespan -----------------------------------------------------------------------------------------

    @asynccontextmanager
    async def _lifespan(self, app: Starlette, inner: Callable[[Starlette], Any]):
        if self._lifespan_used:
            raise RuntimeError("the app's lifespan can run only once")
        self._lifespan_used = True
        graphs = [t for t in self._tools.values() if t.kind == "graph"]
        async with AsyncExitStack() as stack:
            stack.push_async_callback(self._close_store)
            if graphs:
                saver = await stack.enter_async_context(_open_checkpointer(self._data_dir / "checkpoints.db"))
                self._runners = {
                    t.name: GraphRunner(
                        t.builder, saver, name=t.name, to_input=t.to_input, to_result=t.to_result
                    )
                    for t in graphs
                }
                await self._delete_expired_task_runs()
            if any(t.task for t in graphs):
                self._tasks = TaskManager(
                    self._store,
                    dict(self._runners),
                    graph_versions={t.name: t.graph_version for t in graphs if t.graph_version is not None},
                    clock=self._clock,
                    on_expired=self._delete_run_everywhere,
                )
                await stack.enter_async_context(self._tasks.run())
            await stack.enter_async_context(self._background())
            await stack.enter_async_context(inner(app))
            yield

    async def _close_store(self) -> None:
        with anyio.move_on_after(_CLOSE_TIMEOUT, shield=True):
            await self._store.close()

    @asynccontextmanager
    async def _background(self):
        try:
            async with anyio.create_task_group() as group:
                await group.start(self._cleanup_loop)
                try:
                    yield
                finally:
                    group.cancel_scope.cancel()
        except BaseExceptionGroup as errors:
            if len(errors.exceptions) == 1:
                raise errors.exceptions[0] from None
            raise

    async def _cleanup_loop(self, *, task_status: anyio.abc.TaskStatus = anyio.TASK_STATUS_IGNORED) -> None:
        await self._cleanup_pass()  # at startup, before the first request
        task_status.started()
        while True:
            await anyio.sleep(_CLEANUP_INTERVAL)
            await self._cleanup_pass()

    async def _cleanup_pass(self) -> None:
        # Expired single-use tokens exist without any task graph, so this always runs. A task manager
        # does the same; deleting twice is harmless.
        await self._delete_expired_task_runs()
        try:
            await self._storage.delete_older_than(self._clock() - _FILE_RETENTION)
        except Exception as exc:
            logger.warning("file cleanup failed (%s)", type(exc).__name__)
        try:
            await self._delete_abandoned_inline_runs()
        except Exception as exc:
            logger.warning("inline run cleanup failed (%s)", type(exc).__name__)

    async def _delete_run_everywhere(self, run_id: str) -> None:
        """The expiry callback gets only an id, so the run is deleted through every runner."""
        for runner in self._runners.values():
            try:
                await runner.delete(run_id)
            except Exception as exc:
                logger.warning("could not delete a run (%s)", type(exc).__name__)

    async def _delete_expired_task_runs(self) -> None:
        try:
            for task_id in await self._store.delete_expired():
                await self._delete_run_everywhere(task_id)
        except Exception as exc:
            logger.warning("task cleanup failed (%s)", type(exc).__name__)

    async def _delete_abandoned_inline_runs(self) -> None:
        """Delete checkpoints of inline runs that nobody can continue any more.

        A run that is older than its flow lifetime plus the consume grace has no usable state left.
        This reads the saver's public listing; a thread id is `[graph name, run id]` in JSON (see
        GraphRunner._thread_id), and anything else is left alone.
        """
        if not self._runners:
            return
        saver = next(iter(self._runners.values()))._checkpointer
        newest: dict[str, float] = {}
        async for item in saver.alist(None):
            thread = item.config["configurable"]["thread_id"]
            moment = datetime.fromisoformat(item.checkpoint["ts"]).timestamp()
            newest[thread] = max(newest.get(thread, 0.0), moment)
        cutoff = self._clock() - _INLINE_RUN_TTL - _TOKEN_GRACE
        for thread, moment in newest.items():
            try:
                graph, run_id = json.loads(thread)
            except (ValueError, TypeError):
                continue
            if not (
                isinstance(graph, str)
                and isinstance(run_id, str)
                and run_id.startswith(_INLINE_PREFIX)
                and moment < cutoff
            ):
                continue
            runner = self._runners.get(graph)
            # Each run is deleted on its own, as _delete_run_everywhere does: one thread that keeps
            # failing must not keep every other abandoned run in the list.
            try:
                if runner is not None:
                    await runner.delete(run_id)
                else:
                    # The tool was renamed or removed, so no runner uses this thread any more.
                    await saver.adelete_thread(thread)
            except Exception as exc:
                logger.warning("could not delete an abandoned inline run (%s)", type(exc).__name__)

    # ---

    def _identity_error(self, error_type: str | None = None) -> MCPError:
        if not self._identity_warned:
            self._identity_warned = True
            message = (
                "check token_verifier: provide valid client_id and issuer text, and set subject "
                "to a non-blank stable user or service ID"
            )
            logger.error(f"{message} ({error_type})" if error_type else message)
        return MCPError(INVALID_REQUEST, "Request not permitted")

    def _principal(self, ctx: Any) -> str:
        if self._auth_on:
            # The SDK serializes the subject and falls back to the client identity when it is missing.
            token = get_access_token()
            if token is None:
                raise self._identity_error()
            claims = token.claims if token.claims is not None else {}
            if type(claims) is not dict:
                raise self._identity_error()
            issuer = claims.get("iss")
            issuer_text = str(issuer) if type(issuer) in _ISSUER_TYPES else None
            subject = token.subject
            if (
                type(subject) is not str
                or not _valid_id_text(subject)
                or not subject.strip()
                or not _valid_id_text(token.client_id)
                or (issuer is not None and not _valid_id_text(issuer_text))
            ):
                raise self._identity_error()
        try:
            principal = authenticated_principal(ctx)
        except Exception as exc:
            raise self._identity_error(type(exc).__name__) from None
        if principal is None:
            if self._auth_on:
                raise self._identity_error()
            return ANONYMOUS
        if not self._auth_on or not isinstance(principal, str) or not principal or principal == ANONYMOUS:
            raise self._identity_error()
        return principal

    @staticmethod
    def _capabilities(ctx: Any) -> JSON:
        """What the client declared on THIS request. An older connection declares nothing."""
        if not _modern(ctx.protocol_version) or not isinstance(ctx.meta, Mapping):
            return {}
        caps = ctx.meta.get(CLIENT_CAPABILITIES)
        return copy.deepcopy(dict(caps)) if isinstance(caps, Mapping) else {}

    async def _list_tools(self, ctx, params) -> types.ListToolsResult:
        if params is not None and getattr(params, "cursor", None) is not None:
            raise invalid_params("Invalid cursor")
        try:
            return types.ListToolsResult(
                tools=[
                    types.Tool(
                        name=t.name,
                        description=t.description,
                        input_schema=copy.deepcopy(t.schema),
                        annotations=t.annotations,
                    )
                    for t in self._tools.values()
                ]
            )
        except Exception as exc:
            logger.error("listing tools failed (%s)", type(exc).__name__)
            raise MCPError(INTERNAL_ERROR, "Internal error") from None

    # ---

    async def _call_tool(self, ctx, params) -> JSON:
        name = params.name if isinstance(params.name, str) else ""
        try:
            return await self._dispatch(ctx, params)
        except MCPError:
            raise  # raised by the kit's own code: the handler's errors never get here
        except Exception as exc:
            return self._failed(name, exc)

    @staticmethod
    def _failed(name: str, exc: BaseException) -> JSON:
        # The type name and the tool name only: a message or traceback can hold user data.
        logger.error("tool %s failed (%s)", name, type(exc).__name__)
        return text_result(_GENERIC, is_error=True)

    async def _dispatch(self, ctx, params) -> JSON:
        principal = self._principal(ctx)
        tool = self._tools.get(params.name)
        if tool is None:
            raise invalid_params("Unknown tool")
        arguments = params.arguments if params.arguments is not None else {}
        info = CallInfo(tool.name, copy.deepcopy(arguments), principal, self._capabilities(ctx))
        graph_state = None
        if tool.kind == "graph" and params.request_state is not None:
            try:
                payload = self._codec.open(GRAPH_PURPOSE, params.request_state, binding=info.binding)
                version = payload.pop("graph_version", None)
                graph_state = self._graph_payload(payload)
            except (InvalidState, KeyError, TypeError, ValueError, RecursionError):
                pass  # preserve the normal argument error for malformed or unbound requests
            else:
                if version != tool.graph_version:
                    if await self._store.is_consumed("graph:" + graph_state[1]):
                        raise invalid_params(_INVALID_STATE)
                    raise graph_version_error(removed=tool.graph_version is None)
        problem = _validate_arguments(tool.validator, info.arguments)
        if problem is not None:
            return text_result(problem, is_error=True)
        try:
            canonical_json(info.arguments)  # also what the argument digest of every state uses
        except (ValueError, RecursionError):
            return text_result("The arguments contain a number that JSON cannot represent.", is_error=True)
        if tool.kind == "graph":
            result = await self._call_graph(tool, info, params, graph_state)
            # Before 2026-07-28 structuredContent had to be an object, as in _output.
            if (
                not _modern(ctx.protocol_version)
                and isinstance(result, dict)
                and not isinstance(result.get("structuredContent", {}), dict)
            ):
                result = {k: v for k, v in result.items() if k != "structuredContent"}
        else:
            result = await self._call_plain_or_file(tool, info, params, ctx)
        return self._checked(tool.name, result)

    def _checked(self, name: str, result: JSON) -> JSON:
        """Every tools/call result is validated here, so the SDK never has to log a pydantic error."""
        if result.get("resultType") not in ("complete", None):
            return result  # input_required and upload_required are built by this module and files.py
        try:
            check_call_tool_result(result)
            return _json_safe(result)
        except Exception as exc:
            return self._failed(name, exc)

    # ---

    async def _call_plain_or_file(self, tool: _Tool, info: CallInfo, params, ctx) -> JSON:
        received: dict[str, ReceivedFile] = {}
        flow: _Flow | None = None
        if tool.kind == "file":
            try:
                got = await self._files.receive(info, tool.files, params.request_state)
            except FileInputError as exc:
                return text_result(str(exc), is_error=True)
            if any(not isinstance(v, ReceivedFile) for v in got.values()):
                return got  # an upload request: the tool does not run
            received = got
            run = _Run("file")
        else:
            binding = info.binding  # before the handler, which may change call.arguments in place
            flow = await self._open_flow(info, params, binding)
            if flow.missing is not None:
                return await self._question(info, flow, flow.missing, binding)
            run = _Run("plain", flow_id=flow.id if flow.opened else None, exp=flow.exp, answers=flow.answers)

        async def consume() -> bool:
            return await self._store.consume_once("ask:" + run.flow_id, run.exp + _TOKEN_GRACE)

        call = ToolCall(info, received, run, consume)
        outcome, error = await self._run_handler(tool, call, run)
        if run.once_failed:
            raise invalid_params(_INVALID_STATE)
        if run.pause is not None and flow is not None:
            return await self._question(info, flow, run.pause, binding)
        if error is not None:
            if isinstance(error, FileInputError):
                return text_result(str(error), is_error=True)
            return self._failed(tool.name, error)
        try:
            return await self._output(tool, info, outcome, ctx)
        except Exception as exc:
            return self._failed(tool.name, exc)

    async def _run_handler(self, tool: _Tool, call: ToolCall, run: _Run) -> tuple[Any, BaseException | None]:
        try:
            return await tool.handler(call), None
        except BaseException as exc:
            if _has_cancel(exc) or (not isinstance(exc, Exception) and not _control_only(exc)):
                raise
            return None, exc
        finally:
            run.ended = True

    async def _output(self, tool: _Tool, info: CallInfo, outcome: Any, ctx) -> JSON:
        if isinstance(outcome, str):
            outcome = ToolOutput(text=outcome)
        if not isinstance(outcome, ToolOutput):
            raise TypeError("a tool must return a ToolOutput or a str")
        if not isinstance(outcome.text, str) or not isinstance(outcome.is_error, bool):
            raise TypeError("ToolOutput.text must be a str and is_error a bool")
        files = list(outcome.files)
        text = outcome.text
        result: JSON = {"resultType": "complete", "isError": outcome.is_error}
        if outcome.structured is not None:
            structured = _json_safe(outcome.structured)
            # Before 2026-07-28 structuredContent had to be an object.
            if _modern(ctx.protocol_version) or isinstance(structured, dict):
                result["structuredContent"] = structured
        if files and outcome.is_error:
            text += (
                f"\n\nThe tool produced {len(files)} file(s), "
                "which are not offered because the call ended in an error."
            )
        elif files:
            downloads = await self._files.downloads(info, files)
            if downloads:
                result["_meta"] = {FILES: {"downloads": downloads}}
            else:
                text += (
                    f"\n\nThe tool produced {len(files)} file(s), "
                    "but this client cannot receive file downloads."
                )
        result["content"] = [{"type": "text", "text": text}]
        return result

    # ---

    async def _open_flow(self, info: CallInfo, params, binding: Binding) -> _Flow:
        if params.request_state is None:
            return _Flow(id=secrets.token_urlsafe(32), exp=self._clock() + _FLOW_TTL, rounds=0)
        try:
            payload = self._codec.open(ASK_PURPOSE, params.request_state, binding=binding)
            flow = _Flow.from_payload(payload)
        except (InvalidState, KeyError, TypeError, ValueError):
            raise invalid_params(_INVALID_STATE) from None
        flow.opened = True
        flow.token = params.request_state
        # Before the handler: code ahead of once() must not run again for a used flow.
        if await self._store.is_consumed("ask:" + flow.id):
            raise invalid_params(_INVALID_STATE)
        key, wire, wire_digest = flow.pending
        responses = params.input_responses or {}
        if key not in responses:
            flow.missing = flow.pending
            return flow
        answer = parse_answer(wire, responses[key])  # against the SEALED request; other keys are ignored
        flow.answers[key] = {"digest": wire_digest, "answer": answer.to_json()}
        return flow

    async def _question(
        self, info: CallInfo, flow: _Flow, pending: tuple[str, JSON, str], binding: Binding
    ) -> JSON:
        key, wire, wire_digest = pending
        if flow.missing is not None:
            rounds, state = flow.rounds, None  # the same question again, with the same state
        else:
            rounds, state = flow.rounds + 1, None
        if rounds > _MAX_ROUNDS:
            return text_result("The tool asked too many questions and was stopped.", is_error=True)
        require_modes(info.capabilities, [wire])
        if flow.missing is not None:
            state = flow.token
        else:
            payload = {
                "flow": flow.id,
                "exp": flow.exp,
                "rounds": rounds,
                "answers": {k: v for k, v in flow.answers.items() if k != key},
                "pending": {"key": key, "wire": wire, "digest": wire_digest},
            }
            try:
                state = self._codec.seal(ASK_PURPOSE, payload, binding=binding, expires_at=flow.exp)
            except ValueError as exc:
                if not _is_size_error(exc):
                    raise
                return text_result("The question state is too large to send.", is_error=True)
        return {"resultType": "input_required", "inputRequests": {key: wire}, "requestState": state}

    # ---

    async def _call_graph(self, tool: _Tool, info: CallInfo, params, graph_state) -> JSON:
        if tool.task and info.extension(TASKS) is not None:
            if params.request_state is not None:
                raise invalid_params(_INVALID_STATE)  # nothing to continue: a task is created
            assert self._tasks is not None
            return await self._tasks.create(info)
        runner = self._runners[tool.name]
        if params.request_state is None:
            run_id = _INLINE_PREFIX + secrets.token_urlsafe(32)
            exp, rounds = self._clock() + _FLOW_TTL, 0
            return await self._advance_inline(runner, info, run_id, {}, exp, rounds, first=True)
        if graph_state is None:
            raise invalid_params(_INVALID_STATE)
        run_id, nonce, pending, exp, rounds = graph_state
        if await self._store.is_consumed("graph:" + nonce):
            raise invalid_params(_INVALID_STATE)
        responses = params.input_responses or {}
        answers: dict[str, JSON] = {}
        for key, wire in pending.items():
            if key in responses:  # every answer is checked before anything is consumed
                answers[key] = parse_answer(wire, responses[key]).to_json()
        if len(answers) < len(pending):
            require_modes(info.capabilities, pending.values())
            return {
                "resultType": "input_required",
                "inputRequests": pending,
                "requestState": params.request_state,
            }
        if not await self._store.consume_once("graph:" + nonce, exp + _TOKEN_GRACE):
            raise invalid_params(_INVALID_STATE)
        return await self._advance_inline(runner, info, run_id, answers, exp, rounds, first=False)

    @staticmethod
    def _graph_payload(payload: JSON) -> tuple[str, str, dict[str, JSON], float, int]:
        if set(payload) != {"run", "nonce", "pending", "exp", "rounds"}:
            raise ValueError
        run_id, nonce, pending = payload["run"], payload["nonce"], payload["pending"]
        exp, rounds = payload["exp"], payload["rounds"]
        if not (isinstance(run_id, str) and run_id.startswith(_INLINE_PREFIX) and isinstance(nonce, str)):
            raise ValueError
        if (
            not isinstance(pending, dict)
            or not pending
            or not isinstance(exp, int | float)
            or not isinstance(rounds, int)
        ):
            raise ValueError
        return run_id, nonce, pending, float(exp), rounds

    async def _advance_inline(
        self,
        runner: GraphRunner,
        info: CallInfo,
        run_id: str,
        answers: dict[str, JSON],
        exp: float,
        rounds: int,
        *,
        first: bool,
    ) -> JSON:
        try:
            outcome = await runner.advance(run_id, copy.deepcopy(info.arguments), answers)
        except Exception as exc:
            await self._forget(runner, run_id)
            return self._failed(info.tool, exc)
        if isinstance(outcome, Completed):
            await self._forget(runner, run_id)
            return outcome.result
        assert isinstance(outcome, NeedsInput)
        try:
            if rounds + 1 > _MAX_ROUNDS:
                await self._forget(runner, run_id)
                return text_result("The graph asked too many questions and was stopped.", is_error=True)
            require_modes(info.capabilities, outcome.requests.values())
            payload = {
                "run": run_id,
                "nonce": secrets.token_urlsafe(32),
                "pending": outcome.requests,
                "exp": exp,
                "rounds": rounds + 1,
            }
            version = self._tools[info.tool].graph_version
            if version is not None:
                payload["graph_version"] = version
            state = self._codec.seal(GRAPH_PURPOSE, payload, binding=info.binding, expires_at=exp)
        except MCPError:
            await self._forget(runner, run_id)  # a question that cannot be shown can never be answered
            raise
        except ValueError as exc:
            await self._forget(runner, run_id)
            if not _is_size_error(exc):
                raise
            return text_result("The question state is too large to send.", is_error=True)
        return {"resultType": "input_required", "inputRequests": outcome.requests, "requestState": state}

    @staticmethod
    async def _forget(runner: GraphRunner, run_id: str) -> None:
        """Best-effort delete. Shielded, so a cancelled call still cleans up what it started."""
        with anyio.move_on_after(_CLOSE_TIMEOUT, shield=True):
            try:
                await runner.delete(run_id)
            except Exception as exc:
                logger.warning("could not delete a run (%s)", type(exc).__name__)

    # ---

    def _task_method(self, method: str):
        async def handler(ctx, params) -> JSON:
            if not _modern(ctx.protocol_version):
                raise MCPError(METHOD_NOT_FOUND, "Method not found", data=method)
            principal = self._principal(ctx)
            caps = self._capabilities(ctx)
            if CallInfo("", {}, principal, caps).extension(TASKS) is None:
                raise missing_capability("The Tasks extension is required", {"extensions": {TASKS: {}}})
            request = ctx.request
            if request is not None:  # over HTTP the routing header must name this task
                values = request.headers.getlist("mcp-name")
                if len(values) != 1 or decode_header_value(values[0]) != params.task_id:
                    raise MCPError(HEADER_MISMATCH, "Mcp-Name header does not match the task")
            assert self._tasks is not None
            if method == "tasks/get":
                return await self._tasks.get(params.task_id, principal, caps)
            if method == "tasks/update":
                return await self._tasks.update(params.task_id, principal, params.input_responses)
            return await self._tasks.cancel(params.task_id, principal)

        return handler


@dataclass
class _Flow:
    id: str
    exp: float
    rounds: int
    answers: dict[str, JSON] = field(default_factory=dict)
    pending: tuple[str, JSON, str] | None = None
    missing: tuple[str, JSON, str] | None = None
    opened: bool = False
    token: str | None = None

    @classmethod
    def from_payload(cls, payload: JSON) -> _Flow:
        if set(payload) != {"flow", "exp", "rounds", "answers", "pending"}:
            raise ValueError
        pending = payload["pending"]
        if not isinstance(pending, dict) or set(pending) != {"key", "wire", "digest"}:
            raise ValueError
        flow, exp, rounds, answers = payload["flow"], payload["exp"], payload["rounds"], payload["answers"]
        if (
            not isinstance(flow, str)
            or len(flow) < 20
            or isinstance(exp, bool)
            or not isinstance(exp, int | float)
        ):
            raise ValueError
        if not isinstance(rounds, int) or not isinstance(answers, dict):
            raise ValueError
        for entry in answers.values():
            if not isinstance(entry, dict) or set(entry) != {"digest", "answer"}:
                raise ValueError
        if not (
            isinstance(pending["key"], str)
            and isinstance(pending["wire"], dict)
            and isinstance(pending["digest"], str)
        ):
            raise ValueError
        return cls(
            flow,
            float(exp),
            rounds,
            copy.deepcopy(answers),
            (pending["key"], pending["wire"], pending["digest"]),
        )
