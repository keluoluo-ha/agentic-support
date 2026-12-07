"""业务工具基类：统一返回格式 + 审计 + 护栏接入点（阶段 4.5）。

统一返回格式
------------
所有业务工具返回同一形状的 JSON：

```json
{
  "ok": true,
  "data": {...},
  "as_of": "2026-12-08 09:00:00",
  "source": "mock",
  "error": null
}
```

为什么必须是统一格式：

1. **模型不需要学每种工具的返回结构** —— 统一后模型只需认一种模式，
   提示词里也能写"所有业务工具都返回 ok/data/as_of/source/error"；
2. **`as_of` 让模型能说准话** —— "截至 12-08 09:00 的数据显示已发货"
   和 "已发货"是两种承诺。前者可核查，后者不可核查；
3. **`ok=false` 与抛异常区分开** —— "查不到订单"是**正常业务结果**，
   不是错误。抛异常会让模型以为工具坏了从而反复重试；
   返回 `ok=false` 让模型据此改话术（"未查询到您的订单"）。

> **关键区分**：`ok=false`（业务上没有）≠ 工具报错（系统故障）。
> 前者正常回灌模型继续答；后者才走异常分类。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, ClassVar

from pydantic import PrivateAttr

from app.tools.base_tool import BaseTool

logger = logging.getLogger(__name__)


class BusinessToolBase(BaseTool):
    """业务工具基类。

    子类实现 `_call_port(...)`，基类负责：
    - 解析请求上下文（拿 user_id 做归属校验）；
    - 调 Port（同步实现放线程池，避免阻塞事件循环）；
    - 包成统一格式；
    - 写审计（失败不影响主流程）。

    注意：``BaseTool`` 是 Pydantic 模型，所以这里的元信息必须声明为
    ``ClassVar``，否则会被当成模型字段（且子类覆盖时 Pydantic 会报错）。
    """

    # 由子类设置
    port_name: ClassVar[str] = ""          # 人类可读的 Port 名（审计用）
    action: ClassVar[str] = ""             # 业务动作名（审计用）
    data_scope: ClassVar[str] = "none"     # 与 ToolMetadata.data_scope 对齐
    # 默认 Port 适配器（子类的 `port` 解析用；子类通常覆盖 `_default_port`）
    _port: Any = PrivateAttr(default=None)

    # -- Port 解析 ---------------------------------------------------------
    def _default_port(self):
        """默认 Port 适配器。子类覆盖。"""
        return None

    @property
    def port(self):
        """当前使用的 Port（注入优先，其次默认适配器）。"""
        if self._port is not None:
            return self._port
        self._port = self._default_port()
        return self._port

    def set_port(self, port) -> None:
        """注入 Port（测试用）。"""
        self._port = port

    # -- 上下文 ------------------------------------------------------------
    def _context(self):
        """取当前请求上下文（没有则构造一个匿名的）。"""
        from app.ports.request_context import get_request_context, resolve_context

        ctx = get_request_context()
        if ctx is None:
            ctx = resolve_context()
        return ctx

    def _require_user(self) -> str | None:
        """取当前用户 ID。

        返回 None 表示**没有可信的用户身份** —— 此时不能执行需要归属校验的查询。
        """
        return self._context().user_id

    # -- 执行 --------------------------------------------------------------
    async def _run_port(self, port_call) -> dict[str, Any]:
        """调用 Port 并包装成统一格式。

        ``port_call`` 是一个零参可调用对象，返回 ``PortResult``。
        """
        from app.ports import PortResult

        started = time.perf_counter()
        ok_flag = False
        error_code: str | None = None
        target: str | None = None
        try:
            # Port 是同步实现，放线程池避免阻塞事件循环
            result: PortResult = await asyncio.to_thread(port_call)
            ok_flag = result.ok
            error_code = result.error_code
            payload = result.to_dict()
        except Exception as exc:
            logger.exception("business port failed tool=%s", self.name)
            payload = {
                "ok": False,
                "data": None,
                "as_of": None,
                "source": "unknown",
                "error": f"业务数据服务暂时不可用：{type(exc).__name__}",
            }
            error_code = "UNAVAILABLE"

        duration_ms = (time.perf_counter() - started) * 1000

        # 审计（失败不影响主流程）
        try:
            from app.ports.audit import record_audit

            record_audit(
                tool_name=self.name,
                ok=ok_flag,
                action=self.action or None,
                target=target,
                error_code=error_code,
                duration_ms=round(duration_ms, 2),
                port=self.port_name or None,
            )
        except Exception:
            logger.exception("business audit failed tool=%s", self.name)

        return payload

    # -- 序列化 ------------------------------------------------------------
    @staticmethod
    def _to_json(payload: dict[str, Any]) -> str:
        return json.dumps(payload, ensure_ascii=False, indent=2)

    # -- 便捷构造 ----------------------------------------------------------
    def _unauthorized(self, message: str) -> str:
        """无身份时的统一返回。

        这里**不泄露**"需要登录"之外的信息，也不暴露具体数据。
        """
        return self._to_json({
            "ok": False,
            "data": None,
            "as_of": None,
            "source": "guard",
            "error": message,
        })
