"""Reference tests for #120 (separate from hidden tests)."""
from nimbus.evals.optimize_export import export_smoke_suite

def test_export_smoke_suite_exists():
    assert callable(export_smoke_suite)
