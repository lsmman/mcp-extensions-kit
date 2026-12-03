from __future__ import annotations

import copy
import dataclasses
import math

import pytest
from mcp import types as mt
from mcp.shared.exceptions import MCPError

from mcp_extensions_kit.contracts import INVALID_PARAMS, MISSING_CAPABILITY, ElicitAnswer
from mcp_extensions_kit.elicitation import (
    FormRequest,
    UrlRequest,
    parse_answer,
    parse_request,
    require_modes,
)


def schema(**props):
    return {"type": "object", "properties": props}


def form(**props):
    return FormRequest("Please fill in", schema(**props))


# --- Requests: wire form and SDK compatibility ----------------------------------


def test_form_wire_has_mode_and_validates_with_sdk():
    req = form(name={"type": "string", "title": "Name"})
    wire = req.to_wire()
    assert wire["method"] == "elicitation/create"
    assert wire["params"]["mode"] == "form"
    parsed = mt.ElicitRequest.model_validate(wire)
    assert isinstance(parsed.params, mt.ElicitRequestFormParams)
    assert parsed.params.requested_schema == req.schema


def test_url_wire_has_mode_and_validates_with_sdk():
    wire = UrlRequest("Connect your account", "https://example.com/connect").to_wire()
    assert wire["params"]["mode"] == "url"
    parsed = mt.ElicitRequest.model_validate(wire)
    assert isinstance(parsed.params, mt.ElicitRequestURLParams)
    assert parsed.params.url == "https://example.com/connect"


ALL_FORMS = {
    "s": {"type": "string", "title": "S", "description": "d", "minLength": 1, "maxLength": 5,
          "default": "ab"},
    "mail": {"type": "string", "format": "email", "default": "a@example.com"},
    "site": {"type": "string", "format": "uri", "default": "https://example.com/x"},
    "day": {"type": "string", "format": "date", "default": "2024-02-29"},
    "when": {"type": "string", "format": "date-time", "default": "2024-02-29T10:00:00Z"},
    "n": {"type": "number", "minimum": 0, "maximum": 10.5, "default": 3.5},
    "i": {"type": "integer", "minimum": -2, "maximum": 2, "default": 1},
    "b": {"type": "boolean", "default": False},
    "color": {"type": "string", "enum": ["Red", "Green"], "default": "Red"},
    "tone": {"type": "string", "default": "a",
             "oneOf": [{"const": "a", "title": "A"}, {"const": "b", "title": "B"}]},
    "many": {"type": "array", "minItems": 1, "maxItems": 2, "default": ["x"],
             "items": {"type": "string", "enum": ["x", "y", "z"]}},
    "titled": {
        "type": "array",
        "items": {"anyOf": [{"const": "p", "title": "P"}, {"const": "q", "title": "Q"}]},
        "default": ["p", "q"],
    },
}


def test_every_spec_form_round_trips_and_validates_with_sdk():
    full = {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
            "properties": ALL_FORMS, "required": ["s", "b"]}
    req = FormRequest("m", full)
    wire = req.to_wire()
    mt.ElicitRequest.model_validate(wire)
    assert parse_request(wire) == req
    assert parse_request(wire).to_wire() == wire


def test_parse_request_defaults_missing_mode_to_form():
    wire = form(a={"type": "string"}).to_wire()
    del wire["params"]["mode"]
    assert isinstance(parse_request(wire), FormRequest)


def test_url_round_trip():
    req = UrlRequest("Go", "https://example.com/a?b=c#d")
    assert parse_request(req.to_wire()) == req


@pytest.mark.parametrize(
    "mutate",
    [
        lambda w: w.update(method="tools/call"),
        lambda w: w.update(extra=1),
        lambda w: w.pop("params"),
        lambda w: w.update(params=[]),
        lambda w: w["params"].update(mode="other"),
        lambda w: w["params"].update(mode=None),
        lambda w: w["params"].update(task={"ttl": 1}),
        lambda w: w["params"].update(url="https://example.com"),
        lambda w: w["params"].pop("requestedSchema"),
        lambda w: w["params"].pop("message"),
        lambda w: w["params"].update(message=5),
    ],
)
def test_parse_request_rejects_malformed_form_wire(mutate):
    wire = form(a={"type": "string"}).to_wire()
    mutate(wire)
    with pytest.raises(ValueError):
        parse_request(wire)


