# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ReflectionAdapter：反思线程建议确认/拒绝 web RPC（suggest_accept / suggest_reject）。

反思线程产出「待确认画像建议」（pending 队列），用户在前端点「确认/拒绝」：
- 确认：reflection.mark_suggestion(text, accepted=True) + relation.set_field 晋升画像；
- 拒绝：reflection.mark_suggestion(text, accepted=False)，建议不再出现。

复用 RelationAdapter 的 GatewayAdapter 注册方式（AdapterRegistry + gateway 侧 local_only）。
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


def _v4_capture_accept(pref: str, suggestion_text: str) -> None:
    """V4 R8 双写：accept → `user_confirmed` + 原话必填（P2-70 §二）。

    旁路：失败只打日志，**不得影响 accept 主链路**（旧载体已经写完）。
    """
    try:
        from openjiuwen.core.memory.lite import dual_write as _dw
        from openjiuwen.core.memory.lite.memories_pipeline import MemoryItem

        if not _dw.enabled():
            return
        # db_path：由本进程自己的配置**显式推导**（`MOZI_USER_FILE` 同目录的 memory/memory.db），
        # 不用全局默认库——accept 路径没有 workspace 句柄，但它的载体就在 workspace 下。
        db_path = None
        try:
            import os as _os
            from pathlib import Path as _Path

            user_file = _os.environ.get("MOZI_USER_FILE")
            if user_file:
                db_path = _Path(user_file).parent / "memory" / "memory.db"
        except Exception:
            db_path = None
        if db_path is None:
            logger.warning("[reflection-adapter] R8 无 MOZI_USER_FILE 可推导新表库 → 不双写（拒绝落默认库）")
            return
        _dw.dual_write(
            entry="R8",
            old_sink="relation_profile.json",
            items=[MemoryItem(kind="preference", text=pref, source_quote=suggestion_text,
                              confidence=1.0)],
            source_type="user_confirmed",
            scope="user",
            source_ref="reflection:suggest_accept",
            old_sink_expect=pref,
            db_path=db_path,
            extra={"source_type_basis": "payload", "match_quote": suggestion_text[:200]},
        )
    except Exception as exc:  # noqa: BLE001 - 旁路失败不影响 accept
        logger.warning(f"[reflection-adapter] V4 R8 双写失败（accept 不受影响）: {exc}")


def _extract_pref_from_suggestion(text: str) -> str:
    """从建议文本提取偏好短语。

    「建议把「偏好 用 Go 写服务」加入画像（待用户确认）」 → 「用 Go 写服务」。
    """
    marker = "偏好 "
    idx = text.find(marker)
    if idx == -1:
        return ""
    rest = text[idx + len(marker):]
    for stop in ("」", "加入画像", "（", "("):
        p = rest.find(stop)
        if p != -1:
            rest = rest[:p]
            break
    return rest.strip()


class ReflectionAdapter(GatewayAdapter):
    """Adapter for reflection suggestion accept/reject methods."""

    methods: frozenset[str] = frozenset(
        {
            ReqMethod.REFLECTION_SUGGEST_ACCEPT.value,
            ReqMethod.REFLECTION_SUGGEST_REJECT.value,
        }
    )

    async def handle(self, request: AgentRequest) -> AgentResponse:
        params = request.params if isinstance(request.params, dict) else {}
        method = request.req_method
        try:
            result = self._dispatch(method, dict(params))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[ReflectionAdapter] %s failed: %s", method, exc)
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
        from openjiuwen.core.reflection.engine import get_reflection_engine

        text = str(params.get("text") or "").strip()
        if not text:
            raise ValueError("text is required")
        engine = get_reflection_engine()
        if method == ReqMethod.REFLECTION_SUGGEST_REJECT:
            rejected = engine.mark_suggestion(text, accepted=False)
            return {"rejected": rejected}
        if method == ReqMethod.REFLECTION_SUGGEST_ACCEPT:
            # P2-52：先落盘画像、再标记队列。顺序不能反——若先 mark，画像写失败时
            # 建议已被消费（handled），用户再点一次只会拿到 accepted=false，无法重试。
            # 预检「已处理」：拒绝过的建议不许再写画像（守住 P2-37 的「拒绝=不晋升」）。
            if engine.is_suggestion_handled(text):
                return {
                    "accepted": False,
                    "remembered": False,
                    "pref": "",
                    "reason": "already_handled",
                }
            pref = _extract_pref_from_suggestion(text)
            if pref:
                from openjiuwen.core.relation.engine import get_relation_engine

                # set_field 内部已落盘（与文本指令「记住我偏好 X」同一入口）；
                # 返回 False = 没落盘 → accept 明确失败，交给前端提示重试。
                # V4 R8：accept 是独立入口（旧效果落 relation_profile.json）。
                # 让 R7 不捕获（capture_entry=None），由下面按 R8 统一捕获一次，
                # 否则同一事实会产生两条 capture，M3 会把两条都算进分母。
                if not get_relation_engine().set_field(
                        "preferences", pref, capture_entry=None):
                    return {
                        "accepted": False,
                        "remembered": False,
                        "pref": pref,
                        "reason": "profile_not_persisted",
                    }
                _v4_capture_accept(pref, text)
            accepted = engine.mark_suggestion(text, accepted=True)
            return {"accepted": accepted, "remembered": bool(pref), "pref": pref}
        raise ValueError(f"unsupported method: {method}")


__all__ = ["ReflectionAdapter"]
