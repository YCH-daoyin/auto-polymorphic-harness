# coding: utf-8
"""CLI for managing explicit project-memory links.

Usage:
    python -m jiuwenswarm.tools.project_links list
    python -m jiuwenswarm.tools.project_links link 墨子 墨者 --purpose "共享体系设计原则"
    python -m jiuwenswarm.tools.project_links unlink 墨子 墨者
"""
from __future__ import annotations

import argparse
import json

from jiuwenswarm.common.project_links import (
    link_projects,
    list_links,
    unlink_projects,
)


def _resolve_project_id(value: str) -> str:
    from jiuwenswarm.server.runtime.session import project_store

    raw = str(value or "").strip()
    if not raw:
        raise SystemExit("project name or id is required")
    direct = project_store.get_project_by_id(raw, cache_bust=True)
    if direct is not None:
        return direct.project_id
    matches = [
        project for project in project_store.list_projects(include_hidden=False, cache_bust=True)
        if str(project.name) == raw or str(project.project_id) == raw
    ]
    if len(matches) != 1:
        raise SystemExit(f"cannot resolve project uniquely: {raw!r} (matches={len(matches)})")
    return matches[0].project_id


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage project memory links")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    link_parser = sub.add_parser("link")
    link_parser.add_argument("source")
    link_parser.add_argument("target")
    link_parser.add_argument("--scope", default="shared")
    link_parser.add_argument("--purpose", default="")
    unlink_parser = sub.add_parser("unlink")
    unlink_parser.add_argument("source")
    unlink_parser.add_argument("target")
    args = parser.parse_args()
    if args.command == "list":
        print(json.dumps(list_links(), ensure_ascii=False, indent=2))
    elif args.command == "link":
        entry = link_projects(
            _resolve_project_id(args.source),
            _resolve_project_id(args.target),
            scope=args.scope,
            purpose=args.purpose,
        )
        print(json.dumps(entry, ensure_ascii=False, indent=2))
    elif args.command == "unlink":
        ok = unlink_projects(
            _resolve_project_id(args.source),
            _resolve_project_id(args.target),
        )
        print(json.dumps({"unlinked": ok}, ensure_ascii=False))


if __name__ == "__main__":
    main()
