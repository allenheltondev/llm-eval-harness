import copy
import json
import subprocess
import sys

from nimbus.agentjobs import trajectory_export as te


def comp():
    return {
        "attempts": [
            {"identity": {"attempt_id": "a1"}, "source": "stored",
             "steps": [{"id": "e1", "type": "read", "path": "a.py"},
                       {"id": "e2", "type": "edit", "path": "b.py", "error": "boom <b>"},
                       {"id": "e3", "type": "test", "status": "failed", "output": "x"}]},
            {"identity": {"attempt_id": "a2"}, "source": "stored",
             "events": [{"id": "f1", "type": "read", "path": "a.py"}]},
        ],
        "metrics": [{"metric": "reads", "left": 0, "right": 2, "delta": 2, "delta_percent": None,
                     "source": {"left": "s1", "right": "s2"},
                     "supporting_event_ids": {"left": ["e1", "e2"], "right": ["f1"]}}],
        "flags": [],
    }


def test_filter_and_reset():
    c = comp(); orig = copy.deepcopy(c)
    f = te.filter_comparison(c, action_types=["read", "edit"], errors_only=True)
    assert c == orig
    assert f["counts"]["left"] == {"filtered": 1, "total": 3}
    assert f["counts"]["right"] == {"filtered": 0, "total": 1}
    m = f["metrics"][0]
    assert m["supporting_event_ids"] == {"left": ["e2"], "right": []}
    assert m["supporting_counts"]["left"] == {"filtered": 1, "total": 2}
    reset = te.filter_comparison(c)
    assert reset["counts"]["left"] == {"filtered": 3, "total": 3}
    assert te.filter_comparison(c, file="a.py")["counts"]["left"]["filtered"] == 1


def test_swap_delta():
    s = te.swap_comparison(comp())
    m = s["metrics"][0]
    assert (m["left"], m["right"], m["delta"], m["delta_percent"]) == (2, 0, -2, -100.0)
    assert m["source"] == {"left": "s2", "right": "s1"}
    assert m["supporting_event_ids"]["left"] == ["f1"]
    assert s["attempts"][0]["identity"]["attempt_id"] == "a2"
    z = te.swap_comparison(s)["metrics"][0]
    assert z["delta"] == 2 and z["delta_percent"] is None


def test_share_link():
    r = te.share_link("https://x/app?old=1", comp())
    assert r["ok"] and "left_id=a1" in r["url"] and "right_source=stored" in r["url"]
    assert not r["requires_reattachment"]
    c = comp(); c["attempts"][1]["attachment"] = {"name": "secret.json", "content": "zzz"}
    r = te.share_link("https://x/", c)
    assert r["requires_reattachment"] and "secret" not in r["url"] and "zzz" not in r["url"]
    c["attempts"][0]["accessible"] = False
    r = te.share_link("https://x/", c)
    assert r["ok"] is False and r["url"] is None
    assert r["errors"][0]["code"] == "trajectory_restricted" and "a1" not in json.dumps(r)


def test_exports():
    c = comp()
    c["attempts"][0]["api_key"] = "abc"
    c["attempts"][0]["steps"][0]["note"] = "Authorization: Bearer tok123 sk-abc"
    orig = copy.deepcopy(c)
    j = te.export_json(c)
    assert c == orig
    assert "tok123" not in j and "sk-abc" not in j and '"abc"' not in j and '"output"' not in j
    assert json.loads(j) and j == te.export_json(c)
    h = te.export_html(c)
    assert "http://" not in h and "https://" not in h and "<script" not in h and "src=" not in h
    assert "boom &lt;b&gt;" in h and "boom <b>" not in h


def test_cli_parity():
    payload = {"comparison": comp(), "filters": {"action_types": ["read"]}, "swap": True}
    p = subprocess.run([sys.executable, "-m", "nimbus.agentjobs.trajectory_export"],
                       input=json.dumps(payload), capture_output=True, text=True, check=True)
    expected = te.export_json(te.filter_comparison(
        te.swap_comparison(comp()), action_types=["read"]))
    assert json.loads(p.stdout) == json.loads(expected)
