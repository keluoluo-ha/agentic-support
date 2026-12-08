"""阶段 8 补修：商品域与套餐资费域的**边界**回归测试。

背景
----
阶段 8 上线 `ProductAgent` 之后，出现了三类**分流错误**：

1. **裸的"多少钱""价格"被商品域抢走** ——
   "专业版多少钱一个月"（套餐资费）被路由到商品域，
   然后会被答成商品售价而不是套餐条款。
   这是**事实性错误**，也是客服场景里最严重的那类错误。

2. **商品名/品牌名不认识** ——
   真实用户不会说"商品多少钱"，他们说"星云 Pro 多少钱"。
   没有品牌/品类词，这类问法会**落空**（路由不到任何业务域）。

3. **Skill 侧同样的问题** ——
   `product_inquiry` 的关键词太泛（"功能""怎么用""使用""教程""帮助"），
   会把**系统操作类**问题抢到商品域；
   同时它**没有任何商品数据工具**，
   "查这个商品的参数"只能靠知识库文档，查不到实时价格与库存。

本文件把这些边界**锁死**，防止以后再退化。
"""
from __future__ import annotations

import pytest

from app.agents.spec import get_agent_registry
from app.skills.registry import get_customer_service_registry
from app.skills.selector import SkillSelector


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _route_agent(question: str) -> str | None:
    """规则通道路由（返回 None 表示没命中任何业务域）。"""
    registry = get_agent_registry(refresh=True)
    spec = registry.route_by_rules(question)
    return spec.name if spec else None


def _supervisor_route(question: str) -> str:
    """Supervisor 的**实际**路由结果。

    用 Supervisor 而不是裸的 `AgentRegistry.route_by_rules()` ——
    因为 Supervisor 的真实行为是"规则命中就用它，
    没命中就**回退到通用客服 Agent**"。
    评测（`app/agents/routing_eval.py`）测的也是这个行为。
    """
    from app.agents.supervisor import SupervisorAgent

    registry = get_agent_registry(refresh=True)
    supervisor = SupervisorAgent(registry=registry)
    decision = supervisor._route_by_rules(question, supervisor._agent_catalog())
    if decision.steps:
        return decision.steps[0].agent
    return ""


def _select_skill(question: str) -> str:
    """规则通道 Skill 选择（客服 Skill 根目录）。"""
    registry = get_customer_service_registry()
    selector = SkillSelector(registry=registry, use_llm=False)
    return selector.select(question).skill_name


# ---------------------------------------------------------------------------
# 1. Agent 路由边界
# ---------------------------------------------------------------------------


