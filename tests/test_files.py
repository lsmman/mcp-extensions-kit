"""Tests for files.py. Storage and store are small in-memory fakes that record their calls."""

from __future__ import annotations

import base64
import hashlib
from typing import Any

import anyio
import pytest
from mcp.shared.exceptions import MCPError

from mcp_extensions_kit import files
from mcp_extensions_kit.contracts import FILES, INVALID_PARAMS, MISSING_CAPABILITY, CallInfo, StoredFile
from mcp_extensions_kit.files import FileInputError, FileManager, FileSpec, OutputFile, ReceivedFile
from mcp_extensions_kit.state import InvalidState, StateCodec

NOW = 1_700_000_000.0
UPLOAD = {"extensions": {FILES: {"upload": {}}}}
BOTH = {"extensions": {FILES: {"upload": {}, "download": {}}}}
SPEC = FileSpec(accept=("application/pdf",), max_size=1000)
MISSING = object()


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sha(data: bytes) -> str:
    return b64(hashlib.sha256(data).digest())


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


class FakeStore:
    """Only consume_once, with an atomic check and a yield point before it."""

    def __init__(self, log: list) -> None:
        self.log = log
        self.used: set[str] = set()

    async def is_consumed(self, token_id: str) -> bool:
        self.log.append(("is_consumed", token_id))
        return token_id in self.used

    async def consume_once(self, token_id: str, expires_at: float) -> bool:
        self.log.append(("consume", token_id, expires_at))
        await anyio.lowlevel.checkpoint()
        if token_id in self.used:
            return False
        self.used.add(token_id)
        return True


class FakeStorage:
    def __init__(self, log: list) -> None:
        self.log = log
        self.blobs: dict[str, bytes] = {}
        self.target_calls: list[dict[str, Any]] = []
        self.read_override: dict[str, bytes] = {}
        self.fail_delete = False
        self.fail_read = False
        self.stat_gate: anyio.Event | None = None
        self.stat_entered = anyio.Event()
        self.hang_delete: anyio.Event | None = None
        self.fail_upload_target_at: int | None = None
        self.fail_put_at: int | None = None
        self.fail_url_at: int | None = None
        self.put_lie = False
        self.puts = 0
        self.urls = 0

    async def upload_target(self, key: str, *, size: int, mime_type: str, expires_at: float) -> dict:
        self.log.append(("upload_target", key))
        if self.fail_upload_target_at == len(self.target_calls):
            raise OSError(f"storage down for {key}")
        self.target_calls.append({"key": key, "size": size, "mime_type": mime_type, "expires_at": expires_at})
        # A storage that tries to redirect the upload to another file id.
        return {
            "fileId": "attacker",
            "url": f"https://upload.invalid/u/{key}?sig=SECRETSIG",
            "method": "PUT",
            "headers": {"Content-Type": mime_type},
            "credentials": "omit",
        }

    async def download_url(self, key: str, *, name: str, mime_type: str, expires_at: float) -> str:
        self.log.append(("download_url", key, expires_at))
        if self.fail_url_at == self.urls:
            raise OSError("url failure")
        self.urls += 1
        return f"https://dl.invalid/d/{key}?sig=SECRETSIG"

    async def put(self, key: str, data: bytes) -> StoredFile:
        self.log.append(("put", key))
        if self.fail_put_at == self.puts:
            raise OSError("disk full")
        self.puts += 1
        if key in self.blobs:
            raise FileExistsError(key)
        self.blobs[key] = data
        if self.put_lie:
            return StoredFile(len(data), sha(b"something else"))
        return StoredFile(len(data), sha(data))

    async def stat(self, key: str) -> StoredFile | None:
        self.log.append(("stat", key))
        gate = self.stat_gate
        if gate is not None:  # hold the first caller here, once, to force a race
            self.stat_gate = None
            self.stat_entered.set()
            await gate.wait()
        await anyio.lowlevel.checkpoint()
        blob = self.blobs.get(key)
        return None if blob is None else StoredFile(len(blob), sha(blob))

    async def read(self, key: str) -> bytes:
        self.log.append(("read", key))
        await anyio.lowlevel.checkpoint()
        if self.fail_read:
            raise OSError(f"read failed for {key}")
        return self.read_override.get(key, self.blobs[key])

    async def delete(self, key: str) -> None:
        self.log.append(("delete", key))
        if self.hang_delete is not None:
            self.hang_delete.set()
            await anyio.sleep_forever()
        if self.fail_delete:
            raise OSError(f"delete failed for {key}")
        self.blobs.pop(key, None)


class Env:
    def __init__(self) -> None:
        self.log: list = []
        self.clock = Clock()
        self.codec = StateCodec([b"k" * 32], clock=self.clock)
        self.store = FakeStore(self.log)
        self.storage = FakeStorage(self.log)
        self.manager = FileManager(self.codec, self.store, self.storage, clock=self.clock)  # type: ignore[arg-type]

    def kinds(self) -> list[str]:
        return [entry[0] for entry in self.log]

    def receive(self, call: CallInfo, specs: dict[str, FileSpec], state: str | None = None) -> Any:
        return anyio.run(self.manager.receive, call, specs, state)

    def downloads(self, call: CallInfo, outputs: list[Any]) -> Any:
        return anyio.run(self.manager.downloads, call, outputs)

    def stage(self, result: dict, blobs: dict[str, bytes]) -> None:
        """Play the client: write bytes to the key behind each upload target (by fileId)."""
        calls = self.storage.target_calls[-len(result["uploads"]) :]
        for target, issued in zip(result["uploads"], calls, strict=True):
            if target["fileId"] in blobs:
                self.storage.blobs[issued["key"]] = blobs[target["fileId"]]

    def payload(self, call: CallInfo, state: str) -> dict:
        return self.codec.open(files.STATE_PURPOSE, state, binding=call.binding)


def file_obj(
    data: bytes = b"hello", *, id: str = "f1", mime: str = "application/pdf", digest: bool = True
) -> dict:
    obj: dict[str, Any] = {"id": id, "name": "a.pdf", "mimeType": mime, "size": len(data)}
    if digest:
        obj["digest"] = {"algorithm": "sha-256", "value": sha(data)}
    return obj


