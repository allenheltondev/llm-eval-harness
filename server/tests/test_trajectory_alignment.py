import copy

from nimbus.agentjobs.trajectory_alignment import align_timelines


def ev(i, t, target, **kw):
    return {"id": i, "type": t, "target": target, **kw}


def test_inserted_step_and_order():
    a = [ev(1, "read", "a.py"), ev(2, "edit", "a.py")]
    b = [ev(1, "read", "./a.py"), ev(9, "command", "ls"), ev(2, "edit", "a.py")]
    r = align_timelines(a, b)
    assert [x["match"] for x in r["rows"]] == ["matched", "right_only", "matched"]
    assert r["first_divergence_index"] == 1
    assert [x["right"]["id"] for x in r["rows"]] == [1, 9, 2]


def test_same_target_different_type_no_match():
    r = align_timelines([ev(1, "read", "a.py")], [ev(1, "edit", "a.py")])
    assert [x["match"] for x in r["rows"]] == ["left_only", "right_only"]


def test_repeats_ambiguous_and_unique_not():
    a = [ev(1, "read", "a"), ev(2, "read", "a"), ev(3, "edit", "b")]
    b = [ev(4, "read", "a"), ev(5, "read", "a"), ev(6, "edit", "b")]
    r = align_timelines(a, b)
    assert [x["ambiguous"] for x in r["rows"]] == [True, True, False]
    assert r["rows"][0]["left"]["id"] == 1 and r["rows"][0]["right"]["id"] == 4
    assert "mbiguous" in r["rows"][0]["explanation"]
    assert r["first_divergence_index"] is None


def test_parallel_same_timestamp_not_resorted():
    a = [ev(2, "read", "z", timestamp=1), ev(1, "read", "a", timestamp=1)]
    r = align_timelines(a, list(a))
    assert [x["left"]["id"] for x in r["rows"]] == [2, 1]


def test_empty_lanes():
    r = align_timelines([], [ev(1, "read", "a")])
    assert r["first_divergence_index"] == 0 and r["rows"][0]["match"] == "right_only"
    r = align_timelines([], [])
    assert r["rows"] == [] and r["first_divergence_index"] is None


def test_failures_and_retries():
    a = [ev(1, "command", "t", status="failed"), ev(2, "command", "t", status="ok")]
    r = align_timelines(a, [ev(1, "command", "t")])
    assert r["jumps"]["failures"] == [0]
    assert r["jumps"]["retries"] == [1]
    assert align_timelines([ev(1, "read", "a", status="retry")], [])["jumps"]["retries"] == [0]


def test_summary_only():
    a = {"evidence_level": "step_summary", "steps": [{"kind": "plan"}, {"kind": "implement"}]}
    b = {"evidence_level": "aggregate", "steps": [{"kind": "plan"}], "metrics": {"tool_calls": 9}}
    r = align_timelines(a, b)
    assert r["summary_only"] is True
    assert [x["match"] for x in r["rows"]] == ["matched", "left_only"]
    assert "counts" in r["explanation"]
    r = align_timelines({"evidence_level": "identity_only"}, {"evidence_level": "identity_only"})
    assert r["rows"] == [] and r["summary_only"]


def test_bounded_and_unmutated():
    a = [ev(i, "read", f"f{i}") for i in range(700)]
    snap = copy.deepcopy(a)
    r = align_timelines(a, a, max_events=50)
    assert len(r["rows"]) == 50 and r["bounded"] == {
        "truncated": True, "limit": 50, "left_total": 700, "right_total": 700}
    assert r["lanes"]["left"]["total"] == 700
    assert a == snap
