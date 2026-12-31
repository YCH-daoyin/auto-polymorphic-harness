# coding: utf-8
"""结构化任务状态账本（Phase 4 第一刀）。

存在 workspace/memory/task_ledger.db（与 memory.db 同一记忆根下的工作状态层），
存目标/验收/步骤/产物/决策/尝试/教训；供长任务恢复与上下文精简检索。
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _resolve_active_project_id(session_id: str) -> str | None:
    """Resolve the session's active project_id for ledger isolation."""
    sid = str(session_id or "").strip()
    if not sid:
        return None
    try:
        from jiuwenswarm.common.active_project import active_project_context
        from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata

        metadata = get_session_metadata(sid, cache_bust=False, enable_writeback=False)
        if not isinstance(metadata, dict):
            return None
        if not (
            metadata.get("active_project_id")
            or metadata.get("active_project_dir")
            or metadata.get("project_id")
            or metadata.get("project_dir")
        ):
            return None
        ctx = active_project_context(metadata)
        return str(ctx.get("project_id") or ctx.get("project_dir") or "")
    except Exception:
        return None

_DB_NAME = "task_ledger.db"

# Schema/WAL initialization runs once per database path per process.  Doing
# `PRAGMA journal_mode=WAL` + six CREATE TABLE statements on every connect
# (observe_harness_event opens a connection per harness event, synchronously
# on the worker event loop) churns schema locks and can block the loop until
# the supervisor watchdog kills the worker.
_INITIALIZED_PATHS: set[str] = set()
_INIT_LOCK = threading.Lock()

_SCHEMA_DDL = (
    "CREATE TABLE IF NOT EXISTS tasks ("
    "id TEXT PRIMARY KEY, session_id TEXT NOT NULL, project_id TEXT NOT NULL DEFAULT '', "
    "route TEXT, title TEXT, goal TEXT, "
    "acceptance TEXT, status TEXT NOT NULL DEFAULT 'active', next_step TEXT, "
    "created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, closed_at INTEGER)",
    "CREATE TABLE IF NOT EXISTS task_steps ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, seq INTEGER NOT NULL, "
    "title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', detail TEXT, "
    "verification TEXT, updated_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS task_artifacts ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, kind TEXT, path TEXT, "
    "summary TEXT, created_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS task_decisions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, decision TEXT NOT NULL, "
    "reason TEXT, created_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS task_attempts ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, attempt TEXT NOT NULL, "
    "result TEXT, error TEXT, created_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS task_lessons ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, lesson TEXT NOT NULL, "
    "confirmed INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL)",
)


def ledger_path(workspace: Path) -> Path:
    return workspace / "memory" / _DB_NAME


def _connect(workspace: Path) -> sqlite3.Connection:
    path = ledger_path(workspace)
    key = str(path)
    existed = path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(key, timeout=10)
    conn.row_factory = sqlite3.Row
    if key not in _INITIALIZED_PATHS or not existed:
        with _INIT_LOCK:
            if key not in _INITIALIZED_PATHS or not existed:
                conn.execute("PRAGMA journal_mode=WAL")
                for ddl in _SCHEMA_DDL:
                    conn.execute(ddl)
                try:
                    columns = {
                        row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
                    }
                    if "project_id" not in columns:
                        conn.execute(
                            "ALTER TABLE tasks ADD COLUMN project_id TEXT NOT NULL DEFAULT ''"
                        )
                except Exception:
                    logger.debug("task_ledger project_id migration failed", exc_info=True)
                conn.commit()
                _INITIALIZED_PATHS.add(key)
    return conn


def _now(now: int | None = None) -> int:
    return int(now if now is not None else time.time() * 1000)


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    if isinstance(out.get("acceptance"), str) and out["acceptance"]:
        try:
            out["acceptance"] = json.loads(out["acceptance"])
        except Exception:
            out["acceptance"] = [out["acceptance"]]
    return out


