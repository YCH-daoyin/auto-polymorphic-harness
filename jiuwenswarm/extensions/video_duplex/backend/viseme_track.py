# coding: utf-8
"""VRM/3D 口型时间轴数据结构与归一化工具。

设计约定：真正的 viseme 时间戳由 TTS 合成器（优先）或强制对齐（其次）给出；
本模块只负责把原始 cue 规范成前端可直接驱动 blendshape 的时间轴，不做假口型。
"""
from __future__ import annotations

from typing import Any, Iterable

# VRM 1.0 常见口型预设（Oculus Viseme 风格，按目标模型实际 blendshape 映射）
VALID_VISEMES = frozenset({"sil", "A", "I", "U", "E", "O", "aa", "ih", "ou", "ee", "oh", "neutral"})


def normalize_viseme_track(
    cues: Iterable[dict[str, Any]],
    duration_ms: int,
    *,
    max_cues: int = 2048,
) -> list[dict[str, Any]]:
    """把原始 cue 归一为有序、非负、落在音频时长内的时间轴。

    输入 cue 至少包含 `t_ms` 与 `viseme`。允许带 `weight`（0..1），默认 1。
    不在有效集合里的 viseme 直接丢弃；若全部丢失返回空列表，前端保持中性脸。
    """
    if duration_ms <= 0:
        return []
    out: list[dict[str, Any]] = []
    for item in cues or []:
        if not isinstance(item, dict):
            continue
        viseme = str(item.get("viseme") or "").strip()
        if viseme not in VALID_VISEMES:
            # 兼容小写 a/e/i/o/u
            mapped = {"a": "A", "i": "I", "u": "U", "e": "E", "o": "O"}.get(viseme.lower())
            if mapped is None:
                continue
            viseme = mapped
        try:
            t_ms = float(item.get("t_ms"))
        except (TypeError, ValueError):
            continue
        if t_ms < 0:
            t_ms = 0.0
        if t_ms > duration_ms:
            t_ms = float(duration_ms)
        try:
            weight = float(item.get("weight", 1.0))
        except (TypeError, ValueError):
            weight = 1.0
        weight = max(0.0, min(1.0, weight))
        out.append({"t_ms": t_ms, "viseme": viseme, "weight": weight})
    out.sort(key=lambda row: (row["t_ms"], row["viseme"]))
    return out[:max_cues]


__all__ = ["VALID_VISEMES", "normalize_viseme_track"]