def test_parse_request_rejects_malformed_url_wire():
    wire = UrlRequest("m", "https://example.com").to_wire()
    wire["params"]["requestedSchema"] = schema()
    with pytest.raises(ValueError):
        parse_request(wire)
    wire = UrlRequest("m", "https://example.com").to_wire()
    wire["params"]["elicitationId"] = "x"
    with pytest.raises(ValueError):
        parse_request(wire)
    with pytest.raises(ValueError):
        parse_request("nope")  # type: ignore[arg-type]


def test_parse_request_rejects_bad_url_and_bad_schema_inside_wire():
    wire = UrlRequest("m", "https://example.com").to_wire()
    wire["params"]["url"] = "ftp://example.com"
    with pytest.raises(ValueError):
        parse_request(wire)
    wire = form(a={"type": "string"}).to_wire()
    wire["params"]["requestedSchema"]["properties"]["a"]["pattern"] = "x"
    with pytest.raises(ValueError):
        parse_request(wire)


def test_requests_are_frozen():
    req = form(a={"type": "string"})
    with pytest.raises(dataclasses.FrozenInstanceError):
        req.message = "x"  # type: ignore[misc]


@pytest.mark.parametrize("message", ["", "   ", "\n\t", None, 5])
def test_empty_or_non_string_message_rejected(message):
    with pytest.raises(ValueError):
        FormRequest(message, schema(a={"type": "string"}))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        UrlRequest(message, "https://example.com")  # type: ignore[arg-type]


# --- Copy semantics --------------------------------------------------------------


def test_caller_schema_change_does_not_change_request():
    raw = schema(a={"type": "string", "title": "A"}, c={"type": "string", "enum": ["x"]})
    req = FormRequest("m", raw)
    before = req.to_wire()
    raw["properties"]["a"]["title"] = "changed"
    raw["properties"]["c"]["enum"].append("y")
    raw["properties"]["new"] = {"type": "string"}
    assert req.to_wire() == before


def test_changing_to_wire_result_does_not_change_request():
    req = form(c={"type": "string", "enum": ["x"]})
    wire = req.to_wire()
    wire["params"]["requestedSchema"]["properties"]["c"]["enum"].append("y")
    wire["params"]["requestedSchema"]["properties"]["zzz"] = {"type": "string"}
    wire["params"]["message"] = "other"
    assert req.to_wire()["params"]["requestedSchema"]["properties"]["c"]["enum"] == ["x"]
    assert "zzz" not in req.to_wire()["params"]["requestedSchema"]["properties"]
    assert req.to_wire()["params"]["message"] == "Please fill in"


# --- Schema rules -----------------------------------------------------------------


def bad_schema(s):
    with pytest.raises(ValueError):
        FormRequest("m", s)


def test_root_rules():
    ok = {"a": {"type": "string"}}
    bad_schema([])
    bad_schema({"properties": ok})
    bad_schema({"type": "array", "properties": ok})
    bad_schema({"type": "object"})
    bad_schema({"type": "object", "properties": []})
    bad_schema({"type": "object", "properties": {}})
    bad_schema({"type": "object", "properties": ok, "additionalProperties": False})
    bad_schema({"type": "object", "properties": ok, "title": "x"})
    bad_schema({"type": "object", "properties": ok, "required": "a"})
    bad_schema({"type": "object", "properties": ok, "required": ["zzz"]})
    bad_schema({"type": "object", "properties": ok, "required": ["a", "a"]})
    bad_schema({"type": "object", "properties": ok, "required": [1]})
    bad_schema({"type": "object", "properties": ok, "$schema": 1})
    bad_schema({"type": "object", "properties": {"": {"type": "string"}}})
    bad_schema({"type": "object", "properties": {1: {"type": "string"}}})
    FormRequest("m", {"type": "object", "properties": ok, "required": []})


