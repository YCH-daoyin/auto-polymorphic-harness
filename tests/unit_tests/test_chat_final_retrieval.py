"""P2-65 §十：retrieval 附着的集中入口（路径对账的单测）。"""

from jiuwenswarm.common.chat_final import ensure_retrieval_inplace


def _reset_observer():
    from openjiuwen.core.memory.lite import retrieval_observer as obs

    obs.reset()


def test_attaches_snapshot_to_chat_final(monkeypatch):
    from openjiuwen.core.memory.lite import retrieval_observer as obs

    monkeypatch.setattr(obs, "snapshot", lambda: {"executed": True, "tool_calls": ["memory_search"]})
    payload = {"event_type": "chat.final", "content": "hi"}
    ensure_retrieval_inplace(payload)
    assert payload["retrieval"] == {"executed": True, "tool_calls": ["memory_search"]}


def test_skips_non_final_events(monkeypatch):
    from openjiuwen.core.memory.lite import retrieval_observer as obs

    monkeypatch.setattr(obs, "snapshot", lambda: {"executed": True})
    payload = {"event_type": "chat.delta", "content": "x"}
    ensure_retrieval_inplace(payload)
    assert "retrieval" not in payload


def test_does_not_overwrite_existing(monkeypatch):
    from openjiuwen.core.memory.lite import retrieval_observer as obs

    monkeypatch.setattr(obs, "snapshot", lambda: {"executed": False})
    payload = {"event_type": "chat.final", "retrieval": {"executed": True}}
    ensure_retrieval_inplace(payload)
    assert payload["retrieval"] == {"executed": True}


def test_no_snapshot_means_no_key(monkeypatch):
    """取不到观测时保持「缺失」，不能伪造 null（三态要求）。"""
    from openjiuwen.core.memory.lite import retrieval_observer as obs

    monkeypatch.setattr(obs, "snapshot", lambda: None)
    payload = {"event_type": "chat.final"}
    ensure_retrieval_inplace(payload)
    assert "retrieval" not in payload
