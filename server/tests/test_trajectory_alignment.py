from nimbus.agentjobs.trajectory_alignment import align_timelines


def test_inserted_step():
    out = align_timelines([{"id": "a", "type": "read", "target": "x"}],
                          [{"id": "b", "type": "read", "target": "y"},
                           {"id": "c", "type": "read", "target": "x"}])
    assert out["first_divergence_index"] == 0
