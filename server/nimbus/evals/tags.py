"""Tags on evaluations: short labels to slice the history by.

An evaluation's tags are the request's ``tags`` followed by its suite's
``tags``, duplicates dropped (first one wins). They are kept in the stored
``config`` JSON as ``config["tags"]`` rather than in a column of their own, so
both history backends and the cloud lane carry them with no schema change, and
an evaluation recorded before tags existed reads as having none.

``repo:owner/name`` and ``suite:my-suite`` are the conventional shapes (the CLI
adds both on its own; see ``docs/cli.md``), which is why ``:``, ``/`` and ``@``
are allowed after the first character.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated, Any

from pydantic import AfterValidator, Field, StringConstraints

#: The most tags one request, one suite, or one evaluation may carry.
MAX_TAGS = 20
MAX_TAG_LENGTH = 100
TAG_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/@-]*$"

Tag = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_TAG_LENGTH, pattern=TAG_PATTERN)
]


def dedupe(tags: Iterable[str]) -> list[str]:
    """``tags`` with repeats dropped, in first-seen order."""
    return list(dict.fromkeys(tags))


#: A ``tags`` field: at most :data:`MAX_TAGS` valid tags, repeats dropped.
Tags = Annotated[list[Tag], Field(max_length=MAX_TAGS), AfterValidator(dedupe)]


def stored(config: dict[str, Any] | None) -> list[str]:
    """The tags kept in an evaluation's stored config; ``[]`` when it has none."""
    value = (config or {}).get("tags")
    if not isinstance(value, list):
        return []
    return [tag for tag in value if isinstance(tag, str)]


def has_all(config: dict[str, Any] | None, wanted: Iterable[str] | None) -> bool:
    """Whether an evaluation's stored config carries every tag in ``wanted``."""
    return set(wanted or ()) <= set(stored(config))
