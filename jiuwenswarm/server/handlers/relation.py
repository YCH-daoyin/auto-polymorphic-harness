# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""关系层 web RPC handler：把 relation engine 合规接口暴露给 web WS。

agent-core 已有合规接口（RelationEngine.view/delete_field/set_enabled/delete_emotion/
set_emotion_enabled），本模块把它们暴露成 relation.* RPC，供前端面板调用。
"""

from __future__ import annotations

from jiuwenswarm.common.schema.agent import AgentResponse
from jiuwenswarm.server.context import RequestContext


def _relation_engine():
    from openjiuwen.core.relation.engine import get_relation_engine

    return get_relation_engine()


async def _respond(ctx: RequestContext, payload: dict, *, ok: bool = True) -> None:
    request = ctx.request
    await ctx.sink.send_response(
        AgentResponse(
            request_id=request.request_id,
            channel_id=request.channel_id,
            ok=ok,
            payload=payload,
            metadata=request.metadata,
        )
    )


async def handle_relation_view(ctx: RequestContext) -> None:
    """relation.view：返回画像字段 + 羁绊信号（含档位）+ 情绪记录。"""
    await _respond(ctx, _relation_engine().view())


async def handle_relation_delete_field(ctx: RequestContext) -> None:
    """relation.delete_field：删除一条画像字段，返回真验三步证据。"""
    params = ctx.request.params or {}
    category = str(params.get("category") or "").strip()
    key = params.get("key")
    proof = _relation_engine().delete_field(category, key=key)
    await _respond(
        ctx,
        {
            "is_true_delete": proof.is_true_delete() if proof else False,
            "before_had": proof.before_had if proof else None,
            "after_has": proof.after_has if proof else None,
        },
    )


async def handle_relation_set_enabled(ctx: RequestContext) -> None:
    """relation.set_enabled：关闭/开启画像（关闭后回退默认人格、view 隐藏画像）。"""
    params = ctx.request.params or {}
    enabled = bool(params.get("enabled", False))
    engine = _relation_engine()
    engine.set_enabled(enabled)
    await _respond(ctx, {"enabled": engine.enabled})


async def handle_relation_delete_emotion(ctx: RequestContext) -> None:
    """relation.delete_emotion：删除情绪记录（真验三步）。"""
    proof = _relation_engine().delete_emotion()
    await _respond(ctx, {"is_true_delete": proof.is_true_delete()})


async def handle_relation_set_emotion_enabled(ctx: RequestContext) -> None:
    """relation.set_emotion_enabled：关闭/开启情绪采集。"""
    params = ctx.request.params or {}
    enabled = bool(params.get("enabled", False))
    engine = _relation_engine()
    engine.set_emotion_enabled(enabled)
    await _respond(ctx, {"emotion_enabled": engine.emotion_enabled})


__all__ = [
    "handle_relation_view",
    "handle_relation_delete_field",
    "handle_relation_set_enabled",
    "handle_relation_delete_emotion",
    "handle_relation_set_emotion_enabled",
]
