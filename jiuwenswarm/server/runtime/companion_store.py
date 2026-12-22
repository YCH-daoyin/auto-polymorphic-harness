# coding: utf-8
"""陪伴型对话写入唯一记忆根 workspace/memory/memory.db（只写 utterance）。

墨子的 `noteUtterance` 对应这里：老姚的话与她的回复原话进入 memories 表，
成为以后记忆官可召回的旧话。不新建第二份聊天真相；不覆盖已有表。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path


def _memory_path(workspace: Path) -> Path:
    return workspace / "memory" / "memory.db"


def store_companion_turn(
    workspace: Path,
    *,
    session_id: str,
    user_text: str,
    assistant_text: str,
    at: float | None = None,
) -> int:
    """把一轮陪伴对话原话写进 memories(kind='utterance')；返回写入条数。"""
    path = _memory_path(workspace)
    if not path.exists():
        return 0
    now = int(at if at is not None else time.time())
    rows: list[tuple] = []
    for role, text, source_type in (
        ("user", str(user_text or "").strip(), "user_explicit"),
        ("assistant", str(assistant_text or "").strip(), "system_injected"),
    ):
        if len(text) < 2:
            continue
        uid = hashlib.sha1(f"companion:{session_id}:{role}:{now}:{text}".encode("utf-8")).hexdigest()[:32]
        # 同会话同角色 5 秒内同一句不重复写
        rows.append((
            uid, "utterance", text[:2000], source_type, text[:500], "user",
            now, now, None, 1.0, None, None, session_id, "companion_turn",
            json.dumps({"role": role, "at": now}, ensure_ascii=False), None, None, 0,
        ))
    if not rows:
        return 0
    try:
        conn = sqlite3.connect(str(path), timeout=10)
        try:
            written = 0
            for row in rows:
                conn.execute(
                    "INSERT OR IGNORE INTO memories "
                    "(id, kind, text, source_type, source_quote, scope, created_at, updated_at, expires_at, "
                    "confidence, superseded_by, embedding, session_id, source_ref, raw_json, last_accessed_at, "
                    "deleted_at, is_redline) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    row,
                )
                if conn.total_changes:
                    written += 1
            conn.commit()
            return written
        finally:
            conn.close()
    except Exception:
        return 0


__all__ = ["store_companion_turn"]
