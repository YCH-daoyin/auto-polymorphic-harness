# coding: utf-8
"""Memory V3 Phase 2: scoped ledger recall, permission matrix and assembly gates.

Design baseline ``docs/designs/记忆架构建模基线-定稿设计.md`` (D1-D9 + four defenses):

1. Physical separation: ledger lives in its own ``ledger.sqlite3``.
2. Query layer: every read/write names ``scope`` explicitly; missing scope fails closed.
3. Assembly gate: project ledger bodies only appear under the explicit recall
   section and only when the caller's effective scopes allow them; companion
   recall only injects capsule *cards*, never project ledger bodies.
4. Write-back gate: a project line writes its own L2 only; writing L3 requires an
   explicit signal plus matching ``source_scope``. Companions never write L2.

Scope values: ``companion`` (L3) and ``project:<line_id>`` (L2).
"""
from __future__ import annotations

import time
from typing import Any

from . import store

COMPANION_LINE_ID = "line_companion"
COMPANION_SCOPE = "companion"

L2_KINDS = ("decision", "constraint", "interface", "output", "state", "note")
COMPANION_KINDS = (
    "preference", "fact", "coordinate", "relation", "emotion", "belief", "experience",
)
# D4: a project line may read only coordinates + preferences/facts from L3.
PROJECT_FROM_COMPANION_KINDS = ("preference", "fact")

SECTION_TYPE_WAKEUP = "line_wakeup"
SECTION_TYPE_RECALL = "recall_result"
SECTION_TYPE_CAPSULE_CARDS = "capsule_cards"
ALLOWED_SECTION_TYPES = (SECTION_TYPE_WAKEUP, SECTION_TYPE_RECALL, SECTION_TYPE_CAPSULE_CARDS)

_MAX_ENTRY_CHARS = 1000
RECALL_BLOCK_MAX_CHARS = 4000
_MAX_RECALL_BLOCK_CHARS = RECALL_BLOCK_MAX_CHARS
_MAX_CARD_SUMMARY_CHARS = 600


def _now(now: float | None = None) -> float:
    return float(now if now is not None else time.time())


def _log_warning(message: str, *args: Any) -> None:
    try:
        from openjiuwen.core.common.logging import logger as common_logger

        common_logger.warning(message, *args)
    except Exception:
        pass


def project_scope(line_id: str) -> str:
    return f"project:{str(line_id or '').strip()}"


def scope_of_line(line: dict[str, Any] | None) -> str:
    if not line:
        return COMPANION_SCOPE
    if str(line.get("line_kind") or "") == "companion":
        return COMPANION_SCOPE
    return project_scope(str(line.get("line_id") or ""))


def _caller_context(session_id: str, line_id: str) -> tuple[dict[str, Any] | None, str]:
    """Resolve the caller's line/scope; missing identity defaults to companion."""
    lid = str(line_id or "").strip()
    if lid:
        line = store.get_line(lid)
        if line is not None:
            return line, scope_of_line(line)
        return None, ""
    sid = str(session_id or "").strip()
    if sid:
        binding = store.get_binding(sid)
        if binding:
            line = store.get_line(binding["line_id"])
            if line is not None:
                return line, scope_of_line(line)
    line = store.get_line(COMPANION_LINE_ID)
    return line, COMPANION_SCOPE


def _resolve_target(scope: str) -> tuple[str, dict[str, Any] | None]:
    value = str(scope or "").strip()
    if value == COMPANION_SCOPE:
        return COMPANION_SCOPE, None
    if value.startswith("project:"):
        lid = value.split(":", 1)[1].strip()
        line = store.get_line(lid) if lid else None
        if line is not None and line.get("line_kind") == "project":
            return value, line
    return "", None


def _matches(query: str, haystack: str) -> bool:
    if not str(query or "").strip():
        return True
    return store._query_score(query, haystack.casefold()) > 0


