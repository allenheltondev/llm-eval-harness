"""Take secrets out of recorded evidence before it is shown or exported.

A tool transcript holds whatever the tools were given and answered: an ``api_key`` argument,
an ``Authorization`` header, ``password=...`` in a command. :class:`Redactor` copies such a
value as plain JSON with these replaced by :data:`MARKER`:

* anything under a key that names a secret (:func:`names_a_secret`), at any depth, and the
  ``value`` of a ``{"name": "Authorization", "value": ...}`` entry;
* a value written beside such a name in text (``password=...``, ``"api_key": "..."``, an
  ``Authorization:`` header), a ``Bearer`` credential, and the password of a
  ``scheme://user:password@host`` URL;
* every other occurrence of a secret found either way. A tool that echoes the key it was
  given back in its output would otherwise undo the first two.

The stored record is never changed: only the copy is without its secrets.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Mapping
from typing import Any

#: What stands where a secret was.
MARKER = "[redacted]"

#: The names of secrets, however they are spelled or prefixed (``X-Api-Key``, ``openaiApiKey``,
#: ``DB_PASSWORD``). Singular ``token`` only: ``input_tokens`` counts, it does not grant.
_NAME = (
    r"(?:api[_-]?keys?|(?:secret|access|private)[_-]?(?:access[_-]?)?keys?|authorization|"
    r"passwords?|passwd|passphrase|secrets?|token|cookies?|credentials?)"
)
_KEY = re.compile(rf"{_NAME}\s*$", re.IGNORECASE)

#: A name in text, the quote that may close it, and the ``=`` or ``:`` before its value. Not the
#: user of a GitHub clone URL (``https://x-access-token:...@github.com``): see ``_UNNAMED``.
_NAMED = re.compile(
    rf"(?<!://x-access-)(?P<name>{_NAME})\\*[\"']?[ \t]*(?P<separator>:?=(?!=)|:)[ \t]*",
    re.IGNORECASE,
)
_QUOTE = re.compile(r"\\*[\"']")
#: An unquoted value: up to whitespace, a closing quote, or a separator that starts another
#: ``name=value`` (``&``, ``;`` and ``,`` are otherwise part of it: an .env line may hold any).
_BARE = re.compile(
    r"(?:(?:bearer|basic|digest|token)[ \t]+)?"
    r"(?:[^\s\"',;&]|[,;&](?!\s|$|\w[\w.-]*\s*=)|[\"'](?=\w))+",
    re.IGNORECASE,
)
#: Headers whose value is the rest of the line (``Authorization: Digest a=1, b=2``).
_HEADER = re.compile(r"authorization|cookies?", re.IGNORECASE)
_LINE = re.compile(r"[^\r\n\"'\\]+")

#: Secrets that need no name beside them.
_UNNAMED = (
    re.compile(r"(?P<before>://[^\s/:@]*:)(?P<secret>[^\s/@]+)(?=@)"),
    re.compile(r"(?P<before>\bbearer[ \t]+)(?P<secret>(?=\S*\d)[\w.~+/=-]{8,})", re.IGNORECASE),
)

_SCHEME = re.compile(r"^(?:bearer|basic|digest|token)\s+", re.IGNORECASE)
#: What may follow a value in prose or code without being part of it.
_TRAILING = ")]}>.,;:!?"
#: Words found where a secret would be in schemas, code and docs (``password: string``), or
#: where one was already removed.
_PLACEHOLDERS = frozenset(
    ("any", "array", "bool", "boolean", "bytes", "integer", "number", "object", "str", "string")
    + ("basic", "bearer", "password", "secret", "token")
    + ("false", "none", "null", "optional", "redacted", "required", "true")
)


def names_a_secret(key: str) -> bool:
    """Whether a value kept under ``key`` is a secret."""
    return _KEY.search(key) is not None


class Redactor:
    """Copies values out of ``records`` with every secret found in any of them removed."""

    def __init__(self, *records: Any) -> None:
        secrets: set[str] = set()
        for record in records:
            _collect(record, secrets)
        # Longest first, so that a secret containing another is removed whole.
        self._secrets = sorted(secrets, key=lambda secret: (-len(secret), secret))

    def clean(self, value: Any) -> Any:
        """``value`` as plain JSON (it survives a round trip unchanged), without its secrets."""
        if isinstance(value, Mapping):
            secret = _secret_keys(value)
            return {
                self._text(str(key)): MARKER
                if key in secret and not _is_empty(item)
                else self.clean(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple, set, frozenset)):
            return [self.clean(item) for item in value]
        if value is None or isinstance(value, (bool, int)):
            return value
        if isinstance(value, float) and math.isfinite(value):
            return value
        # JSON has no NaN, date or decimal: those are kept as they are written.
        return self._text(str(value))

    def _text(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, MARKER)
        for pattern in _UNNAMED:
            text = pattern.sub(lambda match: match["before"] + MARKER, text)
        parts: list[str] = []
        position = 0
        for start, end, _ in _named_secrets(text):
            parts += [text[position:start], MARKER]
            position = end
        return "".join([*parts, text[position:]])


def _is_placeholder(text: str) -> bool:
    """Whether ``text`` is only a placeholder, bracketed or not: ``[redacted]``, ``****``."""
    word = "".join(character for character in text if character.isalnum()).lower()
    return not word or word in _PLACEHOLDERS


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, (str, list, tuple, Mapping)) and not value)


def _secret_keys(entry: Mapping[Any, Any]) -> set[Any]:
    """The keys of ``entry`` whose values are secrets."""
    keys = {key for key in entry if names_a_secret(str(key))}
    # One header or variable per entry: {"name": "DB_PASSWORD", "value": "..."}.
    label = entry.get("name", entry.get("key"))
    if "value" in entry and isinstance(label, str) and names_a_secret(label):
        keys.add("value")
    return keys


def _collect(value: Any, found: set[str], *, secret: bool = False) -> None:
    """Add to ``found`` every secret in ``value`` distinctive enough to look for elsewhere."""
    if isinstance(value, Mapping):
        secret_keys = _secret_keys(value)
        for key, item in value.items():
            _collect(str(key), found)
            _collect(item, found, secret=secret or key in secret_keys)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _collect(item, found, secret=secret)
    elif value is None or isinstance(value, bool):
        return
    elif secret:
        found.update(_distinctive(str(value)))
    elif isinstance(value, str):
        for pattern in _UNNAMED:
            for match in pattern.finditer(value):
                found.update(_distinctive(match["secret"]))
        for start, end, certain in _named_secrets(value):
            candidate = value[start:end]
            if certain or any(character.isdigit() for character in candidate):
                found.update(_distinctive(candidate))


def _distinctive(secret: str) -> Iterator[str]:
    """The strings that give ``secret`` away. A short word or a placeholder is not one:
    removing ``none`` or ``string`` from every output would damage the evidence, not guard it."""
    secret = secret.strip()
    bare = _SCHEME.sub("", secret)
    for candidate in dict.fromkeys((secret, bare, bare.rstrip(_TRAILING))):
        if _is_placeholder(candidate) or _KEY.fullmatch(candidate):
            continue
        if len(candidate) >= 6 or (len(candidate) >= 4 and not candidate.isalpha()):
            yield candidate
            # The same secret in a string that is itself JSON (a key with line breaks, say).
            yield json.dumps(candidate)[1:-1]


def _named_secrets(text: str) -> Iterator[tuple[int, int, bool]]:
    """The ``(start, end)`` of each value written beside a secret's name, in order, and whether
    it is certainly a secret: ``password: incorrect`` may be prose and ``token=token`` code, so
    those values are removed where they stand but not looked for elsewhere."""
    position = 0
    while (named := _NAMED.search(text, position)) is not None:
        start, end, certain = _value_after(text, named)
        if start < end and (certain or not _is_placeholder(text[start:end])):
            repeats_name = text.endswith(text[start:end].rstrip(_TRAILING), 0, named.end("name"))
            yield start, end, certain and not repeats_name
        position = max(end, named.end())


def _value_after(text: str, named: re.Match[str]) -> tuple[int, int, bool]:
    start = named.end()
    if (quote := _QUOTE.match(text, start)) is not None:
        start = quote.end()
        close = _closing_quote(text, quote.group(), start)
        if close != -1:
            return start, close, True
        # The text was cut off inside the value: what there is of it is still a secret.
    assigned = named["separator"] != ":"
    header = not assigned and _HEADER.fullmatch(named["name"]) is not None
    value = (_LINE if header else _BARE).match(text, start)
    return start, value.end() if value else start, assigned or header


def _closing_quote(text: str, quote: str, position: int) -> int:
    while (found := text.find(quote, position)) != -1:
        if text[found - 1] != "\\":
            return found
        position = found + 1
    return -1
