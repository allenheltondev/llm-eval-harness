import copy

from nimbus.agentjobs.trajectory_alignment import align_timelines


def ev(i, t, target, **kw):
    return {"id": i, "type": t, "target": target, **kw}


def test_inserted_step_and_path_normalization():
    a = [ev(1, "read", "./a.py"), ev(2, "edit", "b.py")]
    b = [ev(1, "read", "a.py"), ev(9, "test", "pytest"), ev(2, "edit", "b.py")]
    r = align_timelines(a, b)
    assert [x["match"] for x in r["rows"]] == ["matched", "right_only", "matched"]
    assert r["first_divergence_index"] == 1 and r["jumps"]["first_divergence"] == 1
    assert not any(x["ambiguous"] for x in r["rows"])


def test_same_target_different_type_no_match():
    r = align_timelines([ev(1, "read", "a.py")], [ev(1, "edit", "a.py")])
    assert [x["match"] for x in r["rows"]] == ["left_only", "right_only"]


def test_repeated_calls_ambiguous_in_order():
    a = [ev(1, "read", "a"), ev(2, "read", "a")]
    b = [ev(3, "read", "a"), ev(4, "read", "a")]
    r = align_timelines(a, b)
    assert [(x["left"]["id"], x["right"]["id"]) for x in r["rows"]] == [(1, 3), (2, 4)]
    assert all(x["ambiguous"] and "Ambiguous" in x["explanation"] for x in r["rows"])


def test_parallel_same_timestamp_not_resorted():
    a = [ev(1, "read", "z", timestamp="t"), ev(2, "read", "a", timestamp="t")]
    r = align_timelines(a, list(a))
    assert [x["left"]["id"] for x in r["rows"]] == [1, 2]
    assert r["first_divergence_index"] is None


def test_failures_and_retries():
    a = [ev(1, "command", "make", status="failed"), ev(2, "command", "make", status="ok")]
    r = align_timelines(a, [ev(1, "command", "make")])
    assert r["jumps"]["failures"] == [0] and r["jumps"]["retries"] == [1]


def test_empty_lanes():
    r = align_timelines([], [ev(1, "read", "a")])
    assert r["first_divergence_index"] == 0 and r["lanes"]["left"]["total"] == 0
    r = align_timelines([], [])
    assert r["rows"] == [] and r["first_divergence_index"] is None


def test_summary_only():
    a = {"evidence_level": "step_summary", "steps": [{"kind": "plan"}, {"kind": "implement"}]}
    b = {"evidence_level": "aggregate", "steps": [{"kind": "plan"}]}
    r = align_timelines(a, b)
    assert r["summary_only"] and "counts" in r["explanation"]
    assert [x["match"] for x in r["rows"]] == ["matched", "left_only"]


def test_bounded_and_unmutated():
    a = [ev(i, "read", f"f{i}") for i in range(30)]
    snap = copy.deepcopy(a)
    r = align_timelines(a, a[:5], max_events=10)
    assert r["bounded"] == {"truncated": True, "limit": 10, "left_total": 30, "right_total": 5}
    assert len(r["rows"]) == 10 and a == snap
