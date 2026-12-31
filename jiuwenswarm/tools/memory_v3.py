# coding: utf-8
"""CLI for Memory V3 Phase 1 (lines / sleep / capsules / wake-up loading).

Usage:
    python -m jiuwenswarm.tools.memory_v3 lines
    python -m jiuwenswarm.tools.memory_v3 capsules line_proj_5a460502
    python -m jiuwenswarm.tools.memory_v3 sleep line_proj_5a460502 --reason explicit --text "这一段告一段落"
    python -m jiuwenswarm.tools.memory_v3 sweep [--idle-hours 72]
    python -m jiuwenswarm.tools.memory_v3 wake line_proj_5a460502 <session_id>
    python -m jiuwenswarm.tools.memory_v3 prepare <session_id>
"""
from __future__ import annotations

import argparse
import asyncio
import json

from jiuwenswarm.common import memory_v3


def _print(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def main() -> None:
    parser = argparse.ArgumentParser(description="Memory V3 Phase 1 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("lines", help="list lines")

    cap_parser = sub.add_parser("capsules", help="list capsules of a line")
    cap_parser.add_argument("line_id")

    sleep_parser = sub.add_parser("sleep", help="put a project line to sleep and generate a capsule")
    sleep_parser.add_argument("line_id")
    sleep_parser.add_argument("--reason", default="explicit")
    sleep_parser.add_argument("--text", default="")

    sweep_parser = sub.add_parser("sweep", help="sleep active lines idle beyond the timeout")
    sweep_parser.add_argument("--idle-hours", type=float, default=72.0)

    wake_parser = sub.add_parser("wake", help="consume a sleeping line's wake and print the block")
    wake_parser.add_argument("line_id")
    wake_parser.add_argument("session_id")

    prep_parser = sub.add_parser("prepare", help="run prepare_turn for a session")
    prep_parser.add_argument("session_id")

    args = parser.parse_args()
    if args.command == "lines":
        _print(memory_v3.list_lines())
    elif args.command == "capsules":
        from jiuwenswarm.common.memory_v3 import store

        _print(store.list_capsules(args.line_id))
    elif args.command == "sleep":
        result = asyncio.run(
            memory_v3.sleep_line(args.line_id, reason=args.reason, text=args.text)
        )
        _print(result)
    elif args.command == "sweep":
        slept = asyncio.run(
            memory_v3.sweep_idle_lines(idle_seconds=args.idle_hours * 3600.0)
        )
        _print({"slept": slept})
    elif args.command == "wake":
        block = asyncio.run(memory_v3.wake_line(args.line_id, args.session_id))
        print(block or "(line not sleeping or not found)")
    elif args.command == "prepare":
        block = asyncio.run(memory_v3.prepare_turn(args.session_id))
        print(block or "(no wake-up block)")


if __name__ == "__main__":
    main()
