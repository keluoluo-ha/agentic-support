"""阶段 8 验收：拆分商品知识集合后，客服知识库的检索质量**不低于基线**。

为什么要专门写这个脚本
----------------------
拆分后客服集合少了 `product_specs.md`（它是阶段 8 新建的，拆分前不存在）。
直觉上"少了一个文件，检索质量不可能变差"。

但**直觉不是验收**。真正要防的是实现出错：

- 索引端的集合过滤写错了（比如把 `pricing_plan.md` 也误伤）；
- 客服用例的正确答案被挪到了别的集合；
- 拆分后某些用例的正确答案**召不回了**。

所以这里的做法是：**拿拆分前的检索结果当基线**，逐用例比对。

三个维度
--------
1. **指标不低于基线** —— Hit@k / MRR / Recall@k 每一项都要 >= 基线；
2. **逐用例不退化** —— 每个用例的 hit_at_k 不低于基线；
3. **正确答案排名不变差** —— 正确文档在客服集合里的排名
   **不高于**它在基线（未拆分）里的排名。

为什么第 3 条不是"召回集合必须是基线的超集"
--------------------------------------------
第一版脚本写的是"拆分后召回的文件集合 ⊇ 基线召回的集合"，跑出来**不通过**：
`api-401` 用例基线第 3 位是 `product_specs.md`，拆分后变成了
`account_security.md`，少了 `product_specs.md`。

追下去发现是**不变量本身写错了**，不是实现有问题：

- 基线（未拆分）里混着商品文档 —— `product_specs.md` 是阶段 8 新建的，
  拆分前它和客服文档在同一个集合里，靠关键词巧合挤进了 `api-401`
  的第 3 位。而它讲的是**耳机和投影仪**，与 401 鉴权**毫无关系**；
- 拆分后客服集合第 3 位是 `account_security.md`（账号安全）——
  与 401 鉴权**更相关**；
- 两种情况下正确答案 `technical_support.md` **都排第 1 位**。

所以真正该保证的是"**正确答案的排名不能变差**"，
而不是"召回的文件集合不能少"—— 后者会把
"把不相关文档挤出集合"误判成退化。

这个例子恰好说明了拆分**为什么要做**：商品文档混在客服集合里，
就是会在无关问题里挤占名额。
"""
from __future__ import annotations

import sys
from pathlib import Path

from app.rag.eval.__main__ import (
    COLLECTION_DATASETS,
    DEFAULT_DATASET,
    _collection_sources,
    keyword_retriever,
)
from app.rag.eval.dataset_loader import DatasetLoader
from app.rag.eval.retrieval_evaluator import RetrievalEvaluator


def _all_docs_retriever(query: str, k: int) -> list[str]:
    """拆分前的检索器：检索**所有**文档（含 product_specs.md）。"""
    return keyword_retriever(query, k, sources=None)


def _collection_retriever(collection: str):
    sources = _collection_sources(collection)

    def _retrieve(query: str, k: int) -> list[str]:
        return keyword_retriever(query, k, sources=sources)

    return _retrieve


def _rank_of(docs: list[str], target: str) -> int | None:
    """目标文档在列表里的排名（1 起）。不在则 None。"""
    return docs.index(target) + 1 if target in docs else None


