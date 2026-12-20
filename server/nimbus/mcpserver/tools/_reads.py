"""What the read-only tool modules (history, bench reports, suites) share.

Where the routes are, how an id becomes one path segment, and the argument types the
tools have in common. No route logic: the tools call the routes for that.
"""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote

from pydantic import AfterValidator, Field

#: The API's prefix (``nimbus.main.API_PREFIX``, not imported: main imports the endpoint).
API = "/api/v1"


def _not_only_dots(value: str) -> str:
    if not value.strip("."):
        raise ValueError("an id is not only dots")
    return value


#: A run, evaluation, bench or suite id: one path segment. Never a ``/`` (which would
#: reach another route) or a segment of dots (which a URL would resolve away).
RecordId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=128,
        pattern=r"^[^/\\\s?#%]+$",
        description="The id, as a listing or another tool gave it.",
    ),
    AfterValidator(_not_only_dots),
]

#: A window's bound, as the route takes it: ISO 8601, e.g. ``2026-12-01T00:00:00Z``.
Since = Annotated[
    str | None,
    Field(default=None, description="Optional. Window start, ISO 8601 (default: route's)."),
]
Until = Annotated[
    str | None,
    Field(default=None, description="Optional. Window end, ISO 8601 (default: now)."),
]
Stack = Annotated[
    str | None,
    Field(default=None, description="Optional. Only jobs from this Updraft stack."),
]


def segment(value: str) -> str:
    """``value`` as one URL path segment."""
    return quote(value, safe="")
