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

    ledger_parser = sub.add_parser("ledger", help="list ledger entries for one scope")
    ledger_parser.add_argument("scope")
    ledger_parser.add_argument("--kind", action="append", default=[])
    ledger_parser.add_argument("--query", default="")
    ledger_parser.add_argument("--limit", type=int, default=50)
    ledger_parser.add_argument("--all-status", action="store_true")

    remember_parser = sub.add_parser("remember", help="write a ledger entry through the gate")
    remember_parser.add_argument("scope")
    remember_parser.add_argument("kind")
    remember_parser.add_argument("text")
    remember_parser.add_argument("--session-id", default="")
    remember_parser.add_argument("--line-id", default="")
    remember_parser.add_argument("--source", default="")
    remember_parser.add_argument("--source-scope", default="")
    remember_parser.add_argument("--explicit-signal", action="store_true")
    remember_parser.add_argument("--supersedes", default="")

    recall_parser = sub.add_parser("recall", help="scoped recall (scope is required)")
    recall_parser.add_argument("scope")
    recall_parser.add_argument("--query", default="")
    recall_parser.add_argument("--session-id", default="")
    recall_parser.add_argument("--line-id", default="")
    recall_parser.add_argument("--expand-capsule-id", default="")
    recall_parser.add_argument("--limit", type=int, default=10)
    recall_parser.add_argument("--block", action="store_true")

    events_parser = sub.add_parser("recall-events", help="show recent recall audit events")
    events_parser.add_argument("--limit", type=int, default=20)

    index_parser = sub.add_parser("index", help="incrementally index a line's L4 transcripts")
    index_parser.add_argument("line_id")
    index_parser.add_argument("--max-sessions", type=int, default=6)

    l4_search_parser = sub.add_parser("l4-search", help="search a line's indexed L4 rounds")
    l4_search_parser.add_argument("line_id")
    l4_search_parser.add_argument("query")
    l4_search_parser.add_argument("--limit", type=int, default=5)

    backfill_parser = sub.add_parser("backfill", help="replay stored capsules into the line's L2 ledger")
    backfill_parser.add_argument("line_id")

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
    elif args.command == "ledger":
        from jiuwenswarm.common.memory_v3 import store

        entries = store.list_ledger_entries(
            args.scope,
            kinds=args.kind or None,
            query=args.query,
            status=None if args.all_status else "active",
            limit=args.limit,
        )
        _print(entries)
    elif args.command == "remember":
        result = memory_v3.remember(
            args.scope,
            args.kind,
            args.text,
            session_id=args.session_id,
            line_id=args.line_id,
            source=args.source,
            source_scope=args.source_scope,
            explicit_signal=args.explicit_signal,
            supersedes=args.supersedes,
        )
        _print(result)
    elif args.command == "recall":
        result = memory_v3.recall(
            args.query,
            scope=args.scope,
            session_id=args.session_id,
            line_id=args.line_id,
            expand_capsule_id=args.expand_capsule_id,
            limit=args.limit,
        )
        _print(result)
        if args.block:
            print(memory_v3.build_recall_block(result))
    elif args.command == "recall-events":
        from jiuwenswarm.common.memory_v3 import store

        _print(store.list_recall_events(limit=args.limit))
    elif args.command == "index":
        from jiuwenswarm.common.memory_v3 import store, transcript

        stats = transcript.sync_line_transcripts(args.line_id, max_sessions=args.max_sessions)
        _print({"line_id": args.line_id, "stats": stats,
                "entries": store.count_transcript_entries(args.line_id)})
    elif args.command == "l4-search":
        from jiuwenswarm.common.memory_v3 import transcript

        _print(transcript.search_line_transcripts(args.line_id, args.query, limit=args.limit))
    elif args.command == "backfill":
        from jiuwenswarm.common.memory_v3 import store

        result = memory_v3.backfill_capsule_pointers(args.line_id)
        result["line_id"] = args.line_id
        result["ledger_entries"] = len(store.list_ledger_entries(
            memory_v3.project_scope(args.line_id), limit=500))
        _print(result)


if __name__ == "__main__":
    main()
