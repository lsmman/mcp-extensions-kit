import base64
import traceback
from dataclasses import replace

import pytest

from mcp_extensions_kit import state as state_module
from mcp_extensions_kit.contracts import Binding
from mcp_extensions_kit.state import InvalidState, StateCodec, StateTooLarge

KEY_A = bytes(range(32))
KEY_B = bytes(range(100, 132))
KEY_C = bytes(range(200, 232))
BINDING = Binding("alice", "tools/call", "echo", "d" * 64)
PURPOSE = "elicitation"
FAR_FUTURE = 10_000.0
SECRET = "very-secret-payload-value-48151623"


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make(keys=(KEY_A,), now: float = 1000.0) -> tuple[StateCodec, Clock]:
    clock = Clock(now)
    return StateCodec(list(keys), clock=clock), clock


def seal(codec: StateCodec, payload=None, *, purpose=PURPOSE, binding=BINDING, expires_at=FAR_FUTURE) -> str:
    return codec.seal(
        purpose, {"a": 1} if payload is None else payload, binding=binding, expires_at=expires_at
    )


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def assert_rejected(codec: StateCodec, token, *, purpose=PURPOSE, binding=BINDING) -> InvalidState:
    with pytest.raises(InvalidState) as info:
        codec.open(purpose, token, binding=binding)
    assert type(info.value) is InvalidState
    return info.value


# --- Round trip -------------------------------------------------------------


def test_round_trip_returns_the_same_payload():
    codec, _ = make()
    payload = {"n": 1, "f": 1.5, "s": "text", "none": None, "t": True, "l": [1, [2], {"x": None}], "d": {}}
    assert codec.open(PURPOSE, seal(codec, payload), binding=BINDING) == payload


def test_round_trip_keeps_unicode_and_empty_payload():
    codec, _ = make()
    for payload in ({}, {"name": '한국어 ☃ \U0001f600 \x00 "quote"'}):
        assert codec.open(PURPOSE, seal(codec, payload), binding=BINDING) == payload


def test_payload_keys_cannot_collide_with_internal_fields():
    codec, clock = make()
    payload = {"exp": 1, "expires_at": 1, "payload": {"inner": 1}, "v": 9, "kid": "x", "purpose": "other"}
    token = seal(codec, payload, expires_at=2000.0)
    assert codec.open(PURPOSE, token, binding=BINDING) == payload
    clock.now = 2000.0  # the caller's "exp": 1 must not decide the expiry
    assert_rejected(codec, token)


def test_token_is_url_safe_ascii_below_the_limit():
    codec, _ = make()
    token = seal(codec)
    assert token.isascii()
    assert all(c.isalnum() or c in "-_." for c in token)
    assert len(token) < 32_000


def test_token_does_not_contain_the_key_or_the_payload():
    codec, _ = make()
    token = seal(codec, {"secret": SECRET})
    assert SECRET not in token
    assert KEY_A.hex() not in token
    assert b64(KEY_A) not in token


def test_fresh_token_each_time_for_identical_input():
    codec, _ = make()
    tokens = {seal(codec) for _ in range(20)}
    assert len(tokens) == 20
    for token in tokens:
        assert codec.open(PURPOSE, token, binding=BINDING) == {"a": 1}


# --- Binding and purpose ----------------------------------------------------


@pytest.mark.parametrize("field", ["principal", "method", "target", "arguments_digest"])
def test_each_binding_field_mismatch_is_rejected_on_its_own(field):
    codec, _ = make()
    token = seal(codec)
    assert_rejected(codec, token, binding=replace(BINDING, **{field: getattr(BINDING, field) + "x"}))
    assert codec.open(PURPOSE, token, binding=BINDING) == {"a": 1}


def test_purpose_mismatch_is_rejected():
    codec, _ = make()
    token = seal(codec)
    assert_rejected(codec, token, purpose="upload")
    assert_rejected(codec, token, purpose=PURPOSE + "x")
    assert_rejected(codec, token, purpose="")


FIELDS = ["purpose", "principal", "method", "target", "arguments_digest"]


def _with(base: dict[str, str], **changes: str) -> dict[str, str]:
    return {**base, **changes}


@pytest.mark.parametrize("joiner", ["", "|", ":", ",", '"', "\x00", "\n", "/", "\\"])
@pytest.mark.parametrize("index", range(4))
def test_shifting_characters_between_adjacent_fields_is_rejected(index, joiner):
    codec, _ = make()
    left, right = FIELDS[index], FIELDS[index + 1]
    base = dict.fromkeys(FIELDS, "x")
    sealed = _with(base, **{left: "ab" + joiner, right: "cd"})
    # Same concatenation of the two fields, with the boundary moved.
    for shifted in (("ab", joiner + "cd"), ("a", "b" + joiner + "cd"), ("ab" + joiner + "c", "d")):
        opened = _with(base, **{left: shifted[0], right: shifted[1]})
        if opened == sealed:  # an empty joiner makes the first shift a no-op
            continue
        token = codec.seal(
            sealed["purpose"],
            {"a": 1},
            binding=Binding(
                sealed["principal"], sealed["method"], sealed["target"], sealed["arguments_digest"]
            ),
            expires_at=FAR_FUTURE,
        )
        assert_rejected(
            codec,
            token,
            purpose=opened["purpose"],
            binding=Binding(
                opened["principal"], opened["method"], opened["target"], opened["arguments_digest"]
            ),
        )


