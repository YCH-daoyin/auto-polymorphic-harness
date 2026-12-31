# coding: utf-8
import asyncio
import json

from jiuwenswarm.server.runtime import companion_pipeline as cp


def test_parse_meta_decision_keeps_skill_hints_for_task_and_companion():
    raw = json.dumps({
        "route": "code",
        "why": "要改代码",
        "confidence": 0.9,
        "task_hint": "实现动态 skill 加载",
        "skill_hints": [" safe-change ", "design-theory-review", "safe-change", "  ", "extra", "extra2"],
    }, ensure_ascii=False)
    d = cp.parse_meta_decision(raw, "改代码前先对齐基座", "s-hints")
    assert d["route"] == "code"
    assert d["skill_hints"] == ["safe-change", "design-theory-review", "extra"]

    raw_companion = json.dumps({
        "route": "companion", "why": "闲聊", "confidence": 0.8,
        "skill_hints": ["mozhi-human-nature-audit"],
        "need": False,
    }, ensure_ascii=False)
    dc = cp.parse_meta_decision(raw_companion, "你吃醋不", "s-hints")
    assert dc["skill_hints"] == ["mozhi-human-nature-audit"]

    fb = cp.fallback_decision("改代码", "s-hints-fb")
    assert fb["skill_hints"] == []


def test_meta_decide_injects_compact_menu_and_returns_hints(tmp_path, monkeypatch):
    monkeypatch.setattr(
        cp, "_skill_menu_for_meta",
        lambda workspace=None: "- `safe-change`: 改代码前流程\n- `workswarm-builtin`: 包内能力",
    )
    seen = {}

    async def fake_llm(messages, **kwargs):
        seen["messages"] = messages
        return json.dumps({
            "route": "code",
            "why": "改代码任务",
            "confidence": 0.92,
            "sticky": False,
            "task_hint": "给技能加载加动态检索",
            "skill_hints": ["safe-change", "design-theory-review"],
        }, ensure_ascii=False)

    sid = "s-meta-menu"
    cp._LAST_ROUTE.pop(sid, None)
    cp._ROUTE_HISTORY.pop(sid, None)
    d = asyncio.run(cp.meta_decide("给技能加载加动态检索", sid, llm=fake_llm, workspace=tmp_path))
    assert d["route"] == "code"
    assert d["skill_hints"] == ["safe-change", "design-theory-review"]
    user_msg = seen["messages"][1]["content"]
    assert "可用技能菜单" in user_msg
    assert "safe-change" in user_msg
    assert "workswarm-builtin" in user_msg
    system_msg = seen["messages"][0]["content"]
    assert "skill_hints" in system_msg