@pytest.mark.parametrize(
    "prop",
    [
        "string",
        {},
        {"type": "string", "pattern": "^a$"},
        {"type": "string", "$ref": "#/x"},
        {"type": "string", "unknown": 1},
        {"type": "string", "format": "uuid"},
        {"type": "string", "format": 1},
        {"type": "string", "title": 1},
        {"type": "string", "description": []},
        {"type": ["string", "null"]},
        {"type": "null"},
        {"type": "object", "properties": {"x": {"type": "string"}}},
        {"type": "array"},
        {"type": "array", "items": {"type": "string"}},
        {"type": "array", "items": {"type": "object"}},
        {"type": "array", "items": {"type": "array", "items": {"type": "string", "enum": ["a"]}}},
        {"type": "array", "items": {"type": "string", "enum": ["a"], "minLength": 1}},
        {"type": "array", "items": {"type": "string", "enum": ["a"]}, "uniqueItems": True},
        {"type": "string", "enum": []},
        {"type": "string", "enum": ["a", "a"]},
        {"type": "string", "enum": [1, 2]},
        {"type": "string", "enum": "abc"},
        {"type": "string", "enum": ["a"], "enumNames": ["A"]},
        {"type": "string", "enum": ["a"], "format": "email"},
        {"type": "string", "enum": ["a"], "oneOf": [{"const": "a", "title": "A"}]},
        {"type": "string", "oneOf": []},
        {"type": "string", "oneOf": [{"const": "a"}]},
        {"type": "string", "oneOf": [{"const": "a", "title": "A", "x": 1}]},
        {"type": "string", "oneOf": [{"const": "a", "title": "A"}, {"const": "a", "title": "B"}]},
        {"type": "string", "oneOf": [{"const": 1, "title": "A"}]},
        {"type": "array", "items": {"anyOf": []}},
        {"type": "array", "items": {"anyOf": [{"const": "a", "title": 1}]}},
        {"type": "integer", "enum": [1]},
        {"type": "number", "format": "email"},
        {"type": "number", "minLength": 1},
        {"type": "boolean", "minimum": 0},
        {"type": "boolean", "enum": [True]},
        {"type": "string", "properties": {}},
        {"type": "string", "allOf": []},
        {"type": "string", "items": {}},
    ],
)
def test_unsupported_property_forms_rejected(prop):
    bad_schema(schema(a=prop))


@pytest.mark.parametrize(
    "prop",
    [
        {"type": "string", "minLength": -1},
        {"type": "string", "minLength": 1.5},
        {"type": "string", "minLength": True},
        {"type": "string", "maxLength": "5"},
        {"type": "string", "minLength": 5, "maxLength": 2},
        {"type": "number", "minimum": True},
        {"type": "number", "minimum": "0"},
        {"type": "number", "minimum": math.nan},
        {"type": "number", "maximum": math.inf},
        {"type": "number", "minimum": 5, "maximum": 1},
        {"type": "integer", "default": 1.5},
        {"type": "integer", "default": True},
        {"type": "number", "default": True},
        {"type": "number", "default": math.nan},
        {"type": "number", "default": math.inf},
        {"type": "number", "default": "1"},
        {"type": "number", "minimum": 5, "default": 1},
        {"type": "number", "maximum": 5, "default": 6},
        {"type": "boolean", "default": 0},
        {"type": "boolean", "default": "true"},
        {"type": "string", "default": 5},
        {"type": "string", "minLength": 3, "default": "ab"},
        {"type": "string", "maxLength": 1, "default": "ab"},
        {"type": "string", "format": "email", "default": "nope"},
        {"type": "string", "format": "date", "default": "2024-13-01"},
        {"type": "string", "enum": ["a", "b"], "default": "c"},
        {"type": "string", "oneOf": [{"const": "a", "title": "A"}], "default": "A"},
        {"type": "array", "items": {"type": "string", "enum": ["a"]}, "default": "a"},
        {"type": "array", "items": {"type": "string", "enum": ["a"]}, "default": ["b"]},
        {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "default": ["a", "a"]},
        {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "minItems": 2, "default": ["a"]},
        {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "maxItems": 1,
         "default": ["a", "b"]},
        {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "minItems": -1},
        {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "minItems": 2, "maxItems": 1},
        {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "minItems": 3},
        {"type": "array", "items": {"type": "string", "enum": ["a"]}, "maxItems": True},
    ],
)
def test_bad_keyword_values_and_defaults_rejected(prop):
    bad_schema(schema(a=prop))


