# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RelationAdapter：关系层 web RPC（view/delete_field/set_enabled/delete_emotion/set_emotion_enabled）。

agent-core 已有合规接口（RelationEngine），本 adapter 把 relation.* E2A 方法暴露给
AgentServer 的 unary 请求（gateway 侧经 proxy_unary_request 转发进来）。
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


class RelationAdapter(GatewayAdapter):
    """Adapter for the five relation.* compliance methods."""

    methods: frozenset[str] = frozenset(
        {
            ReqMethod.RELATION_VIEW.value,
            ReqMethod.RELATION_DELETE_FIELD.value,
            ReqMethod.RELATION_SET_ENABLED.value,
            ReqMethod.RELATION_DELETE_EMOTION.value,
            ReqMethod.RELATION_SET_EMOTION_ENABLED.value,
        }
    )

    async def handle(self, request: AgentRequest) -> AgentResponse:
        params = request.params if isinstance(request.params, dict) else {}
        method = request.req_method
        try:
            result = self._dispatch(method, dict(params))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[RelationAdapter] %s failed: %s", method, exc)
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
        from openjiuwen.core.relation.engine import get_relation_engine

        engine = get_relation_engine()
        if method == ReqMethod.RELATION_VIEW:
            return engine.view()
        if method == ReqMethod.RELATION_DELETE_FIELD:
            category = str(params.get("category") or "").strip()
            key = params.get("key")
            proof = engine.delete_field(category, key=key)
            return {
                "is_true_delete": proof.is_true_delete() if proof else False,
                "before_had": proof.before_had if proof else None,
                "after_has": proof.after_has if proof else None,
            }
        if method == ReqMethod.RELATION_SET_ENABLED:
            engine.set_enabled(bool(params.get("enabled", False)))
            return {"enabled": engine.enabled}
        if method == ReqMethod.RELATION_DELETE_EMOTION:
            proof = engine.delete_emotion()
            return {"is_true_delete": proof.is_true_delete()}
        if method == ReqMethod.RELATION_SET_EMOTION_ENABLED:
            engine.set_emotion_enabled(bool(params.get("enabled", False)))
            return {"emotion_enabled": engine.emotion_enabled}
        raise ValueError(f"unsupported method: {method}")


__all__ = ["RelationAdapter"]
