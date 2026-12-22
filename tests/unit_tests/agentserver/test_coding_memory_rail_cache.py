# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for CodingMemoryRail manager cache + before_invoke sync wait.

Covers:
- _embedding_fingerprint stability / discrimination
- _manager_cache hit: second init reuses cached manager (super not re-called)
- before_invoke sync wait: first turn blocks until manager ready
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import openjiuwen.agent_evolving.trajectory as _traj_mod

if not hasattr(_traj_mod, "InMemoryTrajectoryRegistry"):
    _traj_mod.InMemoryTrajectoryRegistry = MagicMock

import jiuwenswarm.server.runtime.agent_adapter.interface_code as _ic_mod

CodingMemoryRail = _ic_mod.CodingMemoryRail


def _new_rail() -> CodingMemoryRail:
    rail = object.__new__(CodingMemoryRail)
    rail._coding_memory_dir = "/tmp/coding"
    rail._embedding_config = SimpleNamespace(
        model_name="bge-m3", base_url="http://localhost:11434/v1", api_key="ollama"
    )
    rail._manager = None
    rail._manager_initialized = False
    rail._manager_init_task = None
    rail._tool_ctx = None
    rail._recalled_content = None
    rail._prefetch_task = None
    rail._read_only_tools = False
    return rail


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        agent=SimpleNamespace(card=SimpleNamespace(id="agent-1")),
        inputs=SimpleNamespace(is_cron=False),
    )


def test_embedding_fingerprint_stable_and_discriminating() -> None:
    cfg_a = SimpleNamespace(model_name="bge-m3", base_url="http://x/v1", api_key="k")
    cfg_b = SimpleNamespace(model_name="bge-m3", base_url="http://x/v1", api_key="k")
    cfg_c = SimpleNamespace(model_name="other", base_url="http://x/v1", api_key="k")
    assert CodingMemoryRail._embedding_fingerprint(cfg_a) == (
        CodingMemoryRail._embedding_fingerprint(cfg_b)
    )
    assert CodingMemoryRail._embedding_fingerprint(cfg_a) != (
        CodingMemoryRail._embedding_fingerprint(cfg_c)
    )


def test_manager_cache_hit_reuses_manager() -> None:
    rail = _new_rail()
    CodingMemoryRail._manager_cache.clear()
    ctx = _ctx()

    parent_cls = CodingMemoryRail.__mro__[1]
    calls = {"n": 0}

    async def fake_parent_init(self: object, _ctx: object) -> None:
        calls["n"] += 1
        rail._manager = "FAKE_MANAGER"
        rail._manager_initialized = True

    with patch.object(parent_cls, "_init_coding_memory_manager", new=fake_parent_init):
        asyncio.run(rail._init_coding_memory_manager(ctx))
        asyncio.run(rail._init_coding_memory_manager(ctx))

    assert calls["n"] == 1  # 第二次命中缓存，不再走父类初始化
    assert rail._manager == "FAKE_MANAGER"
    assert len(CodingMemoryRail._manager_cache) == 1


def test_before_invoke_sync_waits_manager() -> None:
    rail = _new_rail()
    CodingMemoryRail._manager_cache.clear()
    ctx = _ctx()

    async def fake_init(_ctx: object) -> None:
        rail._manager = "FAKE_MANAGER"
        rail._manager_initialized = True

    rail._init_coding_memory_manager = fake_init  # type: ignore[method-assign]
    rail._extract_last_user_query = lambda _ctx: "query"  # type: ignore[method-assign]

    async def fake_auto_recall(_query: str):
        return None, 0

    rail._auto_recall = fake_auto_recall  # type: ignore[method-assign]
    rail._is_read_only = staticmethod(lambda _inputs: False)  # type: ignore[method-assign]

    asyncio.run(rail.before_invoke(ctx))

    assert rail._manager == "FAKE_MANAGER"  # 同步等待后 manager 就绪
    assert rail._prefetch_task is not None  # _auto_recall 被调度


def test_unwrap_query_envelope_strips_envelope() -> None:
    raw = '你收到一条消息：\n{"source": "tui", "content": "介绍一下 Python 编程语言"}'
    assert CodingMemoryRail._unwrap_query_envelope(raw) == "介绍一下 Python 编程语言"


def test_unwrap_query_envelope_passthrough_and_failure() -> None:
    assert CodingMemoryRail._unwrap_query_envelope("纯文本查询") == "纯文本查询"
    assert CodingMemoryRail._unwrap_query_envelope("你收到一条消息：\n不是JSON") == (
        "你收到一条消息：\n不是JSON"
    )


def test_extract_last_user_query_uses_query_field() -> None:
    rail = _new_rail()
    ctx = SimpleNamespace(
        agent=SimpleNamespace(card=SimpleNamespace(id="agent-1")),
        inputs=SimpleNamespace(
            query='你收到一条消息：\n{"source": "tui", "content": "介绍一下 Python"}'
        ),
    )
    assert rail._extract_last_user_query(ctx) == "介绍一下 Python"


def test_after_invoke_attaches_source_refs_to_result() -> None:
    rail = _new_rail()
    ctx = SimpleNamespace(
        agent=SimpleNamespace(card=SimpleNamespace(id="agent-1")),
        inputs=SimpleNamespace(result={"output": "answer"}, turn_number=3),
        extra={"recalled_source_refs": ["ref1", "ref2"]},
    )
    asyncio.run(rail.after_invoke(ctx))
    assert ctx.inputs.result["recalled_source_refs"] == ["ref1", "ref2"]


def test_after_invoke_skips_when_result_none() -> None:
    rail = _new_rail()
    ctx = SimpleNamespace(
        agent=SimpleNamespace(card=SimpleNamespace(id="agent-1")),
        inputs=SimpleNamespace(result=None, turn_number=3),
        extra={"recalled_source_refs": ["ref1"]},
    )
    asyncio.run(rail.after_invoke(ctx))
    assert ctx.inputs.result is None  # 判空，不抛异常
