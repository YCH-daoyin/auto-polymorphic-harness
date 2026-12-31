# coding: utf-8
"""Kernel write-scope rail for the session's active project.

Direct file-mutating tools may only write inside the active project's allowed
roots. Violations are skipped before execution and returned to the model with
an explicit project-scope instruction; a ``project.scope.violation`` event is
logged. This is a kernel boundary, not a prompt reminder.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.schema.message import ToolMessage
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.core.sys_operation.cwd import get_cwd
from openjiuwen.harness.rails.base import DeepAgentRail

_WRITE_TOOLS = frozenset({
    "write_file",
    "write_text_file",
    "edit_file",
    "multi_edit",
    "apply_patch",
    "delete_file",
    "delete",
    "move_file",
    "rename_file",
})
_PATH_KEYS = frozenset({
    "path",
    "file_path",
    "filepath",
    "file",
    "filename",
    "target",
    "target_path",
    "destination",
    "dest",
    "source",
    "src",
    "old_path",
    "new_path",
    "paths",
    "files",
})


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(os.path.expanduser(path))))


def _within(candidate: str, root: str) -> bool:
    try:
        c = _norm(candidate)
        r = _norm(root)
    except Exception:
        return False
    return c == r or c.startswith(r.rstrip("/\\") + os.sep)


def _paths_from_args(args: Any) -> list[str]:
    if isinstance(args, str) and args.strip():
        try:
            args = json.loads(args)
        except Exception:
            return []
    if not isinstance(args, dict):
        return []
    found: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            found.append(value.strip())
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str) and item.strip():
                    found.append(item.strip())

    for key, value in args.items():
        key_l = str(key).lower()
        if key_l in _PATH_KEYS or key_l.endswith("_path") or key_l.endswith("path"):
            add(value)
        elif key_l in {"edits", "changes"} and isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    for sub_key in ("path", "file_path", "filepath"):
                        add(item.get(sub_key))
    # dedupe preserving order
    out: list[str] = []
    for item in found:
        if item not in out:
            out.append(item)
    return out


class ProjectScopeRail(DeepAgentRail):
    """Block direct file writes outside the active project's roots."""

    priority = 94

    def __init__(self, *, language: str = "cn") -> None:
        super().__init__()
        self.language = language
        self._roots: tuple[str, ...] = ()
        self._project_id = ""
        self._project_name = ""
        self._enabled = False

    def configure(
        self,
        *,
        roots: tuple[str, ...] | list[str] | None,
        project_id: str = "",
        project_name: str = "",
    ) -> None:
        clean: list[str] = []
        seen: set[str] = set()
        for raw in roots or ():
            text = str(raw or "").strip()
            if not text:
                continue
            key = _norm(text)
            if key not in seen:
                seen.add(key)
                clean.append(text)
        self._roots = tuple(clean)
        self._project_id = str(project_id or "").strip()
        self._project_name = str(project_name or "").strip()
        self._enabled = bool(self._roots)

    @property
    def roots(self) -> tuple[str, ...]:
        return self._roots

    def _block(self, ctx: AgentCallbackContext, tool_name: str, bad_path: str) -> None:
        inputs = ctx.inputs
        language = str(self.language or "cn").lower()
        project_label = self._project_name or self._project_id or "当前项目"
        roots_label = "、".join(self._roots[:3])
        if language.startswith("en"):
            message = (
                f"[project.scope] `{tool_name}` target `{bad_path}` is outside the active project "
                f"`{project_label}` (allowed roots: {roots_label}). If you really need another "
                "project, switch project explicitly (mention its name/path) or use an approved "
                "additional directory; do not write across projects."
            )
        else:
            message = (
                f"[project.scope] `{tool_name}` 要写的 `{bad_path}` 不在当前项目"
                f"「{project_label}」的允许根内（允许：{roots_label}）。"
                "如果要操作其他项目，请先明确说出项目名或路径切换项目作用域；"
                "或把它显式加入 additional roots。不要跨项目写入。"
            )
        tool_call = getattr(inputs, "tool_call", None)
        tool_call_id = str(getattr(tool_call, "id", "") or "")
        ctx.extra["_skip_tool"] = True
        inputs.tool_result = message
        inputs.tool_msg = ToolMessage(content=message, tool_call_id=tool_call_id)
        logger.warning(
            "[ProjectScopeRail] %s",
            json.dumps({
                "event": "project.scope.violation",
                "tool": tool_name,
                "path": bad_path,
                "project_id": self._project_id,
                "project_name": self._project_name,
                "roots": list(self._roots),
            }, ensure_ascii=False),
        )

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        if not self._enabled:
            return
        inputs = getattr(ctx, "inputs", None)
        tool_name = str(getattr(inputs, "tool_name", "") or "")
        if tool_name not in _WRITE_TOOLS:
            return
        args = getattr(inputs, "tool_args", None)
        paths = _paths_from_args(args)
        if not paths:
            return
        try:
            base_cwd = get_cwd() or (self._roots[0] if self._roots else os.getcwd())
        except Exception:
            base_cwd = self._roots[0] if self._roots else os.getcwd()
        for raw_path in paths:
            expanded = os.path.expanduser(raw_path)
            if not os.path.isabs(expanded):
                expanded = os.path.join(base_cwd, expanded)
            # For move/rename/delete both source and destination must be inside scope;
            # note: move_file may read source from allowed root and write dest; both
            # are checked here for fail-closed behavior.
            if not any(_within(expanded, root) for root in self._roots):
                self._block(ctx, tool_name, raw_path)
                return


__all__ = ["ProjectScopeRail"]
