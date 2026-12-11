"""The presenter's one-line summary is read back correctly from a run's telemetry."""
import json

from experimental.backup_demo.backup_demo import summarize


def test_summary_counts_rejections_stop_and_ack(tmp_path):
    ev = [
        {"src": "can", "kind": "frame", "t_ms": 3000, "data": {"dir": "rx", "accepted": False, "reason": "mac"}},
        {"src": "can", "kind": "frame", "t_ms": 3100, "data": {"dir": "rx", "accepted": False, "reason": "mac"}},
        {"src": "can", "kind": "frame", "t_ms": 31400, "data": {"dir": "rx", "accepted": True, "request": "EVAL_MRM"}},
        {"src": "alert", "kind": "sent", "t_ms": 31401, "data": {}},
        {"src": "alert", "kind": "ack", "t_ms": 31402, "data": {"latency_ms": 100.4}},
        {"src": "vehicle", "kind": "state", "t_ms": 43800, "data": {"mrm": "stopped"}},
        {"src": "system", "kind": "health", "t_ms": 1, "data": {}},
    ]
    p = tmp_path / "run.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in ev))
    s = summarize(str(p))
    assert "2 forged CAN frames rejected (mac)" in s
    assert "stop request accepted at 31.4 s" in s and "car stopped at 43.8 s" in s
    assert "1 signed alert, ack in 100 ms" in s and "1 health events" in s


def test_summary_no_request(tmp_path):
    p = tmp_path / "run.jsonl"
    p.write_text(json.dumps({"src": "can", "kind": "frame", "t_ms": 1, "data": {"dir": "rx", "accepted": True,
                                                                              "request": "NONE"}}))
    s = summarize(str(p))
    assert "no stop request" in s and "no alert" in s


def test_summary_missing_file(tmp_path):
    assert summarize(str(tmp_path / "nope.jsonl")).startswith("no telemetry")
