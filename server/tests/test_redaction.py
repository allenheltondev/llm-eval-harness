"""Secrets are taken out of recorded evidence, and the evidence is left in (nimbus.redaction)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from nimbus.redaction import MARKER, Redactor, names_a_secret


def clean(value: Any) -> Any:
    """``value`` without the secrets found in it: plain JSON, and nothing left to find."""
    out = Redactor(value).clean(value)
    assert json.loads(json.dumps(out)) == out
    assert Redactor(out).clean(out) == out
    return out


@pytest.mark.parametrize(
    "key",
    [
        "api_key",
        "apiKey",
        "X-Api-Key",
        "OPENAI_API_KEY",
        "Authorization",
        "Proxy-Authorization",
        "password",
        "DB_PASSWORD",
        "client_secret",
        "secretAccessKey",
        "private_key",
        "access_token",
        "Set-Cookie",
    ],
)
def test_a_key_that_names_a_secret_is_known_however_it_is_spelled(key):
    assert names_a_secret(key)
    assert clean({key: "hunter2-value"}) == {key: MARKER}


@pytest.mark.parametrize(
    "key", ["input_tokens", "max_tokens", "tokenizer", "monkey", "secret_name", "pwd", "author"]
)
def test_other_keys_are_not_taken_for_one(key):
    assert clean({key: "hunter2-value"}) == {key: "hunter2-value"}


def test_secrets_are_found_at_any_depth_and_the_rest_is_kept():
    call = {
        "url": "https://api.example.com/v1",
        "headers": {"Authorization": {"scheme": "Bearer", "value": "abc-123"}, "Accept": "*/*"},
        "batch": [{"api_key": ["k-1111", "k-2222"], "q": "refunds"}, {"api_key": None}],
    }
    assert clean(call) == {
        "url": "https://api.example.com/v1",
        "headers": {"Authorization": MARKER, "Accept": "*/*"},
        # No key was given to the second: there is nothing to hide, and that is evidence.
        "batch": [{"api_key": MARKER, "q": "refunds"}, {"api_key": None}],
    }


def test_a_header_or_variable_listed_by_name_is_one_too():
    listed = [
        {"name": "DB_PASSWORD", "value": "hunter2"},
        {"key": "Authorization", "value": "Bearer abc123"},
        {"name": "AWS_REGION", "value": "us-east-1"},
    ]
    assert [entry["value"] for entry in clean(listed)] == [MARKER, MARKER, "us-east-1"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("password=hunter2", "password=[redacted]"),
        ("user=bob&password=hunter2&mode=fast", "user=bob&password=[redacted]&mode=fast"),
        ("Server=x;Password=hunter2;Database=prod", "Server=x;Password=[redacted];Database=prod"),
        ("mysql --password='hunter 2' -e 'x'", "mysql --password='[redacted]' -e 'x'"),
        ("OPENAI_API_KEY=sk-live-1\nREGION=x", "OPENAI_API_KEY=[redacted]\nREGION=x"),
        ("DB_PASSWORD=p@ss;w0rd&x\nB=1", "DB_PASSWORD=[redacted]\nB=1"),
        ("password=it's; next", "password=[redacted]; next"),
        ('{"api_key": "sk-1", "q": "keep"}', '{"api_key": "[redacted]", "q": "keep"}'),
        ('"{\\"password\\": \\"hunter2\\"}"', '"{\\"password\\": \\"[redacted]\\"}"'),
        ('password="hun\\"ter2" next', 'password="[redacted]" next'),
        # Cut off inside the value: what there is of it is still the secret.
        ('{"password": "hunter2', '{"password": "[redacted]'),
        ("password: hunter2\nuser: bob", "password: [redacted]\nuser: bob"),
        ("password: swordfish", "password: [redacted]"),
        (
            "curl -H 'Authorization: Bearer sk-1.2' https://x",
            "curl -H 'Authorization: [redacted]' https://x",
        ),
        (
            "Authorization: Digest user=a, response=b\nHost: x",
            "Authorization: [redacted]\nHost: x",
        ),
        ("authorization=Bearer abc123 next", "authorization=[redacted] next"),
        ("sent Bearer sk-abcdef123 twice", "sent Bearer [redacted] twice"),
        ("postgres://bob:hunter2@db/app", "postgres://bob:[redacted]@db/app"),
        (
            "git clone https://x-access-token:ghs_1a2b@github.com/acme/app",
            "git clone https://x-access-token:[redacted]@github.com/acme/app",
        ),
    ],
)
def test_a_secret_written_in_text_is_removed_and_the_text_around_it_kept(text, expected):
    assert clean(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "max_tokens=100 input_tokens: 5",
        "http://localhost:3000/path@v1",
        "Bearer authentication is required",
        "def login(password: str, token: str | None) -> None",
        "if password == other:",
        "no password was given",
        "password=",
    ],
)
def test_text_with_no_secret_is_unchanged(text):
    assert clean(text) == text


def test_a_secret_echoed_somewhere_else_is_removed_there_too():
    """The key a tool was given, printed back in its output, a url or another call."""
    transcript = [
        {"input": {"api_key": "sk-live-secret"}, "output": "using sk-live-secret"},
        {"input": {"cmd": "login --password=hunter2"}, "output": {"note": "(hunter2)"}},
        {"input": {"Authorization": "Bearer abc-123"}, "output": ["abc-123", {"abc-123": 1}]},
    ]
    text = json.dumps(clean(transcript))
    for secret in ("sk-live-secret", "hunter2", "abc-123"):
        assert secret not in text


def test_a_secret_that_contains_another_is_removed_whole():
    left = {"api_key": "sk-1234", "token": "sk-1234-long", "seen": "sk-1234-long, sk-1234"}
    assert clean(left)["seen"] == "[redacted], [redacted]"


def test_overlapping_secrets_are_removed_the_same_way_every_time():
    """In one order whatever a set makes of them: a comparison is a pure function."""
    record = {"token": ["b-1a-1", "a-1b-1"], "seen": "b-1a-1b-1"}
    assert clean(record)["seen"] == "b-1[redacted]"


def test_a_secret_in_a_key_is_removed_and_looked_for():
    assert clean({"https://x?password=hunter2": 200, "seen": "hunter2"}) == {
        "https://x?password=[redacted]": 200,
        "seen": MARKER,
    }


def test_a_secret_with_line_breaks_is_found_inside_json_text():
    key = "-----BEGIN KEY-----\nMIIE1\n-----END KEY-----"
    assert clean({"private_key": key, "body": json.dumps({"pem": key})}) == {
        "private_key": MARKER,
        "body": '{"pem": "[redacted]"}',
    }


def test_the_secrets_of_every_record_are_removed_from_each():
    left, right = {"api_key": "sk-shared-1"}, {"output": "sk-shared-1 was used"}
    assert Redactor(left, right).clean(right) == {"output": "[redacted] was used"}


def test_words_that_only_look_like_secrets_do_not_cost_the_evidence():
    """A placeholder or a bit of code beside a secret's name is removed where it stands, not
    from every other string of the attempt."""
    schema = {"properties": {"password": {"type": "string"}}, "about": "a string"}
    assert clean(schema) == {"properties": {"password": MARKER}, "about": "a string"}
    assert clean("Password: incorrect. Login incorrect") == ("Password: [redacted] Login incorrect")
    assert clean("f(auth_token=auth_token) and auth_token") == (
        "f(auth_token=[redacted] and auth_token"
    )
    assert clean("password=**** then ****") == "password=[redacted] then ****"
    assert clean({"api_key": "on", "mode": "on"}) == {"api_key": MARKER, "mode": "on"}


def test_values_json_does_not_have_are_kept_as_they_are_written():
    out = Redactor().clean(
        {"t": (1, 2.5), "f": float("nan"), "none": None, "ok": True, 7: b"x", "s": {"a"}}
    )
    assert out == {
        "t": [1, 2.5],
        "f": "nan",
        "none": None,
        "ok": True,
        "7": "b'x'",
        "s": ["a"],
    }
    assert json.loads(json.dumps(out)) == out


def test_the_record_itself_is_not_changed():
    record = {"api_key": "sk-1", "list": [{"password": "x"}]}
    Redactor(record).clean(record)
    assert record == {"api_key": "sk-1", "list": [{"password": "x"}]}
