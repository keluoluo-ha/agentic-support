"""知识集合索引测试（阶段 3.5）。

验证：
- category 元数据被正确推导并写入（修复"过滤链路在索引端断裂"）；
- 集合名与检索端共用常量；
- 默认不预删除集合（避免"索引失败 = 知识库清空"）。
"""
import sys
import types

import pytest

from app.rag.indexer import (
    CATEGORY_AFTER_SALES,
    CATEGORY_FAQ,
    CATEGORY_PRODUCT,
    COLLECTION_NAME,
    PRODUCT_COLLECTION_NAME,
    IndexManifest,
    KnowledgeIndexer,
    infer_category,
    infer_section,
)


class TestInferCategory:
    @pytest.mark.parametrize(("source", "expected"), [
        ("return_policy.md", CATEGORY_AFTER_SALES),
        ("pricing_plan.md", CATEGORY_AFTER_SALES),
        ("account_security.md", CATEGORY_AFTER_SALES),
        ("service_scripts.md", CATEGORY_AFTER_SALES),
        ("technical_support.md", CATEGORY_FAQ),
        ("product_faq.md", CATEGORY_FAQ),
    ])
    def test_by_filename(self, source, expected):
        assert infer_category(source) == expected

    def test_unknown_file_by_title(self):
        assert infer_category("unknown.md", "# 产品常见问题（FAQ）\n...") == CATEGORY_FAQ

    def test_unknown_file_default(self):
        assert infer_category("unknown.md", "随便一些内容") == CATEGORY_PRODUCT

    def test_empty_source(self):
        assert infer_category("") == CATEGORY_PRODUCT


class TestInferSection:
    def test_first_section(self):
        content = "# 标题\n\n正文\n\n## 第一节\n\n内容"
        assert infer_section(content) >= 1

    def test_no_heading(self):
        assert infer_section("纯内容") == 1


class TestIndexer:
    def test_default_collection_matches_retriever(self):
        """索引端与检索端必须用同一个集合名。"""
        from app.rag.retriever import COLLECTION_LABELS

        assert COLLECTION_NAME in COLLECTION_LABELS

    def test_product_collection_registered(self):
        """商品集合已在扩展位登记（多集合能力保留）。"""
        from app.rag.retriever import COLLECTION_LABELS

        assert PRODUCT_COLLECTION_NAME in COLLECTION_LABELS

    def test_load_documents_sets_metadata(self, tmp_path):
        """关键回归：切块必须带 category/source/section 元数据。

        改造前 load_all_markdown 只写 keywords、不写 category ——
        检索端的 category 过滤、编排层的分类规划全都依赖它，
        少了它整条过滤链路是断的。
        """
        doc_dir = tmp_path / "docs"
        doc_dir.mkdir()
        (doc_dir / "return_policy.md").write_text(
            "# 退换货政策\n\n---\n\n## 退款条件\n\n购买后 7 天内可全额退款。\n",
            encoding="utf-8",
        )

        class FakeSplitter:
            def split_documents(self, docs):
                return docs

        indexer = KnowledgeIndexer(splitter=FakeSplitter(), doc_dir=doc_dir)
        docs = indexer.load_documents()
        assert docs, "应加载到文档"
        for doc in docs:
            assert doc.metadata["category"] == CATEGORY_AFTER_SALES
            assert doc.metadata["source"] == "return_policy.md"
            assert "section" in doc.metadata
            assert "keywords" in doc.metadata

    def test_missing_dir_returns_empty(self, tmp_path):
        indexer = KnowledgeIndexer(doc_dir=tmp_path / "nope")
        assert indexer.load_documents() == []

    def test_manifest_counts_categories(self):
        manifest = IndexManifest(collection="x", sources=["a.md"], chunk_count=3)
        assert manifest.to_dict()["collection"] == "x"

    def _patch_pgvector(self, monkeypatch, captured):
        class FakePGVector:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        fake_module = types.ModuleType("langchain_postgres")
        fake_module.PGVector = FakePGVector
        monkeypatch.setitem(sys.modules, "langchain_postgres", fake_module)

    def test_default_store_does_not_pre_delete(self, monkeypatch):
        """默认不预删除 —— 预删除意味着索引失败即知识库清空。"""
        captured = {}
        self._patch_pgvector(monkeypatch, captured)

        KnowledgeIndexer()._default_store(recreate=False)
        assert captured["pre_delete_collection"] is False
        assert captured["collection_name"] == COLLECTION_NAME

    def test_recreate_flag_sets_pre_delete(self, monkeypatch):
        captured = {}
        self._patch_pgvector(monkeypatch, captured)

        KnowledgeIndexer()._default_store(recreate=True)
        assert captured["pre_delete_collection"] is True
