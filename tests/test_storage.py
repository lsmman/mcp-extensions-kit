import base64
import errno
import hashlib
import os
import re
import time
from urllib.parse import unquote, urlsplit

import anyio
import anyio.lowlevel
import httpx
import pytest
from starlette.applications import Starlette

from mcp_extensions_kit.contracts import Binding, StoredFile
from mcp_extensions_kit.state import StateCodec
from mcp_extensions_kit.storage import (
    DOWNLOAD_PURPOSE,
    UPLOAD_PURPOSE,
    LocalFileStorage,
    _etag_list,
    _matches_etag,
)

KEY = bytes(range(32))
ORIGIN = "https://files.example.com"
MIME = "application/pdf"
FAR = 50_000.0
UPLOAD_BINDING = Binding("", "PUT", "", "")
DOWNLOAD_BINDING = Binding("", "GET", "", "")
SECURITY_HEADERS = {"x-content-type-options": "nosniff", "referrer-policy": "no-referrer"}


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_storage(tmp_path, *, public_url=ORIGIN, clock=None):
    clock = clock or Clock()
    codec = StateCodec([KEY], clock=clock)
    return LocalFileStorage(tmp_path / "store", public_url=public_url, codec=codec, clock=clock), clock


def app_of(storage):
    return Starlette(routes=storage.routes())


def scenario(tmp_path, body, **kwargs):
    storage, clock = make_storage(tmp_path, **kwargs)

    async def main():
        transport = httpx.ASGITransport(app=app_of(storage))
        async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client:
            await body(storage, client, clock)

    anyio.run(main)


def route_path(url):
    path = urlsplit(url).path
    return path[path.index("/files/") :]


def token_of(url):
    return url.rsplit("/", 1)[1]


def sha_b64(data):
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def stray_files(tmp_path):
    """Files under the root that are not committed blobs (temporary files)."""
    root = tmp_path / "store"
    return sorted(
        str(p) for p in root.rglob("*") if p.is_file() and not p.is_symlink() and p.parent.name != "blobs"
    )


def blob_names(tmp_path):
    blobs = tmp_path / "store" / "blobs"
    return sorted(p.name for p in blobs.iterdir()) if blobs.exists() else []


async def target_for(storage, key="k1", size=10, mime=MIME, expires_at=FAR):
    return await storage.upload_target(key, size=size, mime_type=mime, expires_at=expires_at)


async def upload(client, storage, key, data, *, mime=MIME, expires_at=FAR):
    target = await target_for(storage, key, len(data), mime, expires_at)
    resp = await client.put(route_path(target["url"]), content=data, headers=target["headers"])
    return resp, target


async def download_path(storage, key, *, name="file.bin", mime=MIME, expires_at=FAR):
    return route_path(await storage.download_url(key, name=name, mime_type=mime, expires_at=expires_at))


def our_log_text(caplog):
    """Log text from this library only (httpx logs its own request URLs, which is not our concern)."""
    return "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("mcp_extensions_kit"))


def assert_security_headers(resp):
    for name, value in SECURITY_HEADERS.items():
        assert resp.headers[name] == value, name
    assert "no-store" in resp.headers["cache-control"]
    assert not [h for h in resp.headers if h.lower().startswith("access-control-")]
    assert "location" not in resp.headers


# --- Direct ASGI driving -----------------------------------------------------


