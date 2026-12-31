# coding: utf-8
"""Memory V3 recall tool exposed to Deep/Code adapters (Phase 2)."""
from __future__ import annotations

from typing import Any

_TOOL_NAME = "memory_v3_recall"


def _current_scope(session_id: str) -> str:
    try:
        from jiuwenswarm.common.memory_v3 import resolve_line_for_session, scope_of_line

        line = resolve_line_for_session(session_id) if session_id else None
        return scope_of_line(line)
    except Exception:
        from jiuwenswarm.common.memory_v3.recall import COMPANION_SCOPE

        return COMPANION_SCOPE


def get_tools(session_id: str | None = None) -> list[Any]:
    """Return the session-bound ``memory_v3_recall`` tool for Agent registration."""
    from openjiuwen.core.foundation.tool import LocalFunction, ToolCard, ToolExposure

    from jiuwenswarm.common.memory_v3 import build_recall_block, recall

    sid = str(session_id or "").strip()
    current_scope = _current_scope(sid)
    card = ToolCard(
        name=_TOOL_NAME,
        exposure=ToolExposure.DIRECT,
        parallel_safe=True,
        description=(
            "按作用域召回 Memory V3 台账与胶囊卡片。scope 必填、缺省即拒绝："
            f"当前会话可用 scope 为 `{current_scope}`（陪伴线只能是 `companion`）。"
            "项目线只能查自己本线 scope 的 L2 台账并附带只读 companion 坐标；"
            "陪伴线查 companion 时只返回胶囊指针卡片，不返回项目正文。"
            "跨线 scope 会被拒绝并在 recall_id/escalated 中标记。"
            "涉及以前定过的决定、接口、数字或路径前请先调用本工具，不要凭记忆编造。"
        ),
        input_params={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "检索关键词或问题片段（可为空以列出当前 scope 的台账条目）。",
                },
                "scope": {
                    "type": "string",
                    "description": (
                        "必填作用域：`companion` 或 `project:<line_id>`；"
                        f"当前会话建议填 `{current_scope}`。"
                    ),
                },
                "expand_capsule_id": {
                    "type": "string",
                    "description": "可选：尝试展开某张胶囊卡片正文（陪伴线会被拒绝并要求显式借用）。",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回条数，默认 10。",
                },
            },
            "required": ["scope"],
        },
    )

    async def bound_func(**arguments: Any) -> dict[str, Any]:
        query = str(arguments.get("query") or "")
        scope = str(arguments.get("scope") or "")
        expand_capsule_id = str(
            arguments.get("expand_capsule_id") or arguments.get("expandCapsuleId") or ""
        )
        try:
            limit = int(arguments.get("limit") or 10)
        except (TypeError, ValueError):
            limit = 10
        result = recall(
            query,
            scope=scope,
            session_id=sid,
            expand_capsule_id=expand_capsule_id,
            limit=limit,
        )
        payload = dict(result)
        payload["block"] = build_recall_block(result)
        payload["current_scope"] = current_scope
        return payload

    return [LocalFunction(card=card, func=bound_func)]


__all__ = ["get_tools"]
