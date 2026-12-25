"""``/optimize``: export a smoke suite from selected cases, and recheck its report (#120).

Thin routes over :mod:`nimbus.evals.optimize_export`, which holds the logic (and
the refusal codes, returned in the standard error envelope). Both are pure:
they read the suite and report the client sends, and store nothing.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body

from nimbus.evals import optimize_export
from nimbus.evals.schemas import MAX_SUITE_CASES

router = APIRouter(tags=["optimize"])


@router.post("/optimize/export")
def export_smoke(
    suite: dict[str, Any] = Body(...),
    selected_ids: list[str] = Body(..., max_length=MAX_SUITE_CASES),
    required_tags: list[str] = Body(default_factory=list, max_length=20),
):
    """``{suite, report}``: the selected cases as a runnable ``-smoke`` suite, and its report.

    Nothing is saved; the client downloads both. The source suite is not changed.
    """
    constraints = {"required_tags": list(dict.fromkeys(required_tags))} if required_tags else {}
    return optimize_export.export_smoke_suite(suite, selected_ids, constraints=constraints)


@router.post("/optimize/recheck")
def recheck(
    report: dict[str, Any] = Body(...),
    suite: dict[str, Any] = Body(...),
    required_tags: list[str] | None = Body(default=None),
    new_comparisons: list[dict[str, Any]] = Body(default_factory=list),
):
    """Whether ``report`` still describes ``suite``: drift, its reasons, and whether to refresh."""
    return optimize_export.recheck_optimization_report(
        report, suite, new_comparisons=new_comparisons, required_tags=required_tags
    )
