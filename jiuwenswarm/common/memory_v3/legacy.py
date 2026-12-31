# coding: utf-8
"""Memory V3 Phase 3: read-only bridge to legacy companion memory (L3) and L0 coordinates.

Design baseline §二/D3/D4:
* 陪伴线 L3 总账 = legacy ``workspace/memory/memory.db`` memories table
  (preference / user_fact / episode / relation / emotion_pattern / ...).
  Raw companion utterances (``kind='utterance'``) are **not** part of L3 —
  D3 keeps 原话 in L4 only — so they are never bridged here.
* L0 坐标块 = the always-known coordinate files in the agent workspace
  (SOUL.md / IDENTITY.md / USER.md / relation_profile.json).
* Read matrix: companion caller reads L0 + full L3; a project line reads
  L0 + L3 preference/fact only (D4). Everything returned here is read-only.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from . import store

# v3 ledger kind -> legacy memory.db kinds (D3: utterance deliberately absent)
LEGACY_KINDS_BY_V3: dict[str, tuple[str, ...]] = {
    "fact": ("user_fact",),
    "preference": ("preference",),
    "experience": ("episode",),
    "relation": ("relation",),
    "emotion": ("emotion_pattern",),
    "belief": (),
    "coordinate": (),
}

LEGACY_TO_V3_KIND = {
    "user_fact": "fact",
    "preference": "preference",
    "episode": "experience",
    "relation": "relation",
    "emotion_pattern": "emotion",
}

L0_FILES: tuple[tuple[str, str], ...] = (
    ("soul", "SOUL.md"),
    ("identity", "IDENTITY.md"),
    ("user", "USER.md"),
    ("relation", "relation_profile.json"),
)
_L0_MAX_CHARS = 400
_LEGACY_MAX_CHARS = 1000
_MAX_SCAN_ROWS = 600


def workspace_dir() -> Path:
    """Agent workspace holding legacy ``memory/memory.db`` and L0 files.

    Kept as a module-level function so tests can patch it to an isolated dir.
    """
    from jiuwenswarm.common.paths import get_agent_workspace_dir

    return Path(get_agent_workspace_dir())


def legacy_db_path() -> Path:
    return workspace_dir() / "memory" / "memory.db"


def legacy_kinds_for(v3_kinds: tuple[str, ...] | list[str]) -> list[str]:
    out: list[str] = []
    for v3_kind in v3_kinds:
        for legacy_kind in LEGACY_KINDS_BY_V3.get(str(v3_kind), ()):
            if legacy_kind not in out:
                out.append(legacy_kind)
    return out


def search_legacy_l3(
    query: str,
    *,
    v3_kinds: tuple[str, ...] | list[str] = (),
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Search legacy L3 memories (read-only) restricted to ``v3_kinds``."""
    legacy_kinds = legacy_kinds_for(v3_kinds)
    if not legacy_kinds or limit <= 0:
        return []
    path = legacy_db_path()
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
    except Exception:
        return []
    try:
        placeholders = ",".join("?" for _ in legacy_kinds)
        rows = conn.execute(
            f"SELECT id, kind, text, updated_at FROM memories "
            f"WHERE deleted_at IS NULL AND superseded_by IS NULL AND kind IN ({placeholders}) "
            f"ORDER BY updated_at DESC LIMIT ?",
            [*legacy_kinds, _MAX_SCAN_ROWS],
        ).fetchall()
    except Exception:
        rows = []
    finally:
        try:
            conn.close()
        except Exception:
            pass

    q = str(query or "").strip()
    scored: list[tuple[int, float, dict[str, Any]]] = []
    for row in rows:
        kind = str(row["kind"] or "")
        text = " ".join(str(row["text"] or "").split())
        if not text:
            continue
        if q:
            score = store._query_score(q, text.casefold())
            if score <= 0:
                continue
        else:
            score = 1
        v3_kind = LEGACY_TO_V3_KIND.get(kind, kind)
        try:
            updated = float(row["updated_at"] or 0.0)
        except (TypeError, ValueError):
            updated = 0.0
        scored.append((score, updated, {
            "scope": "companion",
            "layer": "l3_legacy",
            "kind": v3_kind,
            "legacy_kind": kind,
            "legacy_id": str(row["id"] or ""),
            "text": text[:_LEGACY_MAX_CHARS],
            "source": f"legacy_l3:{kind}",
            "version": 1,
            "read_only": True,
            "updated_at": updated,
            "score": score,
        }))
    scored.sort(key=lambda item: (-item[0], -item[1]))
    return [item for _, _, item in scored[: max(0, int(limit))]]


def _l0_text(label: str, path: Path) -> str:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if path.suffix.lower() == ".json":
        try:
            data = json.loads(raw)
            profile = data.get("profile") if isinstance(data, dict) else None
            if isinstance(profile, dict):
                rels = "；".join(str(x) for x in (profile.get("important_relations") or []))
                prefs = "；".join(str(x) for x in (profile.get("preferences") or []))
                text = "；".join(x for x in (rels, prefs) if x)
                return text[:_L0_MAX_CHARS]
        except Exception:
            pass
    return " ".join(raw.split())[:_L0_MAX_CHARS]


def l0_coordinates(query: str = "", *, limit: int = 4) -> list[dict[str, Any]]:
    """L0 coordinate block entries (read-only, never includes other lines)."""
    ws = workspace_dir()
    q = str(query or "").strip()
    hits: list[tuple[int, dict[str, Any]]] = []
    for label, name in L0_FILES:
        path = ws / name
        if not path.exists():
            continue
        text = _l0_text(label, path)
        if not text:
            continue
        if q:
            score = store._query_score(q, text.casefold())
            if score <= 0:
                continue
        else:
            score = 1
        hits.append((score, {
            "scope": "companion",
            "layer": "l0",
            "kind": "coordinate",
            "text": f"[{label}] {text}",
            "source": f"legacy_l0:{name}",
            "version": 1,
            "read_only": True,
            "score": score,
        }))
    hits.sort(key=lambda item: -item[0])
    return [item for _, item in hits[: max(0, int(limit))]]


__all__ = [
    "LEGACY_KINDS_BY_V3", "LEGACY_TO_V3_KIND", "L0_FILES",
    "workspace_dir", "legacy_db_path", "legacy_kinds_for",
    "search_legacy_l3", "l0_coordinates",
]