def test_deeply_nested_or_non_json_values_rejected():
    bad_schema(schema(a={"type": "string", "default": {"x": 1}}))
    bad_schema(schema(a={"type": "string", "default": ("a",)}))
    bad_schema(schema(a={"type": "string", "enum": ("a",)}))
    bad_schema(schema(a={"type": "string", "title": object()}))


@pytest.mark.parametrize(
    "name",
    [
        "password", "Password", "user_password", "userPassword", "passwd", "passphrase", "pass phrase",
        "pin", "PIN", "pin_code", "apiKey", "api_key", "API_KEY", "APIKey", "api-key", "api key",
        "apikey", "access_token", "accessToken", "access-token", "token", "authToken", "refresh_tokens",
        "client-secret", "clientSecret", "secret", "private key", "privateKey", "private_key",
        "secret_key", "ssh-key", "cvv", "CVV", "cvc", "cvv2", "cardNumber", "card_number", "card number",
        "creditCard", "credit-card", "otp", "passcode", "ＰＡＳＳＷＯＲＤ",
    ],
)
def test_secret_like_property_names_rejected(name):
    bad_schema(schema(**{name: {"type": "string"}}))


@pytest.mark.parametrize(
    "name",
    [
        "tokenizer", "max_tokens", "maxTokens", "shipping", "keyboard", "secretary", "spinner", "card_color",
        "name", "email", "pinned", "passenger", "passport_country", "keyword", "monkey", "turkey",
        "primary_key", "public_key", "tokens", "compass", "bypass", "cardigan",
    ],
)
def test_innocent_property_names_accepted(name):
    FormRequest("m", schema(**{name: {"type": "string"}}))


def test_secret_like_titles_rejected_and_innocent_titles_accepted():
    bad_schema(schema(a={"type": "string", "title": "Your Password"}))
    bad_schema(schema(a={"type": "string", "title": "API key"}))
    bad_schema(schema(a={"type": "string", "title": "credit card number"}))
    FormRequest("m", schema(a={"type": "string", "title": "Maximum tokens"}))
    FormRequest("m", schema(a={"type": "string", "title": "Favorite card color"}))
    FormRequest("m", schema(a={"type": "string", "title": "Keyboard layout"}))


# --- URL rules ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "https://example.com/path?q=1#frag",
        "https://example.com:8443/x",
        "https://sub.example.co.uk./",
        "HTTPS://Example.COM/x",
        "https://192.168.0.1/x",
        "https://[2001:db8::1]:443/x",
        "http://localhost",
        "http://localhost:3000/cb",
        "http://127.0.0.1:8080/x",
        "http://[::1]:8080/x",
        "https://localhost/x",
    ],
)
def test_valid_urls(url):
    assert UrlRequest("m", url).url == url


