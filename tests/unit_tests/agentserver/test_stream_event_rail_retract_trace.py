# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""P2-49 §10.1 埋点：retract 的三条触发分支与清理失败都必须能在日志里查到。

背景（P2-49 定性）：用户看到「内容已因安全原因撤回」时，dev 全量日志里
`RootPermissionQueueError` / `quarantine` / `interrupt_snapshot` 命中 0 ——
因为 `_cancel_interruption_snapshot` 的 except 只 quarantine+raise、`reconcile` 抛错分支不记日志、
`quarantine_session` 也完全静默。**文案出现了，原因查不到。**

本文件只验证「日志真的被写入」+「控制流没被改变」，不验证业务行为（业务行为见
`test_stream_event_rail_retract_payload.py`）。
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from openjiuwen.core.single_agent.rail.base import InvokeInputs

from jiuwenswarm.agents.harness.common.rails import stream_event_rail as rail_module
from jiuwenswarm.agents.harness.common.rails.permissions.root_permission_queue import (
    RootPermissionQueueError,
)
from jiuwenswarm.agents.harness.common.rails.permissions.root_context import (
    ROOT_CONTEXT_KEY,
    RootDecisionContext,
)
from jiuwenswarm.agents.harness.common.rails.stream_event_rail import (
    JiuSwarmStreamEventRail,
)


class _FakeSession:
    def __init__(self, *, fail_write: bool = False) -> None:
        self.written: list = []
        self.state_updates: list = []
        self.fail_write = fail_write

    def update_state(self, value) -> None:  # noqa: ANN001
        self.state_updates.append(value)

    async def write_stream(self, output) -> None:  # noqa: ANN001
        if self.fail_write:
            raise RuntimeError("stream write exploded")
        self.written.append(output)


class _RaisingQueue:
    """reconcile 必抛 RootPermissionQueueError 的假队列（T2）。"""

    def reconcile(self, *_args, **_kwargs):  # noqa: ANN001
        raise RootPermissionQueueError("snapshot out of sync with this round")

    def snapshot_scope(self, **_kwargs):  # noqa: ANN001
        return ()


class _SnapshotQueue:
    """reconcile 返回快照、但快照投影会被判定非法（T3）。"""

    def __init__(self, interactions, cards) -> None:
        self._snapshot = SimpleNamespace(interactions=interactions, cards=cards)

    def reconcile(self, *_args, **_kwargs):  # noqa: ANN001
        return self._snapshot

    def snapshot_scope(self, **_kwargs):  # noqa: ANN001
        return ()


def _build_ctx(*, session_id: str = "conv-trace", request_id: str = "req-trace", result=None):
    session = _FakeSession()
    inputs = InvokeInputs(query="你困不困？", conversation_id=session_id)
    inputs.result = result if result is not None else {"content": "ok"}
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
        extra={JiuSwarmStreamEventRail._SID_KEY: session_id},
        session=session,
    )
    return ctx, session


def _mk_rail(monkeypatch: pytest.MonkeyPatch, queue=None) -> JiuSwarmStreamEventRail:
    rail = JiuSwarmStreamEventRail(root_permission_queue=queue)
    monkeypatch.setattr(rail, "_trusted_cleanup_scope", lambda ctx: (), raising=False)
    monkeypatch.setattr(rail, "_discard_permission_records", lambda keys, *, reason: None, raising=False)
    return rail


def _messages(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records]


def _has_stack(record: logging.LogRecord) -> bool:
    """记录里是否带异常栈。

    本项目日志经 queue-handler 风格收集：到 handler 时 ``exc_info`` 已被清空，
    栈被预格式化进 ``exc_text``，所以两者取其一。
    """
    if record.exc_info is not None:
        return True
    return bool(record.exc_text) and "Traceback" in record.exc_text


# ── T1：有权限交互但没装队列（止铁后：只留痕，不撤回） ──────────────────


async def test_t1_logs_permission_queue_unavailable(monkeypatch, caplog):
    rail = _mk_rail(monkeypatch, queue=None)
    ctx, session = _build_ctx(
        result={"metadata": {"tool_invocation_key": {"tool": "shell", "seq": 1}}}
    )

    with caplog.at_level(logging.WARNING):
        await rail._project_complete_interruption(ctx)

    joined = "\n".join(_messages(caplog))
    assert "permission_queue_unavailable" in joined, joined
    assert "req-trace" in joined, joined
    # 2026-11-16 止铁：权限未启用时不存在要清理的权限状态 → 只留痕并返回，
    # 不再发 chat.retract / error（此前会把带工具的正常轮次撤回）。
    assert [item.type for item in session.written] == []


# ── T2：reconcile 抛错 ───────────────────────────────────────────────────


async def test_t2_logs_reconcile_failure_with_stack_and_does_not_propagate(monkeypatch, caplog):
    rail = _mk_rail(monkeypatch, queue=_RaisingQueue())
    ctx, session = _build_ctx()

    with caplog.at_level(logging.WARNING):
        await rail._project_complete_interruption(ctx)  # 不应抛出

    records = [r for r in caplog.records if "permission_reconcile_failed" in r.getMessage()]
    assert records, _messages(caplog)
    record = records[0]
    # 必须带异常栈（exc_info），否则「查不到为什么」的问题依旧存在。
    assert _has_stack(record), "reconcile 失败分支必须 exc_info=True"
    assert "req-trace" in record.getMessage()
    # reason 仍写进了 payload，且与 T1/T3 可区分。
    assert session.written[0].payload["reason"].startswith("permission_reconcile_failed")


# ── T3：投影 payload 校验失败 ────────────────────────────────────────────


async def test_t3_logs_projection_invalid_with_card_counts(monkeypatch, caplog):
    queue = _SnapshotQueue(interactions=[object()], cards=[SimpleNamespace(key="k1")])
    rail = _mk_rail(monkeypatch, queue=queue)
    monkeypatch.setattr(
        rail_module,
        "build_verified_permission_ask_user_question",
        lambda *_a, **_k: None,
    )
    ctx, session = _build_ctx()

    with caplog.at_level(logging.WARNING):
        await rail._project_complete_interruption(ctx)

    joined = "\n".join(_messages(caplog))
    assert "permission_queue_projection_invalid" in joined, joined
    assert "cards=1" in joined and "interactions=1" in joined, joined
    assert session.written[0].payload["reason"] == "permission_queue_projection_invalid"


# ── 清理失败：必须留栈、必须仍然 raise（不改控制流） ─────────────────────


async def test_cleanup_failure_logs_exception_then_reraises(monkeypatch, caplog):
    rail = _mk_rail(monkeypatch, queue=None)
    ctx, session = _build_ctx()
    session.fail_write = True

    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError, match="stream write exploded"):
            await rail._cancel_interruption_snapshot(
                ctx, keys=(), reason="permission_queue_unavailable"
            )

    records = [r for r in caplog.records if "retract cleanup failed" in r.getMessage()]
    assert records, _messages(caplog)
    assert _has_stack(records[0]), "清理失败必须 logger.exception 留栈"
    assert "permission_queue_unavailable" in records[0].getMessage()
    assert "stream write exploded" in (records[0].exc_text or "") or records[0].exc_info is not None
    # quarantine 也不再静默，必须留一行 error。
    assert any("permission runtime quarantined" in m for m in _messages(caplog)), _messages(caplog)
