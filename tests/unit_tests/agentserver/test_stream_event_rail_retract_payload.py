# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""P2-49: ``chat.retract`` payload must be self-describing (and not a safety claim).

用户可感知 bug：问一句无害的话，回答被替换成「内容已因安全原因撤回」。
定位后确认该文案来自前端对 ``chat.retract`` 的兜底硬编码，而唯一发出点是
``_cancel_interruption_snapshot``（中断/权限快照清理），与内容安全无关。

修复把语义务实下沉到 payload，前端据此渲染（不再需要猜）：
- ``reason``：机制原因（permission_queue_unavailable / ..._projection_invalid / ...）
- ``message``：非安全语义的可读文案
- ``retract_id``：本轮 request_id，前端只覆盖这一轮，不污染历史 assistant 消息（D2 由前端治）

另含 D3：发 retract 必须留一行 warning 日志，否则出事无从定位（此前零埋点）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from openjiuwen.core.single_agent.rail.base import InvokeInputs

from jiuwenswarm.agents.harness.common.rails.permissions.root_context import (
    ROOT_CONTEXT_KEY,
    RootDecisionContext,
)
from jiuwenswarm.agents.harness.common.rails.stream_event_rail import (
    JiuSwarmStreamEventRail,
)


class _FakeSession:
    def __init__(self) -> None:
        self.written: list = []
        self.state_updates: list = []

    def update_state(self, value) -> None:  # noqa: ANN001 - mirror Session API
        self.state_updates.append(value)

    async def write_stream(self, output) -> None:  # noqa: ANN001
        self.written.append(output)


def _build_ctx(*, session_id: str, request_id: str | None) -> tuple[SimpleNamespace, _FakeSession]:
    rail_sid_key = JiuSwarmStreamEventRail._SID_KEY
    session = _FakeSession()
    inputs = InvokeInputs(query="你困不困？", conversation_id=session_id)
    if request_id is not None:
        inputs.run_context = SimpleNamespace(
            extra={
                ROOT_CONTEXT_KEY: RootDecisionContext(
                    session_id=session_id,
                    request_id=request_id,
                    channel_id="web",
                    trusted_turns=(),
                )
            }
        )
    ctx = SimpleNamespace(
        inputs=inputs,
        extra={rail_sid_key: session_id},
        session=session,
    )
    return ctx, session


@pytest.fixture()
def rail(monkeypatch: pytest.MonkeyPatch) -> JiuSwarmStreamEventRail:
    instance = JiuSwarmStreamEventRail(root_permission_queue=None)
    # 本用例只验 payload 语义，权限记录的清理链路另有测试覆盖。
    monkeypatch.setattr(
        instance, "_trusted_cleanup_scope", lambda ctx: (), raising=False
    )
    monkeypatch.setattr(
        instance,
        "_discard_permission_records",
        lambda keys, *, reason: None,
        raising=False,
    )
    return instance


async def test_retract_payload_carries_message_reason_and_retract_id(rail):
    ctx, session = _build_ctx(session_id="conv-1", request_id="req-42")

    await rail._cancel_interruption_snapshot(
        ctx, keys=(), reason="permission_queue_unavailable"
    )

    kinds = [item.type for item in session.written]
    assert kinds == ["chat.retract", "error"], kinds

    payload = session.written[0].payload
    assert payload["reason"] == "permission_queue_unavailable"
    assert payload["retract_id"] == "req-42"
    # 网关对 chat.* 会回填 request_id；这里显式给权威值，避免被回填成 stream message id。
    assert payload["request_id"] == "req-42"
    # 关键回归：文案不得再声称「因安全原因撤回」——那会让用户以为内容被安全拦截。
    assert "安全原因" not in payload["message"]
    assert "撤回" not in payload["message"]
    assert payload["message"] == "本轮回答已中断，请重新发送。"

    # error 帧仍保留技术原因（审批批次无法安全恢复），与展示文案分离。
    assert "审批批次" in session.written[1].payload["error"]


async def test_retract_without_root_context_still_emits_with_empty_retract_id(rail):
    """取不到 request_id 时必须照常发 retract，不能因为取 id 失败而丢帧。"""
    ctx, session = _build_ctx(session_id="conv-2", request_id=None)

    await rail._cancel_interruption_snapshot(
        ctx, keys=(), reason="permission_queue_projection_invalid"
    )

    assert [item.type for item in session.written] == ["chat.retract", "error"]
    payload = session.written[0].payload
    assert payload["retract_id"] == ""
    # 无归属时不塞 request_id，留给网关按既有逻辑回填，避免发空串挡住回填。
    assert "request_id" not in payload
    assert payload["message"] == "本轮回答已中断，请重新发送。"


async def test_retract_ignores_request_id_from_another_session(rail):
    """carrier 的 session 与本次不一致时视为无归属，绝不跨会话串改。"""
    ctx, session = _build_ctx(session_id="conv-3", request_id="req-99")
    carrier = ctx.inputs.run_context.extra[ROOT_CONTEXT_KEY]
    ctx.inputs.run_context.extra[ROOT_CONTEXT_KEY] = RootDecisionContext(
        session_id="conv-other",
        request_id=carrier.request_id,
        channel_id=carrier.channel_id,
        trusted_turns=(),
    )

    await rail._cancel_interruption_snapshot(
        ctx, keys=(), reason="interrupt_snapshot_canceled"
    )

    assert session.written[0].payload["retract_id"] == ""


async def test_retract_display_message_follows_prompt_language(rail, monkeypatch):
    monkeypatch.setattr(rail, "_get_prompt_language", lambda: "en")
    assert rail._retract_display_message() == (
        "This reply was interrupted. Please send your request again."
    )
    monkeypatch.setattr(rail, "_get_prompt_language", lambda: "cn")
    assert rail._retract_display_message() == "本轮回答已中断，请重新发送。"


async def test_retract_emits_diagnostic_log(rail, caplog):
    """D3：retract 曾零埋点，导致线上「被撤回」无法定位。"""
    ctx, _session = _build_ctx(session_id="conv-log", request_id="req-log")

    with caplog.at_level("WARNING"):
        await rail._cancel_interruption_snapshot(
            ctx, keys=(), reason="permission_queue_unavailable"
        )

    assert any(
        "chat.retract emitted" in record.getMessage()
        and "req-log" in record.getMessage()
        and "permission_queue_unavailable" in record.getMessage()
        for record in caplog.records
    ), [record.getMessage() for record in caplog.records]
