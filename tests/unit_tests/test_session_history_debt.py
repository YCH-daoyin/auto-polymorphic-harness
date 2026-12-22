# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""P2-58 债一/债二单测：history 轮转不丢内容 + 反射桥接只读尾部 + prompt 截断。

不写真实 dev 会话目录：全部用 tmp_path。
"""

import gzip
import json

from jiuwenswarm.server.runtime.session import session_history as sh
from jiuwenswarm.server.runtime.session import session_reflection as sr


# ── 债一：llm_call_start 不存全量 prompt ──


def test_llm_call_start_prompt_trimmed():
    big = "S" * 200_000
    extra = sh._trim_llm_call_start_extra({"prompt": big, "other": 1})
    assert "prompt" not in extra
    assert extra["prompt_len"] == 200_000
    assert extra["prompt_truncated"] is True
    assert len(extra["prompt_head"]) == sh._PROMPT_HEAD_CHARS
    assert len(extra["prompt_sha256"]) == 64
    assert extra["other"] == 1  # 其它字段不动


def test_llm_call_start_without_prompt_untouched():
    extra = {"detail": "x"}
    assert sh._trim_llm_call_start_extra(extra) == {"detail": "x"}


# ── 债一：超限归档不丢内容 ──


def test_rotate_archives_and_keeps_tail(tmp_path, monkeypatch):
    monkeypatch.setenv("MOZI_HISTORY_MAX_BYTES", str(2000))
    monkeypatch.setenv("MOZI_HISTORY_KEEP_TAIL_BYTES", str(600))
    monkeypatch.setenv("MOZI_HISTORY_ARCHIVE_KEEP", "3")
    path = tmp_path / "history.jsonl"
    rows = [{"i": i, "pad": "p" * 50} for i in range(200)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    archive = sh._maybe_rotate_history(path)
    assert archive is not None and archive.exists()

    # 归档里有全部旧内容（不丢）
    with gzip.open(archive, "rt", encoding="utf-8") as fh:
        archived = [json.loads(x) for x in fh if x.strip()]
    assert len(archived) == 200
    assert archived[0]["i"] == 0 and archived[-1]["i"] == 199

    # 活动文件只剩尾部，且按行对齐（首行是完整 JSON）
    live = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert 0 < len(live) < 200
    assert live[-1]["i"] == 199  # 最近内容保留
    assert path.stat().st_size <= 2000


def test_rotate_noop_below_threshold(tmp_path, monkeypatch):
    monkeypatch.setenv("MOZI_HISTORY_MAX_BYTES", str(10 * 1024 * 1024))
    path = tmp_path / "history.jsonl"
    path.write_text('{"i": 1}\n', encoding="utf-8")
    assert sh._maybe_rotate_history(path) is None
    assert path.read_text(encoding="utf-8") == '{"i": 1}\n'


def test_rotate_keeps_only_n_archives(tmp_path, monkeypatch):
    monkeypatch.setenv("MOZI_HISTORY_MAX_BYTES", str(500))
    monkeypatch.setenv("MOZI_HISTORY_KEEP_TAIL_BYTES", str(100))
    monkeypatch.setenv("MOZI_HISTORY_ARCHIVE_KEEP", "2")
    path = tmp_path / "history.jsonl"
    for _ in range(4):
        path.write_text("".join(json.dumps({"i": i, "pad": "p" * 40}) + "\n" for i in range(20)),
                        encoding="utf-8")
        sh._maybe_rotate_history(path)
    archives = sorted(tmp_path.glob("history.*.jsonl.gz"))
    assert len(archives) <= 2


# ── 债二：反射桥接只读尾部 ──


def test_read_user_messages_reads_tail_only(tmp_path, monkeypatch):
    monkeypatch.setattr(sr, "_MAX_TAIL_LINES", 5)
    path = tmp_path / "history.jsonl"
    lines = []
    for i in range(100):
        role = "user" if i % 10 == 0 else "assistant"
        lines.append(json.dumps({"role": role, "content": f"msg-{i}"}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    msgs = sr._read_user_messages(path)
    # 只解析尾部 5 行（i=95..99），其中 user 只有 i=... 95..99 中 10 的倍数为无 → 空
    assert msgs == [] or all(m.startswith("msg-9") for m in msgs)
    assert len(msgs) <= 1


def test_read_user_messages_tail_keeps_recent_users(tmp_path, monkeypatch):
    monkeypatch.setattr(sr, "_MAX_TAIL_LINES", 10)
    path = tmp_path / "history.jsonl"
    rows = [{"role": "user", "content": f"u{i}"} for i in range(20)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    msgs = sr._read_user_messages(path)
    assert msgs == [f"u{i}" for i in range(10, 20)]  # 只最后 10 行


def test_read_user_messages_skips_gz(tmp_path):
    path = tmp_path / "history.123.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(json.dumps({"role": "user", "content": "归档里的话"}) + "\n")
    assert sr._read_user_messages(path) == []


def test_read_user_messages_missing_file(tmp_path):
    assert sr._read_user_messages(tmp_path / "nope.jsonl") == []
