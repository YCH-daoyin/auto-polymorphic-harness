# coding: utf-8
"""Memory V3 Phase 3: L4 old-round transcript index (per project line).

Design baseline §三: a project line's recall covers
``scope=project:<line_id>`` L2 ledger **plus this line's L4 old rounds
(including the rounds already compacted out of the live context)**.

Implementation: each session bound to a line has an append-only
``history.jsonl``; this module incrementally indexes the semantic rounds
(user messages and assistant ``chat.final``) of the line's bound sessions
into ``transcript_entries`` (in ``ledger.sqlite3``), and searches them by
lexical score. It never reads another line's sessions because the candidate
sessions come from ``store.list_line_sessions(line_id)`` — the line's own
bindings (query-layer scope isolation, defense #2).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import store

_FIRST_SYNC_MAX_BYTES = 64 * 1024 * 1024
_SYNC_CHUNK_BYTES = 8 * 1024 * 1024
_MAX_SESSIONS_PER_LINE = 6
_MAX_MESSAGE_CHARS = 1200
_L4_SEARCH_LIMIT = 4


def _history_path(session_id: str) -> Path | None:
    try:
        from jiuwenswarm.server.runtime.session.session_history import get_read_history_path

        path = Path(get_read_history_path(session_id))
    except Exception:
        return None
    if not path.exists() or path.suffix.lower() != ".jsonl":
        return None
    return path


def _round_from_record(record: Any) -> dict[str, str] | None:
    """Same semantic filter as the wake reader: user + assistant chat.final only."""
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
    if len(text) > _MAX_MESSAGE_CHARS:
        text = text[:_MAX_MESSAGE_CHARS].rstrip() + "…"
    return {"role": out_role, "content": text}


def _index_bytes(session_id: str, raw: bytes, base_offset: int) -> list[dict[str, Any]]:
    """Parse complete jsonl lines from ``raw`` (bytes starting at base_offset)."""
    out: list[dict[str, Any]] = []
    pos = 0
    for line in raw.split(b"\n"):
        line_len = len(line) + 1  # include the trailing newline
        start = base_offset + pos
        pos += line_len
        if not line.strip():
            continue
        try:
            import json

            record = json.loads(line)
        except Exception:
            continue
        msg = _round_from_record(record)
        if msg is None:
            continue
        try:
            ts = float(record.get("timestamp") or record.get("created_at") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        out.append({
            "entry_id": f"{session_id}:{start}",
            "ts": ts,
            "role": msg["role"],
            "text": msg["content"],
        })
    return out


def sync_line_transcripts(
    line_id: str, *, max_sessions: int = _MAX_SESSIONS_PER_LINE,
) -> dict[str, int]:
    """Incrementally index the bound sessions' histories for one line."""
    lid = str(line_id or "").strip()
    stats = {"sessions": 0, "indexed": 0, "rebuilt": 0, "skipped": 0}
    if not lid:
        return stats
    try:
        bindings = store.list_line_sessions(lid)[: max(1, int(max_sessions))]
    except Exception:
        return stats
    for binding in bindings:
        sid = str(binding.get("session_id") or "").strip()
        if not sid:
            continue
        path = _history_path(sid)
        stats["sessions"] += 1
        if path is None:
            stats["skipped"] += 1
            continue
        try:
            stat = path.stat()
        except OSError:
            stats["skipped"] += 1
            continue
        ino = int(getattr(stat, "st_ino", 0) or 0)
        size = int(stat.st_size or 0)
        state = store.get_transcript_sync_state(sid)
        rebuild = (
            state is None
            or int(state.get("ino") or 0) != ino
            or str(state.get("path") or "") != str(path)
            or int(state.get("offset") or 0) > size
        )
        if rebuild:
            start = max(0, size - _FIRST_SYNC_MAX_BYTES)
        else:
            start = int(state.get("offset") or 0)
        if start >= size:
            stats["skipped"] += 1
            continue
        # Rebuild reads the bounded window in one call (one-time cost); an
        # incremental sync reads at most one chunk per call so per-turn latency
        # stays small. Only complete lines are consumed: a trailing partial
        # line is left for the next sync (offset points at its start).
        budget = _FIRST_SYNC_MAX_BYTES if rebuild else _SYNC_CHUNK_BYTES
        raw_offset = start
        entries: list[dict[str, Any]] = []
        try:
            with open(path, "rb") as fh:
                while raw_offset < size and (raw_offset - start) < budget:
                    read_len = min(_SYNC_CHUNK_BYTES, size - raw_offset)
                    fh.seek(raw_offset)
                    raw = fh.read(read_len)
                    last_nl = raw.rfind(b"\n")
                    if last_nl < 0:
                        break
                    complete = raw[: last_nl + 1]
                    entries.extend(_index_bytes(sid, complete, raw_offset))
                    raw_offset += len(complete)
                    if len(complete) < read_len:
                        break  # buffer ended mid-line; continue next call
        except OSError:
            stats["skipped"] += 1
            continue
        if raw_offset == start:
            stats["skipped"] += 1
            continue
        if rebuild:
            # Full reindex: drop previous rows for this session, then write.
            store.delete_transcript_session(sid)
            stats["rebuilt"] += 1
        if entries:
            store.append_transcript_entries(lid, sid, entries)
        stats["indexed"] += len(entries)
        store.set_transcript_sync_state(sid, path=str(path), ino=ino, offset=raw_offset)
    return stats


def search_line_transcripts(
    line_id: str, query: str, *, limit: int = _L4_SEARCH_LIMIT,
) -> list[dict[str, Any]]:
    """Search a line's indexed L4 rounds (own line only; no cross-line access)."""
    lid = str(line_id or "").strip()
    if not lid:
        return []
    try:
        return store.search_transcript_entries(lid, query, limit=limit)
    except Exception:
        return []


__all__ = ["sync_line_transcripts", "search_line_transcripts"]
