# coding: utf-8
"""SQLite storage for memory_v3 Phase 1.

Two physically separate databases under ``<profile>/memory_v3/``:

* ``lines.sqlite3``    — line registry, session→line bindings, wake log
* ``capsules.sqlite3`` — capsule pointer index (sleep-time records)

Writes are short synchronous SQLite transactions on WAL; callers on async
paths run them inline only for tiny statements, and capsule generation (which
may call an LLM) is awaited/scheduled separately by the service layer.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator

from . import paths as v3_paths


def _now(now: float | None = None) -> float:
    return float(now if now is not None else time.time())


@contextmanager
def _open(db_path: Any, schema: str) -> Iterator[sqlite3.Connection]:
    path = str(db_path)
    import os

    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(schema)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_LINES_SCHEMA = """
CREATE TABLE IF NOT EXISTS lines (
    line_id TEXT PRIMARY KEY,
    line_kind TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '__default__',
    project_id TEXT NOT NULL DEFAULT '',
    project_dir TEXT NOT NULL DEFAULT '',
    project_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    current_session_id TEXT NOT NULL DEFAULT '',
    capsule_rev INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_active_at REAL NOT NULL,
    sleep_at REAL,
    sleep_reason TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS session_bindings (
    session_id TEXT PRIMARY KEY,
    line_id TEXT NOT NULL,
    bound_at REAL NOT NULL,
    last_seen_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_session_bindings_line ON session_bindings(line_id);
CREATE TABLE IF NOT EXISTS wakeups (
    wake_id INTEGER PRIMARY KEY AUTOINCREMENT,
    line_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    capsule_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wakeups_line ON wakeups(line_id, created_at);
"""

_CAPSULES_SCHEMA = """
CREATE TABLE IF NOT EXISTS capsules (
    capsule_id TEXT PRIMARY KEY,
    line_id TEXT NOT NULL,
    rev INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    title TEXT NOT NULL DEFAULT '',
    one_liner TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    entities_json TEXT NOT NULL DEFAULT '[]',
    open_threads_json TEXT NOT NULL DEFAULT '[]',
    pointers_json TEXT NOT NULL DEFAULT '[]',
    resume_hint TEXT NOT NULL DEFAULT '',
    decisions_count INTEGER NOT NULL DEFAULT 0,
    pointers_count INTEGER NOT NULL DEFAULT 0,
    source_session_ids_json TEXT NOT NULL DEFAULT '[]',
    agent_version TEXT NOT NULL DEFAULT '',
    loop_version TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    superseded_by TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_capsules_line_rev ON capsules(line_id, rev DESC);
"""


def _lines_conn():
    return _open(v3_paths.lines_db_path(), _LINES_SCHEMA)


def _capsules_conn():
    return _open(v3_paths.capsules_db_path(), _CAPSULES_SCHEMA)


def _row_to_line(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = {key: row[key] for key in row.keys()}
    try:
        out["meta"] = json.loads(out.get("meta_json") or "{}")
    except Exception:
        out["meta"] = {}
    return out


# ── lines.sqlite3 ────────────────────────────────────────────────────────────

def get_line(line_id: str) -> dict[str, Any] | None:
    with _lines_conn() as conn:
        row = conn.execute("SELECT * FROM lines WHERE line_id = ?", (str(line_id),)).fetchone()
    return _row_to_line(row)


def list_lines() -> list[dict[str, Any]]:
    with _lines_conn() as conn:
        rows = conn.execute("SELECT * FROM lines ORDER BY line_kind, last_active_at DESC, line_id").fetchall()
    return [_row_to_line(r) for r in rows if r is not None]


def insert_line(
    *,
    line_id: str,
    line_kind: str,
    project_id: str = "",
    project_dir: str = "",
    project_name: str = "",
    title: str = "",
    status: str = "active",
    owner: str = "__default__",
    now: float | None = None,
) -> dict[str, Any]:
    ts = _now(now)
    with _lines_conn() as conn:
        conn.execute(
            """
            INSERT INTO lines (
                line_id, line_kind, owner, project_id, project_dir, project_name, title,
                status, created_at, updated_at, last_active_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (line_id, line_kind, owner, project_id, project_dir, project_name,
             title or project_name, status, ts, ts, ts),
        )
    row = get_line(line_id)
    assert row is not None
    return row


def update_line(line_id: str, *, now: float | None = None, **fields: Any) -> dict[str, Any] | None:
    """Update whitelisted columns of a line row."""
    allowed = {
        "project_dir", "project_name", "title", "status", "current_session_id",
        "capsule_rev", "last_active_at", "sleep_at", "sleep_reason", "meta_json",
        "updated_at",
    }
    clean = {k: v for k, v in fields.items() if k in allowed}
    clean["updated_at"] = _now(now)
    if not clean:
        return get_line(line_id)
    assignments = ", ".join(f"{k} = ?" for k in clean)
    values = list(clean.values()) + [str(line_id)]
    with _lines_conn() as conn:
        conn.execute(f"UPDATE lines SET {assignments} WHERE line_id = ?", values)
    return get_line(line_id)


def touch_line(line_id: str, *, now: float | None = None) -> None:
    ts = _now(now)
    with _lines_conn() as conn:
        conn.execute(
            "UPDATE lines SET last_active_at = ?, updated_at = ? WHERE line_id = ?",
            (ts, ts, str(line_id)),
        )


def bind_session(session_id: str, line_id: str, *, now: float | None = None) -> dict[str, Any]:
    ts = _now(now)
    with _lines_conn() as conn:
        existing = conn.execute(
            "SELECT line_id, bound_at FROM session_bindings WHERE session_id = ?",
            (str(session_id),),
        ).fetchone()
        bound_at = existing["bound_at"] if existing is not None and existing["line_id"] == line_id else ts
        conn.execute(
            """
            INSERT INTO session_bindings (session_id, line_id, bound_at, last_seen_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                line_id = excluded.line_id,
                bound_at = excluded.bound_at,
                last_seen_at = excluded.last_seen_at
            """,
            (str(session_id), str(line_id), bound_at, ts),
        )
        conn.execute(
            "UPDATE lines SET current_session_id = ?, last_active_at = ?, updated_at = ? WHERE line_id = ?",
            (str(session_id), ts, ts, str(line_id)),
        )
    return {"session_id": str(session_id), "line_id": str(line_id), "bound_at": bound_at, "last_seen_at": ts}


def get_binding(session_id: str) -> dict[str, Any] | None:
    with _lines_conn() as conn:
        row = conn.execute(
            "SELECT session_id, line_id, bound_at, last_seen_at FROM session_bindings WHERE session_id = ?",
            (str(session_id),),
        ).fetchone()
    return {key: row[key] for key in row.keys()} if row is not None else None


def list_line_sessions(line_id: str) -> list[dict[str, Any]]:
    """Sessions bound to a line, most recently seen first."""
    with _lines_conn() as conn:
        rows = conn.execute(
            "SELECT session_id, line_id, bound_at, last_seen_at FROM session_bindings "
            "WHERE line_id = ? ORDER BY last_seen_at DESC, session_id",
            (str(line_id),),
        ).fetchall()
    return [{key: row[key] for key in row.keys()} for row in rows]


def insert_wakeup(line_id: str, session_id: str, capsule_id: str = "", *, now: float | None = None) -> None:
    with _lines_conn() as conn:
        conn.execute(
            "INSERT INTO wakeups (line_id, session_id, capsule_id, created_at) VALUES (?, ?, ?, ?)",
            (str(line_id), str(session_id), str(capsule_id or ""), _now(now)),
        )


def list_wakeups(line_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
    with _lines_conn() as conn:
        rows = conn.execute(
            "SELECT wake_id, line_id, session_id, capsule_id, created_at FROM wakeups "
            "WHERE line_id = ? ORDER BY created_at DESC, wake_id DESC LIMIT ?",
            (str(line_id), int(limit)),
        ).fetchall()
    return [{key: row[key] for key in row.keys()} for row in rows]


# ── capsules.sqlite3 ─────────────────────────────────────────────────────────

def _row_to_capsule(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = {key: row[key] for key in row.keys()}
    for key, default in (
        ("entities_json", "[]"), ("open_threads_json", "[]"),
        ("pointers_json", "[]"), ("source_session_ids_json", "[]"),
    ):
        try:
            out[key[:-5]] = json.loads(out.get(key) or default)
        except Exception:
            out[key[:-5]] = []
    return out


def insert_capsule(
    *,
    capsule_id: str,
    line_id: str,
    rev: int,
    title: str = "",
    one_liner: str = "",
    summary: str = "",
    entities: list[Any] | None = None,
    open_threads: list[Any] | None = None,
    pointers: list[Any] | None = None,
    resume_hint: str = "",
    decisions_count: int = 0,
    pointers_count: int = 0,
    source_session_ids: list[str] | None = None,
    agent_version: str = "",
    loop_version: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    ts = _now(now)
    with _capsules_conn() as conn:
        conn.execute(
            "UPDATE capsules SET status = 'superseded', superseded_by = ? "
            "WHERE line_id = ? AND status = 'active'",
            (capsule_id, str(line_id)),
        )
        conn.execute(
            """
            INSERT INTO capsules (
                capsule_id, line_id, rev, status, title, one_liner, summary,
                entities_json, open_threads_json, pointers_json, resume_hint,
                decisions_count, pointers_count, source_session_ids_json,
                agent_version, loop_version, created_at
            ) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                capsule_id, str(line_id), int(rev), title, one_liner, summary,
                json.dumps(entities or [], ensure_ascii=False),
                json.dumps(open_threads or [], ensure_ascii=False),
                json.dumps(pointers or [], ensure_ascii=False),
                resume_hint, int(decisions_count), int(pointers_count),
                json.dumps(source_session_ids or [], ensure_ascii=False),
                agent_version, loop_version, ts,
            ),
        )
    cap = get_capsule(capsule_id)
    assert cap is not None
    return cap


def get_capsule(capsule_id: str) -> dict[str, Any] | None:
    with _capsules_conn() as conn:
        row = conn.execute("SELECT * FROM capsules WHERE capsule_id = ?", (str(capsule_id),)).fetchone()
    return _row_to_capsule(row)


def get_active_capsule(line_id: str) -> dict[str, Any] | None:
    with _capsules_conn() as conn:
        row = conn.execute(
            "SELECT * FROM capsules WHERE line_id = ? AND status = 'active' ORDER BY rev DESC, created_at DESC LIMIT 1",
            (str(line_id),),
        ).fetchone()
    return _row_to_capsule(row)


def list_capsules(line_id: str) -> list[dict[str, Any]]:
    with _capsules_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM capsules WHERE line_id = ? ORDER BY rev DESC", (str(line_id),)
        ).fetchall()
    return [_row_to_capsule(r) for r in rows if r is not None]
