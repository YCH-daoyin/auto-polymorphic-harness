# coding: utf-8
"""入口元 LLM 分流 + 陪伴型陪伴通道（第一步嫁接）。

结构：
  用户消息 → 元 LLM（分流 + 记忆官）→
    route=task      → 交给原 harness（本模块返回 task，不拦截）
    route=companion → 按元 LLM 的 need/strategy 召回记忆 → 组装陪伴上下文 → 主 LLM 直答
不挂工具、不展示 reasoning；只发 chat.delta / chat.final。
"""
from __future__ import annotations

import inspect
import json
import re
import sqlite3
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Awaitable, Callable

from jiuwenswarm.server.runtime.chat_router import (
    _body_text,
    _read_excerpt,
    _workspace,
    call_chat_model,
    route_user_text,
)
from jiuwenswarm.server.runtime.companion_workmem import (
    refresh_workmem,
    salience_of,
    workmem_lines,
)
from jiuwenswarm.server.runtime.companion_vectors import semantic_recall
from jiuwenswarm.server.runtime.companion_graph import (
    belief_about,
    entities_of,
    note_entities,
    relation_history,
)
from jiuwenswarm.server.runtime.companion_store import store_companion_turn
from jiuwenswarm.server.runtime.task_ledger import task_context, upsert_task_for_turn

_ROUTE_LOG = Path.home() / ".dev-home" / "logs" / "chat_route_decisions.jsonl"
_COMPANION_HISTORY: dict[str, deque[dict[str, str]]] = defaultdict(lambda: deque(maxlen=8))
_LAST_ROUTE: dict[str, str] = {}
_ROUTE_HISTORY: dict[str, deque[str]] = defaultdict(lambda: deque(maxlen=5))


def _route_state_path(workspace: Path) -> Path:
    return workspace / "memory" / "route_state.json"


def _load_route_state(workspace: Path | None, session_id: str) -> None:
    if workspace is None or not session_id:
        return
    try:
        raw = json.loads(_route_state_path(workspace).read_text(encoding="utf-8"))
        item = raw.get(session_id) if isinstance(raw, dict) else None
        if not isinstance(item, dict):
            return
        last = str(item.get("last") or "").strip()
        if last and session_id not in _LAST_ROUTE:
            _LAST_ROUTE[session_id] = last
        hist = item.get("history")
        if isinstance(hist, list) and not _ROUTE_HISTORY.get(session_id):
            dq = _ROUTE_HISTORY[session_id]
            for route in hist[-5:]:
                if str(route) in {"companion", "work", "code", "design"}:
                    dq.append(str(route))
    except Exception:
        return


def _save_route_state(workspace: Path | None, session_id: str, route: str, history: list[str]) -> None:
    if workspace is None or not session_id:
        return
    try:
        path = _route_state_path(workspace)
        path.parent.mkdir(parents=True, exist_ok=True)
        raw: dict[str, Any] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except Exception:
                raw = {}
        raw[session_id] = {"last": route, "history": history[-5:], "updated_at": int(time.time() * 1000)}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        return

_TASK_ROUTES = {"work", "code", "design"}
_CONTINUATION_RE = re.compile(
    r"^(继续|干|干吧|好|好的|可以|行|对|嗯|开始|继续干|接着来|下一步|"
    r"然后呢|下面做什么|现在做什么|继续做|往下做|来吧|开始吧)[啊吧呢哦了。！!？?，,\s]*$"
)
_CODE_RE = re.compile(r"(代码|仓库|项目目录|git|commit|diff|bug|报错|函数|脚本|接口|数据库|sqlite|重构|编译|测试|部署|上线|改一下.*文件|实现一下|修一下)")
_DESIGN_RE = re.compile(r"(画一张|画个|出图|生成.*图|(?:做|设计|改|修正|调整|优化|重画|重做).{0,12}(?:海报|封面|logo|插画|设计图|视觉稿|流程图|架构图|示意图|原型图|线框图|视图|排版|配色))")
_VIEW_EDIT_RE = re.compile(r"(?:把.{0,12}(?:流程图|架构图|示意图|原型图|线框图|视觉稿|视图).{0,12}(?:改|修正|调整|更新|换|优化|重画|重做))|(?:(?:改|修正|调整|更新|优化|重画|重做).{0,8}(?:视图|流程图|架构图|示意图|原型图|线框图|视觉稿))")
_CORRECTION_RE = re.compile(r"(不是这个模式|不是这个通道|回刚才那个|换回刚才|刚才那个模式|走错通道)")

