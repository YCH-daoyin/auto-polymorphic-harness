# coding: utf-8
"""陪伴型向量记忆层：真 OLLAMA bge-m3 语义召回（独立索引，不污染 memory.db）。

- 真相仍在 workspace/memory/memory.db（memories / chunks）。
- 本模块只建可重建的派生索引 workspace/memory/companion_vectors.db。
- 向量服务不可用时返回空，调用方退回词面召回；不伪装成语义命中。
"""
from __future__ import annotations

import array
import hashlib
import json
import math
import sqlite3
from pathlib import Path
from typing import Any

import httpx

OLLAMA_URL = "http://127.0.0.1:11434"
EMBED_MODEL = "bge-m3"


def _index_path(workspace: Path) -> Path:
    return workspace / "memory" / "companion_vectors.db"


def _memory_path(workspace: Path) -> Path:
    return workspace / "memory" / "memory.db"


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS vectors ("
        "id TEXT PRIMARY KEY, kind TEXT, text TEXT, source TEXT, "
        "updated_at INTEGER, model TEXT, dim INTEGER, embedding BLOB)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vectors_model ON vectors(model)")
    conn.commit()


def _source_rows(workspace: Path) -> list[dict[str, Any]]:
    path = _memory_path(workspace)
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            for row in conn.execute(
                "SELECT id, kind, text, updated_at FROM memories "
                "WHERE deleted_at IS NULL AND superseded_by IS NULL AND text IS NOT NULL AND length(trim(text)) >= 4 "
                "ORDER BY updated_at DESC"
            ):
                rows.append({
                    "id": "mem:" + str(row["id"]),
                    "kind": str(row["kind"] or "memory"),
                    "text": str(row["text"] or ""),
                    "source": "memories",
                    "updated_at": int(row["updated_at"] or 0),
                })
            for row in conn.execute(
                "SELECT id, path, text, updated_at FROM chunks "
                "WHERE text IS NOT NULL AND length(trim(text)) >= 4 "
                "ORDER BY updated_at DESC"
            ):
                rows.append({
                    "id": "chunk:" + str(row["id"]),
                    "kind": "chunk",
                    "text": str(row["text"] or ""),
                    "source": str(row["path"] or "chunks"),
                    "updated_at": int(row["updated_at"] or 0),
                })
        finally:
            conn.close()
    except Exception:
        return rows
    return rows


async def _embed(texts: list[str], *, model: str = EMBED_MODEL, timeout: float = 30.0) -> list[list[float]]:
    if not texts:
        return []
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                OLLAMA_URL.rstrip("/") + "/api/embed",
                json={"model": model, "input": texts},
            )
        if resp.status_code >= 400:
            return []
        data = resp.json()
        rows = data.get("embeddings")
        if not isinstance(rows, list) or len(rows) != len(texts):
            return []
        return [[float(x) for x in row] for row in rows]
    except Exception:
        return []


def _pack(vec: list[float]) -> bytes:
    return array.array("f", vec).tobytes()


def _unpack(blob: bytes) -> list[float]:
    arr = array.array("f")
    arr.frombytes(blob)
    return list(arr)


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


async def build_index(workspace: Path, *, model: str = EMBED_MODEL, batch: int = 8, max_rounds: int = 200) -> int:
    """离线/维护命令：把 memory.db 的全部记忆/片段分批嵌入到独立索引。"""
    total = 0
    for _ in range(max(1, max_rounds)):
        added = await _ensure_index_async(workspace, model=model, max_rows=100000, batch=batch)
        if added <= 0:
            break
        total += added
    return total


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


async def semantic_recall(
    workspace: Path,
    query: str,
    *,
    limit: int = 4,
    kinds: tuple[str, ...] = (),
    min_score: float = 0.38,
    model: str = EMBED_MODEL,
) -> list[dict[str, Any]]:
    """向量语义召回；服务不可用/索引为空返回 []，由调用方退回词面检索。"""
    query = str(query or "").strip()
    if not query:
        return []
    path = _index_path(workspace)
    try:
        # 热路径只查已有索引；离线 build_index 维护新增记忆，避免一次闲聊卡几十秒
        if not path.exists() or _index_count(path, model) == 0:
            return []
        qvec = (await _embed([query[:1000]], model=model)) or []
        if not qvec:
            return []
        qv = qvec[0]
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            sql = "SELECT id, kind, text, source, updated_at, embedding FROM vectors WHERE model=?"
            params: list[Any] = [model]
            if kinds:
                sql += " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
                params.extend(kinds)
            rows = list(conn.execute(sql, params))
        finally:
            conn.close()
        scored: list[tuple[float, dict[str, Any]]] = []
        for row in rows:
            try:
                vec = _unpack(row[5])
            except Exception:
                continue
            score = _cosine(qv, vec)
            if score < min_score:
                continue
            scored.append((score, {
                "id": row[0], "kind": row[1], "text": row[2], "source": row[3],
                "updated_at": row[4], "score": round(score, 4),
            }))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[:max(1, limit)]]
    except Exception:
        return []


def _index_count(path: Path, model: str) -> int:
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM vectors WHERE model=?", (model,)).fetchone()[0])
        finally:
            conn.close()
    except Exception:
        return 0


async def _ensure_index_async(
    workspace: Path, *, model: str = EMBED_MODEL, max_rows: int = 64, batch: int = 8
) -> int:
    path = _index_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        conn = sqlite3.connect(str(path), timeout=10)
        _ensure_schema(conn)
        try:
            existing = {row[0] for row in conn.execute("SELECT id FROM vectors WHERE model=?", (model,))}
            rows = [row for row in _source_rows(workspace) if row["id"] not in existing]
            if not rows:
                return 0
            rows = rows[:max(1, max_rows)]
            added = 0
            for start in range(0, len(rows), max(1, batch)):
                group = rows[start:start + max(1, batch)]
                vectors = await _embed([row["text"][:1500] for row in group], model=model)
                if not vectors:
                    break
                for row, vec in zip(group, vectors):
                    if not vec:
                        continue
                    conn.execute(
                        "INSERT OR REPLACE INTO vectors (id, kind, text, source, updated_at, model, dim, embedding) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (
                            row["id"], row["kind"], row["text"], row["source"], row["updated_at"],
                            model, len(vec), _pack(vec),
                        ),
                    )
                    added += 1
                conn.commit()
            return added
        finally:
            conn.close()
    except Exception:
        return 0


__all__ = ["semantic_recall", "build_index", "EMBED_MODEL", "OLLAMA_URL"]
