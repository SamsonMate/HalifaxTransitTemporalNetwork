from collections import Counter

from parser.outputs import edges_for_run


def _row(seq, d, pass_utc, skipped=False, source="gps"):
    return {
        "service_date": "2026-10-16", "trip_id": "R", "route_id": "1", "direction_id": "0", "vehicle_id": "V",
        "stop_sequence": seq, "stop_id": f"S{seq}", "skipped": skipped, "sched_utc": 1000 + 60 * seq,
        "sched_source": "published", "pass_utc": pass_utc, "pass_source": source if pass_utc else "none",
        "delay_s": None if pass_utc is None else pass_utc - (1000 + 60 * seq), "trip_modified": True,
        "schedule_version": "V1", "_d": d,
    }


def test_edges_bridge_skipped_flag_detours_and_drop_missing_passages():
    rows = [
        _row(1, 0.0, 1060), _row(2, 500.0, 1130), _row(3, 1000.0, None, skipped=True),
        _row(4, 1500.0, 1300, source="tu_final"), _row(5, 2000.0, None), _row(6, 2500.0, 1500),
    ]
    st = Counter()
    edges = edges_for_run(rows, st, stretches=[(600.0, 1200.0)])
    assert [(e["from_seq"], e["to_seq"]) for e in edges] == [(1, 2), (2, 4)]
    assert edges[1]["skipped_between"] == 1
    assert edges[1]["quality"] == "mixed"
    assert [e["detour"] for e in edges] == ["", "off_shape"]
    assert edges[1]["obs_runtime_s"] == 170 and edges[1]["sched_runtime_s"] == 120
    assert edges[1]["delay_delta_s"] == 50
    assert all(e["trip_modified"] is True for e in edges)
    assert st["edges_dropped_no_passage"] == 2  # 4->5 and 5->6
