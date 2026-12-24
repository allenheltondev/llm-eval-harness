import copy

from nimbus.agentjobs.trajectory_alignment import align_timelines


def ev(i, t, target, **kw):
    return {"id": i, "type": t, "target": target, **kw}


def test_inserted_step_preserved():
    l = [ev(1, "read", "a.py"), ev(2, "edit", "a.py")]
    r = [ev(1, "read", "./a.py"), ev(9, "command", "ls"), ev(2, "edit", "a.py")]
    out = align_timelines(l, r)
    assert [x["match"] for x in out["rows"]] == ["matched", "right_only", "matched"]
    assert out["first_divergence_index"] == 1
    assert not any(x["ambiguous"] for x in out["rows"])


def test_same_target_different_type_no_match():
    out = align_timelines([ev(1, "read", "a")], [ev(1, "edit", "a")])
    assert [x["match"] for x in out["rows"]] == ["left_only", "right_only"]


def test_repeated_calls_ambiguous_and_inputs_unmutated():
    l = [ev(1, "read", "a"), ev(2, "read", "a")]
    r = [ev(3, "read", "a"), ev(4, "read", "a"), ev(5, "read", "a")]
    snap = copy.deepcopy((l, r))
    out = align_timelines(l, r)
    assert [x["match"] for x in out["rows"]] == ["matched", "matched", "right_only"]
    assert out["rows"][0]["ambiguous"] and "Ambiguous" in out["rows"][0]["explanation"]
    assert (l, r) == snap


def test_parallel_same_timestamp_order_kept():
    l = [ev(1, "read", "b", timestamp="t"), ev(2, "read", "a", timestamp="t")]
    out = align_timelines(l, l)
    assert [x["left"]["id"] for x in out["rows"]] == [1, 2]
    assert out["first_divergence_index"] is None


def test_failures_and_retries():
    l = [ev(1, "command", "x", status="failed"), ev(2, "command", "x", status="success")]
    out = align_timelines(l, [])
    assert out["jumps"]["failures"] == [0]
    assert out["jumps"]["retries"] == [1]


def test_empty_lanes():
    assert align_timelines([], [])["first_divergence_index"] is None
    out = align_timelines([ev(1, "read", "a")], [])
    assert out["first_divergence_index"] == 0 and out["rows"][0]["match"] == "left_only"


def test_summary_only():
    a = {"evidence_level": "step_summary", "steps": [{"kind": "plan"}, {"kind": "implement"}]}
    out = align_timelines(a, a)
    assert out["summary_only"] and "counts" in out["explanation"]
    assert [x["key"] for x in out["rows"]][0] == ["plan", ""]


def test_bounded():
    big = [ev(i, "read", f"f{i}") for i in range(30)]
    out = align_timelines(big, big, max_events=10)
    assert len(out["rows"]) == 10
    assert out["bounded"] == {"truncated": True, "limit": 10, "left_total": 30, "right_total": 30}
    assert out["lanes"]["left"]["total"] == 30
