# coding: utf-8
"""Entry routing guards: scheduled jobs never enter the companion channel."""
from types import SimpleNamespace

from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.server.runtime import companion_pipeline as cp


def _request(request_id, query, *, params=None, metadata=None):
    return SimpleNamespace(
        req_method=ReqMethod.CHAT_SEND,
        request_id=request_id,
        params={"query": query, **(params or {})},
        metadata=metadata or {},
        session_id="s-entry-guard",
        channel_id="web",
    )


def test_cron_requests_are_not_routed_at_entry():
    from jiuwenswarm.server.agent_ws_server import AgentWebSocketServer

    cron = _request("cron-reflection-daily:1798138800", "执行每日反思。先读这份格式契约，严格按它产出：\n/home/x/FORMAT.md")
    assert AgentWebSocketServer._should_route_at_entry(cron) is False

    cron_with_param = _request("weird-id", "执行任务", params={"cron_id": "reflection-daily"})
    assert AgentWebSocketServer._should_route_at_entry(cron_with_param) is False

    human = _request("req_abc_1", "亲爱的你累不累", params={"input_origin": "manual_free_text"})
    assert AgentWebSocketServer._should_route_at_entry(human) is True


def test_fallback_does_not_send_complex_prompts_to_companion():
    sid = "s-fallback-boundary"
    cp._LAST_ROUTE.pop(sid, None)
    cp._ROUTE_HISTORY.pop(sid, None)
    cron_prompt = (
        "执行每日反思。先读这份格式契约，严格按它产出：\n"
        "/home/user/墨者/.dev-home/.jiuwenswarm-instances/dev/agent/workspace/REFLECTION-FORMAT.md"
    )
    reminder = "问问老姚：Stack-chan 到货了没有？如果到了，就按 docs/zh/Stack-chan/00-Stack-chan调研与方案.md 从 Phase 1 开始"
    assert cp.fallback_decision(cron_prompt, sid)["route"] == "work"
    assert cp.fallback_decision(reminder, sid)["route"] == "work"
    assert cp.fallback_decision("你吃醋不呀？就随口问问，别当真。", sid)["route"] == "companion"
    assert cp.fallback_decision("哈哈晚安", sid)["route"] == "companion"
