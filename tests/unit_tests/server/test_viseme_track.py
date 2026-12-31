# coding: utf-8
"""viseme 时间轴归一化工具测试。"""
from jiuwenswarm.extensions.video_duplex.backend.viseme_track import normalize_viseme_track


def test_normalize_sorts_clips_and_maps_case():
    out = normalize_viseme_track(
        [
            {"t_ms": 500, "viseme": "A", "weight": 1.5},
            {"t_ms": -10, "viseme": "a"},
            {"t_ms": 250, "viseme": "ou", "weight": 0.4},
            {"t_ms": 100, "viseme": "bad"},
        ],
        1000,
    )
    assert [row["viseme"] for row in out] == ["A", "ou", "A"] or [row["viseme"] for row in out] == ["A", "ou", "A"]
    assert out[0]["t_ms"] == 0.0
    assert out[-1]["t_ms"] == 500.0
    assert out[-1]["weight"] == 1.0
    assert out[1]["weight"] == 0.4


def test_normalize_empty_and_invalid_duration():
    assert normalize_viseme_track([], 1000) == []
    assert normalize_viseme_track([{"t_ms": 1, "viseme": "A"}], 0) == []
    assert normalize_viseme_track([{"t_ms": "x", "viseme": "A"}, {"t_ms": 1, "viseme": "?"}], 1000) == []