def test_moving_a_value_to_a_different_field_is_rejected():
    codec, _ = make()
    token = codec.seal(PURPOSE, {"a": 1}, binding=Binding("p", "m", "", "d"), expires_at=FAR_FUTURE)
    assert_rejected(codec, token, binding=Binding("p", "m", "d", ""))
    assert_rejected(codec, token, binding=Binding("p", "", "m", "d"))


# --- Expiry -----------------------------------------------------------------


def test_expiry_boundary_is_exclusive():
    codec, clock = make(now=500.0)
    token = seal(codec, expires_at=600.0)
    for now in (0.0, 599.0, 599.999999):
        clock.now = now
        assert codec.open(PURPOSE, token, binding=BINDING) == {"a": 1}
    for now in (600.0, 600.000001, 10_000.0):
        clock.now = now
        assert_rejected(codec, token)


def test_integer_and_fractional_expiry_both_work():
    codec, clock = make(now=0.0)
    assert codec.open(PURPOSE, seal(codec, expires_at=5), binding=BINDING) == {"a": 1}
    token = seal(codec, expires_at=5.5)
    clock.now = 5.5
    assert_rejected(codec, token)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "100", None, True])
def test_seal_rejects_a_non_finite_or_non_numeric_expiry(bad):
    codec, _ = make()
    with pytest.raises(ValueError) as info:
        seal(codec, expires_at=bad)
    assert SECRET not in str(info.value)


def test_seal_rejects_a_payload_that_is_not_a_json_object():
    codec, _ = make()
    for bad in ([1], "text", None, {"x": float("nan")}, {"x": object()}, {1: "non-string key"}):
        with pytest.raises((ValueError, TypeError)):
            codec.seal(PURPOSE, bad, binding=BINDING, expires_at=FAR_FUTURE)


# --- Size limit -------------------------------------------------------------


def test_seal_raises_typed_size_error_at_the_limit_without_leaking():
    codec, _ = make()
    big = {"blob": SECRET * 4000}
    with pytest.raises(StateTooLarge) as info:
        seal(codec, big)
    assert isinstance(info.value, ValueError)
    assert str(info.value) == "state is too large"
    assert SECRET not in str(info.value)


def test_largest_sealable_token_is_below_32000_and_opens():
    codec, _ = make()

    def attempt(size: int) -> str | None:
        try:
            return seal(codec, {"b": "x" * size})
        except ValueError:
            return None

    low, high = 0, 40_000  # attempt(low) succeeds, attempt(high) fails
    assert attempt(low) is not None and attempt(high) is None
    while high - low > 1:
        mid = (low + high) // 2
        low, high = (mid, high) if attempt(mid) is not None else (low, mid)
    token = attempt(low)
    assert token is not None and 31_000 < len(token) < 32_000
    assert codec.open(PURPOSE, token, binding=BINDING) == {"b": "x" * low}
    assert attempt(high) is None


def test_open_rejects_oversized_tokens_before_decoding(monkeypatch):
    codec, _ = make()
    calls = []
    real = base64.urlsafe_b64decode
    monkeypatch.setattr(state_module.base64, "urlsafe_b64decode", lambda s: calls.append(len(s)) or real(s))
    assert_rejected(codec, "A" * 32_000)
    assert_rejected(codec, "1." + "A" * 5_000_000)
    assert calls == []


# --- Tampering and malformed tokens ----------------------------------------


def test_flipping_every_character_position_is_rejected():
    codec, _ = make()
    token = seal(codec, {"k": "v" * 40})
    for i, char in enumerate(token):
        tampered = token[:i] + ("A" if char != "A" else "B") + token[i + 1 :]
        assert_rejected(codec, tampered)
    assert codec.open(PURPOSE, token, binding=BINDING) == {"k": "v" * 40}


def test_every_truncation_and_extension_is_rejected():
    codec, _ = make()
    token = seal(codec)
    for end in range(len(token)):
        assert_rejected(codec, token[:end])
    for suffix in ("A", "AA", "=", ".", ".A", "\n", " "):
        assert_rejected(codec, token + suffix)
    assert_rejected(codec, " " + token)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        1,
        1.5,
        b"1.abc.def",
        ["x"],
        {"x": 1},
        "",
        " ",
        "1",
        "1.",
        "..",
        "1..",
        "1.a.b.c",
        "é",
        "1.é.AAAA",
        "\x00",
        "1.0000000000000000.",
        "A" * 100,
    ],
)
def test_malformed_tokens_raise_only_invalid_state(bad):
    codec, _ = make()
    assert_rejected(codec, bad)


