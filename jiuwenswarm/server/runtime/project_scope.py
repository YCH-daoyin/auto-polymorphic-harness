# coding: utf-8
"""Kernel-side project context resolver and active-project switcher.

Rules:
  1. Whether the user's current utterance targets another project is decided by
     the entry meta-LLM (``project_hint``), not by keyword/name scanning here.
     A project name that is only quoted, used as an example, compared or discussed
     must leave ``project_hint`` empty and therefore never switches scope.
  2. The kernel only validates the hint against the visible project registry and
     applies the switch; it never scans user text for project names or paths and
     never creates a project from a hint. Unknown hints are ignored.
  3. With no valid hint the session keeps its sticky active project.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from jiuwenswarm.common.active_project import active_project_context
from jiuwenswarm.common.paths import logger
from jiuwenswarm.server.runtime.session import project_store
from jiuwenswarm.server.runtime.session.session_metadata import (
    get_session_metadata,
    switch_session_active_project,
)
from agent_gateway.common.work_mode import is_default_project_id


@dataclass(frozen=True)
class ProjectResolution:
    action: str = "keep"  # switch | keep | none | ambiguous
    project_id: str = ""
    project_dir: str = ""
    project_name: str = ""
    work_mode: str = ""
    source: str = "sticky"
    confidence: float = 0.0
    reason: str = ""
    from_project_id: str = ""
    from_project_dir: str = ""

    @property
    def should_switch(self) -> bool:
        return self.action == "switch"

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "project_id": self.project_id,
            "project_dir": self.project_dir,
            "project_name": self.project_name,
            "work_mode": self.work_mode,
            "source": self.source,
            "confidence": self.confidence,
            "reason": self.reason,
            "from_project_id": self.from_project_id,
            "from_project_dir": self.from_project_dir,
        }


def _norm(path: Any) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(os.path.expanduser(os.path.realpath(raw))))


def _project_name(project: Any) -> str:
    return str(getattr(project, "name", "") or getattr(project, "project_id", "") or "").strip()


def _project_dir(project: Any) -> str:
    return str(getattr(project, "project_dir", "") or "").strip()


def _project_id(project: Any) -> str:
    return str(getattr(project, "project_id", "") or "").strip()


def _project_work_mode(project: Any) -> str:
    return str(getattr(project, "work_mode", "") or "work").strip() or "work"


def _project_key(project: Any) -> str:
    return _project_id(project) or _project_dir(project)


def visible_projects() -> list[Any]:
    try:
        return [
            p for p in project_store.list_projects(include_hidden=False, cache_bust=True)
            if not is_default_project_id(_project_id(p))
        ]
    except Exception:
        return []


def project_id_for_dir(directory: str | None) -> str:
    """Resolve a registered visible project id by directory (best effort)."""
    if not directory:
        return ""
    target = _norm(directory)
    for project in visible_projects():
        if _norm(_project_dir(project)) == target:
            return _project_id(project)
    return ""


def build_project_menu(session_id: str | None = None) -> str:
    """Compact project menu for the entry meta LLM (names/ids/roots only)."""
    try:
        projects = visible_projects()
        if not projects:
            return ""
        active = active_project_context(
            get_session_metadata(session_id, cache_bust=True, enable_writeback=False)
            if session_id else None
        )
        active_id = active.get("project_id") or ""
        lines = []
        for project in projects:
            name = _project_name(project)
            pid = _project_id(project)
            pdir = _project_dir(project)
            mode = _project_work_mode(project)
            marker = " [当前]" if pid and pid == active_id else ""
            lines.append(f"- {name}（project_id={pid}，dir={pdir}，mode={mode}）{marker}")
        return "\n".join(lines)
    except Exception:
        return ""


def resolve_project_hint(hint: Any, projects: Iterable[Any]) -> Any | None:
    text = str(hint or "").strip().casefold()
    if not text:
        return None
    matches = []
    for project in projects:
        candidates = {
            _project_id(project).casefold(),
            _project_name(project).casefold(),
            Path(_project_dir(project)).name.casefold() if _project_dir(project) else "",
        }
        if text in {c for c in candidates if c}:
            matches.append(project)
    if len(matches) == 1:
        return matches[0]
    # Allow hints like "墨者项目" / "project proj_xxx" only when one project matches.
    if not matches:
        for project in projects:
            name = _project_name(project).casefold()
            if len(name) >= 2 and name in text:
                matches.append(project)
    return matches[0] if len(matches) == 1 else None


def _ensure_project_for_dir(directory: str, *, work_mode: str = "code") -> Any | None:
    """Register an explicitly referenced existing directory as a project once."""
    from jiuwenswarm.server.runtime.session.project_store import (
        ProjectDirConflict,
        create_project_checked,
        get_project_by_dir_and_mode,
    )

    path = Path(os.path.expanduser(directory)).resolve(strict=False)
    if not path.is_dir():
        return None
    existing = get_project_by_dir_and_mode(str(path), work_mode, cache_bust=True)
    if existing is not None:
        return existing
    try:
        project, _restored = create_project_checked(
            name=path.name or "untitled",
            project_dir=str(path),
            work_mode=work_mode,
        )
        logger.info(
            "[ProjectScope] auto-registered project id=%s dir=%s mode=%s",
            project.project_id, project.project_dir, project.work_mode,
        )
        return project
    except ProjectDirConflict:
        return get_project_by_dir_and_mode(str(path), work_mode, cache_bust=True)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[ProjectScope] auto-register failed dir=%s: %s", path, exc)
        return None


def _git_root_of(path: str) -> str:
    try:
        current = Path(os.path.expanduser(path)).resolve(strict=False)
    except Exception:
        return ""
    if current.is_file():
        current = current.parent
    if not current.exists():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return str(candidate)
    return ""


def ensure_project_for_dir(directory: str, *, work_mode: str = "code") -> Any | None:
    """Public auto-registration helper for explicitly named project paths."""
    return _ensure_project_for_dir(directory, work_mode=work_mode)


def resolve_project_switch(
    text: str,
    session_id: str | None = None,
    *,
    session_metadata: dict[str, Any] | None = None,
    project_hint: str = "",
    route: str = "work",
) -> ProjectResolution:
    """Resolve the active project from the meta-LLM's target-project decision.

    ``text`` is accepted for call-site compatibility and audit logging, but the
    kernel deliberately does NOT scan it for project names or paths: mentions,
    examples and discussions must not move the session to another project.
    Only ``project_hint`` (filled by the entry meta-LLM when the user clearly
    asks to operate on a project) may switch scope, after registry validation.
    """
    del text, route  # decision belongs to the meta-LLM; kernel only validates
    metadata = (
        session_metadata
        if isinstance(session_metadata, dict)
        else (
            get_session_metadata(session_id, cache_bust=True, enable_writeback=False)
            if session_id else {}
        )
    )
    ctx = active_project_context(metadata)
    current_id = str(ctx.get("project_id") or "")
    current_dir = str(ctx.get("project_dir") or "")
    projects = visible_projects()

    hint_text = str(project_hint or "").strip()
    if hint_text:
        hinted = resolve_project_hint(hint_text, projects)
        if hinted is not None:
            hid, hdir = _project_key(hinted), _project_dir(hinted)
            if hid == current_id and (not current_dir or not hdir or _norm(hdir) == _norm(current_dir)):
                return ProjectResolution(
                    action="keep", project_id=hid, project_dir=hdir,
                    project_name=_project_name(hinted), work_mode=_project_work_mode(hinted),
                    source="meta_hint", confidence=0.8, reason=f"元 LLM 判定操作目标为当前项目：{_project_name(hinted)}",
                    from_project_id=current_id, from_project_dir=current_dir,
                )
            return ProjectResolution(
                action="switch", project_id=hid, project_dir=hdir,
                project_name=_project_name(hinted), work_mode=_project_work_mode(hinted),
                source="meta_hint", confidence=0.8, reason=f"元 LLM 判定操作目标项目：{_project_name(hinted)}",
                from_project_id=current_id, from_project_dir=current_dir,
            )

    if current_id or current_dir:
        return ProjectResolution(
            action="keep", project_id=current_id, project_dir=current_dir,
            project_name=str(ctx.get("project_name") or ""), work_mode=str(ctx.get("work_mode") or ""),
            source="sticky", confidence=1.0, reason="元 LLM 未指定操作目标项目，保持当前活跃项目",
            from_project_id=current_id, from_project_dir=current_dir,
        )
    return ProjectResolution(action="none", source="none", reason="会话尚未绑定项目")


def apply_project_switch(
    session_id: str,
    resolution: ProjectResolution,
    *,
    text: str = "",
) -> dict[str, Any] | None:
    if not resolution.should_switch or not session_id:
        return None
    project = None
    try:
        project = project_store.get_project_by_id(resolution.project_id, cache_bust=True)
    except Exception:
        project = None
    workspace_snapshot = None
    if project is not None and _project_dir(project):
        try:
            workspace_snapshot = project_store.project_workspace_snapshot(project)
        except Exception:
            workspace_snapshot = None
    updated = switch_session_active_project(
        session_id=session_id,
        project_id=resolution.project_id,
        project_dir=resolution.project_dir,
        work_mode=resolution.work_mode or (project.work_mode if project is not None else "work"),
        project_name=resolution.project_name or (project.name if project is not None else ""),
        workspace_snapshot=workspace_snapshot,
        source=resolution.source,
        reason=resolution.reason,
        text_excerpt=str(text or "")[:160],
    )
    if updated is not None:
        logger.info(
            "[ProjectScope] switched session=%s from=%s to=%s(%s) source=%s reason=%s",
            session_id, resolution.from_project_id or resolution.from_project_dir,
            resolution.project_name or resolution.project_id, resolution.project_dir,
            resolution.source, resolution.reason,
        )
    return updated


def thread_bridge_block(
    session_id: str,
    session_metadata: dict[str, Any] | None,
    *,
    limit: int = 4,
) -> str:
    """Compact recent-thread digest for switched sessions (bounded, labelled)."""
    if not session_id or not isinstance(session_metadata, dict):
        return ""
    segments = session_metadata.get("project_segments") or []
    ctx = active_project_context(session_metadata)
    switched = (
        isinstance(segments, list) and len(segments) > 1
    ) or (
        str(ctx.get("project_id") or "") != str(ctx.get("origin_project_id") or "")
        and bool(ctx.get("project_id"))
    )
    if not switched:
        return ""
    try:
        from jiuwenswarm.server.runtime.session.session_history import read_recent_conversation

        rows = read_recent_conversation(session_id, limit=max(1, min(8, limit)))
    except Exception:
        return ""
    if not rows:
        return ""
    lines = [
        "# 会话线程桥（最近对话线索，仅作连续性参考；当前项目事实以当前项目作用域/项目记忆为准）",
    ]
    for row in rows[-limit:]:
        role = "他" if str(row.get("role")) in {"user", "human"} else "我"
        content = " ".join(str(row.get("content") or "").split())[:180]
        if content:
            lines.append(f"- {role}：{content}")
    return "\n".join(lines) if len(lines) > 1 else ""


def attach_active_project_metadata(
    metadata: dict[str, Any] | None,
    session_metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    """Attach active project execution hints to request metadata."""
    from jiuwenswarm.common.active_project import active_project_request_metadata

    out = dict(metadata or {})
    active = active_project_request_metadata(session_metadata)
    if active.get("project_id") or active.get("project_dir"):
        out["mozi_active_project"] = active
        out["mozi_active_project_roots"] = list(active.get("roots") or [])
    return out


__all__ = [
    "ProjectResolution",
    "project_id_for_dir",
    "ensure_project_for_dir",
    "build_project_menu",
    "resolve_project_hint",
    "resolve_project_switch",
    "apply_project_switch",
    "attach_active_project_metadata",
    "thread_bridge_block",
]
