# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""反思线程 session 桥接：session 消息历史 → session_history。

session 历史存于 ``agent/sessions/<session_id>/history.jsonl``（每行 JSON，含 role/content）。
本模块把最近的 N 个 session 的 user 消息聚合成 ``list[list[str]]``（每个内层是一个会话的
user 消息列表），喂给 agent-core 的 ``ReflectionEngine.reflect(session_history=...)``，
让 cron 到点触发 reflect 时能跨会话提取画像候选/记忆候选，而非空占位。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

from jiuwenswarm.common.utils import get_agent_sessions_dir

logger = logging.getLogger(__name__)

# 单会话 history 可能极大（实测 853MB）——反射桥接只取尾部若干行，
# 绝不整读（P2-58 债二：原 read_text() 会把整份文件读进内存）。
_MAX_TAIL_BYTES = 4 * 1024 * 1024  # 最多回看 4MB
_MAX_TAIL_LINES = 2000  # 最多解析 2000 行


def _iter_tail_lines(path: Path, *, max_bytes: int, max_lines: int) -> list[str]:
    """从文件尾部倒着读，最多 max_bytes / max_lines，返回**正序**的行列表。

    不整读：按块 seek 到末尾，边读边切行；单行超过 max_bytes 时截断该行。
    """
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size <= 0:
        return []
    chunk_size = 64 * 1024
    pos = size
    buf = b""
    lines: list[str] = []
    try:
        with path.open("rb") as fh:
            while pos > 0 and len(lines) < max_lines and len(buf) < max_bytes:
                read_size = min(chunk_size, pos)
                pos -= read_size
                fh.seek(pos)
                buf = fh.read(read_size) + buf
                parts = buf.split(b"\n")
                buf = parts[0]  # 第一段可能不完整，留到下一轮
                for raw in reversed(parts[1:]):
                    if len(lines) >= max_lines:
                        break
                    if raw.strip():
                        lines.append(raw.decode("utf-8", errors="ignore"))
        if buf.strip() and len(lines) < max_lines:
            lines.append(buf.decode("utf-8", errors="ignore"))
    except OSError as exc:  # 读失败不阻断主链路
        logger.warning("[session-reflection] 尾部读取失败 path=%s err=%s", path, exc)
        return []
    lines.reverse()  # 转回正序
    return lines


def _read_user_messages(history_path: Path) -> list[str]:
    """读一个 session 的 history.jsonl，提取 user 消息文本（只读尾部，流式）。

    P2-58 债二：不再 ``read_text()`` 整读——单会话 history 实测可达 853MB，
    整读会把 worker 拖进 OOM。改为尾部按块读取（默认最多 4MB / 2000 行）。
    归档文件（``history.<ts>.jsonl.gz``）不在这里读：调用方只传 ``history.jsonl``。
    """
    if not history_path.exists():
        return []
    if history_path.suffix == ".gz":
        return []  # 归档默认不读（解压成本高且非最近内容）
    user_msgs: list[str] = []
    for line in _iter_tail_lines(history_path, max_bytes=_MAX_TAIL_BYTES, max_lines=_MAX_TAIL_LINES):
        line = line.rstrip("\r").strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except Exception:  # noqa: BLE001 - 单行损坏跳过，不阻断整体
            continue
        if not isinstance(item, dict):
            continue
        if item.get("role") == "user":
            content = item.get("content")
            if isinstance(content, str) and content.strip():
                user_msgs.append(content.strip())
    return user_msgs


def build_reflection_session_history(
    *,
    limit_sessions: int = 10,
    sessions_root: Optional[Path] = None,
) -> list[list[str]]:
    """从 sessions 目录读最近 N 个 session 的 user 消息，构造 session_history。

    Returns:
        list[list[str]]：每个内层是一个会话的 user 消息列表（按会话最近修改时间倒序）。
    """
    root = Path(sessions_root) if sessions_root else get_agent_sessions_dir()
    if not root.is_dir():
        return []
    try:
        session_dirs = sorted(
            [d for d in root.iterdir() if d.is_dir()],
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )[: max(1, int(limit_sessions))]
    except OSError:
        return []

    session_history: list[list[str]] = []
    for sdir in session_dirs:
        msgs = _read_user_messages(sdir / "history.jsonl")
        if msgs:
            session_history.append(msgs)
    return session_history


__all__ = ["build_reflection_session_history"]