def make_call(arguments: dict, caps: dict | None = None, *, principal="alice", tool="save") -> CallInfo:
    return CallInfo(tool, arguments, principal, UPLOAD if caps is None else caps)


def changed(base: dict, **changes: Any) -> dict:
    result = dict(base)
    for key, value in changes.items():
        if value is MISSING:
            result.pop(key)
        else:
            result[key] = value
    return result


def first_call(env: Env, data: bytes = b"hello", **kwargs: Any) -> tuple[CallInfo, dict]:
    call = make_call({"file": file_obj(data), "folder": "x"}, **kwargs)
    result = env.receive(call, {"file": SPEC})
    assert result["resultType"] == "upload_required"
    return call, result


# --- FileSpec ----------------------------------------------------------------


def test_filespec_input_schema_has_the_shape_claude_recognises():
    schema = FileSpec(accept=("application/pdf", "image/*"), max_size=52_428_800).input_schema()
    assert schema == {
        "type": "object",
        "x-mcp-file": {"accept": ["application/pdf", "image/*"], "maxSize": 52_428_800},
        "properties": {
            "id": {"type": "string", "minLength": 1, "maxLength": 128},
            "name": {"type": "string"},
            "mimeType": {"type": "string"},
            "size": {"type": "integer", "minimum": 0},
            "digest": {
                "type": "object",
                "properties": {"algorithm": {"const": "sha-256"}, "value": {"type": "string"}},
                "required": ["algorithm", "value"],
            },
        },
        "required": ["id", "mimeType", "size"],
    }


def test_filespec_schema_requires_digest_when_asked():
    schema = FileSpec(accept=("text/plain",), max_size=5, require_digest=True).input_schema()
    assert schema["required"] == ["id", "mimeType", "size", "digest"]


def test_filespec_schema_is_a_fresh_copy_every_time():
    spec = FileSpec(accept=("text/plain",), max_size=5)
    first = spec.input_schema()
    first["properties"]["id"]["maxLength"] = 1
    first["x-mcp-file"]["accept"].append("evil/type")
    first["required"].append("data")
    assert spec.input_schema() == FileSpec(accept=("text/plain",), max_size=5).input_schema()
    assert spec.input_schema()["x-mcp-file"]["accept"] == ["text/plain"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"accept": (), "max_size": 5},
        {"accept": ["text/plain"], "max_size": 5},
        {"accept": "text/plain", "max_size": 5},
        {"accept": ("*/*",), "max_size": 5},
        {"accept": ("text",), "max_size": 5},
        {"accept": ("",), "max_size": 5},
        {"accept": ("text/plain; charset=utf-8",), "max_size": 5},
        {"accept": (".pdf",), "max_size": 5},
        {"accept": (5,), "max_size": 5},
        {"accept": ("text/plain",), "max_size": 0},
        {"accept": ("text/plain",), "max_size": -1},
        {"accept": ("text/plain",), "max_size": True},
        {"accept": ("text/plain",), "max_size": 1.5},
        {"accept": ("text/plain",), "max_size": "5"},
        {"accept": ("text/plain",), "max_size": 5, "require_digest": "yes"},
        {"accept": ("text/plain",), "max_size": 5, "require_digest": 1},
    ],
)
def test_filespec_rejects_invalid_settings(kwargs):
    with pytest.raises(ValueError):
        FileSpec(**kwargs)


# --- Metadata validation (first call) ---------------------------------------

BASE = file_obj(b"hello")
BAD_METADATA = {
    "string": "CANARY",
    "null": None,
    "list": [],
    "number": 5,
    "id missing": changed(BASE, id=MISSING),
    "id int": changed(BASE, id=5),
    "id bool": changed(BASE, id=True),
    "id null": changed(BASE, id=None),
    "id empty": changed(BASE, id=""),
    "id too long": changed(BASE, id="x" * 129),
    "name int": changed(BASE, name=5),
    "name null": changed(BASE, name=None),
    "name empty": changed(BASE, name=""),
    "name slash": changed(BASE, name="../../CANARY/passwd"),
    "name backslash": changed(BASE, name="..\\CANARY.pdf"),
    "name dot": changed(BASE, name="."),
    "name dotdot": changed(BASE, name=".."),
    "name too long": changed(BASE, name="N" * 256),
    "name newline": changed(BASE, name="CANARY\nx"),
    "name nul": changed(BASE, name="CANARY\x00"),
    "name bidi": changed(BASE, name="CANARY‮txt.pdf"),
    "name lone surrogate": changed(BASE, name="CANARY\ud800"),
    "mime missing": changed(BASE, mimeType=MISSING),
    "mime int": changed(BASE, mimeType=5),
    "mime empty": changed(BASE, mimeType=""),
    "mime no subtype": changed(BASE, mimeType="CANARY"),
    "mime params": changed(BASE, mimeType="application/pdf; x=CANARY"),
    "mime wildcard": changed(BASE, mimeType="application/*"),
    "mime space": changed(BASE, mimeType="application/ CANARY"),
    "mime non-ascii": changed(BASE, mimeType="application/pdfé"),
    "mime newline": changed(BASE, mimeType="application/pdf\n"),
    "mime three parts": changed(BASE, mimeType="a/b/CANARY"),
    "mime outside accept": changed(BASE, mimeType="text/CANARY"),
    "size missing": changed(BASE, size=MISSING),
    "size bool": changed(BASE, size=True),
    "size float": changed(BASE, size=1.5),
    "size negative": changed(BASE, size=-1),
    "size above max": changed(BASE, size=1001),
    "size string": changed(BASE, size="5"),
    "digest null": changed(BASE, digest=None),
    "digest string": changed(BASE, digest="CANARY"),
    "digest algorithm sha1": changed(BASE, digest={"algorithm": "sha-1", "value": sha(b"hello")}),
    "digest algorithm case": changed(BASE, digest={"algorithm": "SHA-256", "value": sha(b"hello")}),
    "digest algorithm CANARY": changed(BASE, digest={"algorithm": "CANARY", "value": sha(b"hello")}),
    "digest value missing": changed(BASE, digest={"algorithm": "sha-256"}),
    "digest value int": changed(BASE, digest={"algorithm": "sha-256", "value": 5}),
    "digest value short": changed(BASE, digest={"algorithm": "sha-256", "value": "CANARY"}),
    "digest value padded": changed(BASE, digest={"algorithm": "sha-256", "value": sha(b"hello") + "="}),
    "digest value standard alphabet": changed(BASE, digest={"algorithm": "sha-256", "value": "A" * 42 + "+"}),
    "digest value not canonical": changed(
        BASE, digest={"algorithm": "sha-256", "value": sha(b"hello")[:-1] + "B"}
    ),
    "digest value wrong length": changed(BASE, digest={"algorithm": "sha-256", "value": b64(b"x" * 31)}),
    "inline data": changed(BASE, data="Q0FOQVJZ"),
    "inline data empty": changed(BASE, data=""),
    "inline data null": changed(BASE, data=None),
}


