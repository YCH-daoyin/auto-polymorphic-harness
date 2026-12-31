# coding: utf-8
"""Pure helpers for per-session active project scope and project segments.

The project identity is anchored by Project.project_id; the directory is a
fallback for legacy metadata. Keep this module dependency-light so runtime,
history restore, prompt rails and tools can all share one source of truth.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable

DEFAULT_SEGMENT_ID = "seg_initial"


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.expanduser(path))) if path else ""


def active_project_context(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Return the active project scope from session metadata.

    Backward compatible: sessions without active_* fields use their locked
    origin project_id/project_dir/work_mode as the initial segment.
    """
    meta = metadata if isinstance(metadata, dict) else {}
    origin_pid = _clean(meta.get("project_id"))
    origin_dir = _clean(meta.get("project_dir"))
    origin_mode = _clean(meta.get("work_mode")) or "work"
    project_id = _clean(meta.get("active_project_id")) or origin_pid
    project_dir = _clean(meta.get("active_project_dir")) or origin_dir
    work_mode = _clean(meta.get("active_work_mode")) or origin_mode
    project_name = _clean(meta.get("active_project_name"))
    if not project_name and project_dir:
        project_name = Path(project_dir).name or project_dir
    segment_id = _clean(meta.get("active_segment_id")) or DEFAULT_SEGMENT_ID
    snapshot = meta.get("active_workspace_snapshot")
    if not isinstance(snapshot, dict):
        snapshot = meta.get("workspace_snapshot")
    roots: list[str] = []
    if isinstance(snapshot, dict):
        raw_roots = snapshot.get("workspace_roots")
        if isinstance(raw_roots, list):
            roots.extend(str(item).strip() for item in raw_roots if str(item).strip())
        if not roots and _clean(snapshot.get("cwd")):
            roots.append(_clean(snapshot.get("cwd")))
    if project_dir and not any(_norm(root) == _norm(project_dir) for root in roots):
        roots.insert(0, project_dir)
    deduped: list[str] = []
    seen: set[str] = set()
    for root in roots:
        key = _norm(root)
        if key and key not in seen:
            seen.add(key)
            deduped.append(root)
    return {
        "project_id": project_id,
        "project_dir": project_dir,
        "project_name": project_name or project_dir,
        "work_mode": work_mode,
        "segment_id": segment_id,
        "roots": tuple(deduped),
        "source": _clean(meta.get("active_project_source")) or "session_binding",
        "origin_project_id": origin_pid,
        "origin_project_dir": origin_dir,
        "segments": [
            dict(item) for item in (meta.get("project_segments") or [])
            if isinstance(item, dict)
        ],
        "last_switch": (
            dict(meta["project_switches"][-1])
            if isinstance(meta.get("project_switches"), list) and meta["project_switches"]
            and isinstance(meta["project_switches"][-1], dict)
            else None
        ),
    }


def active_project_identity(metadata: dict[str, Any] | None) -> tuple[str, str]:
    """Return (project_id, project_dir) for the active scope."""
    ctx = active_project_context(metadata)
    return str(ctx.get("project_id") or ""), str(ctx.get("project_dir") or "")


def active_project_request_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Compact metadata attached to AgentRequest.metadata for this turn."""
    ctx = active_project_context(metadata)
    return {
        "project_id": ctx["project_id"],
        "project_dir": ctx["project_dir"],
        "project_name": ctx["project_name"],
        "work_mode": ctx["work_mode"],
        "segment_id": ctx["segment_id"],
        "roots": list(ctx["roots"]),
        "source": ctx["source"],
    }


def _record_project_id(record: dict[str, Any], metadata: dict[str, Any] | None) -> str:
    candidate = _clean(record.get("project_id"))
    if candidate:
        return candidate
    inner = record.get("metadata")
    if isinstance(inner, dict):
        candidate = _clean(inner.get("project_id"))
        if candidate:
            return candidate
    ctx = active_project_context(metadata)
    # Legacy records without provenance belong to the session's original project.
    return _clean(ctx.get("origin_project_id")) or _clean(ctx.get("origin_project_dir"))


def filter_history_records(
    records: Iterable[dict[str, Any]],
    metadata: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Keep only records belonging to the active project segment.

    Untagged legacy records are attributed to the session's original project.
    When no project identity is available, records are kept unchanged.
    """
    ctx = active_project_context(metadata)
    active_key = _clean(ctx.get("project_id")) or _clean(ctx.get("project_dir"))
    if not active_key:
        return [record for record in records if isinstance(record, dict)]
    kept: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        record_key = _record_project_id(record, metadata)
        if not record_key or record_key == active_key:
            kept.append(record)
    return kept


def project_scope_prompt_block(metadata: dict[str, Any] | None) -> str:
    """Model-facing scope facts for the current turn (not a scolding prompt)."""
    ctx = active_project_context(metadata)
    if not (ctx["project_id"] or ctx["project_dir"]):
        return ""
    lines = [
        "# 当前项目作用域（内核绑定）",
        f"- 当前项目：{ctx['project_name']}（{ctx['project_id'] or 'unknown'}）",
        f"- 项目根：{ctx['project_dir']}",
        f"- 工作模式：{ctx['work_mode']}；分段：{ctx['segment_id']}",
    ]
    if ctx["roots"]:
        lines.append("- 可写根：" + "；".join(f"`{root}`" for root in ctx["roots"]))
    others = [
        seg for seg in ctx["segments"]
        if _clean(seg.get("project_id")) and _clean(seg.get("project_id")) != ctx["project_id"]
    ]
    if others:
        names = "；".join(
            f"{seg.get('project_name') or seg.get('project_id')}（{seg.get('project_id')}，{seg.get('project_dir') or ''}）"
            for seg in others[:6]
        )
        lines.append(
            f"- 同会话其他项目分段：{names}。它们的历史不回放到当前上下文；"
            "要操作其他项目，必须在话里明确项目名或路径，由内核切换作用域。"
        )
    switch = ctx.get("last_switch")
    if isinstance(switch, dict) and switch.get("to_project_id") == ctx["project_id"]:
        source = switch.get("source") or "resolver"
        lines.append(
            f"- 本轮切换来源：{source}（从 {switch.get('from_project_id') or '无'} → {ctx['project_id']}）"
        )
    lines.append("- 写入/移动/删除只能落在可写根内；跨项目写入会被内核拦下并要求先明确切换项目。")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_SEGMENT_ID",
    "active_project_context",
    "active_project_identity",
    "active_project_request_metadata",
    "filter_history_records",
    "project_scope_prompt_block",
]
