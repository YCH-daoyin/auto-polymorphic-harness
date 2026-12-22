from __future__ import annotations

import pytest

from openjiuwen_protocol.message import Message
from gateway.channel_manager.web.web_connect import WebChannel


@pytest.mark.parametrize(
    ("event_name", "payload"),
    [
        (
            "personal_context.context.start",
            {"event_type": "personal_context.context.start", "context_ready": True},
        ),
        (
            "personal_context.context.nodes",
            {
                "event_type": "personal_context.context.nodes",
                "nodes": [{"id": "page:description.md"}],
            },
        ),
        (
            "personal_context.context.edges",
            {
                "event_type": "personal_context.context.edges",
                "edges": [
                    {
                        "source": "page:description.md",
                        "target": "page:sources/description.md",
                    }
                ],
            },
        ),
        (
            "personal_context.context.end",
            {
                "event_type": "personal_context.context.end",
                "node_count": 3,
                "edge_count": 2,
            },
        ),
    ],
)
def test_personal_context_structure_events_preserve_complete_payload(
    event_name: str,
    payload: dict[str, object],
) -> None:
    message = Message(
        id="personal-context-structure",
        type="event",
        channel_id="web",
        session_id="personal-context-session",
        params={},
        timestamp=0.0,
        ok=True,
        payload=payload,
    )

    assert WebChannel._build_event_payload(message, event_name) == {
        **payload,
        "session_id": "personal-context-session",
    }


def test_chat_route_event_preserves_probe_fields() -> None:
    """实时探针依赖 chat.route 的完整字段，不能被 payload 裁剪砍掉。"""
    payload = {
        "event_type": "chat.route",
        "session_id": "web_parent",
        "route": "design",
        "why": "画布/海报类请求",
        "confidence": 0.86,
        "sticky": False,
        "by": "meta",
        "task_hint": "",
    }
    message = Message(
        id="req-route-1",
        type="event",
        channel_id="web",
        session_id="web_parent",
        params={},
        timestamp=0.0,
        ok=True,
        payload=payload,
    )
    out = WebChannel._build_event_payload(message, "chat.route")
    assert out["route"] == "design"
    assert out["why"] == "画布/海报类请求"
    assert out["confidence"] == 0.86
    assert out["sticky"] is False
    assert out["by"] == "meta"


def test_chat_route_step_event_preserves_fields() -> None:
    payload = {"event_type": "chat.route.step", "session_id": "web_parent", "route": "design", "index": 2, "label": "主 LLM", "total": 5}
    message = Message(
        id="req-route-2", type="event", channel_id="web", session_id="web_parent",
        params={}, timestamp=0.0, ok=True, payload=payload,
    )
    out = WebChannel._build_event_payload(message, "chat.route.step")
    assert out["index"] == 2 and out["route"] == "design" and out["label"] == "主 LLM" and out["total"] == 5
