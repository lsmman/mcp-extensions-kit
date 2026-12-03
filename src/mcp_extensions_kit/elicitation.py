"""Elicitation requests (form and URL mode), answer validation and capability checks.

Everything here treats schemas, URLs and answers as untrusted. Error messages never contain
values the user supplied.
"""

from __future__ import annotations

import datetime
import ipaddress
import json
import math
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from mcp import types as mt

from .contracts import JSON, ElicitAnswer, invalid_params, missing_capability

METHOD = "elicitation/create"
_MODES = ("form", "url")
_FORMATS = ("email", "uri", "date", "date-time")

# --- Small helpers ----------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    """A finite JSON number. bool is an int subclass in Python, so it is excluded explicitly."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _is_count(value: Any) -> bool:
    return _is_int(value) and value >= 0


def _fail(text: str) -> ValueError:
    return ValueError(text)


# --- Secret-like names ---------------------------------------------------------------------

_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")

# A word on its own is enough. Matching is on whole words, so "tokenizer" and "spinner" pass,
# and the plural "tokens" passes so that "max_tokens" does.
_SECRET_WORDS = frozenset(
    {
        "password", "passwords", "passwd", "passphrase", "passcode", "pwd", "pin", "otp",
        "secret", "secrets", "token", "credential", "credentials", "cvv", "cvc", "cvn", "iban",
        "apikey", "accesskey", "secretkey", "privatekey", "sshkey", "accesstoken", "refreshtoken",
        "authtoken", "apitoken", "bearertoken", "idtoken", "sessiontoken", "clientsecret",
        "apisecret", "cardnumber", "creditcard", "debitcard", "cardcvv", "securitycode",
    }
)  # fmt: skip
_KEY_PREFIXES = frozenset(
    {"api", "private", "secret", "access", "secure", "encryption", "signing", "ssh", "auth", "master",
     "client"}
)
_TOKEN_PREFIXES = frozenset(
    {"access", "api", "auth", "refresh", "session", "bearer", "id", "secret", "private", "oauth", "csrf"}
)
_CARD_SUFFIXES = frozenset(
    {"number", "num", "no", "pan", "cvv", "cvc", "code", "expiry", "expiration", "exp"}
)
_SECRET_PAIRS = (
    (_KEY_PREFIXES, frozenset({"key", "keys"})),
    (_TOKEN_PREFIXES, frozenset({"tokens"})),
    (frozenset({"pass"}), frozenset({"word", "phrase", "code"})),
    (frozenset({"credit", "debit"}), frozenset({"card"})),
    (frozenset({"card"}), _CARD_SUFFIXES),
    (frozenset({"payment"}), _CARD_SUFFIXES - {"no", "code"}),
    (frozenset({"security"}), frozenset({"code"})),
    (frozenset({"routing"}), frozenset({"number"})),
    (frozenset({"cc"}), frozenset({"number", "num"})),
)


def _looks_secret(text: str) -> bool:
    """Name-based safety net. It cannot recognise every secret, only common spellings."""
    words = [w.lower() for w in _WORD_RE.findall(unicodedata.normalize("NFKC", text))]
    if any(w in _SECRET_WORDS for w in words):
        return True
    return any(
        first in firsts and second in seconds
        for firsts, seconds in _SECRET_PAIRS
        for first, second in zip(words, words[1:], strict=False)
    )


# --- String formats --------------------------------------------------------------------------

_EMAIL_LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*")
# RFC 5321 qtextSMTP and quoted-pairSMTP.
_EMAIL_QUOTED_LOCAL = re.compile(r'"(?:[\x20-\x21\x23-\x5b\x5d-\x7e]|\\[\x20-\x7e])*"')
_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")
_TIME = re.compile(r"([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]+)?(?:[Zz]|[+-]([0-9]{2}):([0-9]{2}))")
_URI_CHARS = re.compile(r"(?:[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=]|%[0-9A-Fa-f]{2})*")
_URI_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")
_URI_AUTHORITY_END = re.compile(r"[/#?]")
_URI_AUTHORITY = re.compile(r"(?:[^@]*@)?(?:\[[^\[\]@]*\]|[^:\[\]@]*)(?::[0-9]*)?")


def _valid_email(value: str) -> bool:
    local, sep, domain = value.rpartition("@")
    if not sep or len(local) > 64 or len(value) > 254:
        return False
    if not (_EMAIL_LOCAL.fullmatch(local) or _EMAIL_QUOTED_LOCAL.fullmatch(local)):
        return False
    labels = domain.split(".")
    return len(labels) >= 2 and all(_DNS_LABEL.fullmatch(label) for label in labels)