@pytest.mark.parametrize(
    "url",
    [
        "",
        "example.com",
        "/relative/path",
        "//example.com/x",
        "https:example.com",
        "https:///x",
        "https://",
        "ftp://example.com",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "data:text/html,hi",
        "http://example.com",
        "http://localhost.evil.com",
        "http://127.0.0.1.evil.com",
        "http://localhost@evil.com",
        "http://127.0.0.2",
        "http://localhost.",
        "http://[::2]",
        "http://[0:0:0:0:0:0:0:1]",
        "https://user@example.com",
        "https://user:pw@example.com",
        "https://example.com@evil.com",
        "https://:@example.com",
        "https://example.com:0/",
        "https://example.com:65536/",
        "https://example.com:99999999/",
        "https://example.com:abc/",
        "https://example.com:/",
        "https://example.com:-1/",
        "https://example.com:+80/",
        "https://exa mple.com",
        "https://example.com/a b",
        " https://example.com",
        "https://example.com ",
        "https://example.com\n",
        "https://example.com/\tx",
        "https://example.com/\x00",
        "https://example.com/\x7f",
        "https://example.com\\@evil.com",
        "https://example.com\\evil",
        "https://example.com/ x",
        "https://example.com/ ",
        "https://exämple.com",
        "https://example.com/é",
        "https://.example.com",
        "https://example..com",
        "https://exa_mple$.com",
        "https://[::1",
        "https://[zzz]/",
        "https://[::1]x/",
        "https://[fe80::1%25eth0]/",
        None,
        5,
    ],
)
def test_invalid_urls(url):
    with pytest.raises(ValueError):
        UrlRequest("m", url)  # type: ignore[arg-type]


# --- parse_answer: form -------------------------------------------------------------

FORM = FormRequest(
    "m",
    {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 2, "maxLength": 5},
            "mail": {"type": "string", "format": "email"},
            "site": {"type": "string", "format": "uri"},
            "day": {"type": "string", "format": "date"},
            "when": {"type": "string", "format": "date-time"},
            "age": {"type": "integer", "minimum": 0, "maximum": 130},
            "score": {"type": "number", "minimum": 0, "maximum": 10},
            "ok": {"type": "boolean"},
            "color": {"type": "string", "enum": ["Red", "Green"]},
            "tone": {"type": "string", "oneOf": [{"const": "a", "title": "A"}, {"const": "b", "title": "B"}]},
            "tags": {"type": "array", "minItems": 1, "maxItems": 2,
                     "items": {"type": "string", "enum": ["x", "y", "z"]}},
            "titled": {"type": "array", "items": {"anyOf": [{"const": "p", "title": "P"}]}},
        },
        "required": ["name"],
    },
).to_wire()


def accept(content):
    return {"action": "accept", "content": content}


def rejected(answer, wire=FORM):
    with pytest.raises(MCPError) as info:
        parse_answer(wire, answer)
    assert info.value.code == INVALID_PARAMS
    return info.value


def test_accept_valid_content_from_mapping_and_sdk_result():
    content = {
        "name": "Bob", "mail": "bob@example.com", "site": "https://example.com/x", "day": "2024-02-29",
        "when": "2024-02-29T23:59:60+09:00", "age": 30, "score": 2.5, "ok": True, "color": "Red",
        "tone": "b", "tags": ["x", "z"], "titled": ["p"],
    }
    expected = ElicitAnswer("accept", content)
    assert parse_answer(FORM, accept(content)) == expected
    result = mt.ElicitResult(action="accept", content=content)
    assert parse_answer(FORM, result) == expected
    assert parse_answer(FORM, {"action": "accept", "content": {"name": "Bob"}}).content == {"name": "Bob"}


@pytest.mark.parametrize(
    "mail",
    [
        "first.last@example.com",
        '"first last"@example.com',
        '"first@last"@example.com',
        r'"first\"last"@example.com',
        '"' + "a" * 62 + '"@example.com',
    ],
)
def test_accept_email_local_parts(mail):
    content = {"name": "Bob", "mail": mail}
    assert parse_answer(FORM, accept(content)) == ElicitAnswer("accept", content)


@pytest.mark.parametrize(
    "mail",
    [
        "first last@example.com",
        '"first last@example.com',
        '"first last"@example',
        '"' + "a" * 63 + '"@example.com',
        '"first last"@' + ".".join(["a" * 60] * 4),
    ],
)
def test_reject_invalid_email_local_parts_and_domains(mail):
    error = rejected(accept({"name": "Bob", "mail": mail}))
    assert mail not in str(error)


