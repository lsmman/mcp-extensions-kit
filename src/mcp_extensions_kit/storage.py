"""Local-disk `FileStorage` that also serves its own upload and download URLs.

Layout under `root` (all directories 0700, all files 0600):

    blobs/<key>   committed, immutable files. A name appears here only when its bytes are complete.
                  After `delete` it is a symlink to `.deleted`, which keeps the key taken until the
                  sweep, so an upload URL for it cannot write a second time.
    tmp/<random>  uploads in progress, on the same file system so that a hard link can commit them.

POSIX only: it relies on `O_NOFOLLOW`, hard links and directory fsync.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import fcntl
import hashlib
import logging
import math
import os
import re
import secrets
import stat as stat_module
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import anyio
from anyio import to_thread
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from .contracts import JSON, Binding, StoredFile
from .state import InvalidState, StateCodec

logger = logging.getLogger(__name__)

UPLOAD_PURPOSE = "file-upload"
DOWNLOAD_PURPOSE = "file-download"
# Everything specific to a file lives in the sealed payload, so the binding is a fixed constant.
_UPLOAD_BINDING = Binding("", "PUT", "", "")
_DOWNLOAD_BINDING = Binding("", "GET", "", "")

_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
# The same characters (RFC 6838) that files.py accepts, so a valid file type can't fail here.
_MIME = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}")
_TMP_NAME = re.compile(r"[0-9a-f]{32}")
_DIGITS = re.compile(r"[0-9]{1,20}")
_RANGE = re.compile(r"bytes=([0-9]{0,20})-([0-9]{0,20})", re.IGNORECASE)
# RFC 9110 etagc: %x21 / %x23-7E / obs-text.
_ETAG_CHARS = frozenset(chr(c) for c in (0x21, *range(0x23, 0x7F), *range(0x80, 0x100)))
# A longer If-Match / If-None-Match list is treated like an invalid one.
_MAX_ETAG_LIST_CHARS = 8192
# Claude refuses a target URL of 8,192 bytes or more.
_MAX_URL_BYTES = 8192
_CHUNK = 64 * 1024
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_OPEN_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
# Target of the symlink that `delete` leaves in place of a blob. It is never followed.
_DELETED = ".deleted"

_BASE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
_FILE_HEADERS = _BASE_HEADERS | {
    "Cache-Control": "private, no-store, no-transform",
    "Content-Security-Policy": "sandbox",
    "Accept-Ranges": "bytes",
}
_REASONS = {
    400: "bad request",
    404: "not found",
    405: "method not allowed",
    409: "conflict",
    413: "payload too large",
    415: "unsupported media type",
    416: "range not satisfiable",
    500: "internal error",
}


# --- Validation ----------------------------------------------------------------


def _check_key(key: Any) -> str:
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise ValueError("invalid key")
    return key


def _check_size(size: Any) -> int:
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise ValueError("size must be a positive integer")
    return size


def _check_mime(mime_type: Any) -> str:
    if not isinstance(mime_type, str) or not _MIME.fullmatch(mime_type):
        raise ValueError("mime_type must be a plain type/subtype")
    return mime_type


def _normalise_public_url(value: Any) -> str:
    if not isinstance(value, str) or not value.isascii() or not value.isprintable():
        raise ValueError("public_url must be printable ASCII")
    if any(c in value for c in " \\?#"):
        raise ValueError("public_url must not contain spaces, backslashes, a query or a fragment")
    parts = urlsplit(value)
    host = parts.hostname
    if parts.scheme not in ("http", "https") or not host or "@" in parts.netloc:
        raise ValueError("public_url must be an absolute http(s) URL without user information")
    parts.port  # noqa: B018 - raises ValueError for an invalid port
    if parts.scheme == "http" and host not in _LOCAL_HOSTS:
        raise ValueError("public_url may use http only for localhost")
    path = parts.path.rstrip("/")
    if any(segment in (".", "..") for segment in path.split("/")):
        raise ValueError("public_url path must not contain dot segments")
    return f"{parts.scheme}://{parts.netloc}{path}"


def _upload_payload(payload: Any) -> tuple[str, int, str] | None:
    try:
        if not isinstance(payload, dict) or set(payload) != {"key", "size", "mime_type"}:
            return None
        return _check_key(payload["key"]), _check_size(payload["size"]), _check_mime(payload["mime_type"])
    except ValueError:
        return None


def _download_payload(payload: Any) -> tuple[str, str, str] | None:
    try:
        if not isinstance(payload, dict) or set(payload) != {"key", "name", "mime_type"}:
            return None
        if not isinstance(payload["name"], str):
            return None
        return _check_key(payload["key"]), payload["name"], _check_mime(payload["mime_type"])
    except ValueError:
        return None


# --- Disk helpers (blocking: always call from a worker thread) -------------------


def _sha256_b64(digest: bytes) -> str:
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class _Blob:
    """An open committed file. One descriptor is used for hashing and for serving, so the answers agree."""

    def __init__(self) -> None:
        self.fd: int | None = None
        self.size = 0
        self.sha256 = ""

    def open(self, path: str) -> bool:
        """False if there is no regular file (a symlink counts as none). Never follows symlinks."""
        try:
            fd = os.open(path, _OPEN_READ)
        except FileNotFoundError:
            return False
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK, errno.ENOTDIR):
                return False
            raise
        self.fd = fd
        if not stat_module.S_ISREG(os.fstat(fd).st_mode):
            self.close()
            return False
        return True

    def open_and_hash(self, path: str) -> bool:
        if not self.open(path):
            return False
        digest = hashlib.sha256()
        offset = 0
        while chunk := self.read(offset, _CHUNK):
            digest.update(chunk)
            offset += len(chunk)
        self.size = offset
        self.sha256 = _sha256_b64(digest.digest())
        return True

    def read(self, offset: int, length: int) -> bytes:
        assert self.fd is not None
        return os.pread(self.fd, length, offset)

    def close(self) -> None:
        fd, self.fd = self.fd, None
        if fd is not None:
            os.close(fd)


def _is_deleted_mark(path: str) -> bool:
    try:
        return os.readlink(path) == _DELETED
    except OSError:
        return False  # missing, or not a symlink


def _stored_ns(seconds: float) -> int:
    """The one conversion used both to stamp files and to compare with a cutoff, so equal means equal."""
    return int(seconds * 1_000_000_000)


class _TempFile:
    """A private temporary file that holds an exclusive flock for as long as it is open.

    The lock is how `delete_older_than` tells a running upload (locked, possibly slow, possibly
    owned by another process on this directory) from an abandoned one (the kernel drops the lock
    when its owner dies). The name is chosen up front so a cancelled request can still remove it.
    """

    def __init__(self, directory: str) -> None:
        self._directory = directory
        self.path = self._new_path()
        self.fd: int | None = None

    def _new_path(self) -> str:
        return os.path.join(self._directory, secrets.token_hex(16))

    def open(self) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        for _ in range(8):
            fd = os.open(self.path, flags, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                # A sweep may have removed the file between creating it and locking it. If the
                # name no longer points at this file, start again with a new one.
                if os.lstat(self.path).st_ino == os.fstat(fd).st_ino:
                    self.fd = fd
                    return
            except FileNotFoundError:
                pass
            except BaseException:
                os.close(fd)
                raise
            os.close(fd)
            self.path = self._new_path()
        raise OSError("could not create a temporary file")

    def write(self, data: bytes) -> None:
        assert self.fd is not None
        view = memoryview(data)
        while view:
            view = view[os.write(self.fd, view) :]

    def stamp(self, seconds: float) -> None:
        """Record the storage time. A hard link shares it, so the blob has it from the moment it exists."""
        assert self.fd is not None
        ns = _stored_ns(seconds)
        os.utime(self.fd, ns=(ns, ns))

    def sync(self) -> None:
        assert self.fd is not None
        os.fsync(self.fd)  # on macOS this does not force the drive cache; accepted for a local store

    def discard(self) -> None:
        """Close and remove. Safe to call more than once, and after a successful commit."""
        fd, self.fd = self.fd, None
        try:
            if fd is not None:
                os.close(fd)
        finally:
            try:
                os.unlink(self.path)
            except FileNotFoundError:
                pass


# --- Responses -------------------------------------------------------------------


def _error(status: int, extra: dict[str, str] | None = None) -> Response:
    return Response(
        _REASONS[status], status_code=status, media_type="text/plain", headers=_BASE_HEADERS | (extra or {})
    )


def _disposition(name: str) -> str:
    """A Content-Disposition value that no file name can break out of."""
    text = name.encode("utf-8", "replace").decode("utf-8")  # lone surrogates become "?"
    base = re.split(r"[/\\]", text)[-1]
    base = "".join(
        c for c in base if unicodedata.category(c)[0] != "C" and unicodedata.category(c) not in ("Zl", "Zp")
    ).strip()
    base = base.encode("utf-8")[:200].decode("utf-8", "ignore")
    if not base.strip("."):
        base = "download"
    plain = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip() or "download"
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(base, safe='!#$&+-.^_`|~')}"


class _Unsatisfiable(Exception):
    pass


def _etag_list(value: str) -> list[str] | None:
    """The entity-tags of a comma-separated list (empty items allowed), None if it is invalid.

    One pass over the value, so the work is linear in its length.
    """
    tags = []
    i, n = 0, len(value)
    while i < n:
        while i < n and value[i] in " \t":
            i += 1
        if i < n and value[i] != ",":
            start = i
            if value.startswith("W/", i):
                i += 2
            if not value.startswith('"', i):
                return None
            end = value.find('"', i + 1)
            if end < 0 or not _ETAG_CHARS.issuperset(value[i + 1 : end]):
                return None
            i = end + 1
            tags.append(value[start:i])
            while i < n and value[i] in " \t":
                i += 1
        if i < n:
            if value[i] != ",":
                return None
            i += 1
    return tags


def _matches_etag(values: list[str], etag: str, *, weak: bool) -> bool:
    value = ",".join(values)
    if len(value) > _MAX_ETAG_LIST_CHARS:
        return False
    if value.strip(" \t") == "*":
        return True
    tags = _etag_list(value)
    if tags is None:
        return False
    return any((tag.removeprefix("W/") if weak else tag) == etag for tag in tags)


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    """The inclusive byte span of one valid range, None to ignore the header (full 200)."""
    match = _RANGE.fullmatch(header.strip())
    if not match:
        return None  # other units, several ranges and malformed values are all ignored
    first, last = match.groups()
    if first == "":
        if last == "":
            return None
        length = int(last)
        if length == 0 or size == 0:
            raise _Unsatisfiable
        return max(size - length, 0), size - 1
    start = int(first)
    if last and int(last) < start:
        return None  # last before first is not a valid range
    if start >= size:
        raise _Unsatisfiable
    return start, min(int(last), size - 1) if last else size - 1


class _BlobResponse(StreamingResponse):
    """Streams `length` bytes from `blob` at `start` and always closes it, however the request ends."""

    def __init__(self, blob: _Blob, start: int, length: int, status_code: int, headers: dict[str, str]):
        self._blob = blob
        self._start = start
        self._length = length
        super().__init__(self._chunks(), status_code=status_code, headers=headers)

    async def _chunks(self):
        offset, remaining = self._start, self._length
        while remaining > 0:
            data = await to_thread.run_sync(self._blob.read, offset, min(_CHUNK, remaining))
            if not data:
                # The blob is immutable, so this means the disk misbehaved. Abort rather than send a
                # body shorter than the Content-Length that was already promised.
                raise RuntimeError("stored file is shorter than expected")
            offset += len(data)
            remaining -= len(data)
            yield data

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._blob.close()


class _Endpoint:
    """An ASGI app for one route. Unlike a function endpoint it also answers other methods itself,
    so that even a 405 carries the security headers."""

    def __init__(self, handlers: dict[str, Callable[[Request, str], Any]]) -> None:
        self._handlers = handlers

    async def __call__(self, scope, receive, send) -> None:
        request = Request(scope, receive, send)
        handler = self._handlers.get(request.method)
        if handler is None:
            response = _error(405, {"Allow": ", ".join(sorted(self._handlers))})
        else:
            try:
                response = await handler(request, request.path_params["token"])
            except Exception as exc:
                # Only the type: the message could name paths, and nothing here may log a token.
                logger.error("file request failed (%s)", type(exc).__name__)
                response = _error(500)
        await response(scope, receive, send)


# --- The storage -----------------------------------------------------------------


class LocalFileStorage:
    """Immutable files on local disk, with upload and download URLs served by `routes()`.

    For development and a single server. The URLs carry their own authorization, so
    `credentials` is "omit". Each token is sealed with `StateCodec` for one purpose (upload or
    download) and holds the key, size and type or name. A bad, expired or swapped token and a
    missing file all give the same 404.

    Mount `routes()` in a Starlette app. They always answer at `/files/u/...` and `/files/d/...`
    without the path prefix of `public_url`, because a reverse proxy removes that prefix.
    Do not add CORS headers: the clients are not browsers.

    SECURITY: the tokens are part of the request path. uvicorn's access log writes request paths,
    so it would write every token to the log. Run uvicorn with `access_log=False` (and keep proxy
    access logs off these paths). This class logs no tokens and no URLs.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        public_url: str,
        codec: StateCodec,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._base = _normalise_public_url(public_url)
        self._codec = codec
        self._clock = clock
        root = Path(root).absolute()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in ("blobs", "tmp"):
            sub = root / name
            sub.mkdir(mode=0o700, exist_ok=True)
            if sub.is_symlink() or not sub.is_dir():
                raise ValueError(f"{name} must be a real directory")
        self._blobs = str(root / "blobs")
        self._tmp = str(root / "tmp")

    # -- FileStorage --

    async def upload_target(self, key: str, *, size: int, mime_type: str, expires_at: float) -> JSON:
        payload = {"key": _check_key(key), "size": _check_size(size), "mime_type": _check_mime(mime_type)}
        token = self._codec.seal(UPLOAD_PURPOSE, payload, binding=_UPLOAD_BINDING, expires_at=expires_at)
        return {
            "url": self._url("u", token),
            "method": "PUT",
            "headers": {"Content-Type": mime_type},
            "credentials": "omit",
        }

    async def download_url(self, key: str, *, name: str, mime_type: str, expires_at: float) -> str:
        if not isinstance(name, str):
            raise ValueError("name must be a string")
        payload = {"key": _check_key(key), "name": name, "mime_type": _check_mime(mime_type)}
        token = self._codec.seal(DOWNLOAD_PURPOSE, payload, binding=_DOWNLOAD_BINDING, expires_at=expires_at)
        return self._url("d", token)

    async def put(self, key: str, data: bytes) -> StoredFile:
        _check_key(key)
        data = bytes(data)
        return await to_thread.run_sync(self._put_sync, key, data)

    async def stat(self, key: str) -> StoredFile | None:
        _check_key(key)
        return await to_thread.run_sync(self._stat_sync, key)

    async def read(self, key: str) -> bytes:
        _check_key(key)
        return await to_thread.run_sync(self._read_sync, key)

    async def delete(self, key: str) -> None:
        _check_key(key)
        await to_thread.run_sync(self._delete_sync, key)

    async def delete_older_than(self, cutoff: float) -> int:
        """Delete files stored strictly before `cutoff`, and abandoned partial uploads.

        Returns the number of complete files deleted; temporary files are not counted. Raises
        ValueError for a cutoff that is not a finite number, and OSError (naming neither files nor
        keys) after the whole sweep if some file could not be removed.

        The storage time is the mtime that the injected `clock` gave the file before it became
        visible, so a file stored exactly at `cutoff` is kept. Only regular files named like our
        keys (in blobs/) or our temporary files (in tmp/) are touched, plus the marks that `delete`
        leaves (aged the same way, not counted): other symlinks, directories and unknown names are
        left alone. A download that already has a file open finishes normally.

        Running uploads are never removed: each holds a flock on its temporary file, whether it
        is slow or belongs to another process using the same directory, and an abandoned file is
        one whose owner is gone and whose lock the kernel has dropped. (flock is reliable on local
        file systems, which is what this class is for.)

        Removing a blob or a mark frees its key. An upload token for that key must not be able to write
        again, so call this only with a cutoff at least 3 hours before now. Upload URLs last at
        most 75 minutes, and the upload that stored the file ended before its token expired, so a
        blob older than the cutoff was stored with a token that has been expired for over an hour
        and a half. Downloads work the same way: their URLs last about an hour.
        """
        if not isinstance(cutoff, int | float) or isinstance(cutoff, bool) or not math.isfinite(cutoff):
            raise ValueError("cutoff must be a finite number")
        deleted, failed = await to_thread.run_sync(self._sweep_sync, _stored_ns(cutoff))
        if failed:
            logger.error("could not remove %d stored files", failed)
            raise OSError(f"could not remove {failed} stored file(s)")
        return deleted

    # -- HTTP --

    def routes(self) -> list[Route]:
        # `{token:path}` makes a trailing slash part of the token (so it is rejected as a bad token)
        # instead of letting Starlette answer it with a redirect.
        return [
            Route("/files/u/{token:path}", _Endpoint({"PUT": self._handle_upload})),
            Route(
                "/files/d/{token:path}",
                _Endpoint({"GET": self._handle_download, "HEAD": self._handle_download}),
            ),
        ]

    async def _handle_upload(self, request: Request, token: str) -> Response:
        # The token is opened before a single body byte is read.
        parsed = self._open_upload_token(token)
        if parsed is None:
            return _error(404)
        key, size, mime_type = parsed
        headers = request.headers
        if any(v.strip().lower() != "identity" for v in headers.getlist("content-encoding")):
            return _error(415)
        content_types = headers.getlist("content-type")
        if content_types != [mime_type]:
            return _error(415)
        lengths = headers.getlist("content-length")
        if lengths and (len(lengths) > 1 or not _DIGITS.fullmatch(lengths[0]) or int(lengths[0]) != size):
            return _error(400)

        temp = _TempFile(self._tmp)
        try:
            await to_thread.run_sync(temp.open)
            received = 0
            try:
                async for chunk in request.stream():
                    received += len(chunk)
                    if received > size:
                        return _error(413)  # stop reading as soon as the declared size is exceeded
                    if chunk:
                        await to_thread.run_sync(temp.write, chunk)
            except ClientDisconnect:
                return _error(400)
            if received != size:
                return _error(400)
            # The token may have expired while the body was arriving.
            if self._open_upload_token(token) is None:
                return _error(404)
            try:
                await to_thread.run_sync(self._commit, temp, key)
            except FileExistsError:
                return _error(409)
            return Response(status_code=201, headers=_BASE_HEADERS)
        finally:
            # Shielded so that a cancelled request still removes its temporary file.
            with anyio.CancelScope(shield=True):
                await to_thread.run_sync(temp.discard)

    async def _handle_download(self, request: Request, token: str) -> Response:
        parsed = self._open_download_token(token)
        if parsed is None:
            return _error(404)
        key, name, mime_type = parsed
        blob = _Blob()
        handed_over = False
        try:
            if not await to_thread.run_sync(blob.open_and_hash, self._blob_path(key)):
                return _error(404)
            etag = f'"{blob.sha256}"'
            # Preconditions apply to GET and HEAD alike (RFC 9110 section 13.2.1).
            conditional_headers = _FILE_HEADERS | {"ETag": etag}
            if_match = request.headers.getlist("if-match")
            if if_match and not _matches_etag(if_match, etag, weak=False):
                return Response(status_code=412, headers=conditional_headers)
            if_none_match = request.headers.getlist("if-none-match")
            if if_none_match and _matches_etag(if_none_match, etag, weak=True):
                return Response(status_code=304, headers=conditional_headers)
            if request.method == "HEAD":
                return Response(headers=self._file_headers(mime_type, name, etag, blob.size))
            ranges = request.headers.getlist("range")
            span: tuple[int, int] | None = None
            # If-Range: a validator that is not our exact strong ETag means "send the whole file".
            if len(ranges) == 1 and request.headers.getlist("if-range") in ([], [etag]):
                try:
                    span = _parse_range(ranges[0], blob.size)
                except _Unsatisfiable:
                    headers = self._file_headers(mime_type, name, etag, 0)
                    headers["Content-Range"] = f"bytes */{blob.size}"
                    return Response(status_code=416, headers=headers)
            status, start, length = 200, 0, blob.size
            headers = self._file_headers(mime_type, name, etag, blob.size)
            if span is not None:
                status, start, length = 206, span[0], span[1] - span[0] + 1
                headers = self._file_headers(mime_type, name, etag, length)
                headers["Content-Range"] = f"bytes {span[0]}-{span[1]}/{blob.size}"
            handed_over = True
            return _BlobResponse(blob, start, length, status, headers)
        finally:
            if not handed_over:
                blob.close()

    # -- Internals --

    def _url(self, kind: str, token: str) -> str:
        url = f"{self._base}/files/{kind}/{token}"
        if len(url.encode()) >= _MAX_URL_BYTES:
            raise ValueError("the URL would be 8,192 bytes or longer")
        return url

    def _open_upload_token(self, token: str) -> tuple[str, int, str] | None:
        try:
            return _upload_payload(self._codec.open(UPLOAD_PURPOSE, token, binding=_UPLOAD_BINDING))
        except InvalidState:
            return None

    def _open_download_token(self, token: str) -> tuple[str, str, str] | None:
        try:
            return _download_payload(self._codec.open(DOWNLOAD_PURPOSE, token, binding=_DOWNLOAD_BINDING))
        except InvalidState:
            return None

    @staticmethod
    def _file_headers(mime_type: str, name: str, etag: str, length: int) -> dict[str, str]:
        return _FILE_HEADERS | {
            "Content-Type": mime_type,
            "Content-Length": str(length),
            "ETag": etag,
            "Content-Disposition": _disposition(name),
        }

    def _blob_path(self, key: str) -> str:
        return os.path.join(self._blobs, _check_key(key))

    def _commit(self, temp: _TempFile, key: str) -> None:
        """Make a complete temporary file visible under `key`, without ever replacing a file."""
        temp.stamp(self._clock())  # before the blob can be seen, so its age is never missing
        temp.sync()
        # link() fails with FileExistsError if the name is taken (even by a symlink), atomically.
        os.link(temp.path, self._blob_path(key))
        _fsync_dir(self._blobs)

    def _put_sync(self, key: str, data: bytes) -> StoredFile:
        temp = _TempFile(self._tmp)
        try:
            temp.open()
            temp.write(data)
            self._commit(temp, key)
        finally:
            temp.discard()
        return StoredFile(size=len(data), sha256=_sha256_b64(hashlib.sha256(data).digest()))

    def _stat_sync(self, key: str) -> StoredFile | None:
        blob = _Blob()
        try:
            if not blob.open_and_hash(self._blob_path(key)):
                return None
            return StoredFile(size=blob.size, sha256=blob.sha256)
        finally:
            blob.close()

    def _read_sync(self, key: str) -> bytes:
        blob = _Blob()
        try:
            if not blob.open(self._blob_path(key)):
                raise FileNotFoundError(key)
            parts = []
            offset = 0
            while chunk := blob.read(offset, 1024 * _CHUNK):
                parts.append(chunk)
                offset += len(chunk)
            return b"".join(parts)
        finally:
            blob.close()

    def _delete_sync(self, key: str) -> None:
        # The name stays taken (as a symlink, which counts as no file) until the sweep removes it:
        # an upload URL for this key may still be valid, and it allows one write only.
        path = self._blob_path(key)
        if not os.path.lexists(path) or _is_deleted_mark(path):
            return
        mark = os.path.join(self._tmp, secrets.token_hex(16))
        os.symlink(_DELETED, mark)
        try:
            ns = _stored_ns(self._clock())
            os.utime(mark, ns=(ns, ns), follow_symlinks=False)  # the sweep ages it like a blob
            os.replace(mark, path)  # replaces a symlink itself and never its target
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(mark)
            raise
        _fsync_dir(self._blobs)

    def _sweep_sync(self, cutoff_ns: int) -> tuple[int, int]:
        deleted = failed = 0
        try:
            for name in self._names(self._blobs, _KEY):
                try:
                    deleted += self._remove_old_blob(name, cutoff_ns)
                except OSError:
                    failed += 1
            for name in self._names(self._tmp, _TMP_NAME):
                try:
                    self._remove_abandoned(name, cutoff_ns)
                except OSError:
                    failed += 1
        except OSError:
            failed += 1  # the directory itself could not be listed
        return deleted, failed

    @staticmethod
    def _names(directory: str, pattern: re.Pattern[str]) -> list[str]:
        with os.scandir(directory) as entries:
            return [e.name for e in entries if pattern.fullmatch(e.name)]

    def _remove_old_blob(self, name: str, cutoff_ns: int) -> int:
        path = os.path.join(self._blobs, name)
        try:
            before = os.lstat(path)  # lstat: a symlink is never a blob
            mark = stat_module.S_ISLNK(before.st_mode) and _is_deleted_mark(path)
            if not (stat_module.S_ISREG(before.st_mode) or mark) or before.st_mtime_ns >= cutoff_ns:
                return 0
            after = os.lstat(path)  # still the same file? (narrows a delete-and-store race)
            if (after.st_ino, after.st_dev, after.st_mtime_ns) != (
                before.st_ino,
                before.st_dev,
                before.st_mtime_ns,
            ):
                return 0
            os.unlink(path)
        except FileNotFoundError:
            return 0  # gone already: not ours to count
        _fsync_dir(self._blobs)
        return 0 if mark else 1

    def _remove_abandoned(self, name: str, cutoff_ns: int) -> None:
        path = os.path.join(self._tmp, name)
        try:
            fd = os.open(path, _OPEN_READ)
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK, errno.ENOTDIR):
                # A mark left by a delete that stopped before moving it into blobs/. Only an old
                # one: a delete still running owns a fresh mark until it moves it.
                if _is_deleted_mark(path) and os.lstat(path).st_mtime_ns < cutoff_ns:
                    os.unlink(path)
                return  # any other symlink: not ours
            raise
        try:
            info = os.fstat(fd)
            if not stat_module.S_ISREG(info.st_mode):
                return
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return  # a running upload holds the lock
            if os.lstat(path).st_ino == info.st_ino:  # not replaced since we opened it
                os.unlink(path)
        except FileNotFoundError:
            return
        finally:
            os.close(fd)
