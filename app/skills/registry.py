"""Skill 注册表：扫描 app/skills/ 下各 Skill 的元数据。

职责（第四阶段 6.1）：
- 启动时扫描一次，建立 name -> Skill 元数据 + 目录 的索引；
- 提供按名查、按场景查、列出全部；
- 支持运行时注册（测试用）。

只读元数据，不加载 instructions.md —— 那是 Loader 的活（按需加载）。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app.skills.metadata import SkillMetadata, load_metadata_file

logger = logging.getLogger(__name__)

# 约定：每个 Skill 是一个目录，里面必须有 skill.yaml
METADATA_FILENAME = "skill.yaml"
INSTRUCTIONS_FILENAME = "instructions.md"


class SkillRegistry:
    """Skill 注册表。"""

    def __init__(self, root: str | Path | None = None):
        if root is None:
            # 默认 app/skills/（与本文件同级）
            root = Path(__file__).resolve().parent
        self.root = Path(root)
        self._skills: dict[str, SkillMetadata] = {}
        self._paths: dict[str, Path] = {}
        self._load_errors: list[tuple[str, str]] = []

    # -- 加载 ---------------------------------------------------------------
    def scan(self) -> "SkillRegistry":
        """扫描 root 下所有含 skill.yaml 的子目录。"""
        self._skills.clear()
        self._paths.clear()
        self._load_errors.clear()

        if not self.root.exists():
            logger.warning("skill root not found: %s", self.root)
            return self

        for child in sorted(self.root.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_")):
                continue
            metadata_file = child / METADATA_FILENAME
            if not metadata_file.exists():
                continue
            try:
                metadata = load_metadata_file(metadata_file)
            except Exception as exc:
                self._load_errors.append((child.name, str(exc)))
                logger.exception("load skill metadata failed skill=%s", child.name)
                continue
            if not metadata.name:
                metadata.name = child.name
            if not metadata.enabled:
                logger.info("skill disabled: %s", metadata.name)
                continue
            self._skills[metadata.name] = metadata
            self._paths[metadata.name] = child

        logger.info(
            "skill registry loaded: %d skills (errors=%d) root=%s",
            len(self._skills), len(self._load_errors), self.root,
        )
        return self

    def register(self, metadata: SkillMetadata, path: Path | None = None) -> None:
        """运行时注册一个 Skill（测试 / 动态扩展用）。"""
        self._skills[metadata.name] = metadata
        if path is not None:
            self._paths[metadata.name] = Path(path)

    # -- 查询 ---------------------------------------------------------------
    def get(self, name: str) -> SkillMetadata | None:
        return self._skills.get(name)

    def has(self, name: str) -> bool:
        return name in self._skills

    def names(self) -> list[str]:
        return list(self._skills.keys())

    def all(self) -> list[SkillMetadata]:
        return list(self._skills.values())

    def path_of(self, name: str) -> Path | None:
        return self._paths.get(name)

    def by_scenario(self, scenario: str) -> list[SkillMetadata]:
        return [s for s in self._skills.values() if scenario in s.scenarios]

    @property
    def load_errors(self) -> list[tuple[str, str]]:
        return list(self._load_errors)

    def __len__(self) -> int:
        return len(self._skills)

    def __contains__(self, name: object) -> bool:
        return name in self._skills

    def to_dict(self) -> dict[str, Any]:
        return {name: skill.to_dict() for name, skill in self._skills.items()}


# 全局默认注册表（惰性加载）
_registry: SkillRegistry | None = None


def get_registry(root: str | Path | None = None, refresh: bool = False) -> SkillRegistry:
    """获取全局 Skill 注册表（首次调用时扫描）。"""
    global _registry
    if _registry is None or refresh or root is not None:
        _registry = SkillRegistry(root).scan()
    return _registry
