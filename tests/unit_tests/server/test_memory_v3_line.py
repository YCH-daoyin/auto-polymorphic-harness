# coding: utf-8
"""Memory V3 Phase 1 tests: line management, sleep capsules, wake-up loading.

Design baseline: docs/designs/记忆架构建模基线-定稿设计.md (D1-D9).
Storage: <profile>/memory_v3/{lines.sqlite3,capsules.sqlite3}.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from jiuwenswarm.common import memory_v3
from jiuwenswarm.common.memory_v3 import paths as v3_paths
from jiuwenswarm.common.memory_v3 import service, store


@pytest.fixture
def v3_env(tmp_path, monkeypatch):
    root = tmp_path / "profile" / "memory_v3"
    monkeypatch.setattr(v3_paths, "memory_v3_dir", lambda: root)
    service.reset_sweep_throttle()
    yield root
    service.reset_sweep_throttle()


def _capsule_reply(**overrides):
    payload = {
        "title": "甲项目 · 休眠胶囊",
        "one_liner": "把作用域修复收尾并记录接口",
        "summary": "SUMMARY_BODY：本线完成了 X，下一步 Y。",
        "entities": ["墨者", "scope.py"],
        "open_threads": ["待办甲：补回归", "待办乙：验证唤醒"],
        "pointers": [
            {"kind": "decision", "text": "DECISION_BODY_XYZ：已定决定正文不该随唤醒装载"},
            {"kind": "interface", "text": "接口约定：wake_block 只返回有界块"},
            {"kind": "output", "text": "OUTPUT_BODY_ABC：/home/user/墨者/out.py"},
        ],
        "resume_hint": "先读 docs/designs/记忆架构建模基线-定稿设计.md，再继续 Phase 2 召回。",
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False)


def _fake_llm_factory(reply):
    calls = []

    async def fake_llm(messages, **kwargs):
        calls.append(messages)
        return reply

    fake_llm.calls = calls
    return fake_llm


def _history_messages(rounds: int = 15):
    messages = []
    for i in range(1, rounds + 1):
        messages.append({"role": "user", "content": f"TURN{i:02d}U 用户问题"})
        messages.append({"role": "assistant", "content": f"TURN{i:02d}A 助手回答"})
    return messages


# ── D1 line management ──────────────────────────────────────────────────────

def test_line_management_1to1_and_companion_eternal(v3_env):
    companion = memory_v3.ensure_companion_line(now=1000.0)
    assert companion["line_kind"] == "companion"
    assert companion["line_id"] == memory_v3.COMPANION_LINE_ID

    first = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1000.0)
    again = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1001.0)
    assert first["line_id"] == again["line_id"] == "line_proj_alpha"
    assert first["line_kind"] == "project" and first["project_id"] == "proj_alpha"
    assert first["status"] == "active"

    # one project -> exactly one line (1:1)
    project_lines = [row for row in memory_v3.list_lines() if row["line_kind"] == "project"]
    assert [row["project_id"] for row in project_lines] == ["proj_alpha"]

    memory_v3.bind_session_to_line("sess-a", first["line_id"], now=1002.0)
    assert memory_v3.line_for_session("sess-a")["line_id"] == "line_proj_alpha"
    assert memory_v3.get_line(first["line_id"])["current_session_id"] == "sess-a"

    # companion line is eternal: sleep is refused
    assert asyncio.run(memory_v3.sleep_line(companion["line_id"], now=1003.0)) is None
    assert memory_v3.get_line(companion["line_id"])["status"] == "active"
    assert (v3_env / "lines.sqlite3").exists()


# ── D2/D5/D8 capsule at sleep, versioned ────────────────────────────────────

@pytest.mark.asyncio
async def test_sleep_generates_versioned_capsule_and_separate_dbs(v3_env):
    line = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1000.0)
    memory_v3.bind_session_to_line("sess-a", line["line_id"], now=1001.0)
    llm = _fake_llm_factory(_capsule_reply())

    result = await memory_v3.sleep_line(
        line["line_id"], reason="explicit", text="这一段告一段落", llm=llm, now=2000.0,
    )
    assert result is not None
    assert result["line"]["status"] == "sleeping"
    assert result["line"]["sleep_reason"] == "explicit"
    capsule = result["capsule"]
    assert capsule["rev"] == 1 and capsule["status"] == "active"
    assert capsule["title"] == "甲项目 · 休眠胶囊"
    assert capsule["summary"].startswith("SUMMARY_BODY")
    assert capsule["open_threads"] == ["待办甲：补回归", "待办乙：验证唤醒"]
    assert capsule["resume_hint"].startswith("先读 docs/designs/")
    assert capsule["pointers_count"] == 3
    # decision + interface count as decisions/constraints, output does not
    assert capsule["decisions_count"] == 2
    assert llm.calls and "TURN" not in json.dumps(llm.calls, ensure_ascii=False)

    # physically separate DBs under profile/memory_v3
    assert (v3_env / "lines.sqlite3").exists()
    assert (v3_env / "capsules.sqlite3").exists()

    # sleep again -> rev 2 active; rev 1 superseded (trace kept)
    result2 = await memory_v3.sleep_line(
        line["line_id"], reason="idle_72h", llm=_fake_llm_factory(_capsule_reply(title="甲项目 · 胶囊2")), now=3000.0,
    )
    assert result2["capsule"]["rev"] == 2
    all_caps = store.list_capsules(line["line_id"])
    by_rev = {c["rev"]: c for c in all_caps}
    assert by_rev[2]["status"] == "active"
    assert by_rev[1]["status"] == "superseded"
    assert by_rev[1]["superseded_by"] == by_rev[2]["capsule_id"]
    assert store.get_active_capsule(line["line_id"])["rev"] == 2


@pytest.mark.asyncio
async def test_sleep_flips_to_sleeping_only_after_capsule_ready(v3_env):
    line = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1000.0)
    memory_v3.bind_session_to_line("sess-a", line["line_id"], now=1001.0)
    await memory_v3.sleep_line(line["line_id"], llm=_fake_llm_factory(_capsule_reply()), now=2000.0)
    # Return the line to active first (the real state before the second sleep);
    # otherwise the line is still sleeping from the first sleep when the race runs.
    assert memory_v3.wake_line_sync(line["line_id"], "sess-a", now=2500.0)
    baseline = len(store.list_wakeups(line["line_id"]))
    assert baseline == 1

    woke = {}

    async def racing_llm(messages, **kwargs):
        # A concurrent turn hits the line while its capsule is still generating.
        woke["block"] = memory_v3.wake_line_sync(line["line_id"], "sess-a", now=3000.0)
        return _capsule_reply(title="甲项目 · 胶囊2")

    result = await memory_v3.sleep_line(line["line_id"], llm=racing_llm, now=3000.0)
    assert woke["block"] == ""
    assert len(store.list_wakeups(line["line_id"])) == baseline
    assert result["line"]["status"] == "sleeping"
    assert result["capsule"]["rev"] == 2
    assert result["line"]["capsule_rev"] == 2

    # Next turn after sleep finishes still wakes exactly once with the new capsule.
    block = memory_v3.wake_line_sync(line["line_id"], "sess-a", now=3100.0)
    assert block.startswith("# 本线唤醒装载（项目线：甲）")
    assert any(w["capsule_id"] == result["capsule"]["capsule_id"] for w in store.list_wakeups(line["line_id"]))
    assert len(store.list_wakeups(line["line_id"])) == baseline + 1


@pytest.mark.asyncio
async def test_capsule_generation_falls_back_when_llm_unavailable(v3_env):
    line = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1000.0)
    memory_v3.bind_session_to_line("sess-a", line["line_id"], now=1001.0)

    async def broken_llm(messages, **kwargs):
        raise RuntimeError("llm offline")

    result = await memory_v3.sleep_line(line["line_id"], llm=broken_llm, now=2000.0)
    assert result is not None
    capsule = result["capsule"]
    assert capsule["rev"] == 1
    assert capsule["title"].startswith("甲")
    assert capsule["resume_hint"]


# ── D6/D7/D9 wake-up loading ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_wake_loads_only_bounded_block_and_only_once(v3_env, monkeypatch):
    line = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1000.0)
    memory_v3.bind_session_to_line("sess-old", line["line_id"], now=1001.0)
    monkeypatch.setattr(
        service, "_read_session_recent_messages",
        lambda sid, limit: _history_messages(15)[-limit:],
    )
    llm = _fake_llm_factory(_capsule_reply())
    await memory_v3.sleep_line(line["line_id"], reason="explicit", text="告一段落", llm=llm, now=2000.0)

    block = await memory_v3.wake_line(line["line_id"], "sess-new", now=2100.0)
    assert block.startswith("# 本线唤醒装载（项目线：甲）")
    # D7: N=12 -> last 12 rounds (24 messages); first 3 rounds (TURN01..03) excluded
    for kept in ("TURN04U", "TURN04A", "TURN15U", "TURN15A"):
        assert kept in block
    for dropped in ("TURN01U", "TURN02U", "TURN03U", "TURN03A"):
        assert dropped not in block
    # D6/D9: summary, open_threads, resume_hint, ledger meta + pointer hint
    assert "SUMMARY_BODY" in block
    assert "待办甲：补回归" in block and "待办乙：验证唤醒" in block
    assert "先读 docs/designs/记忆架构建模基线-定稿设计.md" in block
    assert "本项目线台账已存 3 条指针（其中决定/约束/接口 2 条）、2 条未结线索" in block
    assert "本项目已定 2 条决定，涉及数字/接口前请先 recall" in block
    # D6: decision/output BODIES are not loaded with the wake block
    assert "DECISION_BODY_XYZ" not in block
    assert "OUTPUT_BODY_ABC" not in block

    # line is active again; second wake returns nothing (no duplicate injection)
    assert memory_v3.get_line(line["line_id"])["status"] == "active"
    assert await memory_v3.wake_line(line["line_id"], "sess-new", now=2101.0) == ""
    wakeups = store.list_wakeups(line["line_id"])
    assert len(wakeups) == 1 and wakeups[0]["session_id"] == "sess-new"


def test_prepare_turn_sync_returns_block_once_and_binds_session(v3_env, monkeypatch):
    line = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1000.0)
    memory_v3.bind_session_to_line("sess-old", line["line_id"], now=1001.0)
    monkeypatch.setattr(
        service, "_read_session_recent_messages",
        lambda sid, limit: _history_messages(2)[-limit:],
    )
    capsule = service._fallback_capsule_for_line(line, now=2000.0)
    store.update_line(line["line_id"], now=2000.0, status="sleeping", sleep_at=2000.0, sleep_reason="explicit")
    assert capsule["rev"] == 1

    meta = {
        "active_project_id": "proj_alpha",
        "active_project_dir": "/home/user/alpha",
        "active_project_name": "甲",
    }
    first = memory_v3.prepare_turn_sync("sess-new", meta, now=2100.0, sweep=False)
    assert first and "TURN02U" in first
    assert memory_v3.line_for_session("sess-new")["line_id"] == "line_proj_alpha"
    assert memory_v3.get_line(line["line_id"])["status"] == "active"
    # second turn: no wake block any more
    assert memory_v3.prepare_turn_sync("sess-new", meta, now=2101.0, sweep=False) == ""

    # companion/default project only warms the eternal companion line
    assert memory_v3.prepare_turn_sync("sess-c", {"project_id": "default"}, now=2102.0, sweep=False) == ""
    assert memory_v3.get_line(memory_v3.COMPANION_LINE_ID) is not None


@pytest.mark.asyncio
async def test_prepare_turn_async_wakes_sleeping_project_line(v3_env, monkeypatch):
    line = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1000.0)
    memory_v3.bind_session_to_line("sess-old", line["line_id"], now=1001.0)
    monkeypatch.setattr(
        service, "_read_session_recent_messages",
        lambda sid, limit: _history_messages(2)[-limit:],
    )
    await memory_v3.sleep_line(line["line_id"], llm=_fake_llm_factory(_capsule_reply()), now=2000.0)
    meta = {
        "active_project_id": "proj_alpha",
        "active_project_dir": "/home/user/alpha",
        "active_project_name": "甲",
    }
    block = await memory_v3.prepare_turn("sess-next", meta, now=2100.0, sweep=False)
    assert "SUMMARY_BODY" in block
    assert memory_v3.get_line(line["line_id"])["status"] == "active"
    assert await memory_v3.prepare_turn("sess-next", meta, now=2101.0, sweep=False) == ""


# ── D8 idle timeout sweep ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_sweep_sleeps_only_lines_idle_beyond_72h(v3_env):
    now_ts = 1_000_000.0
    old_line = memory_v3.ensure_project_line("proj_old", "/home/user/old", "旧", now=now_ts - 80 * 3600)
    recent_line = memory_v3.ensure_project_line("proj_new", "/home/user/new", "新", now=now_ts - 3600)
    llm = _fake_llm_factory(_capsule_reply(title="旧项目胶囊"))

    slept = await memory_v3.sweep_idle_lines(now=now_ts, idle_seconds=72 * 3600, llm=llm)
    assert slept == ["line_proj_old"]
    old_after = memory_v3.get_line(old_line["line_id"])
    assert old_after["status"] == "sleeping"
    assert old_after["sleep_reason"] == "idle_72h"
    assert store.get_active_capsule(old_line["line_id"])["rev"] == 1
    assert memory_v3.get_line(recent_line["line_id"])["status"] == "active"
    assert store.get_active_capsule(recent_line["line_id"]) is None


# ── meta-LLM line_action wiring ─────────────────────────────────────────────

def test_meta_line_action_parse_and_prompt():
    from jiuwenswarm.server.runtime import companion_pipeline as cp

    sleep_raw = json.dumps(
        {"route": "companion", "why": "这一段收尾", "confidence": 0.9, "line_action": "sleep"},
        ensure_ascii=False,
    )
    decision = cp.parse_meta_decision(sleep_raw, "这一段告一段落", "s-line")
    assert decision["line_action"] == "sleep"

    none_raw = json.dumps(
        {"route": "code", "why": "继续修", "confidence": 0.9, "line_action": "none"},
        ensure_ascii=False,
    )
    assert cp.parse_meta_decision(none_raw, "继续修", "s-line")["line_action"] == "none"
    # missing / unknown value defaults to none
    missing = json.dumps({"route": "work", "why": "x", "confidence": 0.8}, ensure_ascii=False)
    assert cp.parse_meta_decision(missing, "x", "s-line")["line_action"] == "none"
    bogus = json.dumps({"route": "work", "line_action": "dormant"}, ensure_ascii=False)
    assert cp.parse_meta_decision(bogus, "x", "s-line")["line_action"] == "none"
    assert cp.fallback_decision("这一段告一段落", "s-line")["line_action"] == "none"

    # The decision belongs to the meta-LLM prompt contract, not kernel keyword rules.
    assert '"line_action"' in cp._META_SYSTEM
    assert "这一段告一段落" in cp._META_SYSTEM
    assert "陪伴线永不休眠" in cp._META_SYSTEM


# ── regressions from Phase 1 live verification ─────────────────────────────

@pytest.mark.asyncio
async def test_capsule_llm_retries_with_larger_budget_when_truncated(v3_env):
    """Truncated JSON from too-small max_tokens must retry with a bigger budget, not fall back."""
    line = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1000.0)
    memory_v3.bind_session_to_line("sess-a", line["line_id"], now=1001.0)
    good = _capsule_reply()
    calls = []

    async def truncating_llm(messages, **kwargs):
        calls.append(kwargs.get("max_tokens"))
        if kwargs.get("max_tokens", 0) < 2500:
            return good[: len(good) // 2]  # truncated JSON
        return good

    result = await memory_v3.sleep_line(line["line_id"], llm=truncating_llm, now=2000.0)
    assert result is not None
    capsule = result["capsule"]
    assert calls[:2] == [2000, 3000]
    # parsed LLM draft, not deterministic fallback
    assert capsule["title"] == "甲项目 · 休眠胶囊"
    assert capsule["summary"].startswith("SUMMARY_BODY")
    assert capsule["decisions_count"] == 2
    assert capsule["pointers_count"] == 3
    assert capsule["open_threads"] == ["待办甲：补回归", "待办乙：验证唤醒"]


@pytest.mark.asyncio
async def test_capsule_llm_all_budgets_truncated_falls_back(v3_env):
    line = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1000.0)
    memory_v3.bind_session_to_line("sess-a", line["line_id"], now=1001.0)
    calls = []

    async def always_truncated(messages, **kwargs):
        calls.append(kwargs.get("max_tokens"))
        return '{"title":"半截'

    result = await memory_v3.sleep_line(line["line_id"], llm=always_truncated, now=2000.0)
    assert result is not None
    assert calls == [2000, 3000]
    capsule = result["capsule"]
    assert capsule["title"].startswith("甲")
    assert "SUMMARY_BODY" not in capsule["summary"]
    assert capsule["summary"] in {"暂无近期对话。"} or capsule["summary"].startswith("最近对话摘录")


def test_recent_rounds_reads_past_512kb_tool_noise(v3_env, tmp_path, monkeypatch):
    """Heavy tool records must not starve the N=12 wake reader at the old 512KB tail."""
    from jiuwenswarm.server.runtime.session import session_history as sh

    history = tmp_path / "history.jsonl"
    rows = []
    for i in range(1, 16):
        rows.append({"role": "user", "content": f"TURN{i:02d}U 用户问题", "timestamp": 1000 + i * 2})
        rows.append({"role": "assistant", "event_type": "chat.final", "content": f"TURN{i:02d}A 助手回答", "timestamp": 1001 + i * 2})
    # ~700KB of tool records between the historical semantic messages and the last turn
    big = "x" * 2000
    for i in range(360):
        rows.append({"role": "assistant", "event_type": "chat.tool_result", "content": big, "timestamp": 2000 + i})
    rows.append({"role": "user", "content": "LATEST_U 最新一句", "timestamp": 3000})
    rows.append({"role": "assistant", "event_type": "chat.final", "content": "LATEST_A 最新回复", "timestamp": 3001})
    history.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    assert history.stat().st_size > 512 * 1024

    monkeypatch.setattr(sh, "get_read_history_path", lambda sid: history)
    # the old 512KB tail only sees the latest round
    old_tail = sh.read_recent_conversation("s-heavy", limit=24, max_chars=600)
    assert [m["content"] for m in old_tail] == ["LATEST_U 最新一句", "LATEST_A 最新回复"]

    msgs = service._read_session_recent_messages("s-heavy", 24)
    assert len(msgs) == 24
    assert msgs[-1]["content"] == "LATEST_A 最新回复"
    assert any("TURN15U" in m["content"] for m in msgs)
    assert all("xxx" not in m["content"] for m in msgs)


# ── regressions from Phase 1 live re-verification (2nd round) ───────────────

@pytest.mark.asyncio
async def test_wake_block_fits_rail_budget_without_cutting_tail_sections(v3_env, monkeypatch):
    """A full-size block (long summary + 12 long rounds) must self-fit so the
    injected attachment keeps open_threads / resume_hint / ledger meta intact."""
    line = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1000.0)
    memory_v3.bind_session_to_line("sess-old", line["line_id"], now=1001.0)
    long_rounds = []
    for i in range(1, 16):
        long_rounds.append({"role": "user", "content": f"TURN{i:02d}U " + "甲" * 600})
        long_rounds.append({"role": "assistant", "content": f"TURN{i:02d}A " + "乙" * 600})
    monkeypatch.setattr(
        service, "_read_session_recent_messages",
        lambda sid, limit: long_rounds[-limit:],
    )
    long_hint = "HINT_FIRST_SENTENCE：先读 docs/designs/记忆架构建模基线-定稿设计.md，再继续 Phase 2 召回。" + "补" * 400
    reply = _capsule_reply(
        summary="SUMMARY_BODY：" + "摘要" * 900,
        open_threads=[f"待办{i}：" + "线" * 300 for i in range(1, 6)],
        resume_hint=long_hint,
    )
    await memory_v3.sleep_line(line["line_id"], reason="explicit", llm=_fake_llm_factory(reply), now=2000.0)

    block = await memory_v3.wake_line(line["line_id"], "sess-new", now=2100.0)
    assert len(block) <= memory_v3.WAKEUP_BLOCK_MAX_CHARS
    # tail sections survive; nothing is cut mid-block
    assert "## 未结线索（open_threads）" in block
    assert "待办1：" in block and "待办5：" in block
    assert "## 接手指引（resume_hint）" in block
    assert "HINT_FIRST_SENTENCE" in block
    assert "## 台账元信息" in block
    assert "本项目已定 2 条决定，涉及数字/接口前请先 recall。" in block
    assert block.rstrip().endswith("本项目已定 2 条决定，涉及数字/接口前请先 recall。")
    # newest rounds kept, oldest dropped under the budget
    assert "TURN15U" in block and "TURN15A" in block
    assert "TURN01U" not in block
    # every rounds line is still a well-formed bullet
    for raw in block.splitlines():
        if raw.startswith("- ") and "TURN" in raw:
            assert raw.startswith("- 他：TURN") or raw.startswith("- 我：TURN")


def test_rail_wakeup_cap_matches_block_budget():
    from jiuwenswarm.agents.harness.common.rails import runtime_prompt_rail as rpr

    source = Path(rpr.__file__).read_text(encoding="utf-8")
    assert "wake_block[:WAKEUP_BLOCK_MAX_CHARS]" in source
    assert "wake_block[:4000]" not in source


# ── regressions from Phase 4 live verification (rev7 capsule fallback) ──────

def test_call_chat_model_sends_thinking_disabled_only_when_requested(monkeypatch):
    from jiuwenswarm.server.runtime import chat_router

    captured = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "OK"}}]}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            captured["payload"] = json
            return _Resp()

    monkeypatch.setattr(chat_router.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(
        chat_router, "_model_entry",
        lambda: {"model_client_config": {
            "api_base": "http://stub", "api_key": "k", "model_name": "deepseek-flash"}},
    )
    messages = [{"role": "user", "content": "hi"}]

    asyncio.run(chat_router.call_chat_model(messages, max_tokens=64))
    assert "thinking" not in captured["payload"]

    asyncio.run(chat_router.call_chat_model(messages, max_tokens=64, thinking="disabled"))
    assert captured["payload"]["thinking"] == {"type": "disabled"}


def test_capsule_default_llm_disables_thinking(monkeypatch):
    """deepseek-flash reasoning_content eats max_tokens and truncates the JSON;
    the capsule call must disable thinking (observed: content_len 0..768)."""
    from jiuwenswarm.server.runtime import chat_router

    seen = {}

    async def fake_chat(messages, *, max_tokens=0, temperature=0.0, timeout=0.0, thinking=None):
        seen.update({"max_tokens": max_tokens, "thinking": thinking})
        return "{}"

    monkeypatch.setattr(chat_router, "call_chat_model", fake_chat)
    out = asyncio.run(service._call_default_llm([{"role": "user", "content": "x"}], max_tokens=2000))
    assert out == "{}"
    assert seen["thinking"] == "disabled"
    assert seen["max_tokens"] == 2000


def test_capsule_default_llm_tolerates_old_signature(monkeypatch):
    from jiuwenswarm.server.runtime import chat_router

    seen = {}

    async def legacy_chat(messages, *, max_tokens=0, temperature=0.0, timeout=0.0):
        seen.update({"max_tokens": max_tokens})
        return "ok"

    monkeypatch.setattr(chat_router, "call_chat_model", legacy_chat)
    assert asyncio.run(service._call_default_llm([{"role": "user", "content": "x"}])) == "ok"
    assert seen["max_tokens"] == 2000


def test_extract_json_tolerates_prose_and_stray_braces():
    payload = json.dumps({"title": "T", "pointers": []}, ensure_ascii=False)
    assert service._extract_json("说明 {not json} 后面 " + payload + " 完") == {"title": "T", "pointers": []}
    # truncated JSON is still rejected (caller retries with a bigger budget)
    assert service._extract_json('{"title":"半截') is None
    assert service._extract_json("纯文本没有 JSON") is None


def test_latest_compact_summary_ignores_memory_block_dialogue(tmp_path, monkeypatch):
    from jiuwenswarm.server.runtime.session import session_history as sh

    hist = tmp_path / "history.jsonl"
    rows = [
        {"role": "assistant", "event_type": "context.compact_summary",
         "content": "<memory_block_dialogue>\n<meaning>handoff dump</meaning>\n</memory_block_dialogue>"},
        {"role": "assistant", "event_type": "context.compact_summary",
         "content": "        "},
    ]
    hist.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    monkeypatch.setattr(sh, "get_read_history_path", lambda sid: hist)

    # Only a <memory_block_dialogue> handoff dump exists -> not a summary.
    assert service._latest_compact_summary(["s1"]) == ""

    with hist.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"role": "assistant", "event_type": "context.compact_summary",
                             "content": "PLAIN_SUMMARY：本轮做完了 X，下一步 Y。"}, ensure_ascii=False) + "\n")
    assert service._latest_compact_summary(["s1"]) == "PLAIN_SUMMARY：本轮做完了 X，下一步 Y。"


def test_fallback_capsule_carries_structural_fingerprint(v3_env):
    """A fallback capsule must be detectable without relying on summary prefix."""
    async def broken_llm(messages, **kwargs):
        raise RuntimeError("llm offline")

    line = memory_v3.ensure_project_line("proj_alpha", "/home/user/alpha", "甲", now=1000.0)
    memory_v3.bind_session_to_line("sess-a", line["line_id"], now=1001.0)
    result = asyncio.run(memory_v3.sleep_line(line["line_id"], llm=broken_llm, now=2000.0))
    cap = result["capsule"]
    # structural fingerprint used by the live-verification script
    assert cap["title"] == "甲 · 休眠胶囊"
    assert cap["title"].endswith("· 休眠胶囊")
    assert int(cap["pointers_count"]) == 0
    assert list(cap["pointers"]) == []
