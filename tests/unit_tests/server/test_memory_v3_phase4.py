# coding: utf-8
"""Memory V3 Phase 4 tests: turn-level L2 write, backfill, companion line, single entry."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from jiuwenswarm.common import memory_v3
from jiuwenswarm.common.memory_v3 import legacy as v3_legacy
from jiuwenswarm.common.memory_v3 import paths as v3_paths
from jiuwenswarm.common.memory_v3 import service, store, turn_write


@pytest.fixture
def v3_env(tmp_path, monkeypatch):
    root = tmp_path / "profile" / "memory_v3"
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setattr(v3_paths, "memory_v3_dir", lambda: root)
    monkeypatch.setattr(v3_legacy, "workspace_dir", lambda: workspace)
    service.reset_sweep_throttle()
    yield {"root": root, "workspace": workspace}
    service.reset_sweep_throttle()


def _setup():
    memory_v3.ensure_companion_line(now=1000.0)
    memory_v3.ensure_project_line("proj_a", "/tmp/a", "甲项目", now=1000.0)
    return "line_proj_a"


def _fake_llm(reply):
    async def fake(messages, **kwargs):
        return reply

    return fake


# ── Phase 4a: turn-level L2 write ────────────────────────────────────────────

def test_turn_ledger_write_extracts_and_writes_l2(v3_env):
    line_a = _setup()
    memory_v3.bind_session_to_line("sess_a", line_a, now=1000.0)
    reply = json.dumps([
        {"kind": "decision", "text": "TURN_DECISION：接口超时改成 45 秒"},
        {"kind": "interface", "text": "TURN_IFACE：/api/v2 返回 202"},
    ], ensure_ascii=False)
    result = asyncio.run(turn_write.record_turn_ledger(
        "sess_a",
        "我们把接口超时改成 45 秒吧",
        "好，定了：接口超时 45 秒，/api/v2 返回 202。",
        request_id="req-1",
        llm=_fake_llm(reply),
        now=2000.0,
    ))
    assert result["ok"] is True
    assert result["written"] == 2 and result["deduped"] == 0
    entries = store.list_ledger_entries(memory_v3.project_scope(line_a), limit=20)
    texts = {e["text"] for e in entries}
    assert "TURN_DECISION：接口超时改成 45 秒" in texts
    assert "TURN_IFACE：/api/v2 返回 202" in texts
    assert all(e["source"] == "turn:req-1" for e in entries)
    assert all(e["source_scope"] == memory_v3.project_scope(line_a) for e in entries)

    # Same turn again -> deduped, nothing new written.
    again = asyncio.run(turn_write.record_turn_ledger(
        "sess_a", "我们把接口超时改成 45 秒吧", "好，定了：接口超时 45 秒，/api/v2 返回 202。",
        request_id="req-1", llm=_fake_llm(reply), now=2001.0,
    ))
    assert again["written"] == 0 and again["deduped"] == 2
    assert len(store.list_ledger_entries(memory_v3.project_scope(line_a), limit=20)) == 2

    # Written entries are recallable immediately (no sleep needed).
    res = memory_v3.recall("接口超时 45 秒", scope=memory_v3.project_scope(line_a), line_id=line_a)
    assert res["ok"] is True
    assert any("TURN_DECISION" in str(h.get("text")) for h in res["hits"])


def test_turn_ledger_skips_short_companion_and_unparsable(v3_env):
    line_a = _setup()
    memory_v3.bind_session_to_line("sess_a", line_a, now=1000.0)

    # Too-short assistant reply -> skip without calling the LLM.
    short = asyncio.run(turn_write.record_turn_ledger(
        "sess_a", "嗯", "好", request_id="req-2",
        llm=_fake_llm('[{"kind":"decision","text":"不应写入"}]'),
    ))
    assert short["ok"] is False and short["reason"] == "too_short"

    # Unknown session (no project line) -> skip, nothing written.
    none_line = asyncio.run(turn_write.record_turn_ledger(
        "sess_unknown", "我们定一个事情", "好的，这件事就这么定了，不改了。",
        request_id="req-3", llm=_fake_llm('[{"kind":"decision","text":"未绑定会话不应写入"}]'),
    ))
    assert none_line["ok"] is False and none_line["reason"] == "no_project_line"
    assert store.list_ledger_entries(memory_v3.project_scope(line_a), limit=20) == []

    # Unparsable LLM output -> no entries, no crash.
    bad = asyncio.run(turn_write.record_turn_ledger(
        "sess_a", "我们定一个事情", "好的，这件事就这么定了，不改了。",
        request_id="req-4", llm=_fake_llm("这不是 JSON"),
    ))
    assert bad["ok"] is True and bad["written"] == 0 and bad["entries"] == []
    assert store.list_ledger_entries(memory_v3.project_scope(line_a), limit=20) == []

    # Empty list -> nothing written.
    empty = asyncio.run(turn_write.record_turn_ledger(
        "sess_a", "今天天气不错", "是啊，外面阳光很好，适合出去走走。",
        request_id="req-5", llm=_fake_llm("[]"),
    ))
    assert empty["ok"] is True and empty["written"] == 0

    # Unknown kinds default to note; >3 entries trimmed to TURN_LEDGER_MAX_ENTRIES.
    many = json.dumps([
        {"kind": "weird", "text": f"条目{i} 内容足够长"} for i in range(6)
    ], ensure_ascii=False)
    capped = asyncio.run(turn_write.record_turn_ledger(
        "sess_a", "定六条", "好的，都定下来了，这六条都记下来。",
        request_id="req-6", llm=_fake_llm(many),
    ))
    assert capped["written"] == turn_write.TURN_LEDGER_MAX_ENTRIES
    entries = store.list_ledger_entries(memory_v3.project_scope(line_a), limit=20)
    assert all(e["kind"] == "note" for e in entries)


# ── Phase 4c: backfill + companion line ─────────────────────────────────────

def test_backfill_capsule_pointers_replays_all_revs_idempotent(v3_env):
    line_a = _setup()
    scope_a = memory_v3.project_scope(line_a)
    store.insert_capsule(
        capsule_id="cap_r1", line_id=line_a, rev=1,
        pointers=[{"kind": "decision", "text": "REV1 旧决定"}],
        decisions_count=1, pointers_count=1, now=1000.0,
    )
    store.insert_capsule(
        capsule_id="cap_r2", line_id=line_a, rev=2,
        pointers=[
            {"kind": "decision", "text": "REV2 新决定"},
            {"kind": "output", "text": "REV2 产物 /tmp/out.py"},
        ],
        decisions_count=1, pointers_count=2, now=2000.0,
    )
    first = memory_v3.backfill_capsule_pointers(line_a)
    assert first == {"capsules": 2, "inserted": 3}
    texts = {e["text"] for e in store.list_ledger_entries(scope_a, limit=20)}
    assert texts == {"REV1 旧决定", "REV2 新决定", "REV2 产物 /tmp/out.py"}

    # Idempotent replay.
    second = memory_v3.backfill_capsule_pointers(line_a)
    assert second == {"capsules": 2, "inserted": 0}
    assert len(store.list_ledger_entries(scope_a, limit=20)) == 3


def test_prepare_turn_materializes_companion_line_on_project_path(v3_env):
    line_a = _setup()
    assert store.get_line(memory_v3.COMPANION_LINE_ID) is not None
    # Delete the companion row to simulate a profile where it was never created.
    with store._lines_conn() as conn:
        conn.execute("DELETE FROM lines WHERE line_id = ?", (memory_v3.COMPANION_LINE_ID,))
    assert store.get_line(memory_v3.COMPANION_LINE_ID) is None

    meta = {
        "active_project_id": "proj_a",
        "active_project_dir": "/tmp/a",
        "active_project_name": "甲项目",
    }
    block = memory_v3.prepare_turn_sync("sess_new", meta, now=2100.0, sweep=False)
    assert block == ""
    assert store.get_line(memory_v3.COMPANION_LINE_ID) is not None
    # Explicit companion caller now resolves instead of failing closed.
    res = memory_v3.recall("", scope="companion", line_id=memory_v3.COMPANION_LINE_ID)
    assert res["ok"] is True
    assert line_a == "line_proj_a"


# ── Phase 4b: single memory entry (legacy SDK tools suppressed) ─────────────

def test_deep_adapter_suppresses_legacy_sdk_memory_tools():
    from jiuwenswarm.server.runtime.agent_adapter.interface_deep import (
        JiuWenSwarmDeepAdapter,
    )

    removed: list[str] = []

    class _Mgr:
        def remove(self, name):
            removed.append(name)

    adapter = object.__new__(JiuWenSwarmDeepAdapter)
    adapter._instance = SimpleNamespace(ability_manager=_Mgr())
    got = adapter._suppress_legacy_memory_tools()
    assert set(got) == {"memory_search", "memory_get", "write_memory", "edit_memory", "read_memory"}
    assert set(removed) == set(got)

    # No instance -> no-op, never raises.
    adapter._instance = None
    assert adapter._suppress_legacy_memory_tools() == []
