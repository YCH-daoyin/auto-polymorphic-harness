from types import SimpleNamespace

from openjiuwen.core.runner import Runner

from jiuwenswarm.server.runtime.agent_adapter.session_assembler import (
    _has_missing_owned_tool_resources,
)


def _adapter(cards, owner_id="owner1"):
    manager = SimpleNamespace(_owner_id=owner_id, _tools=cards)
    return SimpleNamespace(_instance=SimpleNamespace(ability_manager=manager))


def test_missing_owned_tool_resource_is_detected(monkeypatch):
    card = SimpleNamespace(id="bash_owner1", stateless=False)
    adapter = _adapter({"bash": card})
    monkeypatch.setattr(Runner.resource_mgr, "get_tool", lambda tool_id=None, **kw: None)
    assert _has_missing_owned_tool_resources(adapter) is True


def test_present_owned_tool_resource_is_healthy(monkeypatch):
    card = SimpleNamespace(id="bash_owner1", stateless=False)
    adapter = _adapter({"bash": card})
    monkeypatch.setattr(
        Runner.resource_mgr, "get_tool", lambda tool_id=None, **kw: object()
    )
    assert _has_missing_owned_tool_resources(adapter) is False


def test_stateless_and_unrelated_cards_are_ignored(monkeypatch):
    shared = SimpleNamespace(id="fetch_webpage", stateless=True)
    unrelated = SimpleNamespace(id="mcp.some.tool", stateless=False)
    adapter = _adapter({"fetch_webpage": shared, "some": unrelated})
    called = []
    monkeypatch.setattr(
        Runner.resource_mgr,
        "get_tool",
        lambda tool_id=None, **kw: called.append(tool_id) or None,
    )
    assert _has_missing_owned_tool_resources(adapter) is False
    assert called == []
