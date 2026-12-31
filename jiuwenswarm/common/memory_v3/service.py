# coding: utf-8
"""Memory V3 Phase 1: line management, sleep capsules and wake-up loading.

Scope locked by the design baseline ``docs/designs/记忆架构建模基线-定稿设计.md``:

* D1  line ↔ project is 1:1 (``line_<project_id>``); companion line is eternal.
* D2  capsules are generated asynchronously when a line falls asleep; this
      module does it itself (never reuses the reflection thread).
* D5  capsule is a pointer record: numbers/paths may appear but are treated
      as pointer content and only injected with the capsule card.
* D6/D7/D9 wake-up loads ONLY: line summary, last N rounds (N=12),
      open_threads, resume_hint, one ledger-meta line and the ledger pointer
      hint. Decision/output bodies are NOT loaded.
* D8  sleep is triggered by the entry meta-LLM's explicit ``line_action=sleep``
      decision, or by 72h idle timeout (sweep).
* Scope-filtered recall is Phase 2 and intentionally absent here: the wake
  block only points at the ledger, it does not read decisions/outputs bodies.

Storage lives in ``<profile>/memory_v3/`` (separate SQLite DBs, see paths.py).
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from . import store
from .paths import capsules_db_path, lines_db_path, memory_v3_dir

COMPANION_LINE_ID = "line_companion"
RECENT_ROUNDS_N = 12
IDLE_TIMEOUT_SECONDS = 72 * 3600
_SWEEP_INTERVAL_SECONDS = 300.0
_LAST_SWEEP_AT = 0.0
_BACKGROUND_TASKS: set[asyncio.Task] = set()

_MAX_MESSAGE_CHARS = 600
_MAX_ROUND_READ_BYTES = 2 * 1024 * 1024
# Wake loading reads the canonical history backwards in bounded chunks instead of
# relying on a fixed 512KB tail window: heavy tool-call sessions fill that window
# with tool records and expose only a couple of semantic messages.
_WAKE_RECENT_MAX_TAIL_BYTES = 16 * 1024 * 1024
_WAKE_RECENT_CHUNK_BYTES = 256 * 1024
_CAPSULE_LLM_TOKEN_BUDGETS = (2000, 3000)
# The wake-up block is injected as ONE prompt attachment. It must fit this
# budget on its own: relying on the rail cap to slice it used to chop off
# open_threads / resume_hint / ledger meta mid-block on real sessions.
WAKEUP_BLOCK_MAX_CHARS = 8000
_WAKE_MESSAGE_MAX_CHARS = 300
_WAKE_MAX_SUMMARY_CHARS = 1200
_WAKE_MAX_THREADS = 5
_WAKE_MAX_THREAD_CHARS = 200
_WAKE_MAX_RESUME_HINT_CHARS = 400


def _now(now: float | None = None) -> float:
    return float(now if now is not None else time.time())


def _log_info(message: str, *args: Any) -> None:
    try:
        from openjiuwen.core.common.logging import logger as common_logger

        common_logger.info(message, *args)
    except Exception:
        try:
            from jiuwenswarm.common.paths import logger

            logger.info(message, *args)
        except Exception:
            pass


def _log_warning(message: str, *args: Any) -> None:
    try:
        from openjiuwen.core.common.logging import logger as common_logger

        common_logger.warning(message, *args)
    except Exception:
        try:
            from jiuwenswarm.common.paths import logger

            logger.warning(message, *args)
        except Exception:
            pass


# ── line management ──────────────────────────────────────────────────────────

def project_line_id(project_id: str) -> str:
    return f"line_{str(project_id or '').strip()}"


def ensure_companion_line(*, now: float | None = None) -> dict[str, Any]:
    """Return the eternal companion line, creating it on first use."""
    row = store.get_line(COMPANION_LINE_ID)
    if row is None:
        row = store.insert_line(
            line_id=COMPANION_LINE_ID,
            line_kind="companion",
            title="陪伴线",
            now=now,
        )
    return row


def ensure_project_line(
    project_id: str,
    project_dir: str = "",
    project_name: str = "",
    *,
    title: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Return the 1:1 project line, creating it or refreshing its labels."""
    pid = str(project_id or "").strip()
    if not pid:
        raise ValueError("project_id is required")
    line_id = project_line_id(pid)
    row = store.get_line(line_id)
    if row is None:
        row = store.insert_line(
            line_id=line_id,
            line_kind="project",
            project_id=pid,
            project_dir=str(project_dir or "").strip(),
            project_name=str(project_name or "").strip(),
            title=(title or project_name or pid),
            now=now,
        )
        _log_info("[MemoryV3] line created line=%s project=%s", line_id, pid)
        return row
    updates: dict[str, Any] = {}
    if project_dir and str(project_dir).strip() != row.get("project_dir"):
        updates["project_dir"] = str(project_dir).strip()
    if project_name and str(project_name).strip() != row.get("project_name"):
        updates["project_name"] = str(project_name).strip()
    if title and title != row.get("title"):
        updates["title"] = title
    if updates:
        row = store.update_line(line_id, now=now, **updates) or row
    return row


def get_line(line_id: str) -> dict[str, Any] | None:
    return store.get_line(line_id)


def list_lines() -> list[dict[str, Any]]:
    return store.list_lines()


