# coding: utf-8
"""P0-P2 project scope tests: resolver, active segment, history/memory isolation,
path rail, task ledger isolation, project links and linked memory recall."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jiuwenswarm.common.active_project import (
    active_project_context,
    filter_history_records,
    project_scope_prompt_block,
)


def _project(pid: str, name: str, directory: str, mode: str = "code"):
    return SimpleNamespace(project_id=pid, name=name, project_dir=directory, work_mode=mode, hidden=False)


def test_active_project_context_and_history_filter():
    meta = {
        "project_id": "proj_mozi",
        "project_dir": "/home/user/墨子",
        "work_mode": "work",
        "active_project_id": "proj_mozhe",
        "active_project_dir": "/home/user/墨者",
        "active_work_mode": "code",
        "active_project_name": "墨者",
        "active_segment_id": "seg_mozhe",
        "project_segments": [
            {"project_id": "proj_mozi", "project_name": "墨子", "project_dir": "/home/user/墨子"},
            {"project_id": "proj_mozhe", "project_name": "墨者", "project_dir": "/home/user/墨者"},
        ],
        "project_switches": [{
            "from_project_id": "proj_mozi",
            "to_project_id": "proj_mozhe",
            "source": "explicit_text",
        }],
    }
    ctx = active_project_context(meta)
    assert ctx["project_id"] == "proj_mozhe"
    assert ctx["project_dir"] == "/home/user/墨者"
    assert ctx["segment_id"] == "seg_mozhe"
    assert ctx["origin_project_id"] == "proj_mozi"

    records = [
        {"role": "user", "content": "墨子旧消息"},  # untagged -> origin proj_mozi
        {"role": "user", "content": "墨者消息", "project_id": "proj_mozhe"},
        {"role": "assistant", "content": "墨子显式", "project_id": "proj_mozi"},
    ]
    kept = filter_history_records(records, meta)
    assert [row["content"] for row in kept] == ["墨者消息"]

    # Switching back to origin keeps origin-tagged and untagged legacy records.
    back = dict(meta)
    back.update({"active_project_id": "proj_mozi", "active_project_dir": "/home/user/墨子",
                 "active_work_mode": "work", "active_segment_id": "seg_initial"})
    kept_back = filter_history_records(records, back)
    assert [row["content"] for row in kept_back] == ["墨子旧消息", "墨子显式"]

    block = project_scope_prompt_block(meta)
    assert "当前项目：墨者" in block
    assert "/home/user/墨者" in block
    assert "墨子" in block and "历史不回放" in block


def test_project_resolver_only_trusts_meta_hint(monkeypatch):
    """Switching is decided by the meta-LLM's project_hint; kernel never scans text."""
    from jiuwenswarm.server.runtime import project_scope

    projects = [
        _project("proj_mozi", "墨子", "/home/user/墨子", "work"),
        _project("proj_mozhe", "墨者", "/home/user/墨者", "code"),
    ]
    monkeypatch.setattr(project_scope, "visible_projects", lambda: list(projects))
    current = {"project_id": "proj_mozi", "project_dir": "/home/user/墨子", "work_mode": "work"}

    # Mentioning / discussing project names without a meta target decision must NOT switch.
    res_mention = project_scope.resolve_project_switch(
        "墨者自我优化、墨子做创造性的事，我们刚才聊的墨者方案还可以再改改",
        "s-test", session_metadata=current, route="code",
    )
    assert res_mention.action == "keep" and res_mention.source == "sticky"
    assert res_mention.project_id == "proj_mozi"

    # Quoting another project's path as an example must NOT switch either.
    res_path = project_scope.resolve_project_switch(
        "文档里举的例子是 /home/user/墨者/docs 这个路径", "s-test",
        session_metadata=current, route="code",
    )
    assert res_path.action == "keep" and res_path.source == "sticky"

    # Meta-LLM decides the operation target is 墨者 -> switch (validated by registry).
    res_hint = project_scope.resolve_project_switch(
        "现在去那边把那个 bug 修一下", "s-test", session_metadata=current,
        project_hint="墨者", route="code",
    )
    assert res_hint.action == "switch" and res_hint.project_id == "proj_mozhe"
    assert res_hint.source == "meta_hint"

    # Meta-LLM picks the current project -> keep.
    res_stay = project_scope.resolve_project_switch(
        "继续做这个项目", "s-test", session_metadata=current,
        project_hint="墨子", route="work",
    )
    assert res_stay.action == "keep" and res_stay.project_id == "proj_mozi"
    assert res_stay.source == "meta_hint"

    # Hint outside the visible registry is ignored -> keep sticky current.
    res_bad_hint = project_scope.resolve_project_switch(
        "继续优化那个东西", "s-test", session_metadata=current,
        project_hint="不存在的项目", route="code",
    )
    assert res_bad_hint.action == "keep" and res_bad_hint.source == "sticky"
    assert res_bad_hint.project_id == "proj_mozi"

    # Route label is also meta-LLM output; kernel does not override the target judgment.
    res_route = project_scope.resolve_project_switch(
        "去墨者那边处理", "s-test", session_metadata=current,
        project_hint="墨者", route="companion",
    )
    assert res_route.action == "switch" and res_route.project_id == "proj_mozhe"


