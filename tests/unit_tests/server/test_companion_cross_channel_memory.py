# coding: utf-8
"""Cross-channel memory: companion and work/code share one canonical transcript."""
import asyncio
import json

import pytest

from jiuwenswarm.server.runtime import companion_pipeline as cp
from jiuwenswarm.server.runtime.session import history_replay as replay
from jiuwenswarm.server.runtime.session import lifecycle as lc
from jiuwenswarm.server.runtime.session import session_history as history


@pytest.fixture
def stored_session(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    monkeypatch.setattr(lc, "get_agent_sessions_dir", lambda: sessions)
    monkeypatch.setattr(lc, "get_agent_root_dir", lambda: tmp_path)
    monkeypatch.setattr(history, "get_agent_sessions_dir", lambda: sessions)
    sid = "cross-channel-memory"
    lc.claim_runtime(sid)
    path = history.get_write_history_path(sid)
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(rows):
        path.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
            encoding="utf-8",
        )

    cp._COMPANION_HISTORY.pop(sid, None)
    cp._LAST_ROUTE.pop(sid, None)
    cp._ROUTE_HISTORY.pop(sid, None)
    yield sid, path, write
    cp._COMPANION_HISTORY.pop(sid, None)
    cp._LAST_ROUTE.pop(sid, None)
    cp._ROUTE_HISTORY.pop(sid, None)


def user(rid, content, channel="web"):
    return {"role": "user", "request_id": rid, "channel_id": channel, "content": content}


def final(rid, content, channel="web"):
    return {
        "role": "assistant", "request_id": rid, "channel_id": channel,
        "event_type": "chat.final", "content": content,
    }


def test_recent_conversation_filters_events_and_truncates(stored_session):
    sid, _, write = stored_session
    write([
        user("r1", "帮我把函数改一下"),
        {"role": "assistant", "request_id": "r1", "event_type": "chat.tool_call", "content": "tool"},
        {"role": "assistant", "request_id": "r1", "event_type": "chat.tool_result", "content": "result"},
        {"role": "assistant", "request_id": "r1", "event_type": "chat.final",
         "presentation": "tool_result", "content": "should not be a dialogue turn"},
        {"role": "assistant", "request_id": "r1", "event_type": "chat.final", "content": "改好了：" + "x" * 300},
        {"role": "assistant", "request_id": "r2", "event_type": "chat.error", "content": "failed"},
        user("r3", "现在做什么", channel="video_duplex"),
        final("r3", "收尾", channel="video_duplex"),
    ])
    rows = history.read_recent_conversation(sid, limit=4, max_chars=120)
    assert [row["role"] for row in rows] == ["user", "assistant", "user", "assistant"]
    assert rows[0] == {"role": "user", "content": "帮我把函数改一下"}
    assert rows[1]["content"].startswith("改好了：")
    assert rows[1]["content"].endswith("…")
    assert len(rows[1]["content"]) == 121
    assert rows[2] == {"role": "user", "content": "现在做什么"}
    assert rows[3] == {"role": "assistant", "content": "收尾"}


def test_recent_conversation_reads_only_a_bounded_tail(stored_session):
    sid, path, write = stored_session
    write([{"role": "user", "request_id": "huge", "content": "f" * 20_000}])
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(user("recent", "刚才说到哪了"), ensure_ascii=False) + "\n")
        stream.write(json.dumps(final("recent", "说到决策模型"), ensure_ascii=False) + "\n")
    rows = history.read_recent_conversation(sid, limit=2, max_tail_bytes=4096)
    assert rows == [
        {"role": "user", "content": "刚才说到哪了"},
        {"role": "assistant", "content": "说到决策模型"},
    ]


def test_recent_conversation_supports_legacy_json(stored_session, monkeypatch):
    sid, path, _ = stored_session
    monkeypatch.setenv("JIUWENSWARM_USE_LEGACY_HISTORY_JSON", "1")
    legacy = path.with_suffix(".json")
    legacy.write_text(json.dumps([user("old", "旧格式的话"), final("old", "旧格式回复")], ensure_ascii=False),
                      encoding="utf-8")
    rows = history.read_recent_conversation(sid, limit=4)
    assert rows == [
        {"role": "user", "content": "旧格式的话"},
        {"role": "assistant", "content": "旧格式回复"},
    ]


