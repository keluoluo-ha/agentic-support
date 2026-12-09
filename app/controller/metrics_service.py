"""监控指标聚合（阶段 10.4）。

任务书 10.4：「基于现有的任务、轨迹、工具调用三张表，提供任务数、成功率、
耗时、token 用量、工具错误率等指标接口。」

数据源
------
- `agent_task` —— 任务级（成功/失败、耗时、token）
- `agent_trace` —— 轨迹级（更全的 token 与耗时，含 Multi-Agent 子任务）
- `agent_tool_call` —— 工具调用级（工具错误率、工具维度分布）

为什么同时用 `agent_task` 和 `agent_trace`
---------------------------------------
两者都有任务状态，但：
- `agent_task` 是**任务的当前状态**（一任务一行）；
- `agent_trace` 是**每次执行的轨迹**（同一任务可能有多次尝试，多次行）。

算"任务成功率"用 `agent_task`（避免重试把分母拉大）；
算"token 用量"和"耗时分布"用 `agent_trace`（更完整）。

分位数为什么在 Python 里算
------------------------
P95 耗时需要**全量排序**，SQL 的分位数函数在 MySQL 8.0 以下不支持，
而 5.7 的 `PERCENTILE_CONT` 根本没有。

两种做法：
1. 依赖 MySQL 8.0 的窗口函数 —— 绑死数据库版本；
2. 拉取窗口期内的耗时在 Python 里排序 —— 通用，代价是要传输数据。

选 2：监控查询的时间窗口本来就有限（比如最近 24 小时），
传输量可控，换来的是不依赖特定数据库版本。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

# 状态常量（与 AgentTaskStore / AgentTraceStore 共用语义）
STATUS_SUCCESS = "SUCCESS"
STATUS_FAILED = "FAILED"
STATUS_CANCELLED = "CANCELLED"
STATUS_TIMEOUT = "TIMEOUT"
STATUS_RUNNING = "RUNNING"
STATUS_WAITING = "WAITING"

# 计入"成功"的状态集合
SUCCESS_STATUSES = (STATUS_SUCCESS,)

# 计入"失败"的状态集合
FAILURE_STATUSES = (STATUS_FAILED, STATUS_CANCELLED, STATUS_TIMEOUT)


def _percentile(values: list[float], pct: float) -> float:
    """算分位数（线性插值）。

    `pct` 用 0-100 表示（95 = P95）。
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (pct / 100.0) * (len(ordered) - 1)
    lower = int(rank)
    upper = min(lower + 1, len(ordered) - 1)
    weight = rank - lower
    return float(ordered[lower] * (1 - weight) + ordered[upper] * weight)


def _safe_rate(numerator: int, denominator: int) -> float:
    """比率（分母为 0 时返回 0，避免除零）。"""
    if denominator <= 0:
        return 0.0
    return round(numerator / denominator, 4)


def _window_start(hours: int) -> datetime:
    """统计窗口起点。

    `created_at` 是 MySQL 的 `DateTime` 列（**不是**时间戳），
    所以比较值必须是 `datetime` —— 拿浮点时间戳去比会直接抛类型错误。
    """
    return datetime.now() - timedelta(hours=hours)


