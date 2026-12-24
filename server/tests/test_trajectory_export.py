import copy
import json
import subprocess
import sys

from nimbus.agentjobs.trajectory_export import (
    export_html, export_json, filter_comparison, share_link, swap_comparison,
)


def make():
    return {
        "attempts": [
            {"identity": {"attempt_id": "a1"}, "source": "stored", "steps": [
                {"id": "e1", "type": "edit", "path": "a.py"},
                {"id": "e2", "type": "shell", "error": "boom", "input": "x"}]},
            {"identity": {"attempt_id": "b1"}, "source": "stored", "events": [
                {"id": "f1", "type": "edit", "path": "a.py"}]},
        ],
        "metrics": [{"metric": "errors", "left": 0, "right": 2, "delta": 2, "delta_percent": None,
                     "supporting_event_ids": {"left": ["e2"], "right": ["f1"]}},
                    {"metric": "edits", "left": 2, "right": 3, "delta": 1, "delta_percent": 50.0,
                     "supporting_event_ids": {"left": ["e1"], "right": []}}],
        "flags": ["<script>alert(1)</script> http://x.io"],
    }


def test_filter_and_reset():
    c = make(); orig = copy.deepcopy(c)
    f = filter_comparison(c, errors_only=True)
    assert c == orig
    assert f["counts"] == {"left": {"filtered": 1, "total": 2}, "right": {"filtered": 0, "total": 1}}
    assert f["metrics"][0]["supporting_event_ids"] == {"left": ["e2"], "right": []}
    assert f["metrics"][0]["supporting_counts"]["right"] == {"filtered": 0, "total": 1}
    r = filter_comparison(c)
    assert r["counts"]["left"]["filtered"] == 2
    assert r["metrics"][1]["supporting_event_ids"]["left"] == ["e1"]
    assert filter_comparison(c, action_types=["edit"], file="a.py")["counts"]["left"]["filtered"] == 1


def test_swap():
    s = swap_comparison(make())
    assert s["attempts"][0]["identity"]["attempt_id"] == "b1"
    m = s["metrics"][0]
    assert (m["left"], m["right"], m["delta"], m["delta_percent"]) == (2, 0, -2, -100.0)
    assert m["supporting_event_ids"]["left"] == ["f1"]
    assert s["metrics"][1]["delta_percent"] == (2 - 3) / 3 * 100
    z = swap_comparison(swap_comparison(make()))
    assert z["metrics"][0]["delta_percent"] is None


def test_share_link():
    r = share_link("https://h/c", make())
    assert r["ok"] and "left_id=a1" in r["url"] and "right_source=stored" in r["url"]
    assert not r["requires_reattachment"]
    c = make(); c["attempts"][1]["attachment"] = {"name": "secret.json"}
    r = share_link("https://h/c", c)
    assert r["requires_reattachment"] and "secret.json" not in r["url"] and "b1" not in r["url"]
    c = make(); c["attempts"][0]["accessible"] = False
    r = share_link("https://h/c", c)
    assert not r["ok"] and r["url"] is None and r["errors"][0]["code"] == "trajectory_restricted"
    assert "a1" not in json.dumps(r)


def test_exports():
    c = make(); c["attempts"][0]["steps"][0]["note"] = "Authorization: Bearer abc sk-123"
    c["attempts"][0]["api_key"] = "k"
    orig = copy.deepcopy(c)
    j = export_json(c)
    assert c == orig
    assert "abc" not in j and "sk-123" not in j and '"input"' not in j and '"k"' not in j
    assert json.loads(j)["attempts"][0]["api_key"] == "[redacted]"
    assert j == export_json(c)
    h = export_html(c)
    assert "<script" not in h and "http" not in h and "src=" not in h and "&lt;" in h


def test_cli_parity():
    c = make()
    payload = {"comparison": c, "filters": {"errors_only": True}, "swap": True}
    p = subprocess.run([sys.executable, "-m", "nimbus.agentjobs.trajectory_export"],
                       input=json.dumps(payload), capture_output=True, text=True, check=True)
    assert json.loads(p.stdout) == json.loads(
        export_json(swap_comparison(filter_comparison(c, errors_only=True))))