def test_recent_conversation_handles_missing_and_corrupt_tail(stored_session):
    sid, path, write = stored_session
    assert history.read_recent_conversation("no-such-session") == []
    write([user("r1", "还在")])
    with path.open("ab") as stream:
        stream.write(b'{"role":"user","content":"broken"\n')
    rows = history.read_recent_conversation(sid, limit=4)
    assert rows == [{"role": "user", "content": "还在"}]


def test_load_recent_dialogue_reads_canonical_history_across_restart(stored_session):
    sid, _, write = stored_session
    write([
        user("w1", "把决策函数接进影子模式"),
        {"role": "assistant", "request_id": "w1", "event_type": "chat.tool_call", "content": "write_file"},
        final("w1", "影子模式已经接上了。"),
    ])
    # No companion turn in this process: the work/code exchange must still show up.
    assert cp._COMPANION_HISTORY.get(sid) is None
    rows = asyncio.run(cp._load_recent_dialogue(sid))
    assert rows == [
        {"role": "user", "content": "把决策函数接进影子模式"},
        {"role": "assistant", "content": "影子模式已经接上了。"},
    ]
    # Simulated worker restart: same durable transcript still supplies the context.
    cp._COMPANION_HISTORY.pop(sid, None)
    assert asyncio.run(cp._load_recent_dialogue(sid)) == rows


def test_load_recent_dialogue_falls_back_to_in_process_history(monkeypatch):
    sid = "ephemeral-fallback-session"
    cp._COMPANION_HISTORY.pop(sid, None)
    cp._COMPANION_HISTORY[sid].extend([
        {"role": "user", "content": "你吃醋不"},
        {"role": "assistant", "content": "有一点。"},
    ])
    try:
        rows = asyncio.run(cp._load_recent_dialogue(sid))
        assert rows == [
            {"role": "user", "content": "你吃醋不"},
            {"role": "assistant", "content": "有一点。"},
        ]
    finally:
        cp._COMPANION_HISTORY.pop(sid, None)


def test_companion_entry_sees_work_channel_context_in_meta_and_main(stored_session, tmp_path):
    sid, _, write = stored_session
    write([
        user("w1", "帮我把 decision 函数改一下"),
        final("w1", "改好了，影子模式也接上了。"),
        {"role": "assistant", "request_id": "w1", "event_type": "chat.tool_result", "content": "noise"},
    ])
    calls = []

    async def fake_llm(messages, **kwargs):
        calls.append(messages)
        system = messages[0]["content"]
        if "元 LLM" in system:
            return json.dumps({
                "route": "companion", "why": "顺着刚才的工作聊两句", "confidence": 0.9,
                "need": False, "strategy": [], "ents": [], "facts": [], "guess": None, "now": "",
            }, ensure_ascii=False)
        return "记得，刚把 decision 函数改好。"

    out = asyncio.run(cp.entry_handle("刚才那个改到哪了？", sid, llm=fake_llm, workspace=tmp_path))
    assert out["route"] == "companion"
    assert len(calls) == 2
    meta_prompt = calls[0][-1]["content"]
    assert "【最近对话】" in meta_prompt
    assert "帮我把 decision 函数改一下" in meta_prompt
    assert "改好了，影子模式也接上了。" in meta_prompt
    main_messages = calls[1]
    assert [row["role"] for row in main_messages] == ["system", "user", "assistant", "user"]
    assert main_messages[1]["content"] == "帮我把 decision 函数改一下"
    assert main_messages[2]["content"] == "改好了，影子模式也接上了。"
    assert main_messages[3]["content"] == "刚才那个改到哪了？"


def test_companion_turns_are_visible_to_harness_restore(stored_session):
    sid, path, write = stored_session
    write([
        user("c1", "亲爱的你累不累", channel="web"),
        final("c1", "不累，你才该歇会儿。", channel="web"),
    ])
    rows = history.read_recent_conversation(sid, limit=4)
    assert [row["role"] for row in rows] == ["user", "assistant"]
    restored = replay.read_history_replay(sid)
    contents = [row.get("content") for row in restored.records]
    assert "亲爱的你累不累" in contents
    assert "不累，你才该歇会儿。" in contents
