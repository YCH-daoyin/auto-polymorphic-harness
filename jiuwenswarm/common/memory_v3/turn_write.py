# coding: utf-8
"""Memory V3 Phase 4a: turn-level L2 ledger write (does not wait for sleep).

Design baseline §三: the L2 ledger is the project line's ledger of decisions /
constraints / interfaces / outputs / state. Phase 2 only materialized capsule
pointers at sleep time, so during an active session nothing new was recallable.
This module extracts settled entries from one completed turn (user text +
assistant final reply) with an LLM and writes them through the existing
write-back gate ``recall.remember()`` with ``source=turn:<request_id>``.

The decision of what counts as a settled entry belongs to the LLM prompt, not
to kernel keyword rules; invalid/empty output simply writes nothing.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import Any, Callable

from . import store

TURN_LEDGER_MAX_ENTRIES = 3
_MAX_ENTRY_CHARS = 500
_TURN_LEDGER_MIN_ASSISTANT_CHARS = 8

_TURN_LEDGER_SYSTEM = """你是墨小鱼的记忆管理员。给你一轮刚结束的对话（他说的 + 墨小鱼最终回复），请判断这一轮里有没有**明确敲定、以后还要遵守或复查**的项目记忆条目。
只输出一行 JSON 数组，不要解释、不要代码围栏。元素格式：{"kind":"decision|constraint|interface|output|state|note","text":"一句话"}
规则：
- 只记明确敲定/确认的：定下来的决定、约束、接口约定、产物路径、状态结论；不确定的、只是建议或待讨论的、闲聊的，一律不记。
- 每条一句话、可独立读懂；最多 3 条；没有就输出 []。
- 不要记寒暄、身份设定、临时情绪。"""


def turn_write_enabled() -> bool:
    return os.environ.get("MOZI_MEMORY_V3_TURN_WRITE", "on").strip().lower() not in {
        "0", "off", "false", "no",
    }


def _log_info(message: str, *args: Any) -> None:
    try:
        from openjiuwen.core.common.logging import logger as common_logger

        common_logger.info(message, *args)
    except Exception:
        pass


def _log_warning(message: str, *args: Any) -> None:
    try:
        from openjiuwen.core.common.logging import logger as common_logger

        common_logger.warning(message, *args)
    except Exception:
        pass


def _extract_json_array(raw: str) -> list[Any] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    hit = re.search(r"\[[\s\S]*\]", text)
    if hit is None:
        return None
    try:
        obj = json.loads(hit.group(0))
    except Exception:
        return None
    return obj if isinstance(obj, list) else None


def _clean_entries(raw: Any, *, kinds: tuple[str, ...]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if not isinstance(raw, list):
        return out
    for item in raw[: TURN_LEDGER_MAX_ENTRIES * 2]:
        if isinstance(item, dict):
            kind = str(item.get("kind") or "note").strip().lower()
            text = item.get("text")
        else:
            kind, text = "note", item
        if kind not in kinds:
            kind = "note"
        cleaned = " ".join(str(text or "").split())[:_MAX_ENTRY_CHARS]
        if len(cleaned) < 4:
            continue
        out.append({"kind": kind, "text": cleaned})
        if len(out) >= TURN_LEDGER_MAX_ENTRIES:
            break
    return out


async def _default_llm(messages: list[dict[str, str]], **kwargs: Any) -> str:
    """Small JSON extraction call; thinking disabled so reasoning cannot eat the budget."""
    from jiuwenswarm.server.runtime.chat_router import call_chat_model

    try:
        return await call_chat_model(messages, thinking="disabled", **kwargs)
    except TypeError:
        return await call_chat_model(messages, **kwargs)


async def extract_turn_entries(
    user_text: str,
    assistant_text: str,
    *,
    llm: Callable[..., Any] | None = None,
    timeout: float = 30.0,
) -> list[dict[str, str]]:
    """LLM extraction of settled ledger entries from one completed turn."""
    user = (
        f"【他说的】\n{str(user_text or '')[:1500]}\n\n"
        f"【墨小鱼的最终回复】\n{str(assistant_text or '')[:2500]}\n\n"
        "请判断本轮有没有要写入项目台账的条目，输出 JSON 数组。"
    )
    messages = [
        {"role": "system", "content": _TURN_LEDGER_SYSTEM},
        {"role": "user", "content": user},
    ]
    caller = llm or _default_llm
    try:
        try:
            raw = await caller(messages, max_tokens=500, temperature=0.1, timeout=timeout)
        except TypeError:
            raw = await caller(messages)
    except Exception as exc:  # noqa: BLE001 - extraction failure must never break the turn
        _log_warning("[MemoryV3] turn ledger extract failed: %s", type(exc).__name__)
        return []
    parsed = _extract_json_array(str(raw or ""))
    if parsed is None:
        if str(raw or "").strip():
            _log_warning("[MemoryV3] turn ledger extract unparsable raw_len=%d", len(str(raw or "")))
        return []
    from .recall import L2_KINDS

    return _clean_entries(parsed, kinds=tuple(L2_KINDS))


async def record_turn_ledger(
    session_id: str,
    user_text: str,
    assistant_text: str,
    *,
    request_id: str = "",
    llm: Callable[..., Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Extract and write this turn's settled L2 entries for the session's project line."""
    sid = str(session_id or "").strip()
    reply = str(assistant_text or "").strip()
    if not sid or len(reply) < _TURN_LEDGER_MIN_ASSISTANT_CHARS:
        return {"ok": False, "reason": "too_short", "written": 0, "deduped": 0, "entries": []}
    from .recall import project_scope
    from .service import resolve_line_for_session

    line = resolve_line_for_session(sid)
    if line is None or str(line.get("line_kind") or "") != "project":
        return {"ok": False, "reason": "no_project_line", "written": 0, "deduped": 0, "entries": []}
    line_id = str(line["line_id"])
    scope = project_scope(line_id)
    entries = await extract_turn_entries(user_text, reply, llm=llm)
    if not entries:
        return {"ok": True, "line_id": line_id, "scope": scope,
                "written": 0, "deduped": 0, "entries": []}
    source = f"turn:{request_id or '-'}"
    # Phase 5: LLM merge judge decides duplicate/supersede/new against active
    # entries; remember() reinforces the same write-back gate per entry.
    from . import maintenance

    applied = await maintenance.apply_candidates(
        scope, entries, source=source, source_scope=scope,
        session_id=sid, line_id=line_id, llm=llm, now=now,
    )
    written = int(applied.get("written") or 0)
    deduped = int(applied.get("deduped") or 0)
    superseded = int(applied.get("superseded") or 0)
    seen: list[dict[str, str]] = []
    for item in applied.get("entries") or []:
        if isinstance(item, dict):
            seen.append({"kind": str(item.get("kind") or ""), "text": str(item.get("text") or "")})
    _log_info(
        "[MemoryV3] turn ledger line=%s source=%s extracted=%d written=%d deduped=%d superseded=%d",
        line_id, source, len(entries), written, deduped, superseded,
    )
    return {"ok": True, "line_id": line_id, "scope": scope,
            "written": written, "deduped": deduped, "superseded": superseded,
            "merge_judged": bool(applied.get("merge_judged")), "entries": seen}


_BACKGROUND_TASKS: set[asyncio.Task] = set()


def schedule_turn_ledger_write(
    session_id: str,
    user_text: str,
    assistant_text: str,
    *,
    request_id: str = "",
) -> asyncio.Task | None:
    """Fire-and-forget turn write (event-loop path); returns None outside a loop."""
    if not turn_write_enabled():
        return None
    if not str(session_id or "").strip() or not str(assistant_text or "").strip():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if loop is None or loop.is_closed():
        return None
    task = loop.create_task(
        record_turn_ledger(session_id, user_text, assistant_text, request_id=request_id),
        name=f"memory-v3-turn-ledger-{session_id}",
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


__all__ = [
    "TURN_LEDGER_MAX_ENTRIES",
    "turn_write_enabled",
    "extract_turn_entries",
    "record_turn_ledger",
    "schedule_turn_ledger_write",
]
