"""阶段 8 测试：商品 Agent 与知识集合。

覆盖任务书 8.1 / 8.2 的验收项：
- `product_compare` 工具能正确对比多个商品；
- `ProductAgent` 存在、能被路由到、工具集正确；
- 商品说明文档进了**独立**的商品知识集合；
- 客服知识库的检索质量**不低于**拆分前基线。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.ports.mock_adapters import MockProductAdapter
from app.tools.ProductTools import ProductCompareTool

HEADPHONES = ["P-A1001", "P-A1002"]
PROJECTORS = ["P-C3001", "P-C3002"]


# ---------------------------------------------------------------------------
# 8.1 product_compare 工具
# ---------------------------------------------------------------------------


class TestProductCompare:
    @pytest.mark.asyncio
    async def test_compares_two_products(self):
        """对比两个商品：返回维度表 + 结论。"""
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        payload = json.loads(await tool._arun(product_ids=HEADPHONES))
        assert payload["ok"] is True

        data = payload["data"]
        assert len(data["items"]) == 2
        assert data["items"][0]["product_id"] == "P-A1001"
        assert data["dimensions"], "维度表不能为空"

    @pytest.mark.asyncio
    async def test_dimensions_are_aligned_across_products(self):
        """维度表必须**按维度对齐** —— 这是对比的核心结构。

        每个维度一行，values 与 items 顺序一一对应，
        缺失的值是 None（而不是把维度删掉）。
        """
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        data = json.loads(await tool._arun(product_ids=HEADPHONES))["data"]

        for dim in data["dimensions"]:
            assert len(dim["values"]) == len(data["items"]), (
                f"维度 {dim['dimension']} 的值数量与商品数不一致"
            )

        # 降噪深度只有 Pro 有 -> Air 那一格必须是 None
        dims = {d["dimension"]: d for d in data["dimensions"]}
        assert "降噪深度" in dims
        assert dims["降噪深度"]["values"] == ["-42dB", None]

    @pytest.mark.asyncio
    async def test_highlights_identify_cheapest(self):
        """必须给出"谁更便宜"的结论。"""
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        data = json.loads(await tool._arun(product_ids=HEADPHONES))["data"]
        price_note = data["highlights"]["价格"]
        assert "星云 Air" in price_note
        assert "最便宜" in price_note

    @pytest.mark.asyncio
    async def test_highlights_identify_longer_battery(self):
        """数值型规格要能比出高低（续航 40h vs 24h）。"""
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        data = json.loads(await tool._arun(product_ids=HEADPHONES))["data"]
        assert "续航" in data["highlights"]
        assert "星云 Pro" in data["highlights"]["续航"]

    @pytest.mark.asyncio
    async def test_compares_projectors(self):
        """跨型号对比：分辨率、亮度、重量都要能比。"""
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        data = json.loads(await tool._arun(product_ids=PROJECTORS))["data"]
        highlights = data["highlights"]
        assert "价格" in highlights
        assert "续航" in highlights or "电池续航" in highlights
        assert "重量" in highlights

    @pytest.mark.asyncio
    async def test_partial_missing_still_succeeds(self):
        """**部分存在也算成功** —— 找不到的进 missing。

        用户问"对比 A 和 B"，A 下架时正确回答是"B 的参数是这样，
        A 我查不到"，而不是"对比失败"。
        """
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        payload = json.loads(await tool._arun(product_ids=["P-A1001", "P-NOPE"]))
        assert payload["ok"] is True
        assert payload["data"]["missing"] == ["P-NOPE"]
        assert len(payload["data"]["items"]) == 1

    @pytest.mark.asyncio
    async def test_all_missing_fails(self):
        """全都不存在才失败。"""
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        payload = json.loads(await tool._arun(product_ids=["P-X", "P-Y"]))
        assert payload["ok"] is False

    @pytest.mark.asyncio
    async def test_requires_at_least_two(self):
        """少于 2 个没有对比意义。"""
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        result = await tool._arun(product_ids=["P-A1001"])
        assert "至少需要对比 2 个商品" in result

    @pytest.mark.asyncio
    async def test_rejects_too_many(self):
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        result = await tool._arun(product_ids=[f"P-{i}" for i in range(11)])
        assert "最多对比 10 个" in result

    @pytest.mark.asyncio
    async def test_deduplicates_ids(self):
        """重复的 ID 只算一个 —— 但仍然要凑够 2 个不同的商品。"""
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        data = json.loads(
            await tool._arun(product_ids=["P-A1001", "P-A1001", "P-A1002"])
        )["data"]
        assert len(data["items"]) == 2

    @pytest.mark.asyncio
    async def test_product_data_is_public(self):
        """商品数据是公开的 —— 不需要登录也能查。"""
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        # 没有 RequestContext 也能查
        payload = json.loads(await tool._arun(product_ids=HEADPHONES))
        assert payload["ok"] is True

    @pytest.mark.asyncio
    async def test_includes_stock_and_price(self):
        """对比结果要带上价格与库存（用户选型要看有没有货）。"""
        tool = ProductCompareTool()
        tool.set_port(MockProductAdapter())

        data = json.loads(await tool._arun(product_ids=HEADPHONES))["data"]
        for item in data["items"]:
            assert "price" in item
            assert "stock" in item
            assert "in_stock" in item


# ---------------------------------------------------------------------------
# 8.1 工具注册与权限
# ---------------------------------------------------------------------------


class TestProductCompareRegistration:
    def test_metadata_is_readonly_public(self):
        """商品对比是只读、公开数据。"""
        from app.tools.registry import DEFAULT_METADATA

        meta = DEFAULT_METADATA["product_compare"]
        assert meta.read_only is True
        assert meta.requires_confirmation is False
        assert meta.data_scope == "public"

    def test_available_to_all_three_roles(self):
        """三个角色都能用（商品数据公开）。"""
        from app.tools.registry import ROLE_AGENT, ROLE_ADMIN, ROLE_CUSTOMER, ROLE_TOOLS

        for role in (ROLE_CUSTOMER, ROLE_AGENT, ROLE_ADMIN):
            assert "product_compare" in ROLE_TOOLS[role]

    def test_factory_can_build_it(self):
        from app.agent.factory import TOOL_FACTORIES

        assert "product_compare" in TOOL_FACTORIES
        assert TOOL_FACTORIES["product_compare"].endswith("ProductCompareTool")

    def test_in_default_tool_names(self):
        from app.agent.factory import DEFAULT_TOOL_NAMES

        assert "product_compare" in DEFAULT_TOOL_NAMES


# ---------------------------------------------------------------------------
# 8.1 ProductAgent
# ---------------------------------------------------------------------------


class TestProductAgent:
    def test_spec_exists(self):
        from app.agents.spec import get_agent_registry

        registry = get_agent_registry(refresh=True)
        assert "ProductAgent" in registry.names()

    def test_spec_has_compare_tool(self):
        from app.agents.spec import get_agent_registry

        registry = get_agent_registry(refresh=True)
        spec = registry.get("ProductAgent")
        assert spec is not None
        assert "product_compare" in spec.tools
        assert "product_search" in spec.tools
        assert "product_get_detail" in spec.tools
        assert "product_get_price_stock" in spec.tools

    def test_domain_is_product(self):
        from app.agents.spec import get_agent_registry

        registry = get_agent_registry(refresh=True)
        spec = registry.get("ProductAgent")
        assert spec.domains == ["product"]

    def test_is_readonly(self):
        """商品 Agent 不含任何写操作。"""
        from app.agents.spec import get_agent_registry

        registry = get_agent_registry(refresh=True)
        spec = registry.get("ProductAgent")
        write_tools = {
            "order_cancel", "order_request_refund",
            "order_change_address", "customer_update_contact",
        }
        assert not (set(spec.tools) & write_tools)
        assert spec.risk == "low"

    @pytest.mark.parametrize("query", [
        "对比一下星云Pro和星云Air这两款耳机",
        "这个投影仪多少钱",
        "耳机和投影仪哪个好",
        "这两款投影仪有什么区别",
        "星云Pro有货吗",
    ])
    def test_routes_product_queries(self, query):
        from app.agents.spec import get_agent_registry

        registry = get_agent_registry(refresh=True)
        spec = registry.route_by_rules(query)
        assert spec is not None
        assert spec.name == "ProductAgent"

    @pytest.mark.parametrize(("query", "expected"), [
        ("我要退款", "OrderFulfilmentAgent"),
        ("我的订单到哪了", "OrderFulfilmentAgent"),
        ("我想修改手机号", "CRMAgent"),
    ])
    def test_does_not_steal_other_domains(self, query, expected):
        """商品关键词**不能**抢走订单/客户域的路由。

        这是分流正确性的关键 —— 如果"退款"被路由到商品域，
        会被答成商品问题而不是退款政策。
        """
        from app.agents.spec import get_agent_registry

        registry = get_agent_registry(refresh=True)
        spec = registry.route_by_rules(query)
        assert spec is not None
        assert spec.name == expected


# ---------------------------------------------------------------------------
# 8.2 知识集合隔离
# ---------------------------------------------------------------------------


def _load_docs(collection: str):
    from langchain_core.documents import Document

    from app.rag.indexer import KnowledgeIndexer

    class _FakeSplitter:
        def split_documents(self, docs):
            return [
                Document(page_content=d.page_content, metadata=dict(d.metadata))
                for d in docs
            ]

    indexer = KnowledgeIndexer(collection=collection, splitter=_FakeSplitter())
    return indexer.load_documents()


class TestKnowledgeCollectionIsolation:
    def test_product_collection_constant(self):
        from app.rag.indexer import PRODUCT_COLLECTION_NAME

        assert PRODUCT_COLLECTION_NAME == "product_knowledge"

    def test_collections_registered(self):
        from app.rag.indexer import (
            COLLECTION_NAME,
            COLLECTION_SOURCES,
            PRODUCT_COLLECTION_NAME,
        )

        assert COLLECTION_NAME in COLLECTION_SOURCES
        assert PRODUCT_COLLECTION_NAME in COLLECTION_SOURCES

    def test_product_specs_in_product_collection(self):
        from app.rag.indexer import PRODUCT_COLLECTION_SOURCES

        assert "product_specs.md" in PRODUCT_COLLECTION_SOURCES

    def test_pricing_plan_not_in_product_collection(self):
        """**套餐资费不进商品集合**。

        那是订阅服务的价格，不是商品售价 ——
        混在一起会让检索把"299 元/月"当成耳机价格回答出去。
        """
        from app.rag.indexer import PRODUCT_COLLECTION_SOURCES

        assert "pricing_plan.md" not in PRODUCT_COLLECTION_SOURCES

    def test_policy_docs_not_in_product_collection(self):
        from app.rag.indexer import PRODUCT_COLLECTION_SOURCES

        for policy_doc in (
            "return_policy.md", "account_security.md",
            "service_scripts.md", "technical_support.md",
        ):
            assert policy_doc not in PRODUCT_COLLECTION_SOURCES

    def test_product_collection_only_contains_product_docs(self):
        docs = _load_docs("product_knowledge")
        assert docs, "商品集合不应该为空"
        sources = {d.metadata["source"] for d in docs}
        assert sources == {"product_specs.md"}

    def test_customer_collection_excludes_product_docs(self):
        """客服集合里**不能**有商品文档 —— 否则就是"没拆开"。"""
        docs = _load_docs("rag_knowledge")
        sources = {d.metadata["source"] for d in docs}
        assert "product_specs.md" not in sources
        assert sources, "客服集合不应该为空"

    def test_collections_do_not_overlap(self):
        """两个集合的来源文件**互不相交** —— 这才是真隔离。"""
        customer = {d.metadata["source"] for d in _load_docs("rag_knowledge")}
        product = {d.metadata["source"] for d in _load_docs("product_knowledge")}
        assert not (customer & product)

    def test_docs_carry_collection_metadata(self):
        """每条文档都带上集合名 —— 排查"这条知识在哪个集合"时有用。"""
        docs = _load_docs("product_knowledge")
        assert all(d.metadata.get("collection") == "product_knowledge" for d in docs)

    def test_retriever_loads_both_collections(self):
        """检索层两个集合都接上（多集合召回）。"""
        from app.rag.retriever import COLLECTION_LABELS

        assert "rag_knowledge" in COLLECTION_LABELS
        assert "product_knowledge" in COLLECTION_LABELS

    def test_product_specs_doc_exists(self):
        path = Path("app/rag/docs/product_specs.md")
        assert path.exists()
        content = path.read_text(encoding="utf-8")
        # 必须覆盖 fixture 里实际存在的商品
        for product_id in ("P-A1001", "P-A1002", "P-B2001", "P-C3001", "P-C3002"):
            assert product_id in content, f"{product_id} 未写进商品说明文档"


# ---------------------------------------------------------------------------
# 8.2 离线评测
# ---------------------------------------------------------------------------


class TestStage8Eval:
    def test_product_dataset_exists_and_loads(self):
        from app.rag.eval.__main__ import PRODUCT_DATASET
        from app.rag.eval.dataset_loader import DatasetLoader

        dataset = DatasetLoader().load(PRODUCT_DATASET)
        assert len(dataset.cases) >= 5
        for case in dataset.cases:
            assert case.relevant_docs == ("product_specs.md",)

    def test_customer_collection_metrics_not_below_baseline(self):
        """**验收核心**：客服集合的检索质量不低于拆分前基线。

        基线 = 检索全部文档（拆分前的样子）。
        """
        from app.rag.eval.__main__ import (
            DEFAULT_DATASET,
            _collection_sources,
            keyword_retriever,
        )
        from app.rag.eval.dataset_loader import DatasetLoader
        from app.rag.eval.retrieval_evaluator import RetrievalEvaluator

        dataset = DatasetLoader().load(DEFAULT_DATASET)

        baseline = RetrievalEvaluator(
            lambda q, k: keyword_retriever(q, k, sources=None)
        ).evaluate(dataset)
        current = RetrievalEvaluator(
            lambda q, k: keyword_retriever(
                q, k, sources=_collection_sources("rag_knowledge")
            )
        ).evaluate(dataset)

        assert current.hit_at_k >= baseline.hit_at_k
        assert current.mrr >= baseline.mrr
        assert current.recall_at_k >= baseline.recall_at_k

    def test_correct_doc_rank_not_worse(self):
        """正确答案的排名不能变差。

        这比"召回集合是超集"更准确 —— 基线里混着商品文档，
        把无关文档挤出集合**不是**退化。
        """
        from app.rag.eval.__main__ import (
            DEFAULT_DATASET,
            _collection_sources,
            keyword_retriever,
        )
        from app.rag.eval.dataset_loader import DatasetLoader

        dataset = DatasetLoader().load(DEFAULT_DATASET)
        cust = _collection_sources("rag_knowledge")

        for case in dataset.cases:
            base = keyword_retriever(case.query, case.k, sources=None)
            cur = keyword_retriever(case.query, case.k, sources=cust)
            target = case.relevant_docs[0]

            base_rank = base.index(target) + 1 if target in base else None
            cur_rank = cur.index(target) + 1 if target in cur else None

            assert cur_rank is not None, f"{case.case_id}: 正确答案召不回了"
            assert base_rank is None or cur_rank <= base_rank, (
                f"{case.case_id}: 正确文档排名从 {base_rank} 变差到 {cur_rank}"
            )

    def test_product_collection_metrics_perfect(self):
        """商品集合独立评测：全部命中。"""
        from app.rag.eval.__main__ import (
            PRODUCT_DATASET,
            _collection_sources,
            keyword_retriever,
        )
        from app.rag.eval.dataset_loader import DatasetLoader
        from app.rag.eval.retrieval_evaluator import RetrievalEvaluator

        dataset = DatasetLoader().load(PRODUCT_DATASET)
        report = RetrievalEvaluator(
            lambda q, k: keyword_retriever(
                q, k, sources=_collection_sources("product_knowledge")
            )
        ).evaluate(dataset)

        assert report.hit_at_k == 1.0
        assert report.mrr == 1.0
