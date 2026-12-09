"""pytest 全局配置。

核心约定（任务书第十二阶段第 4 条）：**单元测试中不得产生真实付费模型调用**。
做法：
1. 收集阶段把 `test/` 目录（历史遗留的联调脚本）排除，只收集 `tests/`；
2. 提供 `FakeLLM` 替身，所有 Agent 测试都用它，不触碰 DashScope；
3. 外部服务（MySQL / PG / RabbitMQ）相关测试统一加 `@pytest.mark.integration` 标记，
   默认不跑，需要时用 `-m integration` 显式开启。
"""
from __future__ import annotations

import asyncio
import inspect
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 先加载真实 .env，让 live_llm / integration 标记的用例能用真实凭据；
# 单元测试则一律使用 FakeLLM / Mock，根本不会用到这些凭据。
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

# 仅在完全没有 .env 时兜底，避免 live 用例因缺凭据而静默走错分支
os.environ.setdefault("SEARCH_API_KEY", "test-dummy-key")
os.environ.setdefault("RABBITMQ_URL", "amqp://guest:guest@127.0.0.1:5672/")
os.environ.setdefault("MYSQL_HOST", "127.0.0.1")
os.environ.setdefault("MYSQL_USER", "test")
os.environ.setdefault("MYSQL_PASSWORD", "test")
os.environ.setdefault("MYSQL_DATABASE", "test")
os.environ.setdefault("PG_HOST", "127.0.0.1")
os.environ.setdefault("PG_PORT", "5432")
os.environ.setdefault("PG_USER", "test")
os.environ.setdefault("PG_PASSWORD", "test")
os.environ.setdefault("PG_DB", "test")

# ---------------------------------------------------------------------------
# 鉴权测试凭据（阶段 10.1）
#
# 阶段 10.1 起，HTTP 接口一律要求 `Authorization: Bearer <token>`，
# 无凭证返回 401。测试里用固定的静态 token，避免每个用例都去签 JWT。
#
# 注意：这里用 `setdefault` 而不是直接赋值 ——
# 如果开发者在 .env 里配了真实的 `AUTH_STATIC_TOKENS`，不应该被测试覆盖。
# ---------------------------------------------------------------------------

TEST_TOKEN_CUSTOMER = "test-token-customer"
TEST_TOKEN_AGENT = "test-token-agent"
TEST_TOKEN_ADMIN = "test-token-admin"

os.environ.setdefault(
    "AUTH_STATIC_TOKENS",
    '{"%s": {"user_id": "u_customer", "role": "customer"},'
    ' "%s": {"user_id": "u_agent", "role": "agent"},'
    ' "%s": {"user_id": "u_admin", "role": "admin"}}'
    % (TEST_TOKEN_CUSTOMER, TEST_TOKEN_AGENT, TEST_TOKEN_ADMIN),
)

# fixture 里订单归属的客户 ID —— 写操作的归属校验用它
FIXTURE_CUSTOMER_ID = "C1001"


def register_token(user_id: str, role: str = "customer") -> str:
    """为指定用户注册一个静态 token，返回 token 字符串。

    为什么需要这个
    --------------
    阶段 10.1 之后，用户 ID 只来自 token，不再是请求参数。
    但有些测试需要**不同的用户**（比如"记忆按用户隔离"这类用例，
    每个用例要用一个独立用户避免互相污染）。

    `app.auth.static_tokens()` 每次调用都重新读环境变量，
    所以运行时改 `AUTH_STATIC_TOKENS` 就能注册新 token。

    只在测试里用 —— 生产环境靠 JWT 或企业 SSO 签发，不走这条路。
    """
    import json
    import secrets

    token = f"test-token-{secrets.token_hex(8)}"
    raw = os.environ.get("AUTH_STATIC_TOKENS", "{}")
    try:
        table = json.loads(raw)
    except ValueError:
        table = {}
    table[token] = {"user_id": user_id, "role": role}
    os.environ["AUTH_STATIC_TOKENS"] = json.dumps(table)
    return token


def auth_header(token: str) -> dict[str, str]:
    """构造 `Authorization` 头。"""
    return {"Authorization": f"Bearer {token}"}


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "integration: 需要真实外部服务的集成测试（默认跳过）")
    config.addinivalue_line("markers", "live_llm: 会产生真实付费模型调用的测试（默认跳过）")
    config.addinivalue_line("markers", "asyncio: 异步测试用例")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """默认跳过 integration / live_llm 标记的用例。

    但如果用户显式用 `-m integration` / `-m live_llm` 指定了这些标记，
    说明是有意要跑真实外部服务，此时不再跳过。
    """
    marker_expr = (config.getoption("-m", default="") or "")
    requested = {part.strip() for part in marker_expr.split(",") if part.strip()}

    skip_integration = pytest.mark.skip(reason="需要真实外部服务，使用 -m integration 开启")
    skip_live = pytest.mark.skip(reason="会产生真实付费模型调用，使用 -m live_llm 开启")
    for item in items:
        if "integration" in item.keywords and "integration" not in requested:
            item.add_marker(skip_integration)
        if "live_llm" in item.keywords and "live_llm" not in requested:
            item.add_marker(skip_live)


# ---------------------------------------------------------------------------
# 极简 async 测试支持
#
# 项目原本没有 pytest-asyncio 依赖。为了不为跑几个异步单测引入新依赖，
# 这里自行实现 `@pytest.mark.asyncio` 的最小语义：
#   - 收集阶段给未标记的 coroutine 用例打上 asyncio 标记；
#   - 执行阶段用 asyncio.run 驱动协程。
# 若将来确实需要 pytest-asyncio 的高级特性，再考虑替换为官方插件。
# ---------------------------------------------------------------------------

@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function):
    """执行协程测试函数（自建 async 支持，替代 pytest-asyncio）。"""
    test_function = pyfuncitem.obj
    if inspect.iscoroutinefunction(test_function):
        kwargs = {
            name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames
        }
        asyncio.run(test_function(**kwargs))
        return True
    return None
