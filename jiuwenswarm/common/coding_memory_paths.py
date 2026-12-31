# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Helpers for resolving project-scoped coding memory paths."""

from __future__ import annotations

import hashlib
import logging
import ntpath
import os
import re
import shutil
import unicodedata
from os import PathLike

logger = logging.getLogger(__name__)

DEFAULT_CODING_MEMORY_PROJECT = "default"
CODING_MEMORY_PROJECT_HASH_LENGTH = 12
CODING_MEMORY_PROJECT_NAME_MAX_BYTES = 80

_INVALID_DIRECTORY_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _normalize_coding_memory_project_path(
    project_dir: str | PathLike[str],
) -> str:
    """Return the canonical path used to isolate a project's coding memory.

    The runtime agent manager already casefolds ``project_dir``
    (``server/runtime/agent_manager.py::_normalize_project_dir``) and writes
    that value back into ``config["project_dir"]``.  The parent agent therefore
    derives its ``CodingMemoryRail`` directory from a casefolded path, while
    the auto-memory extractor receives the raw client-supplied path.  On
    case-sensitive filesystems ``os.path.normcase`` is a no-op, so without an
    explicit casefold the two components derive different directory keys and
    the extractor's writes are rejected by its own sandbox
    (``Access denied ... outside sandbox``, #6867).

    Casefolding here is deliberate: it keeps the coding-memory key aligned with
    the project identity the agent layer has *already* casefolded, rather than
    introducing a new identity rule.  Paths that genuinely differ still map to
    distinct keys after casefolding (e.g. ``/a/frontend`` and ``/b/frontend``),
    so same-named projects at different locations remain isolated.  NFC
    normalization is applied last so Unicode-equivalent spellings converge too.
    """
    expanded = os.path.expanduser(str(project_dir).strip())
    canonical = os.path.realpath(os.path.abspath(expanded))
    canonical = os.path.normcase(os.path.normpath(canonical))
    canonical = canonical.casefold()
    return unicodedata.normalize("NFC", canonical)


def _sanitize_coding_memory_project_name(project_name: str) -> str:
    """Return a readable, cross-platform-safe storage-directory prefix."""
    sanitized = _INVALID_DIRECTORY_CHARS.sub("_", project_name)
    sanitized = sanitized.strip().rstrip(". ")
    encoded = sanitized.encode("utf-8", errors="surrogatepass")
    if len(encoded) <= CODING_MEMORY_PROJECT_NAME_MAX_BYTES:
        return sanitized
    return encoded[:CODING_MEMORY_PROJECT_NAME_MAX_BYTES].decode(
        "utf-8", errors="ignore"
    )


def legacy_coding_memory_project_name(project_dir: str | PathLike[str] | None) -> str:
    """Legacy path-hash key kept for migrating/reading old memory directories."""
    if project_dir is None:
        return DEFAULT_CODING_MEMORY_PROJECT

    raw_project_dir = str(project_dir).strip()
    if not raw_project_dir:
        return DEFAULT_CODING_MEMORY_PROJECT

    canonical_path = _normalize_coding_memory_project_path(raw_project_dir)
    project_name = ntpath.basename(canonical_path.rstrip("/\\"))
    project_name = _sanitize_coding_memory_project_name(project_name)
    if not project_name:
        project_name = "project"

    path_hash = hashlib.sha256(
        canonical_path.encode("utf-8", errors="surrogatepass")
    ).hexdigest()[:CODING_MEMORY_PROJECT_HASH_LENGTH]
    return f"{project_name}-{path_hash}"


def resolve_coding_memory_project_name(
    project_dir: str | PathLike[str] | None,
    *,
    project_id: str | None = None,
) -> str:
    """Return the stable project memory key used under ``coding_memory/``.

    When ``project_id`` is provided it is the canonical identity (stable across
    directory moves/worktrees); otherwise fall back to the legacy path-hash
    key so existing callers remain compatible.
    """
    clean_id = str(project_id or "").strip()
    if clean_id and clean_id not in {"default", "default_code"}:
        safe_id = _sanitize_coding_memory_project_name(clean_id)
        if safe_id:
            return f"project-{safe_id}"
    return legacy_coding_memory_project_name(project_dir)


def _ensure_coding_memory_dir_key(
    *,
    agent_workspace_dir: str | PathLike[str],
    project_dir: str | PathLike[str] | None,
    project_id: str | None = None,
    migrate_legacy: bool = True,
) -> str:
    base = os.path.join(os.path.abspath(str(agent_workspace_dir)), "coding_memory")
    target = os.path.join(
        base,
        resolve_coding_memory_project_name(project_dir, project_id=project_id),
    )
    clean_id = str(project_id or "").strip()
    if (
        migrate_legacy
        and clean_id
        and clean_id not in {"default", "default_code"}
        and project_dir is not None
        and str(project_dir).strip()
    ):
        legacy = os.path.join(base, legacy_coding_memory_project_name(project_dir))
        if legacy != target and os.path.isdir(legacy):
            target_empty = (not os.path.isdir(target)) or not any(os.scandir(target))
            if target_empty:
                try:
                    shutil.copytree(legacy, target, dirs_exist_ok=True)
                    logger.info(
                        "[coding_memory] migrated legacy project memory %s -> %s",
                        legacy, target,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "[coding_memory] legacy memory migration failed %s -> %s: %s",
                        legacy, target, exc,
                    )
    return target


def resolve_project_coding_memory_dir(
    *,
    agent_workspace_dir: str | PathLike[str],
    project_dir: str | PathLike[str] | None,
    project_id: str | None = None,
    migrate_legacy: bool = True,
) -> str:
    """Resolve ``<agent_workspace>/coding_memory/<project_id key>``."""
    return _ensure_coding_memory_dir_key(
        agent_workspace_dir=agent_workspace_dir,
        project_dir=project_dir,
        project_id=project_id,
        migrate_legacy=migrate_legacy,
    )
