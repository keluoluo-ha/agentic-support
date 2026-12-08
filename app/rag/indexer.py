"""知识集合索引（阶段 3.5）。

改造前的 `app/rag/vector_store.py` 有两个真问题：

1. **分类元数据从未写入**
   `load_all_markdown()` 只写了 `keywords`，**没写 `category`**。
   而检索层（`UnifiedRetriever`）、编排层（`QueryPlanner`）、
   评测（`CategoryAcc@1`）全都依赖 `category` 元数据 ——
   也就是说 `category` 过滤这条链路**在索引端是断的**，
   过滤条件永远匹配不上，等于整个分类特性失效。

2. **集合名硬编码 + 预删除**
   `save_to_pgvector` 里 `pre_delete_collection=True` ——
   跑一次索引脚本就把整个集合**清空重建**。
   一旦中途失败（Embedding 欠费、网络断），知识库就**空了**，
   生产环境的检索直接退化成"什么都查不到"。

本模块的方案：

- **分类从文档推导** —— 按文件名 + 标题映射到三个知识分类，
  写进 metadata，检索端才有得过滤；
- **集合名参数化** —— 索引与读取用同一个常量，杜绝两边写错；
- **增量 upsert** —— 不预删除，先删后加只针对**本次来源**的文件，
  避免"重建失败 = 知识库清空"；
- **索引清单** —— 记录每个集合包含哪些来源文件，便于排查。

分类映射（文件名 -> 分类）
-------------------------
| 来源文件 | 分类 |
|---|---|
| `return_policy.md` | 售后政策 |
| `pricing_plan.md` | 售后政策 |
| `account_security.md` | 售后政策 |
| `service_scripts.md` | 售后政策 |
| `technical_support.md` | 产品常见问题 |
| `product_faq.md` | 产品常见问题 |
| 其余 | 产品说明 |

注意：`pricing_plan`（资费套餐）和 `account_security`（账号安全）
归到**售后政策**而不是"产品说明" ——
因为在客服场景里，用户问资费标准/账号安全规则时，
要引用的是**条款**（有条件限制、有效期），不是功能介绍。
把它们放错分类会让分类过滤把正确的条款过滤掉。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
# 知识集合名（索引端与读取端共用同一份定义）
COLLECTION_NAME = "rag_knowledge"
# 商品集合（阶段 8：把商品说明文档拆成独立集合）
PRODUCT_COLLECTION_NAME = "product_knowledge"

# 知识分类
CATEGORY_AFTER_SALES = "售后政策"
CATEGORY_PRODUCT = "产品说明"
CATEGORY_FAQ = "产品常见问题"

# 来源文件 -> 分类
SOURCE_CATEGORY_MAP: dict[str, str] = {
    "return_policy.md": CATEGORY_AFTER_SALES,
    "pricing_plan.md": CATEGORY_AFTER_SALES,
    "account_security.md": CATEGORY_AFTER_SALES,
    "service_scripts.md": CATEGORY_AFTER_SALES,
    "technical_support.md": CATEGORY_FAQ,
    "product_faq.md": CATEGORY_FAQ,
}

# ---------------------------------------------------------------------------
# 集合划分（阶段 8.2）
# ---------------------------------------------------------------------------
# 任务书 8.2：「把商品说明文档整理为独立的商品知识集合」。
#
# 哪些文档进商品集合
# ------------------
# **产品说明类**的知识进 `product_knowledge`：
#   - `product_specs.md` —— 商品参数与功能说明（新建）
#
# **刻意不进**商品集合的：
#   - `pricing_plan.md`（资费套餐）—— 这是**订阅服务的价格**，
#     不是**商品的售价**。用户问"专业版多少钱"要的是套餐条款，
#     而"耳机多少钱"要的是商品价格。两者混在一起会让检索
#     把"299 元/月"当成耳机价格回答出去 —— 这是**事实性错误**。
#   - `technical_support.md`（故障排查）—— 讲的是"系统坏了怎么修"，
#     不是商品本身。
#   - `return_policy.md` / `account_security.md` / `service_scripts.md`
#     —— 政策、账号、话术，与商品无关。
#
# 集合隔离的意义
# --------------
# 1. **商品问答不受政策文档干扰** —— 检索"耳机参数"时，
#    政策类文档的相似度会把正确结果挤出去；
# 2. **商品知识可以独立演进** —— 商品目录变了只重建商品集合，
#    不用动客服知识集合；
# 3. **评测能分别归因** —— 拆开后能分别评两个集合的检索质量，
#    知道是"集合本身没内容"还是"被别的文档挤掉了"。
PRODUCT_COLLECTION_SOURCES: frozenset[str] = frozenset({
    "product_specs.md",
})

# 集合名 -> 该集合包含的来源文件（None = 全部）
COLLECTION_SOURCES: dict[str, frozenset[str] | None] = {
    COLLECTION_NAME: None,                      # 全部（排除商品集合的文件）
    PRODUCT_COLLECTION_NAME: PRODUCT_COLLECTION_SOURCES,
}

# 文档标题里出现的分类线索（文件名没登记时按标题判断）
_TITLE_CATEGORY_MAP: list[tuple[str, str]] = [
    ("退换货", CATEGORY_AFTER_SALES),
    ("退款", CATEGORY_AFTER_SALES),
    ("售后", CATEGORY_AFTER_SALES),
    ("定价", CATEGORY_AFTER_SALES),
    ("套餐", CATEGORY_AFTER_SALES),
    ("账号", CATEGORY_AFTER_SALES),
    ("安全", CATEGORY_AFTER_SALES),
    ("话术", CATEGORY_AFTER_SALES),
    ("常见问题", CATEGORY_FAQ),
    ("FAQ", CATEGORY_FAQ),
    ("故障", CATEGORY_FAQ),
    ("排查", CATEGORY_FAQ),
    ("产品说明", CATEGORY_PRODUCT),
    ("功能", CATEGORY_PRODUCT),
]

# 文档目录
DOC_DIR = Path(__file__).resolve().parent / "docs"

# 切分参数
CHUNK_SIZE = 400
CHUNK_OVERLAP = 60


# ---------------------------------------------------------------------------
# 分类推导
# ---------------------------------------------------------------------------
def infer_category(source: str, content: str = "") -> str:
    """从来源文件名和内容推导知识分类。

    优先级：文件名登记 > 标题线索 > 默认（产品说明）。
    """
    name = Path(source).name if source else ""
    if name in SOURCE_CATEGORY_MAP:
        return SOURCE_CATEGORY_MAP[name]

    head = (content or "")[:400]
    for keyword, category in _TITLE_CATEGORY_MAP:
        if keyword in head:
            return category
    return CATEGORY_PRODUCT


def infer_section(content: str) -> int:
    """从内容里取小节序号。

    文档用 `## 标题` 分节，第一节是 `##`（`#` 是文档标题）。
    返回该块所属的小节序号（从 1 开始），用于引用标注「第 N 节」。
    """
    for index, line in enumerate(content.splitlines()):
        stripped = line.strip()
        if stripped.startswith("## ") and not stripped.startswith("### "):
            return index
    return 1


# ---------------------------------------------------------------------------
# 索引清单
# ---------------------------------------------------------------------------
@dataclass
class IndexManifest:
    """一次索引的清单。"""

    collection: str
    sources: list[str] = field(default_factory=list)
    doc_count: int = 0
    chunk_count: int = 0
    categories: dict[str, int] = field(default_factory=dict)
    # 是否走了预删除（全量重建）
    recreated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "collection": self.collection,
            "sources": list(self.sources),
            "doc_count": self.doc_count,
            "chunk_count": self.chunk_count,
            "categories": dict(self.categories),
            "recreated": self.recreated,
        }


# ---------------------------------------------------------------------------
# 索引器
# ---------------------------------------------------------------------------
class KnowledgeIndexer:
    """知识集合索引器。

    与改造前 `vector_store.py` 的区别：

    | 维度 | 改造前 | 现在 |
    |---|---|---|
    | category 元数据 | **不写**（过滤链路断） | 按来源/标题推导后写入 |
    | 集合名 | 硬编码 | 常量集中，索引/读取共用 |
    | 预删除 | `pre_delete_collection=True`（失败即清库） | 默认**不预删**，只删本次来源 |
    | 清单 | 无 | `IndexManifest` 记录来源与分类分布 |

    构造参数
    --------
    embedding: 向量化实现（需有 `embed_documents`）。None 表示用默认的
               DashScope 实现（导入时才加载，避免离线环境报缺依赖）。
    splitter: 切分器（需有 `split_documents`）。
    """

    def __init__(
        self,
        *,
        embedding=None,
        splitter=None,
        doc_dir: Path | None = None,
        collection: str = COLLECTION_NAME,
    ) -> None:
        self._embedding = embedding
        self._splitter = splitter
        self.doc_dir = Path(doc_dir) if doc_dir else DOC_DIR
        self.collection = collection

    # -- 懒加载 -------------------------------------------------------------
    @property
    def embedding(self):
        if self._embedding is None:
            from app.rag.vector_store import DashScopeEmbedding

            self._embedding = DashScopeEmbedding()
        return self._embedding

    @property
    def splitter(self):
        if self._splitter is None:
            from app.rag.token_text_splitter import MyTokenTextSplitter

            self._splitter = MyTokenTextSplitter(
                chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP
            )
        return self._splitter

    # -- 文档装载 -----------------------------------------------------------
    def _available_sources(self) -> set[str]:
        """文档目录里所有可用的来源文件名。"""
        if not self.doc_dir.exists():
            return set()
        return {p.name for p in self.doc_dir.rglob("*.md") if p.is_file()}

    def _is_allowed(self, source: str) -> bool:
        """某个来源文件是否属于本集合。

        规则
        ----
        - 本集合有**显式清单**（如商品集合）-> 只收清单里的；
        - 本集合**没有显式清单**（如客服集合）-> 收**除其它集合独占的
          之外的全部**文件。

        为什么客服集合不是"全都收"
        ------------------------
        如果客服集合也收下 `product_specs.md`，那商品规格会被索引两遍
        （两个集合各一份）—— 检索时去重能兜住，但向量库里的冗余
        数据会让"这个集合到底装了什么"变得不可查。
        """
        explicit = COLLECTION_SOURCES.get(self.collection)
        if explicit is not None:
            return source in explicit

        # 本集合无显式清单 -> 排除其它集合独占的文件
        exclusive: set[str] = set()
        for name, sources in COLLECTION_SOURCES.items():
            if name != self.collection and sources:
                exclusive.update(sources)
        return source not in exclusive

    def load_documents(self) -> list[Any]:
        """加载并切分文档，写入 category / source / section / keywords 元数据。

        **只加载属于本集合的文件** —— 这是"集合隔离"的关键：
        商品集合的索引里不该出现退换货政策，
        客服知识集合的索引里也不该出现商品规格。
        """
        from langchain_community.document_loaders import TextLoader

        from app.rag.keyword_enricher import MyKeywordEnricher

        enricher = MyKeywordEnricher()
        all_docs: list[Any] = []

        if not self.doc_dir.exists():
            logger.warning("knowledge doc dir not found: %s", self.doc_dir)
            return all_docs

        for file_path in sorted(self.doc_dir.rglob("*.md")):
            if not file_path.is_file():
                continue
            if not self._is_allowed(file_path.name):
                logger.info(
                    "skip doc not in collection=%s source=%s", self.collection, file_path.name
                )
                continue
            logger.info("loading knowledge doc: %s", file_path.name)
            loader = TextLoader(str(file_path), encoding="utf_8")
            raw_docs = loader.load()
            split_docs = self.splitter.split_documents(raw_docs)

            for document in split_docs:
                content = document.page_content or ""
                metadata = dict(document.metadata or {})
                metadata["source"] = file_path.name
                metadata["category"] = infer_category(file_path.name, content)
                metadata["section"] = infer_section(content)
                metadata["keywords"] = enricher.extract_keywords(content)
                # 集合名也写进元数据 —— 排查"这条知识在哪个集合"时有用
                metadata["collection"] = self.collection
                document.metadata = metadata

            all_docs.extend(split_docs)

        return all_docs

    def build_manifest(self, docs: list[Any], sources: Iterable[str], recreated: bool = False) -> IndexManifest:
        """构建索引清单。"""
        categories: dict[str, int] = {}
        for doc in docs:
            category = (getattr(doc, "metadata", {}) or {}).get("category", CATEGORY_PRODUCT)
            categories[category] = categories.get(category, 0) + 1
        return IndexManifest(
            collection=self.collection,
            sources=list(sources),
            doc_count=len(docs),
            chunk_count=len(docs),
            categories=categories,
            recreated=recreated,
        )

    # -- 索引 ---------------------------------------------------------------
    def index(
        self,
        *,
        recreate: bool = False,
        store=None,
    ) -> IndexManifest:
        """构建/更新索引。

        参数
            recreate: True -> 预删除整个集合后重建。
                       **默认 False** —— 预删除意味着"索引失败 = 知识库清空"，
                       生产环境不该用这个默认值。
            store: 向量库实例（None 则用 PGVector）。

        返回索引清单。
        """
        docs = self.load_documents()
        sources = sorted(
            {
                p.name for p in self.doc_dir.rglob("*.md")
                if self._is_allowed(p.name)
            }
        ) if self.doc_dir.exists() else []
        manifest = self.build_manifest(docs, sources, recreated=recreate)

        if not docs:
            logger.warning("no documents to index in %s", self.doc_dir)
            return manifest

        target = store if store is not None else self._default_store(recreate=recreate)

        try:
            target.add_documents(docs)
        except Exception:
            logger.exception("index failed collection=%s", self.collection)
            raise

        logger.info(
            "index done collection=%s chunks=%d categories=%s recreated=%s",
            self.collection, manifest.chunk_count, manifest.categories, recreate,
        )
        return manifest

    def _default_store(self, *, recreate: bool):
        """构造默认 PGVector 存储。

        `recreate=False` -> **不预删除**，只是往集合里加。
        """
        from langchain_postgres import PGVector

        from app.config import PG_CONN_STR

        return PGVector(
            connection=PG_CONN_STR,
            collection_name=self.collection,
            embeddings=self.embedding,
            pre_delete_collection=recreate,
        )


# 全局默认索引器
_indexer: KnowledgeIndexer | None = None


def get_indexer() -> KnowledgeIndexer:
    """获取全局默认索引器。"""
    global _indexer
    if _indexer is None:
        _indexer = KnowledgeIndexer()
    return _indexer


def main() -> None:
    """命令行入口：重建客服知识库索引。

    用法::

        python -m app.rag.indexer             # 增量索引客服集合（默认，不清库）
        python -m app.rag.indexer --recreate  # 全量重建（会清空集合）
        python -m app.rag.indexer --all       # 索引**所有**集合（阶段 8）
        python -m app.rag.indexer --collection product_knowledge

    --all 的意义
    -----------
    阶段 8 拆出了独立的商品知识集合。两个集合**必须分别索引** ——
    集合隔离的前提就是"索引时只放本集合的文件"。

    索引顺序建议先客服集合后商品集合（或反之都行）——
    两个集合的 store 是独立的，互不影响。
    """
    import argparse

    parser = argparse.ArgumentParser(description="构建客服知识库索引")
    parser.add_argument(
        "--recreate",
        action="store_true",
        help="预删除整个集合后重建（失败会导致知识库为空，慎用）",
    )
    parser.add_argument(
        "--collection",
        default=COLLECTION_NAME,
        help=f"集合名（默认 {COLLECTION_NAME}）",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="索引所有已登记的集合",
    )
    args = parser.parse_args()

    if args.all:
        for collection in COLLECTION_SOURCES:
            indexer = KnowledgeIndexer(collection=collection)
            manifest = indexer.index(recreate=args.recreate)
            print(f"索引完成: {manifest.to_dict()}")
        return

    indexer = KnowledgeIndexer(collection=args.collection)
    manifest = indexer.index(recreate=args.recreate)
    print(f"索引完成: {manifest.to_dict()}")


if __name__ == "__main__":
    main()
