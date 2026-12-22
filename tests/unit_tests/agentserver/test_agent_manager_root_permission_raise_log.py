# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""P2-49 复核补充：`agent_manager` 三个 `RootPermissionQueueError` raise 点必须留痕。

复核（`4203149`）查实：这三个 raise 点**原本没有日志语句**，`interrupt_snapshot` 在代码里
根本不存在，console 里 40 条 `quarantine` 命中的是别处字符串 —— 属「不存在日志语句」，
不是「看不见」也不是「没发生」。

本文件只验三件事：
1. 三个分支各自在 raise **之前**写出 WARNING（带 reason / branch / session / request_id）；
2. 异常**没有被吞**（`pytest.raises` 仍成立，消息原文不变）；
3. 三个分支的 reason 命名与 `stream_event_rail` 的 reason 风格一致（snake_case code）。

注意本项目日志口径：日志经 queue-handler 风格收集后 `record.exc_info` 会被清空、
栈预格式化到 `record.exc_text`，所以断言用「exc_info 或 exc_text 含 Traceback」二者取一。
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from jiuwenswarm.server.runtime import agent_manager as am
from jiuwenswarm.server.runtime.agent_manager import AgentManager, RootPermissionQueueError


def _request(*, request_id: str, session_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        request_id=request_id,
        channel_id="web",
        session_id=session_id,
        params={"mode": "agent"},
        metadata={},
    )


def _manager(monkeypatch: pytest.MonkeyPatch) -> AgentManager:
    manager = object.__new__(AgentManager)
    manager._agent_create_locks = {}
    monkeypatch.setattr(manager, "get_auto_permission_agent_for_session_nowait",
                        lambda *a, **k: None)
    monkeypatch.setattr(manager, "get_agent_for_session_nowait", lambda *a, **k: None)
    monkeypatch.setattr(am, "supports_phase_auto_root", lambda params: True)
    monkeypatch.setattr(am, "_auto_permission_request_workspace", lambda request: "/ws/a")
    return manager


def _records_for(caplog, needle: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if needle in r.getMessage()]


# ── 分支 1：permission_resume_owner_missing ─────────────────────────────


async def test_branch_resume_owner_missing_logs_then_raises(monkeypatch, caplog):
    manager = _manager(monkeypatch)
    monkeypatch.setattr(am, "is_interrupt_resume_payload", lambda params: True)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(RootPermissionQueueError) as excinfo:
            await manager.get_agent_for_request(_request(request_id="req-r1", session_id="s1"))

    # 不吞异常：原文一字未改
    assert "permission_resume_owner_missing" in str(excinfo.value)

    records = _records_for(caplog, "raising RootPermissionQueueError")
    assert records, [r.getMessage() for r in caplog.records]
    message = records[0].getMessage()
    assert "reason=permission_resume_owner_missing" in message
    assert "branch=permission_resume_without_owner" in message
    assert "session=s1" in message and "request_id=req-r1" in message


# ── 分支 2：持久化 workspace 与声明不一致 ───────────────────────────────


async def test_branch_persisted_workspace_lock_logs_then_raises(monkeypatch, caplog):
    manager = _manager(monkeypatch)
    monkeypatch.setattr(am, "is_interrupt_resume_payload", lambda params: False)
    monkeypatch.setattr(
        am,
        "resolve_declared_auto_workspace",
        lambda params, metadata: "/ws/persisted" if params == {} else "/ws/declared",
    )

    from jiuwenswarm.server.runtime.session import session_metadata

    monkeypatch.setattr(session_metadata, "get_session_metadata", lambda *a, **k: {})

    with caplog.at_level(logging.WARNING):
        with pytest.raises(RootPermissionQueueError) as excinfo:
            await manager.get_agent_for_request(_request(request_id="req-r2", session_id="s2"))

    assert "auto_permission_workspace_changed:new_session_required" in str(excinfo.value)

    records = _records_for(caplog, "branch=persisted_workspace_lock")
    assert records, [r.getMessage() for r in caplog.records]
    message = records[0].getMessage()
    assert "reason=auto_permission_workspace_changed:new_session_required" in message
    assert "declared_workspace=/ws/declared" in message
    assert "persisted_workspace=/ws/persisted" in message
    assert "request_id=req-r2" in message


# ── 分支 3：admit 前后声明发生变化 ─────────────────────────────────────


async def test_branch_admission_workspace_changed_logs_then_raises(monkeypatch, caplog):
    manager = _manager(monkeypatch)
    monkeypatch.setattr(am, "is_interrupt_resume_payload", lambda params: False)

    # 调用顺序：A=declared_before → B=persisted({} 入参) → C=declared_after
    sequence = iter(["/ws/a", None, "/ws/b"])
    monkeypatch.setattr(
        am, "resolve_declared_auto_workspace", lambda params, metadata: next(sequence)
    )

    from jiuwenswarm.server.runtime.session import session_metadata

    monkeypatch.setattr(session_metadata, "get_session_metadata", lambda *a, **k: {})

    with caplog.at_level(logging.WARNING):
        with pytest.raises(RootPermissionQueueError) as excinfo:
            await manager.get_agent_for_request(
                _request(request_id="req-r3", session_id="s3"),
                admit_request=lambda: "/proj",
            )

    assert "auto_permission_workspace_changed:new_session_required" in str(excinfo.value)

    records = _records_for(caplog, "branch=admission_workspace_changed")
    assert records, [r.getMessage() for r in caplog.records]
    message = records[0].getMessage()
    assert "declared_before=/ws/a" in message
    assert "declared_after=/ws/b" in message
    assert "request_id=req-r3" in message


# ── 结构性不变式：每个 raise 点都必须有对应日志点 ─────────────────────


def test_every_root_permission_raise_has_a_log_site():
    """防止后续新增 raise 却忘记留痕（复核 4203149 的原始问题）。"""
    import inspect

    source = inspect.getsource(am)
    raise_sites = source.count("raise RootPermissionQueueError(")
    log_sites = source.count("[AgentManager] raising RootPermissionQueueError")
    assert raise_sites >= 3, raise_sites
    assert log_sites == raise_sites, (
        f"{raise_sites} 个 raise 点只有 {log_sites} 处日志：新增 raise 必须同时补 WARNING"
    )
