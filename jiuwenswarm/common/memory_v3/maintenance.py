# coding: utf-8
"""Memory V3 Phase 5: memory maintenance — forget / revoke / supersede, state TTL,
LLM-judged semantic merge on write, consolidation and recall de-dup.

Design baseline §五 "遗忘三分":

- ``forget``: truly delete the entry, record a tombstone so regenerated capsules
  and recall never bring it back, and strip matching pointers from stored capsules.
- ``revoke``: keep the original text, mark ``status='revoked'``; excluded from
  recall and from capsule pointers, never physically deleted.
- ``supersede``: new evidence replaces an old entry; old row becomes
  ``status='superseded'`` with ``superseded_by`` pointing at the new entry and the
  new row carries ``supersedes`` + ``version = old.version + 1``.

Permission gate matches ``recall.remember`` (defense #4): a project line may only
govern its own scope, the companion line only ``companion``; anything else is
denied and audited in ``governance_events``.

Semantic merge is judged by the LLM, never by kernel string rules; when the LLM
is unavailable the write path falls back to exact-text dedupe only.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable

from . import store

KIND_SPECIFICITY = {
    "interface": 4,
    "constraint": 4,
    "decision": 2,
    "output": 2,
    "state": 1,
    "note": 0,
    "preference": 3,
    "fact": 3,
    "coordinate": 2,
    "relation": 2,
    "emotion": 1,
    "belief": 1,
    "experience": 2,
}

_DEFAULT_STATE_TTL_HOURS = 48.0
_MERGE_LLM_TIMEOUT = 30.0
_MERGE_MAX_ACTIVE = 60
_SAME_FACT_MIN_NORM = 6


def _now(now: float | None = None) -> float:
    return float(now if now is not None else time.time())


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


# ── state TTL ────────────────────────────────────────────────────────────────

def state_ttl_seconds() -> float:
    raw = os.environ.get("MOZI_MEMORY_V3_STATE_TTL_HOURS", "").strip()
    try:
        hours = float(raw) if raw else _DEFAULT_STATE_TTL_HOURS
    except ValueError:
        hours = _DEFAULT_STATE_TTL_HOURS
    return max(0.0, hours) * 3600.0


def state_expires_at(kind: str, *, now: float | None = None, explicit: float | None = None) -> float | None:
    """``state`` entries expire; explicit values always win."""
    if explicit is not None:
        return float(explicit)
    if str(kind or "").strip().lower() == "state":
        return _now(now) + state_ttl_seconds()
    return None


# ── normalization + tombstones ───────────────────────────────────────────────

def norm_text(text: Any) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(text or "").casefold())


def is_forgotten(scope: str, text: Any, *, tombstones: list[dict[str, Any]] | None = None) -> bool:
    norm = norm_text(text)
    if not norm:
        return False
    items = tombstones if tombstones is not None else store.list_tombstones(scope)
    for tomb in items:
        tn = str(tomb.get("text_norm") or "")
        if not tn:
            continue
        if norm == tn:
            return True
        if len(tn) >= _SAME_FACT_MIN_NORM and (tn in norm or norm in tn):
            return True
    return False


def is_revoked(scope: str, text: Any, *, entries: list[dict[str, Any]] | None = None) -> bool:
    """A revoked entry keeps its text: replay/write paths must not resurrect it."""
    norm = norm_text(text)
    if not norm:
        return False
    rows = entries
    if rows is None:
        try:
            rows = store.list_ledger_entries(scope, status="revoked", limit=300)
        except Exception:
            rows = []
    for entry in rows:
        en = norm_text(entry.get("text"))
        if not en:
            continue
        if norm == en:
            return True
        if len(en) >= _SAME_FACT_MIN_NORM and (en in norm or norm in en):
            return True
    return False


def drop_forgotten_pointers(line_id: str, pointers: list[Any]) -> tuple[list[Any], int]:
    """Remove pointers matching this line's forget tombstones; returns (kept, dropped)."""
    lid = str(line_id or "").strip()
    items = list(pointers or [])
    if not lid or not items:
        return items, 0
    from .recall import project_scope

    scope = project_scope(lid)
    try:
        tombstones = store.list_tombstones(scope)
    except Exception:
        return items, 0
    if not tombstones:
        return items, 0
    kept: list[Any] = []
    dropped = 0
    for item in items:
        text = item.get("text") if isinstance(item, dict) else item
        if is_forgotten(scope, text, tombstones=tombstones):
            dropped += 1
            continue
        kept.append(item)
    return kept, dropped


