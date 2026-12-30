"""Secrets are taken out of recorded content (nimbus.redaction)."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

import pytest

from nimbus.redaction import REDACTED, Redactor


def redact(value):
    return Redactor(value)(value)


@pytest.mark.parametrize(
    "key",
    [
        "api_key",
        "apiKey",
        "X-Api-Key",
        "OPENAI_API_KEY",
        "Authorization",
        "proxy-authorization",
        "password",
        "DB_PASSWORD",
        "passwd",
        "client_secret",
        "aws_secret_access_key",
        "private key",
        "token",
        "GITHUB_TOKEN",
        "accessToken",
    ],
)
def test_the_value_under_a_secrets_name_is_removed_at_any_depth(key):
    value = {"calls": [{"headers": {key: "v4lue"}, "path": "/x"}]}
    assert redact(value) == {"calls": [{"headers": {key: REDACTED}, "path": "/x"}]}
    assert redact({key: {"nested": ["v4lue"]}}) == {key: REDACTED}


@pytest.mark.parametrize(
    "key", ["input_tokens", "max_tokens", "path", "author", "password_hint", "secrets_found"]
)
def test_other_names_keep_their_values(key):
    assert redact({key: "v4lue", "n": {key: 12}}) == {key: "v4lue", "n": {key: 12}}


@pytest.mark.parametrize("value", [None, "", True, False])
def test_a_secrets_name_with_nothing_under_it_hides_nothing(value):
    assert redact({"password": value}) == {"password": value}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("login --password=hunter2 --user=bob", "login --password=[redacted] --user=bob"),
        ("https://x.test/?password=hunter2&next=1", "https://x.test/?password=[redacted]&next=1"),
        ("Password = hunter2", "Password = [redacted]"),
        ("password='my hunter2 pass' ok", "password='[redacted]' ok"),
        (r'password="my \"hunter2\" pass" ok', 'password="[redacted]" ok'),
        ("password=b'hunter2')", "password='[redacted]')"),
        ('password := "hunter2"', 'password := "[redacted]"'),
        (":password => 'hunter2'", ":password => '[redacted]'"),
        ('{"password": "hunter2", "user": "bob"}', '{"password": "[redacted]", "user": "bob"}'),
        ('{"password": "hunter2', '{"password": "[redacted]'),
        ('curl -H "Authorization: Bearer hunter2" x', 'curl -H "Authorization: [redacted]" x'),
        ("Authorization: Basic hunter2\nHost: x", "Authorization: [redacted]\nHost: x"),
        ("x-api-key: hunter2", "x-api-key: [redacted]"),
        ("OPENAI_API_KEY=hunter2\nDEBUG=1", "OPENAI_API_KEY=[redacted]\nDEBUG=1"),
    ],
)
def test_a_value_given_to_a_secrets_name_in_text_is_removed(text, expected):
    assert redact(text) == expected
    assert redact([{"note": text}]) == [{"note": expected}]
    # Reading what was already redacted changes nothing.
    assert redact(expected) == expected


def test_json_inside_a_json_string_is_read_through_its_escapes():
    inner = json.dumps({"api_key": "hunter2", "user": "bob"})
    assert json.loads(redact(json.dumps(inner))) == inner.replace("hunter2", REDACTED)


@pytest.mark.parametrize(
    "text",
    [
        "Reset your password by email",
        "the api key is documented elsewhere",
        "input_tokens: 512, max_tokens=99",
        "PASSWORD=\nUSER=bob",
        'password: ""',
        "",
    ],
)
def test_text_that_gives_no_secret_a_value_is_unchanged(text):
    assert redact(text) == text


def test_a_named_secret_is_removed_wherever_else_it_was_recorded():
    record = {
        "input": {"headers": {"Authorization": "Bearer abc-123"}, "api_key": "sk-live-9"},
        "output": "rejected abc-123 (key sk-live-9)",
        "sk-live-9": "a key can repeat it too",
    }
    cleaned = redact(record)
    assert cleaned["output"] == "rejected [redacted] (key [redacted])"
    assert "sk-live-9" not in json.dumps(cleaned)


def test_records_shown_together_share_their_secrets():
    left, right = {"api_key": "sk-live-9"}, {"output": "sk-live-9 expired"}
    clean = Redactor(left, right)
    assert clean(right) == {"output": "[redacted] expired"}


def test_a_secret_inside_a_longer_one_does_not_split_it():
    record = {
        "old": {"api_key": "key-123"},
        "new": {"api_key": "2-key-123-rotated"},
        "output": "tried 2-key-123-rotated, then key-123",
    }
    assert redact(record)["output"] == "tried [redacted], then [redacted]"


def test_a_repeat_is_looked_for_from_six_characters_up():
    record = {"api_key": "abc-12", "token": "ab-12", "output": "abc-12 ab-12"}
    assert redact(record)["output"] == "[redacted] ab-12"


def test_a_secret_that_reads_as_a_word_is_still_a_secret():
    record = {"headers": {"Authorization": "Bearer supersecret"}, "output": "supersecret expired"}
    assert redact(record)["output"] == "[redacted] expired"


def test_a_short_string_or_a_placeholder_is_removed_only_where_it_was_named():
    record = {
        "schema": [{"token": "string"}, {"password": "abc"}, {"secret": "Required"}],
        "output": "abc: a string is required",
    }
    assert redact(record)["output"] == "abc: a string is required"
    assert redact(record)["schema"] == [
        {"token": REDACTED},
        {"password": REDACTED},
        {"secret": REDACTED},
    ]


def test_a_tools_vocabulary_is_not_searched_for_everywhere():
    words = [{"token": f"word-{n:04}"} for n in range(500)]
    record = {"words": words, "output": "word-0001 word-0499"}
    cleaned = redact(record)
    assert cleaned["words"] == [{"token": REDACTED}] * 500
    assert cleaned["output"] == "[redacted] word-0499"


def test_the_copy_is_plain_json_and_the_original_is_untouched():
    when = datetime(2026, 12, 1, tzinfo=UTC)
    record = {1: ("a", {"api_key": "k"}), "at": when, "n": [float("nan"), float("-inf"), 0, 2.5]}
    cleaned = redact(record)
    assert cleaned == {
        "1": ["a", {"api_key": REDACTED}],
        "at": str(when),
        "n": [None, None, 0, 2.5],
    }
    assert json.loads(json.dumps(cleaned, allow_nan=False)) == cleaned
    assert record[1] == ("a", {"api_key": "k"})


@pytest.mark.parametrize(
    "unit", ['password="', "password='x ", 'password: \\"', "password\\", "token ", '"', "\\", "=:"]
)
def test_hostile_text_takes_time_in_proportion_to_its_length(unit):
    started = time.perf_counter()
    redact(unit * 50_000)
    assert time.perf_counter() - started < 5