def test_meta_prompt_keeps_project_mentions_from_switching():
    from jiuwenswarm.server.runtime import companion_pipeline as cp

    prompt = cp._META_SYSTEM
    assert "提到、引用、举例、比较、转述、讨论" in prompt
    assert "不会再去扫他话里的项目名或路径" in prompt
    assert "内核会校验项目注册表和话里的项目名/路径" not in prompt


def test_switch_session_active_project_preserves_origin(monkeypatch, tmp_path):
    import jiuwenswarm.server.runtime.session.session_metadata as sm

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(sm, "get_agent_sessions_dir", lambda: session_dir)
    sm._METADATA_CACHE.clear()
    sm._SESSION_REBIND_GEN.clear()
    writes = []
    metadata = {
        "session_id": "s-switch",
        "channel_id": "web",
        "project_id": "proj_mozi",
        "project_dir": "/home/user/墨子",
        "work_mode": "work",
        "mode": "agent.work.normal",
        "active_project_id": "proj_mozi",
        "active_project_dir": "/home/user/墨子",
        "active_work_mode": "work",
        "active_segment_id": "seg_initial",
    }
    monkeypatch.setattr(sm, "_read_metadata", lambda sid, cache_bust=False: dict(metadata))
    def fake_enqueue(sid, meta, **kwargs):
        writes.append((sid, dict(meta), kwargs))
        metadata.clear(); metadata.update(meta)
    monkeypatch.setattr(sm, "_enqueue_write", fake_enqueue)
    monkeypatch.setattr(sm, "_bump_rebind_gen", lambda sid: None)

    updated = sm.switch_session_active_project(
        session_id="s-switch",
        project_id="proj_mozhe",
        project_dir="/home/user/墨者",
        work_mode="code",
        project_name="墨者",
        workspace_snapshot={"cwd": "/home/user/墨者", "workspace_roots": ["/home/user/墨者"]},
        source="explicit_text",
        reason="显式项目名：墨者",
        text_excerpt="优化墨者项目",
    )
    assert updated is not None
    assert writes and writes[-1][2]["sync_write"] is True
    assert updated["project_id"] == "proj_mozi"  # origin lock preserved
    assert updated["project_dir"] == "/home/user/墨子"
    assert updated["work_mode"] == "work"
    assert updated["active_project_id"] == "proj_mozhe"
    assert updated["active_project_dir"] == "/home/user/墨者"
    assert updated["active_work_mode"] == "code"
    assert updated["active_segment_id"] != "seg_initial"
    assert len(updated["project_segments"]) == 2
    assert updated["project_switches"][-1]["source"] == "explicit_text"
    assert updated["active_workspace_snapshot"]["workspace_roots"] == ["/home/user/墨者"]

    # Switching back reuses the origin segment instead of creating a third one.
    updated2 = sm.switch_session_active_project(
        session_id="s-switch", project_id="proj_mozi", project_dir="/home/user/墨子",
        work_mode="work", project_name="墨子", source="explicit_text",
    )
    assert updated2 is not None
    assert updated2["active_project_id"] == "proj_mozi"
    assert updated2["active_segment_id"] == "seg_initial"
    assert len(updated2["project_segments"]) == 2


