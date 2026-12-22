# coding: utf-8
"""陪伴型工作记忆七槽：衰减、竞争、刷新（搬自墨子 companion-mind.ts）。

只记“哪几件事还挂在心上”，不写平台评语。落在工作区 memory/companion_workmem.json，
不污染精确记忆表 memory.db；这是可丢的运行时层，不是第二份真相。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Iterable

MIND_SLOTS = 7
MIND_DECAY = 0.85
MIND_FLOOR = 0.18
_REFRESH_BOOST = 1.0

_BASE_SALIENCE: dict[str, float] = {
    "heard": 0.45,
    "feel": 0.60,
    "promise": 0.55,
    "owed": 0.50,
    "body": 0.50,
    "memory": 0.40,
    "her-self": 0.65,
}


def salience_of(source: str, weight: float = 0.0) -> float:
    base = _BASE_SALIENCE.get(source, 0.45)
    return min(1.0, base + max(0.0, min(1.0, weight)) * 0.4)


def workmem_path(workspace: Path) -> Path:
    return workspace / "memory" / "companion_workmem.json"


def decay_slots(slots: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        content = str(slot.get("content") or "").strip()
        if not content:
            continue
        salience = float(slot.get("salience") or 0.0) * MIND_DECAY
        if salience < MIND_FLOOR:
            continue
        out.append({
            "content": content[:200],
            "source": str(slot.get("source") or "heard"),
            "salience": round(salience, 4),
            "at": int(slot.get("at") or 0),
        })
    return _sort_trim(out)


def compete(slots: list[dict[str, Any]], candidate: dict[str, Any], now: int) -> list[dict[str, Any]]:
    content = str(candidate.get("content") or "").strip()[:200]
    if not content:
        return _sort_trim(list(slots))
    source = str(candidate.get("source") or "heard")
    salience = max(0.0, min(1.0, float(candidate.get("salience") or 0.0)))
    pool = [dict(row) for row in slots]
    for index, slot in enumerate(pool):
        if slot.get("content") == content and slot.get("source") == source:
            pool[index] = {
                **slot,
                "salience": round(min(1.0, float(slot.get("salience") or 0.0) + _REFRESH_BOOST * salience * 0.4), 4),
                "at": now,
            }
            return _sort_trim(pool)
    if salience < MIND_FLOOR:
        return _sort_trim(pool)
    if len(pool) >= MIND_SLOTS:
        weakest = min(pool, key=lambda row: float(row.get("salience") or 0.0))
        if float(weakest.get("salience") or 0.0) >= salience:
            return _sort_trim(pool)
        pool.remove(weakest)
    pool.append({"content": content, "source": source, "salience": round(salience, 4), "at": now})
    return _sort_trim(pool)


def _sort_trim(pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(
        pool,
        key=lambda row: (float(row.get("salience") or 0.0), int(row.get("at") or 0)),
        reverse=True,
    )[:MIND_SLOTS]
    return [
        {
            "slot": index,
            "content": str(row.get("content") or "")[:200],
            "source": str(row.get("source") or "heard"),
            "salience": round(float(row.get("salience") or 0.0), 4),
            "at": int(row.get("at") or 0),
        }
        for index, row in enumerate(ordered)
    ]


def load_slots(workspace: Path) -> list[dict[str, Any]]:
    path = workmem_path(workspace)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        rows = raw.get("slots") if isinstance(raw, dict) else raw
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    except Exception:
        return []


def save_slots(workspace: Path, slots: list[dict[str, Any]]) -> None:
    path = workmem_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"slots": slots, "updated_at": int(time.time() * 1000)}, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def refresh_workmem(workspace: Path, candidates: Iterable[dict[str, Any]], *, now: int | None = None) -> list[dict[str, Any]]:
    at = int(now if now is not None else time.time() * 1000)
    slots = decay_slots(load_slots(workspace))
    for candidate in candidates:
        if isinstance(candidate, dict):
            slots = compete(slots, candidate, at)
    save_slots(workspace, slots)
    return slots


def workmem_lines(slots: Iterable[dict[str, Any]], *, now: int | None = None) -> str:
    at_ms = int(now if now is not None else time.time() * 1000)
    live = [row for row in slots if float(row.get("salience") or 0.0) >= MIND_FLOOR]
    if not live:
        return ""
    labels = {
        "heard": "他说的",
        "feel": "你心里",
        "promise": "你应下的",
        "owed": "还欠着",
        "body": "身上",
        "memory": "翻出来的",
        "her-self": "你自己",
    }
    lines = ["【心里现挂着这几件】"]
    for index, row in enumerate(live[:MIND_SLOTS], start=1):
        gap_min = max(0, round((at_ms - int(row.get("at") or at_ms)) / 60000))
        when = "刚刚" if gap_min < 2 else (f"{gap_min} 分钟前" if gap_min < 60 else f"{round(gap_min / 60)} 小时前")
        lines.append(f"{index}. {row.get('content', '')}（{labels.get(str(row.get('source')), '别处')}·{when}）")
    lines.append("这是你此刻还挂在心上的；不重要的已经忘了，忘了就忘了——不必假装都记得。")
    return "\n".join(lines)


__all__ = [
    "MIND_SLOTS", "MIND_DECAY", "MIND_FLOOR", "salience_of", "decay_slots",
    "compete", "load_slots", "save_slots", "refresh_workmem", "workmem_lines", "workmem_path",
]