class MetricsService:
    """指标聚合服务。"""

    def __init__(self) -> None:
        self._session_factory = None

    def _session(self):
        """拿一个 DB session（延迟导入，避免模块级依赖 DB 配置）。"""
        if self._session_factory is None:
            from app.db.session import SessionLocal

            self._session_factory = SessionLocal
        return self._session_factory()

    # -- 任务级指标 ---------------------------------------------------------
    def task_metrics(self, hours: int = 24) -> dict[str, Any]:
        """任务数、成功率、耗时、token 用量。

        `hours` —— 统计窗口（小时）。
        """
        from sqlalchemy import func, select

        from app.agent.task_store import AgentTask

        since = _window_start(hours)
        try:
            with self._session() as db:
                rows = db.execute(
                    select(
                        AgentTask.status,
                        func.count(AgentTask.id),
                    ).where(AgentTask.created_at >= since).group_by(AgentTask.status)
                ).all()
        except Exception:
            logger.exception("task metrics query failed")
            return self._empty_task_metrics()

        by_status = {str(r[0]): int(r[1]) for r in rows}
        total = sum(by_status.values())
        succeeded = sum(by_status.get(s, 0) for s in SUCCESS_STATUSES)
        failed = sum(by_status.get(s, 0) for s in FAILURE_STATUSES)

        return {
            "windowHours": hours,
            "totalTasks": total,
            "succeededTasks": succeeded,
            "failedTasks": failed,
            "runningTasks": by_status.get(STATUS_RUNNING, 0),
            "waitingTasks": by_status.get(STATUS_WAITING, 0),
            "successRate": _safe_rate(succeeded, total),
            "failureRate": _safe_rate(failed, total),
            "byStatus": by_status,
        }

    def _empty_task_metrics(self) -> dict[str, Any]:
        return {
            "windowHours": 24,
            "totalTasks": 0,
            "succeededTasks": 0,
            "failedTasks": 0,
            "runningTasks": 0,
            "waitingTasks": 0,
            "successRate": 0.0,
            "failureRate": 0.0,
            "byStatus": {},
        }

    # -- 轨迹级指标（耗时 / token） -------------------------------------------
    def latency_metrics(self, hours: int = 24) -> dict[str, Any]:
        """耗时分布 + token 用量。"""
        from sqlalchemy import select

        from app.agent.trace_store import AgentTraceRecord

        since = _window_start(hours)
        try:
            with self._session() as db:
                rows = db.execute(
                    select(
                        AgentTraceRecord.elapsed_ms,
                        AgentTraceRecord.total_tokens,
                        AgentTraceRecord.prompt_tokens,
                        AgentTraceRecord.completion_tokens,
                    ).where(AgentTraceRecord.created_at >= since)
                ).all()
        except Exception:
            logger.exception("latency metrics query failed")
            return {
                "windowHours": hours,
                "traceCount": 0,
                "avgLatencyMs": 0.0,
                "p50LatencyMs": 0.0,
                "p95LatencyMs": 0.0,
                "p99LatencyMs": 0.0,
                "maxLatencyMs": 0.0,
                "totalTokens": 0,
                "avgTokens": 0.0,
                "promptTokens": 0,
                "completionTokens": 0,
            }

        latencies = [float(r[0] or 0.0) for r in rows]
        tokens = [int(r[1] or 0) for r in rows]
        prompt_tokens = sum(int(r[2] or 0) for r in rows)
        completion_tokens = sum(int(r[3] or 0) for r in rows)
        total_tokens = sum(tokens)

        return {
            "windowHours": hours,
            "traceCount": len(rows),
            "avgLatencyMs": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
            "p50LatencyMs": round(_percentile(latencies, 50), 2),
            "p95LatencyMs": round(_percentile(latencies, 95), 2),
            "p99LatencyMs": round(_percentile(latencies, 99), 2),
            "maxLatencyMs": round(max(latencies), 2) if latencies else 0.0,
            "totalTokens": total_tokens,
            "avgTokens": round(total_tokens / len(tokens), 2) if tokens else 0.0,
            "promptTokens": prompt_tokens,
            "completionTokens": completion_tokens,
        }

    # -- 工具级指标 ---------------------------------------------------------
    def tool_metrics(self, hours: int = 24) -> dict[str, Any]:
        """工具错误率 + 各工具的调用量与错误量。"""
        from sqlalchemy import func, select

        from app.agent.trace_store import AgentToolCallRecord

        since = _window_start(hours)
        try:
            with self._session() as db:
                rows = db.execute(
                    select(
                        AgentToolCallRecord.tool_name,
                        AgentToolCallRecord.status,
                        func.count(AgentToolCallRecord.id),
                    )
                    .where(AgentToolCallRecord.created_at >= since)
                    .group_by(AgentToolCallRecord.tool_name, AgentToolCallRecord.status)
                ).all()
        except Exception:
            logger.exception("tool metrics query failed")
            return {
                "windowHours": hours,
                "totalCalls": 0,
                "errorCalls": 0,
                "errorRate": 0.0,
                "byTool": {},
            }

        by_tool: dict[str, dict[str, int]] = {}
        total = 0
        errors = 0
        for tool_name, status, count in rows:
            count = int(count)
            total += count
            entry = by_tool.setdefault(
                str(tool_name), {"calls": 0, "errors": 0, "errorCodes": {}}
            )
            entry["calls"] += count
            if str(status).upper() not in ("OK", "SUCCESS"):
                errors += count
                entry["errors"] += count

        for entry in by_tool.values():
            entry["errorRate"] = _safe_rate(entry["errors"], entry["calls"])

        return {
            "windowHours": hours,
            "totalCalls": total,
            "errorCalls": errors,
            "errorRate": _safe_rate(errors, total),
            "byTool": by_tool,
        }

    # -- 汇总 ---------------------------------------------------------------
    def overview(self, hours: int = 24) -> dict[str, Any]:
        """一次性拿全部指标。"""
        return {
            "generatedAt": time.time(),
            "tasks": self.task_metrics(hours),
            "latency": self.latency_metrics(hours),
            "tools": self.tool_metrics(hours),
        }

    # -- 错误分布 -----------------------------------------------------------
    def error_distribution(self, hours: int = 24, limit: int = 20) -> list[dict[str, Any]]:
        """按错误码统计（排障用）。"""
        from sqlalchemy import func, select

        from app.agent.trace_store import AgentTraceRecord

        since = _window_start(hours)
        try:
            with self._session() as db:
                rows = db.execute(
                    select(
                        AgentTraceRecord.error_code,
                        func.count(AgentTraceRecord.id),
                    )
                    .where(
                        AgentTraceRecord.created_at >= since,
                        AgentTraceRecord.error_code.isnot(None),
                    )
                    .group_by(AgentTraceRecord.error_code)
                    .order_by(func.count(AgentTraceRecord.id).desc())
                    .limit(limit)
                ).all()
        except Exception:
            logger.exception("error distribution query failed")
            return []
        return [{"errorCode": str(r[0]), "count": int(r[1])} for r in rows]


# 全局单例
metrics_service = MetricsService()
