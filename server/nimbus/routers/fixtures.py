"""``/fixtures``: the grading fixtures this user keeps in Nimbus
(:mod:`nimbus.agentjobs.fixture_store`).

Uploading and reading content back take the user's own sign-in. An MCP key acts as its user
everywhere else, but not here: what a tool is given or answers goes through a model, and a
hidden test that has been there is no longer hidden. A key may list them.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from nimbus.agentjobs.benches import BenchStore
from nimbus.agentjobs.evidence import recorder
from nimbus.agentjobs.fixture_store import FixtureFiles, FixtureStore
from nimbus.auth import MCP_GRANT_SCOPE_KEY
from nimbus.config import Settings, get_settings
from nimbus.errors import BadRequestError, ForbiddenError
from nimbus.routers.benches import get_bench_store

logger = logging.getLogger(__name__)
router = APIRouter(tags=["fixtures"])


class FixturesUnavailableError(BadRequestError):
    code = "fixtures_unavailable"


def find_fixture_store(
    settings: Settings = Depends(get_settings), benches: BenchStore = Depends(get_bench_store)
) -> FixtureStore | None:
    """The caller's fixtures; ``None`` on a server with nowhere to keep them."""
    if not settings.fixture_bucket:
        return None
    files = FixtureFiles(settings.fixture_bucket, settings.aws_region, tenant=benches.tenant)
    return FixtureStore(benches.table, files)


def get_fixture_store(
    store: FixtureStore | None = Depends(find_fixture_store),
) -> FixtureStore:
    if store is None:
        raise FixturesUnavailableError("This server has no bucket to keep fixtures in")
    return store


def signed_in_only(request: Request) -> None:
    if request.scope.get(MCP_GRANT_SCOPE_KEY) is not None:
        raise ForbiddenError(
            "A fixture's content takes your own sign-in, not an MCP key: use nimbus bench fixture"
        )


class FixtureUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, max_length=100)
    #: ``{path: {"content": base64, "executable": bool}}``; checked by the store, whose
    #: refusals quote no content.
    files: dict[str, Any]


@router.post("/fixtures", status_code=201, dependencies=[Depends(signed_in_only)])
def add_fixture(
    request: Request,
    response: Response,
    body: FixtureUpload = Body(...),
    store: FixtureStore = Depends(get_fixture_store),
) -> dict[str, Any]:
    """Keep a fixture's files. The same files again are the fixture already kept (200)."""
    by = recorder(getattr(request.state, "user", None))
    fixture, added = store.add(body.files, label=body.label, added_by=by)
    if not added:
        response.status_code = 200
    return {**fixture, "added": added}


@router.get("/fixtures")
def list_fixtures(store: FixtureStore = Depends(get_fixture_store)) -> dict[str, Any]:
    """The caller's fixtures, newest first: ids, labels, counts and sizes, no file's name."""
    return {"items": store.list()}


@router.get("/fixtures/{fixture_id}/content", dependencies=[Depends(signed_in_only)])
def read_fixture(
    fixture_id: str,
    request: Request,
    response: Response,
    store: FixtureStore = Depends(get_fixture_store),
) -> dict[str, Any]:
    """A fixture's files, to the user whose it is. Each read is logged."""
    files = store.content(fixture_id)
    user = getattr(request.state, "user", None) or {}
    logger.info("Fixture %s was read by %s", fixture_id, user.get("sub") or "local")
    response.headers["Cache-Control"] = "no-store"
    return {"id": fixture_id, "files": files}
