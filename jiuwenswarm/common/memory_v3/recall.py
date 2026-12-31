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


def _resolve_expires_at(kind: str, now: float, explicit: float | None) -> float | None:
    try:
        from . import maintenance
        return maintenance.state_expires_at(kind, now=now, explicit=explicit)
    except Exception:
        return explicit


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
    transcript_hits: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    result["scope_filter"] = {
        "requested_scope": requested_scope,
        "caller_scope": caller_scope,
        "effective_scopes": list(effective_scopes),
        "kinds": list(result.get("scope_filter", {}).get("kinds") or []),
    }
    result["hits"] = list(hits)
    result["transcript_hits"] = list(transcript_hits or [])
    result["capsule_cards"] = list(cards)
    result["escalated"] = bool(escalated)
    result["error"] = str(denied_reason or result.get("error") or "")
    legacy_hits = sum(
        1 for hit in hits if str(hit.get("layer") or "") in {"l3_legacy", "l0"}
    )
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
        l4_hits=len(result["transcript_hits"]),
        legacy_hits=legacy_hits,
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
        "transcript_hits": [],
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
    transcript_hits: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    kinds: list[str] = []
    effective_scopes: list[str] = []
    try:
        from . import legacy as v3_legacy
    except Exception:  # pragma: no cover - legacy bridge is optional
        v3_legacy = None  # type: ignore[assignment]
    try:
        from . import transcript as v3_transcript
    except Exception:  # pragma: no cover - transcript index is optional
        v3_transcript = None  # type: ignore[assignment]

    def _legacy_merge(v3_kinds: tuple[str, ...] | list[str], cap: int) -> list[dict[str, Any]]:
        if v3_legacy is None or cap <= 0:
            return []
        try:
            return v3_legacy.search_legacy_l3(query_text, v3_kinds=v3_kinds, limit=cap)
        except Exception as exc:  # noqa: BLE001 - legacy bridge degrades quietly
            _log_warning("[MemoryV3] legacy L3 search failed: %s", type(exc).__name__)
            return []

    def _l0_merge(cap: int) -> list[dict[str, Any]]:
        if v3_legacy is None or cap <= 0:
            return []
        try:
            return v3_legacy.l0_coordinates(query_text, limit=cap)
        except Exception as exc:  # noqa: BLE001
            _log_warning("[MemoryV3] L0 coordinate read failed: %s", type(exc).__name__)
            return []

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
                COMPANION_SCOPE, kinds=kinds, query=query_text, limit=limit, now=ts,
            )
            # Phase 3: legacy L3 total ledger + L0 coordinate block (read-only).
            hits.extend(_legacy_merge(kinds, min(3, limit)))
            hits.extend(_l0_merge(min(4, limit)))
            cards = _search_capsule_cards(query_text, limit=min(5, max(1, int(limit))))
        else:
            # D4: project line reads only companion preference/fact entries, read-only.
            kinds = list(PROJECT_FROM_COMPANION_KINDS)
            effective_scopes = [COMPANION_SCOPE]
            hits = store.list_ledger_entries(
                COMPANION_SCOPE, kinds=kinds, query=query_text, limit=limit, now=ts,
            )
            hits.extend(_legacy_merge(kinds, min(2, limit)))
            hits.extend(_l0_merge(min(2, limit)))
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
            target_scope, kinds=kinds, query=query_text, limit=limit, now=ts,
        )
        remain = max(0, int(limit) - len(hits))
        if remain:
            companion_hits = store.list_ledger_entries(
                COMPANION_SCOPE, kinds=PROJECT_FROM_COMPANION_KINDS,
                query=query_text, limit=remain, now=ts,
            )
            for hit in companion_hits:
                hit["read_only"] = True
                hit["read_from"] = COMPANION_SCOPE
            hits.extend(companion_hits)
        # D4: companion coordinates + preference/fact from legacy L3 (read-only).
        for hit in _legacy_merge(PROJECT_FROM_COMPANION_KINDS, 2):
            hit["read_from"] = COMPANION_SCOPE
            hits.append(hit)
        if query_text:
            for hit in _l0_merge(2):
                hit["read_from"] = COMPANION_SCOPE
                hits.append(hit)
        # Phase 3: this line's own L4 old rounds (incrementally indexed).
        line_id_value = str((target_line or {}).get("line_id") or "")
        if v3_transcript is not None and query_text and line_id_value:
            try:
                v3_transcript.sync_line_transcripts(line_id_value)
                transcript_hits = v3_transcript.search_line_transcripts(
                    line_id_value, query_text, limit=4,
                )
            except Exception as exc:  # noqa: BLE001 - L4 search must never fail recall
                _log_warning("[MemoryV3] L4 transcript recall failed: %s", type(exc).__name__)

    hits = _maintain_hits(hits, now=ts)
    result["ok"] = True
    result["scope"] = target_scope
    result["scope_filter"]["kinds"] = kinds
    return _finish_recall(
        result, session_id=session_id, caller_scope=caller_scope,
        requested_scope=target_scope, effective_scopes=effective_scopes,
        hits=hits, cards=cards, escalated=False, denied_reason="",
        query=query_text, now=ts, transcript_hits=transcript_hits,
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
    expires_at: float | None = None,
    meta: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Write one ledger entry through the write-back gate (defense #4).

    Phase 5: ``state`` entries get an ``expires_at`` TTL (unless explicit);
    superseding an entry records ``superseded_by`` on the old row.
    """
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

    entry = store.insert_ledger_entry(
        scope=target_scope,
        kind=kind_value,
        text=text_value,
        source=str(source or ""),
        source_scope=effective_source_scope,
        version=version,
        supersedes=supersedes_id,
        expires_at=_resolve_expires_at(kind_value, ts, expires_at),
        meta=meta,
        now=ts,
    )
    if supersedes_id:
        store.update_ledger_entry(supersedes_id, status="superseded",
                                  superseded_by=str(entry["entry_id"]), now=ts)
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
    tombstones: list[dict[str, Any]] = []
    revoked_rows: list[dict[str, Any]] = []
    try:
        from . import maintenance as _maint
        tombstones = store.list_tombstones(scope)
        revoked_rows = store.list_ledger_entries(scope, status="revoked", limit=300)
    except Exception:  # noqa: BLE001 - tombstone filter is best-effort
        _maint = None  # type: ignore[assignment]

    def _forgotten(text: str) -> bool:
        if _maint is None:
            return False
        try:
            if tombstones and _maint.is_forgotten(scope, text, tombstones=tombstones):
                return True
            if revoked_rows and _maint.is_revoked(scope, text, entries=revoked_rows):
                return True
            return False
        except Exception:
            return False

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
        if _forgotten(text):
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
            expires_at=_resolve_expires_at(kind, _now(), None),
            meta={"capsule_id": capsule_id, "rev": version},
        )
        inserted += 1
    return inserted


async def sync_capsule_pointers_merged(
    line_id: str, capsule: dict[str, Any], *, llm: Any = None, now: float | None = None,
) -> dict[str, Any]:
    """Phase 5: replay capsule pointers with LLM-judged semantic merge."""
    lid = str(line_id or "").strip()
    if not lid or not isinstance(capsule, dict):
        return {"scope": "", "written": 0, "deduped": 0, "superseded": 0, "entries": []}
    scope = project_scope(lid)
    capsule_id = str(capsule.get("capsule_id") or "")
    candidates: list[dict[str, str]] = []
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
        candidates.append({"kind": kind, "text": text})
    if not candidates:
        return {"scope": scope, "written": 0, "deduped": 0, "superseded": 0, "entries": []}
    try:
        from . import maintenance
        return await maintenance.apply_candidates(
            scope, candidates, source=f"capsule:{capsule_id}", source_scope=scope,
            line_id=lid, llm=llm, now=now,
        )
    except Exception as exc:  # noqa: BLE001 - ledger replay must never fail capsule generation
        _log_warning("[MemoryV3] capsule pointer merge failed line=%s error=%s", lid, type(exc).__name__)
        inserted = sync_capsule_pointers(lid, capsule)
        return {"scope": scope, "written": inserted, "deduped": 0, "superseded": 0, "entries": []}


def backfill_capsule_pointers(line_id: str) -> dict[str, int]:
    """Phase 4c: replay every stored capsule (oldest rev first) into the L2 ledger.

    Idempotent: ``sync_capsule_pointers`` dedupes by (scope, kind, text), so a
    second run inserts 0.
    """
    lid = str(line_id or "").strip()
    if not lid:
        return {"capsules": 0, "inserted": 0}
    try:
        capsules = sorted(
            store.list_capsules(lid),
            key=lambda c: (int(c.get("rev") or 0), float(c.get("created_at") or 0)),
        )
    except Exception:
        return {"capsules": 0, "inserted": 0}
    inserted = 0
    for capsule in capsules:
        inserted += sync_capsule_pointers(lid, capsule)
    return {"capsules": len(capsules), "inserted": inserted}


def _maintain_hits(hits: list[dict[str, Any]], *, now: float) -> list[dict[str, Any]]:
    """Phase 5: drop forgotten/expired hits and merge synonymous active rows.

    Keeps the highest-version row per (scope, normalized text); legacy/L0 hits
    are read-only views and pass through untouched.
    """
    try:
        from . import maintenance
    except Exception:  # pragma: no cover
        maintenance = None  # type: ignore[assignment]
    tomb_cache: dict[str, list[dict[str, Any]]] = {}
    out: list[dict[str, Any]] = []
    index: dict[tuple[str, str], int] = {}
    for hit in hits:
        if str(hit.get("layer") or "") in {"l3_legacy", "l0"}:
            out.append(hit)
            continue
        scope = str(hit.get("scope") or "")
        if scope and maintenance is not None:
            if scope not in tomb_cache:
                try:
                    tomb_cache[scope] = store.list_tombstones(scope)
                except Exception:
                    tomb_cache[scope] = []
            if tomb_cache[scope] and maintenance.is_forgotten(
                scope, hit.get("text"), tombstones=tomb_cache[scope],
            ):
                continue
        norm = maintenance.norm_text(hit.get("text")) if maintenance is not None else ""
        if not norm:
            out.append(hit)
            continue
        key = (scope, norm)
        if key in index:
            pos = index[key]
            if int(hit.get("version") or 1) > int(out[pos].get("version") or 1):
                out[pos] = hit
            continue
        index[key] = len(out)
        out.append(hit)
    return out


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


def _gate_transcript_hits(result: dict[str, Any]) -> list[dict[str, Any]]:
    """L4 hits are only visible when the caller's effective scopes own that line."""
    allowed = set(result.get("scope_filter", {}).get("effective_scopes") or [])
    raw = list(result.get("transcript_hits") or [])
    gated = [h for h in raw if str(h.get("scope") or "") in allowed]
    if len(gated) != len(raw):
        _log_warning(
            "[MemoryV3] recall exit gate dropped %d unauthorized L4 hit(s) scope=%s",
            len(raw) - len(gated), result.get("scope"),
        )
    return gated


def _short(text: Any, n: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[:n].rstrip() + "…"


def _fmt_ts(ts: Any) -> str:
    try:
        if ts and float(ts) > 0:
            return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
    except Exception:
        pass
    return ""


def build_recall_block(result: dict[str, Any], *, max_chars: int = _MAX_RECALL_BLOCK_CHARS) -> str:
    """Assemble the recall section for prompts; unauthorized entries are dropped."""
    if not isinstance(result, dict):
        return ""
    if not result.get("ok"):
        return ""
    hits = _gate_hits(result)
    transcript_hits = _gate_transcript_hits(result)
    cards = list(result.get("capsule_cards") or [])
    if not hits and not cards and not transcript_hits:
        return ""
    ledger_hits = [h for h in hits if str(h.get("layer") or "") not in {"l3_legacy", "l0"}]
    legacy_hits = [h for h in hits if str(h.get("layer") or "") in {"l3_legacy", "l0"}]

    lines: list[str] = [f"# 记忆召回（scope={result.get('scope') or ''}）"]
    if ledger_hits:
        lines.append("## 台账命中")
        for hit in ledger_hits:
            source = str(hit.get("source") or "-")
            layer = str(hit.get("layer") or "")
            tag = f"[{layer}]" if layer else ""
            version = int(hit.get("version") or 1)
            # Phase 5: keep the supersede chain evidence (v2←v1) in the block.
            if str(hit.get("supersedes") or "").strip() and version > 1:
                ver_label = f"v{version}←v{version - 1}"
            else:
                ver_label = f"v{version}"
            lines.append(
                f"- {tag}[{hit.get('kind')}][{ver_label}] "
                f"{hit.get('text')}（scope={hit.get('scope')}，来源={source}）"
            )
    if transcript_hits:
        lines.append("## L4 旧轮次命中（本线旧对话，只读）")
        for hit in transcript_hits:
            who = "他" if hit.get("role") == "user" else "我"
            when = _fmt_ts(hit.get("ts"))
            lines.append(f"- [{when} · {who}] {_short(hit.get('text'), 260)}")
    if legacy_hits:
        lines.append("## 旧记忆 L3 / 坐标（只读）")
        for hit in legacy_hits:
            source = str(hit.get("source") or "-")
            lines.append(
                f"- [{hit.get('kind')}] {_short(hit.get('text'), 240)}（来源={source}）"
            )
    card_block = build_capsule_cards_block(cards)
    if card_block:
        lines.extend(["", *card_block.splitlines()])

    out: list[str] = []
    used = 0
    for line in lines:
        add = len(line) + (1 if out else 0)
        if used + add <= max_chars:
            out.append(line)
            used += add
            continue
        remain = max_chars - used - (1 if out else 0)
        if remain >= 24:
            piece = line if len(line) <= remain else line[: remain - 1] + "…"
            out.append(piece)
        break
    return "\n".join(out).strip()[:max_chars]


__all__ = [
    "COMPANION_SCOPE", "COMPANION_KINDS", "L2_KINDS", "PROJECT_FROM_COMPANION_KINDS",
    "SECTION_TYPE_WAKEUP", "SECTION_TYPE_RECALL", "SECTION_TYPE_CAPSULE_CARDS",
    "ALLOWED_SECTION_TYPES", "RECALL_BLOCK_MAX_CHARS",
    "project_scope", "scope_of_line", "recall", "remember", "sync_capsule_pointers",
    "sync_capsule_pointers_merged", "backfill_capsule_pointers",
    "build_capsule_cards_block", "build_recall_block",
]
