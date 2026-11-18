"""Agent 执行检查点（Checkpoint）。

第三阶段目标（任务书 5.3）：对有副作用的工具和耗时较长的任务，
保存必要的执行检查点，记录已完成的步骤，避免重复执行已成功的操作，
支持从可恢复的步骤继续执行。

不引入复杂的工作流引擎。检查点粒度 = 一次工具调用完成。

检查点内容：
- task_id / step_id
- tool_call_id / tool_name / 参数指纹（sha1，不存原文，避免重复存储敏感数据）
- 结果摘要（截断 + 脱敏）
- 完成时间

恢复时：Agent 重放到该检查点之前，先把已完成的工具结果重新注入 memory，
再继续执行。这样即便 LLM 重新决策了同一个工具，也不会重复产生副作用。
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any

from app.agent.trace import redact_text, summarize_text


def args_fingerprint(tool_name: str, args: dict[str, Any]) -> str:
    """工具 + 参数的稳定指纹，用于识别"同一个操作"。"""
    try:
        payload = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        payload = str(args)
    return hashlib.sha1(f"{tool_name}:{payload}".encode("utf-8")).hexdigest()[:16]


@dataclass
class Checkpoint:
    """一次已完成工具调用的检查点。"""

    task_id: str
    step_id: str
    tool_call_id: str
    tool_name: str
    fingerprint: str
    args_summary: str = ""
    result_summary: str = ""
    result_text: str = ""       # 完整结果（用于恢复时重新注入 memory）
    elapsed_ms: float = 0.0
    completed_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "step_id": self.step_id,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "fingerprint": self.fingerprint,
            "args_summary": self.args_summary,
            "result_summary": self.result_summary,
            "elapsed_ms": self.elapsed_ms,
            "completed_at": self.completed_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Checkpoint":
        return cls(
            task_id=data.get("task_id", ""),
            step_id=data.get("step_id", ""),
            tool_call_id=data.get("tool_call_id", ""),
            tool_name=data.get("tool_name", ""),
            fingerprint=data.get("fingerprint", ""),
            args_summary=data.get("args_summary", ""),
            result_summary=data.get("result_summary", ""),
            result_text=data.get("result_text", ""),
            elapsed_ms=float(data.get("elapsed_ms", 0.0)),
            completed_at=float(data.get("completed_at", time.time())),
        )


class CheckpointStore:
    """检查点存储抽象。

    默认实现 `InMemoryCheckpointStore`（进程内）。
    生产多副本部署时可换 MySQL/Redis 实现（第四阶段前不动）。
    """

    def __init__(self) -> None:
        self._data: dict[str, list[Checkpoint]] = {}

    def save(self, checkpoint: Checkpoint) -> None:
        self._data.setdefault(checkpoint.task_id, []).append(checkpoint)

    def load(self, task_id: str) -> list[Checkpoint]:
        return list(self._data.get(task_id, []))

    def find(self, task_id: str, fingerprint: str) -> Checkpoint | None:
        for checkpoint in reversed(self._data.get(task_id, [])):
            if checkpoint.fingerprint == fingerprint:
                return checkpoint
        return None

    def completed_tool_names(self, task_id: str) -> list[str]:
        return [c.tool_name for c in self._data.get(task_id, [])]

    def clear(self, task_id: str) -> None:
        self._data.pop(task_id, None)


# 全局默认实例
checkpoint_store = CheckpointStore()