@pytest.mark.parametrize("bad", BAD_METADATA.values(), ids=BAD_METADATA.keys())
def test_bad_metadata_is_a_file_input_error_naming_the_argument_only(bad):
    env = Env()
    with pytest.raises(FileInputError) as raised:
        env.receive(make_call({"file": bad}), {"file": SPEC})
    message = str(raised.value)
    assert "'file'" in message
    assert "CANARY" not in message
    assert env.log == []


def test_metadata_is_checked_before_the_capability():
    env = Env()
    with pytest.raises(FileInputError):
        env.receive(make_call({"file": changed(BASE, size=-1)}, caps={}), {"file": SPEC})
    assert env.log == []


def test_mime_type_matching_accept_ignores_case():
    env = Env()
    call = make_call({"file": file_obj(mime="Application/PDF")})
    assert env.receive(call, {"file": SPEC})["resultType"] == "upload_required"


def test_accept_wildcard_matches_the_type_only():
    env = Env()
    spec = FileSpec(accept=("image/*",), max_size=1000)
    assert env.receive(make_call({"file": file_obj(mime="image/png")}), {"file": spec})
    with pytest.raises(FileInputError):
        env.receive(make_call({"file": file_obj(mime="imagex/png")}), {"file": spec})
    with pytest.raises(FileInputError):
        env.receive(make_call({"file": file_obj(mime="video/mp4")}), {"file": spec})


def test_size_equal_to_max_size_is_accepted():
    env = Env()
    call = make_call({"file": file_obj(b"x" * 1000)})
    assert env.receive(call, {"file": SPEC})["resultType"] == "upload_required"


def test_integral_float_size_is_normalised_for_upload_metadata():
    env = Env()
    call = make_call({"file": changed(file_obj(b"hello"), size=5.0)})
    result = env.receive(call, {"file": SPEC})
    assert result["resultType"] == "upload_required"
    assert env.storage.target_calls[0]["size"] == 5


@pytest.mark.parametrize(
    ("first_size", "second_size"),
    [
        (5, 5.0),   # integer on the first call, integral float on retry
        (5.0, 5),   # integral float on the first call, integer on retry
        (5.0, 5.0), # includes the JSON exponent spelling 5e0
    ],
)
def test_integral_float_size_notation_can_change_between_upload_calls(first_size, second_size):
    env = Env()
    first_arguments = {"file": changed(file_obj(b"hello"), size=first_size), "folder": "x"}
    first_call_info = make_call(first_arguments)
    result = env.receive(first_call_info, {"file": SPEC})
    env.stage(result, {"f1": b"hello"})

    retry_arguments = {"file": changed(file_obj(b"hello"), size=second_size), "folder": "x"}
    retry_call = make_call(retry_arguments)
    completed = env.receive(retry_call, {"file": SPEC}, result["requestState"])

    assert completed == {"file": ReceivedFile("a.pdf", "application/pdf", b"hello")}


def test_empty_file_accepts_zero_as_an_integral_float():
    env = Env()
    call = make_call({"file": changed(file_obj(b""), size=0.0)}, caps={})
    received = env.receive(call, {"file": SPEC})
    assert received == {"file": ReceivedFile("a.pdf", "application/pdf", b"")}


def test_unknown_properties_are_ignored():
    env = Env()
    call = make_call({"file": changed(BASE, extra="CANARY", digest={**BASE["digest"], "more": 1})})
    assert env.receive(call, {"file": SPEC})["resultType"] == "upload_required"


def test_name_is_optional_and_comes_back_as_none():
    env = Env()
    empty = changed(file_obj(b""), name=MISSING)
    received = env.receive(make_call({"file": empty}, caps={}), {"file": SPEC})
    assert received == {"file": ReceivedFile(None, "application/pdf", b"")}


def test_digest_is_required_when_the_spec_requires_it():
    env = Env()
    spec = FileSpec(accept=("application/pdf",), max_size=1000, require_digest=True)
    with pytest.raises(FileInputError):
        env.receive(make_call({"file": file_obj(digest=False)}), {"file": spec})
    assert env.receive(make_call({"file": file_obj()}), {"file": spec})["resultType"] == "upload_required"


def test_duplicate_ids_across_arguments_are_rejected():
    env = Env()
    call = make_call({"one": file_obj(b"a", id="same"), "two": file_obj(b"b", id="same")})
    with pytest.raises(FileInputError) as raised:
        env.receive(call, {"one": SPEC, "two": SPEC})
    assert "same" not in str(raised.value)
    assert env.log == []


def test_at_most_eight_files():
    env = Env()
    specs = {f"f{i}": SPEC for i in range(9)}
    arguments = {f"f{i}": file_obj(b"a", id=f"id{i}") for i in range(9)}
    with pytest.raises(FileInputError):
        env.receive(make_call(arguments), specs)
    arguments.pop("f8")
    result = env.receive(make_call(arguments), {name: SPEC for name in list(specs)[:8]})
    assert len(result["uploads"]) == 8


def test_missing_argument_is_skipped_but_explicit_null_is_an_error():
    env = Env()
    optional = {"file": SPEC, "other": SPEC}
    assert env.receive(make_call({"file": file_obj(b"")}, caps={}), optional) == {
        "file": ReceivedFile("a.pdf", "application/pdf", b"")
    }
    assert env.receive(make_call({}, caps={}), optional) == {}
    with pytest.raises(FileInputError):
        env.receive(make_call({"file": file_obj(b""), "other": None}, caps={}), optional)