def line_for_session(session_id: str) -> dict[str, Any] | None:
    binding = store.get_binding(session_id)
    if binding:
        row = store.get_line(binding["line_id"])
        if row is not None:
            return row
    return None


def bind_session_to_line(session_id: str, line_id: str, *, now: float | None = None) -> dict[str, Any]:
    return store.bind_session(session_id, line_id, now=now)


def _active_project_from_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    try:
        from jiuwenswarm.common.active_project import active_project_context

        return active_project_context(metadata)
    except Exception:
        return {}


def _is_real_project_id(project_id: str) -> bool:
    pid = str(project_id or "").strip()
    if not pid:
        return False
    try:
        from agent_gateway.common.work_mode import is_default_project_id

        if is_default_project_id(pid):
            return False
    except Exception:
        pass
    return pid not in {"default", "default_code"}


def resolve_line_for_session(session_id: str) -> dict[str, Any] | None:
    """Binding first, then the session's active real project."""
    row = line_for_session(session_id)
    if row is not None and row.get("line_kind") == "project":
        return row
    try:
        from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata

        meta = get_session_metadata(session_id, cache_bust=True, enable_writeback=False)
    except Exception:
        meta = {}
    ctx = _active_project_from_metadata(meta)
    pid = str(ctx.get("project_id") or "").strip()
    if _is_real_project_id(pid):
        return ensure_project_line(pid, str(ctx.get("project_dir") or ""), str(ctx.get("project_name") or ""))
    return None


# ── recent rounds / compact summary readers ─────────────────────────────────

def _recent_message_from_record(record: Any, max_chars: int = _MAX_MESSAGE_CHARS) -> dict[str, str] | None:
    """Same semantic filter as session_history._recent_dialogue_message."""
    if not isinstance(record, dict):
        return None
    role = str(record.get("role") or "").strip().lower()
    if role in {"user", "human"}:
        out_role = "user"
    elif role == "assistant":
        if record.get("event_type") != "chat.final" or record.get("presentation") == "tool_result":
            return None
        out_role = "assistant"
    else:
        return None
    content = record.get("content")
    if not isinstance(content, str):
        return None
    text = content.strip()
    if not text:
        return None
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "…"
    return {"role": out_role, "content": text}


def _read_jsonl_recent_backwards(path: Any, limit: int) -> list[dict[str, str]]:
    newest_first: list[dict[str, str]] = []
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        pos = fh.tell()
        leftover = b""
        scanned = 0
        while pos > 0 and len(newest_first) < limit and scanned < _WAKE_RECENT_MAX_TAIL_BYTES:
            step = min(_WAKE_RECENT_CHUNK_BYTES, pos)
            pos -= step
            fh.seek(pos)
            chunk = fh.read(step) + leftover
            scanned += step
            parts = chunk.split(b"\n")
            leftover = parts[0]
            for raw_line in reversed(parts[1:]):
                if not raw_line.strip():
                    continue
                try:
                    record = json.loads(raw_line)
                except Exception:
                    continue
                msg = _recent_message_from_record(record)
                if msg is not None:
                    newest_first.append(msg)
                    if len(newest_first) >= limit:
                        break
        if len(newest_first) < limit and pos == 0 and leftover.strip():
            try:
                record = json.loads(leftover)
            except Exception:
                record = None
            if record is not None:
                msg = _recent_message_from_record(record)
                if msg is not None:
                    newest_first.append(msg)
    newest_first.reverse()
    return newest_first


def _read_session_recent_messages(session_id: str, limit: int) -> list[dict[str, str]]:
    try:
        from jiuwenswarm.server.runtime.session.session_history import get_read_history_path

        path = Path(get_read_history_path(session_id))
        if path.exists() and path.suffix.lower() == ".jsonl":
            messages = _read_jsonl_recent_backwards(path, limit)
            if messages:
                return messages
    except Exception:
        pass
    try:
        from jiuwenswarm.server.runtime.session.session_history import read_recent_conversation

        return list(read_recent_conversation(session_id, limit=limit, max_chars=_MAX_MESSAGE_CHARS))
    except Exception:
        return []


def recent_messages_for_line(line_id: str, *, n_rounds: int = RECENT_ROUNDS_N) -> list[dict[str, str]]:
    """Return up to ``n_rounds`` recent user/assistant rounds (oldest first)."""
    max_messages = max(1, int(n_rounds)) * 2
    bindings = store.list_line_sessions(line_id)[:3]  # newest first, bounded
    collected: list[dict[str, str]] = []
    for binding in reversed(bindings):  # oldest session first
        msgs = _read_session_recent_messages(binding["session_id"], max_messages)
        if msgs:
            collected.extend(msgs)
    return collected[-max_messages:]


