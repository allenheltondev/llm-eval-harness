import json
import subprocess
import sys

from nimbus.agentjobs.trajectory_export import (
    export_html, export_json, filter_comparison, share_link, swap_comparison)


def make():
    return {
        "attempts": [
            {"identity": {"attempt_id": "a1"}, "source": "stored", "events": [
                {"id": "e1", "type": "read", "path": "src/a.py"},
                {"id": "e2", "type": "edit", "path": "src/b.py", "status": "failed",
                 "error": "boom <script>", "output": "x", "api_key": "sk-abc"}]},
            {"identity": {"attempt_id": "a2"}, "source": "stored", "steps": [
                {"id": "s1", "type": "read", "path": "src/a.py"}]},
        ],
        "metrics": [{"metric": "reads", "left": 0, "right": 4, "delta": 4,
                     "delta_percent": None,
                     "supporting_event_ids": {"left": ["e1", "e2"], "right": ["s1"]}}],
        "flags": [],
    }


def test_filter_reset_and_unmutated():
    c = make()
    snap = json.dumps(c)
    f = filter_comparison(c, errors_only=True)
    assert json.dumps(c) == snap
    assert f["counts"] == {"left": {"filtered": 1, "total": 2},
                           "right": {"filtered": 0, "total": 1}}
    assert f["metrics"][0]["supporting_event_ids"] == {"left": ["e2"], "right": []}
    assert f["metrics"][0]["supporting_counts"]["left"] == {"filtered": 1, "total": 2}
    full = filter_comparison(c)
    assert full["counts"]["left"]["filtered"] == 2
    assert filter_comparison(c, action_types=["read"], file="src/a.py")["counts"]["left"]["filtered"] == 1


def test_swap_recomputes():
    s = swap_comparison(make())
    m = s["metrics"][0]
    assert (m["left"], m["right"], m["delta"], m["delta_percent"]) == (4, 0, -4, -100.0)
    assert s["attempts"][0]["identity"]["attempt_id"] == "a2"
    assert m["supporting_event_ids"]["left"] == ["s1"]
    assert swap_comparison(s)["metrics"][0]["delta_percent"] is None


def test_share_link():
    r = share_link("https://x/c", make())
    assert r["ok"] and "left_id=a1" in r["url"] and not r["requires_reattachment"]
    c = make()
    c["attempts"][1] = {"identity": {"attempt_id": "loc"}, "source": "local",
                        "attachment": {"name": "secret.json"}, "events": []}
    r = share_link("https://x/c", c)
    assert r["requires_reattachment"] and "secret" not in r["url"] and "loc" not in r["url"]
    c["attempts"][0]["accessible"] = False
    r = share_link("https://x/c", c)
    assert r == {"ok": False, "url": None, "requires_reattachment": False,
                 "errors": [{"code": "trajectory_restricted", "message": r["errors"][0]["message"]}]}
    assert "a1" not in json.dumps(r)


def test_exports_redacted_offline():
    c = make()
    j = export_json(c)
    assert "sk-abc" not in j and '"output"' not in j and json.loads(j)
    assert export_json(c) == j
    h = export_html(c)
    assert "<script" not in h and "http" not in h and "src=" not in h
    assert "&lt;script&gt;" in h


def test_cli_parity():
    c = make()
    payload = {"comparison": c, "filters": {"errors_only": True}, "swap": True}
    p = subprocess.run([sys.executable, "-m", "nimbus.agentjobs.trajectory_export"],
                       input=json.dumps(payload), capture_output=True, text=True, check=True)
    assert json.loads(p.stdout) == json.loads(
        export_json(swap_comparison(filter_comparison(c, errors_only=True))))
