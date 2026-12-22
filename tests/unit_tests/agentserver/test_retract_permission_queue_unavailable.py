# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""止铁：permissions 关闭时，带工具的轮次被误当「中断」并 `chat.retract` 撤回。

现场（17:19:32，agent/.logs/gateway.log）：
    WARNING [StreamEventRail] retract cause=permission_queue_unavailable: ...
    WARNING [StreamEventRail] chat.retract emitted: session=default request_id=- ...
    ERROR   ... retract cleanup failed ...
    WARNING ... cleanup degraded, NOT quarantining ...

定性：这是**独立于昨晚那条**的另一条路径——
- 昨晚：`interrupt_cleanup_store_unavailable`（queue 在，清理时取不到 store）；
- 今晚：`permission_queue_unavailable`（**根本没有 queue**，`permissions.enabled: false`）。

改法：`queue is None` 且结果带权限交互时，**只 warning + return**：不 `chat.retract`、
不调 `_cancel_interruption_snapshot`、不清理。理由：权限未启用时不存在需要清理的权限状态，
撤回属误伤。`interrupt_cleanup_incomplete` 的隔离语义不受影响（另一条路径）。

断言口径：看**帧类型列表里有没有 `chat.retract`**，不看异常。
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from openjiuwen.core.single_agent.rail.base import InvokeInputs

from jiuwenswarm.agents.harness.common.rails.stream_event_rail import (
    JiuSwarmStreamEventRail,
)


class _FakeSession:
    def __init__(self) -> None:
        self.written: list = []
        self.state_updates: list = []

    def update_state(self, value) -> None:  # noqa: ANN001
        self.state_updates.append(value)

    async def write_stream(self, output) -> None:  # noqa: ANN001
        self.written.append(output)


def _ctx(*, session_id: str = "conv-tool", result=None):
    session = _FakeSession()
    inputs = InvokeInputs(query="帮我查一下", conversation_id=session_id)
    inputs.result = result if result is not None else {"content": "ok"}
    ctx = SimpleNamespace(
        inputs=inputs,
        extra={JiuSwarmStreamEventRail._SID_KEY: session_id},
        session=session,
    )
    return ctx, session


def _types(session) -> list[str]:
    return [getattr(item, "type", "") for item in session.written]


# 权限关闭时，带 tool_invocation_key 的结果也会走到这个分支（现场就是这么触发的）。
_PERMISSION_RESULT = {
    "content": "",
    "metadata": {"tool_invocation_key": {"tool_name": "write_file", "seq": 1}},
}


async def test_no_chat_retract_when_permission_queue_absent(caplog):
    """红灯用例：改前这里会发 chat.retract（把用户内容撤回）。"""
    rail = JiuSwarmStreamEventRail(root_permission_queue=None)
    ctx, session = _ctx(result=_PERMISSION_RESULT)

    with caplog.at_level(logging.WARNING):
        await rail._project_complete_interruption(ctx)

    types = _types(session)
    # ① 核心断言：不得出现撤回帧（改前这里红）
    assert "chat.retract" not in types, f"误撤回：写了 {types}"
    # ② 本轮不失败：不发 error 帧
    assert "error" not in types, f"本轮被标记失败：{types}"
    # ③ 不隔离
    assert "conv-tool" not in rail._quarantined_sessions
    # ④ 降级不静默：warning 仍在，且带真实 session
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "permission_queue_unavailable" in m and "session=conv-tool" in m for m in messages
    ), messages


async def test_no_frames_written_when_result_has_no_permission_interaction():
    """对照：结果里没有权限交互时，同样什么都不做（现有行为）。"""
    rail = JiuSwarmStreamEventRail(root_permission_queue=None)
    ctx, session = _ctx(result={"content": "普通回答"})

    await rail._project_complete_interruption(ctx)

    assert _types(session) == []
    assert "conv-tool" not in rail._quarantined_sessions
