from nimbus.agentjobs.trajectory_metrics import compare_metrics


def test_unavailable_not_zero():
    rows = {r["metric"]: r for r in compare_metrics({}, {})["rows"]}
    assert rows["cost_usd"]["left"] is None and rows["cost_usd"]["delta"] is None