def _valid_uri(value: str) -> bool:
    """Check the URI scheme, character set and authority port syntax."""
    match = _URI_SCHEME.match(value)
    if match is None or not _URI_CHARS.fullmatch(value, match.end()):
        return False
    remainder = value[match.end():]
    if not remainder.startswith("//"):
        return True
    # RFC 3986 allows an empty port and limits a nonempty one to decimal digits.
    authority = _URI_AUTHORITY_END.split(remainder[2:], maxsplit=1)[0]
    return bool(_URI_AUTHORITY.fullmatch(authority))


def _valid_date(value: str) -> bool:
    match = _DATE.fullmatch(value)
    if not match:
        return False
    try:
        datetime.date(*(int(g) for g in match.groups()))
    except ValueError:
        return False
    return True


def _valid_date_time(value: str) -> bool:
    """RFC 3339: date, 'T', time with seconds and a mandatory offset."""
    date, sep, time = value.partition("T") if "T" in value else value.partition("t")
    match = _TIME.fullmatch(time)
    if not sep or not match or not _valid_date(date):
        return False
    hour, minute, second = (int(g) for g in match.groups()[:3])
    if hour > 23 or minute > 59 or second > 60:  # 60 is a leap second
        return False
    offset_hour, offset_minute = match.group(4), match.group(5)
    return offset_hour is None or (int(offset_hour) <= 23 and int(offset_minute) <= 59)


_FORMAT_CHECKS = {
    "email": _valid_email,
    "uri": _valid_uri,
    "date": _valid_date,
    "date-time": _valid_date_time,
}

# --- Form schema ------------------------------------------------------------------------------

_COMMON = {"type", "title", "description", "default"}
_STRING_KEYS = _COMMON | {"minLength", "maxLength", "format"}
_NUMBER_KEYS = _COMMON | {"minimum", "maximum"}
_ENUM_KEYS = _COMMON | {"enum"}
_ONE_OF_KEYS = _COMMON | {"oneOf"}
_ARRAY_KEYS = _COMMON | {"minItems", "maxItems", "items"}
_ROOT_KEYS = {"type", "properties", "required", "$schema"}


def _options(entries: Any, what: str) -> list[str]:
    """The `const` values of a titled option list ([{const, title}, ...])."""
    if not isinstance(entries, list) or not entries:
        raise _fail(f"{what} must be a non-empty list")
    consts = []
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"const", "title"}
            or not isinstance(entry["const"], str)
            or not isinstance(entry["title"], str)
        ):
            raise _fail(f"{what} entries must be exactly {{const, title}} strings")
        consts.append(entry["const"])
    if len(set(consts)) != len(consts):
        raise _fail(f"{what} has duplicate values")
    return consts


def _plain_options(values: Any, what: str) -> list[str]:
    if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
        raise _fail(f"{what} must be a non-empty list of strings")
    if len(set(values)) != len(values):
        raise _fail(f"{what} has duplicate values")
    return values


def _range(prop: JSON, low: str, high: str, check: Any, what: str) -> None:
    for key in (low, high):
        if key in prop and not check(prop[key]):
            raise _fail(f"{what}: invalid {key}")
    if low in prop and high in prop and prop[low] > prop[high]:
        raise _fail(f"{what}: {low} is greater than {high}")


def _multi_options(prop: JSON, what: str) -> list[str]:
    items = prop.get("items")
    if not isinstance(items, dict):
        raise _fail(f"{what}: items must be an object")
    if "anyOf" in items:
        if set(items) != {"anyOf"}:
            raise _fail(f"{what}: unsupported keyword in items")
        return _options(items["anyOf"], f"{what}: items.anyOf")
    if set(items) != {"type", "enum"} or items["type"] != "string":
        raise _fail(f"{what}: items must be a string enum or anyOf options")
    return _plain_options(items["enum"], f"{what}: items.enum")


def _single_options(prop: JSON, what: str) -> list[str] | None:
    """The allowed values of a single-select property, or None for a plain string."""
    if "enum" in prop:
        return _plain_options(prop["enum"], f"{what}: enum")
    if "oneOf" in prop:
        return _options(prop["oneOf"], f"{what}: oneOf")
    return None


def _check_value(prop: JSON, value: Any) -> bool:
    """True if `value` satisfies the (already validated) property schema `prop`."""
    kind = prop["type"]
    if kind == "string":
        allowed = _single_options(prop, "")
        if allowed is not None:
            return isinstance(value, str) and value in allowed
        if not isinstance(value, str):
            return False
        if "minLength" in prop and len(value) < prop["minLength"]:
            return False
        if "maxLength" in prop and len(value) > prop["maxLength"]:
            return False
        return "format" not in prop or _FORMAT_CHECKS[prop["format"]](value)
    if kind in ("number", "integer"):
        if not _is_number(value):
            return False
        if kind == "integer" and isinstance(value, float) and not value.is_integer():
            return False
        return ("minimum" not in prop or value >= prop["minimum"]) and (
            "maximum" not in prop or value <= prop["maximum"]
        )
    if kind == "boolean":
        return isinstance(value, bool)
    # Multi-select enum.
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return False
    if len(set(value)) != len(value) or not set(value) <= set(_multi_options(prop, "")):
        return False
    return ("minItems" not in prop or len(value) >= prop["minItems"]) and (
        "maxItems" not in prop or len(value) <= prop["maxItems"]
    )


