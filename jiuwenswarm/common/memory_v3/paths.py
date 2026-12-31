# coding: utf-8
"""Memory V3 paths: a standalone, physically separated store under profile/memory_v3/.

Phase 1 keeps the line/capsule store out of the legacy memory trees so the
schema can settle before any migration (see docs/designs/记忆架构建模基线-定稿设计.md).
"""
from __future__ import annotations

from pathlib import Path


def memory_v3_dir() -> Path:
    """Return ``<profile>/memory_v3`` (data dir + profile/memory_v3)."""
    from jiuwenswarm.common.paths import get_profile_data_dir

    return get_profile_data_dir() / "memory_v3"


def lines_db_path() -> Path:
    """Line registry + session binding + wake log database."""
    return memory_v3_dir() / "lines.sqlite3"


def capsules_db_path() -> Path:
    """Capsule pointer index database (separate DB from lines)."""
    return memory_v3_dir() / "capsules.sqlite3"


def ledger_db_path() -> Path:
    """Scoped ledger database (L2 project ledger + L3 companion entries + recall log).

    Phase 2 defense #1: physically separate from lines/capsules so scope queries
    never cross stores by accident.
    """
    return memory_v3_dir() / "ledger.sqlite3"


__all__ = ["memory_v3_dir", "lines_db_path", "capsules_db_path", "ledger_db_path"]
