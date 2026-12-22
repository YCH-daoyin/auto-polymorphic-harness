# coding: utf-8
"""Design 自动接入桥（Phase 5.1 脚手架）。

DesignerAdapter 当前按设计会话（design_* / agent_group_name=designer）工作；
本模块把“父对话 → 隐藏设计工作区（project/session/graph）”的 handoff 单独收口，
便于后续把画布结果回注同一对话。默认不自动启用，避免在 UI 未接线时建出孤儿设计会话。
"""
from __future__ import annotations

import dataclasses
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable


def handoff_path(workspace: Path) -> Path:
    return workspace / "memory" / "design_handoffs.json"


def _read_handoffs(workspace: Path) -> dict[str, Any]:
    try:
        raw = json.loads(handoff_path(workspace).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def get_handoff(workspace: Path, parent_session_id: str) -> dict[str, Any] | None:
    item = _read_handoffs(workspace).get(parent_session_id)
    return item if isinstance(item, dict) else None


def record_handoff(workspace: Path, parent_session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    path = handoff_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    all_handoffs = _read_handoffs(workspace)
    session = payload.get("session") if isinstance(payload.get("session"), dict) else {}
    graph = payload.get("graph") if isinstance(payload.get("graph"), dict) else {}
    project = payload.get("project") if isinstance(payload.get("project"), dict) else {}
    record = {
        "parent_session_id": parent_session_id,
        "design_session_id": str(session.get("session_id") or ""),
        "graph_id": str(graph.get("graph_id") or ""),
        "project_id": str(project.get("project_id") or session.get("project_id") or ""),
        "updated_at": int(time.time() * 1000),
    }
    all_handoffs[parent_session_id] = record
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(all_handoffs, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return record


async def create_design_handoff(
    parent_session_id: str,
    prompt: str,
    *,
    model_name: str = "",
    user_id: str = "",
    channel_id: str = "web",
    workspace: Path | None = None,
    create_fn: Callable[..., Awaitable[tuple[dict[str, Any] | None, str | None, str | None]]] | None = None,
) -> dict[str, Any]:
    """创建一个隐藏设计工作区并记录父对话映射；失败返回结构化错误，不抛异常。"""
    text = str(prompt or "").strip()
    if not text:
        return {"ok": False, "error": "prompt is required", "code": "BAD_REQUEST"}
    if not parent_session_id:
        return {"ok": False, "error": "parent_session_id is required", "code": "BAD_REQUEST"}
    try:
        if create_fn is None:
            from jiuwenswarm.server.runtime.gateway_adapter.designer_adapter import (
                _create_design_workspace_once,
            )

            create_fn = _create_design_workspace_once
        params: dict[str, Any] = {"prompt": text}
        if model_name.strip():
            params["model_name"] = model_name.strip()
        req = SimpleNamespace(channel_id=channel_id or "web", user_id=user_id or "")
        payload, error, code = await create_fn(req, params)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:300], "code": "INTERNAL_ERROR"}
    if error is not None or not isinstance(payload, dict):
        return {"ok": False, "error": str(error or "design workspace create failed"), "code": code or "BAD_REQUEST"}
    if workspace is not None:
        try:
            record_handoff(workspace, parent_session_id, payload)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"handoff record failed: {exc}", "code": "INTERNAL_ERROR", **payload}
    result: dict[str, Any] = {"ok": True, **payload}
    # 首次创建返回与复用路径（record_handoff 记录）同形的顶层键：调用方
    # （agent_ws_server._apply_design_handoff）按 out["design_session_id"] 取
    # 隐藏会话 id，缺它会把首轮 design 改道静默退回 work。
    session_obj = payload.get("session") if isinstance(payload.get("session"), dict) else {}
    graph_obj = payload.get("graph") if isinstance(payload.get("graph"), dict) else {}
    project_obj = payload.get("project") if isinstance(payload.get("project"), dict) else {}
    result.setdefault("design_session_id", str(session_obj.get("session_id") or ""))
    result.setdefault("graph_id", str(graph_obj.get("graph_id") or ""))
    result.setdefault(
        "project_id",
        str(project_obj.get("project_id") or session_obj.get("project_id") or ""),
    )
    return result


def auto_handoff_enabled() -> bool:
    """MOZI_AUTO_DESIGN_HANDOFF=off 可回滚 design 自动隐藏会话接线。"""
    return os.environ.get("MOZI_AUTO_DESIGN_HANDOFF", "on").strip().lower() not in {
        "0", "off", "false", "no",
    }


async def ensure_design_handoff(
    parent_session_id: str,
    prompt: str,
    *,
    workspace: Path,
    model_name: str = "",
    user_id: str = "",
    channel_id: str = "web",
    create_fn: Callable[..., Awaitable[tuple[dict[str, Any] | None, str | None, str | None]]] | None = None,
) -> dict[str, Any]:
    """复用父会话已有的隐藏设计工作区；没有才创建并落映射。"""
    existing = get_handoff(workspace, parent_session_id)
    if existing and str(existing.get("design_session_id") or "").strip():
        return {"ok": True, "reused": True, **existing}
    out = await create_design_handoff(
        parent_session_id,
        prompt,
        model_name=model_name,
        user_id=user_id,
        channel_id=channel_id,
        workspace=workspace,
        create_fn=create_fn,
    )
    if out.get("ok"):
        out = dict(out)
        out["reused"] = False
    return out


def translate_runtime_event(event: Any, design_session_id: str, parent_session_id: str) -> Any:
    """把隐藏设计会话的流事件换回父会话 id（事件顶层与 payload.session_id）。

    对话类事件（event_type 以 ``chat.`` 开头）还要去掉 team 路由元数据
    ``fan_out_targets``：team leader 输出默认 fan-out 到 godview，
    而父会话是普通对话、没有 GodView 订阅，gateway 的 dispatch_to_session
    会把它们静默跳过（聊天里看不到流式回复，只能刷新后从 history 看到）。
    去掉后 gateway 走普通会话通道，按父会话 session_id 投递到前端 ws。
    """
    if not design_session_id or not parent_session_id or design_session_id == parent_session_id:
        return event
    payload = getattr(event, "payload", None)
    new_payload = payload
    if isinstance(payload, dict) and str(payload.get("session_id") or "") == design_session_id:
        new_payload = dict(payload)
        new_payload["session_id"] = parent_session_id
    event_type = ""
    if isinstance(new_payload, dict):
        event_type = str(new_payload.get("event_type") or "")
    metadata = getattr(event, "metadata", None)
    new_metadata = metadata
    if (
        isinstance(metadata, dict)
        and "fan_out_targets" in metadata
        and event_type.startswith("chat.")
    ):
        new_metadata = {k: v for k, v in metadata.items() if k != "fan_out_targets"}
    event_sid = str(getattr(event, "session_id", "") or "")
    if dataclasses.is_dataclass(event):
        updates: dict[str, Any] = {}
        if event_sid == design_session_id:
            updates["session_id"] = parent_session_id
        if new_payload is not payload:
            updates["payload"] = new_payload
        if new_metadata is not metadata:
            updates["metadata"] = new_metadata
        return dataclasses.replace(event, **updates) if updates else event
    try:
        if event_sid == design_session_id:
            event.session_id = parent_session_id
        if new_payload is not payload:
            event.payload = new_payload
        if new_metadata is not metadata:
            event.metadata = new_metadata
    except Exception:
        pass
    return event


__all__ = [
    "handoff_path", "get_handoff", "record_handoff", "create_design_handoff",
    "auto_handoff_enabled", "ensure_design_handoff", "translate_runtime_event",
]
