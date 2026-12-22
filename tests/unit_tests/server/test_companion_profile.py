# coding: utf-8
"""拆层第一刀：陪伴 profile 默认与自定义覆盖。"""
import asyncio
import json
from pathlib import Path

from jiuwenswarm.server.runtime import companion_profile as profile_mod
from jiuwenswarm.server.runtime import companion_pipeline as cp


def test_profile_defaults():
    p = profile_mod.load_profile()
    assert p["assistant_name"] == "墨小鱼"
    assert p["user_address"] == "老姚"
    assert p["sidebar_labels"]["design"] == "视图设计"


def test_profile_file_overrides_prompt_and_sidebar_labels(tmp_path: Path, monkeypatch):
    custom = tmp_path / "custom_profile.json"
    custom.write_text(json.dumps({
        "assistant_name": "小助手",
        "user_address": "朋友",
        "identity_line": "你是小助手，一位通用任务助手。",
        "world_line": "你在本地工作区帮用户做事。",
        "style_line": "说话直接、清楚。",
        "sidebar_labels": {"design": "视觉设计"},
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("MOZI_PROFILE_PATH", str(custom))
    p = profile_mod.load_profile(tmp_path)
    assert p["assistant_name"] == "小助手"
    assert p["sidebar_labels"]["design"] == "视觉设计"
    assert p["sidebar_labels"]["code"] == "软件开发"  # 未覆盖的键保持默认

    prompt = cp.build_companion_system_prompt(
        workspace=None, decision={"route": "companion"}, recalled="", slots=[]
    )
    assert "你是小助手，一位通用任务助手。" in prompt
    assert "墨小鱼" not in prompt


def test_meta_prompt_uses_profile_names(tmp_path: Path, monkeypatch):
    custom = tmp_path / "custom_profile.json"
    custom.write_text(json.dumps({
        "assistant_name": "小助手",
        "user_address": "朋友",
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("MOZI_PROFILE_PATH", str(custom))
    seen = {}

    async def fake_llm(messages, **kwargs):
        seen["system"] = messages[0]["content"]
        seen["user"] = messages[-1]["content"]
        return json.dumps({"route": "work", "why": "test", "confidence": 0.5}, ensure_ascii=False)

    sid = "s-profile-meta"
    cp._LAST_ROUTE.pop(sid, None)
    cp._ROUTE_HISTORY.pop(sid, None)
    asyncio.run(cp.meta_decide("帮我排个计划", sid, llm=fake_llm, workspace=tmp_path))
    assert "朋友这句话" in seen["user"]
    assert "小助手的“元 LLM”" in seen["system"]
    assert "老姚" not in seen["system"] and "墨小鱼" not in seen["system"]