def main() -> int:
    print("=" * 70)
    print("Stage 8 acceptance: customer KB retrieval vs pre-split baseline")
    print("=" * 70)

    dataset = DatasetLoader().load(DEFAULT_DATASET)

    baseline = RetrievalEvaluator(_all_docs_retriever).evaluate(dataset)
    current = RetrievalEvaluator(_collection_retriever("rag_knowledge")).evaluate(dataset)

    print("\nBaseline (pre-split, searches ALL docs incl. product docs):")
    print(f"  Hit@k={baseline.hit_at_k:.4f} MRR={baseline.mrr:.4f} "
          f"Recall@k={baseline.recall_at_k:.4f}")
    print("\nCurrent (post-split, only rag_knowledge collection):")
    print(f"  Hit@k={current.hit_at_k:.4f} MRR={current.mrr:.4f} "
          f"Recall@k={current.recall_at_k:.4f}")

    ok = True

    # (1) metrics not below baseline
    print("\n--- (1) metric comparison ---")
    for metric in ("hit_at_k", "mrr", "recall_at_k"):
        base = getattr(baseline, metric)
        cur = getattr(current, metric)
        passed = cur >= base - 1e-9
        ok = ok and passed
        print(f"  {metric:14s} {cur:.4f} vs baseline {base:.4f}  "
              f"{'OK' if passed else '**REGRESSED**'}")

    # (2) per-case hit not degraded
    print("\n--- (2) per-case hit@k ---")
    base_by_id = {c.case_id: c for c in baseline.cases}
    for case in current.cases:
        base = base_by_id[case.case_id]
        passed = case.hit_at_k >= base.hit_at_k - 1e-9
        ok = ok and passed
        print(f"  {case.case_id:20s} Hit@k {case.hit_at_k:.0f} vs {base.hit_at_k:.0f}  "
              f"{'OK' if passed else '**REGRESSED**'}")

    # (3) correct doc's rank must not get worse
    print("\n--- (3) rank of correct doc (must not get worse) ---")
    case_docs = {
        c.case_id: c.relevant_docs[0]
        for c in dataset.cases
    }
    for case in current.cases:
        target = case_docs[case.case_id]
        base_docs = list(base_by_id[case.case_id].retrieved_docs)
        base_rank = _rank_of(base_docs, target)
        cur_rank = _rank_of(list(case.retrieved_docs), target)
        passed = (
            cur_rank is not None
            and (base_rank is None or cur_rank <= base_rank)
        )
        ok = ok and passed
        print(f"  {case.case_id:20s} {target:24s} rank {cur_rank} "
              f"(baseline {base_rank})  {'OK' if passed else '**REGRESSED**'}")

    # (4) multi-collection union still retrieves everything
    print("\n--- (4) union of both collections keeps all baseline hits ---")
    prod_sources = _collection_sources("product_knowledge")
    cust_sources = _collection_sources("rag_knowledge")
    for dataset_case in dataset.cases:
        base_case = base_by_id[dataset_case.case_id]
        base_docs = list(base_case.retrieved_docs)
        cust_docs = keyword_retriever(dataset_case.query, dataset_case.k, sources=cust_sources)
        prod_docs = keyword_retriever(dataset_case.query, dataset_case.k, sources=prod_sources)
        union = list(dict.fromkeys(cust_docs + prod_docs))
        lost = set(base_docs) - set(union)
        passed = not lost
        ok = ok and passed
        print(f"  {dataset_case.case_id:20s} union={union}  "
              f"{'OK' if passed else f'**LOST {lost}**'}")

    # (5) product collection standalone eval
    print("\n--- (5) product knowledge collection standalone eval ---")
    product_dataset = DatasetLoader().load(COLLECTION_DATASETS["product_knowledge"][0])
    product_report = RetrievalEvaluator(
        _collection_retriever("product_knowledge")
    ).evaluate(product_dataset)
    print(f"  cases: {product_report.case_count}")
    print(f"  Hit@k={product_report.hit_at_k:.4f} MRR={product_report.mrr:.4f} "
          f"Recall@k={product_report.recall_at_k:.4f}")
    for case in product_report.cases:
        print(f"    {case.case_id:28s} Hit@k={case.hit_at_k:.0f} "
              f"RR={case.reciprocal_rank:.4f} -> {list(case.retrieved_docs)}")

    print("\n" + "=" * 70)
    if ok:
        print("RESULT: customer KB retrieval is NOT WORSE than pre-split baseline -- PASS")
    else:
        print("RESULT: **some metric is below baseline** -- FAIL")
    print("=" * 70)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