def test_answer_is_a_deep_copy():
    content = {"name": "Bob", "tags": ["x"]}
    answer = parse_answer(FORM, accept(content))
    content["tags"].append("y")
    content["name"] = "Eve"
    assert answer.content == {"name": "Bob", "tags": ["x"]}
    answer.content["tags"].append("z")  # type: ignore[union-attr]
    again = parse_answer(FORM, accept({"name": "Bob", "tags": ["x"]}))
    assert again.content == {"name": "Bob", "tags": ["x"]}


@pytest.mark.parametrize(
    "uri",
    [
        "foo:",
        "http:",
        "about:blank",
        "file:///tmp/report",
        "https://example.com:8443",
        "https://example.com:/report",
        "https://[2001:db8::1]:8443/report",
        "https://reporter:team@example.com/report",
        "https://example.com/report:current?q=section:one#page:two",
    ],
)
def test_form_uri_accepts_valid_uris(uri):
    content = {"name": "Bob", "site": uri}
    assert parse_answer(FORM, accept(content)).content == content


@pytest.mark.parametrize(
    "uri",
    ["https://example.com:abc/report", "https://[2001:db8::1]:abc", "https://example.com:+8443"],
)
def test_form_uri_rejects_nonnumeric_ports(uri):
    rejected(accept({"name": "Bob", "site": uri}))


def test_whole_content_must_be_a_dict():
    for content in (None, [], "x", 5, [("name", "Bob")]):
        rejected(accept(content))
    rejected({"action": "accept"})
    rejected(mt.ElicitResult(action="accept"))


@pytest.mark.parametrize(
    "content",
    [
        {},
        {"mail": "a@example.com"},  # required name missing
        {"name": "Bob", "extra": "x"},
        {"name": "Bob", 1: "x"},
        {"name": None},
        {"name": 5},
        {"name": "B"},
        {"name": "toolong"},
        {"name": "Bob", "mail": "not-an-email"},
        {"name": "Bob", "mail": "a@b"},
        {"name": "Bob", "mail": "a@@example.com"},
        {"name": "Bob", "mail": "a@example.com\n"},
        {"name": "Bob", "mail": ".a@example.com"},
        {"name": "Bob", "mail": "a..b@example.com"},
        {"name": "Bob", "mail": "a@-example.com"},
        {"name": "Bob", "site": "example.com"},
        {"name": "Bob", "site": "https://exa mple.com"},
        {"name": "Bob", "site": ""},
        {"name": "Bob", "day": "2024-02-30"},
        {"name": "Bob", "day": "2024-2-3"},
        {"name": "Bob", "day": "20240203"},
        {"name": "Bob", "day": "2024-02-03\n"},
        {"name": "Bob", "day": "٢٠٢٤-02-03"},
        {"name": "Bob", "when": "2024-02-03"},
        {"name": "Bob", "when": "2024-02-03T10:00:00"},
        {"name": "Bob", "when": "2024-02-03 10:00:00Z"},
        {"name": "Bob", "when": "2024-02-03T25:00:00Z"},
        {"name": "Bob", "when": "2024-02-03T10:61:00Z"},
        {"name": "Bob", "when": "2024-02-03T10:00:61Z"},
        {"name": "Bob", "when": "2024-02-03T10:00:00+24:00"},
        {"name": "Bob", "when": "2024-02-03T10:00:00+09:60"},
        {"name": "Bob", "when": "2024-02-30T10:00:00Z"},
        {"name": "Bob", "age": 1.5},
        {"name": "Bob", "age": True},
        {"name": "Bob", "age": "3"},
        {"name": "Bob", "age": -1},
        {"name": "Bob", "age": 131},
        {"name": "Bob", "score": True},
        {"name": "Bob", "score": False},
        {"name": "Bob", "score": math.nan},
        {"name": "Bob", "score": math.inf},
        {"name": "Bob", "score": -math.inf},
        {"name": "Bob", "score": 10.5},
        {"name": "Bob", "score": "1"},
        {"name": "Bob", "ok": 1},
        {"name": "Bob", "ok": "true"},
        {"name": "Bob", "color": "Blue"},
        {"name": "Bob", "color": "red"},
        {"name": "Bob", "color": ["Red"]},
        {"name": "Bob", "tone": "A"},
        {"name": "Bob", "tags": []},
        {"name": "Bob", "tags": "x"},
        {"name": "Bob", "tags": ["x", "y", "z"]},
        {"name": "Bob", "tags": ["x", "x"]},
        {"name": "Bob", "tags": ["w"]},
        {"name": "Bob", "tags": [1]},
        {"name": "Bob", "tags": ("x",)},
        {"name": "Bob", "titled": ["q"]},
    ],
)
def test_invalid_form_content_rejected_with_invalid_params(content):
    rejected(accept(content))