# ── permission gate + audit ──────────────────────────────────────────────────

def _audit(action: str, *, entry_id: str, scope: str, caller_scope: str, ok: bool,
           detail: str, now: float | None) -> None:
    try:
        store.log_governance_event(
            action=action, entry_id=entry_id, scope=scope,
            caller_scope=caller_scope, ok=ok, detail=detail, now=now,
        )
    except Exception:  # noqa: BLE001 - audit failure must not crash governance
        pass


def _authorize(entry: dict[str, Any], *, action: str, session_id: str, line_id: str,
               now: float | None) -> tuple[bool, str, str]:
    """Returns (allowed, caller_scope, error). Denials are audited."""
    from .recall import COMPANION_SCOPE, _caller_context

    call_line, caller_scope = _caller_context(session_id, line_id)
    entry_id = str(entry.get("entry_id") or "")
    scope = str(entry.get("scope") or "")
    if str(line_id or "").strip() and call_line is None:
        _audit(action, entry_id=entry_id, scope=scope, caller_scope="", ok=False,
               detail="caller_unknown", now=now)
        return False, "", "caller_unknown"
    if caller_scope.startswith("project:"):
        allowed = scope == caller_scope
    else:
        allowed = scope == COMPANION_SCOPE
    if not allowed:
        _audit(action, entry_id=entry_id, scope=scope, caller_scope=caller_scope, ok=False,
               detail="cross_scope_denied", now=now)
        return False, caller_scope, "cross_scope_denied"
    return True, caller_scope, ""


# ── 遗忘三分 ─────────────────────────────────────────────────────────────────

def forget_entry(entry_id: str, *, session_id: str = "", line_id: str = "",
                 reason: str = "", now: float | None = None) -> dict[str, Any]:
    """Truly delete an entry: delete matching rows, tombstone, purge capsules."""
    ts = _now(now)
    eid = str(entry_id or "").strip()
    result: dict[str, Any] = {
        "ok": False, "action": "forget", "error": "", "entry_id": eid,
        "deleted": 0, "capsule_pointers_removed": 0, "tombstone_id": "",
    }
    entry = store.get_ledger_entry(eid) if eid else None
    if entry is None:
        result["error"] = "entry_not_found"
        return result
    allowed, caller_scope, error = _authorize(entry, action="forget", session_id=session_id,
                                              line_id=line_id, now=ts)
    if not allowed:
        result["error"] = error
        return result
    scope = str(entry.get("scope") or "")
    tomb = store.add_tombstone(
        scope, str(entry.get("text") or ""), norm_text(entry.get("text")),
        source_entry_id=eid, reason=reason, now=ts,
    )
    deleted = 1 if store.delete_ledger_entry(eid) else 0
    # Same-fact duplicates in the same scope vanish with it.
    tombstones = store.list_tombstones(scope)
    for other in store.list_ledger_entries(scope, status=None, limit=500):
        if str(other.get("entry_id")) == eid:
            continue
        if is_forgotten(scope, other.get("text"), tombstones=tombstones):
            if store.delete_ledger_entry(str(other["entry_id"])):
                deleted += 1
    removed = 0
    if scope.startswith("project:"):
        target_line = scope.split(":", 1)[1]
        for capsule in store.list_capsules(target_line):
            pointers = list(capsule.get("pointers") or [])
            kept, dropped = drop_forgotten_pointers(target_line, pointers)
            if dropped:
                store.update_capsule_pointers(str(capsule["capsule_id"]), kept)
                removed += dropped
    _audit("forget", entry_id=eid, scope=scope, caller_scope=caller_scope, ok=True,
           detail=f"deleted={deleted} pointers_removed={removed} reason={reason}", now=ts)
    result.update({
        "ok": True, "scope": scope, "deleted": deleted,
        "capsule_pointers_removed": removed,
        "tombstone_id": tomb["tombstone_id"],
    })
    _log_info("[MemoryV3] forget entry=%s scope=%s deleted=%d pointers_removed=%d",
              eid, scope, deleted, removed)
    return result