def _card_from_capsule(capsule: dict[str, Any], line: dict[str, Any] | None) -> dict[str, Any]:
    """Capsule pointer card: title/one_liner/summary + pointers (D5), no L4 body."""
    line_id = str(capsule.get("line_id") or "")
    return {
        "capsule_id": str(capsule.get("capsule_id") or ""),
        "line_id": line_id,
        "project_name": str((line or {}).get("project_name") or (line or {}).get("title") or line_id),
        "rev": int(capsule.get("rev") or 0),
        "title": str(capsule.get("title") or ""),
        "one_liner": str(capsule.get("one_liner") or ""),
        "summary": str(capsule.get("summary") or "")[:_MAX_CARD_SUMMARY_CHARS],
        "entities": list(capsule.get("entities") or [])[:10],
        "open_threads": list(capsule.get("open_threads") or [])[:5],
        "pointers": list(capsule.get("pointers") or [])[:20],
        "resume_hint": str(capsule.get("resume_hint") or "")[:400],
        "decisions_count": int(capsule.get("decisions_count") or 0),
        "pointers_count": int(capsule.get("pointers_count") or 0),
        "created_at": capsule.get("created_at"),
    }


def _search_capsule_cards(query: str, *, limit: int = 5) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    for capsule in store.list_all_active_capsules():
        line = store.get_line(capsule.get("line_id") or "")
        card = _card_from_capsule(capsule, line)
        hay_parts = [
            card["title"], card["one_liner"], card["summary"],
            " ".join(str(x) for x in card["entities"]),
            " ".join(str(x) for x in card["open_threads"]),
            " ".join(
                f"{p.get('kind', '')} {p.get('text', '')}" if isinstance(p, dict) else str(p)
                for p in card["pointers"]
            ),
        ]
        if _matches(query, " ".join(hay_parts)):
            cards.append(card)
            if len(cards) >= max(0, int(limit)):
                break
    return cards


def _finish_recall(
    result: dict[str, Any],
    *,
    session_id: str,
    caller_scope: str,
    requested_scope: str,
    effective_scopes: list[str],
    hits: list[dict[str, Any]],
    cards: list[dict[str, Any]],
    escalated: bool,
    denied_reason: str,
    query: str,
    now: float,
) -> dict[str, Any]:
    result["scope_filter"] = {
        "requested_scope": requested_scope,
        "caller_scope": caller_scope,
        "effective_scopes": list(effective_scopes),
        "kinds": list(result.get("scope_filter", {}).get("kinds") or []),
    }
    result["hits"] = list(hits)
    result["capsule_cards"] = list(cards)
    result["escalated"] = bool(escalated)
    result["error"] = str(denied_reason or result.get("error") or "")
    rid = store.log_recall_event(
        session_id=session_id,
        caller_scope=caller_scope,
        requested_scope=requested_scope,
        effective_scopes=effective_scopes if result.get("ok") else [],
        query=query,
        hits=len(hits),
        capsule_cards=len(cards),
        escalated=escalated,
        denied_reason=denied_reason,
        now=now,
    )
    result["recall_id"] = rid
    return result