async def call_asgi(app, method, path, *, headers=(), chunks=(), receive=None):
    """Run one request through the ASGI app with full control of headers and body delivery."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("203.0.113.9", 1234),
        "server": ("files.example.com", 443),
    }
    pending = list(chunks)
    empty_sent: list[bool] = []

    async def default_receive():
        if pending:
            data = pending.pop(0)
            return {"type": "http.request", "body": data, "more_body": bool(pending)}
        if not chunks and not empty_sent:
            empty_sent.append(True)
            return {"type": "http.request", "body": b"", "more_body": False}
        await anyio.sleep_forever()  # a real server blocks here until the client goes away

    sent = []

    async def send(message):
        sent.append(message)

    await app(scope, receive or default_receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers_out = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], headers_out, body


# --- public_url ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "expected_prefix"),
    [
        ("https://files.example.com", "https://files.example.com/files/u/"),
        ("https://files.example.com/", "https://files.example.com/files/u/"),
        ("https://files.example.com/api/v1/", "https://files.example.com/api/v1/files/u/"),
        ("http://localhost:8000", "http://localhost:8000/files/u/"),
        ("http://127.0.0.1:8000/x", "http://127.0.0.1:8000/x/files/u/"),
        ("http://[::1]:8000", "http://[::1]:8000/files/u/"),
    ],
)
def test_public_url_is_normalised(tmp_path, given, expected_prefix):
    storage, _ = make_storage(tmp_path, public_url=given)

    async def main():
        target = await target_for(storage)
        assert target["url"].startswith(expected_prefix)
        assert len(target["url"]) > len(expected_prefix)

    anyio.run(main)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "files.example.com",
        "/relative",
        "ftp://files.example.com",
        "http://example.com",
        "http://192.0.2.1",
        "https://",
        "https:///path",
        "https://user:pw@files.example.com",
        "https://user@files.example.com",
        "https://files.example.com/?a=1",
        "https://files.example.com?",
        "https://files.example.com/#frag",
        "https://files.example.com#",
        "https://files.example.com/a b",
        "https://files.example.com/a\\b",
        "https://files.example.com/../x",
        "https://files.example.com/a\x00b",
        "https://files.example.com:99999",
        "https://files.exämple.com",
        None,
    ],
)
def test_public_url_rejects_unsafe_values(tmp_path, bad):
    with pytest.raises(ValueError):
        make_storage(tmp_path, public_url=bad)


def test_purposes_are_distinct():
    assert UPLOAD_PURPOSE != DOWNLOAD_PURPOSE


# --- upload_target / download_url ---------------------------------------------


def test_upload_target_shape(tmp_path):
    storage, _ = make_storage(tmp_path)

    async def main():
        target = await target_for(storage, "abc_DEF-123", size=7, mime="text/plain")
        assert set(target) == {"url", "method", "headers", "credentials"}
        assert target["method"] == "PUT"
        assert target["headers"] == {"Content-Type": "text/plain"}
        assert target["credentials"] == "omit"
        assert "abc_DEF-123" not in target["url"]  # the key is inside the encrypted token
        assert len(target["url"].encode()) < 8192

    anyio.run(main)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"size": 0},
        {"size": -1},
        {"size": True},
        {"size": 1.5},
        {"size": "10"},
        {"mime_type": ""},
        {"mime_type": "pdf"},
        {"mime_type": "application/pdf; charset=utf-8"},
        {"mime_type": "application/*"},
        {"mime_type": "text/plain\r\nX: y"},
        {"mime_type": "text/pl ain"},
        {"mime_type": "tëxt/plain"},
        {"mime_type": "a/b/c"},
        {"mime_type": None},
        {"key": "../x"},
        {"key": "a/b"},
        {"key": ""},
        {"key": "a" * 129},
        {"key": "x\n"},
        {"key": "kéy"},
        {"key": 5},
        {"expires_at": float("nan")},
        {"expires_at": float("inf")},
    ],
)
def test_upload_target_validates_inputs(tmp_path, kwargs):
    storage, _ = make_storage(tmp_path)
    args = {"key": "k1", "size": 10, "mime_type": MIME, "expires_at": FAR} | kwargs

    async def main():
        with pytest.raises(ValueError):
            await storage.upload_target(
                args["key"], size=args["size"], mime_type=args["mime_type"], expires_at=args["expires_at"]
            )

    anyio.run(main)


def test_download_url_validates_inputs_and_size(tmp_path):
    storage, _ = make_storage(tmp_path)

    async def main():
        ok = await storage.download_url("k1", name="a.txt", mime_type="text/plain", expires_at=FAR)
        assert "/files/d/" in ok and len(ok.encode()) < 8192
        for key, name, mime in [
            ("../x", "a", MIME),
            ("k1", 5, MIME),
            ("k1", "a", "bad"),
            ("k1", "a", "a/b;c=d"),
        ]:
            with pytest.raises(ValueError):
                await storage.download_url(key, name=name, mime_type=mime, expires_at=FAR)
        # A name so long that the URL cannot fit in 8,192 bytes must be refused, not truncated.
        with pytest.raises(ValueError):
            await storage.download_url("k1", name="n" * 8000, mime_type=MIME, expires_at=FAR)
        # A long but fitting name is fine and its URL is still below the limit.
        url = await storage.download_url("k1", name="n" * 3000, mime_type=MIME, expires_at=FAR)
        assert len(url.encode()) < 8192

    anyio.run(main)


# --- Direct storage API ---------------------------------------------------------


def test_put_stat_read_delete_roundtrip(tmp_path):
    storage, _ = make_storage(tmp_path)
    data = os.urandom(1000)

    async def main():
        assert await storage.stat("k1") is None
        stored = await storage.put("k1", data)
        assert stored == StoredFile(size=1000, sha256=sha_b64(data))
        assert await storage.stat("k1") == stored
        assert await storage.read("k1") == data
        await storage.delete("k1")
        assert await storage.stat("k1") is None
        await storage.delete("k1")  # missing: no error
        with pytest.raises(FileNotFoundError):
            await storage.read("k1")
        assert stray_files(tmp_path) == []

    anyio.run(main)


def test_put_never_overwrites(tmp_path):
    storage, _ = make_storage(tmp_path)

    async def main():
        await storage.put("k1", b"first")
        with pytest.raises(FileExistsError):
            await storage.put("k1", b"second")
        assert await storage.read("k1") == b"first"
        assert stray_files(tmp_path) == []

    anyio.run(main)


def test_put_accepts_empty_data(tmp_path):
    storage, _ = make_storage(tmp_path)

    async def main():
        stored = await storage.put("empty", b"")
        assert stored == StoredFile(size=0, sha256=sha_b64(b""))
        assert await storage.read("empty") == b""

    anyio.run(main)


BAD_KEYS = [
    "../x",
    "..",
    ".",
    "a/b",
    "a\\b",
    "",
    "a" * 129,
    "x\n",
    "kéy",
    "a b",
    "a.b",
    "/etc/passwd",
    "a\x00b",
]


@pytest.mark.parametrize("bad_key", BAD_KEYS)
def test_every_method_rechecks_the_key(tmp_path, bad_key):
    storage, _ = make_storage(tmp_path)

    async def main():
        for call in (
            storage.put(bad_key, b"x"),
            storage.stat(bad_key),
            storage.read(bad_key),
            storage.delete(bad_key),
        ):
            with pytest.raises(ValueError):
                await call
        assert not (tmp_path / "x").exists()
        assert stray_files(tmp_path) == []

    anyio.run(main)


def test_symlinks_are_never_followed(tmp_path):
    storage, _ = make_storage(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret outside data")

    async def main():
        link = tmp_path / "store" / "blobs" / "linked"
        link.symlink_to(outside)
        assert await storage.stat("linked") is None
        with pytest.raises(FileNotFoundError):
            await storage.read("linked")
        # put must not write through the link, and must see the name as taken.
        with pytest.raises(FileExistsError):
            await storage.put("linked", b"overwrite attempt")
        assert outside.read_bytes() == b"secret outside data"
        # A dangling link is also "taken" and is not created through.
        dangling = tmp_path / "store" / "blobs" / "dangling"
        dangling.symlink_to(tmp_path / "nowhere")
        with pytest.raises(FileExistsError):
            await storage.put("dangling", b"x")
        assert not (tmp_path / "nowhere").exists()
        # delete replaces the link itself, never the target.
        await storage.delete("linked")
        assert os.readlink(link) == ".deleted"
        assert outside.read_bytes() == b"secret outside data"

    anyio.run(main)


def test_modes_are_private_even_with_a_permissive_umask(tmp_path):
    old = os.umask(0)
    try:
        storage, _ = make_storage(tmp_path)

        async def main():
            await storage.put("k1", b"data")

        anyio.run(main)
    finally:
        os.umask(old)
    root = tmp_path / "store"
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / "blobs").stat().st_mode & 0o777 == 0o700
    assert (root / "blobs" / "k1").stat().st_mode & 0o777 == 0o600


def test_http_upload_creates_private_files(tmp_path):
    old = os.umask(0)

    async def body(storage, client, clock):
        resp, _ = await upload(client, storage, "k1", b"0123456789")
        assert resp.status_code in (200, 201, 204)
        assert (tmp_path / "store" / "blobs" / "k1").stat().st_mode & 0o777 == 0o600

    try:
        scenario(tmp_path, body)
    finally:
        os.umask(old)


def test_concurrent_direct_puts_have_one_winner(tmp_path):
    storage, _ = make_storage(tmp_path)
    results = {}

    async def attempt(i):
        try:
            await storage.put("k1", bytes([i]) * 50_000)
            results[i] = "ok"
        except FileExistsError:
            results[i] = "exists"

    async def main():
        async with anyio.create_task_group() as tg:
            for i in range(8):
                tg.start_soon(attempt, i)
        winners = [i for i, r in results.items() if r == "ok"]
        assert len(winners) == 1
        assert await storage.read("k1") == bytes([winners[0]]) * 50_000
        assert stray_files(tmp_path) == []

    anyio.run(main)


# --- Upload over HTTP -----------------------------------------------------------


def test_upload_commits_and_stat_matches(tmp_path):
    data = os.urandom(300_000)

    async def body(storage, client, clock):
        assert await storage.stat("k1") is None
        resp, _ = await upload(client, storage, "k1", data)
        assert 200 <= resp.status_code < 300
        assert resp.content == b""
        assert_security_headers(resp)
        assert await storage.stat("k1") == StoredFile(size=len(data), sha256=sha_b64(data))
        assert await storage.read("k1") == data
        assert stray_files(tmp_path) == []

    scenario(tmp_path, body)


def test_upload_with_url_prefix_is_served_without_prefix(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 3)
        assert "/api/files/u/" in target["url"]
        resp = await client.put(route_path(target["url"]), content=b"abc", headers=target["headers"])
        assert resp.status_code == 201
        assert (await client.get("/api" + route_path(target["url"]))).status_code == 404

    scenario(tmp_path, body, public_url=ORIGIN + "/api")


def test_upload_streams_in_many_chunks(tmp_path):
    chunks = [bytes([i]) * 7919 for i in range(20)]
    data = b"".join(chunks)

    async def body(storage, client, clock):
        target = await target_for(storage, "k1", len(data))

        async def gen():
            for chunk in chunks:
                yield chunk
                await anyio.lowlevel.checkpoint()

        resp = await client.put(route_path(target["url"]), content=gen(), headers=target["headers"])
        assert resp.status_code == 201
        assert await storage.read("k1") == data

    scenario(tmp_path, body)


def test_bad_tokens_get_one_generic_404(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 5)
        good = token_of(target["url"])
        other_codec = StateCodec([bytes(range(1, 33))], clock=clock)
        forged = other_codec.seal(
            UPLOAD_PURPOSE,
            {"key": "k1", "size": 5, "mime_type": MIME},
            binding=UPLOAD_BINDING,
            expires_at=FAR,
        )
        swapped = await storage.download_url("k1", name="a", mime_type=MIME, expires_at=FAR)
        flipped = good[:-3] + ("A" if good[-3] != "A" else "B") + good[-2:]
        paths = [
            f"/files/u/{flipped}",
            f"/files/u/{good}x",
            f"/files/u/{good[:-4]}",
            f"/files/u/{forged}",
            f"/files/u/{token_of(swapped)}",  # a download token on the upload route
            f"/files/u/{good}/",
            f"/files/u/{good}/extra",
            "/files/u/garbage",
            "/files/u/%00",
        ]
        seen = set()
        for path in paths:
            resp = await client.put(path, content=b"12345", headers=target["headers"])
            assert resp.status_code == 404, path
            assert_security_headers(resp)
            seen.add(resp.content)
            assert good not in resp.text
        # A token far longer than any URL limit is a plain 404 too (httpx itself refuses such a URL).
        status, headers, huge = await call_asgi(
            app_of(storage),
            "PUT",
            "/files/u/" + "A" * 100_000,
            headers=[("content-type", MIME)],
            receive=_finite_receive([b"12345"]),
        )
        assert status == 404
        seen.add(huge)
        assert len(seen) == 1
        assert blob_names(tmp_path) == []
        assert stray_files(tmp_path) == []
        # The untouched token still works.
        resp = await client.put(f"/files/u/{good}", content=b"12345", headers=target["headers"])
        assert resp.status_code == 201

    scenario(tmp_path, body)


def test_expired_upload_token_is_404_and_body_is_not_read(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 5, expires_at=clock.now + 60)
        clock.now += 61
        app = app_of(storage)
        consumed = []

        async def receive():
            consumed.append(1)
            return {"type": "http.request", "body": b"12345", "more_body": False}

        status, headers, _ = await call_asgi(
            app, "PUT", route_path(target["url"]), headers=[("content-type", MIME)], receive=receive
        )
        assert status == 404
        assert consumed == []  # the token is opened before any body byte is read
        assert blob_names(tmp_path) == []

    scenario(tmp_path, body)


def test_forged_payloads_are_rejected_even_with_a_valid_seal(tmp_path):
    async def body(storage, client, clock):
        codec = StateCodec([KEY], clock=clock)
        payloads = [
            {"key": "../evil", "size": 3, "mime_type": MIME},
            {"key": "a/b", "size": 3, "mime_type": MIME},
            {"key": "k1", "size": 0, "mime_type": MIME},
            {"key": "k1", "size": True, "mime_type": MIME},
            {"key": "k1", "size": "3", "mime_type": MIME},
            {"key": "k1", "size": 3, "mime_type": "application/pdf; x=y"},
            {"key": "k1", "size": 3},
            {"key": "k1", "size": 3, "mime_type": MIME, "extra": 1},
            {},
        ]
        for payload in payloads:
            token = codec.seal(UPLOAD_PURPOSE, payload, binding=UPLOAD_BINDING, expires_at=FAR)
            resp = await client.put(f"/files/u/{token}", content=b"abc", headers={"Content-Type": MIME})
            assert resp.status_code == 404, payload
        # Wrong binding is rejected as well.
        token = codec.seal(
            UPLOAD_PURPOSE,
            {"key": "k1", "size": 3, "mime_type": MIME},
            binding=Binding("alice", "PUT", "", ""),
            expires_at=FAR,
        )
        resp = await client.put(f"/files/u/{token}", content=b"abc", headers={"Content-Type": MIME})
        assert resp.status_code == 404
        assert blob_names(tmp_path) == []
        assert [p for p in tmp_path.rglob("*") if p.is_file()] == []

    scenario(tmp_path, body)


def test_oversized_body_is_413_and_reading_stops_early(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 100)
        app = app_of(storage)
        chunks = [b"x" * 60] * 10
        delivered = []
        pending = list(chunks)

        async def receive():
            if pending:
                delivered.append(1)
                data = pending.pop(0)
                return {"type": "http.request", "body": data, "more_body": bool(pending)}
            await anyio.sleep_forever()

        status, headers, _ = await call_asgi(
            app, "PUT", route_path(target["url"]), headers=[("content-type", MIME)], receive=receive
        )
        assert status == 413
        assert len(delivered) <= 3  # 60 + 60 > 100, so the third read is never needed
        assert headers["x-content-type-options"] == "nosniff"
        assert blob_names(tmp_path) == []
        assert stray_files(tmp_path) == []

    scenario(tmp_path, body)


def test_oversized_body_over_http_is_413(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 100)
        resp = await client.put(route_path(target["url"]), content=b"x" * 101, headers=target["headers"])
        assert resp.status_code == 400  # a declared Content-Length that differs
        assert_security_headers(resp)

        async def gen():
            yield b"x" * 60
            yield b"x" * 41

        resp = await client.put(route_path(target["url"]), content=gen(), headers=target["headers"])
        assert resp.status_code == 413
        assert_security_headers(resp)
        assert blob_names(tmp_path) == []
        assert stray_files(tmp_path) == []

    scenario(tmp_path, body)


def test_short_bodies_are_400(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 100)
        path = route_path(target["url"])
        # Declared length differs from the token's size.
        resp = await client.put(path, content=b"x" * 50, headers=target["headers"])
        assert resp.status_code == 400

        # No declared length (chunked), but the stream ends early.
        async def gen():
            yield b"x" * 50

        resp = await client.put(path, content=gen(), headers=target["headers"])
        assert resp.status_code == 400
        # Declared length is right but the client sends fewer bytes.
        status, _, _ = await call_asgi(
            app_of(storage),
            "PUT",
            path,
            headers=[("content-type", MIME), ("content-length", "100")],
            chunks=[b"x" * 50],
            receive=_finite_receive([b"x" * 50]),
        )
        assert status == 400
        assert blob_names(tmp_path) == []
        assert stray_files(tmp_path) == []
        # And an empty body.
        resp = await client.put(path, content=b"", headers=target["headers"])
        assert resp.status_code == 400

    scenario(tmp_path, body)


def _finite_receive(chunks):
    pending = list(chunks)

    async def receive():
        if pending:
            data = pending.pop(0)
            return {"type": "http.request", "body": data, "more_body": bool(pending)}
        return {"type": "http.request", "body": b"", "more_body": False}

    return receive


@pytest.mark.parametrize("length", ["abc", "-1", "1e2", "99", "", "100, 100", "+100"])
def test_bad_content_length_values_are_400(tmp_path, length):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 100)
        status, _, _ = await call_asgi(
            app_of(storage),
            "PUT",
            route_path(target["url"]),
            headers=[("content-type", MIME), ("content-length", length)],
            receive=_finite_receive([b"x" * 100]),
        )
        assert status == 400
        assert blob_names(tmp_path) == []

    scenario(tmp_path, body)


def test_duplicate_content_length_headers_are_400(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 100)
        status, _, _ = await call_asgi(
            app_of(storage),
            "PUT",
            route_path(target["url"]),
            headers=[("content-type", MIME), ("content-length", "100"), ("content-length", "100")],
            receive=_finite_receive([b"x" * 100]),
        )
        assert status == 400

    scenario(tmp_path, body)


@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "identity, gzip", "GZIP", "x"])
def test_content_encoding_other_than_identity_is_415(tmp_path, encoding):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 5)
        headers = dict(target["headers"]) | {"Content-Encoding": encoding}
        resp = await client.put(route_path(target["url"]), content=b"12345", headers=headers)
        assert resp.status_code == 415
        assert_security_headers(resp)
        assert blob_names(tmp_path) == []
        assert stray_files(tmp_path) == []

    scenario(tmp_path, body)


def test_identity_content_encoding_is_accepted(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 5)
        headers = dict(target["headers"]) | {"Content-Encoding": "identity"}
        resp = await client.put(route_path(target["url"]), content=b"12345", headers=headers)
        assert resp.status_code == 201

    scenario(tmp_path, body)


@pytest.mark.parametrize(
    "content_type",
    [None, "text/plain", "application/PDF", "application/pdf; charset=utf-8", "application/octet-stream"],
)
def test_wrong_content_type_is_415(tmp_path, content_type):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 5)
        headers = {} if content_type is None else {"Content-Type": content_type}
        resp = await client.put(route_path(target["url"]), content=b"12345", headers=headers)
        assert resp.status_code == 415
        assert blob_names(tmp_path) == []
        assert stray_files(tmp_path) == []

    scenario(tmp_path, body)


def test_second_upload_to_a_key_is_409_and_keeps_the_first(tmp_path):
    async def body(storage, client, clock):
        resp, _ = await upload(client, storage, "k1", b"first-data")
        assert resp.status_code == 201
        resp, _ = await upload(client, storage, "k1", b"other-data")
        assert resp.status_code == 409
        assert_security_headers(resp)
        assert await storage.read("k1") == b"first-data"
        assert stray_files(tmp_path) == []
        # The same token cannot overwrite either.
        target = await target_for(storage, "k1", 5)
        for _ in range(2):
            resp = await client.put(route_path(target["url"]), content=b"abcde", headers=target["headers"])
            assert resp.status_code == 409
        assert await storage.read("k1") == b"first-data"

    scenario(tmp_path, body)


def test_upload_url_stays_used_after_its_file_is_deleted(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 10)
        path = route_path(target["url"])
        resp = await client.put(path, content=b"first-data", headers=target["headers"])
        assert resp.status_code == 201
        await storage.delete("k1")  # what FileManager does once the tool has read the file
        assert await storage.stat("k1") is None
        # One write per URL: the same URL is refused as before the delete, and stores nothing.
        resp = await client.put(path, content=b"other-data", headers=target["headers"])
        assert resp.status_code == 409
        assert_security_headers(resp)
        assert await storage.stat("k1") is None
        with pytest.raises(FileExistsError):
            await storage.put("k1", b"again")
        assert stray_files(tmp_path) == []

    scenario(tmp_path, body)


def test_put_after_an_http_upload_is_refused(tmp_path):
    async def body(storage, client, clock):
        resp, _ = await upload(client, storage, "k1", b"via-http")
        assert resp.status_code == 201
        with pytest.raises(FileExistsError):
            await storage.put("k1", b"via-api")
        assert await storage.read("k1") == b"via-http"

    scenario(tmp_path, body)


def test_concurrent_http_uploads_have_exactly_one_winner(tmp_path):
    size = 400_000
    bodies = {i: bytes([i + 1]) * size for i in range(8)}

    async def body(storage, client, clock):
        targets = {i: await target_for(storage, "shared", size) for i in bodies}
        statuses = {}

        async def attempt(i):
            async def gen():
                data = bodies[i]
                for offset in range(0, size, 50_000):
                    yield data[offset : offset + 50_000]
                    await anyio.lowlevel.checkpoint()

            resp = await client.put(
                route_path(targets[i]["url"]), content=gen(), headers=targets[i]["headers"]
            )
            statuses[i] = resp.status_code

        async with anyio.create_task_group() as tg:
            for i in bodies:
                tg.start_soon(attempt, i)
        winners = [i for i, s in statuses.items() if s == 201]
        assert len(winners) == 1, statuses
        assert sorted(s for s in statuses.values() if s != 201) == [409] * 7
        assert await storage.read("shared") == bodies[winners[0]]
        assert (await storage.stat("shared")).sha256 == sha_b64(bodies[winners[0]])
        assert stray_files(tmp_path) == []
        assert blob_names(tmp_path) == ["shared"]

    scenario(tmp_path, body)


def test_token_expiring_during_the_upload_leaves_nothing(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 100, expires_at=clock.now + 60)

        async def gen():
            yield b"x" * 50
            clock.now += 120  # the token expires while the body is still arriving
            yield b"x" * 50

        resp = await client.put(route_path(target["url"]), content=gen(), headers=target["headers"])
        assert resp.status_code == 404
        assert_security_headers(resp)
        assert blob_names(tmp_path) == []
        assert stray_files(tmp_path) == []
        assert await storage.stat("k1") is None

    scenario(tmp_path, body)


def test_client_disconnect_removes_the_temporary_file(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 100)
        pending = [{"type": "http.request", "body": b"x" * 50, "more_body": True}]

        async def receive():
            if pending:
                return pending.pop(0)
            return {"type": "http.disconnect"}

        await call_asgi(
            app_of(storage),
            "PUT",
            route_path(target["url"]),
            headers=[("content-type", MIME), ("content-length", "100")],
            receive=receive,
        )
        assert blob_names(tmp_path) == []
        assert stray_files(tmp_path) == []
        assert await storage.stat("k1") is None

    scenario(tmp_path, body)


def test_cancelled_request_removes_the_temporary_file(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 100)
        first_chunk_read = anyio.Event()
        state = {"sent": False}

        async def receive():
            if not state["sent"]:
                state["sent"] = True
                return {"type": "http.request", "body": b"x" * 50, "more_body": True}
            first_chunk_read.set()
            await anyio.sleep_forever()

        async def run():
            await call_asgi(
                app_of(storage),
                "PUT",
                route_path(target["url"]),
                headers=[("content-type", MIME), ("content-length", "100")],
                receive=receive,
            )

        async with anyio.create_task_group() as tg:
            tg.start_soon(run)
            await first_chunk_read.wait()
            # Half the bytes are on disk, but nothing is visible yet.
            assert await storage.stat("k1") is None
            assert blob_names(tmp_path) == []
            tg.cancel_scope.cancel()
        assert blob_names(tmp_path) == []
        assert stray_files(tmp_path) == []

    scenario(tmp_path, body)


def test_internal_errors_are_generic_and_leak_no_token(tmp_path, monkeypatch, caplog):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 5)
        token = token_of(target["url"])

        def boom(*args, **kwargs):
            raise OSError(errno.EIO, "disk exploded at /secret/location")

        monkeypatch.setattr(os, "link", boom)
        with caplog.at_level("DEBUG"):
            resp = await client.put(route_path(target["url"]), content=b"12345", headers=target["headers"])
        assert resp.status_code == 500
        assert_security_headers(resp)
        assert "secret" not in resp.text and token not in resp.text
        ours = our_log_text(caplog)
        assert "failed" in ours  # the failure itself is logged...
        assert token not in ours and "/files/u/" not in ours and "secret" not in ours  # ...without secrets
        assert stray_files(tmp_path) == []

    scenario(tmp_path, body)


def test_wrong_methods_get_405_with_security_headers(tmp_path):
    async def body(storage, client, clock):
        up = await target_for(storage, "k1", 5)
        down = await download_path(storage, "k1")
        for method, path in [
            ("GET", route_path(up["url"])),
            ("POST", route_path(up["url"])),
            ("DELETE", route_path(up["url"])),
            ("OPTIONS", route_path(up["url"])),
            ("PUT", down),
            ("POST", down),
            ("DELETE", down),
            ("OPTIONS", down),
        ]:
            resp = await client.request(method, path)
            assert resp.status_code == 405, (method, path)
            assert "allow" in resp.headers
            assert_security_headers(resp)

    scenario(tmp_path, body)


# --- Download ---------------------------------------------------------------------


def test_full_download(tmp_path):
    data = os.urandom(150_000)

    async def body(storage, client, clock):
        await storage.put("k1", data)
        path = await download_path(storage, "k1", name="my report.pdf", mime=MIME)
        resp = await client.get(path)
        assert resp.status_code == 200
        assert resp.content == data
        assert resp.headers["content-length"] == str(len(data))
        assert resp.headers["content-type"] == MIME
        assert resp.headers["etag"] == f'"{sha_b64(data)}"'
        assert resp.headers["accept-ranges"] == "bytes"
        assert resp.headers["cache-control"] == "private, no-store, no-transform"
        assert resp.headers["content-security-policy"] == "sandbox"
        assert resp.headers["content-disposition"].startswith("attachment;")
        assert "content-encoding" not in resp.headers
        assert_security_headers(resp)
        # The URL can be used again (clients retry and resume).
        assert (await client.get(path)).content == data

    scenario(tmp_path, body)


def test_head_has_headers_and_no_body(tmp_path):
    data = b"hello"

    async def body(storage, client, clock):
        await storage.put("k1", data)
        path = await download_path(storage, "k1")
        get = await client.get(path)
        head = await client.head(path)
        assert head.status_code == 200
        assert head.content == b""
        for name in ("content-length", "etag", "content-type", "accept-ranges", "content-disposition"):
            assert head.headers[name] == get.headers[name]
        assert_security_headers(head)
        assert head.headers["content-length"] == str(len(data))
        assert "content-range" not in head.headers
        for range_header, get_status in (("bytes=0-0", 206), ("bytes=9-", 416)):
            headers = {"Range": range_header}
            status, response_headers, raw = await call_asgi(
                app_of(storage), "HEAD", path, headers=headers.items()
            )
            assert status == 200
            assert raw == b""
            assert response_headers["content-length"] == str(len(data))
            assert "content-range" not in response_headers
            assert (await client.get(path, headers=headers)).status_code == get_status
        status, _, raw = await call_asgi(app_of(storage), "HEAD", path)
        assert status == 200 and raw == b""

    scenario(tmp_path, body)


DATA10 = bytes(range(10))


def test_download_etag_preconditions(tmp_path):
    async def body(storage, client, clock):
        await storage.put("k1", DATA10)
        path = await download_path(storage, "k1")
        full = await client.get(path)
        assert full.status_code == 200 and full.content == DATA10
        etag = full.headers["etag"]
        weak = f"W/{etag}"
        cases = [
            ([("If-Match", '"other"')], 412),
            ([("If-Match", weak)], 412),
            ([("If-Match", "*")], 200),
            ([("If-Match", '"other,tag"'), ("If-Match", f" , {etag}")], 200),
            ([("If-None-Match", '"other"')], 200),
            ([("If-None-Match", etag)], 304),
            ([("If-None-Match", f'"other,tag", {weak}')], 304),
            ([("If-None-Match", "*")], 304),
            ([("If-Match", '"other"'), ("If-None-Match", etag)], 412),
            ([("If-Match", etag), ("If-None-Match", etag)], 304),
            ([("Range", "bytes=2-3")], 206),
            ([("Range", "bytes=2-3"), ("If-Match", etag)], 206),
            ([("Range", "bytes=2-3"), ("If-Match", '"other"')], 412),
            ([("Range", "bytes=2-3"), ("If-None-Match", etag)], 304),
            ([("Range", "bytes=50-"), ("If-None-Match", etag)], 304),
        ]
        for headers, status in cases:
            resp = await client.get(path, headers=headers)
            assert resp.status_code == status, headers
            if status in (304, 412):
                assert resp.content == b""
                assert "content-range" not in resp.headers
            if status == 304:
                assert resp.headers["etag"] == etag
                assert resp.headers["cache-control"] == full.headers["cache-control"]
                assert "content-length" not in resp.headers
            if status == 206:
                assert resp.headers["content-range"] == "bytes 2-3/10"
                assert resp.content == DATA10[2:4]

        head_cases = [
            ({"If-Match": '"other"', "If-None-Match": etag}, 412),
            ({"If-Match": '"other"'}, 412),
            ({"If-None-Match": etag}, 304),
            ({"If-None-Match": f"W/{etag}"}, 304),
            ({"If-Match": etag}, 200),
            ({"If-None-Match": '"other"'}, 200),
            ({"If-Match": etag, "Range": "bytes=2-3"}, 200),
            ({"If-None-Match": etag, "Range": "bytes=2-3"}, 304),
        ]
        for headers, status in head_cases:
            head = await client.head(path, headers=headers)
            assert head.status_code == status, headers
            assert head.content == b""
            assert "content-range" not in head.headers
            if status == 200:
                assert head.headers["content-length"] == "10"
            if status == 304:
                assert head.headers["etag"] == etag
                assert "content-length" not in head.headers

    scenario(tmp_path, body)


ETAG = '"abc"'


@pytest.mark.parametrize(
    ("values", "strong", "weak"),
    [
        (['"abc"'], True, True),
        (['W/"abc"'], False, True),
        (['"x", "abc"'], True, True),
        (['"x","abc"'], True, True),
        ([' \t"x" \t, \tW/"abc"\t '], False, True),
        (['"x"', '"abc"'], True, True),
        (['"a,b"', '"abc"'], True, True),
        ([', ,"abc",,'], True, True),
        (['""', '"abc"'], True, True),
        (['"x"'], False, False),
        ([""], False, False),
        (["*"], True, True),
        ([" * "], True, True),
        (['"abc", *'], False, False),
        (["abc"], False, False),
        (['"abc'], False, False),
        (['"abc" x'], False, False),
        (['"abc""x"'], False, False),
        (['w/"abc"'], False, False),
        (['W/ "abc"'], False, False),
        (['"abc", "a b"'], False, False),
        (['"abc", "a\x7fb"'], False, False),
        (['"abc", "a\\"b"'], False, False),
        (['"abc", x'], False, False),
        (['"\x80\xff"', '"abc"'], True, True),
    ],
)
def test_etag_list_parsing(values, strong, weak):
    assert _matches_etag(values, ETAG, weak=False) is strong
    assert _matches_etag(values, ETAG, weak=True) is weak


def test_etag_list_length_is_capped():
    filler = " ," * 4000
    assert _matches_etag([filler + ETAG], ETAG, weak=False)
    assert not _matches_etag([filler * 2 + ETAG], ETAG, weak=False)
    assert not _matches_etag([" " * 9000 + "*"], ETAG, weak=True)


def _best_time(func, value):
    best = float("inf")
    for _ in range(3):
        started = time.perf_counter()
        func(value)
        best = min(best, time.perf_counter() - started)
    return best


@pytest.mark.parametrize("filler", [" ", "\t", " \t", " ,", 'W/"a" ,'])
def test_etag_list_parsing_scales_linearly(filler):
    # The scanner itself has no length cap, so 10x the input must cost about 10x the time.
    small = (filler * 20_000)[:20_000] + "x"
    large = (filler * 200_000)[:200_000] + "x"
    assert _etag_list(small) is None and _etag_list(large) is None
    assert _best_time(_etag_list, large) < 20 * _best_time(_etag_list, small) + 0.05


@pytest.mark.parametrize("filler", [" ", "\t", " \t", " ,"])
def test_long_invalid_etag_lists_are_fast(filler):
    value = (filler * 50_000)[:50_000] + "x"
    started = time.perf_counter()
    for weak in (False, True):
        assert not _matches_etag([value], ETAG, weak=weak)
        assert not _matches_etag([ETAG + value], ETAG, weak=weak)
    # Generous bound so a slow CI runner does not fail it; the work is a few milliseconds.
    assert time.perf_counter() - started < 5


def test_long_invalid_etag_header_is_fast(tmp_path):
    async def body(storage, client, clock):
        await storage.put("k1", DATA10)
        path = await download_path(storage, "k1")
        long_value = " " * 50_000 + "x"
        started = time.perf_counter()
        assert (await client.get(path, headers={"If-Match": long_value})).status_code == 412
        assert (await client.get(path, headers={"If-None-Match": long_value})).status_code == 200
        assert time.perf_counter() - started < 10

    scenario(tmp_path, body)


@pytest.mark.parametrize(
    ("header", "content_range", "expected"),
    [
        ("bytes=2-5", "bytes 2-5/10", DATA10[2:6]),
        ("bytes=2-", "bytes 2-9/10", DATA10[2:]),
        ("bytes=-3", "bytes 7-9/10", DATA10[7:]),
        ("bytes=0-0", "bytes 0-0/10", DATA10[:1]),
        ("bytes=9-9", "bytes 9-9/10", DATA10[9:]),
        ("bytes=5-100", "bytes 5-9/10", DATA10[5:]),
        ("bytes=-100", "bytes 0-9/10", DATA10),
        ("bytes=0-", "bytes 0-9/10", DATA10),
        ("Bytes=1-2", "bytes 1-2/10", DATA10[1:3]),
    ],
)
def test_single_range_gets_206(tmp_path, header, content_range, expected):
    async def body(storage, client, clock):
        await storage.put("k1", DATA10)
        resp = await client.get(await download_path(storage, "k1"), headers={"Range": header})
        assert resp.status_code == 206
        assert resp.content == expected
        assert resp.headers["content-range"] == content_range
        assert resp.headers["content-length"] == str(len(expected))
        assert resp.headers["etag"] == f'"{sha_b64(DATA10)}"'
        assert resp.headers["accept-ranges"] == "bytes"
        assert resp.headers["content-security-policy"] == "sandbox"
        assert_security_headers(resp)

    scenario(tmp_path, body)


@pytest.mark.parametrize(
    "header", ["bytes=10-", "bytes=10-20", "bytes=-0", "bytes=99999999999999999999-", "bytes=11-11"]
)
def test_unsatisfiable_range_is_416(tmp_path, header):
    async def body(storage, client, clock):
        await storage.put("k1", DATA10)
        resp = await client.get(await download_path(storage, "k1"), headers={"Range": header})
        assert resp.status_code == 416
        assert resp.headers["content-range"] == "bytes */10"
        assert_security_headers(resp)
        assert resp.content == b"" or len(resp.content) < 100

    scenario(tmp_path, body)


@pytest.mark.parametrize(
    "header",
    [
        "bytes=0-1,3-4",
        "bytes=0-1, 3-4",
        "items=0-1",
        "bytes=5-2",
        "bytes=abc",
        "bytes=-",
        "bytes=",
        "",
        "bytes 0-1",
        "bytes=0-1-2",
        "bytes=+1-2",
        "bytes=1-2 3",
        "bytes=" + "9" * 5000 + "-",
    ],
)
def test_multiple_unknown_or_malformed_ranges_mean_full_200(tmp_path, header):
    async def body(storage, client, clock):
        await storage.put("k1", DATA10)
        resp = await client.get(await download_path(storage, "k1"), headers={"Range": header})
        assert resp.status_code == 200
        assert resp.content == DATA10
        assert "content-range" not in resp.headers

    scenario(tmp_path, body)


def test_if_range(tmp_path):
    async def body(storage, client, clock):
        await storage.put("k1", DATA10)
        path = await download_path(storage, "k1")
        etag = (await client.get(path)).headers["etag"]
        resp = await client.get(path, headers={"Range": "bytes=2-3", "If-Range": etag})
        assert resp.status_code == 206 and resp.content == DATA10[2:4]
        for validator in ['"other"', "W/" + etag, "Wed, 21 Oct 2015 07:28:00 GMT", etag[1:-1], ""]:
            resp = await client.get(path, headers={"Range": "bytes=2-3", "If-Range": validator})
            assert resp.status_code == 200, validator
            assert resp.content == DATA10
        # If-Range without Range changes nothing.
        resp = await client.get(path, headers={"If-Range": etag})
        assert resp.status_code == 200
        # A mismatching If-Range with an unsatisfiable range is still a full 200.
        resp = await client.get(path, headers={"Range": "bytes=50-", "If-Range": '"other"'})
        assert resp.status_code == 200

    scenario(tmp_path, body)


def test_file_can_be_rebuilt_from_ranges(tmp_path):
    data = os.urandom(200_003)

    async def body(storage, client, clock):
        await storage.put("k1", data)
        path = await download_path(storage, "k1")
        etag = None
        rebuilt = b""
        step = 70_001
        while len(rebuilt) < len(data):
            headers = {"Range": f"bytes={len(rebuilt)}-{len(rebuilt) + step - 1}"}
            if etag:
                headers["If-Range"] = etag
            resp = await client.get(path, headers=headers)
            assert resp.status_code == 206
            etag = etag or resp.headers["etag"]
            assert resp.headers["etag"] == etag
            rebuilt += resp.content
        assert rebuilt == data
        assert hashlib.sha256(rebuilt).hexdigest() == hashlib.sha256(data).hexdigest()
        stored = await storage.stat("k1")
        assert etag == f'"{stored.sha256}"'
        # Resume from the middle with a suffix range too.
        resp = await client.get(path, headers={"Range": "bytes=-5000"})
        assert resp.content == data[-5000:]

    scenario(tmp_path, body)


def test_empty_file_downloads(tmp_path):
    async def body(storage, client, clock):
        await storage.put("empty", b"")
        path = await download_path(storage, "empty")
        resp = await client.get(path)
        assert resp.status_code == 200
        assert resp.content == b""
        assert resp.headers["content-length"] == "0"
        assert resp.headers["etag"] == f'"{sha_b64(b"")}"'
        head = await client.head(path)
        assert head.status_code == 200 and head.headers["content-length"] == "0"
        for header in ("bytes=0-0", "bytes=0-", "bytes=-1", "bytes=1-"):
            resp = await client.get(path, headers={"Range": header})
            assert resp.status_code == 416, header
            assert resp.headers["content-range"] == "bytes */0"

    scenario(tmp_path, body)


def test_empty_upload_is_not_possible_through_a_target(tmp_path):
    storage, _ = make_storage(tmp_path)

    async def main():
        with pytest.raises(ValueError):
            await storage.upload_target("k1", size=0, mime_type=MIME, expires_at=FAR)

    anyio.run(main)


def test_bad_download_tokens_and_missing_blobs_are_the_same_404(tmp_path):
    async def body(storage, client, clock):
        await storage.put("k1", b"data")
        good = await download_path(storage, "k1", expires_at=clock.now + 60)
        token = good.rsplit("/", 1)[1]
        upload_token = token_of((await target_for(storage, "k1", 4))["url"])
        responses = [
            await client.get(good[:-3] + "AAA"),
            await client.get(good + "x"),
            await client.get(good + "/"),
            await client.get(f"/files/d/{upload_token}"),  # an upload token on the download route
            await client.get("/files/d/garbage"),
            await client.get(await download_path(storage, "missing")),  # valid token, no blob
        ]
        clock.now += 61
        responses.append(await client.get(good))  # expired
        assert [r.status_code for r in responses] == [404] * len(responses)
        assert len({r.content for r in responses}) == 1
        for resp in responses:
            assert_security_headers(resp)
            assert "etag" not in resp.headers and "content-disposition" not in resp.headers
            assert token not in resp.text
        # The upload token must not have been usable as a download token, and vice versa.
        resp = await client.put(f"/files/u/{token}", content=b"data", headers={"Content-Type": MIME})
        assert resp.status_code == 404

    scenario(tmp_path, body)


def test_deleted_blob_is_404_after_a_valid_token(tmp_path):
    async def body(storage, client, clock):
        await storage.put("k1", b"data")
        path = await download_path(storage, "k1")
        assert (await client.get(path)).status_code == 200
        await storage.delete("k1")
        assert (await client.get(path)).status_code == 404

    scenario(tmp_path, body)


def test_symlinked_blob_is_not_served(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside secret")

    async def body(storage, client, clock):
        (tmp_path / "store" / "blobs" / "linked").symlink_to(outside)
        resp = await client.get(await download_path(storage, "linked"))
        assert resp.status_code == 404
        assert b"outside secret" not in resp.content
        # An upload through a token for that key does not write through the link either.
        resp, _ = await upload(client, storage, "linked", b"overwrite!!!")
        assert resp.status_code == 409
        assert outside.read_bytes() == b"outside secret"

    scenario(tmp_path, body)


def test_forged_download_payloads_are_404(tmp_path):
    async def body(storage, client, clock):
        await storage.put("k1", b"data")
        codec = StateCodec([KEY], clock=clock)
        payloads = [
            {"key": "../x", "name": "a", "mime_type": MIME},
            {"key": "k1", "name": 5, "mime_type": MIME},
            {"key": "k1", "name": "a", "mime_type": "text/html; charset=x"},
            {"key": "k1", "name": "a"},
            {"key": "k1", "name": "a", "mime_type": MIME, "extra": 1},
        ]
        for payload in payloads:
            token = codec.seal(DOWNLOAD_PURPOSE, payload, binding=DOWNLOAD_BINDING, expires_at=FAR)
            assert (await client.get(f"/files/d/{token}")).status_code == 404, payload

    scenario(tmp_path, body)


def test_delete_during_download_does_not_corrupt_or_shorten_it(tmp_path):
    data = os.urandom(400_000)

    async def body(storage, client, clock):
        await storage.put("k1", data)
        path = await download_path(storage, "k1")
        app = app_of(storage)
        sent = []
        deleted = []

        async def receive():
            await anyio.sleep_forever()

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and not deleted:
                deleted.append(True)
                await storage.delete("k1")  # the blob disappears after the first chunk
                await storage.delete_older_than(clock.now + 10**9)  # the sweep frees the name
                await storage.put("k1", b"replacement content")  # and a new one takes it

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("203.0.113.9", 1234),
            "server": ("files.example.com", 443),
        }
        await app(scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        assert start["status"] == 200
        received = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        assert received == data  # complete and unmixed
        assert len(received) == int(dict(start["headers"])[b"content-length"])

    scenario(tmp_path, body)


def test_download_closes_its_file_descriptor(tmp_path):
    data = os.urandom(50_000)

    def open_fds():
        return len(os.listdir("/dev/fd"))

    async def body(storage, client, clock):
        await storage.put("k1", data)
        path = await download_path(storage, "k1")
        before = open_fds()
        for _ in range(20):
            await client.get(path)
            await client.head(path)
            await client.get(path, headers={"Range": "bytes=10-20"})
            await client.get(path, headers={"Range": "bytes=999999-"})
        # A response that is abandoned part-way must release the file too.
        status, _, _ = await call_asgi(app_of(storage), "GET", path)
        assert status == 200
        assert open_fds() <= before + 1

    scenario(tmp_path, body)


NAMES = [
    "report.pdf",
    "my report (final).pdf",
    "../../etc/passwd",
    "..\\..\\windows\\system32\\cmd.exe",
    "a/b\\c.txt",
    'evil".pdf',
    'x"; filename="evil.exe',
    "x\r\nSet-Cookie: session=1\r\nX-Injected: yes",
    "tab\there\x00nul\x1b[31m\x7f.txt",
    "line sep para.txt",
    "한글 문서.pdf",
    "café \U0001f600.txt",
    "bad\ud800name.txt",
    "back;slash;semi,comma.txt",
    "100%25 '*'.txt",
    "..",
    ".",
    "",
    "/",
    "   ",
    "a" * 500 + ".txt",
    "‮gnp.exe",
]


@pytest.mark.parametrize("name", NAMES)
def test_content_disposition_cannot_be_broken_out_of(tmp_path, name):
    async def body(storage, client, clock):
        await storage.put("k1", b"data")
        resp = await client.get(await download_path(storage, "k1", name=name))
        assert resp.status_code == 200
        assert resp.content == b"data"
        value = resp.headers["content-disposition"]
        assert value.isascii() and value.isprintable()
        match = re.fullmatch(
            r"attachment; filename=\"([A-Za-z0-9._ -]+)\"; filename\*=UTF-8''([A-Za-z0-9!#$&+.^_`|~%-]+)",
            value,
        )
        assert match, value
        ascii_name, encoded = match.groups()
        assert len(ascii_name) <= 255 and ascii_name not in (".", "..")
        decoded = unquote(encoded)
        for bad in "/\\\r\n\x00\t":
            assert bad not in decoded
        assert not any(ord(c) < 32 or ord(c) == 127 for c in decoded)
        assert "Set-Cookie" not in resp.headers and "x-injected" not in resp.headers
        assert len(encoded) <= 1024
        assert_security_headers(resp)

    scenario(tmp_path, body)


def test_content_disposition_keeps_a_sensible_name(tmp_path):
    async def body(storage, client, clock):
        await storage.put("k1", b"data")
        for name, ascii_name, decoded in [
            ("report.pdf", "report.pdf", "report.pdf"),
            ("../../etc/passwd", "passwd", "passwd"),
            ("a\\b\\c.txt", "c.txt", "c.txt"),
            ("한글.pdf", "__.pdf", "한글.pdf"),
            ("..", "download", "download"),
            ("", "download", "download"),
        ]:
            resp = await client.get(await download_path(storage, "k1", name=name))
            value = resp.headers["content-disposition"]
            assert f'filename="{ascii_name}"' in value, (name, value)
            assert unquote(value.split("filename*=UTF-8''")[1]) == decoded

    scenario(tmp_path, body)


def test_no_redirects_for_trailing_slashes_or_duplicate_slashes(tmp_path):
    async def body(storage, client, clock):
        await storage.put("k1", b"data")
        path = await download_path(storage, "k1")
        for candidate in (path + "/", path.replace("/files/", "//files/"), "/files/d/", "/files/u/"):
            resp = await client.get(candidate)
            assert not 300 <= resp.status_code < 400, candidate
            assert "location" not in resp.headers

    scenario(tmp_path, body)


def test_tokens_are_not_logged(tmp_path, caplog):
    async def body(storage, client, clock):
        with caplog.at_level("DEBUG"):
            resp, target = await upload(client, storage, "k1", b"0123456789")
            path = await download_path(storage, "k1")
            await client.get(path)
            await client.get(path[:-2] + "AA")
            await client.put(route_path(target["url"]), content=b"0123456789", headers=target["headers"])
        assert token_of(target["url"]) not in our_log_text(caplog)
        assert path.rsplit("/", 1)[1] not in our_log_text(caplog)

    scenario(tmp_path, body)


def test_class_docstring_warns_about_access_logs():
    doc = LocalFileStorage.__doc__ or ""
    assert "access_log=False" in doc


# --- delete_older_than --------------------------------------------------------------

HEX_NAME = "0123456789abcdef0123456789abcdef"


def tmp_dir(tmp_path):
    return tmp_path / "store" / "tmp"


def test_delete_older_than_boundary_is_strict(tmp_path):
    async def body(storage, client, clock):
        clock.now = 1000.0
        await storage.put("a", b"x")
        assert await storage.delete_older_than(1000.0) == 0  # stored exactly at the cutoff: kept
        assert await storage.stat("a") is not None
        assert await storage.delete_older_than(999.999) == 0
        assert await storage.delete_older_than(1000.001) == 1
        assert await storage.stat("a") is None
        assert await storage.delete_older_than(1000.001) == 0

    scenario(tmp_path, body)


def test_a_deleted_key_stays_taken_until_the_sweep_removes_its_mark(tmp_path):
    async def body(storage, client, clock):
        clock.now = 1000.0
        await storage.put("a", b"x")
        clock.now = 2000.0
        await storage.delete("a")
        assert blob_names(tmp_path) == ["a"]  # the mark, aged from the delete
        assert await storage.delete_older_than(2000.0) == 0
        assert blob_names(tmp_path) == ["a"]
        assert await storage.delete_older_than(2000.001) == 0  # removed, but not counted as a file
        assert blob_names(tmp_path) == []
        await storage.put("a", b"y")
        assert await storage.read("a") == b"y"

    scenario(tmp_path, body)


def test_sweep_removes_only_an_old_mark_left_in_tmp(tmp_path):
    def mark(name, target, seconds):
        path = tmp_dir(tmp_path) / name
        path.symlink_to(target)
        ns = int(seconds * 1_000_000_000)
        os.utime(path, ns=(ns, ns), follow_symlinks=False)

    async def body(storage, client, clock):
        mark(HEX_NAME, ".deleted", 1000.0)  # old: its delete stopped long ago
        mark("e" * 32, ".deleted", 2000.0)  # fresh: a delete may still be moving it
        mark("f" * 32, "elsewhere", 1000.0)  # not ours
        assert await storage.delete_older_than(1500.0) == 0
        assert sorted(p.name for p in tmp_dir(tmp_path).iterdir()) == ["e" * 32, "f" * 32]

    scenario(tmp_path, body)


def test_stored_time_comes_from_the_injected_clock_for_put_and_http(tmp_path):
    async def body(storage, client, clock):
        clock.now = 2_000_000_000.0  # far from real time
        await storage.put("via-put", b"x")
        clock.now = 12_345.0  # and far in the other direction
        resp, _ = await upload(client, storage, "via-http", b"0123456789", expires_at=20_000.0)
        assert resp.status_code == 201
        blobs = tmp_path / "store" / "blobs"
        assert (blobs / "via-put").stat().st_mtime == 2_000_000_000.0
        assert (blobs / "via-http").stat().st_mtime == 12_345.0
        clock.now = 99_000_000_000.0  # the clock moving on changes nothing already stored
        assert await storage.delete_older_than(12_345.0) == 0
        assert await storage.delete_older_than(12_346.0) == 1
        assert await storage.stat("via-http") is None and await storage.stat("via-put") is not None
        assert await storage.delete_older_than(2_000_000_001.0) == 1
        assert blob_names(tmp_path) == []

    scenario(tmp_path, body)


def test_the_stored_time_is_visible_together_with_the_blob(tmp_path):
    async def body(storage, client, clock):
        clock.now = 7777.0
        stamps = []
        real_link = os.link

        def spy(src, dst, **kwargs):
            stamps.append(os.stat(src).st_mtime)  # the time is already set when the blob appears
            return real_link(src, dst, **kwargs)

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(os, "link", spy)
        try:
            await storage.put("a", b"x")
            resp, _ = await upload(client, storage, "b", b"0123456789")
        finally:
            monkeypatch.undo()
        assert resp.status_code == 201
        assert stamps == [7777.0, 7777.0]

    scenario(tmp_path, body)


def test_delete_older_than_rejects_a_bad_cutoff(tmp_path):
    storage, _ = make_storage(tmp_path)

    async def main():
        for bad in (float("nan"), float("inf"), float("-inf"), "1", None, True):
            with pytest.raises(ValueError):
                await storage.delete_older_than(bad)

    anyio.run(main)


def test_abandoned_temporary_files_are_removed_but_not_counted(tmp_path):
    async def body(storage, client, clock):
        crashed = tmp_dir(tmp_path) / HEX_NAME
        crashed.write_bytes(b"left behind by a crash")  # nobody holds a lock on it
        await storage.put("a", b"x")
        assert await storage.delete_older_than(clock.now + 10) == 1  # only the blob is counted
        assert not crashed.exists()
        assert stray_files(tmp_path) == []

    scenario(tmp_path, body)


def test_a_file_locked_by_another_process_survives_until_it_is_released(tmp_path):
    import fcntl

    async def body(storage, client, clock):
        other = tmp_dir(tmp_path) / ("f" * 32)  # another instance's running upload
        other.write_bytes(b"partial")
        holder = os.open(other, os.O_RDONLY)
        try:
            fcntl.flock(holder, fcntl.LOCK_EX)
            assert await storage.delete_older_than(clock.now + 10**9) == 0
            assert other.read_bytes() == b"partial"
        finally:
            os.close(holder)  # that process died: the lock goes with it
        assert await storage.delete_older_than(clock.now + 10**9) == 0
        assert not other.exists()

    scenario(tmp_path, body)


def test_an_active_slow_upload_survives_a_sweep_and_then_completes(tmp_path):
    async def body(storage, client, clock):
        target = await target_for(storage, "k1", 100)
        first_read = anyio.Event()
        resume = anyio.Event()
        step = {"n": 0}
        results = []

        async def receive():
            step["n"] += 1
            if step["n"] == 1:
                return {"type": "http.request", "body": b"a" * 50, "more_body": True}
            if step["n"] == 2:
                first_read.set()
                await resume.wait()
                return {"type": "http.request", "body": b"b" * 50, "more_body": False}
            await anyio.sleep_forever()

        async def run():
            results.append(
                await call_asgi(
                    app_of(storage),
                    "PUT",
                    route_path(target["url"]),
                    headers=[("content-type", MIME), ("content-length", "100")],
                    receive=receive,
                )
            )

        async with anyio.create_task_group() as tg:
            tg.start_soon(run)
            await first_read.wait()
            assert len(stray_files(tmp_path)) == 1  # the upload's temporary file
            assert await storage.delete_older_than(clock.now + 10**9) == 0
            assert len(stray_files(tmp_path)) == 1  # a sweep with any cutoff leaves it alone
            resume.set()
        assert results[0][0] == 201
        assert await storage.read("k1") == b"a" * 50 + b"b" * 50
        assert stray_files(tmp_path) == []

    scenario(tmp_path, body)


def test_a_sweep_during_temporary_file_creation_cannot_break_an_upload(tmp_path):
    """Whichever side wins the race for a new temporary file, the upload still succeeds."""

    async def body(storage, client, clock):
        stop = anyio.Event()
        sweeps = 0

        async def sweeper():
            nonlocal sweeps
            while not stop.is_set():
                await storage.delete_older_than(clock.now + 10**9)
                sweeps += 1
                await anyio.lowlevel.checkpoint()

        async with anyio.create_task_group() as tg:
            tg.start_soon(sweeper)
            for i in range(30):
                resp, _ = await upload(client, storage, f"k{i}", b"0123456789", expires_at=10**9)
                assert resp.status_code == 201, i
                await storage.put(f"p{i}", b"x")
            stop.set()
        assert sweeps > 0

    scenario(tmp_path, body)


def test_symlinks_directories_and_unknown_files_are_left_alone(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"not ours")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "inner").write_bytes(b"inner")

    async def body(storage, client, clock):
        blobs = tmp_path / "store" / "blobs"
        tmp = tmp_dir(tmp_path)
        (blobs / "linked").symlink_to(outside)
        (blobs / "linked_dir").symlink_to(outside_dir)
        (blobs / "dangling").symlink_to(tmp_path / "nowhere")
        (blobs / "has.dot").write_bytes(b"unknown name")
        (blobs / "subdir").mkdir()
        (blobs / "subdir" / "file").write_bytes(b"x")
        (blobs / ("k" * 129)).write_bytes(b"too long to be a key")
        (tmp / "notes.txt").write_bytes(b"unknown name")
        (tmp / HEX_NAME.upper()).write_bytes(b"upper-case is not our pattern")
        (tmp / ("a" * 32)).symlink_to(outside)  # right name, but a symlink
        (tmp / ("b" * 32)).mkdir()  # right name, but a directory
        (tmp / ("b" * 32) / "inner").write_bytes(b"x")
        await storage.put("real", b"x")
        before = sorted(p.name for p in blobs.iterdir()) + sorted(p.name for p in tmp.iterdir())
        assert await storage.delete_older_than(clock.now + 10**9) == 1  # only the real blob
        after = sorted(p.name for p in blobs.iterdir()) + sorted(p.name for p in tmp.iterdir())
        assert sorted(set(before) - set(after)) == ["real"]
        assert outside.read_bytes() == b"not ours"
        assert (outside_dir / "inner").read_bytes() == b"inner"
        assert (blobs / "subdir" / "file").exists() and (tmp / ("b" * 32) / "inner").exists()

    scenario(tmp_path, body)


def test_a_delete_during_a_download_does_not_break_the_download(tmp_path):
    data = os.urandom(400_000)

    async def body(storage, client, clock):
        await storage.put("k1", data)
        path = await download_path(storage, "k1")
        sent = []
        swept = []

        async def receive():
            await anyio.sleep_forever()

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and not swept:
                swept.append(await storage.delete_older_than(clock.now + 10**9))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("203.0.113.9", 1234),
            "server": ("files.example.com", 443),
        }
        await app_of(storage)(scope, receive, send)
        assert swept == [1]
        assert await storage.stat("k1") is None
        received = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        assert received == data

    scenario(tmp_path, body)


def test_one_failing_file_does_not_stop_the_sweep_and_is_reported_without_names(tmp_path, monkeypatch):
    async def body(storage, client, clock):
        for key in ("secretkey1", "secretkey2", "secretkey3"):
            await storage.put(key, b"x")
        (tmp_dir(tmp_path) / HEX_NAME).write_bytes(b"abandoned")
        real_unlink = os.unlink

        def flaky(path, *args, **kwargs):
            if str(path).endswith("secretkey2"):
                raise PermissionError(errno.EACCES, "denied", str(path))
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", flaky)
        with pytest.raises(OSError) as info:
            await storage.delete_older_than(clock.now + 10**9)
        text = f"{info.value} {info.value.__cause__} {info.value.__context__}"
        assert "secretkey" not in text and str(tmp_path) not in text
        monkeypatch.undo()
        assert blob_names(tmp_path) == ["secretkey2"]  # the others were removed
        assert not (tmp_dir(tmp_path) / HEX_NAME).exists()
        assert await storage.delete_older_than(clock.now + 10**9) == 1

    scenario(tmp_path, body)


def test_files_vanishing_during_the_scan_are_tolerated(tmp_path, monkeypatch):
    async def body(storage, client, clock):
        for key in ("a", "b", "c"):
            await storage.put(key, b"x")
        real_unlink = os.unlink

        def racing(path, *args, **kwargs):
            real_unlink(path, *args, **kwargs)
            if str(path).endswith("/b"):
                raise FileNotFoundError(errno.ENOENT, "gone")  # someone else removed it first
            return None

        monkeypatch.setattr(os, "unlink", racing)
        count = await storage.delete_older_than(clock.now + 10**9)
        monkeypatch.undo()
        assert count in (2, 3)  # only the files this call removed itself may be counted
        assert blob_names(tmp_path) == []

    scenario(tmp_path, body)


def test_a_sweep_frees_the_key_but_an_old_upload_token_cannot_reuse_it(tmp_path):
    async def body(storage, client, clock):
        clock.now = 10_000.0
        lifetime = 75 * 60  # the longest an upload URL lives
        target = await target_for(storage, "k1", 5, expires_at=clock.now + lifetime)
        resp = await client.put(route_path(target["url"]), content=b"12345", headers=target["headers"])
        assert resp.status_code == 201
        clock.now += 3 * 3600 + 1  # the server sweeps with a cutoff at least 3 hours in the past
        assert await storage.delete_older_than(clock.now - 3 * 3600) == 1
        assert await storage.stat("k1") is None  # the key is free again...
        resp = await client.put(route_path(target["url"]), content=b"12345", headers=target["headers"])
        assert resp.status_code == 404  # ...but the old token has expired and cannot write to it
        assert blob_names(tmp_path) == []

    scenario(tmp_path, body)
