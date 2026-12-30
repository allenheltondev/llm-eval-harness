"""Take secrets out of recorded content before it is shown or exported.

A tool transcript holds whatever the model sent and the tool answered, API keys and
passwords included. A :class:`Redactor` copies a record with :data:`REDACTED` in place of:

* the value under a key that names a secret (``api_key``, ``Authorization``,
  ``DB_PASSWORD``), at any depth;
* the value given to such a name inside text (``password=...``, ``Authorization: Bearer
  ...``), JSON held in a string included;
* any repeat, anywhere in the same records, of a string found under such a key: tools echo
  their input.

It goes by names alone. A secret nothing names is not recognised, so this is a safety net
over what was recorded, not a reason to record secrets.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator, Mapping
from typing import Any

#: What stands in for a secret.
REDACTED = "[redacted]"

#: What names a secret, alone or at the end of a longer name (``OPENAI_API_KEY``,
#: ``x-api-key``). Counts such as ``input_tokens`` and ``max_tokens`` do not end in one.
_NAME = r"(?:(?:api|secret|access|private)[ _-]?key|authorization|password|passwd|secret|token)"
_NAMES_A_SECRET = re.compile(rf"{_NAME}$", re.IGNORECASE)
#: A secret's name in text, then its value: quoted (to the closing quote, or to the end of
#: text cut off before it) or bare (one word, after an ``Authorization`` scheme if any).
#: The quotes may be escaped, as in JSON held in a JSON string, or prefixed (``b'...'``).
_ASSIGNED = re.compile(
    rf"""
    (?P<name> {_NAME} [\\"']* [ \t]* [=:][=:>]*+ [ \t]*+)
    (?:
        [bfru]? (?P<quote> \\*["']) (?P<held> (?: \\. | [^\\] )*? ) (?P<end> (?P=quote) | \\?\Z )
      | (?: (?:basic|bearer|digest|token) [ \t]+ )? [^\s"'&]+
    )
    """,
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)
#: How long a string must be before every repeat of it is replaced: a shorter one turns up
#: inside unrelated text.
_MIN_REPEATED = 6
#: What a schema, a form or an ``Authorization`` scheme puts where a secret goes: never one,
#: and too common in ordinary text to replace everywhere.
_PLACEHOLDERS = frozenset(
    {
        "string",
        "number",
        "object",
        "boolean",
        "required",
        "optional",
        "undefined",
        "hidden",
        "secret",
        "password",
        "bearer",
        "digest",
    }
)
#: How many such strings are looked for. A record with more is a tool's vocabulary (a
#: tokenizer's output, say), not credentials; each is still redacted where it was found.
_MAX_REPEATED = 100


class Redactor:
    """Copies records without their secrets.

    Args:
        records: Everything about to be shown together. A string any of them holds under a
            secret's name is removed from all of them.
    """

    def __init__(self, *records: Any) -> None:
        repeated: set[str] = set()
        for text in _named_strings(records):
            if len(repeated) == _MAX_REPEATED:
                break
            repeated.add(text)
        # Longest first: a shorter secret inside a longer one must not split it.
        self._repeated = sorted(repeated, key=len, reverse=True)

    def __call__(self, value: Any) -> Any:
        """``value`` as plain JSON, without its secrets. What JSON has no form for is written
        as text, and a number it cannot write (NaN, an infinity) as ``None``."""
        if value is None or isinstance(value, int):
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, Mapping):
            return {self._text(str(key)): self._under(key, held) for key, held in value.items()}
        if isinstance(value, list | tuple):
            return [self(item) for item in value]
        return self._text(str(value))

    def _under(self, key: Any, value: Any) -> Any:
        # Nothing, or a yes/no, gives nothing away, and hiding it would say a secret was there.
        if value in (None, "", True, False) or not _NAMES_A_SECRET.search(str(key)):
            return self(value)
        return REDACTED

    def _text(self, text: str) -> str:
        text = _ASSIGNED.sub(_hide, text)
        for secret in self._repeated:
            text = text.replace(secret, REDACTED)
        return text


def _hide(match: re.Match[str]) -> str:
    if match["held"] == "":  # quotes around nothing
        return match[0]
    return f"{match['name']}{match['quote'] or ''}{REDACTED}{match['end'] or ''}"


def _named_strings(value: Any) -> Iterator[str]:
    """The strings under secrets' names worth looking for elsewhere: each as it is and by
    word, so the credential in ``Bearer <credential>`` is found on its own too."""
    if isinstance(value, Mapping):
        for key, held in value.items():
            if isinstance(held, str) and _NAMES_A_SECRET.search(str(key)):
                yield from filter(_recognisable, (held, *held.split()))
            else:
                yield from _named_strings(held)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _named_strings(item)


def _recognisable(text: str) -> bool:
    """Whether ``text`` can be replaced wherever it appears without garbling ordinary prose."""
    return len(text) >= _MIN_REPEATED and text.lower() not in _PLACEHOLDERS
