"""Two-step file uploads and out-of-band downloads (the `io.modelcontextprotocol/files` extension).

An upload takes two calls. The first returns upload targets and a sealed `requestState`. The
second, after the client has sent the bytes, checks the staged files and returns their bytes.
The tool runs only after the second call. Everything the client sends is untrusted: the sealed
state is bound to the call (principal, tool and a digest of all arguments), and the metadata is
validated again on every call.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import math
import re
import secrets
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import anyio

from .contracts import FILES, JSON, CallInfo, FileStorage, Store, invalid_params, missing_capability
from .state import InvalidState, StateCodec

STATE_PURPOSE = "files:upload"
_CONSUME_PREFIX = "files:"

MAX_UPLOAD_FILES = 8
MAX_DOWNLOAD_FILES = 10

# Lifetimes in seconds (design.md). A target must stop working before its state expires.
UPLOAD_URL_TTL = 20 * 60
UPLOAD_URL_TTL_SEVERAL = 75 * 60
STATE_TTL = 60 * 60
STATE_TTL_SEVERAL = 2 * 60 * 60
DOWNLOAD_URL_TTL = 60 * 60

_MAX_ID_LENGTH = 128
_MAX_NAME_LENGTH = 255
_KEY_BYTES = 32  # 256 bits of randomness for storage keys and nonces
_CLEANUP_TIMEOUT = 5.0

# type "/" subtype, using the characters RFC 6838 allows. No parameters, no wildcards.
_TOKEN = r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}"
_MIME_RE = re.compile(f"{_TOKEN}/{_TOKEN}", re.ASCII)
_ACCEPT_RE = re.compile(rf"{_TOKEN}/(?:{_TOKEN}|\*)", re.ASCII)

_INVALID_STATE = "Invalid or expired requestState."


class FileInputError(ValueError):
    """A problem with a file the client sent. server.py turns it into `isError: true`.

    The message names the argument and never repeats a client-supplied value.
    """


@dataclass(frozen=True, slots=True)
class FileSpec:
    accept: tuple[str, ...]
    max_size: int
    require_digest: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.accept, tuple) or not self.accept:
            raise ValueError("accept must be a non-empty tuple")
        for pattern in self.accept:
            if not isinstance(pattern, str) or not _ACCEPT_RE.fullmatch(pattern):
                raise ValueError("accept entries must be 'type/subtype' or 'type/*'")
        if not isinstance(self.max_size, int) or isinstance(self.max_size, bool) or self.max_size <= 0:
            raise ValueError("max_size must be a positive integer")
        if not isinstance(self.require_digest, bool):
            raise ValueError("require_digest must be a bool")

    def input_schema(self) -> JSON:
        """The schema of one file argument, in the shape Claude recognises. A fresh copy each time."""
        required = ["id", "mimeType", "size"]
        if self.require_digest:
            required.append("digest")
        return {
            "type": "object",
            "x-mcp-file": {"accept": list(self.accept), "maxSize": self.max_size},
            "properties": {
                "id": {"type": "string", "minLength": 1, "maxLength": _MAX_ID_LENGTH},
                "name": {"type": "string"},
                "mimeType": {"type": "string"},
                "size": {"type": "integer", "minimum": 0},
                "digest": {
                    "type": "object",
                    "properties": {"algorithm": {"const": "sha-256"}, "value": {"type": "string"}},
                    "required": ["algorithm", "value"],
                },
            },
            "required": required,
        }


@dataclass(frozen=True, slots=True)
class ReceivedFile:
    name: str | None
    mime_type: str
    data: bytes


@dataclass(frozen=True, slots=True)
class OutputFile:
    name: str
    mime_type: str
    data: bytes


@dataclass(frozen=True, slots=True)
class _Meta:
    arg: str
    file_id: str
    name: str | None
    mime_type: str
    size: int
    digest: str | None


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _sha256(data: bytes) -> str:
    return _b64url(hashlib.sha256(data).digest())


_EMPTY_DIGEST = _sha256(b"")


def _same(left: str, right: str) -> bool:
    # Encoding first: compare_digest raises on non-ASCII str, and a storage value is not ours.
    return hmac.compare_digest(left.encode(), right.encode())


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _has_control(text: str) -> bool:
    # Any "Other" category (controls, format characters such as bidi overrides, surrogates)
    # and line or paragraph separators.
    categories = {unicodedata.category(char) for char in text}
    return "Zl" in categories or "Zp" in categories or any(category[0] == "C" for category in categories)


def _is_digest_value(value: Any) -> bool:
    """Canonical unpadded base64url of 32 bytes."""
    if not isinstance(value, str) or len(value) != 43 or not value.isascii():
        return False
    try:
        raw = base64.urlsafe_b64decode(value + "=")
    except ValueError:
        return False
    return len(raw) == 32 and _b64url(raw) == value


def _reject(arg: str, reason: str) -> FileInputError:
    return FileInputError(f"File argument '{arg}': {reason}.")


def _accepted(mime_type: str, accept: Sequence[str]) -> bool:
    mime_type = mime_type.lower()
    for pattern in accept:
        pattern = pattern.lower()
        if pattern.endswith("/*"):
            if mime_type.startswith(pattern[:-1]):
                return True
        elif mime_type == pattern:
            return True
    return False


def _parse_one(arg: str, value: Any, spec: FileSpec) -> _Meta:
    if not isinstance(value, Mapping):
        raise _reject(arg, "must be an object")
    if "data" in value:
        raise _reject(arg, "inline data is not supported")
    file_id = value.get("id")
    if not isinstance(file_id, str) or not 1 <= len(file_id) <= _MAX_ID_LENGTH:
        raise _reject(arg, "invalid id")
    name = None
    if "name" in value:
        name = value["name"]
        # A name is only a label and never a path, so anything that could walk a path is refused.
        if (
            not isinstance(name, str)
            or not 1 <= len(name) <= _MAX_NAME_LENGTH
            or _has_control(name)
            or "/" in name
            or "\\" in name
            or name in (".", "..")
        ):
            raise _reject(arg, "invalid name")
    mime_type = value.get("mimeType")
    if not isinstance(mime_type, str) or not _MIME_RE.fullmatch(mime_type):
        raise _reject(arg, "invalid mimeType")
    if not _accepted(mime_type, spec.accept):
        raise _reject(arg, "this file type is not accepted")
    size = value.get("size")
    # JSON has one number type: an integral float (for example 5.0 or 5e0)
    # represents the same byte count as the integer 5. Booleans and fractions
    # are still invalid sizes.
    if isinstance(size, float) and math.isfinite(size) and size.is_integer():
        size = int(size)
    if not _is_int(size) or size < 0:
        raise _reject(arg, "invalid size")
    if size > spec.max_size:
        raise _reject(arg, "the file is too large")
    digest = None
    if "digest" in value:
        raw = value["digest"]
        if (
            not isinstance(raw, Mapping)
            or raw.get("algorithm") != "sha-256"
            or not isinstance(raw.get("algorithm"), str)
            or not _is_digest_value(raw.get("value"))
        ):
            raise _reject(arg, "invalid digest")
        digest = raw["value"]
    elif spec.require_digest:
        raise _reject(arg, "a digest is required")
    if size == 0 and digest is not None and not _same(digest, _EMPTY_DIGEST):
        raise _reject(arg, "the digest does not match an empty file")
    return _Meta(arg, file_id, name, mime_type, size, digest)


def _parse_files(arguments: Mapping[str, Any], specs: Mapping[str, FileSpec]) -> list[_Meta]:
    # A missing key means "not sent"; an explicit null is a malformed file object.
    present = [arg for arg in specs if arg in arguments]
    if len(present) > MAX_UPLOAD_FILES:
        raise FileInputError(f"At most {MAX_UPLOAD_FILES} files can be sent in one call.")
    metas: list[_Meta] = []
    seen: set[str] = set()
    for arg in present:
        meta = _parse_one(arg, arguments[arg], specs[arg])
        if meta.file_id in seen:
            raise _reject(arg, "the id is used by another file")
        seen.add(meta.file_id)
        metas.append(meta)
    return metas


def _upload_declared(call: CallInfo) -> bool:
    settings = call.extension(FILES)
    return settings is not None and isinstance(settings.get("upload"), Mapping)


def _download_declared(call: CallInfo) -> bool:
    settings = call.extension(FILES)
    return settings is not None and isinstance(settings.get("download"), Mapping)


def _check_output(item: Any) -> None:
    # Failures here are mistakes by the tool author, so they are ValueErrors, not FileInputErrors.
    if not isinstance(item, OutputFile):
        raise ValueError("downloads must be OutputFile objects")
    name = item.name
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= _MAX_NAME_LENGTH
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or _has_control(name)
    ):
        raise ValueError("an output file needs a plain name without path separators or control characters")
    if not isinstance(item.mime_type, str) or not _MIME_RE.fullmatch(item.mime_type):
        raise ValueError("an output file needs a plain type/subtype MIME type")
    if not isinstance(item.data, bytes):
        raise ValueError("output file data must be bytes")


def _parse_payload(payload: Mapping[str, Any], args: set[str]) -> tuple[dict[str, str], str, float] | None:
    keys = payload.get("keys")
    nonce = payload.get("nonce")
    expires_at = payload.get("exp")
    if not isinstance(keys, dict) or set(keys) != args:
        return None
    if not all(isinstance(key, str) and key for key in keys.values()):
        return None
    if not isinstance(nonce, str) or not nonce:
        return None
    if isinstance(expires_at, bool) or not isinstance(expires_at, int | float):
        return None
    if not math.isfinite(expires_at):
        return None
    return keys, nonce, expires_at


class FileManager:
    def __init__(
        self,
        codec: StateCodec,
        store: Store,
        storage: FileStorage,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._codec = codec
        self._store = store
        self._storage = storage
        self._clock = clock

    async def receive(
        self, call: CallInfo, specs: Mapping[str, FileSpec], request_state: str | None
    ) -> JSON | dict[str, ReceivedFile]:
        """Return an upload request (a dict with `resultType`) or the received files.

        Order: all metadata, then the upload capability, then any state or target.
        """
        metas = _parse_files(call.arguments, specs)
        pending = [meta for meta in metas if meta.size > 0]
        received = {
            meta.arg: ReceivedFile(meta.name, meta.mime_type, b"") for meta in metas if meta.size == 0
        }
        if not pending:
            # A state means an upload was issued earlier, so it cannot belong to this call.
            if request_state is not None:
                raise invalid_params(_INVALID_STATE)
            return received
        if not _upload_declared(call):
            raise missing_capability(
                "This client did not declare file uploads, so the tool did not run.",
                {"extensions": {FILES: {"upload": {}}}},
            )
        if request_state is None:
            return await self._first_call(call, pending)
        received.update(await self._second_call(call, pending, request_state))
        return {meta.arg: received[meta.arg] for meta in metas}

    async def _first_call(self, call: CallInfo, pending: list[_Meta]) -> JSON:
        now = self._clock()
        several = len(pending) > 1
        url_expires = now + (UPLOAD_URL_TTL_SEVERAL if several else UPLOAD_URL_TTL)
        state_expires = now + (STATE_TTL_SEVERAL if several else STATE_TTL)
        keys: dict[str, str] = {}
        uploads: list[JSON] = []
        for meta in pending:
            key = secrets.token_urlsafe(_KEY_BYTES)
            target = await self._storage.upload_target(
                key, size=meta.size, mime_type=meta.mime_type, expires_at=url_expires
            )
            # Last, so that the storage cannot point a target at another file.
            uploads.append({**target, "fileId": meta.file_id})
            keys[meta.arg] = key
        payload = {"keys": keys, "nonce": secrets.token_urlsafe(_KEY_BYTES), "exp": state_expires}
        state = self._codec.seal(STATE_PURPOSE, payload, binding=call.binding, expires_at=state_expires)
        return {"resultType": "upload_required", "uploads": uploads, "requestState": state}

    async def _second_call(
        self, call: CallInfo, pending: list[_Meta], request_state: str
    ) -> dict[str, ReceivedFile]:
        try:
            payload = self._codec.open(STATE_PURPOSE, request_state, binding=call.binding)
        except InvalidState:
            raise invalid_params(_INVALID_STATE) from None
        parsed = _parse_payload(payload, {meta.arg for meta in pending})
        if parsed is None:
            raise invalid_params(_INVALID_STATE) from None
        keys, nonce, expires_at = parsed

        # 1. Check what is stored. A failure here leaves the state unused, so the client can retry.
        token = _CONSUME_PREFIX + nonce
        stored = {}
        for meta in pending:
            info = await self._storage.stat(keys[meta.arg])
            problem = None
            if info is None:
                problem = "the file has not been uploaded"
            elif info.size != meta.size:
                problem = "the uploaded file does not have the declared size"
            elif meta.digest is not None and not _same(info.sha256, meta.digest):
                problem = "the uploaded file does not match the declared digest"
            if problem is not None:
                await self._fail_before_consume(token, _reject(meta.arg, problem))
            stored[meta.arg] = info

        # 2. Only one caller gets past this point, whatever the number of retries.
        if not await self._store.consume_once(token, expires_at):
            raise invalid_params(_INVALID_STATE)

        # 3. Read, and compare with what stat reported: the blob could have changed in between.
        # The tool has not run at this point, so a FileInputError is still true here. Any other
        # exception from read() propagates: the state is consumed and the caller decides what to say.
        received: dict[str, ReceivedFile] = {}
        try:
            for meta in pending:
                info = stored[meta.arg]
                data = await self._storage.read(keys[meta.arg])
                if len(data) != info.size or not _same(_sha256(data), info.sha256):
                    raise _reject(meta.arg, "the uploaded file changed while it was being read")
                received[meta.arg] = ReceivedFile(meta.name, meta.mime_type, data)
        finally:
            await self._discard(keys.values())
        return received

    async def _fail_before_consume(self, token: str, error: FileInputError) -> None:
        """Raise `error`, unless the state was already consumed.

        A consumed state means an earlier call may have run the tool and then deleted the staged
        blobs, so "not uploaded" would be false and the client could repeat the work. The check
        comes after the failed stat because another call can consume and delete in between.
        If is_consumed() fails, its exception propagates: we do not know whether the tool ran.
        """
        if await self._store.is_consumed(token):
            raise invalid_params(_INVALID_STATE) from None
        raise error

    async def _discard(self, keys: Sequence[str] | Any) -> None:
        # Best effort. `Exception` does not include cancellation, which must still propagate.
        for key in keys:
            with contextlib.suppress(Exception):
                await self._storage.delete(key)

    async def downloads(self, call: CallInfo, files: Sequence[OutputFile]) -> list[JSON]:
        outputs = list(files)
        if len(outputs) > MAX_DOWNLOAD_FILES:
            raise ValueError(f"at most {MAX_DOWNLOAD_FILES} files can be returned")
        for item in outputs:
            _check_output(item)
        if not outputs or not _download_declared(call):
            return []
        expires_at = self._clock() + DOWNLOAD_URL_TTL
        stored_keys: list[str] = []
        targets: list[JSON] = []
        try:
            for item in outputs:
                key = secrets.token_urlsafe(_KEY_BYTES)
                stored_keys.append(key)  # before put(): a failed put may still leave a blob
                digest = _sha256(item.data)
                info = await self._storage.put(key, item.data)
                if info.size != len(item.data) or not _same(info.sha256, digest):
                    raise RuntimeError("The storage did not keep the file that was given to it.")
                url = await self._storage.download_url(
                    key, name=item.name, mime_type=item.mime_type, expires_at=expires_at
                )
                targets.append(
                    {
                        "name": item.name,
                        "mimeType": item.mime_type,
                        "size": len(item.data),
                        "digest": {"algorithm": "sha-256", "value": digest},
                        "url": url,
                        "credentials": "omit",
                    }
                )
        except BaseException:
            # Shielded, so that a cancelled call still removes what it stored.
            with anyio.move_on_after(_CLEANUP_TIMEOUT, shield=True):
                await self._discard(stored_keys)
            raise
        return targets