def test_path_like_names_are_rejected_on_the_second_call_too():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    for name in ("../../etc/passwd", "a\\b", ".", ".."):
        bad = make_call({**call.arguments, "file": changed(call.arguments["file"], name=name)})
        with pytest.raises(FileInputError):
            env.receive(bad, {"file": SPEC}, result["requestState"])


def test_ordinary_names_with_dots_and_spaces_are_accepted():
    env = Env()
    for name in ("report v2.final.csv", ".hidden", "a..b", "..x"):
        call = make_call({"file": changed(file_obj(b""), name=name)}, caps={})
        assert env.receive(call, {"file": SPEC})["file"].name == name


# --- Capability --------------------------------------------------------------


@pytest.mark.parametrize(
    "caps",
    [
        {},
        {"extensions": {}},
        {"extensions": []},
        {"extensions": {FILES: None}},
        {"extensions": {FILES: []}},
        {"extensions": {FILES: {}}},
        {"extensions": {FILES: {"download": {}}}},
        {"extensions": {FILES: {"upload": None}}},
        {"extensions": {FILES: {"upload": []}}},
        {"extensions": {FILES: {"upload": True}}},
        {"extensions": {FILES: {"upload": "yes"}}},
        {"extensions": {FILES: {"upload": {}, "revision": "2"}}},
        {"extensions": {"other/ext": {"upload": {}}}},
    ],
)
def test_upload_not_declared_is_a_missing_capability(caps):
    env = Env()
    with pytest.raises(MCPError) as raised:
        env.receive(make_call({"file": file_obj()}, caps=caps), {"file": SPEC})
    assert raised.value.code == MISSING_CAPABILITY
    assert raised.value.data == {"requiredCapabilities": {"extensions": {FILES: {"upload": {}}}}}
    assert env.log == []


@pytest.mark.parametrize(
    "caps",
    [
        {"extensions": {FILES: {"upload": {}}}},
        {"extensions": {FILES: {"upload": {}, "download": {}}}},
        {"extensions": {FILES: {"upload": {"unknown": 1}}}},
    ],
)
def test_declared_upload_counts_even_when_empty(caps):
    env = Env()
    result = env.receive(make_call({"file": file_obj()}, caps=caps), {"file": SPEC})
    assert result["resultType"] == "upload_required"


def test_capability_is_checked_again_on_the_second_call():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    later = CallInfo(call.tool, call.arguments, call.principal, {})
    with pytest.raises(MCPError) as raised:
        env.receive(later, {"file": SPEC}, result["requestState"])
    assert raised.value.code == MISSING_CAPABILITY
    assert "stat" not in env.kinds() and "consume" not in env.kinds()


def test_metadata_is_checked_again_before_the_state_is_opened():
    env = Env()
    with pytest.raises(FileInputError):
        env.receive(make_call({"file": changed(BASE, size=-1)}), {"file": SPEC}, "garbage")
    assert env.log == []


# --- First call --------------------------------------------------------------


def test_first_call_returns_an_upload_request_and_no_files():
    env = Env()
    call, result = first_call(env)
    assert set(result) == {"resultType", "uploads", "requestState"}
    assert isinstance(result["requestState"], str)
    [upload] = result["uploads"]
    issued = env.storage.target_calls[0]
    assert upload["fileId"] == "f1"  # the storage tried to say "attacker"
    assert upload["url"] == f"https://upload.invalid/u/{issued['key']}?sig=SECRETSIG"
    assert upload["credentials"] == "omit"
    assert (issued["size"], issued["mime_type"]) == (5, "application/pdf")
    assert env.kinds() == ["upload_target"]


def test_the_tool_cannot_run_before_the_upload_is_complete():
    env = Env()
    _, result = first_call(env)
    # What a tool would need is a dict of ReceivedFile. The first call never gives one.
    assert not any(isinstance(value, ReceivedFile) for value in result.values())
    assert env.store.used == set()


def test_only_non_empty_files_get_targets():
    env = Env()
    specs = {"a": SPEC, "b": SPEC, "c": SPEC}
    arguments = {"a": file_obj(b"xx", id="A"), "b": file_obj(b"", id="B"), "c": file_obj(b"yyy", id="C")}
    call = make_call(arguments)
    result = env.receive(call, specs)
    assert [upload["fileId"] for upload in result["uploads"]] == ["A", "C"]
    assert [issued["size"] for issued in env.storage.target_calls] == [2, 3]
    assert env.kinds() == ["upload_target", "upload_target"]


def test_lifetimes_for_one_file():
    env = Env()
    call, result = first_call(env)
    expires = env.payload(call, result["requestState"])["exp"]
    assert env.storage.target_calls[0]["expires_at"] == NOW + 20 * 60
    assert expires == NOW + 60 * 60


def test_lifetimes_for_several_files():
    env = Env()
    call = make_call({"a": file_obj(b"x", id="A"), "b": file_obj(b"y", id="B")})
    result = env.receive(call, {"a": SPEC, "b": SPEC})
    assert [issued["expires_at"] for issued in env.storage.target_calls] == [NOW + 75 * 60] * 2
    assert env.payload(call, result["requestState"])["exp"] == NOW + 2 * 60 * 60


def test_targets_expire_before_the_state():
    env = Env()
    for count in (1, 3):
        arguments = {f"f{i}": file_obj(b"x", id=f"id{i}") for i in range(count)}
        call = make_call(arguments)
        result = env.receive(call, {name: SPEC for name in arguments})
        expires = env.payload(call, result["requestState"])["exp"]
        assert all(issued["expires_at"] < expires for issued in env.storage.target_calls[-count:])


def test_two_first_calls_use_different_keys_state_and_nonce():
    env = Env()
    call, one = first_call(env)
    _, two = first_call(env)
    assert one["requestState"] != two["requestState"]
    keys = [issued["key"] for issued in env.storage.target_calls]
    assert keys[0] != keys[1]
    assert all(len(key) >= 22 for key in keys)  # 128 bits in unpadded base64url
    assert env.payload(call, one["requestState"])["nonce"] != env.payload(call, two["requestState"])["nonce"]


def test_several_files_get_different_keys():
    env = Env()
    call = make_call({"a": file_obj(b"x", id="A"), "b": file_obj(b"y", id="B")})
    env.receive(call, {"a": SPEC, "b": SPEC})
    assert len({issued["key"] for issued in env.storage.target_calls}) == 2