def _check_property(name: str, prop: Any) -> None:
    what = f"property {name!r}"
    if not isinstance(prop, dict) or not isinstance(prop.get("type"), str):
        raise _fail(f"{what} must be an object with a string type")
    kind = prop["type"]
    if kind == "string":
        allowed_keys = _ENUM_KEYS if "enum" in prop else _ONE_OF_KEYS if "oneOf" in prop else _STRING_KEYS
    elif kind in ("number", "integer"):
        allowed_keys = _NUMBER_KEYS
    elif kind == "boolean":
        allowed_keys = _COMMON
    elif kind == "array":
        allowed_keys = _ARRAY_KEYS
    else:
        raise _fail(f"{what} has an unsupported type")
    unknown = set(prop) - allowed_keys
    if unknown:
        raise _fail(f"{what} uses unsupported keywords")
    for key in ("title", "description"):
        if key in prop and not isinstance(prop[key], str):
            raise _fail(f"{what}: {key} must be a string")
    if isinstance(prop.get("title"), str) and _looks_secret(prop["title"]):
        raise _fail(f"{what}: the title looks like a secret; use URL mode for secrets")

    if kind == "string":
        if _single_options(prop, what) is None:
            _range(prop, "minLength", "maxLength", _is_count, what)
            if "format" in prop and prop["format"] not in _FORMATS:
                raise _fail(f"{what}: unsupported format")
    elif kind in ("number", "integer"):
        _range(prop, "minimum", "maximum", _is_number, what)
    elif kind == "array":
        options = _multi_options(prop, what)
        _range(prop, "minItems", "maxItems", _is_count, what)
        if prop.get("minItems", 0) > len(options):
            raise _fail(f"{what}: minItems exceeds the number of options")
    if "default" in prop and not _check_value(prop, prop["default"]):
        raise _fail(f"{what}: default does not satisfy its own schema")


def _validate_schema(schema: Any) -> JSON:
    if not isinstance(schema, dict):
        raise _fail("schema must be an object")
    if set(schema) - _ROOT_KEYS or schema.get("type") != "object":
        raise _fail("schema root must be an object with only type, properties, required and $schema")
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        raise _fail("schema needs a non-empty properties object")
    if "$schema" in schema and not isinstance(schema["$schema"], str):
        raise _fail("$schema must be a string")
    for name, prop in properties.items():
        if not isinstance(name, str) or not name:
            raise _fail("property names must be non-empty strings")
        if _looks_secret(name):
            raise _fail(f"property {name!r} looks like a secret; use URL mode for secrets")
        _check_property(name, prop)
    if "required" in schema:
        required = schema["required"]
        if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
            raise _fail("required must be a list of strings")
        if len(set(required)) != len(required) or not set(required) <= set(properties):
            raise _fail("required must list each existing property once")
    # A JSON round trip makes a deep copy made only of plain JSON types (and rejects NaN).
    return json.loads(json.dumps(schema, allow_nan=False))


# --- URLs ---------------------------------------------------------------------------------------

_URL_RE = re.compile(r"(https?)://([^/?#]*)([/?#].*)?", re.IGNORECASE | re.DOTALL)
_AUTHORITY_RE = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+)(?::([0-9]{1,5}))?")
_LOCAL_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})


def _validate_url(url: Any) -> str:
    if not isinstance(url, str) or not url:
        raise _fail("url must be a non-empty string")
    # ASCII only: lookalike characters in a host are a spoofing risk, and valid URLs can be
    # written in ASCII. Control characters, spaces and backslashes are parsed differently
    # by different clients.
    if not url.isascii() or any(c <= " " or c == "\x7f" or c == "\\" for c in url):
        raise _fail("url contains forbidden characters")
    match = _URL_RE.fullmatch(url)
    if not match:
        raise _fail("url must be an absolute http(s) URL")
    scheme = match.group(1).lower()
    authority = _AUTHORITY_RE.fullmatch(match.group(2))  # also rejects userinfo and bare ':'
    if not authority:
        raise _fail("url has an invalid host or port")
    host, port = authority.group(1).lower(), authority.group(2)
    if port is not None and not 1 <= int(port) <= 65535:
        raise _fail("url has an invalid port")
    if host.startswith("["):
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            raise _fail("url has an invalid IPv6 host") from None
    elif not all(0 < len(label) <= 63 for label in host.removesuffix(".").split(".")):
        raise _fail("url has an invalid host")
    if scheme == "http" and host not in _LOCAL_HTTP_HOSTS:
        raise _fail("http is allowed only for localhost, 127.0.0.1 and [::1]")
    return url


