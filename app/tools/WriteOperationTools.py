"""写操作工具（阶段 7.2）。

工具：
- `order_cancel`            取消订单
- `order_request_refund`    申请退款
- `order_change_address`    修改收货地址
- `customer_update_contact`  更新联系方式

流程（每个写操作都一样）
----------------------
```
模型调用写工具
   ↓
工具检查是否带了 confirmation_token
   ├─ 没带 -> **不执行**，向 ConfirmationService 申请凭据，
   │          把 token / 参数摘要 / 有效期返回给模型，
   │          并抛 SSE 的 confirm 事件通知用户
   └─ 带了 -> 校验凭据（用户 / 动作 / 对象 / 参数摘要 / 未过期 / 未用过）
             ├─ 校验通过 -> **先写审计**，再执行 Port
             └─ 校验失败 -> 拒绝执行，把原因回灌给模型
```

**为什么"没带 token 就不执行"**
------------------------------
这是整个确认机制的核心。如果工具在没确认时也能执行，
那确认就只是"建议"而不是"闸门" —— 用户拒绝了照样能取消订单。

**为什么参数摘要要进凭据**
------------------------
任务书验收：「篡改参数后原确认失效」。
用户确认 `取消订单 SO123`，执行时模型传 `取消订单 SO456` ——
如果凭据只绑订单号不改参数摘要，这个操作会被静默执行。
`params_digest` 让这种篡改立刻暴露。

**审计先写后执行**
----------------
任务书 7.4：「写操作先写审计再执行，审计记录必须包含确认凭据的 ID」。

顺序很重要：**先写审计**意味着"我们打算做这件事"这件事本身被记录了。
如果先执行再写审计，执行过程中进程崩溃 —— 这件事就完全没记录。
先写审计时，审计里的 `detail` 记录"凭据 ID"，事后能追溯
"这次操作是凭哪张确认凭据执行的"。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, ClassVar

from pydantic import BaseModel, Field

from app.tools.business_base import BusinessToolBase

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 入参 Schema
# ---------------------------------------------------------------------------


class OrderCancelInput(BaseModel):
    order_id: str = Field(description="要取消的订单号，例如 SO2026120110001")
    reason: str = Field(default="", description="取消原因（可选）")
    confirmation_token: str = Field(
        default="",
        description=(
            "确认凭据。首次调用留空，系统会返回确认凭据；"
            "用户确认后，把凭据带回来再次调用本工具才会真正执行。"
        ),
    )


class OrderRefundInput(BaseModel):
    order_id: str = Field(description="要退款的订单号")
    reason: str = Field(default="", description="退款原因（可选）")
    confirmation_token: str = Field(default="", description="确认凭据（见 order_cancel）")


class OrderChangeAddressInput(BaseModel):
    order_id: str = Field(description="要修改收货地址的订单号")
    address: str = Field(description="新的收货地址（完整地址，含省市区与详细地址）")
    confirmation_token: str = Field(default="", description="确认凭据（见 order_cancel）")


class CustomerUpdateContactInput(BaseModel):
    phone: str = Field(default="", description="新的手机号（可选，但至少要提供手机号或邮箱之一）")
    email: str = Field(default="", description="新的邮箱（可选，但至少要提供手机号或邮箱之一）")
    confirmation_token: str = Field(default="", description="确认凭据（见 order_cancel）")


# ---------------------------------------------------------------------------
# 写操作基类
# ---------------------------------------------------------------------------


class ConfirmedWriteToolBase(BusinessToolBase):
    """需要确认的写操作工具基类。

    子类实现：
    - `action`：业务动作名（进凭据与审计）；
    - `_params(args)`：从入参抽出**参与摘要计算**的参数字典；
    - `_params_summary(args)`：给用户看的参数摘要；
    - `_target(args)`：操作对象（如订单号）；
    - `_execute(args, user_id)`：真正调用 Port 执行。
    """

    # 写操作统一标记
    requires_confirmation: ClassVar[bool] = True
    read_only: ClassVar[bool] = False

    # -- 子类实现 -----------------------------------------------------------
    def _params(self, args: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def _params_summary(self, args: dict[str, Any]) -> str:
        raise NotImplementedError

    def _target(self, args: dict[str, Any]) -> str:
        raise NotImplementedError

    def _execute(self, args: dict[str, Any], user_id: str) -> Any:
        raise NotImplementedError

    # -- 执行 --------------------------------------------------------------
    async def _arun(self, **kwargs: Any) -> str:
        user_id = self._require_user()
        if not user_id:
            return self._unauthorized("无法确认当前用户身份，请用户先登录后再操作")

        args = {k: v for k, v in kwargs.items() if v is not None}
        token = str(args.pop("confirmation_token", "") or "").strip()
        action = self.action
        target = self._target(args)
        params = self._params(args)
        summary = self._params_summary(args)

        if not token:
            # 第一次调用 -> 申请凭据，**不执行**
            return self._request_confirmation(user_id, action, target, params, summary)

        # 第二次调用 -> 校验凭据
        from app.ports.confirmation import ConfirmationError, get_confirmation_service

        service = get_confirmation_service()
        try:
            credential = service.consume(
                token,
                user_id=user_id,
                action=action,
                target=target,
                params=params,
            )
        except ConfirmationError as exc:
            logger.warning(
                "write tool rejected tool=%s action=%s target=%s code=%s",
                self.name, action, target, exc.code,
            )
            return self._to_json({
                "ok": False,
                "data": None,
                "as_of": None,
                "source": "confirmation",
                "error": exc.message,
                "error_code": str(exc.code),
            })

        # 凭据有效 -> **先写审计**，再执行
        self._audit_before_execute(credential.token, action, target, params, summary)

        payload = await self._run_port(lambda: self._execute(args, user_id))
        result = payload if isinstance(payload, dict) else {}
        # 把凭据 ID 放进返回结果，便于前端/模型知道是哪张凭据执行���
        if isinstance(result, dict):
            result.setdefault("confirmation_token", credential.token)
        return self._to_json(result)

    def _run(self, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(**kwargs))

    # -- 内部 ---------------------------------------------------------------
    def _request_confirmation(
        self,
        user_id: str,
        action: str,
        target: str,
        params: dict[str, Any],
        summary: str,
    ) -> str:
        """申请确认凭据，并把确认请求抛给上层（ask_human 机制）。"""
        from app.agent.context import (
            current_conversation_id,
            current_root_task_id,
            current_task_id,
        )
        from app.ports.confirmation import get_confirmation_service

        service = get_confirmation_service()
        credential = service.request(
            user_id=user_id,
            action=action,
            target=target,
            params=params,
            params_summary=summary,
            task_id=current_task_id(),
            root_task_id=current_root_task_id(),
            conversation_id=current_conversation_id(),
        )

        # 抛 confirm 事件 —— 由 Agent 层转发到 SSE
        self._emit_confirm_event(credential, action, target, summary)

        return self._to_json({
            "ok": False,
            "data": {
                "status": "PENDING_CONFIRMATION",
                "confirmation_token": credential.token,
                "action": action,
                "target": target,
                "params_summary": summary,
                "expires_in_seconds": credential.remaining_seconds(),
                "instruction": (
                    "本次操作尚未执行。请向用户展示上述操作内容并请其确认；"
                    "用户确认后，把 confirmation_token 原样带回再次调用本工具。"
                ),
            },
            "as_of": None,
            "source": "confirmation",
            "error": None,
        })

    def _emit_confirm_event(
        self, credential: Any, action: str, target: str, summary: str
    ) -> None:
        """把 confirm 事件抛给 Agent 层（再由它转成 SSE）。

        抛不出去不影响主流程 —— 工具的返回值里已经带了 token，
        Agent 至少能引导用户确认。真正需要 SSE 通知的场景是
        "Agent 挂起等用户点确认"。
        """
        from app.agent.context import emit_context_event

        try:
            emit_context_event("confirm", {
                "token": credential.token,
                "action": action,
                "target": target,
                "paramsSummary": summary,
                "expiresInSeconds": credential.remaining_seconds(),
                "toolName": self.name,
            })
        except Exception:
            logger.exception("emit confirm event failed tool=%s", self.name)

    def _audit_before_execute(
        self,
        token: str,
        action: str,
        target: str,
        params: dict[str, Any],
        summary: str,
    ) -> None:
        """**先写审计**（任务书 7.4）。

        审计记录必须包含确认凭据的 ID —— 事后能追溯
        "这次操作是凭哪张凭据执行的"。

        审计写失败**不阻止执行**（与阶段 4 的策略一致：
        审计是辅助手段，不是主链路的一环）—— 但要记日志。
        """
        from app.ports.audit import record_audit

        try:
            record_audit(
                tool_name=self.name,
                ok=True,
                action=action,
                target=target,
                detail={
                    "confirmation_token": token,
                    "params": params,
                    "params_summary": summary,
                    "phase": "before_execute",
                },
                confirmation_token=token,
            )
        except Exception:
            logger.exception(
                "write tool pre-audit failed tool=%s token=%s", self.name, token[:8],
            )


# ---------------------------------------------------------------------------
# 具体写操作
# ---------------------------------------------------------------------------


class OrderCancelTool(ConfirmedWriteToolBase):
    name: str = "order_cancel"
    description: str = (
        "取消当前用户的订单。需要用户确认：首次调用会返回确认凭据，"
        "请把操作内容告知用户并请其确认，用户确认后带上确认凭据再次调用本工具。"
    )
    args_schema: type[BaseModel] = OrderCancelInput

    port_name: ClassVar[str] = "OrderPort"
    action: ClassVar[str] = "order_cancel"

    def _default_port(self):
        from app.ports.mock_adapters import MockOrderAdapter

        return MockOrderAdapter()

    def _params(self, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "order_id": str(args.get("order_id", "")).strip(),
            "reason": str(args.get("reason", "")).strip(),
        }

    def _params_summary(self, args: dict[str, Any]) -> str:
        order_id = str(args.get("order_id", "")).strip()
        reason = str(args.get("reason", "")).strip()
        text = f"取消订单 {order_id}"
        if reason:
            text += f"（原因：{reason}）"
        return text

    def _target(self, args: dict[str, Any]) -> str:
        return str(args.get("order_id", "")).strip()

    def _execute(self, args: dict[str, Any], user_id: str) -> Any:
        return self.port.cancel_order(
            str(args.get("order_id", "")).strip(),
            user_id,
            str(args.get("reason", "")).strip(),
        )


class OrderRequestRefundTool(ConfirmedWriteToolBase):
    name: str = "order_request_refund"
    description: str = (
        "为当前用户的订单申请退款。需要用户确认：首次调用会返回确认凭据，"
        "请把操作内容告知用户并请其确认，用户确认后带上确认凭据再次调用本工具。"
    )
    args_schema: type[BaseModel] = OrderRefundInput

    port_name: ClassVar[str] = "OrderPort"
    action: ClassVar[str] = "order_request_refund"

    def _default_port(self):
        from app.ports.mock_adapters import MockOrderAdapter

        return MockOrderAdapter()

    def _params(self, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "order_id": str(args.get("order_id", "")).strip(),
            "reason": str(args.get("reason", "")).strip(),
        }

    def _params_summary(self, args: dict[str, Any]) -> str:
        order_id = str(args.get("order_id", "")).strip()
        reason = str(args.get("reason", "")).strip()
        text = f"申请退款：订单 {order_id}"
        if reason:
            text += f"（原因：{reason}）"
        return text

    def _target(self, args: dict[str, Any]) -> str:
        return str(args.get("order_id", "")).strip()

    def _execute(self, args: dict[str, Any], user_id: str) -> Any:
        return self.port.request_refund(
            str(args.get("order_id", "")).strip(),
            user_id,
            str(args.get("reason", "")).strip(),
        )


class OrderChangeAddressTool(ConfirmedWriteToolBase):
    name: str = "order_change_address"
    description: str = (
        "修改当前用户某个订单的收货地址。需要用户确认：首次调用会返回确认凭据，"
        "请把新地址与订单号告知用户并请其确认，确认后带上确认凭据再次调用本工具。"
    )
    args_schema: type[BaseModel] = OrderChangeAddressInput

    port_name: ClassVar[str] = "OrderPort"
    action: ClassVar[str] = "order_change_address"

    def _default_port(self):
        from app.ports.mock_adapters import MockOrderAdapter

        return MockOrderAdapter()

    def _params(self, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "order_id": str(args.get("order_id", "")).strip(),
            "address": str(args.get("address", "")).strip(),
        }

    def _params_summary(self, args: dict[str, Any]) -> str:
        order_id = str(args.get("order_id", "")).strip()
        address = str(args.get("address", "")).strip()
        return f"修改订单 {order_id} 的收货地址为：{address}"

    def _target(self, args: dict[str, Any]) -> str:
        return str(args.get("order_id", "")).strip()

    def _execute(self, args: dict[str, Any], user_id: str) -> Any:
        return self.port.change_address(
            str(args.get("order_id", "")).strip(),
            user_id,
            str(args.get("address", "")).strip(),
        )


class CustomerUpdateContactTool(ConfirmedWriteToolBase):
    name: str = "customer_update_contact"
    description: str = (
        "更新当前用户的联系方式（手机号或邮箱）。需要用户确认：首次调用会返回确认凭据，"
        "请把要更新的内容告知用户并请其确认，确认后带上确认凭据再次调用本工具。"
    )
    args_schema: type[BaseModel] = CustomerUpdateContactInput

    port_name: ClassVar[str] = "CustomerPort"
    action: ClassVar[str] = "customer_update_contact"

    def _default_port(self):
        from app.ports.mock_adapters import MockCustomerAdapter

        return MockCustomerAdapter()

    def _params(self, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "phone": str(args.get("phone", "")).strip(),
            "email": str(args.get("email", "")).strip(),
        }

    def _params_summary(self, args: dict[str, Any]) -> dict[str, Any]:
        parts = []
        phone = str(args.get("phone", "")).strip()
        email = str(args.get("email", "")).strip()
        if phone:
            parts.append(f"手机号改为 {phone}")
        if email:
            parts.append(f"邮箱改为 {email}")
        return "；".join(parts) if parts else "更新联系方式"

    def _target(self, args: dict[str, Any]) -> str:
        # 联系方式的操作对象就是"当前用户"本身
        return self._require_user() or ""

    def _execute(self, args: dict[str, Any], user_id: str) -> Any:
        return self.port.update_contact(
            user_id,
            str(args.get("phone", "")).strip(),
            str(args.get("email", "")).strip(),
        )
