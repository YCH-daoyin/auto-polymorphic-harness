# coding: utf-8
"""Memory V3 Phase 3 tests: L4 old-round index + legacy L3/L0 bridge.

Design baseline: docs/designs/记忆架构建模基线-定稿设计.md §三/§二 (D3/D4).
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from jiuwenswarm.common import memory_v3
from jiuwenswarm.common.memory_v3 import legacy as v3_legacy
from jiuwenswarm.common.memory_v3 import paths as v3_paths
from jiuwenswarm.common.memory_v3 import service, store, transcript


@pytest.fixture
def v3_env(tmp_path, monkeypatch):
    root = tmp_path / "profile" / "memory_v3"
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setattr(v3_paths, "memory_v3_dir", lambda: root)
    monkeypatch.setattr(v3_legacy, "workspace_dir", lambda: workspace)
    service.reset_sweep_throttle()
    yield {"root": root, "workspace": workspace, "sessions": tmp_path / "sessions", "tmp": tmp_path}
    service.reset_sweep_throttle()


def _bind_history(monkeypatch, sessions_dir, session_id, records):
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / f"{session_id}.jsonl"
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    from jiuwenswarm.server.runtime.session import session_history as sh

    monkeypatch.setattr(sh, "get_read_history_path", lambda sid: sessions_dir / f"{sid}.jsonl")
    return path


def _history_records(marker: str, ts: float = 1700000000.0):
    return [
        {"role": "user", "content": f"旧轮次 {marker} 接口超时多少", "timestamp": ts},
        {"role": "assistant", "content": "", "event_type": "chat.tool_result", "timestamp": ts + 1},
        {"role": "assistant", "event_type": "chat.final", "content": f"答复 {marker} 超时 88 秒", "timestamp": ts + 2},
    ]


def _setup_lines():
    memory_v3.ensure_companion_line(now=1000.0)
    memory_v3.ensure_project_line("proj_a", "/tmp/a", "甲项目", now=1000.0)
    memory_v3.ensure_project_line("proj_b", "/tmp/b", "乙项目", now=1000.0)
    return "line_proj_a", "line_proj_b"


def _make_legacy_db(workspace, rows):
    db_dir = workspace / "memory"
    db_dir.mkdir(parents=True, exist_ok=True)
    path = db_dir / "memory.db"
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE memories (id TEXT PRIMARY KEY, kind TEXT, text TEXT, updated_at REAL, "
        "deleted_at REAL, superseded_by TEXT)"
    )
    for i, (kind, text, superseded_by) in enumerate(rows):
        conn.execute(
            "INSERT INTO memories (id, kind, text, updated_at, deleted_at, superseded_by) "
            "VALUES (?, ?, ?, ?, NULL, ?)",
            (f"m{i}", kind, text, 1700000000.0 + i, superseded_by or None),
        )
    conn.commit()
    conn.close()
    return path


# ── L4 transcript index ─────────────────────────────────────────────────────

def test_l4_index_and_recall_finds_own_line_old_rounds_only(v3_env, monkeypatch):
    line_a, line_b = _setup_lines()
    _bind_history(monkeypatch, v3_env["sessions"], "s_a", _history_records("OLDROUND77"))
    _bind_history(monkeypatch, v3_env["sessions"], "s_b", _history_records("OLDROUND77 乙线"))
    memory_v3.bind_session_to_line("s_a", line_a, now=1000.0)
    memory_v3.bind_session_to_line("s_b", line_b, now=1000.0)

    res = memory_v3.recall("OLDROUND77", scope=memory_v3.project_scope(line_a), line_id=line_a)
    assert res["ok"] is True
    assert res["hits"] == []  # nothing in the L2 ledger — the hit comes from L4
    texts = [h["text"] for h in res["transcript_hits"]]
    assert any("OLDROUND77" in t and "88 秒" in t for t in texts)
    assert all(h["scope"] == memory_v3.project_scope(line_a) for h in res["transcript_hits"])
    assert all(h["layer"] == "l4" for h in res["transcript_hits"])
    assert not any("乙线" in t for t in texts)  # other line's L4 never leaks

    # Companion caller cannot pull a project line's L4 (cross-scope denied).
    denied = memory_v3.recall("OLDROUND77", scope=memory_v3.project_scope(line_a))
    assert denied["ok"] is False and denied["error"] == "cross_scope_denied"
    assert denied["transcript_hits"] == []

    # Companion recall never includes L4 transcripts.
    comp = memory_v3.recall("OLDROUND77", scope="companion")
    assert comp["transcript_hits"] == []

    # Line A asking for line B's scope is denied.
    cross = memory_v3.recall("OLDROUND77", scope=memory_v3.project_scope(line_b), line_id=line_a)
    assert cross["ok"] is False and cross["error"] == "cross_scope_denied"
    assert cross["transcript_hits"] == []


def test_l4_incremental_sync_indexes_new_bytes_once(v3_env, monkeypatch):
    line_a, _line_b = _setup_lines()
    path = _bind_history(monkeypatch, v3_env["sessions"], "s_a", _history_records("FIRSTROUND11"))
    memory_v3.bind_session_to_line("s_a", line_a, now=1000.0)

    stats1 = transcript.sync_line_transcripts(line_a)
    assert stats1["rebuilt"] == 1
    count1 = store.count_transcript_entries(line_a)
    assert count1 == 2  # user + assistant chat.final; tool_result ignored
    state1 = store.get_transcript_sync_state("s_a")
    assert state1["offset"] == path.stat().st_size

    # No new bytes -> nothing indexed, entries unchanged.
    stats2 = transcript.sync_line_transcripts(line_a)
    assert stats2["indexed"] == 0
    assert store.count_transcript_entries(line_a) == count1

    # Append a new round; next sync indexes only the delta.
    with path.open("a", encoding="utf-8") as fh:
        for rec in _history_records("SECONDROUND22", ts=1700000100.0):
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    stats3 = transcript.sync_line_transcripts(line_a)
    assert stats3["indexed"] == 2
    assert store.count_transcript_entries(line_a) == count1 + 2

    hits = transcript.search_line_transcripts(line_a, "SECONDROUND22")
    assert hits and "SECONDROUND22" in hits[0]["text"]
    assert transcript.search_line_transcripts(line_a, "") == []


def test_l4_hits_rendered_in_block_and_gated(v3_env, monkeypatch):
    line_a, line_b = _setup_lines()
    _bind_history(monkeypatch, v3_env["sessions"], "s_a", _history_records("BLOCKL4KEY"))
    memory_v3.bind_session_to_line("s_a", line_a, now=1000.0)

    res = memory_v3.recall("BLOCKL4KEY", scope=memory_v3.project_scope(line_a), line_id=line_a)
    block = memory_v3.build_recall_block(res)
    assert "L4 旧轮次命中" in block
    assert "BLOCKL4KEY" in block

    # Exit gate: a transcript hit carrying another line's scope is dropped.
    forged = {
        "ok": True,
        "scope": memory_v3.project_scope(line_a),
        "scope_filter": {"effective_scopes": [memory_v3.project_scope(line_a), "companion"]},
        "hits": [],
        "capsule_cards": [],
        "transcript_hits": [
            {"scope": memory_v3.project_scope(line_a), "role": "user", "text": "合法 L4 命中", "ts": 1700000000.0},
            {"scope": memory_v3.project_scope(line_b), "role": "user", "text": "越界 L4 正文", "ts": 1700000000.0},
        ],
    }
    forged_block = memory_v3.build_recall_block(forged)
    assert "合法 L4 命中" in forged_block
    assert "越界 L4 正文" not in forged_block

    denied = memory_v3.recall("BLOCKL4KEY", scope=memory_v3.project_scope(line_a))
    assert memory_v3.build_recall_block(denied) == ""


# ── legacy L3 bridge + L0 coordinates ───────────────────────────────────────

def test_legacy_l3_bridge_d4_and_utterance_excluded(v3_env):
    line_a, _line_b = _setup_lines()
    _make_legacy_db(v3_env["workspace"], [
        ("preference", "他偏好 PREFKEY 用 Nim 写服务", None),
        ("user_fact", "他住在西安 FACTKEY", None),
        ("episode", "某天发生了 EPISODEKEY 的事", None),
        ("relation", "关系 RELKEY", None),
        ("emotion_pattern", "情绪 EMOKEY", None),
        ("utterance", "原话 UTTERKEY 只留 L4", None),
        ("preference", "已作废偏好 SUPERSEDEDKEY", "m0"),
    ])
    scope_a = memory_v3.project_scope(line_a)

    # Companion caller reads full L3 (preference/fact/episode/relation/emotion)...
    comp_pref = memory_v3.recall("PREFKEY", scope="companion")
    assert any(h.get("source") == "legacy_l3:preference" and h.get("layer") == "l3_legacy"
               for h in comp_pref["hits"])
    comp_epi = memory_v3.recall("EPISODEKEY", scope="companion")
    assert any(h.get("kind") == "experience" and h.get("source") == "legacy_l3:episode"
               for h in comp_epi["hits"])
    # D3: raw utterances never enter L3 recall.
    comp_utt = memory_v3.recall("UTTERKEY", scope="companion")
    assert not any("UTTERKEY" in str(h.get("text") or "") for h in comp_utt["hits"])
    # Superseded rows are excluded.
    comp_sup = memory_v3.recall("SUPERSEDEDKEY", scope="companion")
    assert not any("SUPERSEDEDKEY" in str(h.get("text") or "") for h in comp_sup["hits"])

    # D4: a project line reads only companion preference/fact.
    proj_epi = memory_v3.recall("EPISODEKEY", scope="companion", line_id=line_a)
    assert not any("EPISODEKEY" in str(h.get("text") or "") for h in proj_epi["hits"])
    proj_pref = memory_v3.recall("PREFKEY", scope="companion", line_id=line_a)
    hit = next((h for h in proj_pref["hits"] if "PREFKEY" in str(h.get("text") or "")), None)
    assert hit is not None and hit.get("read_only") is True and hit.get("kind") == "preference"

    # Own-scope recall attaches companion preference/fact (read-only, marked read_from).
    own = memory_v3.recall("PREFKEY", scope=scope_a, line_id=line_a)
    hit = next((h for h in own["hits"] if "PREFKEY" in str(h.get("text") or "")), None)
    assert hit is not None and hit.get("read_only") is True
    assert hit.get("read_from") == "companion"
    assert all(h.get("kind") in ("preference", "fact") for h in own["hits"]
               if str(h.get("layer") or "") == "l3_legacy")


def test_l0_coordinates_bridge_for_companion_and_project(v3_env):
    line_a, _line_b = _setup_lines()
    ws = v3_env["workspace"]
    (ws / "SOUL.md").write_text("底层原则 SOULKEY：不操控不伪造。", encoding="utf-8")
    (ws / "IDENTITY.md").write_text("身份 IDENTKEY：墨小鱼。", encoding="utf-8")
    (ws / "USER.md").write_text("用户 USERKEY：工位在三楼靠窗。", encoding="utf-8")
    (ws / "relation_profile.json").write_text(
        json.dumps({"profile": {"important_relations": ["RELKEY 知己"],
                                "preferences": ["PREFKEY 简洁"]}}, ensure_ascii=False),
        encoding="utf-8",
    )
    scope_a = memory_v3.project_scope(line_a)

    # Companion caller: L0 coordinates always available; query narrows them.
    comp_all = memory_v3.recall("", scope="companion")
    coord_sources = {h.get("source") for h in comp_all["hits"] if h.get("kind") == "coordinate"}
    assert {"legacy_l0:SOUL.md", "legacy_l0:IDENTITY.md",
            "legacy_l0:USER.md", "legacy_l0:relation_profile.json"} <= coord_sources

    comp_user = memory_v3.recall("USERKEY", scope="companion")
    user_hits = [h for h in comp_user["hits"] if h.get("kind") == "coordinate"]
    assert user_hits and any("USERKEY" in h["text"] for h in user_hits)

    # Project line own-scope recall may read companion coordinates (read-only).
    proj = memory_v3.recall("USERKEY", scope=scope_a, line_id=line_a)
    hit = next((h for h in proj["hits"] if h.get("kind") == "coordinate"), None)
    assert hit is not None and "USERKEY" in hit["text"]
    assert hit.get("read_only") is True and hit.get("read_from") == "companion"

    # Companion recall renders coordinates under the legacy L3/coordinate section.
    block = memory_v3.build_recall_block(comp_user)
    assert "旧记忆 L3 / 坐标" in block and "USERKEY" in block


def test_recall_events_record_l4_and_legacy_counts(v3_env, monkeypatch):
    line_a, _line_b = _setup_lines()
    _bind_history(monkeypatch, v3_env["sessions"], "s_a", _history_records("AUDITL4KEY"))
    memory_v3.bind_session_to_line("s_a", line_a, now=1000.0)
    _make_legacy_db(v3_env["workspace"], [("preference", "偏好 AUDITL4KEY 的偏好", None)])

    res = memory_v3.recall("AUDITL4KEY", scope=memory_v3.project_scope(line_a), line_id=line_a)
    assert res["ok"] is True
    assert res["transcript_hits"], "expected an L4 hit"
    assert any(h.get("layer") == "l3_legacy" for h in res["hits"])

    event = store.list_recall_events(limit=1)[0]
    assert event["recall_id"] == res["recall_id"]
    assert event["l4_hits"] >= 1
    assert event["legacy_hits"] >= 1