def revoke_entry(entry_id: str, *, session_id: str = "", line_id: str = "",
                 reason: str = "", now: float | None = None) -> dict[str, Any]:
    """Keep the text, mark revoked; excluded from recall and capsule pointers."""
    ts = _now(now)
    eid = str(entry_id or "").strip()
    result: dict[str, Any] = {"ok": False, "action": "revoke", "error": "", "entry_id": eid}
    entry = store.get_ledger_entry(eid) if eid else None
    if entry is None:
        result["error"] = "entry_not_found"
        return result
    allowed, caller_scope, error = _authorize(entry, action="revoke", session_id=session_id,
                                              line_id=line_id, now=ts)
    if not allowed:
        result["error"] = error
        return result
    scope = str(entry.get("scope") or "")
    meta = dict(entry.get("meta") or {})
    meta["revoke_reason"] = str(reason or "")
    updated = store.update_ledger_entry(eid, status="revoked", meta_json=meta, now=ts)
    _audit("revoke", entry_id=eid, scope=scope, caller_scope=caller_scope, ok=True,
           detail=f"reason={reason}", now=ts)
    result.update({"ok": True, "scope": scope, "entry": updated})
    _log_info("[MemoryV3] revoke entry=%s scope=%s", eid, scope)
    return result


def supersede_entry(old_entry_id: str, kind: str, text: str, *, session_id: str = "",
                    line_id: str = "", source: str = "", reason: str = "",
                    meta: dict[str, Any] | None = None, now: float | None = None) -> dict[str, Any]:
    """New evidence replaces an old entry (old row kept as ``superseded``)."""
    ts = _now(now)
    old_id = str(old_entry_id or "").strip()
    result: dict[str, Any] = {"ok": False, "action": "supersede", "error": "", "entry": None}
    old = store.get_ledger_entry(old_id) if old_id else None
    if old is None:
        result["error"] = "entry_not_found"
        return result
    allowed, caller_scope, error = _authorize(old, action="supersede", session_id=session_id,
                                              line_id=line_id, now=ts)
    if not allowed:
        result["error"] = error
        return result
    from .recall import remember

    scope = str(old.get("scope") or "")
    merged_kind = _more_specific_kind(kind, str(old.get("kind") or ""))
    extra_meta = dict(meta or {})
    extra_meta["supersede_reason"] = str(reason or "")
    res = remember(
        scope, merged_kind, text,
        session_id=session_id, line_id=line_id, source=source or f"supersede:{old_id}",
        source_scope=scope, supersedes=old_id, meta=extra_meta, now=ts,
    )
    if not res.get("ok"):
        result["error"] = str(res.get("error") or "supersede_failed")
        _audit("supersede", entry_id=old_id, scope=scope, caller_scope=caller_scope,
               ok=False, detail=result["error"], now=ts)
        return result
    new_entry = res.get("entry") or {}
    _audit("supersede", entry_id=old_id, scope=scope, caller_scope=caller_scope, ok=True,
           detail=f"new={new_entry.get('entry_id')} version={new_entry.get('version')} reason={reason}",
           now=ts)
    result.update({"ok": True, "scope": scope, "entry": new_entry, "superseded": old_id})
    return result


# ── LLM-judged semantic merge ────────────────────────────────────────────────

_MERGE_SYSTEM = """你是墨小鱼的记忆维护员。给你同一作用域的现有 active 台账条目，以及本轮要写入的新候选。请对每个候选判断它和现有条目的语义关系。
只输出一行 JSON 数组，不要解释、不要代码围栏。每个候选一个元素（按 i 顺序，不遗漏）：
{"i":0,"action":"new|duplicate|supersede","target":"现有 entry_id 或空","kind":"最终 kind","reason":"一句"}
规则：
- duplicate：候选与某条现有条目说的是同一事实，且没有带来新信息 → target 填该条 entry_id。
- supersede：候选与某条现有条目是同一事实，但候选更新、更准确或更具体，应替代它 → target 填该条 entry_id。
- new：候选是新事实（与现有条目都不相同）→ target 留空。
- kind：同一事实有多种 kind 时选更具体的——interface / constraint 优先于 decision 泛化表述；state / note 最弱；不符合则沿用候选 kind。
- 拿不准就用 new，宁可不合并也不要误合并。"""

_CONSOLIDATE_SYSTEM = """你是墨小鱼的记忆维护员。下面是同一作用域当前 active 的台账条目（entry_id | kind | version | text）。请找出：
1) 说的是同一件事的多条（重复、近义、同一事实不同措辞、同一状态的新旧版本）；
2) 已被更新事实明显取代的旧状态/旧结论（保留新的那条）。
每组选一条保留（优先最新、最具体：interface / constraint 优先于 decision 泛化表述；新的状态/结论优先于旧的），其余列进 supersede。无法归组的不要输出。
只输出一行 JSON 数组，不要解释、不要代码围栏：
[{"keep":"entry_id","supersede":["entry_id",...],"kind":"保留条目若应换成更具体 kind 则填，否则空字符串","reason":"一句"}]
没有可合并的组就输出 []。"""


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