def test_sync_session_request_metadata_uses_active_project(monkeypatch):
    import jiuwenswarm.server.runtime.session.session_metadata as sm
    from jiuwenswarm.common.schema.agent import AgentRequest

    metadata = {
        "session_id": "s-active",
        "channel_id": "web",
        "project_id": "proj_mozi",
        "project_dir": "/home/user/墨子",
        "work_mode": "work",
        "mode": "agent.work.normal",
        "active_project_id": "proj_mozhe",
        "active_project_dir": "/home/user/墨者",
        "active_work_mode": "code",
        "active_segment_id": "seg_x",
    }
    writes = []
    monkeypatch.setattr(sm, "_read_metadata", lambda sid, cache_bust=False: dict(metadata))
    monkeypatch.setattr(sm, "_enqueue_write", lambda sid, meta, **kw: writes.append(dict(meta)))
    request = AgentRequest(
        request_id="r1", channel_id="web", session_id="s-active",
        params={"project_id": "proj_mozi", "project_dir": "/home/user/墨子"},
        metadata={},
    )
    effective = sm.sync_session_request_metadata(
        session_id="s-active", channel_id="web", mode="agent.work.normal",
        project_dir="/home/user/墨子", project_id="proj_mozi", work_mode="work",
        is_chat_turn=False,
    )
    assert effective == "/home/user/墨者"
    assert metadata["project_id"] == "proj_mozi"
    assert metadata["active_project_id"] == "proj_mozhe"


def test_project_scope_rail_blocks_cross_project_writes(tmp_path):
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ToolCallInputs
    from jiuwenswarm.agents.harness.common.rails.project_scope_rail import ProjectScopeRail

    rail = ProjectScopeRail(language="cn")
    active = tmp_path / "mozhe"
    other = tmp_path / "mozi"
    active.mkdir(); other.mkdir()
    rail.configure(roots=[str(active)], project_id="proj_mozhe", project_name="墨者")

    def make_ctx(tool, args):
        return AgentCallbackContext(
            agent=None,
            inputs=ToolCallInputs(
                tool_call=SimpleNamespace(id=f"call-{tool}"),
                tool_name=tool,
                tool_args=args,
            ),
        )

    blocked = make_ctx("write_file", {"file_path": str(other / "docs" / "x.md"), "content": "x"})
    asyncio.run(rail.before_tool_call(blocked))
    assert blocked.extra.get("_skip_tool") is True
    assert "project.scope" in str(blocked.inputs.tool_result)
    assert "墨者" in str(blocked.inputs.tool_msg.content)

    allowed = make_ctx("write_file", {"file_path": str(active / "docs" / "x.md"), "content": "x"})
    asyncio.run(rail.before_tool_call(allowed))
    assert allowed.extra.get("_skip_tool") is None

    # Read-only tools are not blocked.
    read = make_ctx("read_file", {"file_path": str(other / "README.md")})
    asyncio.run(rail.before_tool_call(read))
    assert read.extra.get("_skip_tool") is None


def test_task_ledger_isolates_projects_and_migrates_schema(tmp_path):
    from jiuwenswarm.server.runtime import task_ledger as tl

    ws = tmp_path
    # Simulate an old DB without project_id; first connect migrates the column.
    db = tl.ledger_path(ws)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, route TEXT, title TEXT, "
        "goal TEXT, acceptance TEXT, status TEXT NOT NULL DEFAULT 'active', next_step TEXT, "
        "created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, closed_at INTEGER)"
    )
    conn.commit(); conn.close()
    tl._INITIALIZED_PATHS.discard(str(db))

    t1 = tl.create_task(ws, "s1", title="墨子任务", route="work", project_id="proj_mozi", now=1)
    t2 = tl.create_task(ws, "s1", title="墨者任务", route="code", project_id="proj_mozhe", now=2)
    assert t1["project_id"] == "proj_mozi" and t2["project_id"] == "proj_mozhe"
    assert tl.get_active_task(ws, "s1", project_id="proj_mozi")["title"] == "墨子任务"
    assert tl.get_active_task(ws, "s1", project_id="proj_mozhe")["title"] == "墨者任务"
    assert "墨者任务" in tl.task_context(ws, "s1", project_id="proj_mozhe")
    assert "墨子任务" not in tl.task_context(ws, "s1", project_id="proj_mozhe")

    # Same project + same route continues; different route creates a new task for that project.
    t3 = tl.upsert_task_for_turn(ws, "s1", "继续", route="code", project_id="proj_mozhe", now=3)
    assert t3["id"] == t2["id"]
    # Events without project_id resolve session metadata; none -> no cross-project fallback.
    tl.observe_harness_event(ws, "s1", "chat.final", {"content": "x"}, project_id="proj_mozi")
    assert tl.get_active_task(ws, "s1", project_id="proj_mozi") is not None


