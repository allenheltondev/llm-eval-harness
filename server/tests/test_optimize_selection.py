"""Reference tests for #117 (separate from hidden tests)."""

from nimbus.evals.optimize_selection import select_budgeted_cases


def test_select_budgeted_cases_exists():
    assert callable(select_budgeted_cases)
