from nimbus.agentjobs.trajectory_export import export_html, share_link


def test_offline_html_and_link():
    comp = {"attempts": [{"identity": {"attempt_id": "a"}, "steps": []},
                         {"identity": {"attempt_id": "b"}, "steps": []}]}
    assert "https://" not in export_html(comp)
    assert share_link("https://x.test/c", comp)["ok"]