# --- Requests -----------------------------------------------------------------------------------


def _validate_message(message: Any) -> str:
    if not isinstance(message, str) or not message.strip():
        raise _fail("message must be a non-empty string")
    return message


@dataclass(frozen=True, slots=True)
class FormRequest:
    """Ask the user for structured data. `schema` is validated and copied on creation.

    `schema` is the request's own copy: do not modify it. `to_wire()` returns a fresh copy.
    """

    message: str
    schema: JSON

    def __post_init__(self) -> None:
        _validate_message(self.message)
        object.__setattr__(self, "schema", _validate_schema(self.schema))

    def to_wire(self) -> JSON:
        params = {"mode": "form", "message": self.message, "requestedSchema": _copy(self.schema)}
        return {"method": METHOD, "params": params}


@dataclass(frozen=True, slots=True)
class UrlRequest:
    """Send the user to a URL for something that must not pass through the client."""

    message: str
    url: str

    def __post_init__(self) -> None:
        _validate_message(self.message)
        _validate_url(self.url)

    def to_wire(self) -> JSON:
        return {"method": METHOD, "params": {"mode": "url", "message": self.message, "url": self.url}}


def _copy(value: JSON) -> JSON:
    return json.loads(json.dumps(value, allow_nan=False))


def parse_request(wire: JSON) -> FormRequest | UrlRequest:
    """Rebuild a request from its wire form. Raises ValueError for anything the kit would not send."""
    if not isinstance(wire, Mapping) or set(wire) != {"method", "params"} or wire["method"] != METHOD:
        raise _fail("not an elicitation/create request")
    params = wire["params"]
    if not isinstance(params, Mapping):
        raise _fail("params must be an object")
    mode = params.get("mode", "form")  # the spec lets form requests omit the mode
    form_keys = {"mode", "message", "requestedSchema"}
    if mode == "form" and set(params) <= form_keys and "requestedSchema" in params:
        return FormRequest(params.get("message"), params["requestedSchema"])  # type: ignore[arg-type]
    if mode == "url" and set(params) == {"mode", "message", "url"}:
        return UrlRequest(params["message"], params["url"])
    raise _fail("unsupported elicitation request")


# --- Answers ------------------------------------------------------------------------------------


def _bad_answer() -> Exception:
    return invalid_params("Invalid elicitation answer")


def parse_answer(request_wire: JSON, answer: Any) -> ElicitAnswer:
    """Validate a client's answer against the request. Raises MCPError(-32602) if it is bad.

    Messages are fixed text on purpose: they must never echo what the user typed.
    """
    try:
        request = parse_request(request_wire)
    except ValueError:
        raise invalid_params("Invalid elicitation request") from None

    if isinstance(answer, mt.ElicitResult):
        action, content = answer.action, answer.content
    elif isinstance(answer, Mapping):
        action, content = answer.get("action"), answer.get("content")
    else:
        raise _bad_answer()
    if action not in ("accept", "decline", "cancel") or not isinstance(action, str):
        raise _bad_answer()
    # Only an accepted form carries data. Everything else is dropped without looking at it.
    if action != "accept" or isinstance(request, UrlRequest):
        return ElicitAnswer(action)  # type: ignore[arg-type]

    if not isinstance(content, dict):
        raise _bad_answer()
    properties = request.schema["properties"]
    for name, value in content.items():
        prop = properties.get(name) if isinstance(name, str) else None
        if prop is None or not _check_value(prop, value):
            raise _bad_answer()
    if any(name not in content for name in request.schema.get("required", ())):
        raise _bad_answer()
    return ElicitAnswer("accept", json.loads(json.dumps(content, allow_nan=False)))


# --- Capabilities -------------------------------------------------------------------------------


def _client_modes(capabilities: Any) -> set[str]:
    elicitation = capabilities.get("elicitation") if isinstance(capabilities, Mapping) else None
    if not isinstance(elicitation, Mapping):
        return set()
    if not elicitation:
        return {"form"}  # `elicitation: {}` is the older way to say "form only"
    return {mode for mode in _MODES if isinstance(elicitation.get(mode), Mapping)}


def require_modes(capabilities: JSON, requests: Iterable[JSON]) -> None:
    """Raise -32021 unless the client declared every mode that `requests` use."""
    needed = {"form" if isinstance(parse_request(wire), FormRequest) else "url" for wire in requests}
    if needed - _client_modes(capabilities):
        raise missing_capability(
            "The client does not support the required elicitation modes",
            {"elicitation": {mode: {} for mode in _MODES if mode in needed}},
        )