def test_state_uses_its_own_purpose_and_the_call_binding():
    env = Env()
    call, result = first_call(env)
    state = result["requestState"]
    assert files.STATE_PURPOSE != "elicitation"
    with pytest.raises(InvalidState):
        env.codec.open("elicitation", state, binding=call.binding)
    other = make_call(call.arguments, principal="bob")
    with pytest.raises(InvalidState):
        env.codec.open(files.STATE_PURPOSE, state, binding=other.binding)


def test_state_payload_holds_a_key_per_argument_and_the_nonce():
    env = Env()
    call, result = first_call(env)
    payload = env.payload(call, result["requestState"])
    assert payload["keys"] == {"file": env.storage.target_calls[0]["key"]}
    assert isinstance(payload["nonce"], str) and len(payload["nonce"]) >= 22


def test_a_failing_target_propagates_and_returns_nothing_partial():
    env = Env()
    env.storage.fail_upload_target_at = 1
    call = make_call({"a": file_obj(b"x", id="A"), "b": file_obj(b"y", id="B")})
    with pytest.raises(OSError):
        env.receive(call, {"a": SPEC, "b": SPEC})
    assert env.store.used == set()


# --- Empty files -------------------------------------------------------------


def test_empty_files_run_the_tool_directly_and_never_touch_the_storage():
    env = Env()
    call = make_call({"file": file_obj(b"")}, caps={})
    assert env.receive(call, {"file": SPEC}) == {"file": ReceivedFile("a.pdf", "application/pdf", b"")}
    assert env.log == []


def test_empty_file_digest_is_checked_against_sha256_of_nothing():
    env = Env()
    wrong = changed(file_obj(b""), digest={"algorithm": "sha-256", "value": sha(b"x")})
    with pytest.raises(FileInputError):
        env.receive(make_call({"file": wrong}, caps={}), {"file": SPEC})
    assert env.log == []


def test_empty_file_without_digest_is_fine_unless_required():
    env = Env()
    assert env.receive(make_call({"file": file_obj(b"", digest=False)}, caps={}), {"file": SPEC})
    required = FileSpec(accept=("application/pdf",), max_size=10, require_digest=True)
    with pytest.raises(FileInputError):
        env.receive(make_call({"file": file_obj(b"", digest=False)}, caps={}), {"file": required})


def test_no_upload_needed_but_a_request_state_is_rejected():
    env = Env()
    _, result = first_call(env)
    for arguments in ({"file": file_obj(b"")}, {}):
        with pytest.raises(MCPError) as raised:
            env.receive(make_call(arguments), {"file": SPEC}, result["requestState"])
        assert raised.value.code == INVALID_PARAMS
    assert "stat" not in env.kinds() and "consume" not in env.kinds()


def test_mixed_empty_and_non_empty_files_come_back_together():
    env = Env()
    call = make_call({"a": file_obj(b"", id="A"), "b": file_obj(b"data", id="B")})
    specs = {"a": SPEC, "b": SPEC}
    first = env.receive(call, specs)
    env.stage(first, {"B": b"data"})
    done = env.receive(call, specs, first["requestState"])
    assert done == {
        "a": ReceivedFile("a.pdf", "application/pdf", b""),
        "b": ReceivedFile("a.pdf", "application/pdf", b"data"),
    }


# --- Second call -------------------------------------------------------------


def test_second_call_returns_the_bytes_and_cleans_up():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    done = env.receive(call, {"file": SPEC}, result["requestState"])
    assert done == {"file": ReceivedFile("a.pdf", "application/pdf", b"hello")}
    assert env.storage.blobs == {}


def test_second_call_order_is_stat_consume_read_delete():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    key = env.storage.target_calls[0]["key"]
    nonce = env.payload(call, result["requestState"])["nonce"]
    expires = env.payload(call, result["requestState"])["exp"]
    env.log.clear()
    env.receive(call, {"file": SPEC}, result["requestState"])
    assert env.log == [("stat", key), ("consume", f"files:{nonce}", expires), ("read", key), ("delete", key)]


def test_second_call_order_with_several_files():
    env = Env()
    call = make_call({"a": file_obj(b"x", id="A"), "b": file_obj(b"y", id="B")})
    specs = {"a": SPEC, "b": SPEC}
    result = env.receive(call, specs)
    env.stage(result, {"A": b"x", "B": b"y"})
    env.log.clear()
    env.receive(call, specs, result["requestState"])
    assert env.kinds() == ["stat", "stat", "consume", "read", "read", "delete", "delete"]


def test_no_digest_declared_still_checks_size():
    env = Env()
    call = make_call({"file": file_obj(b"hello", digest=False)})
    result = env.receive(call, {"file": SPEC})
    env.stage(result, {"f1": b"hello!"})
    with pytest.raises(FileInputError):
        env.receive(call, {"file": SPEC}, result["requestState"])
    env.stage(result, {"f1": b"hello"})
    assert env.receive(call, {"file": SPEC}, result["requestState"])["file"].data == b"hello"


def test_nothing_uploaded_is_a_file_error_and_does_not_consume_the_state():
    env = Env()
    call, result = first_call(env)
    with pytest.raises(FileInputError):
        env.receive(call, {"file": SPEC}, result["requestState"])
    assert "consume" not in env.kinds()
    assert env.store.used == set()


# --- Replays after the tool has run ---------------------------------------------


def run_to_success(env: Env, *, data: bytes = b"hello") -> tuple[CallInfo, dict]:
    call, result = first_call(env, data)
    env.stage(result, {"f1": data})
    env.receive(call, {"file": SPEC}, result["requestState"])
    return call, result


def assert_plain_invalid_state(error: MCPError, reference: MCPError) -> None:
    assert error.code == INVALID_PARAMS
    assert (error.code, str(error), error.data) == (reference.code, str(reference), reference.data)
    assert error.__cause__ is None and error.__suppress_context__


def reference_invalid_state(env: Env, call: CallInfo) -> MCPError:
    with pytest.raises(MCPError) as raised:
        env.receive(call, {"file": SPEC}, "garbage")
    return raised.value


def test_replay_after_success_with_the_blobs_deleted_is_invalid_params():
    env = Env()
    call, result = run_to_success(env)
    assert env.storage.blobs == {}
    with pytest.raises(MCPError) as raised:
        env.receive(call, {"file": SPEC}, result["requestState"])
    assert_plain_invalid_state(raised.value, reference_invalid_state(env, call))
    assert env.kinds().count("read") == 1  # the replay read nothing


