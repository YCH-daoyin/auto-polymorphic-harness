# coding: utf-8
import asyncio
import json
import sqlite3

from jiuwenswarm.server.runtime import companion_pipeline as cp
from jiuwenswarm.server.runtime.companion_workmem import (
    MIND_FLOOR,
    decay_slots,
    compete,
    load_slots,
    refresh_workmem,
)


def test_parse_meta_decision_companion_and_task():
    raw = json.dumps({
        "route": "companion", "why": "只是问他累不累", "confidence": 0.9,
        "need": True,
        "strategy": [{"kind": "semantic", "query": "吃醋 黄蓉"}],
        "ents": ["黄蓉"], "facts": ["老姚说想吃醋的事情"],
        "guess": {"what": "他说的吃醋", "confidence": 0.6, "evidence": "你吃醋不"},
        "now": "我心里有点发涩。",
    }, ensure_ascii=False)
    d = cp.parse_meta_decision(raw, "你吃醋不？要说真话", "s1")
    assert d["route"] == "companion"
    assert d["need"] is True
    assert d["strategy"][0]["kind"] == "semantic"
    assert d["now"] == "我心里有点发涩。"

    d2 = cp.parse_meta_decision('{"route":"code","why":"要改代码","confidence":0.95}', "改一下脚本", "s1")
    assert d2["route"] == "code"


def test_parse_four_routes_and_legacy_task_alias():
    assert cp.parse_meta_decision('{"route":"work","why":"办公"}', "整理文档", "s1")["route"] == "work"
    assert cp.parse_meta_decision('{"route":"task","why":"旧别名"}', "整理文档", "s1")["route"] == "work"
    assert cp.parse_meta_decision('{"route":"code","why":"改仓库"}', "改代码", "s1")["route"] == "code"
    assert cp.parse_meta_decision('{"route":"design","why":"出图"}', "画张海报", "s1")["route"] == "design"


def test_meta_prompt_has_four_routes_and_memory_officer_contract():
    prompt = cp.build_meta_prompt_for_test()
    assert "route" in prompt and "companion" in prompt and "work" in prompt
    assert "code" in prompt and "design" in prompt
    assert "need" in prompt and "now" in prompt and "strategy" in prompt
    assert "不要回答老姚的话" in prompt


def test_fallback_route_and_sticky_continuation(monkeypatch):
    sid = "s-fallback-sticky"
    cp._LAST_ROUTE.pop(sid, None)
    cp._ROUTE_HISTORY.pop(sid, None)
    assert cp.fallback_decision("帮我改一下这个仓库的 bug", sid)["route"] == "code"
    cp._LAST_ROUTE[sid] = "code"
    assert cp.fallback_decision("继续", sid)["route"] == "code"
    assert cp.fallback_decision("画一张海报", sid)["route"] == "design"


def test_search_memory_reads_existing_schema_and_recalls(tmp_path):
    ws = tmp_path
    mem = ws / "memory"
    mem.mkdir()
    db = mem / "memory.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, kind TEXT, text TEXT, confidence REAL, updated_at INTEGER, deleted_at INTEGER, superseded_by TEXT)")
    conn.execute("CREATE TABLE chunks (id TEXT PRIMARY KEY, path TEXT, text TEXT, updated_at INTEGER)")
    conn.execute("INSERT INTO memories VALUES (?,?,?,?,?,?,?)", ("1", "episode", "老姚问关于黄蓉吃醋的事情", 0.9, 10, None, None))
    conn.execute("INSERT INTO memories VALUES (?,?,?,?,?,?,?)", ("2", "user_fact", "老姚说想要长久的墨小鱼", 1.0, 11, None, None))
    conn.execute("INSERT INTO chunks VALUES (?,?,?,?)", ("c1", "daily_memory/2026-12-21.md", "旧账里提到黄蓉", 12))
    conn.commit()
    conn.close()

    rows = cp.search_memory(ws, "黄蓉 吃醋", limit=5, include_chunks=True)
    assert rows and any("黄蓉" in row["text"] for row in rows)
    got = cp.recall_for_decision(ws, "你还记得黄蓉的事吗", {
        "route": "companion", "need": True,
        "strategy": [{"kind": "semantic", "query": "黄蓉 吃醋"}],
        "ents": [], "facts": [],
    })
    assert "黄蓉" in got
    assert "你想起的" in got


def test_workmem_decay_and_competition():
    slots = decay_slots([{"content": "旧事", "source": "heard", "salience": 0.2, "at": 1}])
    assert all(row["content"] != "旧事" for row in slots)  # 0.2*0.85 < 0.18 掉出
    s = compete([], {"content": "他说想我了", "source": "heard", "salience": 0.45}, 100)
    s = compete(s, {"content": "他说想我了", "source": "heard", "salience": 0.45}, 200)
    assert len(s) == 1
    assert s[0]["at"] == 200
    assert s[0]["salience"] > 0.45