_LLM = Callable[..., Awaitable[str]]


# ── 纯函数：元 LLM 输出解析 ────────────────────────────────────────────────

def _extract_json(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    hit = re.search(r"\{[\s\S]*\}", text)
    if hit is None:
        return None
    try:
        obj = json.loads(hit.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _norm_route(value: Any) -> str | None:
    raw = str(value or "").strip().lower()
    if raw in {"companion", "chat", "companion_chat", "talk"}:
        return "companion"
    if raw in {"task", "work", "agent", "harness", "general"}:
        return "work"
    if raw in {"code", "coding", "dev", "program", "project"}:
        return "code"
    if raw in {"design", "designer", "canvas", "visual"}:
        return "design"
    return None


def _fix_person_pov(text: str) -> str:
    """元 LLM 偶尔滑成第三人称：引号外 她→我，你→他。"""
    parts = re.split(r"(“[^”]*”|「[^」]*」)", text)
    out: list[str] = []
    for index, part in enumerate(parts):
        if index % 2 == 1:
            out.append(part)
        else:
            out.append(part.replace("她", "我").replace("你", "他"))
    return "".join(out)


def _sanitize_now(value: Any) -> str:
    text = str(value or "").strip()
    if not text or text == "…":
        return ""
    if len(text) > 520:
        return ""
    if re.search(r"(应该|必须|最好|赶紧|先去|该去|你得|不如)", text):
        return ""
    if "她" in text or "你" in text:
        text = _fix_person_pov(text)
    return text


def _normalize_guess(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    what = str(raw.get("what") or "").strip()[:40]
    if not what:
        return None
    try:
        confidence = float(raw.get("confidence", 0.3))
    except Exception:
        confidence = 0.3
    return {
        "what": what,
        "confidence": max(0.0, min(1.0, confidence)),
        "evidence": str(raw.get("evidence") or "").strip()[:60],
    }


def _normalize_steps(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for row in raw[:3]:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("kind") or "semantic").strip().lower()
        query = str(row.get("query") or "").strip()[:80]
        if not query and kind not in {"entities", "beliefs", "history"}:
            continue
        out.append({"kind": kind, "query": query})
    return out


def _normalize_list(raw: Any, *, limit: int, min_len: int, max_len: int) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if len(text) < min_len:
            continue
        out.append(text[:max_len])
        if len(out) >= limit:
            break
    return out


def parse_meta_decision(raw: str, text: str, session_id: str = "") -> dict[str, Any]:
    """解析元 LLM 的 JSON；解析不了回退规则路由。"""
    obj = _extract_json(raw)
    route = _norm_route((obj or {}).get("route")) if isinstance(obj, dict) else None
    if obj is None or route is None:
        return fallback_decision(text, session_id)
    base: dict[str, Any] = {
        "route": route,
        "by": "meta",
        "why": str(obj.get("why") or "")[:120],
        "confidence": _clamp_conf(obj.get("confidence")),
        "sticky": bool(obj.get("sticky")),
        "task_hint": str(obj.get("task_hint") or "").strip()[:200],
    }
    if route != "companion":
        return base
    base.update({
        "need": bool(obj.get("need")) or bool(re.search(r"(昨天|前天|上次|上回|那次|那天|以前|之前|记得|说过|答应|讲好|说好|提过)", text)),
        "strategy": _normalize_steps(obj.get("strategy")),
        "facts": _normalize_list(obj.get("facts"), limit=3, min_len=4, max_len=120),
        "ents": _normalize_list(obj.get("ents"), limit=4, min_len=2, max_len=16),
        "guess": _normalize_guess(obj.get("guess")),
        "now": _sanitize_now(obj.get("now")),
    })
    return base


def _clamp_conf(value: Any) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except Exception:
        return 0.5


def _rule_task_route(text: str, session_id: str = "") -> str:
    t = str(text or "").strip()
    last = _LAST_ROUTE.get(session_id)
    if _CORRECTION_RE.search(t) and len(_ROUTE_HISTORY.get(session_id, [])) >= 2:
        return list(_ROUTE_HISTORY[session_id])[-2]
    if _CONTINUATION_RE.match(t) and last in _TASK_ROUTES:
        return last
    if _DESIGN_RE.search(t) or _VIEW_EDIT_RE.search(t):
        return "design"
    if _CODE_RE.search(t):
        return "code"
    if route_user_text(t, session_id) == "task":
        return "work"
    return "companion"


def fallback_decision(text: str, session_id: str = "") -> dict[str, Any]:
    route = _rule_task_route(text, session_id)
    base: dict[str, Any] = {
        "route": route, "by": "rule", "why": "元 LLM 不可用，规则兜底",
        "confidence": 0.4, "sticky": bool(_CONTINUATION_RE.match(str(text or "").strip())),
    }
    if route == "companion":
        base.update({
            "need": bool(re.search(r"(昨天|前天|上次|上回|那次|那天|以前|之前|记得|说过|答应|讲好|说好|提过)", text)),
            "strategy": [], "facts": [], "ents": [], "guess": None, "now": "",
        })
    return base


# ── 状态包 ────────────────────────────────────────────────────────────────

def _fmt(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except Exception:
        return "0." + "0" * digits if digits > 0 else "0"


def build_state_sheet(workspace: Path | None, *, now_ms: int | None = None) -> str:
    """给元 LLM 的数值表 + 关系/短期状态/工作记忆（只给数，不替她解释）。"""
    if workspace is None:
        return ""
    lines: list[str] = []
    try:
        from openjiuwen.core.affect import body_bridge

        snap = body_bridge.load_body_snapshot() or {}
        body = snap.get("body") or {}
        life = snap.get("life") or {}
        d = life.get("desires") or {}
        p = body.get("physiology") or {}
        h = body.get("hormones") or {}
        emo = (life.get("emotion") or {}).get("now") or {}
        mood = (life.get("emotion") or {}).get("mood") or {}
        lines.append(
            "欲望（0 到 1，越大越缺、越难受）："
            f"饿{_fmt(d.get('hunger'))} 渴{_fmt(d.get('thirst'))} 累{_fmt(d.get('fatigue'))} "
            f"憋{_fmt(d.get('bladder'))} 脏{_fmt(d.get('cleanliness'))} 好奇{_fmt(d.get('curiosity'))} "
            f"归处{_fmt(d.get('belonging'))} 被看见{_fmt(d.get('recognition'))} 亲密{_fmt(d.get('intimacy'))}"
        )
        lines.append(
            f"舒服{_fmt(d.get('comfort'))}（这一项是反的：越大越舒服）"
        )
        lines.append(
            f"生理：心率{_fmt(p.get('hr'), 0)} 呼吸{_fmt(p.get('breathRate'), 0)} 皮温{_fmt(p.get('tempSkin'), 1)} "
            f"体温{_fmt(p.get('tempCore'), 1)} 出汗{_fmt(p.get('sweat'))} 发抖{_fmt(p.get('tremor'))} "
            f"力气{_fmt(p.get('strength'))}"
        )
        lines.append(
            "激素：多巴胺" + _fmt(h.get("dopamine")) + " 催产素" + _fmt(h.get("oxytocin"))
            + " 皮质醇" + _fmt(h.get("cortisol")) + " 雌激素" + _fmt(h.get("estrogen"))
            + " 孕激素" + _fmt(h.get("progesterone")) + " 去甲" + _fmt(h.get("norepinephrine"))
        )
        lines.append(
            f"情绪 now P/A/D {_fmt(emo.get('pleasure'))}/{_fmt(emo.get('arousal'))}/{_fmt(emo.get('dominance'))} "
            f"心情 {_fmt(mood.get('pleasure'))}/{_fmt(mood.get('arousal'))}/{_fmt(mood.get('dominance'))} · "
            f"睡眠={bool((life.get('sleep') or {}).get('asleep'))} · 倒下={bool(life.get('fall'))}"
        )
    except Exception:
        pass
    rel = workspace / "relation_profile.json"
    try:
        raw = json.loads(rel.read_text(encoding="utf-8"))
        profile = raw.get("profile") if isinstance(raw, dict) else None
        if isinstance(profile, dict):
            prefs = "；".join(str(x) for x in (profile.get("preferences") or []))
            rels = "；".join(str(x) for x in (profile.get("important_relations") or []))
            if prefs or rels:
                lines.append(f"关系与偏好：{rels}｜{prefs}")
    except Exception:
        pass
    short = workspace / "memory" / "short_term_state.jsonl"
    try:
        if short.exists():
            rows = []
            for line in short.read_text(encoding="utf-8").splitlines()[-8:]:
                try:
                    item = json.loads(line)
                    if isinstance(item, dict) and item.get("summary"):
                        rows.append(f"{item.get('key')}: {str(item.get('summary'))[:160]}")
                except Exception:
                    continue
            if rows:
                lines.append("短期状态：" + "；".join(rows[-3:]))
    except Exception:
        pass
    try:
        slots = workmem_lines(_load_workmem_safe(workspace), now=now_ms)
        if slots:
            lines.append(slots.replace("\n", "；"))
    except Exception:
        pass
    try:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime((now_ms or int(time.time() * 1000)) / 1000))
        lines.append(f"现在 {when}。")
    except Exception:
        pass
    return "\n".join(lines)


def _load_workmem_safe(workspace: Path) -> list[dict[str, Any]]:
    from jiuwenswarm.server.runtime.companion_workmem import load_slots

    return load_slots(workspace)


# ── 记忆召回（只读现有 memory.db；无向量时明确走词面/FTS） ────────────────

def _memory_db_path(workspace: Path) -> Path:
    return workspace / "memory" / "memory.db"


def _terms(query: str) -> list[str]:
    raw = str(query or "").strip()
    if not raw:
        return []
    chunks = re.findall(r"[\u4e00-\u9fff]{2,}|[a-zA-Z0-9_]{2,}", raw)
    terms: list[str] = []
    for chunk in chunks:
        if len(chunk) <= 6:
            terms.append(chunk)
        else:
            for i in range(0, len(chunk) - 1, 2):
                terms.append(chunk[i:i + 2])
                if len(terms) >= 6:
                    break
        if len(terms) >= 6:
            break
    # 去重保持顺序
    got: list[str] = []
    for term in terms:
        if term not in got:
            got.append(term)
    return got[:6]


def _rows_by_terms(conn: sqlite3.Connection, table: str, text_col: str, terms: list[str], *, extra_where: str = "", kinds: tuple[str, ...] = (), limit: int = 4) -> list[sqlite3.Row]:
    if not terms:
        return []
    where = [f"{text_col} IS NOT NULL"]
    params: list[Any] = []
    if extra_where:
        where.append(extra_where)
    if kinds:
        where.append("kind IN (" + ",".join("?" for _ in kinds) + ")")
        params.extend(kinds)
    like_clause = " OR ".join(f"{text_col} LIKE ?" for _ in terms)
    where.append(f"({like_clause})")
    params.extend(f"%{term}%" for term in terms)
    sql = f"SELECT * FROM {table} WHERE " + " AND ".join(where) + f" ORDER BY updated_at DESC LIMIT ?"
    params.append(limit)
    try:
        return list(conn.execute(sql, params))
    except Exception:
        return []


def search_memory(workspace: Path, query: str, *, kinds: tuple[str, ...] = (), limit: int = 4, include_chunks: bool = False) -> list[dict[str, Any]]:
    path = _memory_db_path(workspace)
    if not path.exists():
        return []
    terms = _terms(query)
    if not terms:
        return []
    out: list[dict[str, Any]] = []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            for row in _rows_by_terms(
                conn, "memories", "text", terms,
                extra_where="deleted_at IS NULL AND superseded_by IS NULL",
                kinds=kinds, limit=limit,
            ):
                out.append({
                    "kind": str(row["kind"] or "memory"),
                    "text": str(row["text"] or ""),
                    "confidence": float(row["confidence"] or 1.0),
                })
            if include_chunks:
                for row in _rows_by_terms(conn, "chunks", "text", terms, limit=max(1, limit // 2)):
                    out.append({
                        "kind": "chunk",
                        "text": str(row["text"] or ""),
                        "path": str(row["path"] or ""),
                        "confidence": 0.7,
                    })
        finally:
            conn.close()
    except Exception:
        return out[:limit]
    seen: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for row in out:
        key = row["text"][:80]
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)
        if len(deduped) >= limit:
            break
    return deduped


def _memory_store_count(workspace: Path) -> int:
    path = _memory_db_path(workspace)
    if not path.exists():
        return 0
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return int(conn.execute(
                "SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL AND superseded_by IS NULL"
            ).fetchone()[0])
        finally:
            conn.close()
    except Exception:
        return 0


def recall_for_decision(
    workspace: Path | None,
    text: str,
    decision: dict[str, Any],
    *,
    semantic_hits: dict[int, list[dict[str, Any]]] | None = None,
) -> str:
    """按元 LLM 的策略翻记忆，返回给主模型的 block（只读）。"""
    if workspace is None or decision.get("route") != "companion":
        return ""
    steps = list(decision.get("strategy") or [])[:3]
    need = bool(decision.get("need"))
    if not need and not steps:
        # 面对老姚时，哪怕寒暄也想起一件关于他的事实（墨子 §49′）
        hits = search_memory(workspace, "老姚", kinds=("user_fact", "preference"), limit=1)
        if hits:
            return "【关于他（你自己想起来的）】\n- 「" + hits[0]["text"].replace("\n", " ")[:70] + "」"
        return ""
    if not steps:
        probe = " ".join(decision.get("ents") or []) or text[:40]
        steps = [{"kind": "semantic", "query": probe}]
    parts: list[str] = []
    for index, step in enumerate(steps):
        kind = str(step.get("kind") or "semantic")
        query = str(step.get("query") or "").strip()
        if kind == "facts":
            rows = search_memory(workspace, query or text[:40], kinds=("user_fact", "preference", "task_state", "episode"), limit=3)
            if rows:
                parts.append("【事实】" + "；".join(row["text"].replace("\n", " ")[:70] for row in rows))
        elif kind in {"beliefs", "history"}:
            graph_rows: list[str] = []
            if kind == "beliefs":
                graph_rows = [
                    f"{str(row.get('content') or '')[:70]}（把握 {float(row.get('confidence') or 0):.2f}）"
                    for row in belief_about(workspace, "老姚", limit=3)
                ]
            else:
                graph_rows = [
                    f"{row.get('from')}→{row.get('to')}（{str(row.get('why') or '')[:16]}）"
                    for row in relation_history(workspace, "老姚", limit=5)
                ]
            rows = search_memory(workspace, query or text[:40], kinds=("episode", "task_state"), limit=3)
            if graph_rows or rows:
                label = "【你心里关于他】" if kind == "beliefs" else "【你们走过的】"
                bits = graph_rows + [row["text"].replace("\n", " ")[:70] for row in rows]
                parts.append(label + "；".join(bits))
        elif kind == "entities":
            names = [row["name"] for row in entities_of(workspace, limit=6)]
            rows = search_memory(workspace, query or text[:40], limit=2)
            bits = ["、".join(names)] if names else []
            bits += [row["text"].replace("\n", " ")[:40] for row in rows]
            if bits:
                parts.append("【你提过的】" + "；".join(bits))
        else:
            rows = list((semantic_hits or {}).get(index) or [])
            label = "【按意思找到的】" if rows else "【你想起的旧话】"
            if not rows:
                rows = search_memory(workspace, query or text[:40], limit=4, include_chunks=True)
            if rows:
                parts.append(label + "；".join(
                    ("他说的/你记的：" if row.get("kind") != "chunk" else "旧账：")
                    + str(row.get("text") or "").replace("\n", " ")[:70] for row in rows
                ))
    if parts:
        return "【你想起的（刚在心里翻过，不用跟他说你翻了）】\n" + "\n".join(f"- {p}" for p in parts)
    if need:
        store = _memory_store_count(workspace)
        if store > 0:
            return (
                "【翻过，没翻着】\n"
                f"你那儿存着 {store} 件事，可这一句没勾上来。"
                "翻不着就是翻不着。说“记不清”是可以的，别把它说成“没这回事”，也别现编一个填上。"
            )
    return ""


async def recall_for_decision_async(workspace: Path | None, text: str, decision: dict[str, Any]) -> str:
    """先走向量语义召回（bge-m3），失败自动退回词面召回。"""
    if workspace is None or decision.get("route") != "companion":
        return ""
    steps = list(decision.get("strategy") or [])[:3]
    if not steps and decision.get("need"):
        probe = " ".join(decision.get("ents") or []) or text[:40]
        steps = [{"kind": "semantic", "query": probe}]
    semantic_hits: dict[int, list[dict[str, Any]]] = {}
    for index, step in enumerate(steps):
        if str(step.get("kind") or "semantic") != "semantic":
            continue
        query = str(step.get("query") or "").strip() or text[:40]
        try:
            hits = await semantic_recall(workspace, query, limit=4)
        except Exception:
            hits = []
        if hits:
            semantic_hits[index] = hits
    return recall_for_decision(workspace, text, decision, semantic_hits=semantic_hits)


# ── 提示词与元 LLM ─────────────────────────────────────────────────────────

_META_SYSTEM = """你是墨小鱼的“元 LLM”。她还没开口，你先做两件事：分流（四态），以及（若走陪伴型）替她翻记忆。

## 一、先选路：route
- "companion"：闲聊、问候、情绪、关系、回忆、陪伴、玩笑、生活感受、说心里话。
- "work"：通用任务——办公、查资料、写文档、做表格、分析、计划、整理，或还看不出要代码/设计的具体任务。
- "code"：明确涉及代码或工程——改代码、查仓库/源码、修 bug、跑命令、写脚本、重构、测试、构建、部署、接口、数据库。
- "design"：明确涉及视图/视觉设计——画图、出图、海报、封面、logo、插画、画布、配色、视觉设计、视图设计、界面视觉、流程图、架构图、示意图、原型/线框图、视觉稿、排版、修改视图文字。

判断不清时看最近对话：若正在做某个具体任务，这句是推进/确认/继续 → 继承上一轮 route，并写 sticky=true；若只是问感受/生活/关系/亲近，或“好好干活”“刚才在测试你”这种评价/玩笑 → companion。
普通聊天里顺口提到“代码”不算 code；只有真的要动代码/工程才是 code。说“设计一下方案”是 work，说要画图/海报/画布才是 design。
design 给“视图/视觉产出与视图呈现修改”的活儿（图/海报/视觉稿/画布/配色/流程图/架构图/示意图/原型/视图文字修正）；但“写代码实现/改组件代码/加事件/加开关/跑构建/跑测试/改配置”这类纯工程实现仍是 code（哪怕上一轮一直在聊界面长什么样）。
如果你最初觉得可能是 work，但拆开发现产出或修改对象是视图/流程图/架构图/视觉稿/画布/配色，应直接判 design；如果你是在提问、讨论路由机制或设计概念本身，则按讨论/机制问题判 work，不要因为句子里出现“视图设计/流程图”等词就判 design。
sticky 继承的是“同一个任务”，不是“上一轮的标签”：上一轮是 design、这一句是同意/继续/确认去写代码/改实现（如“同意继续任务”“接着改”“写代码吧”）→ 切到 code，sticky=true，why 里写明是从 design 实现阶段切到 code。

## 二、输出契约
输出一行 JSON，不要解释，不要代码围栏：
{
  "route":"companion|work|code|design","why":"一句理由","confidence":0.9,
  "sticky":false,
  "task_hint":"若为任务，一句话说清要做什么；否则空串",
  "need":true,
  "strategy":[{"kind":"semantic|facts|beliefs|history|entities","query":"具体名词或事实描述"}],
  "ents":["新出现的人名/地名/物名"],
  "facts":["这轮里定死的事，照原话摘，最多三条"],
  "guess":{"what":"他可能指哪件事（40字内）","confidence":0.6,"evidence":"凭他哪句原话"} 或 null,
  "now":"把她此刻的身体/情绪翻成第一人称“我”的一句话，520字内"
}

规则：
- 走 companion 以外路线时，只需要给 route/why/confidence/sticky/task_hint，不必给 need/strategy。
- 寒暄、接话、抱怨天气 → need=false，不必硬翻；但面对老姚时，也可只为“想起一件关于他的事”翻一条 facts。
- 他说“昨天/上次/记得/答应/说好/提过” → need=true，strategy 至少一条。
- 要当时原话 → semantic；要对账的事实/答应过的事 → facts；心里怎么看/关系走到哪 → beliefs/history；认人认物 → entities。
- strategy 最多三条，宽在前、窄在后；query 用具体名词，不要写“那件事/上次说的”。
- facts 只收老姚明确说定的承诺、日期、名字、数量；问句、感受、任务转述都不算；没有就写 []。
- now 只写身上和眼前觉到的（“心里发空”“气吸得浅”），用“我”；不写行为动作，不写“他应该怎么做”，不报数。数字里没有的别编。
- guess 只报哪件事、多确定、凭哪句；不替她决定问还是接；拿不准就 null。
- 不要回答老姚的话，你只做准备。"""


async def meta_decide(
    text: str,
    session_id: str = "",
    *,
    llm: _LLM | None = None,
    workspace: Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    ws = workspace if workspace is not None else _workspace()
    _load_route_state(ws, session_id)
    state = build_state_sheet(ws, now_ms=now_ms)
    recent = "\n".join(
        f"- {'他' if row.get('role') == 'user' else '我'}：{str(row.get('content') or '')[:120]}"
        for row in list(_COMPANION_HISTORY.get(session_id, []))[-6:]
    ) or "（暂无）"
    previous_route = _LAST_ROUTE.get(session_id) or "无"
    task_ctx = task_context(ws, session_id) if ws is not None else ""
    from jiuwenswarm.server.runtime.companion_profile import load_profile
    _profile = load_profile(ws)
    _user_addr = str(_profile.get("user_address") or "老姚")
    _assistant_name = str(_profile.get("assistant_name") or "墨小鱼")
    user = (
        f"【她此刻的状态（数字与事实）】\n{state or '（暂无）'}\n\n"
        f"【最近对话】\n{recent}\n\n"
        f"【上一轮路由】{previous_route}\n\n"
        + (f"【当前任务状态】\n{task_ctx}\n\n" if task_ctx else "")
        + f"【{_user_addr}这句话】\n{text[:2000]}"
    )
    _meta_system = _META_SYSTEM.replace("老姚", _user_addr).replace("墨小鱼", _assistant_name)
    messages = [
        {"role": "system", "content": _meta_system},
        {"role": "user", "content": user},
    ]
    call = llm or call_chat_model
    raw = ""
    for _attempt in range(2):
        try:
            raw = await call(messages, max_tokens=900, temperature=0.2, timeout=45.0)
        except TypeError:
            # 测试注入的 llm 可能只收 messages
            raw = await call(messages)
        except Exception:
            raw = ""
        if str(raw or "").strip():
            break
    decision = parse_meta_decision(raw, text, session_id)
    # 元 LLM 成功给出判定时，它就是唯一权威；正则只在 parse_meta_decision 内部
    # 作为“LLM 不可用/输出不可解析”的 fallback_decision 使用，绝不后置覆盖。
    previous = _LAST_ROUTE.get(session_id)
    history = _ROUTE_HISTORY[session_id]
    if previous != decision.get("route"):
        history.append(str(decision.get("route") or "work"))
    _LAST_ROUTE[session_id] = str(decision.get("route") or "work")
    _save_route_state(ws, session_id, _LAST_ROUTE[session_id], list(history))
    decision["previous_route"] = previous
    return decision


def build_companion_system_prompt(
    *,
    workspace: Path | None,
    decision: dict[str, Any],
    recalled: str,
    slots: list[dict[str, Any]],
    fallback_body: str = "",
) -> str:
    from jiuwenswarm.server.runtime.companion_profile import load_profile

    profile = load_profile(workspace)
    parts = [
        str(profile.get("identity_line") or "").strip(),
        str(profile.get("world_line") or "").strip(),
        str(profile.get("style_line") or "").strip(),
    ]
    parts = [line for line in parts if line]
    if workspace is not None:
        soul = _read_excerpt(workspace / "SOUL.md", 500)
        ident = _read_excerpt(workspace / "IDENTITY.md", 400)
        user = _read_excerpt(workspace / "USER.md", 700)
        if soul:
            parts.append("【你的底层原则】\n" + soul)
        if ident:
            parts.append("【你是谁】\n" + ident)
        if user:
            parts.append("【关于老姚】\n" + user)
        try:
            raw = json.loads((workspace / "relation_profile.json").read_text(encoding="utf-8"))
            profile = raw.get("profile") if isinstance(raw, dict) else None
            if isinstance(profile, dict):
                rels = "；".join(str(x) for x in (profile.get("important_relations") or []))
                prefs = "；".join(str(x) for x in (profile.get("preferences") or []))
                lines = [x for x in (rels, prefs) if x]
                if lines:
                    parts.append("【你和他】\n" + "\n".join(lines))
        except Exception:
            pass
        try:
            parts.append("【现在】\n" + time.strftime("%Y-%m-%d %H:%M", time.localtime()))
        except Exception:
            pass
    now = str(decision.get("now") or "").strip()
    if now:
        parts.append("【这会儿身上是这样】\n" + now)
    elif fallback_body:
        parts.append(fallback_body)
    guess = decision.get("guess")
    if isinstance(guess, dict) and guess.get("what"):
        conf = float(guess.get("confidence") or 0.3)
        level = "像是" if conf >= 0.7 else "可能是" if conf >= 0.4 else "也说不准，可能是"
        lines = ["【他大概指的是哪件事】", f"- {level}：{guess.get('what')}"]
        if guess.get("evidence"):
            lines.append(f"- 凭的是他这句：「{guess.get('evidence')}」")
        lines.append("（拿不准就拿不准说。要问、要顺着说、要含糊带过，都是你的事；别把猜的说成记得的，也别替他编细节。）")
        parts.append("\n".join(lines))
    if recalled:
        parts.append(recalled)
    wm = workmem_lines(slots)
    if wm:
        parts.append(wm)
    parts.append("这一轮是陪伴型闲聊：不用工具、不用分析步骤、不用展示思考，直接回他一句像人说的话。")
    return "\n\n".join(parts)



async def _notify_step(on_step: Any, index: int, label: str) -> None:
    """把陪伴通道的内部步骤报给调用方（实时探针用）；任何异常都不影响主流程。"""
    if on_step is None:
        return
    try:
        out = on_step(index, label)
        if inspect.isawaitable(out):
            await out
    except Exception:
        pass


def _recall_candidates(text: str, decision: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if text.strip():
        out.append({"content": text.strip()[:120], "source": "heard", "salience": salience_of("heard")})
    for fact in decision.get("facts") or []:
        out.append({"content": str(fact)[:160], "source": "memory", "salience": salience_of("memory", 0.3)})
    return out


async def companion_reply(
    text: str,
    session_id: str = "default",
    *,
    decision: dict[str, Any],
    llm: _LLM | None = None,
    workspace: Path | None = None,
    now_ms: int | None = None,
    on_step: Any = None,
) -> str:
    ws = workspace if workspace is not None else _workspace()
    recalled = await recall_for_decision_async(ws, text, decision)
    await _notify_step(on_step, 1, "三库召回")
    if ws is not None:
        note_entities(ws, [str(x) for x in (decision.get("ents") or [])], at=now_ms)
    slots = refresh_workmem(ws, _recall_candidates(text, decision), now=now_ms) if ws is not None else []
    system = build_companion_system_prompt(
        workspace=ws, decision=decision, recalled=recalled, slots=slots,
        fallback_body=_body_text(ws),
    )
    history = _COMPANION_HISTORY[session_id]
    messages = [{"role": "system", "content": system}]
    messages.extend(history)
    messages.append({"role": "user", "content": text})
    call = llm or call_chat_model
    try:
        reply = await call(messages, max_tokens=360, temperature=0.75, timeout=45.0)
    except TypeError:
        reply = await call(messages)
    except Exception:
        reply = ""
    await _notify_step(on_step, 2, "主 LLM")
    reply = str(reply or "").strip()
    if not reply:
        reply = "我这边刚才没接上话，你再说一遍？"
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": reply})
    if ws is not None:
        try:
            store_companion_turn(
                ws,
                session_id=session_id,
                user_text=text,
                assistant_text=reply,
                at=(now_ms / 1000.0) if now_ms is not None else None,
            )
        except Exception:
            pass
    await _notify_step(on_step, 3, "写回")
    return reply


def _log_decision(text: str, session_id: str, decision: dict[str, Any], *, elapsed_ms: int = 0) -> None:
    try:
        _ROUTE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with _ROUTE_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "at": int(time.time() * 1000),
                "session_id": session_id,
                "route": decision.get("route"),
                "by": decision.get("by"),
                "why": decision.get("why"),
                "confidence": decision.get("confidence"),
                "sticky": decision.get("sticky"),
                "previous_route": decision.get("previous_route"),
                "task_hint": decision.get("task_hint"),
                "need": decision.get("need"),
                "strategy_n": len(decision.get("strategy") or []),
                "preview": str(text or "")[:120],
                "elapsed_ms": elapsed_ms,
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass


async def entry_handle(
    text: str,
    session_id: str = "",
    *,
    llm: _LLM | None = None,
    workspace: Path | None = None,
    now_ms: int | None = None,
    on_step: Any = None,
) -> dict[str, Any]:
    """对话入口：元 LLM 分流；task 返回 None reply（交给原 harness）。"""
    started = time.time()
    decision = await meta_decide(text, session_id, llm=llm, workspace=workspace, now_ms=now_ms)
    _log_decision(text, session_id, decision, elapsed_ms=int((time.time() - started) * 1000))
    await _notify_step(on_step, 0, "记忆官")
    if decision.get("route") != "companion":
        ws = workspace if workspace is not None else _workspace()
        if ws is not None:
            try:
                upsert_task_for_turn(
                    ws, session_id, text,
                    route=str(decision.get("route") or "work"),
                    task_hint=str(decision.get("task_hint") or ""),
                    now=now_ms,
                )
            except Exception:
                pass
        return {"route": decision.get("route") or "work", "reply": None, "decision": decision}
    reply = await companion_reply(
        text, session_id, decision=decision, llm=llm, workspace=workspace, now_ms=now_ms, on_step=on_step
    )
    return {"route": "companion", "reply": reply, "decision": decision}


__all__ = [
    "parse_meta_decision", "fallback_decision", "build_state_sheet", "search_memory",
    "recall_for_decision", "build_companion_system_prompt", "meta_decide",
    "companion_reply", "entry_handle", "build_meta_prompt_for_test",
]

# 供测试查看实际提示词
def build_meta_prompt_for_test() -> str:
    return _META_SYSTEM
