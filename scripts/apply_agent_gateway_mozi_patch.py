#!/usr/bin/env python3
"""Apply the Mozi web-payload patches to installed agent-gateway.

Idempotent: safe to run after every `uv sync` / upgrade.

Patches (each checked independently):
1. full-payload allowlist: add `chat.route`, `chat.route.*` and `session.quarantined`
   so the sidebar route probe and session-unavailable notice work.
2. `chat.llm_call_end` is a telemetry frame ("这一调用结束"); strip its `content`
   on the Web channel so the answer text only travels in chat.delta / chat.final
   and the same report is not delivered twice.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

PATCHES = (
    (
        'or event_name in {"chat.route", "session.quarantined"}',
        '''            or event_name.startswith("designer.")
            # webui.* frames carry target/root/revision/theme; the reduction to
''',
        '''            or event_name.startswith("designer.")
            # 墨小鱼：入口四态路由探针与永久隔离事件需要完整 payload 到前端。
            or event_name in {"chat.route", "session.quarantined"}
            or event_name.startswith("chat.route.")
            # webui.* frames carry target/root/revision/theme; the reduction to
''',
    ),
    (
        'if event_name == "chat.llm_call_end":',
        '''                payload = {**msg.payload}
                if "session_id" not in payload and msg.session_id:
''',
        '''                payload = {**msg.payload}
                # 墨小鱼（2026-12-24）：llm_call_end 只是"这一调用结束"的遥测帧，
                # 答案正文只走 chat.delta / chat.final；这里再带一份 content，
                # 同一个请求里就有两条同文事件，页面/客户端会看到汇报两次。
                if event_name == "chat.llm_call_end":
                    payload.pop("content", None)
                if "session_id" not in payload and msg.session_id:
''',
    ),
)


def target() -> Path:
    spec = importlib.util.find_spec("agent_gateway")
    if spec is None or not spec.submodule_search_locations:
        raise SystemExit("agent_gateway is not installed in this Python environment")
    return Path(next(iter(spec.submodule_search_locations))) / "channel_manager" / "web" / "web_connect.py"


def main() -> int:
    path = target()
    text = path.read_text(encoding="utf-8")
    changed = 0
    for marker, anchor, insert in PATCHES:
        if marker in text:
            continue
        if anchor not in text:
            print(f"gateway patch anchor missing (agent-gateway changed?): {path}\n  {marker}", file=sys.stderr)
            return 2
        text = text.replace(anchor, insert, 1)
        changed += 1
    if changed:
        path.write_text(text, encoding="utf-8")
        print(f"gateway patches applied ({changed}): {path}")
    else:
        print(f"gateway patches already applied: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