def recall(
    query: str = "",
    *,
    scope: str = "",
    session_id: str = "",
    line_id: str = "",
    expand_capsule_id: str = "",
    limit: int = 10,
    now: float | None = None,
) -> dict[str, Any]:
    """Scoped recall with fail-closed scope checks and the read-permission matrix.

    Result always carries ``scope_filter``, ``hits``, ``capsule_cards`` and
    ``escalated``; every call (allowed or denied) is logged to ``recall_events``.
    """
    ts = _now(now)
    requested = str(scope or "").strip()
    query_text = str(query or "").strip()
    result: dict[str, Any] = {
        "ok": False,
        "query": query_text,
        "scope": requested,
        "scope_filter": {
            "requested_scope": requested,
            "caller_scope": "",
            "effective_scopes": [],
            "kinds": [],
        },
        "hits": [],
        "capsule_cards": [],
        "escalated": False,
        "error": "",
        "recall_id": "",
    }
    caller_line, caller_scope = _caller_context(session_id, line_id)
    if str(line_id or "").strip() and caller_line is None:
        result["error"] = "caller_unknown"
        return _finish_recall(
            result, session_id=session_id, caller_scope="", requested_scope=requested,
            effective_scopes=[], hits=[], cards=[], escalated=False,
            denied_reason="caller_unknown", query=query_text, now=ts,
        )
    if not requested:
        # Defense #2: scope is mandatory; an empty scope never falls back to "all".
        result["error"] = "scope_required"
        return _finish_recall(
            result, session_id=session_id, caller_scope=caller_scope, requested_scope="",
            effective_scopes=[], hits=[], cards=[], escalated=False,
            denied_reason="scope_required", query=query_text, now=ts,
        )
    target_scope, target_line = _resolve_target(requested)
    if not target_scope:
        result["error"] = "unknown_scope"
        return _finish_recall(
            result, session_id=session_id, caller_scope=caller_scope, requested_scope=requested,
            effective_scopes=[], hits=[], cards=[], escalated=False,
            denied_reason="unknown_scope", query=query_text, now=ts,
        )

    hits: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    kinds: list[str] = []
    effective_scopes: list[str] = []

    if target_scope == COMPANION_SCOPE:
        if caller_scope == COMPANION_SCOPE:
            kinds = list(COMPANION_KINDS)
            effective_scopes = [COMPANION_SCOPE]
            if str(expand_capsule_id or "").strip():
                # Defense #3: companion may only hold capsule cards; expanding a
                # card into another line's body needs an explicit single-turn borrow.
                result["error"] = "capsule_body_requires_explicit_borrow"
                result["scope_filter"]["kinds"] = kinds
                return _finish_recall(
                    result, session_id=session_id, caller_scope=caller_scope,
                    requested_scope=target_scope, effective_scopes=effective_scopes,
                    hits=[], cards=[], escalated=True,
                    denied_reason="capsule_body_requires_explicit_borrow",
                    query=query_text, now=ts,
                )
            hits = store.list_ledger_entries(
                COMPANION_SCOPE, kinds=kinds, query=query_text, limit=limit,
            )
            cards = _search_capsule_cards(query_text, limit=min(5, max(1, int(limit))))
        else:
            # D4: project line reads only companion preference/fact entries, read-only.
            kinds = list(PROJECT_FROM_COMPANION_KINDS)
            effective_scopes = [COMPANION_SCOPE]
            hits = store.list_ledger_entries(
                COMPANION_SCOPE, kinds=kinds, query=query_text, limit=limit,
            )
            for hit in hits:
                hit["read_only"] = True
    else:
        if caller_scope != target_scope:
            # Cross-line / companion→project body request: deny, never leak content.
            result["error"] = "cross_scope_denied"
            result["scope_filter"]["kinds"] = list(L2_KINDS)
            return _finish_recall(
                result, session_id=session_id, caller_scope=caller_scope,
                requested_scope=target_scope, effective_scopes=[],
                hits=[], cards=[], escalated=True,
                denied_reason="cross_scope_denied", query=query_text, now=ts,
            )
        kinds = list(L2_KINDS)
        effective_scopes = [target_scope, COMPANION_SCOPE]
        hits = store.list_ledger_entries(
            target_scope, kinds=kinds, query=query_text, limit=limit,
        )
        remain = max(0, int(limit) - len(hits))
        if remain:
            companion_hits = store.list_ledger_entries(
                COMPANION_SCOPE, kinds=PROJECT_FROM_COMPANION_KINDS,
                query=query_text, limit=remain,
            )
            for hit in companion_hits:
                hit["read_only"] = True
                hit["read_from"] = COMPANION_SCOPE
            hits.extend(companion_hits)

    result["ok"] = True
    result["scope"] = target_scope
    result["scope_filter"]["kinds"] = kinds
    return _finish_recall(
        result, session_id=session_id, caller_scope=caller_scope,
        requested_scope=target_scope, effective_scopes=effective_scopes,
        hits=hits, cards=cards, escalated=False, denied_reason="",
        query=query_text, now=ts,
    )


