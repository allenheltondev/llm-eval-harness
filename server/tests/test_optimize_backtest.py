"""Reference tests for #118 (separate from hidden tests)."""
from nimbus.evals.optimize_backtest import backtest_selection

def test_backtest_selection_exists():
    assert callable(backtest_selection)