def test_coding_memory_project_id_key_migration_and_links(tmp_path):
    from jiuwenswarm.common.coding_memory_paths import (
        legacy_coding_memory_project_name,
        resolve_coding_memory_project_name,
        resolve_project_coding_memory_dir,
    )

    project_dir = "/home/user/墨者"
    legacy_name = legacy_coding_memory_project_name(project_dir)
    assert legacy_name.startswith("墨者-")
    new_name = resolve_coding_memory_project_name(project_dir, project_id="proj_5a460502")
    assert new_name == "project-proj_5a460502"
    assert resolve_coding_memory_project_name(project_dir) == legacy_name

    workspace = tmp_path / "agent_workspace"
    legacy_dir = workspace / "coding_memory" / legacy_name
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "MEMORY.md").write_text("# old index\n- point", encoding="utf-8")
    (legacy_dir / "rule.md").write_text("---\nname: old-rule\n---\n旧规则：先对齐基座再改代码", encoding="utf-8")
    new_dir = Path(resolve_project_coding_memory_dir(
        agent_workspace_dir=workspace, project_dir=project_dir, project_id="proj_5a460502",
    ))
    assert new_dir.name == "project-proj_5a460502"
    assert (new_dir / "MEMORY.md").read_text(encoding="utf-8").startswith("# old index")
    assert (legacy_dir / "rule.md").exists()

    from jiuwenswarm.common import project_links as links
    original_links_path = links.links_path
    try:
        links.links_path = lambda: tmp_path / "project_links.json"
        links.link_projects("proj_mozi", "proj_mozhe", purpose="共享体系设计原则")
        assert links.linked_project_ids("proj_mozhe") == ["proj_mozi"]
        assert links.linked_project_links("proj_mozhe")[0]["purpose"] == "共享体系设计原则"
        assert links.unlink_projects("proj_mozhe", "proj_mozi") is True
        assert links.linked_project_ids("proj_mozhe") == []
    finally:
        links.links_path = original_links_path


def test_coding_memory_rail_linked_query_labels_source(tmp_path):
    from jiuwenswarm.server.runtime.agent_adapter.interface_code import CodingMemoryRail

    linked_dir = tmp_path / "linked_memory"
    linked_dir.mkdir()
    (linked_dir / "principle.md").write_text(
        "---\nname: 墨子体系原则\n---\n先对齐哲学基座，再实现动作原语。\n",
        encoding="utf-8",
    )
    rail = object.__new__(CodingMemoryRail)
    rail._linked_projects = [{
        "project_id": "proj_mozi",
        "project_name": "墨子",
        "memory_dir": str(linked_dir),
    }]
    text = rail._linked_memory_context("请对齐哲学基座和动作原语")
    assert "关联项目：墨子" in text
    assert "先对齐哲学基座" in text
    assert rail._linked_memory_context("完全无关的天气问题") == ""


def test_prepare_history_stamps_active_project(monkeypatch):
    import jiuwenswarm.server.runtime.session.session_metadata as sm
    from jiuwenswarm.server.runtime.session.session_history import prepare_history_record

    meta = {
        "session_id": "s-hist",
        "project_id": "proj_mozi",
        "project_dir": "/home/user/墨子",
        "work_mode": "work",
        "active_project_id": "proj_mozhe",
        "active_project_dir": "/home/user/墨者",
        "active_work_mode": "code",
        "active_segment_id": "seg_x",
    }
    monkeypatch.setattr(sm, "get_session_metadata", lambda sid, **kw: dict(meta))
    prepared = prepare_history_record(
        session_id="s-hist", request_id="r1", channel_id="web",
        role="user", content="改墨者", timestamp=time.time(),
    )
    assert prepared is not None
    assert prepared.record["project_id"] == "proj_mozhe"
    assert prepared.record["segment_id"] == "seg_x"


