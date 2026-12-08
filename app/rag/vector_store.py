"""PGVector 向量库封装。

阶段 3.5 改造说明
------------------
- 集合名改为引用 `app.rag.indexer.COLLECTION_NAME`（索引端与读取端共用一份
  定义，杜绝两边写错集合名导致"写进去了但查不到"）；
- `load_all_markdown()` 改为走 `KnowledgeIndexer.load_documents()` ——
  原来这里**只写了 keywords，没写 category**，而检索端的 category 过滤、
  编排层的分类规划、评测的 CategoryAcc@1 全都依赖这个元数据；
- 索引入口从本模块迁到 `app.rag.indexer`（`python -m app.rag.indexer`），
  本模块保留 `load_all_markdown` / `save_to_pgvector` / `get_vector_store`
  三个函数作为兼容入口。
"""
import sys
from pathlib import Path

root_path = Path(__file__).parent.parent.parent
sys.path.append(str(root_path))

from typing import List

import dashscope
from langchain_community.document_loaders import TextLoader
from langchain.embeddings.base import Embeddings
from langchain_postgres import PGVector

from app.config import DASHSCOPE_API_KEY, PG_CONN_STR
from app.rag.indexer import COLLECTION_NAME
from app.rag.keyword_enricher import MyKeywordEnricher
from app.rag.token_text_splitter import MyTokenTextSplitter


# 初始化 DashScope Embedding（输出 1536 维向量）
class DashScopeEmbedding(Embeddings):
    def __init__(self):
        dashscope.api_key = DASHSCOPE_API_KEY
        # 通义文本向量化模型，输出固定 1536 维
        self.model_name = "text-embedding-v2"

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        all_embeddings = []
        # 每批最多 10 条，符合 DashScope 限制
        batch_size = 10
        for i in range(0, len(texts), batch_size):
            batch_texts = texts[i:i + batch_size]
            resp = dashscope.TextEmbedding.call(
                model=self.model_name,
                input=batch_texts,
            )
            # 欠费/参数错误时 dashscope 返回 status_code != 200 且 output 为 None，
            # 直接 resp.output["embeddings"] 会抛
            # "TypeError: 'NoneType' object is not subscriptable" —— 错误信息完全误导
            # （看起来像代码 bug，实际是账号欠费或参数问题）。这里显式检查并抛可读错误。
            if getattr(resp, "status_code", 200) != 200 or resp.output is None:
                raise RuntimeError(
                    f"DashScope Embedding 调用失败: status={getattr(resp, 'status_code', None)} "
                    f"code={getattr(resp, 'code', None)} "
                    f"message={getattr(resp, 'message', None)}"
                )
            batch_embeds = [item["embedding"] for item in resp.output["embeddings"]]
            all_embeddings.extend(batch_embeds)
        return all_embeddings

    def embed_query(self, text: str) -> List[float]:
        return self.embed_documents([text])[0]


DOC_DIR = Path(__file__).parent / "docs"
MD_SUFIX = "*.md"

text_splitter = MyTokenTextSplitter(chunk_size=400, chunk_overlap=60)
keyword_enricher = MyKeywordEnricher()


def load_all_markdown():
    """加载并切分全部知识文档（含 category/source/section 元数据）。

    阶段 3.5：改为走 `KnowledgeIndexer.load_documents()`。
    """
    from app.rag.indexer import KnowledgeIndexer

    docs = KnowledgeIndexer().load_documents()
    print(f"总共加载并切割完成 {len(docs)} 段文本")
    return docs


def save_to_pgvector(docs, recreate=True):
    """把文档写入向量库。

    `recreate` 默认 True（保持原行为）—— 但**生产环境请用**
    `python -m app.rag.indexer`（默认不预删除），
    因为预删除意味着"索引失败 = 知识库清空"。
    """
    embeddings = DashScopeEmbedding()

    vector_store = PGVector(
        connection=PG_CONN_STR,
        collection_name=COLLECTION_NAME,  # 与检索端共用常量
        embeddings=embeddings,
        pre_delete_collection=recreate,
    )
    vector_store.add_documents(docs)
    print("全部文档向量存入PGVector完成！")
    return vector_store


def get_vector_store():
    """返回只读的 PGVector 对象，不触发重索引。"""
    return PGVector(
        embeddings=DashScopeEmbedding(),
        connection=PG_CONN_STR,
        collection_name=COLLECTION_NAME,
        pre_delete_collection=False,  # 关键：不要删库！
    )


def get_product_vector_store():
    """返回商品知识集合（`product_knowledge`）的只读 PGVector 对象。

    阶段 8：商品说明文档拆成了独立集合。**同样不预删除** ——
    与客服集合一样的理由：预删除意味着"索引失败 = 知识库清空"。

    注意这里的集合名**必须**与索引端一致 ——
    两边写错集合名会导致"写进去了但查不到"。
    索引端用的是 `app.rag.indexer.PRODUCT_COLLECTION_NAME`。
    """
    from app.rag.indexer import PRODUCT_COLLECTION_NAME

    return PGVector(
        embeddings=DashScopeEmbedding(),
        connection=PG_CONN_STR,
        collection_name=PRODUCT_COLLECTION_NAME,
        pre_delete_collection=False,  # 关键：不要删库！
    )
