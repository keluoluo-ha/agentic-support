"""监控指标接口（阶段 10.4）。

任务书 10.4：「基于现有的任务、轨迹、工具调用三张表，提供任务数、成功率、
耗时、token 用量、工具错误率等指标接口。」

路由
----
- `GET /api/metrics/overview` —— 全部指标汇总
- `GET /api/metrics/tasks` —— 任务数与成功率
- `GET /api/metrics/latency` —— 耗时分布与 token 用量
- `GET /api/metrics/tools` —— 工具错误率与工具维度分布
- `GET /api/metrics/errors` —— 错误码分布

权限
----
**只有 admin 能看**。指标是全局运营数据 ——
普通用户看别人的成功率、耗时分布没有任何意义，
反而会泄露系统的负载情况。

`agent`（客服坐席）角色也看不到：坐席关心的是自己的会话，
那是 `/api/ai/manus/tasks` 的职责，不是运维指标。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query

from app.auth import Principal, get_principal
from app.controller.metrics_service import metrics_service
from app.tools.registry import ROLE_ADMIN

logger = logging.getLogger(__name__)

router = APIRouter()


def require_admin(principal: Principal = Depends(get_principal)) -> Principal:
    """仅允许管理员访问全局运营指标。"""
    if principal.role != ROLE_ADMIN:
        raise HTTPException(
            status_code=403,
            detail={"code": "FORBIDDEN", "message": "指标接口需要 admin 权限"},
        )
    return principal


@router.get("/metrics/overview")
async def metrics_overview(
    hours: int = Query(default=24, ge=1, le=720),
    principal: Principal = Depends(require_admin),
):
    """全部指标汇总（任务数 / 成功率 / 耗时 / token / 工具错误率）。"""
    return metrics_service.overview(hours)


@router.get("/metrics/tasks")
async def metrics_tasks(
    hours: int = Query(default=24, ge=1, le=720),
    principal: Principal = Depends(require_admin),
):
    """任务数与成功率。"""
    return metrics_service.task_metrics(hours)


@router.get("/metrics/latency")
async def metrics_latency(
    hours: int = Query(default=24, ge=1, le=720),
    principal: Principal = Depends(require_admin),
):
    """耗时分布（P50/P95/P99）与 token 用量。"""
    return metrics_service.latency_metrics(hours)


@router.get("/metrics/tools")
async def metrics_tools(
    hours: int = Query(default=24, ge=1, le=720),
    principal: Principal = Depends(require_admin),
):
    """工具错误率与各工具的调用分布。"""
    return metrics_service.tool_metrics(hours)


@router.get("/metrics/errors")
async def metrics_errors(
    hours: int = Query(default=24, ge=1, le=720),
    limit: int = Query(default=20, ge=1, le=100),
    principal: Principal = Depends(require_admin),
):
    """错误码分布（排障用）。"""
    return {"windowHours": hours, "errors": metrics_service.error_distribution(hours, limit)}