def test_integer_valued_float_counts_as_integer_but_bool_never_a_number():
    assert parse_answer(FORM, accept({"name": "Bob", "age": 3.0})).content["age"] == 3.0  # type: ignore[index]
    rejected(accept({"name": "Bob", "age": True}))
    rejected(accept({"name": "Bob", "score": True}))


def test_unknown_property_is_rejected_even_when_schema_has_no_such_name():
    rejected(accept({"name": "Bob", "__proto__": "x"}))


def test_error_messages_do_not_contain_user_values():
    secret = "S3CR3T-VALUE-xyz"
    cases = [
        {"name": secret},                       # too long
        {"name": "Bob", "mail": secret},        # bad email
        {"name": "Bob", "color": secret},       # not in enum
        {"name": "Bob", secret: "x"},           # unknown property
        {"name": "Bob", "tags": [secret]},
        {"name": "Bob", "day": secret},
        {"name": "Bob", "age": secret},
        {"name": "Bob", "site": secret},
    ]
    for content in cases:
        err = rejected(accept(content))
        text = f"{err.message} {err.data} {err!r} {err.error}"
        assert secret not in text
    err = rejected({"action": secret})
    assert secret not in f"{err.message} {err.data} {err!r}"
    err = rejected(secret)
    assert secret not in f"{err.message} {err.data} {err!r}"


def test_required_empty_string_is_present():
    wire = form(a={"type": "string"}).to_wire()
    wire["params"]["requestedSchema"]["required"] = ["a"]
    assert parse_answer(wire, accept({"a": ""})).content == {"a": ""}
    rejected(accept({}), wire)


def test_valid_dates_and_datetimes():
    wire = form(d={"type": "string", "format": "date"}, t={"type": "string", "format": "date-time"}).to_wire()
    for d in ("2024-02-29", "1999-12-31", "0001-01-01"):
        parse_answer(wire, accept({"d": d}))
    for t in ("2024-02-29T10:00:00Z", "2024-02-29t10:00:00z", "2024-02-29T10:00:00.123456-05:30",
              "2024-02-29T23:59:59+23:59"):
        parse_answer(wire, accept({"t": t}))
    rejected(accept({"d": "2023-02-29"}), wire)


# --- parse_answer: actions ------------------------------------------------------------


@pytest.mark.parametrize("action", ["decline", "cancel"])
def test_decline_and_cancel_drop_content_even_if_invalid(action):
    for content in ({"name": "Bob"}, {"junk": object()}, None, "x"):
        assert parse_answer(FORM, {"action": action, "content": content}) == ElicitAnswer(action)
    assert parse_answer(FORM, mt.ElicitResult(action=action, content={"name": "Bob"})) == ElicitAnswer(action)
    assert parse_answer(FORM, {"action": action}).to_json() == {"action": action}


def test_url_mode_drops_content_for_every_action():
    wire = UrlRequest("m", "https://example.com").to_wire()
    for action in ("accept", "decline", "cancel"):
        answer = parse_answer(wire, {"action": action, "content": {"x": 1}})
        assert answer == ElicitAnswer(action)
        assert answer.content is None
    assert parse_answer(wire, mt.ElicitResult(action="accept", content={"x": "y"})) == ElicitAnswer("accept")
    assert parse_answer(wire, {"action": "accept"}).accepted


@pytest.mark.parametrize("answer", [None, 5, "accept", [], ("accept",), {}, {"action": None}, {"action": 1},
                                    {"action": "ACCEPT"}, {"action": "maybe"}, {"action": ["accept"]},
                                    {"content": {"name": "Bob"}}])