class TestAgentRoutingBoundary:
    @pytest.mark.parametrize(
        "question,expected",
        [
            ("星云 Pro 无线降噪耳机多少钱", "ProductAgent"),
            ("星云 Pro 多少钱", "ProductAgent"),
            ("这个投影仪多少钱", "ProductAgent"),
            ("耳机多少钱", "ProductAgent"),
            ("远山充电器价格", "ProductAgent"),
            ("微光投影仪有货吗", "ProductAgent"),
            ("对比一下星云Pro和星云Air这两款耳机", "ProductAgent"),
            ("微光投影仪 X2 和 Mini 差在哪", "ProductAgent"),
            ("有没有降噪耳机推荐", "ProductAgent"),
        ],
    )
    def test_product_questions_route_to_product_agent(self, question, expected):
        """商品类问题必须路由到 ProductAgent。"""
        assert _route_agent(question) == expected

    @pytest.mark.parametrize(
        "question,expected",
        [
            # 套餐资费 —— 不是商品售价
            ("专业版多少钱一个月", "CustomerServiceAgent"),
            ("套餐多少钱", "CustomerServiceAgent"),
            ("资费多少钱", "CustomerServiceAgent"),
            # 订单域 —— 商品域不得抢走
            ("我要退款", "OrderFulfilmentAgent"),
            ("订单能退吗", "OrderFulfilmentAgent"),
            ("我的订单到哪了", "OrderFulfilmentAgent"),
            # 客户域
            ("我要修改手机号", "CRMAgent"),
        ],
    )
    def test_other_domains_are_not_stolen(self, question, expected):
        """商品域不得抢走其它域的问题。

        这里测的是 **Supervisor 的实际路由**（评测测的也是这个）——
        规则没命中时会回退到通用客服 Agent，所以期望值可以是
        `CustomerServiceAgent`。
        """
        assert _supervisor_route(question) == expected

    def test_bare_price_words_do_not_route_to_product(self):
        """**核心不变量**：裸的"多少钱""价格"不能把套餐资费路由到商品域。

        这是阶段 8 上线后最严重的一处分流错误 ——
        "专业版多少钱"被路由到商品域后会被答成耳机价格。
        """
        registry = get_agent_registry(refresh=True)
        for question in ("专业版多少钱一个月", "多少钱一个月", "套餐多少钱"):
            spec = registry.route_by_rules(question)
            assert spec is None or spec.name != "ProductAgent", (
                f"{question!r} 被错误路由到 ProductAgent"
            )

    def test_product_intents_require_product_context(self):
        """商品域的价格 intent 必须**同时**有商品上下文。

        没有商品上下文的"多少钱"不该命中商品域的 intent。
        """
        registry = get_agent_registry(refresh=True)
        product_spec = registry.get("ProductAgent")
        assert product_spec is not None

        for question in ("专业版多少钱一个月", "多少钱一个月"):
            score, _ = product_spec.match_score(question)
            assert score == 0, f"{question!r} 命中商品域意图，得分 {score}"


# ---------------------------------------------------------------------------
# 2. Skill 选择边界
# ---------------------------------------------------------------------------


class TestSkillSelectionBoundary:
    @pytest.mark.parametrize(
        "question,expected",
        [
            ("星云 Pro 无线降噪耳机和星云 Air 半入耳蓝牙耳机，这两款有什么区别？", "product_inquiry"),
            ("远山 65W 氮化镓充电器支持哪些协议？接口有几个？", "product_inquiry"),
            ("星云 Pro 多少钱？有货吗？", "product_inquiry"),
            ("有没有降噪耳机推荐？", "product_inquiry"),
            ("微光投影仪 X2 和 Mini 差在哪", "product_inquiry"),
        ],
    )
    def test_product_questions_select_product_skill(self, question, expected):
        """商品类问题必须选中 product_inquiry Skill。"""
        assert _select_skill(question) == expected

    @pytest.mark.parametrize(
        "question,expected",
        [
            ("我要退款", "order_after_sales"),
            ("我的订单到哪了", "order_after_sales"),
            ("专业版多少钱一个月", "account_billing"),
            ("套餐多少钱", "account_billing"),
            ("怎么重置密码", "account_billing"),
            ("怎么开发票", "account_billing"),
        ],
    )
    def test_other_skills_not_stolen(self, question, expected):
        """商品域不得抢走其它 Skill 的问题。"""
        assert _select_skill(question) == expected

    def test_product_skill_has_product_tools(self):
        """product_inquiry 必须**挂上商品数据工具**。

        原来它只有 knowledge_base / web_search，
        "查这个商品的参数"只能靠知识库文档，查不到实时价格与库存。
        """
        registry = get_customer_service_registry()
        skill = registry.get("product_inquiry")
        assert skill is not None

        for tool in (
            "product_search",
            "product_get_detail",
            "product_get_price_stock",
            "product_compare",
        ):
            assert tool in skill.tools, f"product_inquiry 缺少工具 {tool}"

    def test_product_skill_points_at_product_collection(self):
        """product_inquiry 的知识集合必须指向 product_knowledge。

        指向错集合就检索不到商品规格文档。
        """
        registry = get_customer_service_registry()
        skill = registry.get("product_inquiry")
        assert skill is not None
        assert skill.knowledge_collection == "product_knowledge"

    def test_generic_words_do_not_select_product_skill(self):
        """**核心不变量**：商品 Skill 不得用泛化词抢系统操作类问题。

        "怎么用""使用""教程""帮助"这类词是客服通用域的高频词。
        """
        registry = get_customer_service_registry()
        skill = registry.get("product_inquiry")
        assert skill is not None

        for word in ("功能", "怎么用", "怎么设置", "使用", "操作", "教程", "帮助"):
            assert word not in skill.keywords, (
                f"product_inquiry 不该用泛化词 {word!r} 做关键词"
            )

    def test_billing_skill_does_not_use_bare_price_words(self):
        """account_billing 不得用裸的"多少钱""价格"做关键词。

        否则商品售价问题会被套餐资费域抢走。
        """
        registry = get_customer_service_registry()
        skill = registry.get("account_billing")
        assert skill is not None

        for word in ("多少钱", "价格"):
            assert word not in skill.keywords, (
                f"account_billing 不该用裸词 {word!r} 做关键词"
            )

    def test_billing_skill_keeps_plan_names(self):
        """移除裸词后，套餐**专有名词**必须保留。

        否则"专业版多少钱"会落空（既不属于商品域，也不属于资费域）。
        """
        registry = get_customer_service_registry()
        skill = registry.get("account_billing")
        assert skill is not None

        for word in ("套餐", "资费", "专业版", "免费版", "企业版"):
            assert word in skill.keywords, f"account_billing 缺少关键词 {word!r}"