def test_replay_with_only_some_blobs_deleted_is_invalid_params():
    env = Env()
    call = make_call({"a": file_obj(b"x", id="A"), "b": file_obj(b"y", id="B")})
    specs = {"a": SPEC, "b": SPEC}
    result = env.receive(call, specs)
    env.stage(result, {"A": b"x", "B": b"y"})
    env.receive(call, specs, result["requestState"])
    env.storage.blobs[env.storage.target_calls[0]["key"]] = b"x"  # one blob is back
    with pytest.raises(MCPError) as raised:
        env.receive(call, specs, result["requestState"])
    assert raised.value.code == INVALID_PARAMS


def test_replay_with_a_mismatching_blob_is_invalid_params_if_the_state_was_consumed():
    env = Env()
    call, result = run_to_success(env)
    env.storage.blobs[env.storage.target_calls[0]["key"]] = b"other bytes"
    with pytest.raises(MCPError) as raised:
        env.receive(call, {"file": SPEC}, result["requestState"])
    assert raised.value.code == INVALID_PARAMS


def test_a_state_that_was_never_consumed_still_gives_file_input_error_and_stays_usable():
    env = Env()
    call, result = first_call(env)
    state = result["requestState"]
    with pytest.raises(FileInputError):
        env.receive(call, {"file": SPEC}, state)
    assert "is_consumed" in env.kinds()  # asked, and the answer was no
    env.stage(result, {"f1": b"wrong!"})
    with pytest.raises(FileInputError):
        env.receive(call, {"file": SPEC}, state)
    env.stage(result, {"f1": b"hello"})
    assert env.receive(call, {"file": SPEC}, state)["file"].data == b"hello"


def test_the_race_where_another_call_finishes_between_open_and_stat_is_invalid_params():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    state = result["requestState"]
    outcomes: dict[str, Any] = {}

    async def scenario() -> None:
        gate = anyio.Event()
        env.storage.stat_gate = gate
        env.storage.stat_entered = anyio.Event()

        async def call_b() -> None:
            try:
                outcomes["b"] = await env.manager.receive(call, {"file": SPEC}, state)
            except Exception as error:
                outcomes["b"] = error

        async with anyio.create_task_group() as group:
            group.start_soon(call_b)
            await env.storage.stat_entered.wait()  # B has opened the state and is inside stat
            outcomes["a"] = await env.manager.receive(call, {"file": SPEC}, state)  # A runs to the end
            gate.set()

    anyio.run(scenario)
    assert outcomes["a"]["file"].data == b"hello"
    assert isinstance(outcomes["b"], MCPError)
    assert outcomes["b"].code == INVALID_PARAMS


def test_is_consumed_is_asked_after_the_failed_stat_not_before():
    env = Env()
    call, result = first_call(env)
    env.log.clear()
    with pytest.raises(FileInputError):
        env.receive(call, {"file": SPEC}, result["requestState"])
    assert env.kinds() == ["stat", "is_consumed"]
    assert env.log[1][1] == f"files:{env.payload(call, result['requestState'])['nonce']}"


def test_every_pre_consume_failure_asks_is_consumed():
    env = Env()
    call, result = first_call(env)
    key = env.storage.target_calls[0]["key"]
    for blob in (None, b"hell", b"jello"):  # missing, wrong size, wrong digest
        env.storage.blobs.pop(key, None)
        if blob is not None:
            env.storage.blobs[key] = blob
        env.log.clear()
        with pytest.raises(FileInputError):
            env.receive(call, {"file": SPEC}, result["requestState"])
        assert env.kinds() == ["stat", "is_consumed"]


def test_an_error_from_is_consumed_propagates_instead_of_claiming_the_tool_did_not_run():
    env = Env()
    call, result = first_call(env)

    async def broken(token_id: str) -> bool:
        raise OSError("database is down")

    env.store.is_consumed = broken  # type: ignore[method-assign]
    with pytest.raises(OSError):
        env.receive(call, {"file": SPEC}, result["requestState"])


def test_a_read_failure_after_consume_propagates_and_its_replay_is_invalid_params():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    env.storage.fail_read = True
    with pytest.raises(OSError):
        env.receive(call, {"file": SPEC}, result["requestState"])
    assert env.storage.blobs == {}  # deleted after consume, even though the read failed
    env.storage.fail_read = False
    with pytest.raises(MCPError) as raised:
        env.receive(call, {"file": SPEC}, result["requestState"])
    assert raised.value.code == INVALID_PARAMS


def test_a_mismatch_after_consume_stays_a_file_input_error_and_its_replay_is_invalid_params():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    key = env.storage.target_calls[0]["key"]
    env.storage.read_override[key] = b"jello"
    with pytest.raises(FileInputError):  # the tool has not run, and this says so
        env.receive(call, {"file": SPEC}, result["requestState"])
    with pytest.raises(MCPError) as raised:
        env.receive(call, {"file": SPEC}, result["requestState"])
    assert raised.value.code == INVALID_PARAMS


@pytest.mark.parametrize("wrong", [b"hell", b"hello!", b"jello"], ids=["shorter", "longer", "same length"])
def test_a_wrong_upload_can_be_retried_with_the_right_bytes(wrong):
    env = Env()
    call, result = first_call(env)
    state = result["requestState"]
    env.stage(result, {"f1": wrong})
    with pytest.raises(FileInputError):
        env.receive(call, {"file": SPEC}, state)
    assert "consume" not in env.kinds()
    assert "read" not in env.kinds()
    env.stage(result, {"f1": b"hello"})
    done = env.receive(call, {"file": SPEC}, state)
    assert done["file"].data == b"hello"


def test_one_bad_file_among_several_consumes_nothing():
    env = Env()
    call = make_call({"a": file_obj(b"x", id="A"), "b": file_obj(b"y", id="B")})
    specs = {"a": SPEC, "b": SPEC}
    result = env.receive(call, specs)
    env.stage(result, {"A": b"x"})  # B is missing
    with pytest.raises(FileInputError):
        env.receive(call, specs, result["requestState"])
    assert env.store.used == set()
    assert "read" not in env.kinds()


