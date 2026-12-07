"""Skill 注册表：扫描 app/skills/ 下各 Skill 的元数据。

职责（第四阶段 6.1）：
- 启动时扫描一次，建立 name -> Skill 元数据 + 目录 的索引；
- 提供按名查、按场景查、列出全部；
- 支持运行时注册（测试用）。

只读元数据，不加载 instructions.md —— 那是 Loader 的活（按需加载）。

2026-12 改造说明
----------------
支持**多个 Skill 根目录**（`roots` 参数）。客服专属 Skill 放在
`app/skills/customer_service/` 下（单独根目录），
这样 `CustomerServiceAgent` 只装载客服 Skill 根目录，
**不会加载到任何其它根目录下的 Skill**。
默认根目录仍是 `app/skills/`（含 `daily_consultation` / `document_processing`）。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterable

from app.skills.metadata import SkillMetadata, load_metadata_file

logger = logging.getLogger(__name__)

# 约定：每个 Skill 是一个目录，里面必须有 skill.yaml
METADATA_FILENAME = "skill.yaml"
INSTRUCTIONS_FILENAME = "instructions.md"

# 客服专属 Skill 根目录（相对 app/skills/）
CUSTOMER_SERVICE_ROOT_NAME = "customer_service"


class SkillRegistry:
    """Skill 注册表。"""

    def __init__(self, root: str | Path | None = None, roots: Iterable[str | Path] | None = None):
        if roots is not None:
            self.roots = [Path(r) for r in roots]
        elif root is not None:
            self.roots = [Path(root)]
        else:
            # 默认 app/skills/（与本文件同级）
            self.roots = [Path(__file__).resolve().parent]
        self.root = self.roots[0]
        self._skills: dict[str, SkillMetadata] = {}
        self._paths: dict[str, Path] = {}
        self._load_errors: list[tuple[str, str]] = []

    # -- 加载 ---------------------------------------------------------------
    def scan(self) -> "SkillRegistry":
        """扫描所有根目录下含 skill.yaml 的子目录。"""
        self._skills.clear()
        self._paths.clear()
        self._load_errors.clear()

        for root in self.roots:
            self._scan_root(root)

        logger.info(
            "skill registry loaded: %d skills (errors=%d) roots=%s",
            len(self._skills), len(self._load_errors), [str(r) for r in self.roots],
        )
        return self

    def _scan_root(self, root: Path) -> None:
        """扫描单个根目录。"""
        if not root.exists():
            logger.warning("skill root not found: %s", root)
            return

        for child in sorted(root.iterdir()):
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


def default_skills_root() -> Path:
    """默认 Skill 根目录：`app/skills/`。"""
    return Path(__file__).resolve().parent


def customer_service_skills_root() -> Path:
    """客服专属 Skill 根目录：`app/skills/customer_service/`。"""
    return default_skills_root() / CUSTOMER_SERVICE_ROOT_NAME


def get_customer_service_registry(refresh: bool = False) -> SkillRegistry:
    """获取**只含客服 Skill** 的注册表。

    `CustomerServiceAgent` 使用这个注册表 —— 它只扫描
    `app/skills/customer_service/` 下的 Skill 子目录，
    不会加载 `app/skills/` 根目录下的任何其它 Skill。
    """
    global _customer_service_registry
    if _customer_service_registry is None or refresh:
        _customer_service_registry = SkillRegistry(
            roots=[customer_service_skills_root()]
        ).scan()
    return _customer_service_registry


_customer_service_registry: SkillRegistry | None = None


def get_registry(root: str | Path | None = None, refresh: bool = False) -> SkillRegistry:
    """获取全局 Skill 注册表（首次调用时扫描）。"""
    global _registry
    if _registry is None or refresh or root is not None:
        _registry = SkillRegistry(root).scan()
    return _registry
