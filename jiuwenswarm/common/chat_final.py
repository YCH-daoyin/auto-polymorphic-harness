# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""chat.final 落地协议字段。

前端优先读 final_mode，避免用字符串 includes 启发式折叠整轮：
- patch_segment：覆写当前/匹配分段（工具打断后的默认路径）
- replace_turn：用 final 替换本轮全部助手气泡（需显式声明）
- append：追加新气泡
"""
from __future__ import annotations

from typing import Any, Mapping, MutableMapping

FINAL_MODE_PATCH_SEGMENT = "patch_segment"
FINAL_MODE_REPLACE_TURN = "replace_turn"
FINAL_MODE_APPEND = "append"


def annotate_chat_final(
    payload: Mapping[str, Any] | None,
    *,
    final_mode: str = FINAL_MODE_PATCH_SEGMENT,
) -> dict[str, Any]:
    """确保 chat.final payload 带 final_mode；已有显式值时不覆盖。"""
    out: dict[str, Any] = dict(payload or {})
    if out.get("event_type") and str(out.get("event_type")).strip() != "chat.final":
        return out
    existing = out.get("final_mode")
    if isinstance(existing, str) and existing.strip():
        return out
    out["final_mode"] = final_mode
    out.setdefault("event_type", "chat.final")
    return out


def ensure_retrieval_inplace(payload: MutableMapping[str, Any]) -> None:
    """P2-65：给 chat.final 就地附上本轮检索观测（`retrieval`，三态）。

    集中在这一处做，是为了覆盖**所有** chat.final 装配路径（P2-65 §4.2 的「1/3 轮丢字段」
    就是漏了别的路径）。取不到观测时**不写**（保持「缺失」而不是写假的 null）。
    """
    if str(payload.get("event_type") or "").strip() not in ("", "chat.final"):
        return
    if "retrieval" in payload:
        return
    try:
        from openjiuwen.core.memory.lite import retrieval_observer as _obs

        snap = _obs.snapshot()
    except Exception:
        return
    if snap is not None:
        payload["retrieval"] = snap


def ensure_l0_manifest_inplace(payload: MutableMapping[str, Any]) -> None:
    """V5：给 chat.final 附上本轮 L0 注入清单（`l0_manifest`）。

    **只在 `MOZI_MEMORY_V2=on`（读新表）时出现**；off/shadow 一律不写键 ——
    否则回滚后前端还会看到新表字段，会误以为新表仍在读。
    """
    if str(payload.get("event_type") or "").strip() not in ("", "chat.final"):
        return
    if "l0_manifest" in payload:
        return
    try:
        from openjiuwen.core.memory.lite import dual_write as _dw

        if _dw.read_mode() != _dw.MODE_ON:
            return
        from openjiuwen.core.memory.lite import l0_injection as _l0i

        snap = _l0i.last_manifest()
    except Exception:
        return
    if snap:
        payload["l0_manifest"] = snap


def ensure_final_mode_inplace(
    payload: MutableMapping[str, Any],
    *,
    final_mode: str = FINAL_MODE_PATCH_SEGMENT,
) -> None:
    """就地写入 final_mode（仅当缺失时）。"""
    if str(payload.get("event_type") or "").strip() not in ("", "chat.final"):
        return
    existing = payload.get("final_mode")
    if isinstance(existing, str) and existing.strip():
        return
    payload["final_mode"] = final_mode