def create_task(
    workspace: Path,
    session_id: str,
    *,
    title: str,
    goal: str = "",
    acceptance: list[str] | None = None,
    route: str = "work",
    task_id: str | None = None,
    project_id: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    at = _now(now)
    tid = task_id or f"task-{session_id or 'default'}-{at}"
    acc = json.dumps(list(acceptance or []), ensure_ascii=False)
    clean_project = (
        str(project_id).strip()
        if project_id is not None
        else str(_resolve_active_project_id(session_id) or "")
    )
    conn = _connect(workspace)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO tasks "
            "(id, session_id, project_id, route, title, goal, acceptance, status, next_step, "
            "created_at, updated_at, closed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
            (tid, session_id or "default", clean_project, route, title[:200], goal[:1000],
             acc, "active", "", at, at),
        )
        conn.commit()
    finally:
        conn.close()
    return get_task(workspace, tid) or {}


def get_task(workspace: Path, task_id: str) -> dict[str, Any] | None:
    conn = _connect(workspace)
    try:
        return _row_to_dict(conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
    finally:
        conn.close()


def get_active_task(
    workspace: Path,
    session_id: str,
    *,
    project_id: str | None = None,
) -> dict[str, Any] | None:
    clean_project = (
        str(project_id).strip()
        if project_id is not None
        else _resolve_active_project_id(session_id)
    )
    conn = _connect(workspace)
    try:
        if clean_project is not None:
            row = conn.execute(
                "SELECT * FROM tasks WHERE session_id=? AND project_id=? "
                "AND status IN ('active','blocked','paused') "
                "ORDER BY updated_at DESC LIMIT 1",
                (session_id or "default", clean_project),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM tasks WHERE session_id=? AND status IN ('active','blocked','paused') "
                "ORDER BY updated_at DESC LIMIT 1",
                (session_id or "default",),
            ).fetchone()
        return _row_to_dict(row)
    finally:
        conn.close()


def update_task(
    workspace: Path,
    task_id: str,
    *,
    status: str | None = None,
    next_step: str | None = None,
    goal: str | None = None,
    title: str | None = None,
    now: int | None = None,
) -> dict[str, Any] | None:
    sets: list[str] = ["updated_at=?"]
    vals: list[Any] = [_now(now)]
    if status is not None:
        sets.append("status=?")
        vals.append(status)
        if status in {"done", "cancelled", "failed"}:
            sets.append("closed_at=?")
            vals.append(_now(now))
    if next_step is not None:
        sets.append("next_step=?")
        vals.append(next_step[:500])
    if goal is not None:
        sets.append("goal=?")
        vals.append(goal[:1000])
    if title is not None:
        sets.append("title=?")
        vals.append(title[:200])
    vals.append(task_id)
    conn = _connect(workspace)
    try:
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", vals)
        conn.commit()
    finally:
        conn.close()
    return get_task(workspace, task_id)


def upsert_task_for_turn(
    workspace: Path,
    session_id: str,
    text: str,
    *,
    route: str,
    task_hint: str = "",
    project_id: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """每轮任务路由调用：有同项目活跃任务则续用并记一条决策，否则新建。"""
    at = _now(now)
    clean_project = (
        str(project_id).strip()
        if project_id is not None
        else str(_resolve_active_project_id(session_id) or "")
    )
    existing = get_active_task(workspace, session_id, project_id=clean_project)
    if existing and existing.get("route") == route:
        update_task(workspace, existing["id"], now=at)
        add_decision(workspace, existing["id"], decision=str(text)[:200], reason="续接当前任务", now=at)
        return existing
    title = (task_hint or str(text)).strip()[:80]
    task = create_task(
        workspace, session_id, title=title, goal=task_hint or str(text)[:1000],
        route=route, project_id=clean_project, now=at,
    )
    if task.get("id"):
        add_decision(workspace, task["id"], decision=str(text)[:200], reason=f"route={route}", now=at)
    return task


def add_step(
    workspace: Path, task_id: str, title: str, *, seq: int = 0, status: str = "pending",
    detail: str = "", verification: str = "", now: int | None = None,
) -> int:
    at = _now(now)
    conn = _connect(workspace)
    try:
        cur = conn.execute(
            "INSERT INTO task_steps (task_id, seq, title, status, detail, verification, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (task_id, int(seq), title[:200], status, detail[:1000], verification[:500], at),
        )
        conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (at, task_id))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def finish_latest_step(
    workspace: Path, task_id: str, *, status: str = "done", verification: str = "",
    tool_name: str = "", now: int | None = None,
) -> None:
    """把当前任务最近一条 in_progress 的对应工具步骤收尾（done/failed）。"""
    conn = _connect(workspace)
    try:
        if tool_name:
            row = conn.execute(
                "SELECT id FROM task_steps WHERE task_id=? AND status='in_progress' AND title LIKE ? ORDER BY id DESC LIMIT 1",
                (task_id, f"调用 {tool_name}%"),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id FROM task_steps WHERE task_id=? AND status='in_progress' ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
    finally:
        conn.close()
    if row is not None:
        update_step(workspace, int(row[0]), status=status, verification=verification[:500])


def update_step(
    workspace: Path, step_id: int, *, status: str | None = None,
    detail: str | None = None, verification: str | None = None,
) -> None:
    sets: list[str] = ["updated_at=?"]
    vals: list[Any] = [_now()]
    if status is not None:
        sets.append("status=?")
        vals.append(status)
    if detail is not None:
        sets.append("detail=?")
        vals.append(detail[:1000])
    if verification is not None:
        sets.append("verification=?")
        vals.append(verification[:500])
    vals.append(step_id)
    conn = _connect(workspace)
    try:
        conn.execute(f"UPDATE task_steps SET {', '.join(sets)} WHERE id=?", vals)
        conn.commit()
    finally:
        conn.close()


def add_artifact(workspace: Path, task_id: str, *, kind: str = "", path: str = "", summary: str = "", now: int | None = None) -> int:
    at = _now(now)
    conn = _connect(workspace)
    try:
        cur = conn.execute(
            "INSERT INTO task_artifacts (task_id, kind, path, summary, created_at) VALUES (?,?,?,?,?)",
            (task_id, kind[:40], path[:500], summary[:500], at),
        )
        conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (at, task_id))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def add_decision(workspace: Path, task_id: str, *, decision: str, reason: str = "", now: int | None = None) -> int:
    at = _now(now)
    conn = _connect(workspace)
    try:
        cur = conn.execute(
            "INSERT INTO task_decisions (task_id, decision, reason, created_at) VALUES (?,?,?,?)",
            (task_id, decision[:500], reason[:500], at),
        )
        conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (at, task_id))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def add_attempt(workspace: Path, task_id: str, *, attempt: str, result: str = "", error: str = "", now: int | None = None) -> int:
    at = _now(now)
    conn = _connect(workspace)
    try:
        cur = conn.execute(
            "INSERT INTO task_attempts (task_id, attempt, result, error, created_at) VALUES (?,?,?,?,?)",
            (task_id, attempt[:500], result[:500], error[:500], at),
        )
        conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (at, task_id))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def add_lesson(workspace: Path, task_id: str, *, lesson: str, confirmed: bool = False, now: int | None = None) -> int:
    at = _now(now)
    conn = _connect(workspace)
    try:
        cur = conn.execute(
            "INSERT INTO task_lessons (task_id, lesson, confirmed, created_at) VALUES (?,?,?,?)",
            (task_id, lesson[:500], 1 if confirmed else 0, at),
        )
        conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (at, task_id))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def task_snapshot(workspace: Path, task_id: str) -> dict[str, Any] | None:
    task = get_task(workspace, task_id)
    if task is None:
        return None
    conn = _connect(workspace)
    try:
        task["steps"] = [dict(r) for r in conn.execute("SELECT * FROM task_steps WHERE task_id=? ORDER BY seq, id", (task_id,))]
        task["artifacts"] = [dict(r) for r in conn.execute("SELECT * FROM task_artifacts WHERE task_id=? ORDER BY id", (task_id,))]
        task["decisions"] = [dict(r) for r in conn.execute("SELECT * FROM task_decisions WHERE task_id=? ORDER BY id", (task_id,))]
        task["attempts"] = [dict(r) for r in conn.execute("SELECT * FROM task_attempts WHERE task_id=? ORDER BY id", (task_id,))]
        task["lessons"] = [dict(r) for r in conn.execute("SELECT * FROM task_lessons WHERE task_id=? ORDER BY id", (task_id,))]
    finally:
        conn.close()
    return task