def test_meta_project_hint_parse_and_menu(monkeypatch, tmp_path):
    from jiuwenswarm.server.runtime import companion_pipeline as cp

    d = cp.parse_meta_decision(
        json.dumps({
            "route": "code", "why": "改代码", "confidence": 0.9,
            "task_hint": "优化墨者项目", "project_hint": "墨者",
            "skill_hints": ["safe-change"],
        }, ensure_ascii=False),
        "继续优化墨者项目", "s-hint",
    )
    assert d["project_hint"] == "墨者"
    assert "project_hint" in cp._META_SYSTEM
    assert cp.fallback_decision("改代码", "s-x")["project_hint"] == ""

    monkeypatch.setattr(cp, "_project_menu_for_meta", lambda session_id="": "- 墨者（project_id=proj_mozhe）[当前]")
    seen = {}

    async def fake_llm(messages, **kwargs):
        seen["messages"] = messages
        return json.dumps({
            "route": "code", "why": "改墨者", "confidence": 0.95,
            "project_hint": "墨者", "skill_hints": ["safe-change"],
        }, ensure_ascii=False)

    sid = "s-proj-menu"
    cp._LAST_ROUTE.pop(sid, None); cp._ROUTE_HISTORY.pop(sid, None)
    out = asyncio.run(cp.meta_decide("继续优化墨者", sid, llm=fake_llm, workspace=tmp_path))
    assert out["project_hint"] == "墨者"
    assert "项目菜单" in seen["messages"][1]["content"]
    assert "墨者" in seen["messages"][1]["content"]


def test_entry_handle_resolves_project_before_task_ledger(monkeypatch, tmp_path):
    import asyncio as _asyncio
    from jiuwenswarm.server.runtime import companion_pipeline as cp
    from jiuwenswarm.server.runtime import project_scope as ps

    state = {"project_id": "proj_mozi"}

    async def fake_meta_decide(text, session_id="", **kwargs):
        return {
            "route": "code", "by": "meta", "why": "改墨者", "confidence": 0.95,
            "task_hint": "优化墨者项目", "project_hint": "墨者", "skill_hints": ["safe-change"],
        }

    resolution = ps.ProjectResolution(
        action="switch", project_id="proj_mozhe", project_dir="/home/user/墨者",
        project_name="墨者", work_mode="code", source="explicit_text", confidence=0.98,
        reason="显式项目名：墨者", from_project_id="proj_mozi", from_project_dir="/home/user/墨子",
    )
    applied = []

    def fake_resolve(text, session_id=None, **kwargs):
        return resolution

    def fake_apply(session_id, res, text=""):
        applied.append((session_id, res.project_id))
        state["project_id"] = res.project_id
        return {"active_project_id": res.project_id}

    captured_tasks = []

    def fake_upsert(ws, session_id, text, **kwargs):
        captured_tasks.append(kwargs)
        return {}

    monkeypatch.setattr(cp, "meta_decide", fake_meta_decide)
    monkeypatch.setattr(ps, "resolve_project_switch", fake_resolve)
    monkeypatch.setattr(ps, "apply_project_switch", fake_apply)
    monkeypatch.setattr(cp, "_active_project_id_for_session", lambda sid: state["project_id"])
    monkeypatch.setattr(cp, "upsert_task_for_turn", fake_upsert)
    monkeypatch.setattr(cp, "_notify_step", lambda *a, **k: _asyncio.sleep(0))

    out = _asyncio.run(cp.entry_handle("继续优化墨者项目", "s-entry", workspace=tmp_path))
    assert out["route"] == "code"
    assert applied == [("s-entry", "proj_mozhe")]
    assert captured_tasks and captured_tasks[0]["project_id"] == "proj_mozhe"
    assert out["decision"]["project_resolution"]["action"] == "switch"


