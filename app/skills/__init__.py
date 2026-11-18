"""Skill 系统：注册表 / 选择器 / 加载器。

对外入口：
    from app.skills import get_registry, SkillSelector, SkillLoader

设计约束（第四阶段）：
- 元数据纯规则可解析 → LLM 不可用时 Skill 选择依然能工作；
- instructions.md 按需加载 → 不撑爆上下文；
- 复用现有依赖，不引入新框架。
"""
from app.skills.loader import LoadedSkill, SkillLoader
from app.skills.metadata import (
    SkillMetadata,
    dumps_metadata,
    load_metadata_file,
    metadata_to_prompt,
    parse_simple_yaml,
)
from app.skills.registry import SkillRegistry, get_registry
from app.skills.selector import SkillSelection, SkillSelector

__all__ = [
    "SkillMetadata",
    "SkillRegistry",
    "SkillSelector",
    "SkillSelection",
    "SkillLoader",
    "LoadedSkill",
    "get_registry",
    "parse_simple_yaml",
    "load_metadata_file",
    "dumps_metadata",
    "metadata_to_prompt",
]
