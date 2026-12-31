# coding: utf-8
from jiuwenswarm.server.runtime import task_ledger as tl


def test_task_ledger_lifecycle_and_context(tmp_path):
    ws = tmp_path
    task = tl.create_task(ws, "s1", title="多态改造", goal="完成 Phase4", acceptance=["测试通过"], route="code", task_id="t1", now=100)
    assert task["id"] == "t1"
    s1 = tl.add_step(ws, "t1", "设计 schema", seq=1, status="done", now=101)
    tl.add_step(ws, "t1", "接路由", seq=2, status="pending", now=102)
    tl.update_step(ws, s1, verification="单测", status="done")
    tl.add_artifact(ws, "t1", kind="file", path="docs/plan.md", summary="计划文档", now=103)
    tl.add_decision(ws, "t1", decision="先做账本再做注入", reason="可回滚", now=104)
    tl.add_attempt(ws, "t1", attempt="首次接路由", error="缺字段", now=105)
    tl.add_lesson(ws, "t1", lesson="先写会红的断言", confirmed=True, now=106)
    tl.update_task(ws, "t1", next_step="接上下文注入", now=107)

    snap = tl.task_snapshot(ws, "t1")
    assert snap and snap["title"] == "多态改造"
    assert len(snap["steps"]) == 2 and snap["steps"][0]["status"] == "done"
    assert snap["artifacts"][0]["path"] == "docs/plan.md"
    assert snap["decisions"][-1]["decision"] == "先做账本再做注入"

    ctx = tl.task_context(ws, "s1")
    assert "多态改造" in ctx and "验收" in ctx and "下一步：接上下文注入" in ctx
    assert "最近失败" in ctx


def test_upsert_task_for_turn_reuses_active_and_switches_route(tmp_path):
    ws = tmp_path
    t1 = tl.upsert_task_for_turn(ws, "s2", "整理文档", route="work", task_hint="整理文档", now=1)
    t2 = tl.upsert_task_for_turn(ws, "s2", "继续整理", route="work", now=2)
    assert t1["id"] == t2["id"]
    assert len(tl.task_snapshot(ws, t1["id"])["decisions"]) >= 2
    t3 = tl.upsert_task_for_turn(ws, "s2", "改代码", route="code", now=3)
    assert t3["id"] != t1["id"]
    assert tl.get_active_task(ws, "s2")["route"] == "code"


def test_search_tasks(tmp_path):
    ws = tmp_path
    tl.create_task(ws, "s3", title="Phase4 任务账本", goal="结构化状态", task_id="tA", now=1)
    tl.create_task(ws, "s3", title="视觉海报", goal="做图", task_id="tB", now=2)
    rows = tl.search_tasks(ws, "任务账本")
    assert rows and rows[0]["id"] == "tA"


def test_observe_harness_event_writes_steps_verification_errors_and_reply(tmp_path):
    ws = tmp_path
    task = tl.upsert_task_for_turn(ws, "s4", "跑测试", route="code", task_hint="修复 bug")
    assert task["id"]
    tl.observe_harness_event(ws, "s4", "chat.tool_call", {"tool_call": {"name": "bash", "arguments": "pytest -q"}})
    tl.observe_harness_event(ws, "s4", "chat.tool_result", {"tool_name": "bash", "success": True, "result": "20 passed"})
    tl.observe_harness_event(ws, "s4", "chat.tool_result", {"tool_name": "edit_file", "success": False, "error": "no match"})
    tl.observe_harness_event(ws, "s4", "chat.final", {"content": "已修复并通过测试"})
    snap = tl.task_snapshot(ws, task["id"])
    assert any("bash" in s["title"] for s in snap["steps"])
    assert any(s["title"] == "调用 bash" and s["status"] == "done" for s in snap["steps"])
    assert any(a["kind"] == "verification" and "20 passed" in a["summary"] for a in snap["artifacts"])
    assert any("no match" in (a["error"] or "") for a in snap["attempts"])
    assert any(a["kind"] == "reply" for a in snap["artifacts"])

    tl.observe_harness_event(ws, "s4", "chat.error", {"error": "boom"})
    assert tl.get_task(ws, task["id"])["status"] == "blocked"


def test_promote_confirmed_lessons_to_memory_and_token_budget(tmp_path):
    import json
    import sqlite3

    ws = tmp_path
    mem = ws / "memory"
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

    tl.create_task(ws, "s5", title="长任务", goal="验证", task_id="t5")
    tl.add_lesson(ws, "t5", lesson="先写会红的断言再实现", confirmed=True)
    lesson2 = tl.add_lesson(ws, "t5", lesson="这条还没确认", confirmed=False)
    for i in range(20):
        tl.add_step(ws, "t5", f"很长的步骤标题用于 token 压缩对比 {i}", status="done", detail="x" * 200)
    n = tl.promote_confirmed_lessons(ws, "t5")
    assert n == 1
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT kind, text, source_ref FROM memories").fetchall()
    conn.close()
    assert len(rows) == 1 and rows[0][1] == "先写会红的断言再实现" and rows[0][2] == "task_ledger:t5"
    assert tl.promote_confirmed_lessons(ws, "t5") == 0
    assert tl.confirm_lesson(ws, "t5", lesson2) == 1
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 2
    conn.close()

    ctx = tl.task_context(ws, "s5")
    snap = tl.task_snapshot(ws, "t5")
    assert len(ctx) <= 1200
    assert len(ctx) < len(json.dumps(snap, ensure_ascii=False))


def test_schema_initialization_runs_once_per_database_path(tmp_path):
    import sqlite3
    ws = tmp_path
    tl.create_task(ws, "s1", title="t", task_id="t1", now=1)
    db = tl.ledger_path(ws)
    conn = sqlite3.connect(str(db))
    conn.execute("DROP TABLE task_lessons")
    conn.commit()
    conn.close()
    # A second connect must not re-run the DDL block (otherwise it would recreate the table).
    tl.get_active_task(ws, "s1")
    conn = sqlite3.connect(str(db))
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert "task_lessons" not in names


def test_observe_harness_event_tolerates_unusable_workspace(tmp_path):
    bad = tmp_path / "blocked"
    bad.write_text("not a directory", encoding="utf-8")
    # Must not raise even though the ledger database cannot be opened under `bad`.
    tl.observe_harness_event(bad / "sub", "s1", "chat.tool_call", {"tool_call": {"name": "bash"}})
