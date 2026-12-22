# coding: utf-8
"""陪伴型图记忆层：实体 / 信念 / 关系事件（搬自墨子 companion-graph 的最小结构层）。

真源仍在 memory.db；本层是独立的关系/实体索引 workspace/memory/companion_graph.db，
可重建、可丢。没有数据就返回空，不伪造结论。
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any


def _db_path(workspace: Path) -> Path:
    return workspace / "memory" / "companion_graph.db"


def _conn(workspace: Path) -> sqlite3.Connection:
    path = _db_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS entities ("
        "name TEXT PRIMARY KEY, kind TEXT, mentions INTEGER NOT NULL DEFAULT 0, last_at INTEGER)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS beliefs ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, about TEXT, content TEXT, confidence REAL, "
        "at INTEGER, superseded_by INTEGER)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS relation_events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, who TEXT, from_stage TEXT, to_stage TEXT, "
        "why TEXT, at INTEGER)"
    )
    conn.commit()
    return conn


def note_entities(workspace: Path, names: list[str], *, at: int | None = None, kind: str = "thing") -> None:
    now = int(at if at is not None else time.time() * 1000)
    clean = [str(name).strip()[:40] for name in names if str(name).strip()]
    if not clean:
        return
    try:
        conn = _conn(workspace)
        try:
            for name in clean:
                conn.execute(
                    "INSERT INTO entities (name, kind, mentions, last_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(name) DO UPDATE SET mentions=mentions+1, last_at=excluded.last_at",
                    (name, kind, 1, now),
                )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def entities_of(workspace: Path, *, limit: int = 8) -> list[dict[str, Any]]:
    try:
        conn = _conn(workspace)
        try:
            rows = conn.execute(
                "SELECT name, kind, mentions, last_at FROM entities ORDER BY mentions DESC, last_at DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
            return [{"name": row[0], "kind": row[1], "mentions": row[2], "last_at": row[3]} for row in rows]
        finally:
            conn.close()
    except Exception:
        return []


def note_belief(workspace: Path, about: str, content: str, confidence: float = 0.7, *, at: int | None = None) -> None:
    text = str(content or "").strip()[:300]
    if not text:
        return
    now = int(at if at is not None else time.time() * 1000)
    try:
        conn = _conn(workspace)
        try:
            old = conn.execute(
                "SELECT id FROM beliefs WHERE about=? AND superseded_by IS NULL ORDER BY at DESC LIMIT 1",
                (str(about or "owner"),),
            ).fetchone()
            if old is not None:
                conn.execute("UPDATE beliefs SET superseded_by=? WHERE id=?", (old[0], old[0]))
            conn.execute(
                "INSERT INTO beliefs (about, content, confidence, at, superseded_by) VALUES (?,?,?,?,NULL)",
                (str(about or "owner"), text, max(0.0, min(1.0, float(confidence))), now),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def belief_about(workspace: Path, about: str = "owner", *, limit: int = 3) -> list[dict[str, Any]]:
    try:
        conn = _conn(workspace)
        try:
            rows = conn.execute(
                "SELECT content, confidence, at FROM beliefs WHERE about=? AND superseded_by IS NULL "
                "ORDER BY at DESC LIMIT ?",
                (str(about or "owner"), max(1, limit)),
            ).fetchall()
            return [{"content": row[0], "confidence": row[1], "at": row[2]} for row in rows]
        finally:
            conn.close()
    except Exception:
        return []


def note_relation_event(workspace: Path, who: str, from_stage: str, to_stage: str, why: str, *, at: int | None = None) -> None:
    now = int(at if at is not None else time.time() * 1000)
    try:
        conn = _conn(workspace)
        try:
            conn.execute(
                "INSERT INTO relation_events (who, from_stage, to_stage, why, at) VALUES (?,?,?,?,?)",
                (str(who or "老姚"), str(from_stage or ""), str(to_stage or ""), str(why or "")[:200], now),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def relation_history(workspace: Path, who: str = "老姚", *, limit: int = 5) -> list[dict[str, Any]]:
    try:
        conn = _conn(workspace)
        try:
            rows = conn.execute(
                "SELECT from_stage, to_stage, why, at FROM relation_events WHERE who=? ORDER BY at DESC LIMIT ?",
                (str(who or "老姚"), max(1, limit)),
            ).fetchall()
            return [{"from": row[0], "to": row[1], "why": row[2], "at": row[3]} for row in rows]
        finally:
            conn.close()
    except Exception:
        return []


__all__ = [
    "note_entities", "entities_of", "note_belief", "belief_about",
    "note_relation_event", "relation_history",
]
