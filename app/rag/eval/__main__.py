"""离线 RAG 检索评测的命令行入口（阶段 8：支持按集合分别评测）。

阶段 8 之前，这个入口只有一个数据集、一个检索器，输出一个报告。
阶段 8 拆出了独立的商品知识集合（`product_knowledge`），
于是评测必须能回答一个具体问题：

    **拆分之后，客服知识库的检索质量有没有下降？**

验收标准原文：「客服知识库的检索离线评测结果不低于现有集合」。

怎么回答
--------
1. **按集合分别跑** —— 客服集合用客服用例，商品集合用商品用例，
   各自算 Hit@k / MRR / Recall@k；
2. **对比基线** —— 客服集合的指标必须 **>= 拆分前的基线**。

为什么拆分理论上不该降低客服集合的检索质量
------------------------------------------
拆分把 `product_specs.md` 从客服集合里移走了 —— 这个文件在拆分前
**根本不存在**（它是阶段 8 新建的）。所以：

- 拆分前客服集合 = 6 个文件（无商品文档）；
- 拆分后客服集合 = 同样这 6 个文件；
- 两边**内容完全一样** -> 指标必然相同。

那为什么还要专门测？因为"理论上相同"不等于"实际相同" ——
索引端的集合过滤逻辑如果写错了（比如把 `pricing_plan.md` 也误伤了），
指标会掉。**这个测试是为了防实现出错，不是为了证明设计正确。**

新增能力
--------
- `--collection` 只评某个集合（默认两个都评）；
- `--baseline` 对比基线文件，输出"是否达标"的结论；
- 商品集合的用例在 `product_dataset.json`。
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from app.rag.eval.dataset_loader import DatasetLoader
from app.rag.eval.report_writer import ReportWriter
from app.rag.eval.retrieval_evaluator import RetrievalEvaluator

DEFAULT_DATASET = Path(__file__).with_name("default_dataset.json")
PRODUCT_DATASET = Path(__file__).with_name("product_dataset.json")
DEFAULT_REPORT = Path("rag_eval_report.txt")
DOCS_DIR = Path(__file__).resolve().parents[1] / "docs"

# 集合 -> (评测数据集, 该集合包含的来源文件)
COLLECTION_DATASETS: dict[str, tuple[Path, frozenset[str] | None]] = {
    "rag_knowledge": (DEFAULT_DATASET, None),        # None = 除商品集合独占外的全部
    "product_knowledge": (PRODUCT_DATASET, frozenset({"product_specs.md"})),
}


def keyword_retriever(query: str, k: int, *, sources: frozenset[str] | None = None) -> list[str]:
    """关键词检索器（离线用，不依赖向量库）。

    `sources` 限定只在哪些文件里检索 —— 这是"按集合评测"的关键。
    """
    terms = set(re.findall(r"[A-Za-z0-9]{2,}", query.lower()))
    chinese = "".join(re.findall(r"[\u4e00-\u9fff]+", query))
    for size in (2, 3, 4):
        terms.update(chinese[index:index + size] for index in range(max(0, len(chinese) - size + 1)))
    expansions = {
        "退款": "退款 退货", "密码": "密码 忘记密码", "价格": "价格 套餐",
        "未授权": "401 未授权", "耳机": "耳机 降噪 续航", "投影仪": "投影仪 分辨率 亮度",
        "对比": "对比 区别 规格", "参数": "参数 规格 配置",
    }
    for term, expansion in expansions.items():
        if term in query:
            terms.update(re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]+", expansion.lower()))
    scored: list[tuple[int, str]] = []
    for path in sorted(DOCS_DIR.glob("*.md")):
        if sources is not None and path.name not in sources:
            continue
        text = path.read_text(encoding="utf-8").lower()
        score = sum(text.count(term) for term in terms)
        scored.append((score, path.name))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [name for score, name in scored[:k] if score > 0]


def _collection_sources(collection: str) -> frozenset[str] | None:
    """某个集合实际包含哪些来源文件。"""
    from app.rag.indexer import COLLECTION_SOURCES

    explicit = COLLECTION_SOURCES.get(collection)
    if explicit is not None:
        return explicit
    exclusive: set[str] = set()
    for name, sources in COLLECTION_SOURCES.items():
        if name != collection and sources:
            exclusive.update(sources)
    if not exclusive:
        return None
    return frozenset(
        p.name for p in DOCS_DIR.glob("*.md") if p.name not in exclusive
    )


def evaluate_collection(collection: str, dataset_path: Path) -> tuple:
    """评测单个集合。"""
    sources = _collection_sources(collection)
    dataset = DatasetLoader().load(dataset_path)
    retriever = lambda q, k: keyword_retriever(q, k, sources=sources)
    return RetrievalEvaluator(retriever).evaluate(dataset)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run offline RAG retrieval evaluation")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument("--output", default=str(DEFAULT_REPORT))
    parser.add_argument(
        "--collection",
        default=None,
        help="只评某个集合（rag_knowledge / product_knowledge）；默认全部评",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help="基线报告 JSON 路径 —— 给出对比结论（是否不低于基线）",
    )
    args = parser.parse_args()

    collections = (
        [args.collection] if args.collection else list(COLLECTION_DATASETS.keys())
    )

    reports = {}
    for collection in collections:
        dataset_path = Path(args.dataset)
        if args.collection is None and collection in COLLECTION_DATASETS:
            dataset_path = COLLECTION_DATASETS[collection][0]
        report = evaluate_collection(collection, dataset_path)
        reports[collection] = report
        print(ReportWriter().to_text(report))
        print()

    writer = ReportWriter()
    if args.collection:
        report = reports[args.collection]
        text_path = writer.write_text(report, args.output)
        json_path = writer.write_json(report, Path(args.output).with_suffix(".json"))
    else:
        # 多集合：合并成一份报告
        combined = {
            "collections": {
                name: json.loads(writer.to_json(r)) if hasattr(writer, "to_json") else _as_dict(r)
                for name, r in reports.items()
            }
        }
        json_path = Path(args.output).with_suffix(".json")
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(combined, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        text_path = Path(args.output)
        text_path.write_text(
            "\n\n".join(writer.to_text(r) for r in reports.values()), encoding="utf-8"
        )

    # 基线对比
    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        _compare_with_baseline(reports, baseline)

    print(f"report_text={text_path.resolve()}")
    print(f"report_json={json_path.resolve()}")


def _as_dict(report) -> dict:
    from dataclasses import asdict

    return asdict(report)


def _compare_with_baseline(reports: dict, baseline: dict) -> None:
    """对比基线 —— 验收标准「不低于现有集合」。"""
    print("\n=== 基线对比 ===")
    baseline_cases = baseline.get("collections", baseline)
    ok = True
    for name, report in reports.items():
        base = baseline_cases.get(name)
        if base is None:
            print(f"[{name}] 基线无该集合记录 —— 跳过（视为新增）")
            continue
        for metric in ("hit_at_k", "mrr", "recall_at_k"):
            current = getattr(report, metric)
            reference = base.get(metric, 0.0)
            status = "OK" if current >= reference - 1e-9 else "下降"
            if current < reference - 1e-9:
                ok = False
            print(f"[{name}] {metric}: {current:.4f} vs 基线 {reference:.4f} -> {status}")
    print(f"\n结论：{'全部指标不低于基线' if ok else '**存在指标低于基线**'}")


if __name__ == "__main__":
    main()
