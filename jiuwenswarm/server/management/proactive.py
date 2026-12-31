# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Proactive management; resources remain owned by its injected host."""

# These domain providers and their compatibility facade are one Worker
# implementation, sharing host-owned lifecycle state rather than a public API.
# pylint: disable=protected-access

from __future__ import annotations

import logging
from typing import Any
import asyncio

from jiuwenswarm.common.schema.agent import AgentRequest
from jiuwenswarm.common.schema.agent import AgentResponse

logger = logging.getLogger(__name__)


class ProactiveManagement:
    def __init__(self, host):
        self.host = host

    async def _handle_proactive_tick(self, ws: Any, request: AgentRequest, send_lock: asyncio.Lock) -> None:
        """Soft no-op: proactive recommendation removed; keep gateway cron sync happy."""
        resp = AgentResponse(
            request_id=request.request_id,
            channel_id=request.channel_id,
            ok=True,
            payload={"status": "skipped", "success": False, "reason": "proactive_removed"},
        )
        wire = self.host.services.encode_response(resp, response_id=request.request_id)
        async with send_lock:
            await self.host.services.send(ws, wire)

    async def _handle_proactive_feedback(self, ws: Any, request: AgentRequest, send_lock: asyncio.Lock) -> None:
        """Proactive recommendation feedback path removed; keep Mozi association feedback."""
        params = request.params if isinstance(request.params, dict) else {}
        feedback_kind = str(params.get("feedback_kind") or "")
        if feedback_kind == "association":
            source_ref = str(params.get("source_ref") or "").strip()
            ftype = str(params.get("feedback_type") or "").strip()
            if not source_ref or ftype not in ("like", "ignore", "correct"):
                resp = AgentResponse(
                    request_id=request.request_id,
                    channel_id=request.channel_id,
                    ok=False,
                    payload={"error": "Invalid params: source_ref and feedback_type (like|ignore|correct) required"},
                )
            else:
                try:
                    from openjiuwen.core.foundation.llm.semantic_router import record_association_feedback
                    record_association_feedback(ftype, source_ref)
                    resp = AgentResponse(
                        request_id=request.request_id,
                        channel_id=request.channel_id,
                        ok=True,
                        payload={"status": "association_feedback_recorded", "source_ref": source_ref},
                    )
                except Exception as exc:  # noqa: BLE001
                    resp = AgentResponse(
                        request_id=request.request_id,
                        channel_id=request.channel_id,
                        ok=False,
                        payload={"error": str(exc)},
                    )
            wire = self.host.services.encode_response(resp, response_id=request.request_id)
            async with send_lock:
                await self.host.services.send(ws, wire)
            return
        resp = AgentResponse(
            request_id=request.request_id,
            channel_id=request.channel_id,
            ok=True,
            payload={"status": "skipped", "reason": "proactive_removed"},
        )
        wire = self.host.services.encode_response(resp, response_id=request.request_id)
        async with send_lock:
            await self.host.services.send(ws, wire)
