"""Skill 加载器：按需加载 instructions.md 并注入上下文。

任务书第六阶段 6.2：
"Skill 加载后能指导后续的 ReAct 执行。"

设计要点：
- **按需加载**：Selector 只读元数据；只有真正选中的 Skill 才读 instructions.md，
  避免把所有 Skill 指令一次性塞进上下文（撑爆 token）。
- **缓存**：同一 Skill 的指令读一次就缓存（开发期改了文件可手动 invalidate）。
- **可组合**：可以加载多个 Skill（如情感陪伴 + 关系咨询），指令按优先级拼接。
- **安全**：instructions.md 只作为"指令文本"注入，不做 eval/exec。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.skills.metadata import SkillMetadata
from app.skills.registry import INSTRUCTIONS_FILENAME, SkillRegistry, get_registry

logger = logging.getLogger(__name__)


@dataclass
class LoadedSkill:
    """一个已加载的 Skill。"""

    name: str
    version: str = "1.0.0"
    instructions: str = ""
    metadata: SkillMetadata | None = None
    tools: list[str] = field(default_factory=list)
    knowledge_collection: str | None = None
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "instructions_chars": len(self.instructions),
            "tools": self.tools,
            "knowledge_collection": self.knowledge_collection,
            "truncated": self.truncated,
        }


class SkillLoader:
    """Skill 加载器。"""

    def __init__(
        self,
        registry: SkillRegistry | None = None,
        *,
        max_instruction_chars: int = 4000,
    ) -> None:
        self.registry = registry or get_registry()
        self.max_instruction_chars = max_instruction_chars
        self._cache: dict[str, LoadedSkill] = {}

    # -- 加载 ---------------------------------------------------------------
    def load(self, name: str, *, force: bool = False) -> LoadedSkill | None:
        """加载单个 Skill 的指令。"""
        if not force and name in self._cache:
            return self._cache[name]

        metadata = self.registry.get(name)
        if metadata is None:
            logger.warning("skill not found: %s", name)
            return None

        directory = self.registry.path_of(name)
        instructions = ""
        if directory is not None:
            instruction_file = Path(directory) / INSTRUCTIONS_FILENAME
            if instruction_file.exists():
                try:
                    instructions = instruction_file.read_text(encoding="utf-8")
                except Exception:
                    logger.exception("read skill instructions failed skill=%s", name)
                    instructions = ""
            else:
                logger.warning("skill instructions missing skill=%s file=%s", name, instruction_file)

        truncated = False
        if len(instructions) > self.max_instruction_chars:
            instructions = instructions[: self.max_instruction_chars]
            truncated = True

        loaded = LoadedSkill(
            name=name,
            version=metadata.version,
            instructions=instructions.strip(),
            metadata=metadata,
            tools=list(metadata.tools),
            knowledge_collection=metadata.knowledge_collection,
            truncated=truncated,
        )
        self._cache[name] = loaded
        return loaded

    def load_many(self, names: list[str]) -> list[LoadedSkill]:
        """加载多个 Skill（按给定顺序）。"""
        result = []
        for name in names:
            loaded = self.load(name)
            if loaded is not None:
                result.append(loaded)
        return result

    # -- 上下文 -------------------------------------------------------------
    def build_context(self, skills: list[LoadedSkill]) -> str:
        """把已加载 Skill 拼成注入模型的上下文。"""
        if not skills:
            return ""
        blocks = []
        for skill in skills:
            tools_hint = f"\n推荐工具：{', '.join(skill.tools)}" if skill.tools else ""
            collection_hint = (
                f"\n可检索知识库：{skill.knowledge_collection}" if skill.knowledge_collection else ""
            )
            blocks.append(
                f"## 当前生效技能：{skill.name} (v{skill.version})\n"
                f"{skill.instructions}{tools_hint}{collection_hint}"
            )
        return "\n\n".join(blocks)

    def context_for(self, name: str) -> str:
        """便捷方法：加载单个 Skill 并返回其上下文。"""
        loaded = self.load(name)
        if loaded is None:
            return ""
        return self.build_context([loaded])

    # -- 缓存管理 -----------------------------------------------------------
    def invalidate(self, name: str | None = None) -> None:
        """清缓存（改过 instructions.md 后调用）。"""
        if name is None:
            self._cache.clear()
        else:
            self._cache.pop(name, None)

    def loaded_names(self) -> list[str]:
        return list(self._cache.keys())
