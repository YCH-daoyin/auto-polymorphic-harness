# coding: utf-8
"""Phase 5.1 design_bridge 脚手架测试。"""
import asyncio
from pathlib import Path

from jiuwenswarm.server.runtime import design_bridge as db


def _fake_payload(session_id="design_abc"):
    return {
        "project": {"project_id": "default", "name": "默认项目"},
        "session": {"session_id": session_id, "title": "画布 1", "project_id": "default"},
        "graph": {"graph_id": "g1"},
    }


def test_handoff_roundtrip(tmp_path: Path):
    payload = _fake_payload()
    rec = db.record_handoff(tmp_path, "parent-1", payload)
    assert rec["design_session_id"] == "design_abc"
    assert rec["graph_id"] == "g1"
    assert rec["project_id"] == "default"
    got = db.get_handoff(tmp_path, "parent-1")
    assert got and got["design_session_id"] == "design_abc"
    assert db.get_handoff(tmp_path, "missing") is None


def test_create_handoff_requires_prompt(tmp_path: Path):
    async def create_fn(request, params):
        raise AssertionError("should not be called")

    out = asyncio.run(db.create_design_handoff("p1", "  ", workspace=tmp_path, create_fn=create_fn))
    assert out == {"ok": False, "error": "prompt is required", "code": "BAD_REQUEST"}
    out2 = asyncio.run(db.create_design_handoff("", "画一张海报", workspace=tmp_path, create_fn=create_fn))
    assert out2["ok"] is False and out2["code"] == "BAD_REQUEST"


def test_create_handoff_records_mapping(tmp_path: Path):
    calls = []

    async def create_fn(request, params):
        calls.append((request.channel_id, params))
        return _fake_payload(), None, None

    out = asyncio.run(
        db.create_design_handoff(
            "p1", "画一张海报", model_name="m1", workspace=tmp_path, create_fn=create_fn
        )
    )
    assert out["ok"] is True and out["session"]["session_id"] == "design_abc"
    assert calls[0][1] == {"prompt": "画一张海报", "model_name": "m1"}
    assert db.get_handoff(tmp_path, "p1")["design_session_id"] == "design_abc"
    # 首次创建返回也要带顶层 design_session_id（与复用路径同形），否则
    # _apply_design_handoff 取不到 id、首轮 design 改道静默退回 work。
    assert out["design_session_id"] == "design_abc"
    assert out["graph_id"] == "g1"
    assert out["project_id"] == "default"


def test_create_handoff_propagates_error_without_recording(tmp_path: Path):
    async def create_fn(request, params):
        return None, "boom", "INTERNAL_ERROR"

    out = asyncio.run(db.create_design_handoff("p1", "画海报", workspace=tmp_path, create_fn=create_fn))
    assert out["ok"] is False and out["error"] == "boom" and out["code"] == "INTERNAL_ERROR"
    assert db.get_handoff(tmp_path, "p1") is None


def test_handoff_path_under_memory(tmp_path: Path):
    assert db.handoff_path(tmp_path) == tmp_path / "memory" / "design_handoffs.json"


def test_ensure_handoff_reuses_existing(tmp_path: Path):
    calls = []

    async def create_fn(request, params):
        calls.append(params)
        return _fake_payload(), None, None

    first = asyncio.run(
        db.ensure_design_handoff("p1", "画海报", workspace=tmp_path, create_fn=create_fn)
    )
    second = asyncio.run(
        db.ensure_design_handoff("p1", "再改一版", workspace=tmp_path, create_fn=create_fn)
    )
    assert first["ok"] and first["reused"] is False
    assert second["ok"] and second["reused"] is True
    assert second["design_session_id"] == "design_abc"
    assert len(calls) == 1


def test_translate_runtime_event_rewrites_ids():
    from jiuwenswarm.runtime.events import RuntimeEvent

    ev = RuntimeEvent(
        request_id="r1", channel_id="web", session_id="design_abc",
        payload={"event_type": "chat.delta", "session_id": "design_abc", "content": "hi"},
    )
    out = db.translate_runtime_event(ev, "design_abc", "parent-1")
    assert out.session_id == "parent-1"
    assert out.payload["session_id"] == "parent-1"
    assert out.payload["content"] == "hi"
    # 原事件不被原地改动
    assert ev.session_id == "design_abc"
    # 非 design 事件原样返回
    other = RuntimeEvent(request_id="r2", channel_id="web", session_id="parent-1", payload={"x": 1})
    assert db.translate_runtime_event(other, "design_abc", "parent-1") is other


