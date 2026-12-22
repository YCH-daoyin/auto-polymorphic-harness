# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""P2-52：accept 建议后画像必须落盘（重启不丢），拒绝不落盘。

覆盖 AgentServer 侧真实入口 ``ReflectionAdapter._dispatch``：
- accept → 画像写进 relation state 文件，且新实例（零内存）能读回；
- reject → 画像文件里不出现该偏好；
- 已拒绝再 accept → 不写画像（守住「拒绝=不晋升」）；
- 画像落盘失败 → ``accepted=False`` 且队列**未被消费**（可重试）。
"""

import os
import stat

import pytest
from openjiuwen.core.reflection import engine as reflection_engine_module
from openjiuwen.core.reflection.engine import ReflectionEngine, bind_reflection_engine
from openjiuwen.core.relation import engine as relation_engine_module
from openjiuwen.core.relation.engine import RelationEngine

from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.server.runtime.gateway_adapter.reflection_adapter import ReflectionAdapter

SUGGEST = "建议把「偏好 用 Nim 写服务」加入画像（待用户确认）"
PREF = "用 Nim 写服务"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """准备：反思队列（data_dir）+ 关系画像（state_path）都在 tmp 里。"""
    data_dir = tmp_path / "reflection"
    data_dir.mkdir()
    refl = ReflectionEngine(data_dir=str(data_dir))
    bind_reflection_engine(refl)

    state = tmp_path / "relation_profile.json"
    rel = RelationEngine(state_path=str(state))
    monkeypatch.setattr(relation_engine_module, "_ENGINE", rel)
    yield {"refl": refl, "rel": rel, "state": state, "data_dir": data_dir}
    # 还原单例，避免污染其它用例
    monkeypatch.setattr(relation_engine_module, "_ENGINE", None)
    bind_reflection_engine(None)  # type: ignore[arg-type]


def _seed_pending(refl: ReflectionEngine) -> None:
    refl.reflect(now=1_800_000_000.0, candidate_preferences=[PREF])


def test_accept_persists_profile_to_disk(env):
    """★ 判据：accept 后新实例（零内存）能读回该偏好。"""
    refl, state = env["refl"], env["state"]
    _seed_pending(refl)
    assert SUGGEST in refl.pending_suggestions(now=1_800_000_100.0)

    payload = ReflectionAdapter._dispatch(ReqMethod.REFLECTION_SUGGEST_ACCEPT, {"text": SUGGEST})
    assert payload["accepted"] is True
    assert payload["remembered"] is True
    assert payload["pref"] == PREF
    assert state.exists() and PREF in state.read_text(encoding="utf-8")

    # 新进程语义：新建实例、零内存
    assert PREF in RelationEngine(state_path=str(state)).view()["profile"]["preferences"]


def test_reject_does_not_persist_profile(env):
    refl, state = env["refl"], env["state"]
    _seed_pending(refl)
    payload = ReflectionAdapter._dispatch(ReqMethod.REFLECTION_SUGGEST_REJECT, {"text": SUGGEST})
    assert payload["rejected"] is True
    # 画像文件不存在，或存在但不含该偏好
    if state.exists():
        assert PREF not in state.read_text(encoding="utf-8")
    assert RelationEngine(state_path=str(state)).view()["profile"]["preferences"] == []


def test_accept_after_reject_does_not_write_profile(env):
    """已拒绝再 accept：不写画像（守住 P2-37「拒绝=不晋升」）。"""
    refl, state = env["refl"], env["state"]
    _seed_pending(refl)
    ReflectionAdapter._dispatch(ReqMethod.REFLECTION_SUGGEST_REJECT, {"text": SUGGEST})
    before = state.read_text(encoding="utf-8") if state.exists() else ""

    payload = ReflectionAdapter._dispatch(ReqMethod.REFLECTION_SUGGEST_ACCEPT, {"text": SUGGEST})
    assert payload["accepted"] is False
    assert payload.get("reason") == "already_handled"
    after = state.read_text(encoding="utf-8") if state.exists() else ""
    assert after == before  # 画像未被追加


def test_profile_persist_failure_keeps_item_retryable(env, tmp_path):
    """画像落盘失败 → accepted=False，且队列**未被消费**（用户可重试）。"""
    if os.geteuid() == 0:
        pytest.skip("root 会绕过权限位")
    refl = env["refl"]
    _seed_pending(refl)

    ro = tmp_path / "ro"
    ro.mkdir()
    rel_bad = RelationEngine(state_path=str(ro / "relation_profile.json"))
    relation_engine_module._ENGINE = rel_bad
    os.chmod(ro, stat.S_IRUSR | stat.S_IXUSR)
    try:
        payload = ReflectionAdapter._dispatch(
            ReqMethod.REFLECTION_SUGGEST_ACCEPT, {"text": SUGGEST}
        )
        assert payload["accepted"] is False
        assert payload["remembered"] is False
        assert payload.get("reason") == "profile_not_persisted"
        # 队列没被消费：仍是 pending、可重试
        assert SUGGEST in refl.pending_suggestions(now=1_800_000_100.0)
    finally:
        os.chmod(ro, 0o700)


def test_accept_survives_engine_restart_end_to_end(env):
    """队列 + 画像都落盘后：新实例同时能读到「已处理」与「画像有该偏好」。"""
    refl, state = env["refl"], env["state"]
    _seed_pending(refl)
    ReflectionAdapter._dispatch(ReqMethod.REFLECTION_SUGGEST_ACCEPT, {"text": SUGGEST})

    refl2 = ReflectionEngine(data_dir=str(env["data_dir"]))  # 新实例（等价重启）
    assert refl2.pending_suggestions(now=1_800_000_100.0) == []
    assert refl2.is_suggestion_handled(SUGGEST) is True
    assert PREF in RelationEngine(state_path=str(state)).view()["profile"]["preferences"]
