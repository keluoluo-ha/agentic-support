"""写操作确认凭据（阶段 7.3）。

任务书 7.3：
"写操作工具标记为需要确认；Agent 执行前向 `ConfirmationService` 申请确认凭据，
**凭据绑定用户、动作、对象和参数摘要**，有效期 **5 分钟**；
通过 SSE 的 `confirm` 事件通知用户；确认后携带凭据重新执行。"

为什么需要"凭据"而不是"一个布尔值"
----------------------------------
最直觉的实现是"用户点了确认，就设个 `confirmed=True`"。那是**错的**：

1. **确认的是哪个操作？** 用户确认了"取消订单 SO123"，模型接着说"顺便把
   SO456 也取消了" —— 这两个操作只差一个参数，但**用户只确认过第一个**。
   布尔值无法区分，于是第二个操作被静默执行了。
2. **谁确认的？** 凭据必须绑定用户 —— 否则 A 用户的确认可以替 B 用户确认。
3. **确认还有效吗？** 用户 5 分钟前点的确认，现在订单状态可能已经变了。
   凭据必须有有效期。

所以凭据绑定四元组：

| 字段 | 作用 |
|---|---|
| `user_id` | 谁确认的 —— 防止跨用户冒用 |
| `action` | 确认的动作（如 `order_cancel`）—— 防止换个动作 |
| `target` | 操作对象（如订单号）—— 防止换个对象 |
| `params_digest` | 参数摘要哈希 —— **防止篡改参数** |

`params_digest` 是关键：确认时算一次哈希，执行时**重算一次并比对**。
用户确认 `{"order_id": "SO123"}`，如果执行时模型传了
`{"order_id": "SO456"}`，哈希对不上，**原确认立即失效**。

任务书验收：「篡改参数后原确认失效」—— 就是靠这一条。

凭据是一次性的
--------------
确认后凭据立刻标记为 `consumed` —— 同一个凭据不能被执行两次。
否则用户确认一次，模型可以拿同一个 token 反复执行。
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)

# 凭据有效期：5 分钟（任务书要求）
CONFIRMATION_TTL_SECONDS = 300

# 参数摘要的长度（取前 16 位，够用且不泄露原文）
_DIGEST_LENGTH = 16


class ConfirmationStatus(StrEnum):
    """确认凭据的状态。"""

    PENDING = "PENDING"      # 已申请，等待用户确认
    CONFIRMED = "CONFIRMED"  # 用户已确认
    CONSUMED = "CONSUMED"    # 已执行（一次性）
    EXPIRED = "EXPIRED"      # 超时失效
    REJECTED = "REJECTED"    # 用户拒绝


class ConfirmationErrorCode(StrEnum):
    """确认失败的原因（稳定字符串，写进审计与 SSE）。"""

    NOT_FOUND = "CONFIRMATION_NOT_FOUND"       # 凭据不存在
    EXPIRED = "CONFIRMATION_EXPIRED"           # 超过有效期
    ALREADY_CONSUMED = "CONFIRMATION_CONSUMED"  # 已被用过
    REJECTED = "CONFIRMATION_REJECTED"         # 用户拒绝
    USER_MISMATCH = "CONFIRMATION_USER_MISMATCH"  # 不是本人确认
    TARGET_MISMATCH = "CONFIRMATION_TARGET_MISMATCH"  # 动作/对象对不上
    PARAMS_MISMATCH = "CONFIRMATION_PARAMS_MISMATCH"  # 参数被篡改


def compute_params_digest(params: dict[str, Any] | None) -> str:
    """计算参数摘要。

    **只哈希，不存明文** —— 凭据里不该留用户的地址、手机号原文。
    哈希让"参数有没有变"可判定，又不额外复制一份敏感数据。

    规范化：键排序 + 不含空值 —— 这样 `{"a":1,"b":2}` 与 `{"b":2,"a":1}`
    算出同一个摘要（参数顺序不是"篡改"）。
    """
    if not params:
        return hashlib.sha256(b"").hexdigest()[:_DIGEST_LENGTH]
    cleaned = {k: v for k, v in params.items() if v is not None and v != ""}
    canonical = json.dumps(cleaned, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:_DIGEST_LENGTH]


@dataclass
class ConfirmationCredential:
    """一张写操作的确认凭据。"""

    token: str
    user_id: str
    action: str
    target: str
    params_digest: str
    params_summary: str = ""
    # 申请时所在的任务
    task_id: str | None = None
    root_task_id: str | None = None
    conversation_id: str | None = None
    # 时间
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + CONFIRMATION_TTL_SECONDS)
    # 状态
    status: ConfirmationStatus = ConfirmationStatus.PENDING
    confirmed_at: float | None = None
    consumed_at: float | None = None

    def is_expired(self, now: float | None = None) -> bool:
        current = now if now is not None else time.time()
        return current > self.expires_at

    def remaining_seconds(self, now: float | None = None) -> int:
        current = now if now is not None else time.time()
        return max(0, int(self.expires_at - current))

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "user_id": self.user_id,
            "action": self.action,
            "target": self.target,
            "params_digest": self.params_digest,
            "params_summary": self.params_summary,
            "task_id": self.task_id,
            "root_task_id": self.root_task_id,
            "conversation_id": self.conversation_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "remaining_seconds": self.remaining_seconds(),
            "status": str(self.status),
            "confirmed_at": self.confirmed_at,
            "consumed_at": self.consumed_at,
        }

    def to_public_dict(self) -> dict[str, Any]:
        """给前端 / SSE 用的对外形态（不含 user_id 与摘要哈希）。

        不给前端 `params_digest` —— 那是可以被拿来撞库的标识符，
        没有前端用途。
        """
        return {
            "token": self.token,
            "action": self.action,
            "target": self.target,
            "paramsSummary": self.params_summary,
            "expiresAt": self.expires_at,
            "remainingSeconds": self.remaining_seconds(),
            "status": str(self.status),
        }


class ConfirmationService:
    """确认凭据的申请、确认与校验。

    存储实现可替换（默认进程内；生产多副本用 `MySqlConfirmationStore` ——
    阶段 10.3 落地，见 `app/agent/persistence.py`）。
    """

    def __init__(
        self,
        ttl_seconds: int = CONFIRMATION_TTL_SECONDS,
        store: Any | None = None,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        # 存储后端：`None` = 进程内字典（默认）；传 `MySqlConfirmationStore` 则落库。
        self._store = store
        self._credentials: dict[str, ConfirmationCredential] = {}

    # -- 申请 ---------------------------------------------------------------
    def request(
        self,
        *,
        user_id: str,
        action: str,
        target: str,
        params: dict[str, Any] | None = None,
        params_summary: str = "",
        task_id: str | None = None,
        root_task_id: str | None = None,
        conversation_id: str | None = None,
    ) -> ConfirmationCredential:
        """申请一张确认凭据。

        **必须有 user_id** —— 没有可信身份就无法把凭据绑定到人，
        也就无法防止跨用户冒用。这种情况下直接抛异常，
        而不是发一张"谁都能用"的凭据。
        """
        if not user_id:
            raise ValueError("申请确认凭据必须有可信的用户身份")

        now = time.time()
        credential = ConfirmationCredential(
            token=secrets.token_urlsafe(24),
            user_id=user_id,
            action=action,
            target=target or "",
            params_digest=compute_params_digest(params),
            params_summary=params_summary or "",
            task_id=task_id,
            root_task_id=root_task_id,
            conversation_id=conversation_id,
            created_at=now,
            expires_at=now + self.ttl_seconds,
        )
        self._credentials[credential.token] = credential
        if self._store is not None:
            self._store.save(credential)
        logger.info(
            "confirmation requested action=%s target=%s user=%s token=%s",
            action, target, user_id, credential.token[:8],
        )
        return credential

    # -- 查询 ---------------------------------------------------------------
    def get(self, token: str) -> ConfirmationCredential | None:
        """取凭据。

        存储后端是 MySQL 时，从库里读 —— 因为凭据可能是**另一个 worker**
        申请的，本进程内存里没有。
        """
        if self._store is not None:
            credential = self._store.get(token)
            if credential is not None:
                return credential
            return None
        return self._credentials.get(token)

    def is_expired(self, token: str) -> bool:
        credential = self._credentials.get(token)
        if credential is None:
            return True
        return credential.is_expired()

    # -- 确认 / 拒绝 --------------------------------------------------------
    def confirm(self, token: str, *, user_id: str | None = None) -> ConfirmationCredential:
        """用户确认。

        校验
            1. 凭据存在；
            2. 未过期；
            3. 未被用过；
            4. 确认人是凭据本人。

        校验失败抛 `ConfirmationError`（带稳定的 `code`）。
        """
        # 注意：这里**不能**要求"已确认" —— 确认动作本身就是从 PENDING 出发。
        credential = self._require_valid(token, require_confirmed=False)

        if user_id and credential.user_id != user_id:
            # 明确区分"不是本人" —— 审计需要知道这是越权尝试，
            # 而不仅仅是"凭据无效"。
            raise ConfirmationError(
                "只能确认本人的操作",
                code=ConfirmationErrorCode.USER_MISMATCH,
            )

        credential.status = ConfirmationStatus.CONFIRMED
        credential.confirmed_at = time.time()
        self._persist_status(credential)
        logger.info(
            "confirmation granted action=%s target=%s token=%s",
            credential.action, credential.target, token[:8],
        )
        return credential

    def reject(self, token: str, *, user_id: str | None = None) -> ConfirmationCredential:
        """用户拒绝。"""
        credential = self._require_valid(token, require_confirmed=False)
        if user_id and credential.user_id != user_id:
            raise ConfirmationError(
                "只能拒绝本人的操作",
                code=ConfirmationErrorCode.USER_MISMATCH,
            )
        credential.status = ConfirmationStatus.REJECTED
        self._persist_status(credential)
        logger.info(
            "confirmation rejected action=%s target=%s token=%s",
            credential.action, credential.target, token[:8],
        )
        return credential

    # -- 执行校验 -----------------------------------------------------------
    def consume(
        self,
        token: str,
        *,
        user_id: str,
        action: str,
        target: str,
        params: dict[str, Any] | None = None,
    ) -> ConfirmationCredential:
        """校验并**消费**凭据（一次性）。

        这是写操作真正执行前的最后一道关卡。校验项：

            1. 存在 / 未过期 / 未用过；
            2. user_id 一致；
            3. action 一致；
            4. target 一致；
            5. **params 摘要一致**（防篡改）。

        全部通过才把凭据标记为 `CONSUMED` 并返回。
        """
        credential = self._require_valid(token)

        if credential.user_id != user_id:
            raise ConfirmationError(
                "确认凭据不属于当前用户",
                code=ConfirmationErrorCode.USER_MISMATCH,
            )
        if credential.action != action:
            raise ConfirmationError(
                "确认凭据对应的动作不一致",
                code=ConfirmationErrorCode.TARGET_MISMATCH,
            )
        if (credential.target or "") != (target or ""):
            raise ConfirmationError(
                "确认凭据对应的操作对象不一致",
                code=ConfirmationErrorCode.TARGET_MISMATCH,
            )

        expected = compute_params_digest(params)
        if credential.params_digest != expected:
            # 任务书验收：「篡改参数后原确认失效」
            logger.warning(
                "confirmation params tampered action=%s target=%s token=%s",
                credential.action, credential.target, token[:8],
            )
            # 凭据直接作废 —— 不给它"改回原参数还能用"的机会
            credential.status = ConfirmationStatus.EXPIRED
            self._persist_status(credential)
            raise ConfirmationError(
                "操作参数与确认时不一致，原确认已失效",
                code=ConfirmationErrorCode.PARAMS_MISMATCH,
            )

        # 一次性消费
        #
        # 用**原子 UPDATE**（`WHERE status='CONFIRMED'`）而不是"先查后写"：
        # 先查后写有竞态窗口 —— 两个 worker 可能同时查到 CONFIRMED，
        # 然后都写入并执行同一个写操作（重复扣款 / 重复取消）。
        # 带状态条件的 UPDATE 让数据库保证只有一个赢家。
        if self._store is not None and hasattr(self._store, "consume_atomic"):
            if not self._store.consume_atomic(token):
                raise ConfirmationError(
                    "确认凭据已被使用", code=ConfirmationErrorCode.ALREADY_CONSUMED,
                )
            credential.status = ConfirmationStatus.CONSUMED
            credential.consumed_at = time.time()
        else:
            credential.status = ConfirmationStatus.CONSUMED
            credential.consumed_at = time.time()
            self._persist_status(credential)
        return credential

    def _persist_status(self, credential: ConfirmationCredential) -> None:
        """把凭据状态同步到存储后端（进程内实现则是空操作）。"""
        if self._store is None:
            return
        try:
            self._store.save(credential)
        except Exception:
            # 状态同步失败**不抛** —— 状态变更的主路径已经生效，
            # 这里只是把状态补写回后端。
            logger.warning(
                "confirmation status persist failed token=%s",
                credential.token[:8],
                exc_info=True,
            )

    # -- 内部 ---------------------------------------------------------------
    def _require_valid(
        self, token: str, *, require_confirmed: bool = True
    ) -> ConfirmationCredential:
        """取凭据并校验存在性 / 有效期 / 使用状态。

        `require_confirmed`
            True  —— 要求凭据已被确认（执行前校验用）；
            False —— 只校验存在/未过期/未用过（**确认动作本身**用）。
        """
        credential = self.get(token)
        if credential is None:
            raise ConfirmationError("确认凭据不存在", code=ConfirmationErrorCode.NOT_FOUND)

        if credential.status == ConfirmationStatus.CONSUMED:
            raise ConfirmationError(
                "确认凭据已被使用", code=ConfirmationErrorCode.ALREADY_CONSUMED,
            )
        if credential.status == ConfirmationStatus.REJECTED:
            raise ConfirmationError(
                "用户已拒绝该操作", code=ConfirmationErrorCode.REJECTED,
            )
        if credential.is_expired():
            credential.status = ConfirmationStatus.EXPIRED
            raise ConfirmationError(
                "确认凭据已过期，请重新发起操作", code=ConfirmationErrorCode.EXPIRED,
            )
        if require_confirmed and credential.status != ConfirmationStatus.CONFIRMED:
            # 还没确认就执行 —— 这是最严重的越权尝试
            raise ConfirmationError(
                "操作尚未经用户确认", code=ConfirmationErrorCode.NOT_FOUND,
            )
        return credential

    # -- 维护 ---------------------------------------------------------------
    def purge_expired(self, now: float | None = None) -> int:
        """清理过期凭据。返回清理数量。"""
        current = now if now is not None else time.time()
        expired = [
            token for token, cred in self._credentials.items()
            if cred.is_expired(current)
        ]
        for token in expired:
            self._credentials.pop(token, None)
        return len(expired)

    def clear(self) -> None:
        self._credentials.clear()


class ConfirmationError(Exception):
    """确认流程的错误（带稳定错误码）。"""

    def __init__(self, message: str, *, code: ConfirmationErrorCode) -> None:
        super().__init__(message)
        self.message = message
        self.code = code

    def to_dict(self) -> dict[str, Any]:
        return {"code": str(self.code), "message": self.message}


# ---------------------------------------------------------------------------
# 全局默认实例
# ---------------------------------------------------------------------------

_confirmation_service: ConfirmationService | None = None


def get_confirmation_service() -> ConfirmationService:
    """获取全局确认服务；按 STORAGE_BACKEND 选择共享或内存存储。"""
    global _confirmation_service
    if _confirmation_service is None:
        from app.agent.persistence import storage_backend

        if storage_backend() == "mysql":
            from app.agent.persistence import MySqlConfirmationStore

            _confirmation_service = ConfirmationService(store=MySqlConfirmationStore())
        else:
            _confirmation_service = ConfirmationService()
    return _confirmation_service


def set_confirmation_service(service: ConfirmationService | None) -> None:
    """替换全局确认服务（测试注入）。"""
    global _confirmation_service
    _confirmation_service = service


def build_confirmation_service(kind: str = "memory") -> ConfirmationService:
    """按名字构造确认服务（阶段 10.3）。

    `kind`
        - `memory` —— 进程内（默认，本地开发 / 测试）；
        - `mysql` —— MySQL（多副本部署）。

    与 `build_run_state_store` 一样是**显式选择**而非自动探测 ——
    自动探测可能让生产环境静默退回进程内实现，
    那时"确认凭据跨进程可用"这个假设就悄悄失效了。
    """
    if kind == "mysql":
        from app.agent.persistence import MySqlConfirmationStore

        return ConfirmationService(store=MySqlConfirmationStore())
    return ConfirmationService()