def test_web_rebind_project_switches_active_segment(monkeypatch):
    import asyncio as _asyncio
    from types import SimpleNamespace
    from jiuwenswarm.common.schema.agent import AgentRequest
    from jiuwenswarm.server.handlers import session as sh
    from jiuwenswarm.server.runtime.session import project_store as ps_store
    from jiuwenswarm.server.runtime.session import session_metadata as sm

    project = _project("proj_mozhe", "墨者", "/home/user/墨者", "code")
    monkeypatch.setattr(sh, "get_session_metadata", lambda sid: {"session_id": sid, "project_id": "proj_mozi", "project_dir": "/home/user/墨子"})
    monkeypatch.setattr(ps_store, "get_project_by_id", lambda pid, cache_bust=True: project if pid == "proj_mozhe" else None)
    monkeypatch.setattr(ps_store, "list_projects", lambda **kw: [])
    monkeypatch.setattr(ps_store, "project_workspace_snapshot", lambda p: {"cwd": p.project_dir, "workspace_roots": [p.project_dir]})
    captured = {}

    def fake_switch(**kwargs):
        captured.update(kwargs)
        return {
            "active_project_id": kwargs["project_id"],
            "active_project_dir": kwargs["project_dir"],
            "active_segment_id": "seg_new",
        }

    monkeypatch.setattr(sm, "switch_session_active_project", fake_switch)
    sent = []

    class _Sink:
        async def send_response(self, resp):
            sent.append(resp)

    ctx = SimpleNamespace(
        request=AgentRequest(
            request_id="r-web-switch", channel_id="web", session_id="s-web",
            params={"project_id": "proj_mozhe", "project_dir": "/home/user/墨者", "reason": "web selector"},
            metadata={},
        ),
        sink=_Sink(),
    )
    _asyncio.run(sh.handle_session_rebind_project(ctx))
    assert len(sent) == 1 and sent[0].ok is True
    assert sent[0].payload["active_project_id"] == "proj_mozhe"
    assert sent[0].payload["active_project_dir"] == "/home/user/墨者"
    assert sent[0].payload["active_segment_id"] == "seg_new"
    assert captured["session_id"] == "s-web"
    assert captured["source"] == "explicit_web"
    assert captured["reason"] == "web selector"


def test_multi_project_segment_detection(monkeypatch):
    from jiuwenswarm.agents.harness.common import session_ops_service as service
    from jiuwenswarm.server.runtime.session import session_metadata

    monkeypatch.setattr(
        session_metadata,
        "get_session_metadata",
        lambda *args, **kwargs: {
            "project_segments": [
                {"project_id": "proj_a", "project_dir": "/a"},
                {"project_id": "proj_b", "project_dir": "/b"},
            ]
        },
    )
    assert service._has_multiple_project_segments("sid") is True

    monkeypatch.setattr(
        session_metadata,
        "get_session_metadata",
        lambda *args, **kwargs: {
            "project_segments": [
                {"project_id": "proj_a", "project_dir": "/a"},
                {"project_id": "proj_a", "project_dir": "/a"},
            ]
        },
    )
    assert service._has_multiple_project_segments("sid") is False


@pytest.mark.asyncio
async def test_multi_project_warmup_bypasses_unscoped_checkpoint(monkeypatch):
    from jiuwenswarm.agents.harness.common import session_ops_service as service
    from jiuwenswarm.runtime import context_checkpointer
    from jiuwenswarm.server.runtime.session import context_snapshot

    class FakeSession:
        def get_state(self, key=None):
            return {"version": 2}

    session = FakeSession()
    engine = SimpleNamespace(get_context=lambda **kwargs: None)
    agent = SimpleNamespace(react_agent=SimpleNamespace(
        context_engine=engine,
        _config=SimpleNamespace(context_processors=[]),
    ))
    monkeypatch.setattr(service, "resolve_live_agent_session", lambda *args: session)
    monkeypatch.setattr(service, "_has_multiple_project_segments", lambda sid: True)
    monkeypatch.setattr(context_snapshot, "has_checkpoint_reference", lambda session: True)
    monkeypatch.setattr(context_checkpointer, "bind_context_checkpoint", lambda *args: None)
    restore_checkpoint = AsyncMock(return_value=True)
    monkeypatch.setattr(context_snapshot, "restore_checkpoint_context", restore_checkpoint)
    replay = AsyncMock(return_value=True)
    monkeypatch.setattr(service, "_restore_history_prefix", replay)

    assert await service.warmup_session_context(deep_agent=agent, session_id="multi-seg")
    assert restore_checkpoint.await_count == 0
    assert replay.await_count == 1


