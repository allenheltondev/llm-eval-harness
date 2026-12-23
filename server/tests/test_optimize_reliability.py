"""Reference tests for #116 (separate from hidden tests)."""
from nimbus.evals.optimize_reliability import summarize_case_reliability

def test_summarize_case_reliability_exists():
    assert callable(summarize_case_reliability)
