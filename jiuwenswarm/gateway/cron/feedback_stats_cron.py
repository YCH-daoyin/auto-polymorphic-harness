# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""每周累计有效反馈数统计 cron（P1 · T1）。

一个**只跑在 leader Front、本地读事件日志、不触发 agent 会话**的轻量定时任务。
与 `CronSchedulerService`（agent 会话型 cron）分离：

- 主调度器 ``CronSchedulerService`` 只会执行 ``chat.send`` / ``proactive.tick``
  等「agent 会话」型 job；本任务是「本地统计」型，自己跑一个周循环，不占用
  agent 会话、也不把未知 mode 喂给主调度器（否则会被主调度器以
  "refusing unsupported mode" 记为失败）。
- 定义持久化到独立文件 ``feedback_stats_cron.json``（与 ``cron_jobs.json``
  同目录），重启后由 ``start`` 读回，保证「重启后 cron 还在」。

集群约束（见 `designs/P1-06_实施拆分.md` T1 补充约束）：
- cron 仅跑在 leader Front；非 leader Front 不启动本循环。
- 单机部署下 leader 判定为 trivial（本机即 leader），``LeaderElector`` 的
  默认实现 ``TrivialLeaderElector`` 恒返回 ``True``。
- 集群选主具体机制（redis/etcd 租约，**非**共享 sqlite 锁）留接口不实现，
  记入「集群部署前必答项」，不阻塞 T1。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Protocol

from agent_gateway.runtime.cron.cron_expr import next_cron_datetime

logger = logging.getLogger(__name__)

# ── 常量 ──────────────────────────────────────────────────────────────
JOB_ID = "feedback-weekly-stats"
JOB_NAME = "每周有效反馈统计"
# 每周一 09:00（Asia/Shanghai）。7 段 Quartz：秒 分 时 日 月 周 年。
DEFAULT_CRON_EXPR = "0 0 9 ? * MON *"
DEFAULT_TIMEZONE = "Asia/Shanghai"
PERSIST_FILENAME = "feedback_stats_cron.json"
ALERT_FILENAME = "feedback_stats_cron_alert.jsonl"

# 反馈日志默认路径（与 agent-core semantic_router 的
# ``AssociationFeedbackEvent`` 落盘契约对齐：append-only jsonl，每行一条）。
# 可用环境变量 MOZI_ASSOCIATION_FEEDBACK_LOG_PATH 覆盖。
DEFAULT_FEEDBACK_LOG_PATH = os.path.expanduser("~/墨者/logs/association_feedback.jsonl")
FEEDBACK_LOG_ENV_VAR = "MOZI_ASSOCIATION_FEEDBACK_LOG_PATH"

# 有效反馈的 type 白名单（与 AssociationFeedbackEvent.type 对齐）。
VALID_FEEDBACK_TYPES = frozenset({"like", "ignore", "correct"})

# 告警去重：同类型告警至少间隔这个秒数才再写一条。
_ALERT_MIN_INTERVAL_SECONDS = 60.0


# ── 选主接口（留接口，不实现集群机制）────────────────────────────────
class LeaderElector(Protocol):
    """决定本进程是否为「可跑 cron 的 leader Front」。

    T1 只实现单机 trivial 版；集群版（redis/etcd 租约）留待集群部署前实现，
    见「集群部署前必答项」。**不要用共享 sqlite 锁做选主**——多进程下
    sqlite 锁语义不可靠，租约（带 TTL、崩溃自动释放）才是正确机制。
    """

    def is_leader(self) -> bool:
        """返回本进程当前是否为 leader。"""
        ...


class TrivialLeaderElector:
    """单机部署：本机即 leader，恒返回 True。"""

    def is_leader(self) -> bool:
        return True