def test_refresh_coding_memory_links_reaches_plugin_mounted_rail(monkeypatch, tmp_path):
    """agent-memory-plugin mounts its own JiuwenMemoryCodingRail; links must reach it."""
    from jiuwenswarm.server.runtime.agent_adapter.interface_deep import JiuWenSwarmDeepAdapter
    from jiuwenswarm.common import project_links as links_mod
    from jiuwenswarm.common import paths as paths_mod
    from jiuwenswarm.server.runtime.session import project_store

    class FakeRail:
        def __init__(self):
            self.received = None

        def set_linked_projects(self, links):
            self.received = links

    plugin_rail = FakeRail()
    binding = SimpleNamespace(runtime=SimpleNamespace(resources=[plugin_rail, object()]))
    adapter = JiuWenSwarmDeepAdapter.__new__(JiuWenSwarmDeepAdapter)
    adapter._coding_memory_rail = None
    adapter._plugin_runtime_manager = SimpleNamespace(bindings={"agent-memory-plugin": binding})
    adapter._active_project_id = "proj_5a460502"
    adapter._agent_workspace_dir = str(tmp_path / "workspace")

    monkeypatch.setattr(paths_mod, "get_agent_root_dir", lambda: tmp_path / "agent")
    monkeypatch.setattr(links_mod, "linked_project_ids", lambda pid: ["proj_33dec17b"] if pid == "proj_5a460502" else [])
    monkeypatch.setattr(
        project_store, "get_project_by_id",
        lambda pid, cache_bust=False: _project("proj_33dec17b", "墨子", "/home/user/墨子", "work"),
    )
    adapter._refresh_coding_memory_links()

    assert plugin_rail.received and len(plugin_rail.received) == 1
    item = plugin_rail.received[0]
    assert item["project_id"] == "proj_33dec17b"
    assert item["project_name"] == "墨子"
    dirs = item["memory_dirs"]
    assert any(path.endswith("memory/managed-http/memory/墨子-c57791ad9497") for path in dirs)
    assert any(path.endswith("memory/managed-http/memory/project-proj_33dec17b") for path in dirs)


@pytest.mark.asyncio
async def test_restore_limit_honors_disabled_legacy_migration(monkeypatch):
    """Large-history restore-limit fallback must not enter paged LLM migration
    when MOZI_LEGACY_CONTEXT_MIGRATION=off; it should rebuild directly."""
    from jiuwenswarm.agents.harness.common import session_ops_service as service
    from jiuwenswarm.server.runtime.session import context_migration, session_history, session_metadata

    monkeypatch.setenv("MOZI_LEGACY_CONTEXT_MIGRATION", "off")
    monkeypatch.setattr(session_history, "pending_history_records", lambda sid: False)

    def raise_limit(*args, **kwargs):
        from jiuwenswarm.server.runtime.session.history_replay import HistoryReplayError
        raise HistoryReplayError("History context exceeds the restore budget", code="HISTORY_RESTORE_LIMIT")

    monkeypatch.setattr(service, "read_history_replay", raise_limit)
    records = [
        {"role": "user", "content": "hello", "request_id": "r1", "project_id": "p1"},
        {"role": "assistant", "content": "hi", "request_id": "r1", "project_id": "p1"},
    ]
    monkeypatch.setattr(service, "load_history_records", lambda sid: records)
    monkeypatch.setattr(session_metadata, "get_session_metadata", lambda *a, **k: {})
    migrate = AsyncMock()
    monkeypatch.setattr(context_migration, "migrate_history_context", migrate)
    monkeypatch.setattr(service, "_fork_source_for_session", lambda sid, recs: None)
    built = [object()]

    class FakeContext:
        def context_id(self):
            return "default_context_id"

    created = {}
    async def fake_create_context(*, session, processors, history_messages):
        created["messages"] = list(history_messages)

    engine = SimpleNamespace(
        create_context=fake_create_context,
        get_context=lambda **kwargs: FakeContext(),
        save_contexts=AsyncMock(),
    )
    session = SimpleNamespace(get_state=lambda k=None: None, update_state=lambda *a, **k: None)
    agent = SimpleNamespace(react_agent=SimpleNamespace(
        context_engine=engine, _config=SimpleNamespace(context_processors=[]),
    ))
    monkeypatch.setattr(service, "_build_context_messages_from_history", lambda recs: (built, 0))
    ok = await service._restore_history_prefix(
        agent, "sid-restore-limit", agent.react_agent, engine, session, None, "",
        None, False,
    )
    assert ok is True
    assert created["messages"] == built
    assert migrate.await_count == 0
