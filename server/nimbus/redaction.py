"""A document as plain JSON with its secrets taken out, for what people export and share.

A tool call records whatever a model was given and whatever came back, credentials included.
:func:`export` takes them out in two ways:

* **Where a secret is named**, its value is replaced: under a key at any depth (``api_key``,
  ``Authorization``, ``DB_PASSWORD``) and inside a string (``password=…``,
  ``Authorization: Bearer …``, ``"apiKey": "…"``).
* **Where it is repeated** without its name, it is replaced again: an error that quotes the
  key it refused would otherwise undo the first.

Names decide, so this is a safety net and not a guarantee: a secret that nothing names is not
recognised. It errs towards hiding: ``password: str`` in source code loses its ``str``.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

REDACTED = "[redacted]"

#: Names whose value is a secret, when they end a key (``OPENAI_API_KEY``, ``x-api-key``) or
#: name a value in a string. ``token`` and never ``tokens``: those are usage.
_NAMES = r"(?:api|access|private|secret)[-_ ]?keys?|passwords?|passwd|passphrase|secrets?|token"
#: Headers, whose value in a string runs to the end of its line.
_HEADERS = r"authorization|cookies?"

_SECRET_KEY = re.compile(rf"(?:{_NAMES}|{_HEADERS})$", re.IGNORECASE)
_NAMED_VALUE = re.compile(
    rf"""
    (?P<name>  (?P<header> {_HEADERS} ) | (?: {_NAMES} ) )
    (?P<is>    \\*["']? [ \t]* (?: =+>? | :=? ) [ \t]* )   # =, ==, =>, : or :=, after a key's quote
    (?:
        (?P<quote> \\*["'] )                               # quoted: to the same quote, or the end
        (?P<quoted> (?: (?!(?P=quote)) (?: \\. | . ) )+ )
        (?: (?P=quote) | \Z )
      | (?!\\*["'])                                        # bare: to where a value would stop
        (?P<bare> (?(header) [^"'\r\n]+ | [^\s"'&;]+ ) )
    )
    """,
    re.IGNORECASE | re.VERBOSE | re.DOTALL,
)
#: One word of a string: what a repeated secret is recognised by.
_WORD = re.compile(r"""[^\s"'`()\[\]{}<>,;:&|=/\\.]+""")
#: A shorter word than this is too common to blank everywhere it occurs.
_MIN_REPEATED = 6


def export(document: Any, *, sources: Iterable[Any] = ()) -> Any:
    """``document`` as plain JSON that reads back identical, without its secrets.

    ``sources`` are the records it was made from. A secret one of them names is taken out of
    the document wherever it is repeated, even if the part that names it was not copied.
    """
    repeated = {word for record in (document, *sources) for word in _secret_words(record)}
    return _clean(document, repeated)


def _clean(value: Any, repeated: set[str]) -> Any:
    if isinstance(value, Mapping):
        return {
            _clean_text(str(key), repeated): REDACTED
            if _is_secret(key, item)
            else _clean(item, repeated)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple | set | frozenset):
        return [_clean(item, repeated) for item in value]
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None  # JSON has no NaN or infinity
    return _clean_text(str(value), repeated)


def _clean_text(text: str, repeated: set[str]) -> str:
    def hide_named(match: re.Match[str]) -> str:
        quote = match["quote"] or ""
        return f"{match['name']}{match['is']}{quote}{REDACTED}{quote}"

    text = _NAMED_VALUE.sub(hide_named, text)
    if repeated:
        text = _WORD.sub(lambda word: REDACTED if word[0] in repeated else word[0], text)
    return text


def _is_secret(key: Any, value: Any) -> bool:
    """Whether ``key`` names a secret and ``value`` could be one: a blank or a flag is not."""
    if value is None or value == "" or isinstance(value, bool):
        return False
    return _SECRET_KEY.search(str(key)) is not None


def _secret_words(value: Any) -> Iterator[str]:
    """The words of every secret ``value`` names that would be recognised elsewhere: long
    enough and with a digit, as issued credentials are and ordinary words are not."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if _is_secret(key, item):
                yield from _recognisable(json.dumps(item, default=str))
            else:
                yield from _secret_words(item)
    elif isinstance(value, list | tuple | set | frozenset):
        for item in value:
            yield from _secret_words(item)
    elif isinstance(value, str):
        for match in _NAMED_VALUE.finditer(value):
            yield from _recognisable(match["quoted"] or match["bare"])


def _recognisable(secret: str) -> Iterator[str]:
    for word in _WORD.findall(secret):
        if len(word) >= _MIN_REPEATED and any(char.isdigit() for char in word):
            yield word