def _latest_compact_summary(session_ids: list[str], *, max_chars: int = 1500) -> str:
    """Latest persisted ``context.compact_summary`` across the line's sessions."""
    try:
        from jiuwenswarm.server.runtime.session.session_history import get_read_history_path
    except Exception:
        return ""
    for sid in session_ids:
        try:
            path = get_read_history_path(sid)
            if not Path(path).exists():
                continue
            with open(path, "rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - _MAX_ROUND_READ_BYTES))
                raw = fh.read(_MAX_ROUND_READ_BYTES).decode("utf-8", errors="replace")
        except Exception:
            continue
        latest = ""
        for chunk in raw.splitlines():
            if "context.compact_summary" not in chunk:
                continue
            try:
                rec = json.loads(chunk)
            except Exception:
                continue
            if rec.get("event_type") == "context.compact_summary" and isinstance(rec.get("content"), str):
                content = rec["content"].strip()
                # The DialogueCompressor's handoff block is wrapped in
                # <memory_block_dialogue>…</memory_block_dialogue> and is a raw
                # transcript dump, not a usable summary — never feed it to the
                # capsule prompt or the fallback summary (it poisoned both).
                if content and "<memory_block_dialogue>" not in content and "</memory_block_dialogue>" not in content:
                    latest = content
        if latest:
            return latest[:max_chars]
    return ""


# ── capsule generation ───────────────────────────────────────────────────────

_CAPSULE_SYSTEM = """你是墨小鱼的记忆管理员。现在为一条项目线生成「休眠胶囊」——它是指针型记录，不是正文。
只输出一行 JSON，不要解释、不要代码围栏。字段：
{"title":"不超过20字的标题","one_liner":"一句话概括本线进展","summary":"本线当前进展摘要（300字内）","entities":["关键实体/文件/人名，最多10个"],"open_threads":["未结线索或待续事项，最多5条"],"pointers":[{"kind":"decision|constraint|interface|output|state","text":"一条指针，一句话"}],"resume_hint":"一句话：醒来后先读哪、先做什么（写清文件或命令）"}
要求：
- 只做指针和线索，不要贴大段原文；没提到的不要编造，不确定就少写。
- pointers 里可以出现数字、路径，但它们只是指针内容，不会进任何检索索引。
- open_threads 最多 5 条，没有就 []。"""


def _format_rounds_for_prompt(rounds: list[dict[str, str]], n_rounds: int = RECENT_ROUNDS_N) -> str:
    lines: list[str] = []
    for item in rounds[-(n_rounds * 2):]:
        who = "他" if item.get("role") == "user" else "我"
        content = " ".join(str(item.get("content") or "").split())[:400]
        if content:
            lines.append(f"- {who}：{content}")
    return "\n".join(lines) or "（暂无）"


def _extract_json(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    hit = re.search(r"\{[\s\S]*\}", text)
    if hit is not None:
        try:
            obj = json.loads(hit.group(0))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    # Tolerant fallback: prose/trailing text around the JSON (or a stray brace
    # before it) breaks the greedy slice above; scan from each '{' for the
    # first decodable object instead.
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx >= 0:
        try:
            obj, _end = decoder.raw_decode(text[idx:])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        idx = text.find("{", idx + 1)
    return None


def _clean_list(value: Any, *, limit: int, max_chars: int = 240) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = " ".join(str(item or "").split())[:max_chars]
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _clean_pointers(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    out: list[dict[str, str]] = []
    for item in value[:20]:
        if isinstance(item, dict):
            kind = str(item.get("kind") or "note").strip().lower()[:20] or "note"
            text = " ".join(str(item.get("text") or "").split())[:240]
        else:
            kind, text = "note", " ".join(str(item or "").split())[:240]
        if text:
            out.append({"kind": kind, "text": text})
    return out


def _normalize_capsule_draft(obj: dict[str, Any], *, fallback: dict[str, Any]) -> dict[str, Any]:
    pointers = _clean_pointers(obj.get("pointers"))
    decision_kinds = {"decision", "constraint", "interface"}
    decisions_count = sum(1 for p in pointers if p.get("kind") in decision_kinds)
    try:
        explicit = int(obj.get("decisions_count"))
        if explicit > 0 and decisions_count == 0:
            decisions_count = explicit
    except Exception:
        pass
    title = " ".join(str(obj.get("title") or "").split())[:40] or fallback["title"]
    one_liner = " ".join(str(obj.get("one_liner") or "").split())[:180] or fallback["one_liner"]
    summary = str(obj.get("summary") or "").strip()[:1500] or fallback["summary"]
    resume_hint = str(obj.get("resume_hint") or "").strip()[:400] or fallback["resume_hint"]
    return {
        "title": title,
        "one_liner": one_liner,
        "summary": summary,
        "entities": _clean_list(obj.get("entities"), limit=10, max_chars=60),
        "open_threads": _clean_list(obj.get("open_threads"), limit=5, max_chars=200),
        "pointers": pointers,
        "resume_hint": resume_hint,
        "decisions_count": decisions_count,
        "pointers_count": len(pointers),
    }


def _fallback_draft(line: dict[str, Any], rounds: list[dict[str, str]], text: str) -> dict[str, Any]:
    name = str(line.get("project_name") or line.get("project_id") or line.get("line_id"))
    last_user = ""
    for item in reversed(rounds):
        if item.get("role") == "user":
            last_user = " ".join(str(item.get("content") or "").split())[:120]
            break
    if not last_user:
        last_user = " ".join(str(text or "").split())[:120] or "暂无近期对话"
    digest_lines = []
    for item in rounds[-6:]:
        who = "他" if item.get("role") == "user" else "我"
        digest_lines.append(f"- {who}：{' '.join(str(item.get('content') or '').split())[:120]}")
    summary = "最近对话摘录：\n" + "\n".join(digest_lines) if digest_lines else "暂无近期对话。"
    return {
        "title": f"{name} · 休眠胶囊",
        "one_liner": last_user or f"{name} 项目线休眠",
        "summary": summary[:1500],
        "entities": [],
        "open_threads": [],
        "pointers": [],
        "resume_hint": "先读本线压缩摘要与最近对话；涉及已定决定、接口或数字前请先 recall。",
        "decisions_count": 0,
        "pointers_count": 0,
    }


async def _call_default_llm(
    messages: list[dict[str, str]],
    *,
    max_tokens: int = 2000,
    temperature: float = 0.2,
    timeout: float = 60.0,
) -> str:
    """Capsule JSON call: thinking is disabled on purpose.

    deepseek-flash emits ``reasoning_content`` that draws from the same
    ``max_tokens`` budget; a long think left the JSON content empty or cut in
    half (observed: raw_len=0..768 → unparsable → fallback). Disabling thinking
    gives the whole budget to the JSON (verified: reasoning_len=0, full JSON).
    """
    from jiuwenswarm.server.runtime.chat_router import call_chat_model

    try:
        return await call_chat_model(
            messages, max_tokens=max_tokens, temperature=temperature, timeout=timeout,
            thinking="disabled",
        )
    except TypeError:
        # Backwards-compatible with older/monkeypatched call_chat_model signatures.
        return await call_chat_model(
            messages, max_tokens=max_tokens, temperature=temperature, timeout=timeout,
        )


async def _generate_capsule_draft(
    line: dict[str, Any],
    rounds: list[dict[str, str]],
    compact_summary: str,
    *,
    reason: str,
    text: str,
    llm: Callable[..., Any] | None,
) -> dict[str, Any]:
    fallback = _fallback_draft(line, rounds, text)
    if compact_summary:
        # "本线最近一次压缩摘要" is preferred when the line already had one.
        fallback["summary"] = compact_summary[:1500]
    name = str(line.get("project_name") or line.get("project_id") or line.get("line_id"))
    reason_label = "老姚明确说这一段告一段落（显式结束）" if reason == "explicit" else (
        "闲置超过 72 小时自动休眠" if reason == "idle_72h" else str(reason or "休眠"))
    user = (
        f"【项目线】{name}（project_id={line.get('project_id') or ''}，dir={line.get('project_dir') or ''}）\n"
        f"【休眠原因】{reason_label}\n"
        + (f"【休眠时用户这句话】\n{str(text or '')[:600]}\n" if text else "")
        + (f"【本线已有压缩摘要（供参考）】\n{compact_summary[:1200]}\n" if compact_summary else "")
        + f"【最近 {RECENT_ROUNDS_N} 轮对话（原样节选）】\n{_format_rounds_for_prompt(rounds)}\n"
        "请生成休眠胶囊 JSON。"
    )
    messages = [
        {"role": "system", "content": _CAPSULE_SYSTEM},
        {"role": "user", "content": user},
    ]
    caller = llm or _call_default_llm
    last_reason = "empty"
    last_len = 0
    last_head = ""
    for budget in _CAPSULE_LLM_TOKEN_BUDGETS:
        raw = ""
        try:
            try:
                raw = await caller(messages, max_tokens=budget, temperature=0.2, timeout=60.0)
            except TypeError:
                raw = await caller(messages)
        except Exception as exc:  # noqa: BLE001 - capsule generation must never fail sleep
            last_reason = f"error:{type(exc).__name__}"
            last_len = 0
            continue
        raw = str(raw or "")
        last_len = len(raw)
        last_head = raw[:120].replace("\n", "\\n")
        if not raw.strip():
            last_reason = "empty"
            continue
        obj = _extract_json(raw)
        if obj is None:
            # A truncated JSON (max_tokens too small or thinking ate the budget)
            # fails to parse; retry with a larger budget.
            last_reason = "unparsable_or_truncated"
            continue
        return _normalize_capsule_draft(obj, fallback=fallback)
    _log_warning(
        "[MemoryV3] capsule llm fallback line=%s reason=%s raw_len=%d raw_head=%r budgets=%s",
        line.get("line_id"), last_reason, last_len, last_head, list(_CAPSULE_LLM_TOKEN_BUDGETS),
    )
    return fallback


async def generate_capsule(
    line_id: str,
    *,
    reason: str = "",
    text: str = "",
    llm: Callable[..., Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Generate + persist the next capsule revision for a line (sleep-time)."""
    line = store.get_line(line_id)
    if line is None:
        raise ValueError(f"line not found: {line_id}")
    ts = _now(now)
    bindings = store.list_line_sessions(line_id)
    session_ids = [b["session_id"] for b in bindings]
    rounds = recent_messages_for_line(line_id, n_rounds=RECENT_ROUNDS_N)
    compact_summary = _latest_compact_summary(session_ids[:2])
    draft = await _generate_capsule_draft(
        line, rounds, compact_summary, reason=reason, text=text, llm=llm,
    )
    draft = _apply_forget_filter_to_draft(line_id, draft)
    capsule = _persist_capsule_draft(line, draft, session_ids, now=ts, sync_ledger=False)
    try:
        # Phase 5: capsule pointers replay through the LLM merge judge so a
        # repeated fact supersedes instead of piling up, and forgotten facts stay out.
        from .recall import sync_capsule_pointers_merged

        sync_result = await sync_capsule_pointers_merged(line_id, capsule, llm=llm, now=ts)
        _log_info(
            "[MemoryV3] capsule pointers synced line=%s rev=%s written=%s deduped=%s superseded=%s",
            line_id, capsule.get("rev"), sync_result.get("written"),
            sync_result.get("deduped"), sync_result.get("superseded"),
        )
    except Exception as exc:  # noqa: BLE001 - ledger sync must never fail capsule generation
        _log_warning("[MemoryV3] capsule ledger merge failed line=%s error=%s", line_id, type(exc).__name__)
    _log_info(
        "[MemoryV3] capsule generated line=%s capsule=%s rev=%s pointers=%s open_threads=%s",
        line_id, capsule["capsule_id"], capsule["rev"], draft["pointers_count"], len(draft["open_threads"]),
    )
    return capsule


def _apply_forget_filter_to_draft(line_id: str, draft: dict[str, Any]) -> dict[str, Any]:
    """Phase 5: drop pointers matching forgotten entries and refresh counts."""
    try:
        from .maintenance import drop_forgotten_pointers

        kept, dropped = drop_forgotten_pointers(line_id, list(draft.get("pointers") or []))
        if not dropped:
            return draft
        out = dict(draft)
        out["pointers"] = kept
        out["pointers_count"] = len(kept)
        out["decisions_count"] = sum(
            1 for p in kept
            if isinstance(p, dict) and str(p.get("kind") or "").strip().lower() == "decision"
        )
        _log_info("[MemoryV3] capsule draft dropped %d forgotten pointer(s) line=%s", dropped, line_id)
        return out
    except Exception:  # noqa: BLE001 - filter is best-effort
        return draft


def _persist_capsule_draft(
    line: dict[str, Any], draft: dict[str, Any], session_ids: list[str], *, now: float,
    sync_ledger: bool = True,
) -> dict[str, Any]:
    line_id = str(line["line_id"])
    rev = int(line.get("capsule_rev") or 0) + 1
    capsule = store.insert_capsule(
        capsule_id=f"cap_{uuid.uuid4().hex[:12]}",
        line_id=line_id,
        rev=rev,
        title=draft["title"],
        one_liner=draft["one_liner"],
        summary=draft["summary"],
        entities=draft["entities"],
        open_threads=draft["open_threads"],
        pointers=draft["pointers"],
        resume_hint=draft["resume_hint"],
        decisions_count=draft["decisions_count"],
        pointers_count=draft["pointers_count"],
        source_session_ids=session_ids[:5],
        agent_version="",
        loop_version="memory_v3.phase1",
        now=now,
    )
    store.update_line(line_id, now=now, capsule_rev=rev)
    if not sync_ledger:
        return capsule
    try:
        # Phase 2: capsule pointers become the line's L2 ledger entries. The
        # capsule itself remains a pointer record; bodies stay out of L3.
        from .recall import sync_capsule_pointers

        sync_capsule_pointers(line_id, capsule)
    except Exception as exc:  # noqa: BLE001 - ledger sync must never fail capsule generation
        _log_warning("[MemoryV3] capsule ledger sync failed line=%s error=%s", line_id, type(exc).__name__)
    return capsule


# ── sleep ────────────────────────────────────────────────────────────────────

async def sleep_line(
    line_id: str,
    *,
    reason: str = "explicit",
    text: str = "",
    llm: Callable[..., Any] | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Put a project line to sleep and generate its capsule (D2/D8).

    The companion line is eternal (never sleeps) and returns None.
    """
    line = store.get_line(line_id)
    if line is None:
        return None
    if line.get("line_kind") == "companion":
        return None
    ts = _now(now)
    # Generate the capsule BEFORE flipping the line to sleeping: capsule LLM
    # generation can take ~20s, and flipping status first let a concurrent turn
    # wake the line mid-generation (the wake then saw the old capsule and the
    # final update left the line active with a new capsule).
    capsule = await generate_capsule(line_id, reason=reason, text=text, llm=llm, now=ts)
    store.update_line(
        line_id, now=ts, status="sleeping", sleep_at=ts,
        sleep_reason=str(reason or "explicit"), capsule_rev=capsule["rev"],
    )
    _log_info(
        "[MemoryV3] line sleeping line=%s project=%s reason=%s capsule=%s rev=%s",
        line_id, line.get("project_id"), reason, capsule["capsule_id"], capsule["rev"],
    )
    return {"line": store.get_line(line_id), "capsule": capsule}


async def sleep_current_line(
    session_id: str,
    *,
    reason: str = "explicit",
    text: str = "",
    llm: Callable[..., Any] | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    line = resolve_line_for_session(session_id)
    if line is None:
        return None
    return await sleep_line(line["line_id"], reason=reason, text=text, llm=llm, now=now)


def schedule_sleep_current_line(
    session_id: str,
    *,
    reason: str = "explicit",
    text: str = "",
) -> asyncio.Task | None:
    """Fire-and-forget sleep for the current project line (entry handler path)."""
    line = resolve_line_for_session(session_id)
    if line is None:
        return None
    task = asyncio.create_task(
        sleep_line(line["line_id"], reason=reason, text=text),
        name=f"memory-v3-sleep-{line['line_id']}",
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


async def sweep_idle_lines(
    *,
    now: float | None = None,
    idle_seconds: float = IDLE_TIMEOUT_SECONDS,
    llm: Callable[..., Any] | None = None,
) -> list[str]:
    """Sleep every active project line idle for longer than ``idle_seconds`` (D8)."""
    ts = _now(now)
    cutoff = ts - float(idle_seconds)
    slept: list[str] = []
    for line in store.list_lines():
        if line.get("line_kind") != "project" or line.get("status") != "active":
            continue
        try:
            last_active = float(line.get("last_active_at") or 0.0)
        except Exception:
            continue
        if last_active and last_active <= cutoff:
            result = await sleep_line(
                line["line_id"], reason="idle_72h", llm=llm, now=ts,
            )
            if result is not None:
                slept.append(line["line_id"])
    if slept:
        _log_info("[MemoryV3] idle sweep slept %d line(s): %s", len(slept), slept)
    return slept


async def _maybe_sweep(now: float | None, llm: Callable[..., Any] | None = None) -> None:
    global _LAST_SWEEP_AT
    ts = _now(now)
    if _LAST_SWEEP_AT and ts - _LAST_SWEEP_AT < _SWEEP_INTERVAL_SECONDS and ts >= _LAST_SWEEP_AT:
        return
    _LAST_SWEEP_AT = ts
    try:
        await sweep_idle_lines(now=ts, llm=llm)
    except Exception as exc:  # noqa: BLE001
        _log_warning("[MemoryV3] idle sweep failed: %s", type(exc).__name__)


# ── wake-up loading (D6 / D7 / D9) ──────────────────────────────────────────

def build_wakeup_block(
    line: dict[str, Any],
    capsule: dict[str, Any],
    rounds: list[dict[str, str]],
    *,
    recent_n: int = RECENT_ROUNDS_N,
    max_chars: int = WAKEUP_BLOCK_MAX_CHARS,
) -> str:
    """Assemble the bounded wake-up block; never includes decision/output bodies.

    The whole block fits ``max_chars``: the header, summary, open_threads,
    resume_hint and ledger meta always survive, and only the recent-rounds
    excerpt yields to the budget — its oldest lines are dropped first so the
    tail pointers are never cut off mid-block.
    """
    name = str(line.get("project_name") or project_name_fallback(line))
    summary = str(capsule.get("summary") or "（暂无）").strip()[:_WAKE_MAX_SUMMARY_CHARS]
    raw_threads = list(capsule.get("open_threads") or [])
    open_threads = [str(item)[:_WAKE_MAX_THREAD_CHARS] for item in raw_threads[:_WAKE_MAX_THREADS]]
    resume_hint = str(capsule.get("resume_hint") or "").strip()[:_WAKE_MAX_RESUME_HINT_CHARS]
    if not resume_hint:
        resume_hint = "先读本线压缩摘要与最近对话，再继续。"
    decisions_count = int(capsule.get("decisions_count") or 0)
    pointers_count = int(capsule.get("pointers_count") or 0)
    head: list[str] = [
        f"# 本线唤醒装载（项目线：{name}）",
        "> 本线刚从休眠醒来：以下只装载本线压缩摘要、最近 "
        f"{recent_n} 轮对话与线索；台账正文（decisions / outputs）未随唤醒装载，需要时请显式 recall。",
        "",
        "## 本线压缩摘要",
        summary,
        "",
    ]
    rounds_header = [f"## 最近 {recent_n} 轮对话"]
    tail: list[str] = ["", "## 未结线索（open_threads）"]
    tail.extend(f"- {item}" for item in open_threads)
    if not open_threads:
        tail.append("（暂无）")
    tail.extend([
        "",
        "## 接手指引（resume_hint）",
        resume_hint,
        "",
        "## 台账元信息",
        f"本项目线台账已存 {pointers_count} 条指针（其中决定/约束/接口 {decisions_count} 条）、"
        f"{len(raw_threads)} 条未结线索；正文未装载，需要请 recall。",
        f"本项目已定 {decisions_count} 条决定，涉及数字/接口前请先 recall。",
    ])
    fixed_len = len("\n".join(head + rounds_header + tail))
    budget = max_chars - fixed_len
    round_lines: list[str] = []
    if rounds and budget > 0:
        for item in reversed(rounds[-(recent_n * 2):]):
            who = "他" if item.get("role") == "user" else "我"
            content = " ".join(str(item.get("content") or "").split())
            if not content:
                continue
            prefix = f"- {who}："
            # 1 char for the newline joining this line to the previous one.
            room = budget - len(prefix) - 1
            if room < 24:
                break
            text = content[:_WAKE_MESSAGE_MAX_CHARS][:room]
            round_lines.append(f"{prefix}{text}")
            budget -= len(prefix) + len(text) + 1
        round_lines.reverse()
    if not round_lines:
        round_lines = ["（暂无）"]
    block = "\n".join(head + rounds_header + round_lines + tail).strip() + "\n"
    return block[:max_chars] if len(block) > max_chars else block


def project_name_fallback(line: dict[str, Any]) -> str:
    name = str(line.get("project_name") or "").strip()
    if name:
        return name
    pdir = str(line.get("project_dir") or "").strip()
    if pdir:
        return Path(pdir).name or pdir
    return str(line.get("project_id") or line.get("line_id") or "项目线")


async def wake_line(
    line_id: str,
    session_id: str,
    *,
    llm: Callable[..., Any] | None = None,
    now: float | None = None,
) -> str:
    """Consume a sleeping line's pending wake: build block and return to active."""
    line = store.get_line(line_id)
    if line is None or line.get("status") != "sleeping":
        return ""
    ts = _now(now)
    capsule = store.get_active_capsule(line_id)
    if capsule is None:
        # Crash recovery: sleeping line without a capsule yet -> generate now.
        capsule = await generate_capsule(
            line_id, reason=str(line.get("sleep_reason") or "wake"), llm=llm, now=ts,
        )
        store.update_line(line_id, now=ts, capsule_rev=capsule["rev"])
    rounds = recent_messages_for_line(line_id, n_rounds=RECENT_ROUNDS_N)
    block = build_wakeup_block(line, capsule, rounds)
    store.update_line(
        line_id, now=ts, status="active", sleep_at=None, sleep_reason="",
        last_active_at=ts, current_session_id=session_id,
    )
    store.insert_wakeup(line_id, session_id, capsule.get("capsule_id") or "", now=ts)
    _log_info(
        "[MemoryV3] line woken line=%s session=%s capsule=%s rev=%s rounds=%d",
        line_id, session_id, capsule.get("capsule_id"), capsule.get("rev"), len(rounds),
    )
    return block


async def prepare_turn(
    session_id: str,
    session_metadata: dict[str, Any] | None = None,
    *,
    llm: Callable[..., Any] | None = None,
    now: float | None = None,
    sweep: bool = True,
) -> str:
    """Per-turn hook: bind the session to its line, sweep idle lines, wake if asleep.

    Returns the wake-up block ONLY on the first turn after a sleep; an active
    line returns an empty string (no duplicate injection).
    """
    if not str(session_id or "").strip():
        return ""
    ts = _now(now)
    meta = session_metadata
    if not isinstance(meta, dict):
        try:
            from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata

            meta = get_session_metadata(session_id, cache_bust=True, enable_writeback=False)
        except Exception:
            meta = {}
    ctx = _active_project_from_metadata(meta)
    pid = str(ctx.get("project_id") or "").strip()
    if sweep:
        await _maybe_sweep(ts, llm=llm)
    if not _is_real_project_id(pid):
        # No real project: only keep the eternal companion line warm.
        try:
            ensure_companion_line(now=ts)
            store.touch_line(COMPANION_LINE_ID, now=ts)
        except Exception:
            pass
        return ""
    try:
        # Phase 4c: materialize the eternal companion line even on project turns
        # so explicit ``line_id=line_companion`` callers no longer fail closed.
        ensure_companion_line(now=ts)
    except Exception:
        pass
    line = ensure_project_line(
        pid, str(ctx.get("project_dir") or ""), str(ctx.get("project_name") or ""), now=ts,
    )
    store.bind_session(session_id, line["line_id"], now=ts)
    if line.get("status") == "sleeping":
        return await wake_line(line["line_id"], session_id, llm=llm, now=ts)
    return ""


def _fallback_capsule_for_line(
    line: dict[str, Any], *, reason: str = "", text: str = "", now: float | None = None,
) -> dict[str, Any]:
    """Deterministic capsule for synchronous call paths (no LLM round-trip)."""
    ts = _now(now)
    line_id = str(line["line_id"])
    bindings = store.list_line_sessions(line_id)
    session_ids = [b["session_id"] for b in bindings]
    rounds = recent_messages_for_line(line_id, n_rounds=RECENT_ROUNDS_N)
    compact = _latest_compact_summary(session_ids[:2])
    draft = _fallback_draft(line, rounds, text)
    if compact:
        draft["summary"] = compact[:1500]
    draft = _apply_forget_filter_to_draft(line_id, draft)
    capsule = _persist_capsule_draft(line, draft, session_ids, now=ts)
    _log_info(
        "[MemoryV3] capsule (fallback) generated line=%s capsule=%s rev=%s",
        line_id, capsule["capsule_id"], capsule["rev"],
    )
    return capsule


def wake_line_sync(line_id: str, session_id: str, *, now: float | None = None) -> str:
    """Synchronous wake path used inside the sync ``admit_request`` callback."""
    line = store.get_line(line_id)
    if line is None or line.get("status") != "sleeping":
        return ""
    ts = _now(now)
    capsule = store.get_active_capsule(line_id)
    if capsule is None:
        capsule = _fallback_capsule_for_line(
            line, reason=str(line.get("sleep_reason") or "wake"), now=ts,
        )
        line = store.get_line(line_id) or line
    rounds = recent_messages_for_line(line_id, n_rounds=RECENT_ROUNDS_N)
    block = build_wakeup_block(line, capsule, rounds)
    store.update_line(
        line_id, now=ts, status="active", sleep_at=None, sleep_reason="",
        last_active_at=ts, current_session_id=session_id,
    )
    store.insert_wakeup(line_id, session_id, capsule.get("capsule_id") or "", now=ts)
    _log_info(
        "[MemoryV3] line woken line=%s session=%s capsule=%s rev=%s rounds=%d",
        line_id, session_id, capsule.get("capsule_id"), capsule.get("rev"), len(rounds),
    )
    return block


def _schedule_background(coro: Any, *, name: str) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None or loop.is_closed():
        try:
            coro.close()
        except Exception:
            pass
        return
    task = loop.create_task(coro, name=name)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


def _maybe_sweep_background(now: float | None = None) -> None:
    global _LAST_SWEEP_AT
    ts = _now(now)
    if _LAST_SWEEP_AT and ts - _LAST_SWEEP_AT < _SWEEP_INTERVAL_SECONDS and ts >= _LAST_SWEEP_AT:
        return
    _LAST_SWEEP_AT = ts
    _schedule_background(sweep_idle_lines(now=ts), name="memory-v3-idle-sweep")


def prepare_turn_sync(
    session_id: str,
    session_metadata: dict[str, Any] | None = None,
    *,
    now: float | None = None,
    sweep: bool = True,
) -> str:
    """Sync per-turn hook for the ``admit_request`` callback (no awaits).

    Binds the session to its active project's line, schedules an idle sweep
    (background task on the running loop, LLM capsules) and returns the
    wake-up block only when the line was sleeping.
    """
    if not str(session_id or "").strip():
        return ""
    ts = _now(now)
    meta = session_metadata if isinstance(session_metadata, dict) else {}
    ctx = _active_project_from_metadata(meta)
    pid = str(ctx.get("project_id") or "").strip()
    if sweep:
        try:
            asyncio.get_running_loop()
            _maybe_sweep_background(ts)
        except RuntimeError:
            pass
    if not _is_real_project_id(pid):
        try:
            ensure_companion_line(now=ts)
            store.touch_line(COMPANION_LINE_ID, now=ts)
        except Exception:
            pass
        return ""
    try:
        # Phase 4c: materialize the eternal companion line even on project turns
        # so explicit ``line_id=line_companion`` callers no longer fail closed.
        ensure_companion_line(now=ts)
    except Exception:
        pass
    line = ensure_project_line(
        pid, str(ctx.get("project_dir") or ""), str(ctx.get("project_name") or ""), now=ts,
    )
    store.bind_session(session_id, line["line_id"], now=ts)
    if line.get("status") == "sleeping":
        return wake_line_sync(line["line_id"], session_id, now=ts)
    return ""


AUTO_RECALL_LIMIT = 5
AUTO_RECALL_BLOCK_MAX_CHARS = 3000


def auto_recall_block(
    session_id: str,
    session_metadata: dict[str, Any] | None = None,
    query: str = "",
    *,
    limit: int = AUTO_RECALL_LIMIT,
    max_chars: int = AUTO_RECALL_BLOCK_MAX_CHARS,
) -> str:
    """Automatic per-turn scoped recall block for the prompt attachment rail.

    The scope is derived from the session's current line (project line when a
    real project is active, otherwise companion). ``recall`` still enforces its
    permission matrix; failures degrade to an empty block, never break the turn.
    """
    q = " ".join(str(query or "").split())
    if not str(session_id or "").strip() or not q:
        return ""
    try:
        from .recall import COMPANION_SCOPE, build_recall_block, recall as scoped_recall, scope_of_line
    except Exception:
        return ""
    line: dict[str, Any] | None = None
    try:
        if isinstance(session_metadata, dict):
            ctx = _active_project_from_metadata(session_metadata)
            pid = str(ctx.get("project_id") or "").strip()
            if _is_real_project_id(pid):
                line = ensure_project_line(
                    pid, str(ctx.get("project_dir") or ""), str(ctx.get("project_name") or ""),
                )
        if line is None:
            line = resolve_line_for_session(session_id)
    except Exception:
        line = None
    scope = scope_of_line(line) if line is not None else COMPANION_SCOPE
    try:
        result = scoped_recall(q, scope=scope, session_id=session_id, limit=limit)
        return build_recall_block(result, max_chars=max_chars)
    except Exception as exc:  # noqa: BLE001 - auto recall must never fail the turn
        _log_warning("[MemoryV3] auto recall failed session=%s error=%s", session_id, type(exc).__name__)
        return ""


def reset_sweep_throttle() -> None:
    """Test helper: clear the in-process sweep throttle."""
    global _LAST_SWEEP_AT
    _LAST_SWEEP_AT = 0.0


__all__ = [
    "COMPANION_LINE_ID", "RECENT_ROUNDS_N", "IDLE_TIMEOUT_SECONDS",
    "WAKEUP_BLOCK_MAX_CHARS", "AUTO_RECALL_LIMIT", "AUTO_RECALL_BLOCK_MAX_CHARS",
    "memory_v3_dir", "lines_db_path", "capsules_db_path",
    "project_line_id", "ensure_companion_line", "ensure_project_line",
    "get_line", "list_lines", "line_for_session", "bind_session_to_line",
    "resolve_line_for_session", "recent_messages_for_line",
    "generate_capsule", "sleep_line", "sleep_current_line",
    "schedule_sleep_current_line", "sweep_idle_lines", "build_wakeup_block",
    "wake_line", "prepare_turn", "prepare_turn_sync", "wake_line_sync",
    "auto_recall_block", "reset_sweep_throttle",
]
