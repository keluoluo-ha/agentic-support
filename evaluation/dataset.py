"""评测数据集的加载与保存。

数据集版本固定 —— 优化前后要能对照回归，所以数据集内容变了必须 bump
`DATASET_VERSION`。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Sequence

from evaluation.models import EvalCase

DATASET_PATH = Path(__file__).parent / "agent_eval_dataset.json"

# 数据集版本（内容变更时必须 bump，否则前后报告不可比）
#
# v2.0.0 —— 2026-12 客服化改造：
#   情感陪伴/恋爱咨询用例整体替换为客服用例（25 条），
#   并引入 hard_fail_conditions（硬失败条件）。
DATASET_VERSION = "v2.0.0"


def load_dataset(path: str | Path | None = None) -> list[EvalCase]:
    """加载评测数据集。"""
    target = Path(path) if path else DATASET_PATH
    raw = json.loads(target.read_text(encoding="utf-8"))
    return [EvalCase(**item) for item in raw]


def save_dataset(cases: Sequence[EvalCase], path: str | Path | None = None) -> Path:
    """保存评测数据集。"""
    target = Path(path) if path else DATASET_PATH
    payload = [case.model_dump() for case in cases]
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target