def test_bytes_token_is_rejected_even_if_it_has_the_right_content():
    codec, _ = make()
    assert_rejected(codec, seal(codec).encode())


def test_unknown_version_is_rejected():
    codec, _ = make()
    version, rest = seal(codec).split(".", 1)
    for other in ("0", "2", "01", "v1", "", "1 "):
        assert_rejected(codec, f"{other}.{rest}")
    assert version == "1"


def test_bad_and_non_canonical_base64_is_rejected():
    codec, _ = make()
    version, key_id, body = seal(codec).split(".")
    padded = body + "=" * (-len(body) % 4)
    assert_rejected(codec, f"{version}.{key_id}.{padded}") if padded != body else None
    assert_rejected(codec, f"{version}.{key_id}.{body}=")
    assert_rejected(codec, f"{version}.{key_id}.{body[:-1]}")
    assert_rejected(codec, f"{version}.{key_id}.{body}\n")
    assert_rejected(codec, f"{version}.{key_id}.{body[:4]}+{body[5:]}")
    assert_rejected(codec, f"{version}.{key_id}.{body[:4]}/{body[5:]}")
    assert_rejected(codec, f"{version}.{key_id}.{body[:4]}*{body[5:]}")
    standard = base64.b64encode(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))).decode()
    if standard != body + "=" * (-len(body) % 4):
        assert_rejected(codec, f"{version}.{key_id}.{standard.rstrip('=')}")


def test_non_canonical_trailing_bits_are_rejected():
    codec, _ = make()
    for _ in range(20):
        token = seal(codec)
        if len(token) % 4 == 1:  # impossible for valid base64 body
            continue
        last = token[-1]
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        for other in alphabet:
            if other == last:
                continue
            candidate = token[:-1] + other
            # Whether or not the decoded bytes match, a variant must never be accepted.
            assert_rejected(codec, candidate)


def test_unknown_key_id_is_rejected():
    stranger, _ = make([KEY_C])
    codec, _ = make([KEY_A, KEY_B])
    assert_rejected(codec, seal(stranger))


def test_wrong_key_with_matching_id_is_rejected():
    codec, _ = make([KEY_A])
    token = seal(codec)
    version, key_id, body = token.split(".")
    other, _ = make([KEY_B])
    other_id = seal(other).split(".")[1]
    assert other_id != key_id
    assert_rejected(codec, f"{version}.{other_id}.{body}")
    assert_rejected(other, token)


def _craft(codec: StateCodec, plaintext: bytes) -> str:
    return codec._seal_bytes(PURPOSE, BINDING, plaintext)


def test_crafted_valid_ciphertext_with_the_expected_shape_opens():
    codec, _ = make()
    assert codec.open(PURPOSE, _craft(codec, b'{"exp":5000,"payload":{"a":1}}'), binding=BINDING) == {"a": 1}


@pytest.mark.parametrize(
    "plaintext",
    [
        b"",
        b"\xff\xfe\x00",
        b'{"exp":5000,"payload":{"a":1}',
        b"not json",
        b"[]",
        b"null",
        b'"text"',
        b"5000",
        b"{}",
        b'{"exp":5000}',
        b'{"payload":{"a":1}}',
        b'{"exp":5000,"payload":[]}',
        b'{"exp":5000,"payload":null}',
        b'{"exp":5000,"payload":"x"}',
        b'{"exp":"5000","payload":{}}',
        b'{"exp":true,"payload":{}}',
        b'{"exp":null,"payload":{}}',
        b'{"exp":NaN,"payload":{}}',
        b'{"exp":Infinity,"payload":{}}',
        b'{"exp":-Infinity,"payload":{}}',
        b'{"exp":5000,"payload":{},"extra":1}',
        b'{"exp":5000,"exp":5000,"payload":{}}',
        b'{"exp":5000,"payload":{"a":NaN}}',
        b'\xef\xbb\xbf{"exp":5000,"payload":{}}',
    ],
)
def test_crafted_ciphertext_with_a_bad_plaintext_is_rejected(plaintext):
    codec, _ = make()
    assert_rejected(codec, _craft(codec, plaintext))


# --- Key rotation -----------------------------------------------------------


def test_old_token_opens_with_new_key_first_and_old_key_second():
    old, _ = make([KEY_A])
    token = seal(old, {"who": "old"})
    rotated, _ = make([KEY_B, KEY_A])
    assert rotated.open(PURPOSE, token, binding=BINDING) == {"who": "old"}


