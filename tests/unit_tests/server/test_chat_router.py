# coding: utf-8
from jiuwenswarm.server.runtime.chat_router import (
    build_chat_system_prompt,
    is_light_chat_origin,
    looks_like_small_talk,
    route_user_text,
)


def test_casual_chat_routes_to_chat():
    assert route_user_text("你饿不饿，晚上准备吃点啥", "s1") == "chat"
    assert route_user_text("哈哈晚安", "s1") == "chat"


def test_task_routes_to_task():
    assert route_user_text("帮我修一下脚本", "s2") == "task"
    assert route_user_text("这个bug怎么修", "s2") == "task"


def test_continuation_sticks_to_task():
    assert route_user_text("帮我修一下脚本", "s3") == "task"
    assert route_user_text("继续", "s3") == "task"


def test_chat_prompt_forbids_reasoning_and_tools():
    prompt = build_chat_system_prompt()
    assert "不用展示思考" in prompt
    assert "不用工具" in prompt


def test_world_event_never_enters_light_chat():
    assert is_light_chat_origin("web")
    assert is_light_chat_origin("")
    assert is_light_chat_origin("manual_free_text")
    assert is_light_chat_origin("pasted_or_unknown")
    assert not is_light_chat_origin("world_event")
    assert not is_light_chat_origin("self_restart_continue")
    assert not is_light_chat_origin("commitment_due")


def test_rule_fallback_small_talk_only():
    assert looks_like_small_talk("你吃醋不呀？就随口问问，别当真。")
    assert looks_like_small_talk("哈哈晚安")
    assert looks_like_small_talk("继续")
    assert not looks_like_small_talk("执行每日反思。先读这份格式契约，严格按它产出：\n/home/x/REFLECTION-FORMAT.md")
    assert not looks_like_small_talk("问问老姚：Stack-chan 到货了没有？如果到了，就按 docs/zh/Stack-chan/00-方案.md 从 Phase 1 开始")
    assert not looks_like_small_talk("帮我修一下脚本")
