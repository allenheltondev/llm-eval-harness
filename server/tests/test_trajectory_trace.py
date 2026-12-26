from nimbus.agentjobs.trajectory_trace import attach_trace, example_trace, validate_trace


def test_example_and_attach_round_trip():
    assert validate_trace(example_trace())["ok"]
    r = attach_trace(None, "left", example_trace())
    assert r["ok"] and r["state"]["left"]["evidence_label"] == "user-supplied"
