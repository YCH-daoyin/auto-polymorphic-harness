# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""P3 事故修复：`session_runtime_quarantined` 误杀（连续 8 次会话被永久隔离）。

**断言口径（Leader 指定）**：红灯必须红在「结果」上，不能红在「异常」上。
- 结果 = 该 sid 是否进了 `rail._quarantined_sessions`（= 用户可感知的「会话死了」）；
- 「抛了 interrupt_cleanup_scope_unavailable」只说明异常发生，不说明会话被隔离，不能当红灯依据。
所以每例都先断言隔离集合的成员关系，`errored` 只作为后续的次级断言（本轮是否只失败）。

三层不变式：
- L1 carrier 取不到 → 退化为按会话全清（request_id=None），记 warning，**不隔离**；
- L2 只有「cancel 后仍能 get 到 = 真残留」才隔离；scope 不可用 / session 不匹配 → 本轮失败、**不隔离**；
- L3 隔离时必须写 `session.quarantined`（session_id / reason / quarantined_at），不得静默。

fail-closed 语义不变：多清权限记录只会更严格，不会让越权调用静默通过。
"""

from __future__ import annotations

import logging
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


class _FakeQueue:
    """记录 snapshot_scope 入参，并可控地制造「真残留」。"""

    def __init__(self, *, keys=(), leftover: bool = False) -> None:
        self._keys = tuple(keys)
        self._leftover = leftover
        self.scope_calls: list[dict] = []
        self.cancelled: list[tuple] = []

    def snapshot_scope(self, *, root_session_id, request_id=None):
        self.scope_calls.append(
            {"root_session_id": root_session_id, "request_id": request_id}
        )
        return self._keys

    def cancel_snapshot(self, keys) -> None:
        self.cancelled.append(tuple(keys))

    def get(self, key):  # noqa: ANN001
        return object() if self._leftover else None


class _FakeSession:
    def __init__(self) -> None:
        self.written: list = []
        self.state_updates: list = []

    def update_state(self, value) -> None:  # noqa: ANN001
        self.state_updates.append(value)

    async def write_stream(self, output) -> None:  # noqa: ANN001
        self.written.append(output)


def _ctx(*, session_id="conv-q", request_id="req-q", carrier_session_id=...):
    """carrier_session_id: 省略=用 session_id；None=不提供 carrier；其它=故意不匹配。"""
    session = _FakeSession()
    inputs = InvokeInputs(query="你在吗", conversation_id=session_id)
    inputs.result = {"content": "ok"}
    if carrier_session_id is None:
        inputs.run_context = SimpleNamespace(extra={})
    else:
        inputs.run_context = SimpleNamespace(
            extra={
                ROOT_CONTEXT_KEY: RootDecisionContext(
                    session_id=(
                        session_id if carrier_session_id is ... else carrier_session_id
                    ),
                    request_id=request_id,
                    channel_id="web",
                    trusted_turns=(),
                )
            }
        )
    ctx = SimpleNamespace(
        inputs=inputs,
        extra={JiuSwarmStreamEventRail._SID_KEY: session_id},
        session=session,
    )
    return ctx, session


def _types(session) -> list[str]:
    return [getattr(item, "type", "") for item in session.written]


def _quarantine_events(session) -> list[dict]:
    return [
        item.payload
        for item in session.written
        if getattr(item, "type", "") == "session.quarantined"
    ]


async def _call(rail, ctx):
    """调用清理，把外抛异常收成返回值——避免「红在异常上」污染断言口径。"""
    try:
        await rail._cancel_interruption_snapshot(
            ctx, keys=(), reason="permission_queue_unavailable"
        )
        return None
    except BaseException as exc:  # noqa: BLE001 - 断言口径需要看结果而不是异常
        return exc


# ── 用例 1：carrier 缺失 → 兜底全清，会话不得被隔离 ─────────────────────


async def test_carrier_missing_falls_back_to_whole_session_cleanup_and_stays_usable(
    monkeypatch, caplog
):
    queue = _FakeQueue(keys=("k-session-wide",), leftover=False)
    rail = JiuSwarmStreamEventRail(root_permission_queue=queue)
    ctx, session = _ctx(carrier_session_id=None)

    with caplog.at_level(logging.WARNING):
        errored = await _call(rail, ctx)

    # ① 结果口径：会话不得进隔离集合（旧代码在此红）
    assert "conv-q" not in rail._quarantined_sessions, (
        f"会话被永久隔离（用户可感知『会话死了』）: errored={errored!r}"
    )
    # ② 只让本轮失败：不外抛 + error 帧在 + retract 已发
    assert errored is None, errored
    assert _types(session) == ["chat.retract", "error"], _types(session)
    # 兜底必须是「按会话全清」：request_id 不传（None）
    assert queue.scope_calls == [
        {"root_session_id": "conv-q", "request_id": None}
    ], queue.scope_calls
    assert queue.cancelled == [("k-session-wide",)], queue.cancelled
    assert _quarantine_events(session) == []
    # 硬边界：降级不能静默，必须有 warning
    assert any(
        "falling back" in r.getMessage() or "scope unavailable" in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


# ── 用例 2：真残留 → 必须隔离（防止「用不隔离来糊过去」） ───────────────


async def test_leftover_records_after_cancel_quarantines_and_emits_event(monkeypatch, caplog):
    queue = _FakeQueue(keys=("k-left",), leftover=True)
    rail = JiuSwarmStreamEventRail(root_permission_queue=queue)
    ctx, session = _ctx(carrier_session_id=None)

    with caplog.at_level(logging.WARNING):
        errored = await _call(rail, ctx)

    # ① 结果口径：真残留必须隔离（这条若为假，说明修法在放宽 fail-closed）
    assert "conv-q" in rail._quarantined_sessions, (
        "cancel 后仍残留却没有隔离 —— fail-closed 被放宽了"
    )
    assert errored is not None and "interrupt_cleanup_incomplete" in str(errored)
    # ② 隔离必须发事件（不得静默）
    events = _quarantine_events(session)
    assert len(events) == 1, _types(session)
    payload = events[0]
    assert payload["session_id"] == "conv-q"
    assert payload["reason"], payload
    assert isinstance(payload.get("quarantined_at"), (int, float)), payload


# ── 用例 3：carrier 的 session 不匹配 → 本轮失败，不隔离 ────────────────


async def test_scope_session_mismatch_fails_round_without_quarantine(monkeypatch, caplog):
    queue = _FakeQueue(keys=(), leftover=False)
    rail = JiuSwarmStreamEventRail(root_permission_queue=queue)
    ctx, session = _ctx(carrier_session_id="conv-other")

    with caplog.at_level(logging.WARNING):
        errored = await _call(rail, ctx)

    # ① 结果口径：不匹配属于可降级失败，会话必须活着（旧代码在此红）
    assert "conv-q" not in rail._quarantined_sessions, (
        f"scope 不匹配却隔离了会话: errored={errored!r}"
    )
    # ② 本轮失败即可：不把异常抛到 after_invoke 链上，但要有 error 帧
    assert errored is None, errored
    assert "error" in _types(session), _types(session)
    assert _quarantine_events(session) == []


# ── 用例 4：正常路径 → 行为零变化 ──────────────────────────────────────


async def test_normal_path_uses_request_scoped_cleanup_and_no_quarantine(monkeypatch, caplog):
    queue = _FakeQueue(keys=("k-req",), leftover=False)
    rail = JiuSwarmStreamEventRail(root_permission_queue=queue)
    ctx, session = _ctx()

    with caplog.at_level(logging.WARNING):
        errored = await _call(rail, ctx)

    assert "conv-q" not in rail._quarantined_sessions
    assert errored is None, errored
    assert queue.scope_calls == [
        {"root_session_id": "conv-q", "request_id": "req-q"}
    ], queue.scope_calls
    assert _quarantine_events(session) == []
    assert _types(session) == ["chat.retract", "error"], _types(session)
    assert not any(
        "falling back" in r.getMessage() or "scope unavailable" in r.getMessage()
        for r in caplog.records
    )


# ── L3：事件必须能穿过适配器映射到前端（不得丢帧 / 砍字段） ─────────────


def test_quarantine_event_survives_adapter_mapping():
    from openjiuwen.core.session.stream import OutputSchema

    from jiuwenswarm.server.runtime.agent_adapter.interface_deep import (
        JiuWenSwarmDeepAdapter,
    )
    from jiuwenswarm.server.utils.stream_utils import _parse_typed_chunk

    chunk = OutputSchema(
        type="session.quarantined",
        index=0,
        payload={
            "session_id": "conv-q",
            "reason": "interrupt_cleanup_incomplete",
            "quarantined_at": 1.5,
        },
    )
    expected = {
        "event_type": "session.quarantined",
        "session_id": "conv-q",
        "reason": "interrupt_cleanup_incomplete",
        "quarantined_at": 1.5,
    }
    assert _parse_typed_chunk(chunk, False) == expected
    assert JiuWenSwarmDeepAdapter._parse_stream_chunk(chunk) == expected


# ── 第三类异常：store_unavailable（三个抛出点）也必须降级、不隔离 ────────
#
# 现场证据（23:48:23）：`raise RuntimeError("interrupt_cleanup_store_unavailable")`
# 不在降级集合 → 会话被隔离 → 4 分钟后拒单。
# 该异常有**三个抛出点**（按抛出点穷举，不按见过的例子枚举）：
#   ① _trusted_cleanup_scope 的 TypeError 分支内 queue is None
#   ② sid 匹配之后 queue is None
#   ③ _discard_permission_records 里 queue is None
# 三处文案相同，所以判定按 message 全等即可覆盖；这里逐点跑一遍锁死。


class _QueueDroppingRailAfterSnapshot(_FakeQueue):
    """模拟 ③：取完 scope 之后队列被摘掉，直到 _discard_permission_records 才发现。"""

    def __init__(self, drop) -> None:  # noqa: ANN001
        super().__init__(keys=("k-store",), leftover=False)
        self._drop = drop

    def snapshot_scope(self, **kwargs):  # noqa: ANN003
        result = super().snapshot_scope(**kwargs)
        self._drop()
        return result


@pytest.mark.parametrize("path", ["carrier_missing", "carrier_ok", "queue_dropped_at_discard"])
async def test_store_unavailable_degrades_without_quarantining(path, monkeypatch, caplog):
    if path == "carrier_missing":
        queue = None
        ctx, session = _ctx(carrier_session_id=None)
    elif path == "carrier_ok":
        queue = None
        ctx, session = _ctx()
    else:
        # ③ 队列先装上，取完 scope 后由 _QueueDroppingRailAfterSnapshot 摘掉
        queue = None
        ctx, session = _ctx()

    rail = JiuSwarmStreamEventRail(root_permission_queue=queue)
    if path == "queue_dropped_at_discard":
        rail._root_permission_queue = _QueueDroppingRailAfterSnapshot(
            lambda: setattr(rail, "_root_permission_queue", None)
        )

    with caplog.at_level(logging.WARNING):
        errored = await _call(rail, ctx)

    # ① 结果口径：会话不得被隔离（这是本任务的核心断言；旧代码在此红）
    assert "conv-q" not in rail._quarantined_sessions, (
        f"[{path}] store_unavailable 却隔离了会话: errored={errored!r}"
    )
    # ② 本轮失败即可：不外抛 + error 帧在（fail-closed 的「失败」不降低）
    assert errored is None, errored
    assert "error" in _types(session), (path, _types(session))
    # ③ 降级不得静默：warning 里必须点出 store_unavailable
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "cleanup degraded" in m and "interrupt_cleanup_store_unavailable" in m
        for m in messages
    ), messages
    # ④ 隔离事件不得出现
    assert _quarantine_events(session) == []


async def test_incomplete_still_quarantines_and_is_not_grouped_with_store_unavailable():
    """边界锁死：真残留必须继续隔离，不能被一起降级。"""
    queue = _FakeQueue(keys=("k-left",), leftover=True)
    rail = JiuSwarmStreamEventRail(root_permission_queue=queue)
    ctx, _session = _ctx()

    errored = await _call(rail, ctx)

    assert "conv-q" in rail._quarantined_sessions
    assert errored is not None and "interrupt_cleanup_incomplete" in str(errored)
