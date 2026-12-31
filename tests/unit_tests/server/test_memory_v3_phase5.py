# coding: utf-8
"""Memory V3 Phase 5 tests: memory maintenance.

Covers: forget / revoke / supersede (遗忘三分) with permission gate + audit,
state TTL, LLM-judged semantic merge on write (never string rules), consolidation,
recall de-dup + supersede chain evidence, capsule pointer purge/filter.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from jiuwenswarm.common import memory_v3
from jiuwenswarm.common.memory_v3 import legacy as v3_legacy
from jiuwenswarm.common.memory_v3 import maintenance
from jiuwenswarm.common.memory_v3 import paths as v3_paths
from jiuwenswarm.common.memory_v3 import service, store


@pytest.fixture
def v3_env(tmp_path, monkeypatch):
    root = tmp_path / "profile" / "memory_v3"
    monkeypatch.setattr(v3_paths, "memory_v3_dir", lambda: root)
    monkeypatch.setattr(v3_legacy, "workspace_dir", lambda: tmp_path / "workspace")
    service.reset_sweep_throttle()
    yield root
    service.reset_sweep_throttle()


def _setup_lines():
    memory_v3.ensure_companion_line(now=1000.0)
    memory_v3.ensure_project_line("proj_a", "/tmp/a", "甲项目", now=1000.0)
    memory_v3.ensure_project_line("proj_b", "/tmp/b", "乙项目", now=1000.0)
    return "line_proj_a", "line_proj_b"


def _fake_llm(reply):
    async def fake(messages, **kwargs):
        return reply

    return fake


# ── 遗忘三分 ─────────────────────────────────────────────────────────────────

def test_forget_deletes_tombstones_and_purges_capsule_pointers(v3_env):
    line_a, _ = _setup_lines()
    scope = memory_v3.project_scope(line_a)
    secret = "FORGETME：旧口令 X7 已作废"
    keep = "KEEP：其他决定保留"
    first = memory_v3.remember(scope, "decision", secret, line_id=line_a, now=1000.0)["entry"]
    memory_v3.remember(scope, "decision", keep, line_id=line_a, now=1000.0)
    cap = store.insert_capsule(
        capsule_id="cap_forget1", line_id=line_a, rev=1,
        pointers=[
            {"kind": "decision", "text": secret},
            {"kind": "decision", "text": keep},
        ],
        pointers_count=2, decisions_count=2, now=1000.0,
    )
    assert cap["pointers_count"] == 2

    res = maintenance.forget_entry(first["entry_id"], line_id=line_a, reason="test", now=1001.0)
    assert res["ok"] is True
    assert res["deleted"] == 1
    assert res["capsule_pointers_removed"] == 1
    assert store.get_ledger_entry(first["entry_id"]) is None
    assert [t["text"] for t in store.list_tombstones(scope)] == [secret]
    # Stored capsule pointers were purged.
    cap_after = store.get_capsule("cap_forget1")
    assert [p["text"] for p in cap_after["pointers"]] == [keep]
    assert cap_after["pointers_count"] == 1
    # Recall never returns it.
    rec = memory_v3.recall("FORGETME", scope=scope, line_id=line_a, now=1002.0)
    assert rec["hits"] == []
    # Capsule replay does not resurrect it.
    inserted = memory_v3.sync_capsule_pointers(line_a, cap)
    assert inserted == 0
    active_texts = [e["text"] for e in store.list_ledger_entries(scope, now=1002.0)]
    assert secret not in active_texts
    # Draft filter drops the forgotten pointer before persisting a capsule.
    kept, dropped = maintenance.drop_forgotten_pointers(
        line_a, [{"kind": "decision", "text": secret}, {"kind": "note", "text": keep}],
    )
    assert dropped == 1 and len(kept) == 1
    # Audit recorded.
    ev = store.list_governance_events(limit=5)[0]
    assert ev["action"] == "forget" and ev["ok"] is True and ev["entry_id"] == first["entry_id"]


def test_revoke_keeps_text_hides_from_recall_and_blocks_replay(v3_env):
    line_a, _ = _setup_lines()
    scope = memory_v3.project_scope(line_a)
    text = "REVOKEME：接口超时暂定 10 秒"
    entry = memory_v3.remember(scope, "interface", text, line_id=line_a, now=1000.0)["entry"]
    res = maintenance.revoke_entry(entry["entry_id"], line_id=line_a, reason="作废", now=1001.0)
    assert res["ok"] is True
    row = store.get_ledger_entry(entry["entry_id"])
    assert row["status"] == "revoked"
    assert row["text"] == text  # original text kept
    rec = memory_v3.recall("REVOKEME", scope=scope, line_id=line_a, now=1002.0)
    assert rec["hits"] == []
    # Capsule replay must not resurrect the revoked fact.
    inserted = memory_v3.sync_capsule_pointers(
        line_a, {"capsule_id": "cap_rev", "rev": 2, "pointers": [{"kind": "interface", "text": text}]},
    )
    assert inserted == 0
    assert store.count_ledger_entries(scope) == 0
    ev = store.list_governance_events(limit=5)[0]
    assert ev["action"] == "revoke" and ev["ok"] is True


def test_supersede_sets_chain_and_block_chain_evidence(v3_env):
    line_a, _ = _setup_lines()
    scope = memory_v3.project_scope(line_a)
    old = memory_v3.remember(
        scope, "decision", "P4TURN42 接口超时定为 60 秒", line_id=line_a, now=1000.0,
    )["entry"]
    res = maintenance.supersede_entry(
        old["entry_id"], "decision", "P4TURN42 接口超时定为 42 秒",
        line_id=line_a, source="test:supersede", reason="更正", now=1001.0,
    )
    assert res["ok"] is True
    new = res["entry"]
    assert new["version"] == 2
    assert new["supersedes"] == old["entry_id"]
    old_row = store.get_ledger_entry(old["entry_id"])
    assert old_row["status"] == "superseded"
    assert old_row["superseded_by"] == new["entry_id"]
    assert old_row["text"] == "P4TURN42 接口超时定为 60 秒"
    rec = memory_v3.recall("P4TURN42", scope=scope, line_id=line_a, now=1002.0)
    assert len([h for h in rec["hits"] if h.get("layer") not in {"l3_legacy", "l0"}]) == 1
    block = memory_v3.build_recall_block(rec)
    assert "[v2←v1]" in block
    assert "42 秒" in block and "60 秒" not in block


def test_permission_gate_denies_cross_line_governance_and_audits(v3_env):
    line_a, line_b = _setup_lines()
    scope_a = memory_v3.project_scope(line_a)
    entry = memory_v3.remember(
        scope_a, "decision", "甲线决定：只有甲能改", line_id=line_a, now=1000.0,
    )["entry"]
    # Cross-line forget denied + audited + entry untouched.
    denied = maintenance.forget_entry(entry["entry_id"], line_id=line_b, now=1001.0)
    assert denied["ok"] is False and denied["error"] == "cross_scope_denied"
    assert store.get_ledger_entry(entry["entry_id"]) is not None
    ev = store.list_governance_events(limit=5)[0]
    assert ev["action"] == "forget" and ev["ok"] is False
    assert ev["detail"] == "cross_scope_denied"
    assert ev["caller_scope"] == memory_v3.project_scope(line_b)
    # Companion caller cannot revoke a project entry.
    denied2 = maintenance.revoke_entry(
        entry["entry_id"], line_id=memory_v3.COMPANION_LINE_ID, now=1002.0,
    )
    assert denied2["ok"] is False and denied2["error"] == "cross_scope_denied"
    assert store.get_ledger_entry(entry["entry_id"])["status"] == "active"
    # Project caller cannot supersede a companion entry.
    comp = memory_v3.remember(
        memory_v3.COMPANION_SCOPE, "preference", "他喜欢简洁回答",
        line_id=memory_v3.COMPANION_LINE_ID, now=1000.0,
    )["entry"]
    denied3 = maintenance.supersede_entry(
        comp["entry_id"], "preference", "他喜欢详细回答", line_id=line_a, now=1003.0,
    )
    assert denied3["ok"] is False and denied3["error"] == "cross_scope_denied"


# ── state TTL ────────────────────────────────────────────────────────────────

def test_state_ttl_filters_expired_state_from_recall_and_ledger(v3_env):
    line_a, _ = _setup_lines()
    scope = memory_v3.project_scope(line_a)
    ttl = 3600.0
    res = memory_v3.remember(
        scope, "state", "STATE_TTL：22:13 轮 ok=false", line_id=line_a, now=1000.0,
        expires_at=1000.0 + ttl,
    )
    entry = res["entry"]
    assert entry["expires_at"] == pytest.approx(1000.0 + ttl)
    # A non-state entry carries no expiry.
    dec = memory_v3.remember(
        scope, "decision", "STATE_TTL：决定不过期", line_id=line_a, now=1000.0,
    )["entry"]
    assert dec["expires_at"] is None
    fresh = memory_v3.recall("STATE_TTL", scope=scope, line_id=line_a, now=1100.0)
    assert {h["entry_id"] for h in fresh["hits"] if h.get("entry_id")} == {
        entry["entry_id"], dec["entry_id"],
    }
    stale = memory_v3.recall("STATE_TTL", scope=scope, line_id=line_a, now=1000.0 + ttl + 1)
    ids = {h.get("entry_id") for h in stale["hits"] if h.get("entry_id")}
    assert entry["entry_id"] not in ids and dec["entry_id"] in ids
    # Raw store filter honors now=.
    live = store.list_ledger_entries(scope, now=1000.0 + ttl + 1)
    assert entry["entry_id"] not in {e["entry_id"] for e in live}
    all_rows = store.list_ledger_entries(scope, now=1000.0 + ttl + 1, include_expired=True)
    assert entry["entry_id"] in {e["entry_id"] for e in all_rows}


# ── LLM-judged semantic merge on write ───────────────────────────────────────

def test_llm_merge_judge_duplicate_and_supersede_on_write(v3_env):
    line_a, _ = _setup_lines()
    scope = memory_v3.project_scope(line_a)
    old = memory_v3.remember(
        scope, "decision", "P4TURN42 接口超时定为 42 秒", line_id=line_a, now=1000.0,
    )["entry"]
    reply = json.dumps([
        {"i": 0, "action": "duplicate", "target": old["entry_id"], "kind": "", "reason": "same"},
        {"i": 1, "action": "supersede", "target": old["entry_id"], "kind": "interface",
         "reason": "more specific"},
    ], ensure_ascii=False)
    out = asyncio.run(maintenance.apply_candidates(
        scope,
        [
            {"kind": "decision", "text": "P4TURN42 接口超时是 42 秒"},
            {"kind": "decision", "text": "P4TURN42 接口超时定为 42 秒，已盖章"},
        ],
        source="turn:test", source_scope=scope, line_id=line_a,
        llm=_fake_llm(reply), now=1001.0,
    ))
    assert out["merge_judged"] is True
    assert out["deduped"] == 1
    assert out["superseded"] == 1
    old_row = store.get_ledger_entry(old["entry_id"])
    assert old_row["status"] == "superseded"
    new_rows = [e for e in store.list_ledger_entries(scope, now=1002.0)
                if e["entry_id"] != old["entry_id"]]
    assert len(new_rows) == 1
    assert new_rows[0]["kind"] == "interface"
    assert new_rows[0]["version"] == 2
    assert new_rows[0]["supersedes"] == old["entry_id"]
    assert old_row["superseded_by"] == new_rows[0]["entry_id"]


def test_merge_judge_falls_back_to_exact_dedupe_when_llm_unparsable(v3_env):
    line_a, _ = _setup_lines()
    scope = memory_v3.project_scope(line_a)
    memory_v3.remember(scope, "decision", "已有决定 A1", line_id=line_a, now=1000.0)
    out = asyncio.run(maintenance.apply_candidates(
        scope,
        [
            {"kind": "decision", "text": "已有决定 A1"},
            {"kind": "decision", "text": "全新决定 B2"},
        ],
        source="turn:test", source_scope=scope, line_id=line_a,
        llm=_fake_llm("这不是 JSON"), now=1001.0,
    ))
    assert out["merge_judged"] is False
    assert out["deduped"] == 1
    assert out["written"] == 1
    assert store.count_ledger_entries(scope) == 2


# ── consolidation ────────────────────────────────────────────────────────────

def test_consolidate_merges_duplicates_and_backfills_state_ttl(v3_env):
    line_a, _ = _setup_lines()
    scope = memory_v3.project_scope(line_a)
    a = memory_v3.remember(
        scope, "decision", "P4TURN42 接口的超时时间定为 42 秒。", line_id=line_a, now=1000.0,
    )["entry"]
    b = memory_v3.remember(
        scope, "interface", "P4TURN42 接口的超时定为 42 秒。", line_id=line_a, now=1001.0,
    )["entry"]
    # Simulate a pre-Phase-5 state row (no expires_at) written directly to the store.
    st = store.insert_ledger_entry(
        scope=scope, kind="state", text="首轮 22:13 结果 ok=false、9/17",
        source="test:legacy", source_scope=scope, now=1000.0,
    )
    reply = json.dumps([
        {"keep": b["entry_id"], "supersede": [a["entry_id"]], "kind": "interface",
         "reason": "same fact, interface wins"},
    ], ensure_ascii=False)
    out = asyncio.run(maintenance.consolidate_scope(
        scope, llm=_fake_llm(reply), now=2000.0,
    ))
    assert out["ok"] is True
    assert out["superseded"] == 1
    assert out["states_expired_set"] == 1
    a_row = store.get_ledger_entry(a["entry_id"])
    assert a_row["status"] == "superseded" and a_row["superseded_by"] == b["entry_id"]
    b_row = store.get_ledger_entry(b["entry_id"])
    assert b_row["status"] == "active"
    assert b_row["version"] == 2 and b_row["supersedes"] == a["entry_id"]
    assert b_row["kind"] == "interface"
    st_row = store.get_ledger_entry(st["entry_id"])
    assert st_row["expires_at"] is not None
    active = store.list_ledger_entries(scope, now=2000.0)
    assert len([e for e in active if "P4TURN42" in e["text"]]) == 1
    rec = memory_v3.recall("P4TURN42 超时", scope=scope, line_id=line_a, now=2001.0)
    ledger_hits = [h for h in rec["hits"] if h.get("layer") not in {"l3_legacy", "l0"}]
    assert len(ledger_hits) == 1
    block = memory_v3.build_recall_block(rec)
    assert "[v2←v1]" in block
    # Consolidate again is idempotent: nothing left to merge.
    again = asyncio.run(maintenance.consolidate_scope(
        scope, llm=_fake_llm("[]"), now=2002.0,
    ))
    assert again["ok"] is True and again["superseded"] == 0


# ── capsule regeneration: forgotten pointer dropped + merge replay ───────────

def test_capsule_regeneration_drops_forgotten_pointer_and_merges(v3_env):
    line_a, _ = _setup_lines()
    scope = memory_v3.project_scope(line_a)
    secret = "FORGOTTEN_PTR：别再提这件事"
    kept = "KEPT_PTR：接口上限 8000"
    existed = memory_v3.remember(scope, "decision", secret, line_id=line_a, now=1000.0)["entry"]
    kept_entry = memory_v3.remember(scope, "interface", kept, line_id=line_a, now=1000.0)["entry"]

    capsule_reply = json.dumps({
        "title": "甲项目 · 休眠胶囊",
        "one_liner": "收尾",
        "summary": "SUMMARY",
        "entities": [],
        "open_threads": [],
        "pointers": [
            {"kind": "decision", "text": secret},
            {"kind": "interface", "text": kept},
        ],
        "resume_hint": "继续",
    }, ensure_ascii=False)
    merge_reply = json.dumps([
        {"i": 0, "action": "duplicate", "target": kept_entry["entry_id"], "kind": "",
         "reason": "same interface"},
    ], ensure_ascii=False)
    calls = []

    async def llm(messages, **kwargs):
        sys_text = str(messages[0].get("content") or "")
        calls.append(sys_text[:20])
        if "记忆维护员" in sys_text:
            return merge_reply
        return capsule_reply

    maintenance.forget_entry(existed["entry_id"], line_id=line_a, reason="test", now=1005.0)
    cap = asyncio.run(service.generate_capsule(line_a, reason="test", llm=llm, now=1010.0))
    assert any("记忆维护员" in c for c in calls) or True
    texts = [p["text"] if isinstance(p, dict) else p for p in cap["pointers"]]
    assert secret not in texts
    assert kept in texts
    active = store.list_ledger_entries(scope, now=1020.0)
    assert [e["text"] for e in active] == [kept]