def task_context(
    workspace: Path,
    session_id: str,
    *,
    project_id: str | None = None,
    max_chars: int = 1200,
) -> str:
    """给提示词的精简任务状态摘要；无活跃任务返回空串。"""
    task = get_active_task(workspace, session_id, project_id=project_id)
    if task is None:
        return ""
    snap = task_snapshot(workspace, task["id"]) or task
    lines = [f"任务：{snap.get('title') or ''}"]
    if snap.get("project_id"):
        lines.append(f"项目：{snap['project_id']}")
    if snap.get("goal"):
        lines.append(f"目标：{snap['goal']}")
    acc = snap.get("acceptance") or []
    if acc:
        lines.append("验收：" + "；".join(str(x) for x in acc[:5]))
    lines.append(f"状态：{snap.get('status')}｜路线：{snap.get('route')}")
    steps = snap.get("steps") or []
    if steps:
        lines.append("步骤：" + "；".join(f"{s.get('title')}[{s.get('status')}]" for s in steps[:6]))
    arts = snap.get("artifacts") or []
    if arts:
        lines.append("产物：" + "；".join(str(a.get("path") or a.get("summary") or "")[:80] for a in arts[-5:]))
    decisions = snap.get("decisions") or []
    if decisions:
        lines.append("最近决策：" + "；".join(str(d.get("decision") or "")[:80] for d in decisions[-3:]))
    attempts = snap.get("attempts") or []
    failed = [a for a in attempts if a.get("error")]
    if failed:
        lines.append("最近失败：" + "；".join(str(a.get("attempt") or "")[:40] + "：" + str(a.get("error") or "")[:80] for a in failed[-2:]))
    if snap.get("next_step"):
        lines.append("下一步：" + str(snap["next_step"]))
    text = "\n".join(lines)
    return text[:max_chars]


