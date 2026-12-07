"""Skill 元数据与描述。

一个 Skill = 一个目录：
    app/skills/<skill_name>/
        skill.yaml         元数据（本模块描述的结构）
        instructions.md    指令正文（动态加载）

设计原则（第四阶段 6.1）：
- 元数据必须能纯规则解析（关键词/意图），不依赖 LLM；
  这样即使 LLM 不可用，Skill 选择依然能工作（降级路径）。
- 指令正文按需加载：Selector 只读元数据决定"选哪个"，
  Loader 才把 instructions.md 注入上下文 —— 避免一次性塞进所有 Skill 撑爆上下文。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class SkillMetadata:
    """一个 Skill 的元数据（来自 skill.yaml）。"""

    name: str
    description: str = ""
    version: str = "1.0.0"
    # 触发关键词（规则通道用，中文友好：按子串匹配）
    keywords: list[str] = field(default_factory=list)
    # 规则通道的意图正则
    intents: list[str] = field(default_factory=list)
    # 该 Skill 建议使用的工具名
    tools: list[str] = field(default_factory=list)
    # 适用的场景标签
    scenarios: list[str] = field(default_factory=list)
    # 优先级：规则通道多个 Skill 同时命中时取最高的
    priority: int = 0
    # 依赖的知识库集合（RAG 阶段用）
    knowledge_collection: str | None = None
    # 业务域（阶段 3.2）：用于跨域问题识别
    # 账号账单 / 订单售后 / 商品咨询 / general(通用兜底)
    domain: str = "general"
    # 是否启用
    enabled: bool = True
    # 额外的自由元数据
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SkillMetadata":
        """从 skill.yaml 解析出的 dict 构造。

        刻意不引入 yaml 依赖：项目 requirements 里没有 PyYAML，
        而 skill.yaml 里只有标量和列表，用极简解析器足够，
        避免为了 4 个文件引入一个新依赖。
        """
        known = {
            "name", "description", "version", "keywords", "intents",
            "tools", "scenarios", "priority", "knowledge_collection",
            "domain", "enabled",
        }
        extra = {k: v for k, v in data.items() if k not in known}
        return cls(
            name=str(data.get("name", "")),
            description=str(data.get("description", "")),
            version=str(data.get("version", "1.0.0")),
            keywords=[str(k) for k in (data.get("keywords") or [])],
            intents=[str(i) for i in (data.get("intents") or [])],
            tools=[str(t) for t in (data.get("tools") or [])],
            scenarios=[str(s) for s in (data.get("scenarios") or [])],
            priority=int(data.get("priority", 0) or 0),
            knowledge_collection=data.get("knowledge_collection"),
            domain=str(data.get("domain", "general") or "general"),
            enabled=bool(data.get("enabled", True)),
            extra=extra,
        )

    def to_dict(self) -> dict[str, Any]:
        data = {
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "keywords": self.keywords,
            "intents": self.intents,
            "tools": self.tools,
            "scenarios": self.scenarios,
            "priority": self.priority,
            "knowledge_collection": self.knowledge_collection,
            "domain": self.domain,
            "enabled": self.enabled,
        }
        if self.extra:
            data["extra"] = self.extra
        return data

    # -- 规则匹配 -----------------------------------------------------------
    def match_score(self, text: str) -> tuple[int, list[str]]:
        """规则通道打分：返回 (分数, 命中的关键词)。

        打分逻辑：
        - 关键词命中：每个命中 +2（按子串匹配，中文友好）
        - 意图正则命中：每个命中 +3（正则更精确）
        - 关键词出现在开头（前 10 字）：额外 +1（开头往往就是主题）

        分数为 0 表示未命中。
        """
        if not text or not self.enabled:
            return 0, []
        lowered = text.lower()
        score = 0
        hits: list[str] = []
        seen: set[str] = set()

        for keyword in self.keywords:
            kw = keyword.lower()
            if not kw:
                continue
            # 去重：大小写不同的同义关键词只计一次（避免 "pdf"/"PDF" 重复加分）
            if kw in seen:
                continue
            seen.add(kw)
            if kw in lowered:
                score += 2
                hits.append(keyword)
                if lowered.find(kw) <= 10:
                    score += 1

        for pattern in self.intents:
            try:
                if re.search(pattern, text, re.IGNORECASE):
                    score += 3
                    hits.append(f"intent:{pattern}")
            except re.error:
                # 无效正则不应让整个选择器挂掉
                continue

        return score, hits


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """极简 YAML 解析器（只支持 skill.yaml 用到的子集）。

    支持：
      key: value                标量
      key:                      列表开始
        - item                  列表项
      key: [a, b, c]            行内列表
      # 注释 / 空行             忽略

    不支持嵌套 dict（skill.yaml 不需要）。
    为什么不引入 PyYAML：requirements 里没有，且 skill.yaml 结构极简。
    """
    result: dict[str, Any] = {}
    current_list: list[Any] | None = None

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip() or line.strip().startswith("#"):
            continue

        stripped = line.strip()

        # 列表项
        if stripped.startswith("- "):
            if current_list is None:
                continue
            current_list.append(_coerce(stripped[2:].strip()))
            continue

        # key: value
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()

        if value == "":
            # 可能是列表开始
            current_list = []
            result[key] = current_list
            continue

        if value.startswith("[") and value.endswith("]"):
            items = value[1:-1].strip()
            parsed = [_coerce(i.strip()) for i in items.split(",") if i.strip()] if items else []
            result[key] = parsed
            current_list = None
            continue

        result[key] = _coerce(value)
        current_list = None

    # 清理没有内容的空列表
    for key in [k for k, v in result.items() if v == []]:
        result.pop(key)
    return result


def _coerce(value: str) -> Any:
    """把字符串转成合适的 Python 类型。"""
    text = value.strip().strip('"').strip("'")
    lowered = text.lower()
    if lowered in ("true", "yes"):
        return True
    if lowered in ("false", "no"):
        return False
    if lowered in ("null", "none", "~"):
        return None
    try:
        if text.lstrip("-").isdigit():
            return int(text)
    except (ValueError, IndexError):
        pass
    return text


def load_metadata_file(path: Path) -> SkillMetadata:
    """从 skill.yaml 读取元数据。"""
    data = parse_simple_yaml(path.read_text(encoding="utf-8"))
    return SkillMetadata.from_dict(data)


def dumps_metadata(metadata: SkillMetadata) -> str:
    """把元数据序列化回 YAML 风格文本（写 skill.yaml 用 / 测试用）。"""
    lines = [f"name: {metadata.name}"]
    if metadata.description:
        lines.append(f"description: {metadata.description}")
    lines.append(f"version: {metadata.version}")
    if metadata.keywords:
        lines.append("keywords:")
        lines.extend(f"  - {k}" for k in metadata.keywords)
    if metadata.intents:
        lines.append("intents:")
        lines.extend(f"  - {i}" for i in metadata.intents)
    if metadata.tools:
        lines.append("tools:")
        lines.extend(f"  - {t}" for t in metadata.tools)
    if metadata.scenarios:
        lines.append("scenarios:")
        lines.extend(f"  - {s}" for s in metadata.scenarios)
    lines.append(f"priority: {metadata.priority}")
    if metadata.knowledge_collection:
        lines.append(f"knowledge_collection: {metadata.knowledge_collection}")
    lines.append(f"enabled: {str(metadata.enabled).lower()}")
    return "\n".join(lines) + "\n"


def metadata_to_prompt(metadata: SkillMetadata) -> str:
    """给 LLM 择优用的 Skill 描述（短、紧凑）。"""
    scenarios = ", ".join(metadata.scenarios) if metadata.scenarios else "通用"
    tools = ", ".join(metadata.tools) if metadata.tools else "无"
    return f"- {metadata.name}: {metadata.description} [场景: {scenarios}] [工具: {tools}]"


def metadata_to_json(metadata: SkillMetadata) -> str:
    return json.dumps(metadata.to_dict(), ensure_ascii=False)