def test_translate_runtime_event_strips_team_fanout_for_chat_events():
    """回流父会话的 chat.* 事件去掉 fan_out_targets，否则 gateway 静默丢弃。"""
    from jiuwenswarm.runtime.events import RuntimeEvent

    fan_out = {"fan_out_targets": [{"intent": "godview"}]}
    chat_ev = RuntimeEvent(
        request_id="r1", channel_id="web", session_id="design_abc",
        payload={"event_type": "chat.final", "session_id": "design_abc", "content": "hi"},
        metadata=dict(fan_out),
    )
    out = db.translate_runtime_event(chat_ev, "design_abc", "parent-1")
    assert out.session_id == "parent-1"
    assert "fan_out_targets" not in (out.metadata or {})
    # 原事件不被原地改动
    assert chat_ev.metadata == fan_out
    # 非 chat.* 的 team 事件保留原路由元数据
    team_ev = RuntimeEvent(
        request_id="r1", channel_id="web", session_id="design_abc",
        payload={"event_type": "team.member", "session_id": "design_abc"},
        metadata=dict(fan_out),
    )
    team_out = db.translate_runtime_event(team_ev, "design_abc", "parent-1")
    assert team_out.metadata == fan_out


def test_auto_handoff_flag(monkeypatch):
    monkeypatch.delenv("MOZI_AUTO_DESIGN_HANDOFF", raising=False)
    assert db.auto_handoff_enabled() is True
    monkeypatch.setenv("MOZI_AUTO_DESIGN_HANDOFF", "off")
    assert db.auto_handoff_enabled() is False


def test_apply_design_handoff_marks_reused_turn_as_followup(tmp_path: Path, monkeypatch):
    """复用隐藏设计会话的父会话轮次 = follow-up（team 层据此接管旧 waiter）。

    首轮不标记；复用轮标记 ``mozi_design_followup``，其他改写保持不变。
    """
    from jiuwenswarm.common import paths as common_utils
    from jiuwenswarm.common.schema.agent import AgentRequest
    from jiuwenswarm.server.agent_ws_server import AgentWebSocketServer
    from jiuwenswarm.server.runtime.session import session_metadata

    monkeypatch.setattr(common_utils, "get_agent_workspace_dir", lambda: str(tmp_path))
    monkeypatch.setattr(session_metadata, "patch_session_metadata", lambda *args, **kwargs: None)

    calls = {"n": 0}

    async def fake_ensure(parent_session_id, text, *, workspace, **kwargs):
        calls["n"] += 1
        return {
            "ok": True,
            "reused": calls["n"] > 1,
            "parent_session_id": parent_session_id,
            "design_session_id": "design_hidden",
            "graph_id": "g1",
            "project_id": "default",
        }

    monkeypatch.setattr(db, "ensure_design_handoff", fake_ensure)

    def _request(request_id: str) -> AgentRequest:
        return AgentRequest(
            request_id=request_id,
            channel_id="web",
            session_id="web_parent",
            metadata={},
            params={"mode": "agent.work.normal"},
            user_id="owner",
        )

    first = _request("req-turn1")
    assert asyncio.run(
        AgentWebSocketServer._apply_design_handoff(
            None, first, "画一张海报", "web_parent", "web"
        )
    ) is True
    assert first.session_id == "design_hidden"
    assert first.params["mode"] == "team.design"
    assert first.metadata["mozi_design_session_id"] == "design_hidden"
    assert "mozi_design_followup" not in first.metadata

    second = _request("req-turn2")
    assert asyncio.run(
        AgentWebSocketServer._apply_design_handoff(
            None, second, "再改一版", "web_parent", "web"
        )
    ) is True
    assert second.metadata["mozi_design_followup"] is True
    assert second.metadata["mozi_design_parent_session_id"] == "web_parent"
    assert second.session_id == "design_hidden"
    assert second.params["mode"] == "team.design"


def test_design_round_cleanup_does_not_clear_newer_round_guard():
    """旧轮 bindings 的 cleanup 不得关掉新轮已置位的 conversation_round_active。"""
    from types import SimpleNamespace

    from jiuwenswarm.server.runtime.design.team_bridge import _DesignRoundBindings

    spawner = SimpleNamespace(conversation_round_active=True)
    context = SimpleNamespace(spawner=spawner)
    old_bindings = _DesignRoundBindings(context)
    spawner._design_round_bindings_owner = old_bindings

    # 新轮绑定覆盖 owner 并置位守卫
    new_bindings = _DesignRoundBindings(context)
    spawner._design_round_bindings_owner = new_bindings
    spawner.conversation_round_active = True

    old_bindings.cleanup()
    assert spawner.conversation_round_active is True

    new_bindings.cleanup()
    assert spawner.conversation_round_active is False
    assert spawner._design_round_bindings_owner is None


