# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MemoryStatusAdapter：记忆健康度用户可见 RPC（memory.status / memory.simulate_recall）。

- memory.status：返回「正常/异常」状态 + 异常说明（用户能懂措辞，不含技术词）。
  状态派生自 reliability 的连续 frags=0 告警计数（>= threshold → 异常，恢复 → 正常）。
- memory.simulate_recall：测试钩子，模拟一次 recall（frags=0 或 >0），用于验收
  「连续 3 次 frags=0 → 异常 → 恢复 → 正常」三态（生产链路接线后此钩子可移除）。

复用 RelationAdapter 的 GatewayAdapter + AdapterRegistry + gateway local_only 注册方式。
"""

from __future__ import annotations

import logging
from typing import Any

from jiuwenswarm.common.schema.agent import AgentRequest, AgentResponse
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.server.runtime.gateway_adapter.base import (
    GatewayAdapter,
    build_error_response,
)

logger = logging.getLogger(__name__)


class MemoryStatusAdapter(GatewayAdapter):
    """Adapter for memory health status + recall simulation (test hook)."""

    methods: frozenset[str] = frozenset(
        {
            ReqMethod.MEMORY_STATUS.value,
            ReqMethod.MEMORY_SIMULATE_RECALL.value,
        }
    )

    async def handle(self, request: AgentRequest) -> AgentResponse:
        params = request.params if isinstance(request.params, dict) else {}
        method = request.req_method
        try:
            result = self._dispatch(method, dict(params))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[MemoryStatusAdapter] %s failed: %s", method, exc)
            return build_error_response(request, str(exc), code="INTERNAL_ERROR")
        return AgentResponse(
            request_id=request.request_id,
            channel_id=request.channel_id,
            ok=True,
            payload=result,
            metadata=request.metadata,
        )

    @staticmethod
    def _dispatch(method: ReqMethod | None, params: dict[str, Any]) -> dict[str, Any]:
        from openjiuwen.core.memory.reliability import get_memory_reliability_metrics

        metrics = get_memory_reliability_metrics()
        if method == ReqMethod.MEMORY_STATUS:
            return metrics.status()
        if method == ReqMethod.MEMORY_SIMULATE_RECALL:
            frags = int(params.get("frags", 0) or 0)
            metrics.record_recall(
                frags=frags,
                node=params.get("node") or None,
                chunk_map=params.get("chunk_map") or None,
                probe_hit=params.get("probe_hit"),
            )
            return {"recorded": True, "frags": frags}
        raise ValueError(f"unsupported method: {method}")


__all__ = ["MemoryStatusAdapter"]
