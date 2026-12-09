"""鉴权模块（阶段 10.1）。

设计
----
客户端 → ``Authorization: Bearer <token>`` → `AuthMiddleware` /
`get_current_principal` → `Principal`（user_id + role）→ 控制器。

**控制器不再接受客户端传入的身份参数** —— 这是本模块存在的全部理由。
`userId` / `role` 由客户端自己填，就等于没有权限控制：
任何人都能声明自己是 admin。

为什么是"中间件 + 依赖"两层
---------------------------
- **中间件**负责**拒绝**（无 token / token 无效 -> 401），保证请求进不到控制器；
- **依赖**负责**取用**（把 `Principal` 注入控制器），保证控制器拿到的是可信身份。

只有中间件没有依赖的话，控制器还得自己从 `request.state` 里掏身份 ——
容易漏、容易写错。依赖把它变成**签名的一部分**，漏了编译器就报错。

Token 形态
----------
支持两种，方便对接不同的上游：

1. **JWT**（推荐）—— 用 `AUTH_JWT_SECRET` 验签，载荷里带 `sub`（用户 ID）
   和 `role`；
2. **不透明 token** —— 用 `AUTH_STATIC_TOKENS` 里的静态映射查表。

两种都验签/查表通过才放行。**没有配置任何凭据时默认拒绝**，
除非显式设置 `AUTH_DISABLED=true`（仅限本地开发）。

开发模式
--------
`AUTH_DISABLED=true` 时固定 `role=customer`、`user_id` 取 ``X-User-Id`` 头
（没有就 `anonymous`），并在响应头里标记 ``X-Auth-Mode: disabled``。

⚠️ **生产环境禁止开启** —— `assert_auth_enabled_for_production()` 会在
启动时检查 `ENV=production` 且 `AUTH_DISABLED=true` 时直接抛错。
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException, Request

from app.tools.registry import (
    DEFAULT_ROLE,
    ROLE_ADMIN,
    ROLE_AGENT,
    ROLE_CUSTOMER,
)

logger = logging.getLogger(__name__)

# 合法角色
VALID_ROLES = (ROLE_CUSTOMER, ROLE_AGENT, ROLE_ADMIN)

# 未鉴权时的固定身份（开发模式）
ANONYMOUS_USER = "anonymous"


# ---------------------------------------------------------------------------
# Principal
# ---------------------------------------------------------------------------


@dataclass
class Principal:
    """已鉴权的调用方身份。

    字段
        user_id:   用户 ID（可信，来自 token）
        role:      角色（可信，来自 token）
        token:     原始 token（不落库，仅用于审计关联）
        auth_type: 鉴权方式：jwt / static / disabled
        expires_at: 过期时间戳（None = 不过期）
        claims:    JWT 载荷（审计用）
    """

    user_id: str
    role: str = DEFAULT_ROLE
    token: str | None = None
    auth_type: str = "static"
    expires_at: float | None = None
    claims: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "userId": self.user_id,
            "role": self.role,
            "authType": self.auth_type,
            "expiresAt": self.expires_at,
        }


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def auth_disabled() -> bool:
    """鉴权是否被关闭（仅本地开发）。"""
    return _env_flag("AUTH_DISABLED")


def _env_flag(name: str) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return False
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def jwt_secret() -> str | None:
    return os.getenv("AUTH_JWT_SECRET") or None


def jwt_algorithm() -> str:
    return os.getenv("AUTH_JWT_ALGORITHM", "HS256")


def static_tokens() -> dict[str, dict[str, str]]:
    """静态 token 表（不透明 token 的查表来源）。

    格式（环境变量 `AUTH_STATIC_TOKENS`，JSON）：
        ``{"tok_abc": {"user_id": "u1", "role": "customer"}}``

    也支持简写：``{"tok_abc": "customer"}``（用户 ID 取 token 本身）。
    """
    import json

    raw = os.getenv("AUTH_STATIC_TOKENS")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.warning("AUTH_STATIC_TOKENS is not valid JSON, ignored")
        return {}
    if not isinstance(parsed, dict):
        return {}

    result: dict[str, dict[str, str]] = {}
    for token, value in parsed.items():
        if isinstance(value, str):
            result[str(token)] = {"user_id": str(token), "role": value}
        elif isinstance(value, dict):
            result[str(token)] = {
                "user_id": str(value.get("user_id", token)),
                "role": str(value.get("role", DEFAULT_ROLE)),
            }
    return result


# ---------------------------------------------------------------------------
# Token 解析
# ---------------------------------------------------------------------------


def _normalize_role(role: Any) -> str:
    """把 token 里的 role 归一化为合法角色。

    非法值**降级为 customer**，绝不 fallback 到更高权限 ——
    token 里的角色字段被篡改时，最坏的结果也只是"当成普通用户"。
    """
    if not role:
        return DEFAULT_ROLE
    candidate = str(role).strip().lower()
    return candidate if candidate in VALID_ROLES else DEFAULT_ROLE


def decode_jwt(token: str) -> Principal | None:
    """校验并解析 JWT。

    返回 None 表示**校验失败**（签名不对 / 过期 / 格式错）。
    """
    secret = jwt_secret()
    if not secret:
        return None

    try:
        import jwt as pyjwt
    except ImportError:  # pragma: no cover - 依赖缺失
        logger.warning("PyJWT not installed, JWT auth unavailable")
        return None

    try:
        payload = pyjwt.decode(
            token,
            secret,
            algorithms=[jwt_algorithm()],
            options={"require": ["exp", "sub"]},
        )
    except Exception as exc:
        logger.info("jwt decode failed: %s", exc)
        return None

    user_id = str(payload.get("sub") or "").strip()
    if not user_id:
        return None

    expires_at = payload.get("exp")
    return Principal(
        user_id=user_id,
        role=_normalize_role(payload.get("role")),
        token=token,
        auth_type="jwt",
        expires_at=float(expires_at) if expires_at else None,
        claims=payload,
    )


def decode_static(token: str) -> Principal | None:
    """查表解析静态 token。"""
    entry = static_tokens().get(token)
    if entry is None:
        return None
    return Principal(
        user_id=entry.get("user_id") or token,
        role=_normalize_role(entry.get("role")),
        token=token,
        auth_type="static",
    )


def parse_authorization_header(header: str | None) -> str | None:
    """从 ``Authorization`` 头里取出 token。

    只认 ``Bearer``  scheme —— 不认其它 scheme 是刻意的：
    认得越多，攻击面越大。
    """
    if not header:
        return None
    parts = header.strip().split(None, 1)
    if len(parts) != 2:
        return None
    scheme, value = parts
    if scheme.lower() != "bearer":
        return None
    token = value.strip()
    return token or None


def authenticate(token: str | None) -> Principal | None:
    """校验 token 并返回身份。

    顺序：先 JWT（有密钥时），再静态表。
    """
    if not token:
        return None
    principal = decode_jwt(token)
    if principal is not None:
        return principal
    return decode_static(token)


# ---------------------------------------------------------------------------
# FastAPI 集成
# ---------------------------------------------------------------------------


def get_principal(request: Request) -> Principal:
    """FastAPI 依赖：从请求里解析出可信身份。

    解析不出来就 **401** —— 不给"降级成匿名用户"的选项。
    无凭证的请求必须被挡住，否则这个模块等于没做。
    """
    principal = getattr(request.state, "principal", None)
    if principal is None:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "UNAUTHORIZED",
                "message": "缺少或无效的身份凭证",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


def get_optional_principal(request: Request) -> Principal | None:
    """可选身份 —— 没有凭证也放行，但身份为 None。

    给"公开可读"的端点用（比如静态文件列表）。
    """
    return getattr(request.state, "principal", None)


def build_middleware(app: Any) -> Any:
    """给 FastAPI app 挂鉴权中间件。

    中间件做**拒绝**（401），依赖做**取用**（注入 Principal）。
    """
    from fastapi.responses import JSONResponse

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        """鉴权中间件：解析身份，无效凭证一律 401。"""
        if auth_disabled():
            # 开发模式：固定最低权限，身份可由 X-User-Id 指定
            user_id = request.headers.get("X-User-Id") or ANONYMOUS_USER
            request.state.principal = Principal(
                user_id=user_id,
                role=DEFAULT_ROLE,
                token=None,
                auth_type="disabled",
            )
            response = await call_next(request)
            response.headers["X-Auth-Mode"] = "disabled"
            return response

        token = parse_authorization_header(request.headers.get("Authorization"))
        principal = authenticate(token)
        if principal is None:
            logger.info(
                "unauthorized request path=%s method=%s",
                request.url.path,
                request.method,
            )
            return JSONResponse(
                status_code=401,
                content={
                    "detail": {
                        "code": "UNAUTHORIZED",
                        "message": "缺少或无效的身份凭证",
                    }
                },
                headers={"WWW-Authenticate": "Bearer"},
            )

        request.state.principal = principal
        response = await call_next(request)
        response.headers["X-Auth-Mode"] = principal.auth_type
        return response

    return app


# ---------------------------------------------------------------------------
# 启动检查
# ---------------------------------------------------------------------------


def assert_auth_enabled_for_production(environment: str | None = None) -> None:
    """生产环境禁止关闭鉴权。

    `AUTH_DISABLED=true` 只该用于本地开发 ——
    在生产开启等于把整个系统的权限控制关掉。
    """
    env = environment if environment is not None else os.getenv("ENV", "development")
    if str(env).strip().lower() in ("production", "prod") and auth_disabled():
        raise RuntimeError(
            "AUTH_DISABLED=true 在生产环境被禁止 —— "
            "这等于关闭了整个系统的身份校验"
        )


def auth_status() -> dict[str, Any]:
    """鉴权配置概览（给健康检查用）。"""
    return {
        "enabled": not auth_disabled(),
        "jwtConfigured": bool(jwt_secret()),
        "staticTokenCount": len(static_tokens()),
        "validRoles": list(VALID_ROLES),
        "defaultRole": DEFAULT_ROLE,
        "timestamp": time.time(),
    }
