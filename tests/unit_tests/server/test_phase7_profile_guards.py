# coding: utf-8
"""Phase 7 权限/审计回归：code profile 的统一记忆 hook 与敏感记忆写入守卫。"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

from jiuwenswarm.server.runtime.agent_adapter.interface_code import JiuwenSwarmCodeAdapter


def test_code_profile_update_rails_calls_unified_memory_hook():
    adapter = object.__new__(JiuwenSwarmCodeAdapter)
    adapter._task_planning_rail = None
    adapter._skill_evolution_rail = None
    adapter._evolution_interrupt_rail = None
    adapter._subagent_rail = MagicMock()
    adapter._project_memory_rail = MagicMock()
    adapter._coding_memory_rail = MagicMock()
    adapter._memory_rail = MagicMock()
    adapter._last_mode = None
    hook = AsyncMock()
    sync = AsyncMock()
    adapter._handle_memory_rail_by_config = hook
    adapter._sync_personal_context_rail = sync

    asyncio.run(adapter._update_rails_for_mode("code.normal"))

    hook.assert_awaited_once_with("code.normal")
    sync.assert_awaited_once_with("code.normal")
    assert adapter._last_mode == "code.normal"


def test_memory_forbidden_rail_builder_still_available():
    rail = JiuwenSwarmCodeAdapter._build_memory_forbidden_rail()
    assert rail is not None
    assert type(rail).__name__ == "MemoryForbiddenRail"
