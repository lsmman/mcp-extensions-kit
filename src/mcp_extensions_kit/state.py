"""Encrypted, bound, expiring state tokens (`requestState`, upload and download URLs).

Token layout: ``<version>.<key id>.<base64url(nonce || AES-256-GCM ciphertext)>``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import time
from collections.abc import Callable, Sequence
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .contracts import JSON, Binding, canonical_json

_VERSION = "1"
_KEY_SIZE = 32
_NONCE_SIZE = 12
_TAG_SIZE = 16
_KEY_ID_LENGTH = 16
# Tokens must stay below this many characters (design: "32,000자 미만").
_MAX_TOKEN_LENGTH = 32_000
_MESSAGE = "invalid state"


class InvalidState(Exception):
    """Expired, tampered, mismatched or malformed state. The message never says which."""


class StateTooLarge(ValueError):
    """A state token exceeds the protocol's maximum length."""


def _key_id(key: bytes) -> str:
    # A hash, not a slice of the key: the id is public and must not help recover the key.
    return hashlib.sha256(b"mcp-extensions-kit/state-key-id/v1" + key).hexdigest()[:_KEY_ID_LENGTH]


def _aad(key_id: str, purpose: str, binding: Binding) -> bytes:
    # A JSON list is unambiguous: moving characters between fields changes the quoting.
    fields = [int(_VERSION), key_id, purpose, binding.principal, binding.method, binding.target]
    fields.append(binding.arguments_digest)
    return canonical_json(fields).encode()


def _reject_constant(name: str) -> Any:
    raise ValueError(name)  # NaN and Infinity are not valid JSON


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


class StateCodec:
    def __init__(self, keys: Sequence[bytes], *, clock: Callable[[], float] = time.time) -> None:
        if not isinstance(keys, Sequence) or isinstance(keys, bytes | bytearray | str) or len(keys) == 0:
            raise ValueError("keys must be a non-empty sequence of 32-byte keys")
        self._keys: dict[str, AESGCM] = {}
        for key in keys:
            if not isinstance(key, bytes) or len(key) != _KEY_SIZE:
                raise ValueError("every key must be exactly 32 bytes")
            key_id = _key_id(key)
            if key_id in self._keys:
                raise ValueError("duplicate key")
            self._keys[key_id] = AESGCM(key)
        self._primary_id = _key_id(keys[0])
        self._clock = clock

    def seal(self, purpose: str, payload: JSON, *, binding: Binding, expires_at: float) -> str:
        if not _is_number(expires_at) or not math.isfinite(expires_at):
            raise ValueError("expires_at must be a finite number")
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
        plaintext = canonical_json({"exp": expires_at, "payload": payload})
        # Keys such as ints or values such as tuples would change shape in a round trip.
        if json.loads(plaintext)["payload"] != payload:
            raise ValueError("payload must survive a JSON round trip")
        return self._seal_bytes(purpose, binding, plaintext.encode())

    def _seal_bytes(self, purpose: str, binding: Binding, plaintext: bytes) -> str:
        nonce = os.urandom(_NONCE_SIZE)  # fresh for every seal; GCM breaks if a nonce repeats
        aad = _aad(self._primary_id, purpose, binding)
        sealed = nonce + self._keys[self._primary_id].encrypt(nonce, plaintext, aad)
        token = f"{_VERSION}.{self._primary_id}.{base64.urlsafe_b64encode(sealed).rstrip(b'=').decode()}"
        if len(token) >= _MAX_TOKEN_LENGTH:
            raise StateTooLarge("state is too large")
        return token

    def open(self, purpose: str, token: str, *, binding: Binding) -> JSON:
        try:
            return self._open(purpose, token, binding)
        except Exception:
            pass
        # Raised outside the handler so no cause or context can carry the token or payload.
        raise InvalidState(_MESSAGE) from None

    def _open(self, purpose: str, token: str, binding: Binding) -> JSON:
        # The length check comes first so that a huge token is never decoded.
        if not isinstance(token, str) or len(token) >= _MAX_TOKEN_LENGTH or not token.isascii():
            raise ValueError
        version, key_id, body = token.split(".")
        cipher = self._keys[key_id]
        if version != _VERSION or not body:
            raise ValueError
        sealed = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        # The decoder skips stray characters and trailing bits, so insist on the canonical form.
        if (
            base64.urlsafe_b64encode(sealed).rstrip(b"=").decode() != body
            or len(sealed) < _NONCE_SIZE + _TAG_SIZE
        ):
            raise ValueError
        plaintext = cipher.decrypt(sealed[:_NONCE_SIZE], sealed[_NONCE_SIZE:], _aad(key_id, purpose, binding))
        data = json.loads(
            plaintext.decode("utf-8"), parse_constant=_reject_constant, object_pairs_hook=_reject_duplicates
        )
        if not isinstance(data, dict) or set(data) != {"exp", "payload"}:
            raise ValueError
        expires_at, payload = data["exp"], data["payload"]
        if not _is_number(expires_at) or not math.isfinite(expires_at) or not isinstance(payload, dict):
            raise ValueError
        if self._clock() >= expires_at:
            raise ValueError
        return payload
