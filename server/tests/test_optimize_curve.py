"""Reference tests for #119 (separate from hidden tests)."""
from nimbus.evals.optimize_curve import build_savings_curve

def test_build_savings_curve_exists():
    assert callable(build_savings_curve)