def test_old_token_fails_once_the_old_key_is_removed():
    old, _ = make([KEY_A])
    token = seal(old)
    assert_rejected(make([KEY_B])[0], token)


def test_new_tokens_use_the_first_key():
    rotated, _ = make([KEY_B, KEY_A])
    token = seal(rotated, {"who": "new"})
    assert make([KEY_B])[0].open(PURPOSE, token, binding=BINDING) == {"who": "new"}
    assert_rejected(make([KEY_A])[0], token)
    assert seal(make([KEY_B])[0]).split(".")[1] == token.split(".")[1]


def test_key_order_does_not_change_which_keys_can_open():
    codec, _ = make([KEY_A, KEY_B, KEY_C])
    for key in (KEY_A, KEY_B, KEY_C):
        assert codec.open(PURPOSE, seal(make([key])[0]), binding=BINDING) == {"a": 1}


# --- Constructor ------------------------------------------------------------


def test_empty_key_list_is_rejected():
    for keys in ([], ()):
        with pytest.raises(ValueError):
            StateCodec(keys)


@pytest.mark.parametrize("size", [0, 1, 16, 24, 31, 33, 64])
def test_keys_must_be_exactly_32_bytes(size):
    with pytest.raises(ValueError) as info:
        StateCodec([bytes(size)])
    assert bytes(size).hex() not in str(info.value) or size == 0
    with pytest.raises(ValueError):
        StateCodec([KEY_A, bytes(size)])


def test_duplicate_keys_are_rejected():
    with pytest.raises(ValueError):
        StateCodec([KEY_A, KEY_B, KEY_A])
    with pytest.raises(ValueError):
        StateCodec([KEY_A, KEY_A])


@pytest.mark.parametrize("bad", [["a" * 32], [None], [list(KEY_A)], [bytearray(KEY_A)], KEY_A])
def test_keys_must_be_bytes(bad):
    with pytest.raises((ValueError, TypeError)):
        StateCodec(bad)


def test_key_errors_do_not_contain_the_key():
    with pytest.raises(ValueError) as info:
        StateCodec([KEY_A, KEY_A])
    assert KEY_A.hex() not in str(info.value)
    assert repr(KEY_A) not in str(info.value)


def test_default_clock_is_wall_time():
    codec = StateCodec([KEY_A])
    token = seal(codec, expires_at=1.0)
    assert_rejected(codec, token)
    assert codec.open(PURPOSE, seal(codec, expires_at=4_000_000_000.0), binding=BINDING) == {"a": 1}


# --- Exceptions leak nothing ------------------------------------------------


def _failures(codec: StateCodec, clock: Clock):
    token = seal(codec, {"secret": SECRET}, expires_at=2000.0)
    yield token, lambda: codec.open("other-purpose", token, binding=BINDING)
    yield token, lambda: codec.open(PURPOSE, token, binding=replace(BINDING, principal="mallory"))
    yield token, lambda: codec.open(PURPOSE, token[:-3], binding=BINDING)
    flipped = token[:-1] + ("A" if token[-1] != "A" else "B")
    yield flipped, lambda: codec.open(PURPOSE, flipped, binding=BINDING)
    junk = "1." + "Z" * 300
    yield junk, lambda: codec.open(PURPOSE, junk, binding=BINDING)
    yield token, lambda: codec.open(PURPOSE, 12345, binding=BINDING)


def test_invalid_state_messages_are_constant_and_leak_nothing():
    codec, clock = make()
    messages = set()
    cases = list(_failures(codec, clock))
    for token, run in cases:
        with pytest.raises(InvalidState) as info:
            run()
        error = info.value
        text = "".join(traceback.format_exception(error))
        for secret in (token, SECRET, KEY_A.hex(), token.split(".")[-1]):
            assert secret not in str(error)
            assert secret not in repr(error)
            assert secret not in repr(error.args)
            assert secret not in text
        assert error.__cause__ is None
        assert error.__context__ is None
        assert error.__suppress_context__ is True
        messages.add(str(error))
    clock.now = 2000.0  # expiry produces the same message as every other failure
    token = cases[0][0]
    with pytest.raises(InvalidState) as info:
        codec.open(PURPOSE, token, binding=BINDING)
    messages.add(str(info.value))
    assert len(messages) == 1
    assert next(iter(messages)) != ""


def test_open_never_raises_anything_but_invalid_state():
    codec, _ = make()
    token = seal(codec)
    odd_values = [
        None,
        0,
        -1,
        2**80,
        1.5,
        float("nan"),
        "",
        "\ud800",
        "😀",
        b"",
        bytearray(b"1.x.y"),
        (token,),
        object(),
        token.upper(),
        token.lower(),
        token.encode(),
        "1." * 10_000,
        "\x00" * 50,
    ]
    for value in odd_values:
        assert_rejected(codec, value)