async def _call_json_llm(messages: list[dict[str, str]], llm: Callable[..., Any] | None,
                         *, timeout: float = _MERGE_LLM_TIMEOUT) -> str:
    if llm is None:
        from .turn_write import _default_llm as caller
    else:
        caller = llm
    try:
        return str(await caller(messages, max_tokens=1200, temperature=0.1, timeout=timeout) or "")
    except TypeError:
        return str(await caller(messages) or "")


def _more_specific_kind(a: str, b: str) -> str:
    ka = str(a or "").strip().lower()
    kb = str(b or "").strip().lower()
    if not ka:
        return kb
    if not kb:
        return ka
    return ka if KIND_SPECIFICITY.get(ka, 0) > KIND_SPECIFICITY.get(kb, 0) else kb


def _allowed_kinds_for_scope(scope: str) -> tuple[str, ...]:
    from .recall import COMPANION_KINDS, COMPANION_SCOPE, L2_KINDS

    if scope == COMPANION_SCOPE:
        return tuple(COMPANION_KINDS)
    return tuple(L2_KINDS)


def _validate_decisions(raw: str, count: int, active_by_id: dict[str, dict[str, Any]],
                        allowed_kinds: tuple[str, ...]) -> list[dict[str, Any]] | None:
    if count <= 0:
        return []
    arr = _extract_json_array(raw)
    if arr is None:
        return None
    by_index: dict[int, dict[str, Any]] = {}
    for item in arr:
        if not isinstance(item, dict):
            return None
        try:
            idx = int(item.get("i"))
        except Exception:
            return None
        action = str(item.get("action") or "").strip().lower()
        if action not in {"new", "duplicate", "supersede"}:
            return None
        if idx < 0 or idx >= count or idx in by_index:
            return None
        target = str(item.get("target") or "").strip()
        if action in {"duplicate", "supersede"}:
            if target not in active_by_id:
                action = "new"
                target = ""
        kind = str(item.get("kind") or "").strip().lower()
        if kind not in allowed_kinds:
            kind = ""
        by_index[idx] = {
            "action": action, "target": target, "kind": kind,
            "reason": str(item.get("reason") or "")[:120],
        }
    if len(by_index) != count:
        return None
    return [by_index[i] for i in range(count)]


async def decide_merges(scope: str, candidates: list[dict[str, str]], *, llm: Callable[..., Any] | None = None,
                        now: float | None = None) -> list[dict[str, Any]] | None:
    """LLM batch judgment: for each candidate, new / duplicate / supersede against active entries.

    Returns ``None`` when the LLM output cannot be trusted (caller falls back to
    exact-text dedupe only).
    """
    ts = _now(now)
    allowed_kinds = _allowed_kinds_for_scope(scope)
    active = store.list_ledger_entries(
        scope, status="active", limit=_MERGE_MAX_ACTIVE, now=ts,
    )
    active_by_id = {str(e.get("entry_id")): e for e in active}
    if not active:
        return [{"action": "new", "target": "", "kind": "", "reason": "no_existing"} for _ in candidates]
    existing_lines = [
        f"{e.get('entry_id')} | {e.get('kind')} | {' '.join(str(e.get('text') or '').split())[:180]}"
        for e in active
    ]
    cand_lines = [
        f"{i} | {c.get('kind') or 'note'} | {' '.join(str(c.get('text') or '').split())[:240]}"
        for i, c in enumerate(candidates)
    ]
    user = (
        "【现有 active 条目】\n" + "\n".join(existing_lines)
        + "\n\n【新候选】\n" + "\n".join(cand_lines)
        + "\n\n请对每个候选给出决定，输出 JSON 数组。"
    )
    messages = [
        {"role": "system", "content": _MERGE_SYSTEM},
        {"role": "user", "content": user},
    ]
    try:
        raw = await _call_json_llm(messages, llm)
    except Exception as exc:  # noqa: BLE001 - merge judge degrades to exact dedupe
        _log_warning("[MemoryV3] merge judge failed scope=%s error=%s", scope, type(exc).__name__)
        return None
    decisions = _validate_decisions(raw, len(candidates), active_by_id, allowed_kinds)
    if decisions is None:
        _log_warning(
            "[MemoryV3] merge judge unparsable scope=%s raw_len=%d candidates=%d",
            scope, len(raw), len(candidates),
        )
    return decisions


