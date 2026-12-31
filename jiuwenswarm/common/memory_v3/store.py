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
import re
import sqlite3
import time
import uuid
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

_LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_entries (
    entry_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL DEFAULT '__default__',
    scope TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    source_scope TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    version INTEGER NOT NULL DEFAULT 1,
    supersedes TEXT NOT NULL DEFAULT '',
    superseded_by TEXT NOT NULL DEFAULT '',
    expires_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_ledger_scope_status
    ON ledger_entries(scope, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_ledger_scope_kind ON ledger_entries(scope, kind);
CREATE TABLE IF NOT EXISTS forgotten_entries (
    tombstone_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    text TEXT NOT NULL,
    text_norm TEXT NOT NULL,
    source_entry_id TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_forgotten_scope ON forgotten_entries(scope, created_at DESC);
CREATE TABLE IF NOT EXISTS governance_events (
    event_id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    entry_id TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    caller_scope TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_governance_created ON governance_events(created_at DESC);
CREATE TABLE IF NOT EXISTS recall_events (
    recall_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    caller_scope TEXT NOT NULL DEFAULT '',
    requested_scope TEXT NOT NULL DEFAULT '',
    effective_scopes_json TEXT NOT NULL DEFAULT '[]',
    query TEXT NOT NULL DEFAULT '',
    hits INTEGER NOT NULL DEFAULT 0,
    capsule_cards INTEGER NOT NULL DEFAULT 0,
    escalated INTEGER NOT NULL DEFAULT 0,
    denied_reason TEXT NOT NULL DEFAULT '',
    l4_hits INTEGER NOT NULL DEFAULT 0,
    legacy_hits INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recall_events_created ON recall_events(created_at DESC);
CREATE TABLE IF NOT EXISTS transcript_entries (
    entry_id TEXT PRIMARY KEY,
    line_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    ts REAL NOT NULL DEFAULT 0,
    role TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transcript_line_ts ON transcript_entries(line_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_transcript_session ON transcript_entries(session_id);
CREATE TABLE IF NOT EXISTS transcript_sync_state (
    session_id TEXT PRIMARY KEY,
    path TEXT NOT NULL DEFAULT '',
    ino INTEGER NOT NULL DEFAULT 0,
    offset INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
"""


def _lines_conn():
    return _open(v3_paths.lines_db_path(), _LINES_SCHEMA)


def _capsules_conn():
    return _open(v3_paths.capsules_db_path(), _CAPSULES_SCHEMA)


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """Additive migration for databases created by an older schema version."""
    try:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    except Exception:
        return
    for name, decl in columns.items():
        if name in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        except Exception:
            pass


@contextmanager
def _ledger_conn() -> Iterator[sqlite3.Connection]:
    with _open(v3_paths.ledger_db_path(), _LEDGER_SCHEMA) as conn:
        _ensure_columns(conn, "recall_events", {
            "l4_hits": "INTEGER NOT NULL DEFAULT 0",
            "legacy_hits": "INTEGER NOT NULL DEFAULT 0",
        })
        _ensure_columns(conn, "ledger_entries", {
            "superseded_by": "TEXT NOT NULL DEFAULT ''",
            "expires_at": "REAL",
        })
        yield conn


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


def list_all_active_capsules() -> list[dict[str, Any]]:
    """All active capsule pointer records across lines (for companion card recall)."""
    with _capsules_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM capsules WHERE status = 'active' ORDER BY created_at DESC"
        ).fetchall()
    return [_row_to_capsule(r) for r in rows if r is not None]


# ── ledger.sqlite3 (Phase 2: scoped L2/L3 ledger + recall audit) ─────────────

def _require_scope(scope: Any) -> str:
    value = str(scope or "").strip()
    if not value:
        # Defense #2: every ledger read/write must name its scope explicitly.
        raise ValueError("scope is required")
    return value


def _row_to_ledger_entry(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = {key: row[key] for key in row.keys()}
    try:
        out["meta"] = json.loads(out.get("meta_json") or "{}")
    except Exception:
        out["meta"] = {}
    return out


def insert_ledger_entry(
    *,
    scope: str,
    kind: str,
    text: str,
    entry_id: str = "",
    owner: str = "__default__",
    source: str = "",
    source_scope: str = "",
    status: str = "active",
    version: int = 1,
    supersedes: str = "",
    superseded_by: str = "",
    expires_at: float | None = None,
    meta: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    scope_value = _require_scope(scope)
    ts = _now(now)
    eid = str(entry_id or f"led_{uuid.uuid4().hex[:12]}")
    with _ledger_conn() as conn:
        conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_id, owner, scope, kind, text, source, source_scope,
                status, version, supersedes, superseded_by, expires_at,
                created_at, updated_at, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                eid, str(owner), scope_value, str(kind), str(text), str(source),
                str(source_scope), str(status), int(version), str(supersedes),
                str(superseded_by), (float(expires_at) if expires_at is not None else None),
                ts, ts, json.dumps(meta or {}, ensure_ascii=False),
            ),
        )
    row = get_ledger_entry(eid)
    assert row is not None
    return row


def get_ledger_entry(entry_id: str) -> dict[str, Any] | None:
    with _ledger_conn() as conn:
        row = conn.execute(
            "SELECT * FROM ledger_entries WHERE entry_id = ?", (str(entry_id),)
        ).fetchone()
    return _row_to_ledger_entry(row)


def find_active_ledger_entry(scope: str, kind: str, text: str) -> dict[str, Any] | None:
    scope_value = _require_scope(scope)
    with _ledger_conn() as conn:
        row = conn.execute(
            "SELECT * FROM ledger_entries WHERE scope = ? AND kind = ? AND text = ? "
            "AND status = 'active' ORDER BY updated_at DESC LIMIT 1",
            (scope_value, str(kind), str(text)),
        ).fetchone()
    return _row_to_ledger_entry(row)


def _query_score(query: str, haystack: str) -> int:
    """Loose lexical score: exact terms score 3, CJK bigrams score 1 each.

    ASCII/alnum tokens must match exactly (substring): bigram fallback applies
    only to CJK runs, otherwise e.g. ``SECONDROUND22`` would match every text
    containing the shared ``round`` bigrams.
    """
    tokens = re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+", str(query or "").casefold())
    if not tokens:
        return 0
    score = 0
    for token in tokens:
        if token in haystack:
            score += 3
            continue
        if len(token) >= 2 and all("\u4e00" <= ch <= "\u9fff" for ch in token):
            for i in range(len(token) - 1):
                bigram = token[i : i + 2]
                if bigram in haystack:
                    score += 1
    return score


def list_ledger_entries(
    scope: str,
    *,
    kinds: list[str] | tuple[str, ...] | None = None,
    query: str = "",
    status: str | None = "active",
    limit: int = 50,
    now: float | None = None,
    include_expired: bool = False,
) -> list[dict[str, Any]]:
    """List ledger entries for one scope; ``query`` is matched loosely in Python.

    ``scope`` is mandatory (fail-closed); there is no "all scopes" query.
    Phase 5: ``state`` entries carry ``expires_at``; when ``now`` is given,
    expired rows are excluded unless ``include_expired=True``.
    """
    scope_value = _require_scope(scope)
    sql = "SELECT * FROM ledger_entries WHERE scope = ?"
    params: list[Any] = [scope_value]
    if status is not None:
        sql += " AND status = ?"
        params.append(str(status))
    sql += " ORDER BY updated_at DESC, entry_id"
    with _ledger_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    entries = [_row_to_ledger_entry(r) for r in rows if r is not None]
    if now is not None and not include_expired:
        ts = float(now)
        entries = [
            e for e in entries
            if e.get("expires_at") is None or float(e.get("expires_at") or 0.0) > ts
        ]
    if kinds:
        allowed = {str(k) for k in kinds}
        entries = [e for e in entries if str(e.get("kind")) in allowed]
    if str(query or "").strip():
        scored: list[tuple[int, dict[str, Any]]] = []
        for entry in entries:
            haystack = f"{entry.get('kind', '')} {entry.get('text', '')}".casefold()
            score = _query_score(query, haystack)
            if score > 0:
                scored.append((score, entry))
        scored.sort(key=lambda item: (-item[0], -float(item[1].get("updated_at") or 0.0)))
        entries = [entry for _, entry in scored]
    return entries[: max(0, int(limit))]


def mark_ledger_entry_status(entry_id: str, status: str, *, now: float | None = None) -> dict[str, Any] | None:
    ts = _now(now)
    with _ledger_conn() as conn:
        conn.execute(
            "UPDATE ledger_entries SET status = ?, updated_at = ? WHERE entry_id = ?",
            (str(status), ts, str(entry_id)),
        )
    return get_ledger_entry(entry_id)


_LEDGER_UPDATABLE = (
    "kind", "text", "status", "version", "supersedes", "superseded_by",
    "expires_at", "meta_json",
)


def update_ledger_entry(
    entry_id: str, *, now: float | None = None, **fields: Any,
) -> dict[str, Any] | None:
    """Update whitelisted ledger fields (Phase 5 governance + maintenance)."""
    ts = _now(now)
    sets: list[str] = []
    params: list[Any] = []
    for key, value in fields.items():
        if key not in _LEDGER_UPDATABLE:
            continue
        if key == "meta_json" and not isinstance(value, str):
            value = json.dumps(value or {}, ensure_ascii=False)
        sets.append(f"{key} = ?")
        params.append(value)
    if not sets:
        return get_ledger_entry(entry_id)
    sets.append("updated_at = ?")
    params.append(ts)
    params.append(str(entry_id))
    with _ledger_conn() as conn:
        conn.execute(
            f"UPDATE ledger_entries SET {', '.join(sets)} WHERE entry_id = ?",
            params,
        )
    return get_ledger_entry(entry_id)


def delete_ledger_entry(entry_id: str) -> bool:
    with _ledger_conn() as conn:
        cur = conn.execute("DELETE FROM ledger_entries WHERE entry_id = ?", (str(entry_id),))
        return cur.rowcount > 0


def count_ledger_entries(scope: str, *, status: str | None = "active") -> int:
    scope_value = _require_scope(scope)
    sql = "SELECT COUNT(*) FROM ledger_entries WHERE scope = ?"
    params: list[Any] = [scope_value]
    if status is not None:
        sql += " AND status = ?"
        params.append(str(status))
    with _ledger_conn() as conn:
        row = conn.execute(sql, params).fetchone()
    return int(row[0]) if row else 0


# ── Phase 5: forget tombstones + governance audit ────────────────────────────

def add_tombstone(
    scope: str, text: str, text_norm: str, *,
    source_entry_id: str = "", reason: str = "", now: float | None = None,
) -> dict[str, Any]:
    scope_value = _require_scope(scope)
    tid = f"fg_{uuid.uuid4().hex[:12]}"
    ts = _now(now)
    with _ledger_conn() as conn:
        conn.execute(
            "INSERT INTO forgotten_entries (tombstone_id, scope, text, text_norm, "
            "source_entry_id, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tid, scope_value, str(text), str(text_norm), str(source_entry_id), str(reason), ts),
        )
    return {
        "tombstone_id": tid, "scope": scope_value, "text": str(text),
        "text_norm": str(text_norm), "source_entry_id": str(source_entry_id),
        "reason": str(reason), "created_at": ts,
    }


def list_tombstones(scope: str, *, limit: int = 200) -> list[dict[str, Any]]:
    scope_value = _require_scope(scope)
    with _ledger_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM forgotten_entries WHERE scope = ? ORDER BY created_at DESC LIMIT ?",
            (scope_value, int(limit)),
        ).fetchall()
    return [{key: row[key] for key in row.keys()} for row in rows]


def log_governance_event(
    *,
    action: str,
    entry_id: str = "",
    scope: str = "",
    caller_scope: str = "",
    ok: bool = False,
    detail: str = "",
    now: float | None = None,
) -> str:
    eid = f"gov_{uuid.uuid4().hex[:12]}"
    with _ledger_conn() as conn:
        conn.execute(
            "INSERT INTO governance_events (event_id, action, entry_id, scope, "
            "caller_scope, ok, detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                eid, str(action), str(entry_id), str(scope), str(caller_scope),
                1 if ok else 0, str(detail)[:500], _now(now),
            ),
        )
    return eid


def list_governance_events(limit: int = 20) -> list[dict[str, Any]]:
    with _ledger_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM governance_events ORDER BY created_at DESC, event_id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = {key: row[key] for key in row.keys()}
        item["ok"] = bool(item.get("ok"))
        out.append(item)
    return out


def update_capsule_pointers(capsule_id: str, pointers: list[Any]) -> dict[str, Any] | None:
    """Rewrite one capsule's pointers (used when a forgotten entry is purged)."""
    items = list(pointers or [])
    pointers_count = len(items)
    decisions_count = sum(
        1 for p in items
        if isinstance(p, dict) and str(p.get("kind") or "").strip().lower() == "decision"
    )
    with _capsules_conn() as conn:
        conn.execute(
            "UPDATE capsules SET pointers_json = ?, pointers_count = ?, decisions_count = ? "
            "WHERE capsule_id = ?",
            (
                json.dumps(items, ensure_ascii=False), pointers_count, decisions_count,
                str(capsule_id),
            ),
        )
    return get_capsule(capsule_id)


def log_recall_event(
    *,
    session_id: str = "",
    caller_scope: str = "",
    requested_scope: str = "",
    effective_scopes: list[str] | None = None,
    query: str = "",
    hits: int = 0,
    capsule_cards: int = 0,
    escalated: bool = False,
    denied_reason: str = "",
    l4_hits: int = 0,
    legacy_hits: int = 0,
    recall_id: str = "",
    now: float | None = None,
) -> str:
    rid = str(recall_id or f"rec_{uuid.uuid4().hex[:12]}")
    with _ledger_conn() as conn:
        conn.execute(
            """
            INSERT INTO recall_events (
                recall_id, session_id, caller_scope, requested_scope,
                effective_scopes_json, query, hits, capsule_cards,
                escalated, denied_reason, l4_hits, legacy_hits, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rid, str(session_id), str(caller_scope), str(requested_scope),
                json.dumps(list(effective_scopes or []), ensure_ascii=False),
                str(query or "")[:500], int(hits), int(capsule_cards),
                1 if escalated else 0, str(denied_reason),
                int(l4_hits), int(legacy_hits), _now(now),
            ),
        )
    return rid


def list_recall_events(limit: int = 20) -> list[dict[str, Any]]:
    with _ledger_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM recall_events ORDER BY created_at DESC, recall_id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = {key: row[key] for key in row.keys()}
        try:
            item["effective_scopes"] = json.loads(item.get("effective_scopes_json") or "[]")
        except Exception:
            item["effective_scopes"] = []
        item["escalated"] = bool(item.get("escalated"))
        out.append(item)
    return out


# ── transcript_entries (Phase 3: L4 old-round index) ─────────────────────────

def replace_transcript_entries(
    line_id: str, session_id: str, entries: list[dict[str, Any]], *, now: float | None = None,
) -> int:
    """Replace one session's indexed transcript rows (bounded, rebuildable)."""
    ts = _now(now)
    rows = []
    for item in entries:
        text = " ".join(str(item.get("text") or "").split())
        if not text:
            continue
        rows.append((
            str(item["entry_id"]), str(line_id), str(session_id),
            float(item.get("ts") or 0.0), str(item.get("role") or ""),
            text[:1500], ts,
        ))
    with _ledger_conn() as conn:
        conn.execute("DELETE FROM transcript_entries WHERE session_id = ?", (str(session_id),))
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO transcript_entries "
                "(entry_id, line_id, session_id, ts, role, text, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
    return len(rows)


def delete_transcript_session(session_id: str) -> None:
    with _ledger_conn() as conn:
        conn.execute("DELETE FROM transcript_entries WHERE session_id = ?", (str(session_id),))


def get_transcript_sync_state(session_id: str) -> dict[str, Any] | None:
    with _ledger_conn() as conn:
        row = conn.execute(
            "SELECT session_id, path, ino, offset, updated_at FROM transcript_sync_state WHERE session_id = ?",
            (str(session_id),),
        ).fetchone()
    return {key: row[key] for key in row.keys()} if row is not None else None


def set_transcript_sync_state(
    session_id: str, *, path: str, ino: int, offset: int, now: float | None = None,
) -> None:
    ts = _now(now)
    with _ledger_conn() as conn:
        conn.execute(
            """
            INSERT INTO transcript_sync_state (session_id, path, ino, offset, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                path = excluded.path, ino = excluded.ino,
                offset = excluded.offset, updated_at = excluded.updated_at
            """,
            (str(session_id), str(path), int(ino), int(offset), ts),
        )


def count_transcript_entries(line_id: str) -> int:
    with _ledger_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM transcript_entries WHERE line_id = ?", (str(line_id),),
        ).fetchone()
    return int(row[0] or 0) if row else 0


def search_transcript_entries(
    line_id: str, query: str, *, limit: int = 5,
) -> list[dict[str, Any]]:
    """L4 lexical search over a line's indexed old rounds (own line only)."""
    q = str(query or "").strip()
    if not q or not str(line_id or "").strip():
        return []
    with _ledger_conn() as conn:
        rows = conn.execute(
            "SELECT entry_id, session_id, ts, role, text FROM transcript_entries WHERE line_id = ?",
            (str(line_id),),
        ).fetchall()
    scored: list[tuple[int, float, dict[str, Any]]] = []
    for row in rows:
        item = {key: row[key] for key in row.keys()}
        score = _query_score(q, str(item.get("text") or "").casefold())
        if score > 0:
            scored.append((score, float(item.get("ts") or 0.0), item))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    out: list[dict[str, Any]] = []
    for score, _ts, item in scored[: max(0, int(limit))]:
        out.append({
            "scope": f"project:{line_id}",
            "layer": "l4",
            "session_id": item["session_id"],
            "role": item["role"],
            "ts": item["ts"],
            "text": item["text"],
            "score": score,
            "source": "l4_transcript",
        })
    return out


def append_transcript_entries(
    line_id: str, session_id: str, entries: list[dict[str, Any]], *, now: float | None = None,
) -> int:
    """Append newly indexed transcript rows for one session (incremental sync)."""
    ts = _now(now)
    rows = []
    for item in entries:
        text = " ".join(str(item.get("text") or "").split())
        if not text:
            continue
        rows.append((
            str(item["entry_id"]), str(line_id), str(session_id),
            float(item.get("ts") or 0.0), str(item.get("role") or ""),
            text[:1500], ts,
        ))
    if not rows:
        return 0
    with _ledger_conn() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO transcript_entries "
            "(entry_id, line_id, session_id, ts, role, text, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    return len(rows)