def remember(
    scope: str,
    kind: str,
    text: str,
    *,
    session_id: str = "",
    line_id: str = "",
    source: str = "",
    source_scope: str = "",
    explicit_signal: bool = False,
    supersedes: str = "",
    meta: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Write one ledger entry through the write-back gate (defense #4)."""
    result: dict[str, Any] = {"ok": False, "error": "", "entry": None, "deduped": False}
    scope_value = str(scope or "").strip()
    kind_value = str(kind or "").strip().lower()
    text_value = " ".join(str(text or "").split())[:_MAX_ENTRY_CHARS]
    ts = _now(now)
    if not scope_value:
        result["error"] = "scope_required"
        return result
    if not kind_value or not text_value:
        result["error"] = "invalid_entry"
        return result
    target_scope, target_line = _resolve_target(scope_value)
    if not target_scope:
        result["error"] = "unknown_scope"
        return result
    caller_line, caller_scope = _caller_context(session_id, line_id)
    if str(line_id or "").strip() and caller_line is None:
        result["error"] = "caller_unknown"
        return result

    effective_source_scope = str(source_scope or "").strip()
    if caller_scope.startswith("project:"):
        if target_scope == caller_scope:
            if kind_value not in L2_KINDS:
                result["error"] = "invalid_kind_for_scope"
                return result
            if not effective_source_scope:
                effective_source_scope = caller_scope
        elif target_scope == COMPANION_SCOPE:
            if not explicit_signal:
                result["error"] = "l3_write_requires_explicit_signal"
                return result
            if effective_source_scope != caller_scope:
                result["error"] = "source_scope_mismatch"
                return result
            if kind_value not in COMPANION_KINDS:
                result["error"] = "invalid_kind_for_scope"
                return result
        else:
            result["error"] = "cross_scope_denied"
            return result
    else:
        if target_scope != COMPANION_SCOPE:
            result["error"] = "cross_scope_denied"
            return result
        # D3: raw companion utterances stay in L4, never in the L3 ledger index.
        if kind_value not in COMPANION_KINDS:
            result["error"] = "invalid_kind_for_scope"
            return result
        if not effective_source_scope:
            effective_source_scope = COMPANION_SCOPE

    existing = store.find_active_ledger_entry(target_scope, kind_value, text_value)
    if existing is not None and not str(supersedes or "").strip():
        result["ok"] = True
        result["deduped"] = True
        result["entry"] = existing
        return result

    version = 1
    supersedes_id = ""
    if str(supersedes or "").strip():
        old = store.get_ledger_entry(str(supersedes).strip())
        if old is None or old.get("scope") != target_scope or old.get("status") != "active":
            result["error"] = "supersede_target_invalid"
            return result
        version = int(old.get("version") or 1) + 1
        supersedes_id = str(old["entry_id"])
        store.mark_ledger_entry_status(supersedes_id, "superseded", now=ts)

    entry = store.insert_ledger_entry(
        scope=target_scope,
        kind=kind_value,
        text=text_value,
        source=str(source or ""),
        source_scope=effective_source_scope,
        version=version,
        supersedes=supersedes_id,
        meta=meta,
        now=ts,
    )
    result["ok"] = True
    result["entry"] = entry
    return result


def sync_capsule_pointers(line_id: str, capsule: dict[str, Any]) -> int:
    """Materialize capsule pointers into the line's L2 ledger (deduped, versioned)."""
    lid = str(line_id or "").strip()
    if not lid or not isinstance(capsule, dict):
        return 0
    scope = project_scope(lid)
    capsule_id = str(capsule.get("capsule_id") or "")
    version = int(capsule.get("rev") or 1)
    inserted = 0
    for item in list(capsule.get("pointers") or []):
        if isinstance(item, dict):
            raw_kind = str(item.get("kind") or "note").strip().lower()
            raw_text = item.get("text")
        else:
            raw_kind, raw_text = "note", item
        kind = raw_kind if raw_kind in L2_KINDS else "note"
        text = " ".join(str(raw_text or "").split())[:_MAX_ENTRY_CHARS]
        if not text:
            continue
        if store.find_active_ledger_entry(scope, kind, text) is not None:
            continue
        store.insert_ledger_entry(
            scope=scope,
            kind=kind,
            text=text,
            source=f"capsule:{capsule_id}",
            source_scope=scope,
            version=version,
            meta={"capsule_id": capsule_id, "rev": version},
        )
        inserted += 1
    return inserted


def _gate_hits(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Defense #3: drop any entry not covered by the caller's effective scopes."""
    allowed = set(result.get("scope_filter", {}).get("effective_scopes") or [])
    raw_hits = list(result.get("hits") or [])
    gated = [h for h in raw_hits if str(h.get("scope") or "") in allowed]
    if len(gated) != len(raw_hits):
        _log_warning(
            "[MemoryV3] recall exit gate dropped %d unauthorized entr(ies) scope=%s",
            len(raw_hits) - len(gated), result.get("scope"),
        )
    return gated


def build_capsule_cards_block(
    cards: list[dict[str, Any]] | None, *, max_chars: int = 2000,
) -> str:
    """Render capsule cards only (D5: pointers/cards, never expanded project bodies)."""
    items = list(cards or [])
    if not items:
        return ""
    lines = ["## 胶囊卡片（只读指针，正文未展开）"]
    for card in items:
        if not isinstance(card, dict):
            continue
        title = str(card.get("title") or "未命名胶囊")
        project_name = str(card.get("project_name") or card.get("line_id") or "")
        lines.append(
            f"- 《{title}》（{project_name}，rev {int(card.get('rev') or 0)}）："
            f"{str(card.get('one_liner') or '').strip()}"
        )
        for pointer in list(card.get("pointers") or [])[:8]:
            if isinstance(pointer, dict):
                lines.append(
                    f"  - [{str(pointer.get('kind') or 'note')}] "
                    f"{str(pointer.get('text') or '').strip()}"
                )
    text = "\n".join(lines).strip()
    return text[:max_chars] if len(text) > max_chars else text


def build_recall_block(result: dict[str, Any], *, max_chars: int = _MAX_RECALL_BLOCK_CHARS) -> str:
    """Assemble the recall section for prompts; unauthorized entries are dropped."""
    if not isinstance(result, dict):
        return ""
    if not result.get("ok"):
        return ""
    hits = _gate_hits(result)
    cards = list(result.get("capsule_cards") or [])
    if not hits and not cards:
        return ""
    lines = [f"# 记忆召回（scope={result.get('scope') or ''}）"]
    if hits:
        lines.append("## 台账命中")
        for hit in hits:
            source = str(hit.get("source") or "-")
            lines.append(
                f"- [{hit.get('kind')}][v{int(hit.get('version') or 1)}] "
                f"{hit.get('text')}（scope={hit.get('scope')}，来源={source}）"
            )
    card_block = build_capsule_cards_block(cards)
    if card_block:
        lines.append("")
        lines.append(card_block)
    text = "\n".join(lines).strip()
    return text[:max_chars] if len(text) > max_chars else text


__all__ = [
    "COMPANION_SCOPE", "COMPANION_KINDS", "L2_KINDS", "PROJECT_FROM_COMPANION_KINDS",
    "SECTION_TYPE_WAKEUP", "SECTION_TYPE_RECALL", "SECTION_TYPE_CAPSULE_CARDS",
    "ALLOWED_SECTION_TYPES", "RECALL_BLOCK_MAX_CHARS",
    "project_scope", "scope_of_line", "recall", "remember", "sync_capsule_pointers",
    "build_capsule_cards_block", "build_recall_block",
]
