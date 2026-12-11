"""The per-class episode evaluation (experimental/evaluation) is deterministic and scores correctly."""
import tempfile

from experimental.evaluation import eval_episodes as E


def test_episodes_are_deterministic_per_seed():
    a, oa, fa = E.make_episode("cardiac", 123)
    b, ob, fb = E.make_episode("cardiac", 123)
    assert (oa, fa) == (ob, fb) and [s.t_s for s in a.ecg] == [s.t_s for s in b.ecg]


def test_one_episode_per_class_gives_the_expected_decision():
    tmp = tempfile.mkdtemp()
    for cls in E.CLASSES:
        seed = next(s for s in range(1000, 2000) if not E.make_episode(cls, s)[2])   # a fault-free episode
        row = E.run_episode((cls, seed, tmp))
        assert row["request"] == E.EXPECT_REQUEST[cls], row
        assert E._label_ok(row), row


def test_ecg_lost_cardiac_must_be_unknown_not_cardiac():
    assert E.expected_label("cardiac", "ecg_silent") == "unknown"
    assert not E._label_ok({"class": "cardiac", "fault": "ecg_silent", "label": "cardiac_rhythm"})
    assert E._label_ok({"class": "normal", "fault": "", "label": "unknown"})
    assert not E._label_ok({"class": "normal", "fault": "", "label": "seizure_like"})