def search_tasks(
    workspace: Path,
    query: str,
    *,
    limit: int = 5,
    project_id: str | None = None,
) -> list[dict[str, Any]]:
    q = str(query or "").strip()
    if not q:
        return []
    conn = _connect(workspace)
    try:
        if project_id is not None:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE (title LIKE ? OR goal LIKE ?) AND project_id=? "
                "ORDER BY updated_at DESC LIMIT ?",
                (f"%{q}%", f"%{q}%", str(project_id).strip(), max(1, limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE title LIKE ? OR goal LIKE ? ORDER BY updated_at DESC LIMIT ?",
                (f"%{q}%", f"%{q}%", max(1, limit)),
            ).fetchall()
        return [_row_to_dict(r) for r in rows if r is not None]
    finally:
        conn.close()


_STEP_TOOLS = {"write_file", "edit_file", "bash", "shell", "execute_cmd", "apply_patch", "multi_edit"}
_VERIFY_TOOLS = {"bash", "shell", "execute_cmd", "terminal", "run_tests", "pytest"}


def observe_harness_event(
    workspace: Path,
    session_id: str,
    event_type: str,
    payload: Any,
    *,
    project_id: str | None = None,
) -> None:
    """把 harness 的关键事件自动写入当前项目活跃任务账本（失败不阻断主流程）。"""
    if workspace is None or not session_id:
        return
    try:
        task = get_active_task(workspace, session_id, project_id=project_id)
    except Exception:  # noqa: BLE001 - ledger failures must never break the event stream
        return
    if task is None:
        return
    tid = task["id"]
    data = payload if isinstance(payload, dict) else {}
    et = str(event_type or data.get("event_type") or "")
    now = _now()
    try:
        if et == "chat.tool_call":
            info = data.get("tool_call") if isinstance(data.get("tool_call"), dict) else data
            name = str(info.get("name") or info.get("tool_name") or "")[:60]
            if not name:
                return
            if name in _STEP_TOOLS:
                args = info.get("arguments") or info.get("args") or ""
                if not isinstance(args, str):
                    args = json.dumps(args, ensure_ascii=False)[:300]
                add_step(workspace, tid, f"调用 {name}", status="in_progress", detail=str(args)[:300], now=now)
        elif et == "chat.tool_result":
            name = str(data.get("tool_name") or data.get("name") or "")[:60]
            err = data.get("error")
            failed = bool(err) or data.get("is_error") is True or data.get("success") is False or data.get("status") in {"error", "failed"}
            result = str(data.get("result") or data.get("summary") or "")[:300]
            finish_latest_step(
                workspace, tid, status="failed" if failed else "done",
                verification=(str(err or result)[:200]), tool_name=name, now=now,
            )
            if failed:
                add_attempt(workspace, tid, attempt=f"工具 {name or 'unknown'} 失败", error=str(err or result)[:300], now=now)
            elif name in _VERIFY_TOOLS and result:
                add_artifact(workspace, tid, kind="verification", summary=result[:250], now=now)
        elif et in {"chat.error", "runtime.error"}:
            add_attempt(workspace, tid, attempt="对话执行错误", error=str(data.get("error") or data.get("message") or "")[:300], now=now)
            update_task(workspace, tid, status="blocked", now=now)
        elif et == "chat.final":
            content = str(data.get("content") or "").strip()
            if content:
                add_artifact(workspace, tid, kind="reply", summary=content[:200], now=now)
    except Exception:
        return


def confirm_lesson(workspace: Path, task_id: str, lesson_id: int, *, now: int | None = None) -> int:
    """确认一条教训并幂等晋升到 memory.db；返回本次新写入 memory.db 的条数。"""
    conn = _connect(workspace)
    try:
        conn.execute(
            "UPDATE task_lessons SET confirmed=1 WHERE id=? AND task_id=?",
            (int(lesson_id), task_id),
        )
        conn.commit()
    finally:
        conn.close()
    return promote_confirmed_lessons(workspace, task_id, now=now)


def promote_confirmed_lessons(workspace: Path, task_id: str, *, now: int | None = None) -> int:
    """把确认过的 task_lessons 写入 memory.db（kind=episode, source_ref=task_ledger:*）。

    不绕开 memory.db 来源追溯：source_quote=教训原文，raw_json 记录 task_id；幂等插入。
    """
    mem_path = workspace / "memory" / "memory.db"
    if not mem_path.exists():
        return 0
    snap = task_snapshot(workspace, task_id)
    if not snap:
        return 0
    at = _now(now)
    conn = sqlite3.connect(str(mem_path), timeout=10)
    try:
        written = 0
        for row in snap.get("lessons") or []:
            if not int(row.get("confirmed") or 0):
                continue
            lesson = str(row.get("lesson") or "").strip()
            if len(lesson) < 2:
                continue
            uid = hashlib.sha1(f"task-lesson:{task_id}:{lesson}".encode("utf-8")).hexdigest()[:32]
            raw = json.dumps({"task_id": task_id, "lesson_id": row.get("id")}, ensure_ascii=False)
            try:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO memories "
                    "(id, kind, text, source_type, source_quote, scope, created_at, updated_at, expires_at, "
                    "confidence, superseded_by, embedding, session_id, source_ref, raw_json, last_accessed_at, "
                    "deleted_at, is_redline) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        uid, "episode", lesson[:2000], "system_injected", lesson[:500], "user",
                        at, at, None, 0.8, None, None, str(snap.get("session_id") or ""),
                        f"task_ledger:{task_id}", raw, None, None, 0,
                    ),
                )
                if cur.rowcount > 0:
                    written += 1
            except sqlite3.OperationalError:
                continue
        conn.commit()
        return written
    finally:
        conn.close()


__all__ = [
    "ledger_path", "create_task", "get_task", "get_active_task", "update_task",
    "upsert_task_for_turn", "add_step", "update_step", "finish_latest_step",
    "add_artifact", "add_decision", "add_attempt", "add_lesson", "task_snapshot",
    "task_context", "search_tasks", "observe_harness_event", "confirm_lesson",
    "promote_confirmed_lessons",
]
