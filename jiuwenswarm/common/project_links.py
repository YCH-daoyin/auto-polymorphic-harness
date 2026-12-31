# coding: utf-8
"""Explicit project-memory link graph.

Links are opt-in edges between two visible project_ids. Linked projects are
retrieved only on demand / when a query matches; writes always stay in the
active project's own memory namespace and retrieval results carry provenance.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from jiuwenswarm.common.paths import get_agent_root_dir

_LOCK = threading.RLock()


def links_path() -> Path:
    return get_agent_root_dir() / "project_links.json"


def _read() -> list[dict[str, Any]]:
    path = links_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    links = data.get("links") if isinstance(data, dict) else data
    return [dict(item) for item in (links or []) if isinstance(item, dict)]


def _write(links: list[dict[str, Any]]) -> None:
    path = links_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".project_links.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"version": 1, "links": links}, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def _pair_key(a: str, b: str) -> tuple[str, str]:
    x, y = sorted((str(a).strip(), str(b).strip()))
    return x, y


def list_links() -> list[dict[str, Any]]:
    with _LOCK:
        return _read()


def link_projects(
    source_project_id: str,
    target_project_id: str,
    *,
    scope: str = "shared",
    purpose: str = "",
) -> dict[str, Any]:
    source = str(source_project_id or "").strip()
    target = str(target_project_id or "").strip()
    if not source or not target:
        raise ValueError("project ids are required")
    if source == target:
        raise ValueError("cannot link a project to itself")
    pair = _pair_key(source, target)
    with _LOCK:
        links = _read()
        for item in links:
            a, b = _pair_key(str(item.get("source_project_id") or ""), str(item.get("target_project_id") or ""))
            if (a, b) == pair:
                item.update({
                    "scope": str(scope or "shared")[:40],
                    "purpose": str(purpose or "")[:200],
                    "updated_at": time.time(),
                })
                _write(links)
                return item
        entry = {
            "source_project_id": source,
            "target_project_id": target,
            "scope": str(scope or "shared")[:40],
            "purpose": str(purpose or "")[:200],
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        links.append(entry)
        _write(links)
        return entry


def unlink_projects(source_project_id: str, target_project_id: str) -> bool:
    pair = _pair_key(source_project_id, target_project_id)
    with _LOCK:
        links = _read()
        kept = []
        removed = False
        for item in links:
            a, b = _pair_key(
                str(item.get("source_project_id") or ""),
                str(item.get("target_project_id") or ""),
            )
            if (a, b) == pair:
                removed = True
                continue
            kept.append(item)
        if removed:
            _write(kept)
        return removed


def linked_project_ids(project_id: str | None) -> list[str]:
    pid = str(project_id or "").strip()
    if not pid:
        return []
    out: list[str] = []
    with _LOCK:
        for item in _read():
            source = str(item.get("source_project_id") or "").strip()
            target = str(item.get("target_project_id") or "").strip()
            other = target if source == pid else source if target == pid else ""
            if other and other not in out:
                out.append(other)
    return out


def linked_project_links(project_id: str | None) -> list[dict[str, Any]]:
    pid = str(project_id or "").strip()
    if not pid:
        return []
    out = []
    with _LOCK:
        for item in _read():
            source = str(item.get("source_project_id") or "").strip()
            target = str(item.get("target_project_id") or "").strip()
            if pid in {source, target}:
                out.append(dict(item))
    return out


__all__ = [
    "links_path",
    "list_links",
    "link_projects",
    "unlink_projects",
    "linked_project_ids",
    "linked_project_links",
]