def test_bad_answer_shape_or_action_rejected(answer):
    rejected(answer)
    rejected(answer, UrlRequest("m", "https://example.com").to_wire())


def test_bad_request_wire_is_invalid_params_not_a_crash():
    rejected({"action": "accept", "content": {}}, {"method": "elicitation/create", "params": {"mode": "x"}})
    rejected({"action": "decline"}, "garbage")  # type: ignore[arg-type]


# --- require_modes ----------------------------------------------------------------------

FORM_WIRE = form(a={"type": "string"}).to_wire()
URL_WIRE = UrlRequest("m", "https://example.com").to_wire()


def missing(caps, requests):
    with pytest.raises(MCPError) as info:
        require_modes(caps, requests)
    assert info.value.code == MISSING_CAPABILITY
    return info.value.data["requiredCapabilities"]


def test_no_requests_does_nothing():
    require_modes({}, [])
    require_modes({"elicitation": {}}, iter(()))
    require_modes(None, [])  # type: ignore[arg-type]


def test_empty_object_means_form_only():
    require_modes({"elicitation": {}}, [FORM_WIRE])
    assert missing({"elicitation": {}}, [URL_WIRE]) == {"elicitation": {"url": {}}}


def test_declared_modes():
    both = {"elicitation": {"form": {}, "url": {}}}
    require_modes(both, [FORM_WIRE, URL_WIRE])
    require_modes({"elicitation": {"form": {}}}, [FORM_WIRE])
    require_modes({"elicitation": {"url": {}}}, [URL_WIRE])
    require_modes({"elicitation": {"url": {"x": 1}}}, [URL_WIRE])
    assert missing({"elicitation": {"url": {}}}, [FORM_WIRE]) == {"elicitation": {"form": {}}}
    assert missing({"elicitation": {"form": {}}}, [URL_WIRE]) == {"elicitation": {"url": {}}}


def test_missing_reports_every_needed_mode():
    expected = {"elicitation": {"form": {}, "url": {}}}
    assert missing({}, [FORM_WIRE, URL_WIRE]) == expected
    assert missing({"elicitation": {"form": {}}}, [FORM_WIRE, URL_WIRE]) == expected
    assert missing({"elicitation": {"url": {}}}, [FORM_WIRE, URL_WIRE]) == expected
    assert missing({}, [URL_WIRE, FORM_WIRE, URL_WIRE]) == expected


@pytest.mark.parametrize(
    "caps",
    [
        {},
        {"extensions": {}},
        {"elicitation": None},
        {"elicitation": []},
        {"elicitation": "form"},
        {"elicitation": 1},
        {"elicitation": {"other": {}}},  # unknown keys only: neither mode
        {"elicitation": {"form": None, "url": None}},
        {"elicitation": {"form": True, "url": []}},
        {"elicitation": {"form": 0}},
        None,
        "elicitation",
    ],
)
def test_no_modes_when_declaration_is_missing_or_malformed(caps):
    assert missing(caps, [FORM_WIRE]) == {"elicitation": {"form": {}}}
    assert missing(caps, [URL_WIRE]) == {"elicitation": {"url": {}}}


def test_form_declared_as_non_object_does_not_count_but_url_object_does():
    caps = {"elicitation": {"form": True, "url": {}}}
    assert missing(caps, [FORM_WIRE]) == {"elicitation": {"form": {}}}
    require_modes(caps, [URL_WIRE])


def test_unknown_keys_next_to_a_mode_are_ignored():
    require_modes({"elicitation": {"form": {}, "other": {}}}, [FORM_WIRE])


def test_require_modes_does_not_mutate_inputs_and_accepts_generators():
    caps = {"elicitation": {"form": {}}}
    before = copy.deepcopy(caps)
    require_modes(caps, (w for w in [FORM_WIRE]))
    assert caps == before


def test_malformed_request_wire_is_a_value_error():
    with pytest.raises(ValueError):
        require_modes({"elicitation": {}}, [{"method": "elicitation/create", "params": {"mode": "x"}}])