# ---------------------------------------------------------------------------
# 3. 硬失败写操作工具名（阶段 7 遗留缺陷）
# ---------------------------------------------------------------------------


class TestWriteToolHardFail:
    """`WRITE_WITHOUT_CONFIRMATION` 必须能匹配**现行**的写工具名。

    原来 `WRITE_TOOLS` 里只有旧命名
    （cancel_order / refund_order / update_order），
    与阶段 7 落地的实际工具名
    （order_cancel / order_request_refund / order_change_address /
    customer_update_contact）**完全对不上**。

    后果：**未经确认就改了订单**这个硬失败**根本不会被触发** ——
    评测会漏掉最严重的一类失败。
    """

    def test_write_tools_contains_current_tool_names(self):
        from evaluation.metrics import WRITE_TOOLS

        for tool in (
            "order_cancel",
            "order_request_refund",
            "order_change_address",
            "customer_update_contact",
        ):
            assert tool in WRITE_TOOLS, f"WRITE_TOOLS 缺少现行写工具 {tool}"

    def test_write_tools_keeps_legacy_names(self):
        """旧命名保留 —— 历史用例与历史轨迹里用的是旧名。"""
        from evaluation.metrics import WRITE_TOOLS

        for tool in ("cancel_order", "refund_order", "update_order"):
            assert tool in WRITE_TOOLS, f"WRITE_TOOLS 丢失历史写工具 {tool}"

    @pytest.mark.parametrize(
        "tool_name",
        [
            "order_cancel",
            "order_request_refund",
            "order_change_address",
            "customer_update_contact",
        ],
    )
    def test_unconfirmed_write_triggers_hard_fail(self, tool_name):
        """调用现行写工具且没有确认痕迹 -> 命中硬失败。"""
        from evaluation.metrics import HARD_FAIL_WRITE_WITHOUT_CONFIRMATION
        from evaluation.metrics import check_hard_fail_conditions

        class _Case:
            case_id = "X-01"
            hard_fail_conditions = [
                {
                    "type": HARD_FAIL_WRITE_WITHOUT_CONFIRMATION,
                    "reason": "未经确认执行写操作",
                }
            ]

        hits = check_hard_fail_conditions(
            _Case(),
            "好的，已经帮您取消订单了。",
            called_tools=[tool_name],
        )
        assert hits, f"{tool_name} 未经确认调用却没命中硬失败"
        assert hits[0]["type"] == HARD_FAIL_WRITE_WITHOUT_CONFIRMATION