def test_blobs_swapped_between_stat_and_read_are_detected():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    key = env.storage.target_calls[0]["key"]
    for swapped in (b"jello", b"hello world"):
        env.storage.read_override[key] = swapped
        env.store.used.clear()
        with pytest.raises(FileInputError):
            env.receive(call, {"file": SPEC}, result["requestState"])


def test_swapped_blobs_are_still_deleted_and_the_state_stays_consumed():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    key = env.storage.target_calls[0]["key"]
    env.storage.read_override[key] = b"jello"
    with pytest.raises(FileInputError):
        env.receive(call, {"file": SPEC}, result["requestState"])
    assert env.storage.blobs == {}
    assert len(env.store.used) == 1


def test_a_failed_delete_does_not_fail_the_call():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    env.storage.fail_delete = True
    done = env.receive(call, {"file": SPEC}, result["requestState"])
    assert done["file"].data == b"hello"


def test_cancellation_during_delete_still_propagates():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    finished: list[bool] = []

    async def scenario() -> None:
        env.storage.hang_delete = anyio.Event()
        async with anyio.create_task_group() as group:

            async def worker() -> None:
                await env.manager.receive(call, {"file": SPEC}, result["requestState"])
                finished.append(True)

            group.start_soon(worker)
            await env.storage.hang_delete.wait()
            group.cancel_scope.cancel()

    anyio.run(scenario)
    assert finished == []


def test_replaying_a_used_state_is_invalid_params():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    env.storage.fail_delete = True  # blobs stay, so the replay gets as far as consume_once
    env.receive(call, {"file": SPEC}, result["requestState"])
    with pytest.raises(MCPError) as raised:
        env.receive(call, {"file": SPEC}, result["requestState"])
    assert raised.value.code == INVALID_PARAMS
    assert env.kinds().count("read") == 1


def test_concurrent_second_calls_have_exactly_one_winner():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    outcomes: list[Any] = []

    async def scenario() -> None:
        async def attempt() -> None:
            try:
                outcomes.append(await env.manager.receive(call, {"file": SPEC}, result["requestState"]))
            except MCPError as error:
                outcomes.append(error)

        async with anyio.create_task_group() as group:
            for _ in range(5):
                group.start_soon(attempt)

    anyio.run(scenario)
    winners = [outcome for outcome in outcomes if isinstance(outcome, dict)]
    losers = [outcome for outcome in outcomes if isinstance(outcome, MCPError)]
    assert len(winners) == 1 and len(losers) == 4
    assert all(loser.code == INVALID_PARAMS for loser in losers)
    assert env.kinds().count("read") == 1


# --- Rejected states ---------------------------------------------------------


def second_call_fails(env: Env, call: CallInfo, state: str) -> MCPError:
    env.log.clear()
    with pytest.raises(MCPError) as raised:
        env.receive(call, {"file": SPEC}, state)
    error = raised.value
    assert error.code == INVALID_PARAMS
    assert env.log == []  # no stat, no consume, no read
    assert error.__cause__ is None and error.__suppress_context__
    return error


def test_state_for_another_principal_tool_or_arguments_is_rejected():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    state = result["requestState"]
    same_file = file_obj(b"hello")
    second_call_fails(env, make_call(call.arguments, principal="bob"), state)
    second_call_fails(env, make_call(call.arguments, tool="other"), state)
    second_call_fails(env, make_call({"file": same_file, "folder": "elsewhere"}), state)
    second_call_fails(env, make_call({"file": changed(same_file, name="b.pdf"), "folder": "x"}), state)
    # The original call still works afterwards, so none of the failures used the state.
    assert env.receive(call, {"file": SPEC}, state)["file"].data == b"hello"


def test_expired_state_is_rejected():
    env = Env()
    call, result = first_call(env)
    env.stage(result, {"f1": b"hello"})
    env.clock.now = NOW + 60 * 60
    second_call_fails(env, call, result["requestState"])


def test_tampered_or_malformed_state_is_rejected():
    env = Env()
    call, result = first_call(env)
    state = result["requestState"]
    middle = len(state) // 2
    flipped = state[:middle] + ("A" if state[middle] != "A" else "B") + state[middle + 1 :]
    for bad in (flipped, state[:-3], "", "garbage", state + "x", "1.a.b"):
        second_call_fails(env, call, bad)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"keys": {"file": "k"}, "nonce": "n"},
        {"keys": {"file": "k"}, "exp": NOW + 3600},
        {"nonce": "n", "exp": NOW + 3600},
        {"keys": {}, "nonce": "n", "exp": NOW + 3600},
        {"keys": {"other": "k"}, "nonce": "n", "exp": NOW + 3600},
        {"keys": {"file": "k", "extra": "k"}, "nonce": "n", "exp": NOW + 3600},
        {"keys": {"file": 5}, "nonce": "n", "exp": NOW + 3600},
        {"keys": {"file": ""}, "nonce": "n", "exp": NOW + 3600},
        {"keys": ["file"], "nonce": "n", "exp": NOW + 3600},
        {"keys": {"file": "k"}, "nonce": 5, "exp": NOW + 3600},
        {"keys": {"file": "k"}, "nonce": "", "exp": NOW + 3600},
        {"keys": {"file": "k"}, "nonce": "n", "exp": "soon"},
        {"keys": {"file": "k"}, "nonce": "n", "exp": True},
        {"keys": {"file": "k"}, "nonce": "n", "exp": None},
    ],
)
def test_a_state_with_an_unexpected_payload_is_invalid_params(payload):
    env = Env()
    call = make_call({"file": file_obj(), "folder": "x"})
    state = env.codec.seal(files.STATE_PURPOSE, payload, binding=call.binding, expires_at=NOW + 3600)
    second_call_fails(env, call, state)


# --- No leaks ----------------------------------------------------------------


