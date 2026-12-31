# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""T2.5a 后端单测：feedback 去重 + _handle_proactive_feedback association 分支。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from jiuwenswarm.gateway.cron.feedback_stats_cron import count_valid_feedback


def test_count_valid_feedback_dedup_by_source_ref(tmp_path) -> None:
    p = tmp_path / "association_feedback.jsonl"
    records = [
        {"type": "like", "source_ref": "ref1", "ts": "t1"},
        {"type": "like", "source_ref": "ref1", "ts": "t2"},  # 重复 source_ref
        {"type": "ignore", "source_ref": "ref1", "ts": "t3"},  # 重复 source_ref
        {"type": "like", "source_ref": "ref2", "ts": "t4"},
        {"type": "bad", "source_ref": "ref3", "ts": "t5"},  # 非法 type
        {"type": "like", "source_ref": "", "ts": "t6"},  # 空 source_ref
    ]
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    assert count_valid_feedback(p) == 2  # ref1 + ref2，去重后只算 2 次


def _make_server():
    from jiuwenswarm.server import agent_ws_server

    server = object.__new__(agent_ws_server.AgentWebSocketServer)
    return server


def test_handle_proactive_feedback_association_branch() -> None:
    from jiuwenswarm.server import agent_ws_server

    server = _make_server()
    request = SimpleNamespace(
        request_id="rid-1",
        channel_id="web",
        params={
            "feedback_kind": "association",
            "feedback_type": "like",
            "source_ref": "event:2026-11-03T00:00:00+00:00",
        },
    )
    send_lock = asyncio.Lock()

    with patch.object(
        agent_ws_server, "encode_agent_response_for_wire", return_value=b"wire"
    ), patch.object(agent_ws_server, "send_wire_payload", new=AsyncMock()) as mock_send, patch(
        "openjiuwen.core.foundation.llm.semantic_router.record_association_feedback"
    ) as mock_record:
        asyncio.run(server._handle_proactive_feedback(None, request, send_lock))

    # association 分支调 record_association_feedback(like, source_ref)
    mock_record.assert_called_once_with("like", "event:2026-11-03T00:00:00+00:00")
    mock_send.assert_awaited_once()


def test_handle_proactive_feedback_default_branch() -> None:
    from jiuwenswarm.server import agent_ws_server

    server = _make_server()
    request = SimpleNamespace(
        request_id="rid-2",
        channel_id="web",
        params={"rec_id": "rec-1", "feedback_type": "explicit_like"},
    )
    send_lock = asyncio.Lock()

    with patch.object(
        agent_ws_server, "encode_agent_response_for_wire", return_value=b"wire"
    ), patch.object(agent_ws_server, "send_wire_payload", new=AsyncMock()), patch(
        "jiuwenswarm.agents.harness.common.recommendation.feedback_collector.record_explicit_feedback"
    ) as mock_record:
        asyncio.run(server._handle_proactive_feedback(None, request, send_lock))

    # 默认分支（无 feedback_kind）走推荐反馈 record_explicit_feedback
    mock_record.assert_called_once()
