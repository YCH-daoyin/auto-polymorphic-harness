# coding: utf-8
"""陪伴入口：回复与历史写入必须成对发生。"""
import asyncio
from types import SimpleNamespace

from jiuwenswarm.server.agent_ws_server import AgentWebSocketServer


def test_companion_entry_writes_history_and_flushes(monkeypatch):
    from jiuwenswarm.server.runtime import companion_pipeline
    from jiuwenswarm.server.runtime.session import session_history

    async def fake_entry(text, session_id, **kwargs):
        return {"route": "companion", "reply": "在呢，怎么啦"}

    monkeypatch.setattr(companion_pipeline, "entry_handle", fake_entry)
    records = []
    monkeypatch.setattr(session_history, "append_history_record", lambda **kw: records.append(kw))
    flushed_calls = []
    monkeypatch.setattr(session_history, "flush_pending_writes", lambda timeout=10: flushed_calls.append(timeout) or True)

    sent = []

    class Dummy:
        async def _send_runtime_event(self, ws, event, send_lock, **kw):
            sent.append(event)
            return True

        async def _emit_chat_route_event(self, ws, request, send_lock, **kw):
            return None

        async def _emit_chat_route_step(self, ws, request, send_lock, **kw):
            return None

    request = SimpleNamespace(
        session_id="sess-1", request_id="req-1", channel_id="web",
        params={"query": "你吃醋不", "mode": "agent.work.normal"}, metadata={}, is_stream=False,
    )
    handled = asyncio.run(
        AgentWebSocketServer._handle_companion_entry(Dummy(), None, request, asyncio.Lock())
    )
    assert handled is True
    assert [r["role"] for r in records] == ["user", "assistant"]
    assert records[0]["session_id"] == "sess-1" and records[0]["content"] == "你吃醋不"
    assert records[1]["event_type"] == "chat.final" and records[1]["content"] == "在呢，怎么啦"
    assert records[0]["mode"] == "agent.work.normal"
    assert flushed_calls == [5.0]
    assert len(sent) == 1 and sent[0].payload["event_type"] == "chat.final"