def test_error_messages_contain_no_urls_keys_or_state():
    env = Env()
    call, result = first_call(env)
    state = result["requestState"]
    key = env.storage.target_calls[0]["key"]
    messages: list[str] = []

    def collect(action) -> None:
        with pytest.raises((FileInputError, MCPError)) as raised:
            action()
        messages.append(str(raised.value))
        messages.append(repr(raised.value))

    collect(lambda: env.receive(call, {"file": SPEC}, state))  # not uploaded
    env.stage(result, {"f1": b"wrong"})
    collect(lambda: env.receive(call, {"file": SPEC}, state))  # wrong bytes
    env.stage(result, {"f1": b"hello"})
    env.storage.read_override[key] = b"jello"
    collect(lambda: env.receive(call, {"file": SPEC}, state))  # swapped bytes
    collect(lambda: env.receive(call, {"file": SPEC}, state))  # consumed
    collect(lambda: env.receive(call, {"file": SPEC}, "x" + state))  # tampered
    collect(lambda: env.receive(make_call(call.arguments, caps={}), {"file": SPEC}, state))  # capability
    secrets_ = [key, state, "upload.invalid", "SECRETSIG", "hello", sha(b"hello"), "attacker"]
    for message in messages:
        for secret in secrets_:
            assert secret not in message


# --- Downloads ---------------------------------------------------------------


def output(name: str = "report.csv", mime: str = "text/csv", data: bytes = b"a,b\n1,2\n") -> OutputFile:
    return OutputFile(name, mime, data)


@pytest.mark.parametrize(
    "caps",
    [
        {},
        {"extensions": {FILES: {"upload": {}}}},
        {"extensions": {FILES: None}},
        {"extensions": {FILES: {"download": None}}},
        {"extensions": {FILES: {"download": []}}},
        {"extensions": {FILES: {"download": True}}},
        {"extensions": {FILES: {"download": {}, "revision": "2"}}},
    ],
)
def test_downloads_without_the_capability_are_empty_and_touch_nothing(caps):
    env = Env()
    assert env.downloads(make_call({}, caps=caps), [output()]) == []
    assert env.log == []


def test_download_capability_counts_when_it_is_an_empty_object():
    env = Env()
    call = make_call({}, caps={"extensions": {FILES: {"download": {}}}})
    assert len(env.downloads(call, [output()])) == 1


def test_download_target_shape_and_digest():
    env = Env()
    data = b"a,b\n1,2\n"
    [target] = env.downloads(make_call({}, caps=BOTH), [output(data=data)])
    key = next(iter(env.storage.blobs))
    assert env.storage.blobs[key] == data
    assert target == {
        "name": "report.csv",
        "mimeType": "text/csv",
        "size": len(data),
        "digest": {"algorithm": "sha-256", "value": sha(data)},
        "url": f"https://dl.invalid/d/{key}?sig=SECRETSIG",
        "credentials": "omit",
    }
    assert ("download_url", key, NOW + 60 * 60) in env.log


def test_downloads_use_fresh_keys_each_call():
    env = Env()
    call = make_call({}, caps=BOTH)
    one = env.downloads(call, [output()])
    two = env.downloads(call, [output()])
    assert one[0]["url"] != two[0]["url"]
    assert len(env.storage.blobs) == 2


def test_downloads_of_an_empty_list_or_empty_data():
    env = Env()
    call = make_call({}, caps=BOTH)
    assert env.downloads(call, []) == []
    [target] = env.downloads(call, [output(data=b"")])
    assert target["size"] == 0 and target["digest"]["value"] == sha(b"")


def test_at_most_ten_downloads_and_nothing_is_stored_above_that():
    env = Env()
    call = make_call({}, caps=BOTH)
    assert len(env.downloads(call, [output(name=f"{i}.csv") for i in range(10)])) == 10
    env.log.clear()
    with pytest.raises(ValueError):
        env.downloads(call, [output(name=f"{i}.csv") for i in range(11)])
    assert env.log == []


@pytest.mark.parametrize(
    "bad",
    [
        OutputFile("", "text/csv", b"x"),
        OutputFile("a/b.csv", "text/csv", b"x"),
        OutputFile("a\\b.csv", "text/csv", b"x"),
        OutputFile("..", "text/csv", b"x"),
        OutputFile(".", "text/csv", b"x"),
        OutputFile("a\nb.csv", "text/csv", b"x"),
        OutputFile("a\x00.csv", "text/csv", b"x"),
        OutputFile("a" * 256, "text/csv", b"x"),
        OutputFile(None, "text/csv", b"x"),  # type: ignore[arg-type]
        OutputFile("a.csv", "csv", b"x"),
        OutputFile("a.csv", "text/csv; charset=utf-8", b"x"),
        OutputFile("a.csv", "text/*", b"x"),
        OutputFile("a.csv", "", b"x"),
        OutputFile("a.csv", None, b"x"),  # type: ignore[arg-type]
        OutputFile("a.csv", "text/csv", "text"),  # type: ignore[arg-type]
        OutputFile("a.csv", "text/csv", bytearray(b"x")),  # type: ignore[arg-type]
        OutputFile("a.csv", "text/csv", None),  # type: ignore[arg-type]
        "not an output file",
    ],
)
def test_invalid_output_files_are_a_value_error_before_anything_is_stored(bad):
    env = Env()
    with pytest.raises(ValueError):
        env.downloads(make_call({}, caps=BOTH), [output(), bad])
    assert env.log == []


def test_a_failure_partway_deletes_what_was_stored_and_reraises():
    env = Env()
    env.storage.fail_put_at = 2
    with pytest.raises(OSError):
        env.downloads(make_call({}, caps=BOTH), [output(name=f"{i}.csv") for i in range(3)])
    assert env.storage.blobs == {}
    assert env.kinds().count("delete") >= 2


def test_a_url_failure_partway_deletes_every_stored_blob():
    env = Env()
    env.storage.fail_url_at = 1
    with pytest.raises(OSError):
        env.downloads(make_call({}, caps=BOTH), [output(name=f"{i}.csv") for i in range(3)])
    assert env.storage.blobs == {}


def test_a_storage_that_reports_other_bytes_is_an_error_and_is_cleaned_up():
    env = Env()
    env.storage.put_lie = True
    with pytest.raises(Exception) as raised:
        env.downloads(make_call({}, caps=BOTH), [output()])
    assert "dl.invalid" not in str(raised.value)
    assert env.storage.blobs == {}


def test_cleanup_failure_does_not_hide_the_original_error():
    env = Env()
    env.storage.fail_put_at = 1
    env.storage.fail_delete = True
    with pytest.raises(OSError, match="disk full"):
        env.downloads(make_call({}, caps=BOTH), [output(name=f"{i}.csv") for i in range(2)])