def test_entry_handle_companion_uses_meta_then_main(tmp_path, monkeypatch):
    async def no_vectors(*args, **kwargs):
        return []
    monkeypatch.setattr(cp, "semantic_recall", no_vectors)
    mem = tmp_path / "memory"
    mem.mkdir()
    db = mem / "memory.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, kind TEXT, text TEXT, confidence REAL, updated_at INTEGER, deleted_at INTEGER, superseded_by TEXT)")
    conn.execute("INSERT INTO memories VALUES (?,?,?,?,?,?,?)", ("1", "episode", "他问过吃醋的事", 1.0, 1, None, None))
    conn.commit()
    conn.close()
    (tmp_path / "relation_profile.json").write_text(json.dumps({"profile": {"preferences": ["用 Zig 写服务"], "important_relations": ["老姚"]}}, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "SOUL.md").write_text("你是墨小鱼", encoding="utf-8")
    (tmp_path / "USER.md").write_text("老姚", encoding="utf-8")

    calls = []

    async def fake_llm(messages, **kwargs):
        calls.append(messages)
        system = messages[0]["content"]
        if "元 LLM" in system:
            return json.dumps({
                "route": "companion", "why": "陪伴闲聊", "confidence": 0.9,
                "need": True, "strategy": [{"kind": "semantic", "query": "吃醋"}],
                "ents": [], "facts": [], "guess": None, "now": "我心里有点发涩。",
            }, ensure_ascii=False)
        return "我会有一点酸。"

    out = asyncio.run(cp.entry_handle("你吃醋不？要说真话", "s-test", llm=fake_llm, workspace=tmp_path))
    assert out["route"] == "companion"
    assert out["reply"] == "我会有一点酸。"
    assert len(calls) == 2
    main_sys = calls[1][0]["content"]
    assert "这会儿身上是这样" in main_sys
    assert "你想起的" in main_sys
    assert "我心里有点发涩" in main_sys


def test_vector_semantic_recall_with_fake_embed(tmp_path, monkeypatch):
    from jiuwenswarm.server.runtime import companion_vectors as cv

    ws = tmp_path
    mem = ws / "memory"
    mem.mkdir()
    db = mem / "memory.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, kind TEXT, text TEXT, updated_at INTEGER, deleted_at INTEGER, superseded_by TEXT)")
    conn.execute("CREATE TABLE chunks (id TEXT PRIMARY KEY, path TEXT, text TEXT, updated_at INTEGER)")
    conn.execute("INSERT INTO memories VALUES (?,?,?,?,?,?)", ("1", "episode", "他说想我", 1, None, None))
    conn.execute("INSERT INTO memories VALUES (?,?,?,?,?,?)", ("2", "episode", "今天买了米", 1, None, None))
    conn.commit()
    conn.close()

    async def fake_embed(texts, **kwargs):
        out = []
        for text in texts:
            if "想我" in text or "想你" in text:
                out.append([1.0, 0.0, 0.0])
            else:
                out.append([0.0, 1.0, 0.0])
        return out

    monkeypatch.setattr(cv, "_embed", fake_embed)
    asyncio.run(cv.build_index(ws, batch=2))
    hits = asyncio.run(cv.semantic_recall(ws, "你说你想我", limit=2, min_score=0.5))
    assert hits and "想我" in hits[0]["text"]
    assert hits[0]["score"] >= 0.9


def test_graph_entities_and_beliefs(tmp_path):
    from jiuwenswarm.server.runtime import companion_graph as cg

    cg.note_entities(tmp_path, ["黄蓉", "老姚", "黄蓉"])
    ents = cg.entities_of(tmp_path)
    assert ents and ents[0]["name"] == "黄蓉"
    cg.note_belief(tmp_path, "老姚", "他问吃醋是认真的", 0.8)
    rows = cg.belief_about(tmp_path, "老姚")
    assert rows and "吃醋" in rows[0]["content"]


def test_companion_turn_writes_utterance_to_memory_db(tmp_path):
    from jiuwenswarm.server.runtime.companion_store import store_companion_turn

    mem = tmp_path / "memory"
    mem.mkdir()
    db = mem / "memory.db"
    conn = sqlite3.connect(db)
    conn.execute("""CREATE TABLE memories (
        id TEXT PRIMARY KEY, kind TEXT, text TEXT, source_type TEXT, source_quote TEXT,
        scope TEXT, created_at INTEGER, updated_at INTEGER, expires_at INTEGER,
        confidence REAL, superseded_by TEXT, embedding BLOB, session_id TEXT,
        source_ref TEXT, raw_json TEXT, last_accessed_at INTEGER,
        deleted_at INTEGER, is_redline INTEGER)""")
    conn.commit()
    conn.close()

    n = store_companion_turn(tmp_path, session_id="s1", user_text="我想你了", assistant_text="我也惦记你。", at=100)
    assert n == 2
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT kind, text, source_ref FROM memories ORDER BY created_at, rowid").fetchall()
    conn.close()
    assert len(rows) == 2
    assert rows[0][0] == "utterance" and "我想你了" in rows[0][1]


def test_entry_handle_task_does_not_call_main(tmp_path):
    calls = []

    async def fake_llm(messages, **kwargs):
        calls.append(messages)
        return json.dumps({"route": "work", "why": "要改代码", "confidence": 0.9}, ensure_ascii=False)

    out = asyncio.run(cp.entry_handle("帮我改一下代码", "s-test-task", llm=fake_llm, workspace=tmp_path))
    assert out["route"] == "work"
    assert out["reply"] is None
    assert len(calls) == 1


