# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""session_reflection 桥接单测：session 历史 → session_history → reflect 提取候选。"""

import json
from pathlib import Path

from jiuwenswarm.server.runtime.session.session_reflection import (
    build_reflection_session_history,
)


def _write_session(sessions_root: Path, session_id: str, user_msgs: list[str]) -> None:
    sdir = sessions_root / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    lines = []
    for msg in user_msgs:
        lines.append(json.dumps({"role": "user", "content": msg}, ensure_ascii=False))
    # 追加一条 assistant 消息，验证桥接只提取 user
    lines.append(json.dumps({"role": "assistant", "content": "好的，已记录"}, ensure_ascii=False))
    (sdir / "history.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_build_reflection_session_history(tmp_path):
    """构造 3 个 session 的 history.jsonl → 桥接产出 list[list[str]]，只提取 user 消息。"""
    _write_session(tmp_path, "s1", ["我偏好用 Go 写服务"])
    _write_session(tmp_path, "s2", ["我偏好用 Go 写服务"])
    _write_session(tmp_path, "s3", ["我偏好用 Go 写服务"])

    history = build_reflection_session_history(sessions_root=tmp_path)
    assert len(history) == 3
    for msgs in history:
        assert msgs == ["我偏好用 Go 写服务"]  # 只 user 消息，不含 assistant


def test_build_reflection_session_history_no_dir(tmp_path):
    """sessions 目录不存在 → 返回空列表。"""
    assert build_reflection_session_history(sessions_root=tmp_path / "nonexistent") == []


def test_extract_candidates_from_bridged_history(tmp_path):
    """桥接 → 提取层：跨会话候选非空（断言钉在 `_extract_candidates`，不看 jsonl）。

    P2-50 之后：跨会话阈值要求 **3 份独立证据**，而「内容完全相同的会话」会被内容指纹
    去重折叠成 1 份。所以这里必须是 3 个**说法不同、语义相近**的会话（触发词/尾句不同，
    但 `_extract_pref_phrases` 抽出的短语同为「用 Go 写服务」），否则用例断言的就不是
    「跨会话提取」而是「同一条消息复制 3 遍」。

    断言层级：只打被修的那一层（提取），不与 TTL / 队列上限 / scope / 相关性闸耦合。
    """
    from openjiuwen.core.reflection.engine import ReflectionEngine

    _write_session(tmp_path, "s1", ["我喜欢用 Go 写服务"])
    _write_session(tmp_path, "s2", ["我偏好用 Go 写服务，用久了很顺手"])
    _write_session(tmp_path, "s3", ["我习惯用 Go 写服务！写后台很省心"])

    history = build_reflection_session_history(sessions_root=tmp_path)
    assert len(history) == 3

    prefs, mems = ReflectionEngine()._extract_candidates(history)
    assert prefs == ["用 Go 写服务"]
    assert mems == ["用 Go 写服务"]


def test_extract_candidates_ignores_identical_sessions(tmp_path):
    """反向回归门（P2-50）：3 个**内容完全相同**的会话只算 1 份证据 → 提取层返回空。

    去掉内容指纹去重，这条会红——它是「同一条消息被批量种进多个会话」这一数据污染
    （dev 上 Idris/Raku 乱入的真实成因）的守门用例。

    断言层级：同样只打提取层；不去断言 jsonl/队列/呈现，避免被外层闸门的调整误伤。
    """
    from openjiuwen.core.reflection.engine import ReflectionEngine

    _write_session(tmp_path, "d1", ["我喜欢用 Go 写服务"])
    _write_session(tmp_path, "d2", ["我喜欢用 Go 写服务"])
    _write_session(tmp_path, "d3", ["我喜欢用 Go 写服务"])

    history = build_reflection_session_history(sessions_root=tmp_path)
    assert len(history) == 3  # 桥接层照旧返回 3 个会话（去重在引擎提取层，不在这里）

    prefs, mems = ReflectionEngine()._extract_candidates(history)
    assert prefs == []
    assert mems == []