async def apply_candidates(
    scope: str,
    candidates: list[dict[str, str]],
    *,
    source: str,
    source_scope: str = "",
    session_id: str = "",
    line_id: str = "",
    llm: Callable[..., Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Write candidates through gates with LLM-judged semantic merge.

    Used by turn-level writes (Phase 4a) and capsule pointer replay (Phase 2).
    """
    from .recall import remember

    ts = _now(now)
    out: dict[str, Any] = {
        "scope": scope, "written": 0, "deduped": 0, "superseded": 0,
        "forgotten_skipped": 0, "entries": [], "merge_judged": False,
    }
    allowed_kinds = _allowed_kinds_for_scope(scope)
    tombstones = []
    revoked_rows: list[dict[str, Any]] = []
    try:
        tombstones = store.list_tombstones(scope)
        revoked_rows = store.list_ledger_entries(scope, status="revoked", limit=300)
    except Exception:
        pass
    pending: list[dict[str, str]] = []
    for raw in candidates or []:
        kind = str(raw.get("kind") or "note").strip().lower()
        if kind not in allowed_kinds:
            kind = "note" if "note" in allowed_kinds else (allowed_kinds[0] if allowed_kinds else "note")
        text = " ".join(str(raw.get("text") or "").split())
        if not text:
            continue
        if is_forgotten(scope, text, tombstones=tombstones):
            out["forgotten_skipped"] += 1
            continue
        if is_revoked(scope, text, entries=revoked_rows):
            out["revoked_skipped"] = int(out.get("revoked_skipped") or 0) + 1
            continue
        existing = store.find_active_ledger_entry(scope, kind, text)
        if existing is not None:
            out["deduped"] += 1
            out["entries"].append({"kind": kind, "text": text, "deduped": True})
            continue
        pending.append({"kind": kind, "text": text})
    if not pending:
        return out
    decisions: list[dict[str, Any]] | None = None
    try:
        decisions = await decide_merges(scope, pending, llm=llm, now=ts)
    except Exception as exc:  # noqa: BLE001
        _log_warning("[MemoryV3] merge judge crashed scope=%s error=%s", scope, type(exc).__name__)
        decisions = None
    out["merge_judged"] = decisions is not None
    for idx, cand in enumerate(pending):
        decision = decisions[idx] if decisions else {"action": "new", "target": "", "kind": ""}
        action = str(decision.get("action") or "new")
        target = str(decision.get("target") or "")
        kind = cand["kind"]
        if str(decision.get("kind") or ""):
            kind = _more_specific_kind(kind, str(decision["kind"]))
        supersedes_id = ""
        if action in {"duplicate", "supersede"}:
            old = store.get_ledger_entry(target) if target else None
            if old is None or old.get("scope") != scope or old.get("status") != "active":
                action = "new"
            elif action == "duplicate":
                out["deduped"] += 1
                out["entries"].append({"kind": cand["kind"], "text": cand["text"], "deduped": True})
                continue
            else:
                kind = _more_specific_kind(kind, str(old.get("kind") or ""))
                supersedes_id = target
        result = remember(
            scope, kind, cand["text"],
            session_id=session_id, line_id=line_id, source=source,
            source_scope=source_scope or scope, supersedes=supersedes_id,
            meta={"merge_action": action, "merge_reason": str(decision.get("reason") or "")},
            now=ts,
        )
        if not result.get("ok"):
            continue
        out["entries"].append({
            "kind": kind, "text": cand["text"],
            "entry_id": (result.get("entry") or {}).get("entry_id"),
            "action": action,
        })
        if result.get("deduped"):
            out["deduped"] += 1
        elif supersedes_id:
            out["superseded"] += 1
        else:
            out["written"] += 1
    return out


# ── consolidation (backfill / maintenance pass) ──────────────────────────────

async def consolidate_scope(scope: str, *, llm: Callable[..., Any] | None = None,
                            now: float | None = None, dry_run: bool = False) -> dict[str, Any]:
    """One maintenance pass: backfill state expiry + LLM-driven supersede of duplicates."""
    ts = _now(now)
    out: dict[str, Any] = {
        "ok": False, "scope": scope, "error": "", "active_before": 0, "active_after": 0,
        "states_expired_set": 0, "groups": [], "superseded": 0, "dry_run": bool(dry_run),
    }
    entries = store.list_ledger_entries(scope, status="active", limit=500, include_expired=True)
    out["active_before"] = len(entries)
    allowed_kinds = _allowed_kinds_for_scope(scope)
    ttl = state_ttl_seconds()
    expired_set = 0
    for entry in entries:
        if str(entry.get("kind")) != "state" or entry.get("expires_at") is not None:
            continue
        expires_at = float(entry.get("updated_at") or entry.get("created_at") or ts) + ttl
        expired_set += 1
        if not dry_run:
            store.update_ledger_entry(str(entry["entry_id"]), expires_at=expires_at, now=ts)
            entry["expires_at"] = expires_at
    out["states_expired_set"] = expired_set
    if len(entries) < 2:
        out["ok"] = True
        out["active_after"] = len(entries)
        return out
    lines = [
        f"{e.get('entry_id')} | {e.get('kind')} | v{int(e.get('version') or 1)} | "
        f"{' '.join(str(e.get('text') or '').split())[:200]}"
        for e in entries[:120]
    ]
    messages = [
        {"role": "system", "content": _CONSOLIDATE_SYSTEM},
        {"role": "user", "content": "【台账条目】\n" + "\n".join(lines) + "\n\n请输出需要合并的组 JSON 数组。"},
    ]
    try:
        raw = await _call_json_llm(messages, llm, timeout=45.0)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"llm_error:{type(exc).__name__}"
        _log_warning("[MemoryV3] consolidate llm failed scope=%s error=%s", scope, type(exc).__name__)
        return out
    groups_raw = _extract_json_array(raw)
    if groups_raw is None:
        out["error"] = "llm_unparsable"
        _log_warning("[MemoryV3] consolidate unparsable scope=%s raw_len=%d", scope, len(raw))
        return out
    active_by_id = {str(e["entry_id"]): e for e in entries}
    touched: set[str] = set()
    applied_groups: list[dict[str, Any]] = []
    superseded = 0
    for grp in groups_raw:
        if not isinstance(grp, dict):
            continue
        keep_id = str(grp.get("keep") or "").strip()
        losers = [str(x).strip() for x in (grp.get("supersede") or []) if str(x).strip()]
        if keep_id not in active_by_id or keep_id in touched:
            continue
        losers = [x for x in losers if x in active_by_id and x != keep_id and x not in touched]
        if not losers:
            continue
        keep = active_by_id[keep_id]
        kind_hint = str(grp.get("kind") or "").strip().lower()
        winner_kind = str(keep.get("kind") or "")
        if kind_hint in allowed_kinds:
            winner_kind = _more_specific_kind(winner_kind, kind_hint)
        loser_rows = sorted(
            (active_by_id[x] for x in losers),
            key=lambda e: (int(e.get("version") or 1), float(e.get("updated_at") or 0.0)),
            reverse=True,
        )
        max_version = max([int(keep.get("version") or 1)] + [int(e.get("version") or 1) for e in loser_rows])
        new_version = max(max_version, int(keep.get("version") or 1) + 1 if loser_rows else max_version)
        chain_prev = str(loser_rows[0]["entry_id"])
        touched.add(keep_id)
        for loser in loser_rows:
            touched.add(str(loser["entry_id"]))
        superseded += len(loser_rows)
        applied_groups.append({
            "keep": keep_id, "superseded": [str(e["entry_id"]) for e in loser_rows],
            "kind": winner_kind, "version": new_version, "reason": str(grp.get("reason") or "")[:120],
        })
        if dry_run:
            continue
        store.update_ledger_entry(
            keep_id, kind=winner_kind, version=new_version, supersedes=chain_prev,
            expires_at=keep.get("expires_at"), now=ts,
        )
        for loser in loser_rows:
            store.update_ledger_entry(
                str(loser["entry_id"]), status="superseded", superseded_by=keep_id, now=ts,
            )
    out["groups"] = applied_groups
    out["superseded"] = superseded
    out["ok"] = True
    out["active_after"] = max(0, len(entries) - superseded)
    _log_info(
        "[MemoryV3] consolidate scope=%s active_before=%d superseded=%d groups=%d states_ttl=%d dry_run=%s",
        scope, out["active_before"], superseded, len(applied_groups), expired_set, dry_run,
    )
    return out


__all__ = [
    "KIND_SPECIFICITY", "state_ttl_seconds", "state_expires_at", "norm_text",
    "is_forgotten", "is_revoked", "drop_forgotten_pointers",
    "forget_entry", "revoke_entry", "supersede_entry",
    "decide_merges", "apply_candidates", "consolidate_scope",
]