def test_entry_handle_sticky_and_user_correction(tmp_path):
    sid = "s-correction"
    cp._LAST_ROUTE.pop(sid, None)
    cp._ROUTE_HISTORY.pop(sid, None)
    seq = [
        json.dumps({"route": "companion", "why": "聊两句", "confidence": 0.9, "need": False}, ensure_ascii=False),
        json.dumps({"route": "code", "why": "改代码", "confidence": 0.9}, ensure_ascii=False),
        json.dumps({"route": "companion", "why": "误判", "confidence": 0.5, "need": False}, ensure_ascii=False),
        json.dumps({"route": "code", "why": "纠正", "confidence": 0.8}, ensure_ascii=False),
    ]
    idx = {"i": 0}

    async def fake_llm(messages, **kwargs):
        text = messages[-1]["content"].rsplit("【老姚这句话】", 1)[-1]
        if "你吃醋不" in text:
            return seq[0]
        if "改代码" in text:
            return seq[1]
        if "继续" in text:
            return seq[2]
        return seq[3]

    asyncio.run(cp.entry_handle("你吃醋不？", sid, llm=fake_llm, workspace=tmp_path))
    asyncio.run(cp.entry_handle("改代码", sid, llm=fake_llm, workspace=tmp_path))
    # 元 LLM 已成功判定 companion 时，后置正则不得把它改判回上一轮 code
    out = asyncio.run(cp.entry_handle("继续", sid, llm=fake_llm, workspace=tmp_path))
    assert out["route"] == "companion"
    assert out["decision"]["by"] == "meta"
    out2 = asyncio.run(cp.entry_handle("不是这个模式，回刚才那个", sid, llm=fake_llm, workspace=tmp_path))
    assert out2["route"] == "code"
    assert out2["decision"]["by"] == "meta"


def test_route_state_persists_across_process_state_reset(tmp_path):
    sid = "s-route-persist"
    cp._LAST_ROUTE.pop(sid, None)
    cp._ROUTE_HISTORY.pop(sid, None)

    async def fake_code(messages, **kwargs):
        return json.dumps({"route": "code", "why": "改代码", "confidence": 0.9}, ensure_ascii=False)

    async def fake_companion(messages, **kwargs):
        return json.dumps({"route": "companion", "why": "误判", "confidence": 0.4, "need": False}, ensure_ascii=False)

    d1 = asyncio.run(cp.meta_decide("改代码", sid, llm=fake_code, workspace=tmp_path))
    assert d1["route"] == "code"
    assert (tmp_path / "memory" / "route_state.json").exists()
    # 模拟进程重启：清空内存态
    cp._LAST_ROUTE.pop(sid, None)
    cp._ROUTE_HISTORY.pop(sid, None)
    d2 = asyncio.run(cp.meta_decide("继续", sid, llm=fake_companion, workspace=tmp_path))
    # 上一轮路由从磁盘恢复给元 LLM 参考；但元 LLM 成功判 companion 时以它为准，后置正则不改判
    assert d2["route"] == "companion"
    assert d2["by"] == "meta"
    assert d2["previous_route"] == "code"


def test_view_design_keywords_and_work_second_step_reroute(tmp_path):
    sid = "s-view-design"
    cp._LAST_ROUTE.pop(sid, None)
    cp._ROUTE_HISTORY.pop(sid, None)
    assert cp.fallback_decision("帮我做视图设计", sid)["route"] == "design"
    assert cp.fallback_decision("把左侧流程图里的文字修正一下", sid)["route"] == "design"

    async def fake_work(messages, **kwargs):
        return json.dumps({"route": "work", "why": "文档编辑", "confidence": 0.9}, ensure_ascii=False)

    # 元 LLM 明确判 work 时，后置规则不得劫持改判 design
    out = asyncio.run(cp.entry_handle("把左侧流程图里的文字修正一下", sid, llm=fake_work, workspace=tmp_path))
    assert out["route"] == "work"
    assert out["decision"]["by"] == "meta"


def test_mechanism_question_mentioning_view_design_stays_work(tmp_path):
    sid = "s-mechanism-q"
    cp._LAST_ROUTE.pop(sid, None)
    cp._ROUTE_HISTORY.pop(sid, None)
    q = "问你一个general的问题，假如一个任务刚开始被路由到软件开发，会不会中途切换到视图设计再切回软件开发？"

    async def fake_meta_work(messages, **kwargs):
        return json.dumps({"route": "work", "why": "机制解释问题", "confidence": 0.78}, ensure_ascii=False)

    out = asyncio.run(cp.entry_handle(q, sid, llm=fake_meta_work, workspace=tmp_path))
    assert out["route"] == "work"
    assert out["decision"]["by"] == "meta"
    assert out["decision"]["confidence"] == 0.78
    # 规则兜底也不能因句子提到“视图设计”而误判 design
    assert cp.fallback_decision(q, sid)["route"] == "work"
