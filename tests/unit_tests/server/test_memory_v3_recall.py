# coding: utf-8
"""Memory V3 Phase 2 tests: scoped ledger, recall permission matrix and gates.

Design baseline: docs/designs/记忆架构建模基线-定稿设计.md (D1-D9 + four defenses).
Storage: <profile>/memory_v3/{lines,capsules,ledger}.sqlite3.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from jiuwenswarm.common import memory_v3
from jiuwenswarm.common.memory_v3 import legacy as v3_legacy
from jiuwenswarm.common.memory_v3 import paths as v3_paths
from jiuwenswarm.common.memory_v3 import recall as v3_recall
from jiuwenswarm.common.memory_v3 import service, store


@pytest.fixture
def v3_env(tmp_path, monkeypatch):
    root = tmp_path / "profile" / "memory_v3"
    monkeypatch.setattr(v3_paths, "memory_v3_dir", lambda: root)
    # Phase 3: keep the legacy L3/L0 bridge isolated from the real workspace.
    monkeypatch.setattr(v3_legacy, "workspace_dir", lambda: tmp_path / "workspace")
    service.reset_sweep_throttle()
    yield root
    service.reset_sweep_throttle()


def _setup_two_lines():
    memory_v3.ensure_companion_line(now=1000.0)
    memory_v3.ensure_project_line("proj_a", "/tmp/a", "甲项目", now=1000.0)
    memory_v3.ensure_project_line("proj_b", "/tmp/b", "乙项目", now=1000.0)
    return "line_proj_a", "line_proj_b"


def _capsule_reply():
    return json.dumps({
        "title": "甲项目 · 睡眠胶囊",
        "one_liner": "完成作用域收尾",
        "summary": "SUMMARY_ONLY：本线摘要",
        "entities": ["scope.py"],
        "open_threads": ["补 Phase2 回归"],
        "pointers": [
            {"kind": "decision", "text": "DECISION_TEXT：接口超时定 30 秒"},
            {"kind": "interface", "text": "INTERFACE_TEXT：wake_block 上限 8000"},
            {"kind": "output", "text": "OUTPUT_TEXT：/home/user/out.py"},
        ],
        "resume_hint": "先读验证 JSON。",
    }, ensure_ascii=False)


def _fake_llm(reply):
    async def fake(messages, **kwargs):
        return reply

    return fake


# ── defense #1/#2: physical DB + fail-closed scope ──────────────────────────

def test_ledger_db_is_physical_separate_store_and_scope_is_required(v3_env):
    line_a, _ = _setup_two_lines()
    ok = memory_v3.remember(
        memory_v3.project_scope(line_a), "decision", "甲决定", line_id=line_a, now=1000.0,
    )
    assert ok["ok"] is True
    store.list_capsules(line_a)  # touch capsules DB so its schema is initialized

    # Three physically separate SQLite files under profile/memory_v3/.
    assert (v3_env / "lines.sqlite3").exists()
    assert (v3_env / "capsules.sqlite3").exists()
    assert (v3_env / "ledger.sqlite3").exists()
    assert v3_paths.ledger_db_path() == v3_env / "ledger.sqlite3"

    # Empty scope fails closed on every layer (recall, write, raw store).
    denied = memory_v3.recall("甲决定", scope="", line_id=line_a)
    assert denied["ok"] is False
    assert denied["error"] == "scope_required"
    assert denied["hits"] == []
    assert denied["scope_filter"]["effective_scopes"] == []
    assert denied["escalated"] is False

    missing_write = memory_v3.remember("", "decision", "x", line_id=line_a)
    assert missing_write["ok"] is False and missing_write["error"] == "scope_required"

    with pytest.raises(ValueError):
        store.list_ledger_entries("")
    with pytest.raises(ValueError):
        store.insert_ledger_entry(scope="", kind="decision", text="x")


# ── read permission matrix ───────────────────────────────────────────────────

def test_project_line_reads_own_l2_and_only_companion_coordinates(v3_env):
    line_a, line_b = _setup_two_lines()
    scope_a = memory_v3.project_scope(line_a)

    memory_v3.remember(scope_a, "decision", "甲：接口定为 30 秒", line_id=line_a)
    memory_v3.remember(memory_v3.project_scope(line_b), "decision", "乙：绝密决定", line_id=line_b)
    memory_v3.remember("companion", "preference", "他偏好简洁回答", line_id=memory_v3.COMPANION_LINE_ID)
    memory_v3.remember("companion", "fact", "他住在西安", line_id=memory_v3.COMPANION_LINE_ID)
    memory_v3.remember("companion", "emotion", "他今天很烦躁", line_id=memory_v3.COMPANION_LINE_ID)

    res = memory_v3.recall("", scope=scope_a, line_id=line_a, limit=20)
    assert res["ok"] is True
    texts = [h["text"] for h in res["hits"]]
    assert "甲：接口定为 30 秒" in texts
    # D4: preference/fact coordinates are readable, emotion is not.
    assert "他偏好简洁回答" in texts and "他住在西安" in texts
    assert "他今天很烦躁" not in texts
    assert "乙：绝密决定" not in texts
    assert res["scope_filter"]["effective_scopes"] == [scope_a, "companion"]
    assert res["escalated"] is False

    # Companion reading companion scope sees all L3 kinds except project L2.
    comp = memory_v3.recall("", scope="companion", line_id=memory_v3.COMPANION_LINE_ID, limit=20)
    comp_texts = [h["text"] for h in comp["hits"]]
    assert "他今天很烦躁" in comp_texts
    assert "甲：接口定为 30 秒" not in comp_texts

    # A project line asking companion scope only gets preference/fact (D4).
    proj_comp = memory_v3.recall("", scope="companion", line_id=line_a, limit=20)
    kinds = {h["kind"] for h in proj_comp["hits"]}
    assert kinds <= {"preference", "fact"}
    assert "他今天很烦躁" not in [h["text"] for h in proj_comp["hits"]]


def test_cross_scope_denied_and_logged_with_escalated(v3_env):
    line_a, line_b = _setup_two_lines()
    scope_b = memory_v3.project_scope(line_b)
    memory_v3.remember(scope_b, "decision", "乙线正文不可串线", line_id=line_b)

    denied = memory_v3.recall("", scope=scope_b, line_id=line_a, limit=20)
    assert denied["ok"] is False
    assert denied["error"] == "cross_scope_denied"
    assert denied["hits"] == []
    assert denied["escalated"] is True

    # Companion cannot read a project line's ledger body either.
    comp_denied = memory_v3.recall("", scope=scope_b, line_id=memory_v3.COMPANION_LINE_ID)
    assert comp_denied["ok"] is False
    assert comp_denied["error"] == "cross_scope_denied"
    assert comp_denied["escalated"] is True
    assert "乙线正文不可串线" not in json.dumps(comp_denied, ensure_ascii=False)

    events = store.list_recall_events(limit=5)
    assert len(events) >= 2
    assert events[0]["denied_reason"] == "cross_scope_denied"
    assert events[0]["escalated"] is True
    assert events[0]["hits"] == 0
    assert events[0]["effective_scopes"] == []


# ── capsule card injection (D5) ──────────────────────────────────────────────

def test_companion_recall_returns_capsule_cards_only_not_project_bodies(v3_env):
    line_a, _ = _setup_two_lines()
    scope_a = memory_v3.project_scope(line_a)
    memory_v3.remember(scope_a, "decision", "L2_ONLY_BODY：项目线台账正文", line_id=line_a)
    store.insert_capsule(
        capsule_id="cap_card_1", line_id=line_a, rev=2,
        title="甲项目卡片", one_liner="接口超时 30 秒待验证", summary="CARD_SUMMARY",
        pointers=[{"kind": "decision", "text": "接口超时 30 秒"}],
        decisions_count=1, pointers_count=1, now=2000.0,
    )

    res = memory_v3.recall("30 秒", scope="companion", line_id=memory_v3.COMPANION_LINE_ID)
    assert res["ok"] is True
    assert len(res["capsule_cards"]) == 1
    card = res["capsule_cards"][0]
    assert card["capsule_id"] == "cap_card_1"
    assert card["pointers"][0]["text"] == "接口超时 30 秒"
    # Companion hits never contain project-scope ledger entries.
    assert all(h["scope"] == "companion" for h in res["hits"])
    assert "L2_ONLY_BODY" not in json.dumps(res["hits"], ensure_ascii=False)

    # Card block is bounded and contains pointers but no ledger body marker.
    block = memory_v3.build_recall_block(res)
    assert "胶囊卡片" in block and "接口超时 30 秒" in block
    assert "L2_ONLY_BODY" not in block

    # Expanding a card into another line's body is refused & escalated.
    denied = memory_v3.recall(
        "30 秒", scope="companion", line_id=memory_v3.COMPANION_LINE_ID,
        expand_capsule_id="cap_card_1",
    )
    assert denied["ok"] is False
    assert denied["error"] == "capsule_body_requires_explicit_borrow"
    assert denied["escalated"] is True
    assert denied["capsule_cards"] == [] and denied["hits"] == []


# ── defense #4: write-back gate ──────────────────────────────────────────────

def test_write_back_gates_and_supersede_versioning(v3_env):
    line_a, line_b = _setup_two_lines()
    scope_a = memory_v3.project_scope(line_a)
    scope_b = memory_v3.project_scope(line_b)

    # Companion may write L3 preference/fact, but raw utterances never enter L3.
    ok_pref = memory_v3.remember(
        "companion", "preference", "他喜欢短回复", line_id=memory_v3.COMPANION_LINE_ID,
    )
    assert ok_pref["ok"] is True
    raw = memory_v3.remember(
        "companion", "raw", "用户原话", line_id=memory_v3.COMPANION_LINE_ID,
    )
    assert raw["ok"] is False and raw["error"] == "invalid_kind_for_scope"

    # Companion cannot write a project's L2.
    comp_to_proj = memory_v3.remember(scope_a, "decision", "越权写", line_id=memory_v3.COMPANION_LINE_ID)
    assert comp_to_proj["ok"] is False and comp_to_proj["error"] == "cross_scope_denied"

    # Project cannot write another project's L2.
    cross = memory_v3.remember(scope_b, "decision", "跨线写", line_id=line_a)
    assert cross["ok"] is False and cross["error"] == "cross_scope_denied"

    # Project → L3 requires an explicit signal and matching source_scope.
    no_signal = memory_v3.remember(scope_value := "companion", "preference", "他喜欢深色主题", line_id=line_a)
    assert no_signal["ok"] is False and no_signal["error"] == "l3_write_requires_explicit_signal"
    no_source = memory_v3.remember(
        "companion", "preference", "他喜欢深色主题", line_id=line_a, explicit_signal=True,
    )
    assert no_source["ok"] is False and no_source["error"] == "source_scope_mismatch"
    wrong_source = memory_v3.remember(
        "companion", "preference", "他喜欢深色主题", line_id=line_a,
        explicit_signal=True, source_scope=scope_b,
    )
    assert wrong_source["ok"] is False and wrong_source["error"] == "source_scope_mismatch"
    allowed_l3 = memory_v3.remember(
        "companion", "preference", "他喜欢深色主题", line_id=line_a,
        explicit_signal=True, source_scope=scope_a,
    )
    assert allowed_l3["ok"] is True
    assert allowed_l3["entry"]["source_scope"] == scope_a
    assert scope_value == "companion"

    # Dedup: same scope/kind/text returns the existing active entry.
    first = memory_v3.remember(scope_a, "decision", "超时 30 秒", line_id=line_a)
    again = memory_v3.remember(scope_a, "decision", "超时 30 秒", line_id=line_a)
    assert first["deduped"] is False and again["deduped"] is True
    assert again["entry"]["entry_id"] == first["entry"]["entry_id"]

    # Supersede keeps history: old inactive, new version+1 pointing at old.
    newer = memory_v3.remember(
        scope_a, "decision", "超时 60 秒", line_id=line_a, supersedes=first["entry"]["entry_id"],
    )
    assert newer["ok"] is True
    assert newer["entry"]["version"] == 2
    assert newer["entry"]["supersedes"] == first["entry"]["entry_id"]
    assert store.get_ledger_entry(first["entry"]["entry_id"])["status"] == "superseded"

    res = memory_v3.recall("超时", scope=scope_a, line_id=line_a)
    texts = [h["text"] for h in res["hits"]]
    assert "超时 60 秒" in texts and "超时 30 秒" not in texts


# ── capsule pointers → L2 ledger sync ───────────────────────────────────────

def test_sleep_capsule_pointers_materialize_into_l2_ledger_without_wakeup_leak(v3_env):
    line_a, _ = _setup_two_lines()
    scope_a = memory_v3.project_scope(line_a)
    memory_v3.bind_session_to_line("sess_a", line_a, now=1000.0)

    result = asyncio.run(
        memory_v3.sleep_line(line_a, reason="explicit", text="告一段落", llm=_fake_llm(_capsule_reply()), now=2000.0)
    )
    capsule = result["capsule"]
    assert capsule["rev"] == 1

    entries = store.list_ledger_entries(scope_a, kinds=list(memory_v3.L2_KINDS), limit=20)
    texts = {e["text"]: e for e in entries}
    assert "DECISION_TEXT：接口超时定 30 秒" in texts
    assert "INTERFACE_TEXT：wake_block 上限 8000" in texts
    assert "OUTPUT_TEXT：/home/user/out.py" in texts
    assert all(e["source"].startswith("capsule:") for e in entries)
    assert all(e["version"] == 1 and e["status"] == "active" for e in entries)

    # Wake-up block still carries ONLY pointers metadata, never ledger bodies.
    block = asyncio.run(memory_v3.wake_line(line_a, "sess_a", now=2001.0))
    assert "DECISION_TEXT" not in block
    assert "OUTPUT_TEXT" not in block
    assert "本项目已定 2 条决定" in block

    # Project recall now finds the materialized L2 entries.
    res = memory_v3.recall("接口", scope=scope_a, line_id=line_a)
    assert res["ok"] is True
    assert "DECISION_TEXT：接口超时定 30 秒" in [h["text"] for h in res["hits"]]
    res_iface = memory_v3.recall("wake_block", scope=scope_a, line_id=line_a)
    assert "INTERFACE_TEXT：wake_block 上限 8000" in [h["text"] for h in res_iface["hits"]]


# ── defense #3: assembly exit gate ───────────────────────────────────────────

def test_recall_block_exit_gate_drops_unauthorized_scope_and_bounds_length(v3_env):
    line_a, line_b = _setup_two_lines()
    scope_b = memory_v3.project_scope(line_b)
    # Forge a companion result that illegally smuggled a project-scope hit in.
    forged = {
        "ok": True,
        "scope": "companion",
        "scope_filter": {"caller_scope": "companion", "effective_scopes": ["companion"]},
        "hits": [
            {"entry_id": "ok_1", "scope": "companion", "kind": "preference", "text": "允许的偏好", "version": 1},
            {"entry_id": "bad_1", "scope": scope_b, "kind": "decision", "text": "越界项目正文", "version": 1},
        ],
        "capsule_cards": [],
        "escalated": False,
        "error": "",
    }
    block = memory_v3.build_recall_block(forged)
    assert "允许的偏好" in block
    assert "越界项目正文" not in block

    # Denied recall never renders a block.
    denied = memory_v3.recall("", scope=scope_b, line_id=line_a)
    assert memory_v3.build_recall_block(denied) == ""

    # Bounded output.
    forged["hits"] = [
        {"entry_id": f"e{i}", "scope": "companion", "kind": "fact", "text": "长" * 500, "version": 1}
        for i in range(5)
    ]
    tiny = memory_v3.build_recall_block(forged, max_chars=120)
    assert len(tiny) <= 120


# ── auto prompt injection + recall tool ──────────────────────────────────────

def test_auto_recall_block_uses_session_scope_and_never_leaks_project_bodies(v3_env):
    line_a, _ = _setup_two_lines()
    scope_a = memory_v3.project_scope(line_a)
    memory_v3.bind_session_to_line("sess_a", line_a, now=1000.0)
    memory_v3.remember(scope_a, "decision", "接口超时定为 37 秒", line_id=line_a)

    block = memory_v3.auto_recall_block("sess_a", {}, "接口超时定成多少了")
    assert "记忆召回" in block
    assert "project:line_proj_a" in block
    assert "接口超时定为 37 秒" in block

    # Empty query -> no attachment block.
    assert memory_v3.auto_recall_block("sess_a", {}, "") == ""

    # Companion session auto recall must never surface project L2 bodies.
    comp_block = memory_v3.auto_recall_block("sess_comp", {}, "接口超时定为 37 秒")
    assert "37 秒" not in comp_block


def test_memory_v3_recall_tool_is_bound_to_session_and_fail_closed(v3_env):
    line_a, line_b = _setup_two_lines()
    scope_a = memory_v3.project_scope(line_a)
    memory_v3.bind_session_to_line("sess_a", line_a, now=1000.0)
    memory_v3.remember(scope_a, "decision", "TOOL_HIT：超时 37 秒", line_id=line_a)

    from jiuwenswarm.agents.harness.common.tools.memory_v3_tools import get_tools

    tools = get_tools("sess_a")
    assert len(tools) == 1
    tool = tools[0]
    assert tool.card.name == "memory_v3_recall"
    assert "project:line_proj_a" in tool.card.description
    assert "scope" in tool.card.input_params.get("required", [])

    async def run(args):
        return await tool.invoke(args)

    missing_scope = asyncio.run(run({"query": "TOOL_HIT", "scope": ""}))
    assert missing_scope["ok"] is False and missing_scope["error"] == "scope_required"

    cross = asyncio.run(run({"query": "", "scope": memory_v3.project_scope(line_b)}))
    assert cross["ok"] is False and cross["error"] == "cross_scope_denied"
    assert cross["escalated"] is True

    hit = asyncio.run(run({"query": "TOOL_HIT", "scope": scope_a}))
    assert hit["ok"] is True
    assert "TOOL_HIT：超时 37 秒" in [h["text"] for h in hit["hits"]]
    assert "TOOL_HIT：超时 37 秒" in hit["block"]
    assert hit["recall_id"]