# ── 告警接口 ──────────────────────────────────────────────────────────
class AlertSink(Protocol):
    """cron 静默失败告警出口。cron 没跑/异常必须有信号，不能无声。"""

    def emit(self, job_id: str, kind: str, message: str) -> None:
        """发出告警。``kind`` 如 ``missed_run`` / ``count_failed`` / ``no_log``。"""
        ...


class FileAlertSink:
    """默认告警实现：写 alert jsonl + 打 error 日志（双信号，绝不静默）。"""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._last_emit_at: dict[str, float] = {}

    def emit(self, job_id: str, kind: str, message: str) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        logger.error("[FeedbackStatsCron] ALERT job=%s kind=%s: %s", job_id, kind, message)
        key = f"{job_id}:{kind}"
        try:
            import time

            now_ts = time.monotonic()
            if now_ts - self._last_emit_at.get(key, -1e9) < _ALERT_MIN_INTERVAL_SECONDS:
                return
            self._last_emit_at[key] = now_ts
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(
                    json.dumps(
                        {"ts": now, "job_id": job_id, "kind": kind, "message": message},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
        except Exception:  # noqa: BLE001 - 告警路径自身失败也要落到日志，不能吞
            logger.exception("[FeedbackStatsCron] failed to persist alert record")


# ── 持久化定义 ────────────────────────────────────────────────────────
@dataclass
class FeedbackStatsCronDef:
    """每周反馈统计 cron 的持久化定义（独立文件，不混入 cron_jobs.json）。"""

    id: str = JOB_ID
    name: str = JOB_NAME
    cron_expr: str = DEFAULT_CRON_EXPR
    timezone: str = DEFAULT_TIMEZONE
    enabled: bool = True
    feedback_log_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "cron_expr": self.cron_expr,
            "timezone": self.timezone,
            "enabled": bool(self.enabled),
            "feedback_log_path": self.feedback_log_path,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FeedbackStatsCronDef":
        return cls(
            id=str(data.get("id") or JOB_ID),
            name=str(data.get("name") or JOB_NAME),
            cron_expr=str(data.get("cron_expr") or DEFAULT_CRON_EXPR),
            timezone=str(data.get("timezone") or DEFAULT_TIMEZONE),
            enabled=bool(data.get("enabled", True)),
            feedback_log_path=str(data.get("feedback_log_path") or ""),
        )


# ── 反馈统计逻辑 ──────────────────────────────────────────────────────
def resolve_feedback_log_path(explicit: str | None = None) -> Path:
    """解析反馈日志路径：显式参数 > 环境变量 > 默认路径。"""
    if explicit:
        return Path(explicit).expanduser()
    env = os.getenv(FEEDBACK_LOG_ENV_VAR, "").strip()
    if env:
        return Path(env).expanduser()
    return Path(DEFAULT_FEEDBACK_LOG_PATH).expanduser()


def count_valid_feedback(path: Path) -> int:
    """统计累计有效反馈数（append-only jsonl，逐行解析）。

    有效 = 一行能解析为 dict，且 ``type`` 落在白名单、``source_ref`` 非空。
    文件不存在返回 0（第一周无数据源，不算错）；单行损坏跳过并告警计数。
    """
    if not path.exists():
        return 0
    count = 0
    bad_lines = 0
    # T2.5a: 按 source_ref 去重——同一联想片段重复点击（同 source_ref 多条记录）只算一次有效反馈
    seen_source_refs: set[str] = set()
    with path.open("r", encoding="utf-8") as stream:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                bad_lines += 1
                continue
            if not isinstance(record, dict):
                bad_lines += 1
                continue
            ftype = str(record.get("type") or "").strip()
            source_ref = str(record.get("source_ref") or "").strip()
            if ftype in VALID_FEEDBACK_TYPES and source_ref:
                if source_ref in seen_source_refs:
                    continue
                seen_source_refs.add(source_ref)
                count += 1
    if bad_lines:
        logger.warning(
            "[FeedbackStatsCron] skipped %d malformed line(s) in %s",
            bad_lines,
            path,
        )
    return count


# ── 服务 ──────────────────────────────────────────────────────────────
class FeedbackStatsCronService:
    """每周反馈统计 cron 服务（leader Front 上运行）。"""

    def __init__(
        self,
        *,
        persist_path: Path,
        alert_sink: AlertSink | None = None,
        elector: LeaderElector | None = None,
        feedback_log_path: str | None = None,
    ) -> None:
        self._persist_path = Path(persist_path)
        self._alert_path = self._persist_path.with_name(ALERT_FILENAME)
        self._alert_sink = alert_sink or FileAlertSink(self._alert_path)
        self._elector = elector or TrivialLeaderElector()
        self._feedback_log_path_override = feedback_log_path
        self._def: FeedbackStatsCronDef | None = None
        self._task: asyncio.Task[None] | None = None
        self._running = False

    # -- 持久化（重启后 cron 还在） -----------------------------------
    def _load_def(self) -> FeedbackStatsCronDef:
        if self._persist_path.exists():
            try:
                data = json.loads(self._persist_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return FeedbackStatsCronDef.from_dict(data)
            except (json.JSONDecodeError, OSError):
                logger.warning("[FeedbackStatsCron] persist file unreadable, re-seeding", exc_info=True)
        return FeedbackStatsCronDef(feedback_log_path=self._feedback_log_path_override or "")

    def _persist_def(self) -> None:
        assert self._def is not None
        self._persist_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._persist_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self._def.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(str(tmp), str(self._persist_path))

    # -- 单次统计执行 --------------------------------------------------
    async def run_once(self) -> int:
        """执行一次统计：读反馈日志 → 返回累计有效反馈数。异常时告警并返回 -1。"""
        if not self._elector.is_leader():
            logger.info("[FeedbackStatsCron] not leader, skip run")
            return -1
        if self._def is None:
            self._def = self._load_def()
        path = resolve_feedback_log_path(self._def.feedback_log_path or None)
        try:
            count = count_valid_feedback(path)
            logger.info(
                "[FeedbackStatsCron] weekly run done: valid_feedback=%d log=%s",
                count,
                path,
            )
            return count
        except Exception as exc:  # noqa: BLE001 - 必须告警，不能无声失败
            self._alert_sink.emit(JOB_ID, "count_failed", f"{type(exc).__name__}: {exc}")
            return -1

    # -- 周循环 --------------------------------------------------------
    async def _loop(self) -> None:
        while self._running:
            assert self._def is not None
            try:
                next_dt = next_cron_datetime(
                    self._def.cron_expr,
                    datetime.now().astimezone(),
                )
            except Exception as exc:  # noqa: BLE001
                self._alert_sink.emit(JOB_ID, "schedule_failed", f"{type(exc).__name__}: {exc}")
                await asyncio.sleep(3600)
                continue
            now = datetime.now().astimezone()
            delay = max(0.0, (next_dt - now).total_seconds())
            logger.info(
                "[FeedbackStatsCron] next run at %s (in %.0fs)",
                next_dt.isoformat(),
                delay,
            )
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            if not self._elector.is_leader():
                continue
            await self.run_once()

    async def start(self) -> None:
        """读回持久化定义并启动周循环（幂等）。"""
        self._def = self._load_def()
        self._persist_def()
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="feedback-stats-cron")
        logger.info(
            "[FeedbackStatsCron] started id=%s cron=%s tz=%s leader=%s",
            self._def.id,
            self._def.cron_expr,
            self._def.timezone,
            self._elector.is_leader(),
        )

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("[FeedbackStatsCron] stopped")


def default_persist_path() -> Path:
    """默认持久化文件路径：与 cron_jobs.json 同目录，独立文件名。"""
    from jiuwenswarm.common.paths import get_cron_jobs_path

    return get_cron_jobs_path().with_name(PERSIST_FILENAME)
