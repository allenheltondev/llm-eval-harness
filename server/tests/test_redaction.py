"""Secrets taken out of an exported document (nimbus.redaction)."""

from __future__ import annotations

import json
import time

import pytest

from nimbus.redaction import REDACTED, export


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
        "db_password",
        "clientSecret",
        "AWS_SECRET_ACCESS_KEY",
        "github_token",
        "Set-Cookie",
    ],
)
def test_a_value_under_a_secrets_name_is_replaced_at_any_depth(key):
    for secret in ("hunter2", 123456, ["hunter2"], {"value": "hunter2"}):
        assert export({"a": [{"b": {key: secret, "c": 1}}]}) == {
            "a": [{"b": {key: REDACTED, "c": 1}}]
        }


@pytest.mark.parametrize(
    "document",
    [
        {"input_tokens": 5, "total_tokens": 9, "max_tokens": 100},
        {"api_key": None, "password": "", "has_password": True, "token": False},
        {"path": "src/auth/password.py", "keyboard": "x", "author": "Bob"},
    ],
)
def test_what_is_not_a_secret_is_left_alone(document):
    assert export(document) == document


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("password=hunter2", "password=[redacted]"),
        ("log in with PASSWORD = hunter2 now", "log in with PASSWORD = [redacted] now"),
        ("pg://db?user=bob&password=hunter2&ssl=1", "pg://db?user=bob&password=[redacted]&ssl=1"),
        ("Host=x;Password=hunter2;Db=y", "Host=x;Password=[redacted];Db=y"),
        ("password='hunter2 with spaces' x", "password='[redacted]' x"),
        ('if password == "hunter2":', 'if password == "[redacted]":'),
        ("'password' => 'hunter2'", "'password' => '[redacted]'"),
        ("GITHUB_TOKEN=hunter2 gh pr list", "GITHUB_TOKEN=[redacted] gh pr list"),
        ("password: hunter2\nuser: bob", "password: [redacted]\nuser: bob"),
        # JSON inside a string, escaped inside another, and cut off before its closing quote.
        ('{"api_key": "hunter2", "n": 1}', '{"api_key": "[redacted]", "n": 1}'),
        (r"{\"api_key\": \"hunter2\", \"n\": 1}", r"{\"api_key\": \"[redacted]\", \"n\": 1}"),
        (r'{"password": "a\"hunter2", "n": 1}', '{"password": "[redacted]", "n": 1}'),
        ('{"api_key": "hunter2', '{"api_key": "[redacted]"'),
        # A header's value is the rest of its line, scheme and all.
        (
            'curl -H "Authorization: Bearer hunter2" https://x.dev',
            'curl -H "Authorization: [redacted]" https://x.dev',
        ),
        ("Cookie: a=1; sid=hunter2\nAccept: */*", "Cookie: [redacted]\nAccept: */*"),
    ],
)
def test_a_value_named_in_a_string_is_replaced_and_the_rest_is_kept(text, kept):
    assert export(text) == kept
    assert export(kept) == kept


@pytest.mark.parametrize(
    "text",
    [
        "tokens: 1500",
        "input_tokens=5, output_tokens=7",
        "the password is required",
        "secretary: Bob",
        'password=""',
        r"\"password\": \"\"",
        "PASSWORD=\nNEXT=1",
        "amazon.nova-pro-v1:0",
    ],
)
def test_text_that_names_no_secret_is_left_alone(text):
    assert export(text) == text


def test_a_secret_repeated_without_its_name_is_replaced_too():
    document = {
        "input": {"headers": {"Authorization": "Bearer sk-live-1234"}},
        "output": "Incorrect API key provided: sk-live-1234. See the docs.",
        "by_key": {"sk-live-1234": 3},
    }
    assert export(document) == {
        "input": {"headers": {"Authorization": REDACTED}},
        "output": "Incorrect API key provided: [redacted]. See the docs.",
        "by_key": {REDACTED: 3},
    }


def test_a_secret_named_only_in_the_source_is_replaced_in_the_document():
    source = {"env": "export API_KEY=sk-live-1234", "outcome": "refused sk-live-1234"}
    assert export({"outcome": source["outcome"]}, sources=[source]) == {
        "outcome": "refused [redacted]"
    }


def test_an_ordinary_word_is_not_blanked_everywhere_for_having_been_a_value():
    document = {
        "schema": {"password": {"type": "string"}},
        "code": "password: str",
        "tokens": [{"token": "abc12"}, {"token": "abc123"}],
        "text": "a string, a str, abc12, abc123",
    }
    # Only what is long enough and has a digit, as an issued credential does.
    assert export(document)["text"] == "a string, a str, abc12, [redacted]"


def test_the_document_is_plain_json_that_reads_back_the_same():
    odd = {1: (1, 2.5), "nan": float("nan"), "inf": [float("-inf")], "set": {3}, "path": b"x"}
    cleaned = export({**odd, "api_key": {b"sk-1"}})
    assert cleaned == {
        "1": [1, 2.5],
        "nan": None,
        "inf": [None],
        "set": [3],
        "path": "b'x'",
        "api_key": REDACTED,
    }
    assert json.loads(json.dumps(cleaned, allow_nan=False)) == cleaned


def test_a_transcript_full_of_secrets_is_cleaned_in_one_pass_over_it():
    """An access log names a different token on every line: work per line, not per secret."""
    log = "\n".join(f"GET /x?token=abc{i}def&y={i} 200" for i in range(20_000))
    hostile = "token" + " " * 50_000 + 'password="' + "\\" * 50_001
    started = time.perf_counter()
    cleaned = export({"log": log, "hostile": hostile})
    assert time.perf_counter() - started < 20  # a fraction of a second; hours if per secret
    assert "abc1def" not in cleaned["log"] and cleaned["log"].count(REDACTED) == 20_000