def test_apply_design_handoff_first_turn_uses_created_session(tmp_path: Path, monkeypatch):
    """新父会话首轮 design 改道：create 返回 payload 只有嵌套 session_id 时也要成功。"""
    from jiuwenswarm.common import paths as common_utils
    from jiuwenswarm.common.schema.agent import AgentRequest
    from jiuwenswarm.server.agent_ws_server import AgentWebSocketServer
    from jiuwenswarm.server.runtime.gateway_adapter import designer_adapter
    from jiuwenswarm.server.runtime.session import session_metadata

    monkeypatch.setattr(common_utils, "get_agent_workspace_dir", lambda: str(tmp_path))
    monkeypatch.setattr(session_metadata, "patch_session_metadata", lambda *args, **kwargs: None)

    async def fake_create(request, params):
        return _fake_payload("design_new_001"), None, None

    monkeypatch.setattr(designer_adapter, "_create_design_workspace_once", fake_create)

    request = AgentRequest(
        request_id="req-first",
        channel_id="web",
        session_id="web_brand_new",
        metadata={},
        params={"mode": "agent.work.normal"},
        user_id="owner",
    )
    assert asyncio.run(
        AgentWebSocketServer._apply_design_handoff(
            None, request, "画一张海报", "web_brand_new", "web"
        )
    ) is True
    assert request.session_id == "design_new_001"
    assert request.params["mode"] == "team.design"
    assert request.metadata["mozi_design_session_id"] == "design_new_001"
    assert "mozi_design_followup" not in request.metadata
    assert db.get_handoff(tmp_path, "web_brand_new")["design_session_id"] == "design_new_001"


def test_apply_design_handoff_settles_parent_admission(tmp_path: Path, monkeypatch):
    """改道到隐藏设计会话后，父会话的 admission 不能一直停在 accepted。"""
    from jiuwenswarm.common import paths as common_utils
    from jiuwenswarm.common.schema.agent import AgentRequest
    from jiuwenswarm.server.agent_ws_server import AgentWebSocketServer
    from jiuwenswarm.server.execution_state import SessionExecutionStateStore
    from jiuwenswarm.server.runtime.session import lifecycle
    from jiuwenswarm.server.runtime.session import session_metadata

    monkeypatch.setattr(common_utils, "get_agent_workspace_dir", lambda: str(tmp_path))
    monkeypatch.setattr(lifecycle, "get_agent_sessions_dir", lambda: tmp_path / "sessions")
    monkeypatch.setattr(session_metadata, "patch_session_metadata", lambda *args, **kwargs: None)

    store = SessionExecutionStateStore()
    accepted = store.apply(
        session_id="web_parent", execution_id="admission:req-dh", request_id="req-dh",
        owner_instance="front", state="accepted",
    )
    assert accepted.is_processing is True

    async def fake_ensure(parent_session_id, text, *, workspace, **kwargs):
        return {
            "ok": True, "reused": False, "parent_session_id": parent_session_id,
            "design_session_id": "design_hidden", "graph_id": "g1", "project_id": "default",
        }

    monkeypatch.setattr(db, "ensure_design_handoff", fake_ensure)
    request = AgentRequest(
        request_id="req-dh", channel_id="web", session_id="web_parent", metadata={},
        params={"mode": "agent.work.normal"}, user_id="owner",
    )
    published = []

    class _Host:
        _worker_dispatcher = type("_D", (), {
            "_publish_committed_state": lambda _self, projection, **kw: published.append((projection, kw)),
        })()

    assert asyncio.run(
        AgentWebSocketServer._apply_design_handoff(_Host(), request, "画一张海报", "web_parent", "web")
    ) is True
    assert request.session_id == "design_hidden"
    after = SessionExecutionStateStore().get("web_parent")
    assert after is not None
    assert after.execution_id == "admission:req-dh"
    assert after.state == "claimed"
    assert after.is_processing is False and after.has_unfinished is False
    # The settled idle revision must be published so clients/replay see it.
    assert len(published) == 1
    assert published[0][0].revision == after.revision
    assert published[0][0].is_processing is False
    assert published[0][1]["request_id"] == "req-dh"
