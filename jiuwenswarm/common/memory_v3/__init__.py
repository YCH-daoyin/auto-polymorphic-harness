# coding: utf-8
"""Memory V3 (Phase 1): line management, sleep capsules, wake-up loading."""
from .paths import capsules_db_path, lines_db_path, memory_v3_dir
from .service import (
    COMPANION_LINE_ID,
    IDLE_TIMEOUT_SECONDS,
    RECENT_ROUNDS_N,
    WAKEUP_BLOCK_MAX_CHARS,
    bind_session_to_line,
    build_wakeup_block,
    ensure_companion_line,
    ensure_project_line,
    generate_capsule,
    get_line,
    line_for_session,
    list_lines,
    prepare_turn,
    prepare_turn_sync,
    project_line_id,
    recent_messages_for_line,
    reset_sweep_throttle,
    resolve_line_for_session,
    schedule_sleep_current_line,
    sleep_current_line,
    sleep_line,
    sweep_idle_lines,
    wake_line,
    wake_line_sync,
)

__all__ = [
    "COMPANION_LINE_ID", "RECENT_ROUNDS_N", "IDLE_TIMEOUT_SECONDS", "WAKEUP_BLOCK_MAX_CHARS",
    "memory_v3_dir", "lines_db_path", "capsules_db_path",
    "project_line_id", "ensure_companion_line", "ensure_project_line",
    "get_line", "list_lines", "line_for_session", "bind_session_to_line",
    "resolve_line_for_session", "recent_messages_for_line",
    "generate_capsule", "sleep_line", "sleep_current_line",
    "schedule_sleep_current_line", "sweep_idle_lines", "build_wakeup_block",
    "wake_line", "prepare_turn", "prepare_turn_sync", "wake_line_sync", "reset_sweep_throttle",
]
