"""业务 Agent 的元数据与注册表（阶段 5.1）。

参照 `app/skills/registry.py` 与 `app/skills/metadata.py` 的写法 ——
把"一个业务 Agent 是什么"抽成**声明式规格**，而不是散落在构造函数里的硬编码。

为什么需要它
------------
阶段 3 的 `AgentFactory` 已经能装配**一个** Agent（按 `AgentConfig`）。
阶段 6 的 Supervisor 要按问题类型**动态选一个业务 Agent**，
阶段 7 要加 `CRMAgent` / `OrderFulfilmentAgent`，阶段 8 要加 `ProductAgent`。

如果每个 Agent 的元数据都写在 `__init__` 里，Supervisor 就得
`isinstance` 一堆判断才能知道"该派给谁" —— 那正是要避免的。

`AgentSpec` 把这些元数据**声明化**：

```python
AgentSpec(
    name="OrderFulfilmentAgent",
    description="处理订单查询、状态跟踪与售后流程",
    tools=("order_get", "order_list_recent", "logistics_track"),
    data_scope="own",
    risk="medium",
)
```

Supervisor 只需要：`registry.get(name)` -> 拿工具 -> 造 Agent。

设计约束
--------
1. **纯数据、无副作用** —— Spec 不引用 Agent 实例，只描述它。
   这样注册表可以被扫描、被序列化、被评测系统读取。
2. **声明式配置** —— 每个 Agent 一个 YAML 文件（`app/agents/<name>/agent.yaml`），
   和 Skill 的做法一致。改配置不用改代码。
3. **不引入 yaml 依赖** —— 复用 `app/skills/metadata.py` 的 `_coerce`
   做类型转换，解析逻辑用本模块的 `parse_agent_yaml`（见下），
   避免为几个文件引入 PyYAML。
4. **元数据缺失即不可用** —— Spec 校验失败要明确报错，
   不能"半配置"地跑起来（那样出问题查不出来）。

关于 YAML 解析器
---------------
`app/skills/metadata.py` 的 `parse_simple_yaml` **不支持嵌套 dict**，
而 `agent.yaml` 需要 `limits:` / `prompt_ids:` 这类嵌套映射。

**没有去改共享的解析器** —— 那是 Skill 的解析器，`skill.yaml` 全是平铺结构，
改它会波及已上线的 Skill 行为。这里在 `app/agents/spec.py` 里写了
`parse_agent_yaml`，支持一层嵌套 + 行尾注释，行为与 Skill 解析器对齐。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from app.skills.metadata import _coerce

logger = logging.getLogger(__name__)

# 约定：每个业务 Agent 是一个目录，里面必须有 agent.yaml
AGENT_METADATA_FILENAME = "agent.yaml"
AGENT_INSTRUCTIONS_FILENAME = "instructions.md"

# 业务 Agent 根目录（app/agents/）
AGENTS_ROOT = Path(__file__).resolve().parent.parent / "agents"

# 风险等级
RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"
VALID_RISKS = (RISK_LOW, RISK_MEDIUM, RISK_HIGH)

# 数据域（与 `app/tools/registry.py` 的 `data_scope` 语义对齐）
DATA_SCOPE_NONE = "none"
DATA_SCOPE_PUBLIC = "public"
DATA_SCOPE_OWN = "own"
DATA_SCOPE_INTERNAL = "internal"
VALID_DATA_SCOPES = (DATA_SCOPE_NONE, DATA_SCOPE_PUBLIC, DATA_SCOPE_OWN, DATA_SCOPE_INTERNAL)


class AgentSpecError(ValueError):
    """AgentSpec 配置非法。"""


# ---------------------------------------------------------------------------
# YAML 解析
# ---------------------------------------------------------------------------
# 复用 `app/skills/metadata._coerce` 做类型转换，解析逻辑自己实现 ——
# 见模块 docstring「关于 YAML 解析器」。

def parse_agent_yaml(text: str) -> dict[str, Any]:
    """解析 agent.yaml（支持一层嵌套 dict）。

    实现方式：先按行扫，遇到"顶层键且值为空"就开一个**待定容器**，
    后续缩进内容既可能是列表项、也可能是嵌套键 —— 是嵌套键就把容器换成 dict。
    """
    result: dict[str, Any] = {}
    # 待定容器：顶层键的值要么是 list（列表），要么是 dict（嵌套映射）
    pending_key: str | None = None
    pending_list: list[Any] | None = None
    pending_dict: dict[str, Any] | None = None

    def commit() -> None:
        """把待定容器写回 result。"""
        nonlocal pending_key, pending_list, pending_dict
        if pending_key is None:
            return
        if pending_dict is not None:
            result[pending_key] = pending_dict
        elif pending_list:
            # 空列表视为未配置，直接丢弃（与 Skill 解析器行为一致）
            result[pending_key] = pending_list
        pending_key = None
        pending_list = None
        pending_dict = None

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip() or line.strip().startswith("#"):
            continue

        stripped = line.strip()
        indent = len(line) - len(line.lstrip())

        # 列表项
        if stripped.startswith("- "):
            if pending_list is not None:
                pending_list.append(_coerce(_strip_inline_comment(stripped[2:].strip())))
            continue

        if ":" not in stripped:
            continue

        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()

        # 缩进行：属于待定容器
        if indent > 0 and pending_key is not None:
            if pending_dict is None:
                # 容器其实是嵌套 dict，不是列表
                pending_dict = {}
                pending_list = None
            pending_dict[key] = _parse_value(value)
            continue

        # 顶层键
        commit()
        if value == "":
            pending_key = key
            pending_list = []
            pending_dict = None
            continue

        result[key] = _parse_value(value)

    commit()
    return result


def _parse_value(value: str) -> Any:
    """解析一个标量值：行内列表 / 布尔 / 数字 / 字符串。"""
    value = _strip_inline_comment(value)
    if value.startswith("[") and value.endswith("]"):
        items = value[1:-1].strip()
        return [_coerce(i.strip()) for i in items.split(",") if i.strip()] if items else []
    return _coerce(value)


def _strip_inline_comment(value: str) -> str:
    """去掉行尾注释（YAML 规则：只有前面有空格才算注释起始）。

    例：`name: X  # 说明` -> `X`。
    但 `desc: a #b` -> `a #b`（`#` 前无空格，不是注释）。
    """
    idx = value.find(" #")
    if idx == -1:
        return value
    return value[:idx].strip()


@dataclass
class AgentSpec:
    """一个业务 Agent 的声明式规格。

    字段
        name:            Agent 唯一名（同时是注册表键）
        description:     一句话说明 —— 给 Supervisor 做路由决策用
        tools:           可用工具名元组
        prompt_ids:      使用的提示词 ID（system / next_step / rereading）
        model:           模型名（None = 用全局默认）
        limits:          执行上限（max_steps / max_tool_calls / total_timeout）
        data_scope:      数据域 —— 该 Agent 能碰到的数据范围
        risk:            风险等级 low / medium / high
        domains:         业务域标签（订单 / 物流 / 客户 / 商品）
        keywords:        规则路由关键词（中文友好，子串匹配）
        intents:         规则路由正则
        max_turns:       最多追加追问轮数（阶段 6 用）
        instructions_file: 指令正文文件名（相对 Agent 目录）
        enabled:         是否启用
    """

    name: str
    description: str = ""
    tools: tuple[str, ...] = ()
    prompt_ids: dict[str, str] = field(default_factory=dict)
    model: str | None = None
    limits: dict[str, Any] = field(default_factory=dict)
    data_scope: str = DATA_SCOPE_NONE
    risk: str = RISK_LOW
    domains: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    intents: list[str] = field(default_factory=list)
    max_turns: int = 2
    instructions_file: str = AGENT_INSTRUCTIONS_FILENAME
    enabled: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

    # -- 构造 ---------------------------------------------------------------
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AgentSpec":
        """从 YAML 解析出的 dict 构造。

        与 `SkillMetadata.from_dict` 同构：已知键显式取，其余进 `extra`。
        """
        known = {
            "name", "description", "tools", "prompt_ids", "model", "limits",
            "data_scope", "risk", "domains", "keywords", "intents", "max_turns",
            "instructions_file", "enabled",
        }
        return cls(
            name=str(data.get("name", "")).strip(),
            description=str(data.get("description", "")).strip(),
            tools=tuple(str(t) for t in (data.get("tools") or [])),
            prompt_ids={
                str(k): str(v)
                for k, v in (data.get("prompt_ids") or {}).items()
            },
            model=(str(data["model"]) if data.get("model") else None),
            limits=dict(data.get("limits") or {}),
            data_scope=str(data.get("data_scope", DATA_SCOPE_NONE) or DATA_SCOPE_NONE),
            risk=str(data.get("risk", RISK_LOW) or RISK_LOW),
            domains=[str(d) for d in (data.get("domains") or [])],
            keywords=[str(k) for k in (data.get("keywords") or [])],
            intents=[str(i) for i in (data.get("intents") or [])],
            max_turns=int(data.get("max_turns", 2) or 2),
            instructions_file=str(
                data.get("instructions_file", AGENT_INSTRUCTIONS_FILENAME)
                or AGENT_INSTRUCTIONS_FILENAME
            ),
            enabled=bool(data.get("enabled", True)),
            extra={k: v for k, v in data.items() if k not in known},
        )

    # -- 校验 ---------------------------------------------------------------
    def validate(self) -> "AgentSpec":
        """校验配置。

        **元数据缺失即不可用** —— 不做"半配置降级"。
        原因：半配置的 Agent 跑起来会在**运行时**才炸（找不到工具、
        提示词缺失），那时已经产生副作用了。宁可启动时就报错。
        """
        if not self.name:
            raise AgentSpecError("AgentSpec 缺少 name")
        if self.risk not in VALID_RISKS:
            raise AgentSpecError(
                f"AgentSpec {self.name} 的 risk 非法：{self.risk}"
                f"（合法值：{', '.join(VALID_RISKS)}）"
            )
        if self.data_scope not in VALID_DATA_SCOPES:
            raise AgentSpecError(
                f"AgentSpec {self.name} 的 data_scope 非法：{self.data_scope}"
                f"（合法值：{', '.join(VALID_DATA_SCOPES)}）"
            )
        if self.max_turns < 0:
            raise AgentSpecError(f"AgentSpec {self.name} 的 max_turns 不能为负")
        return self

    # -- 查询 ---------------------------------------------------------------
    def has_tool(self, tool_name: str) -> bool:
        return tool_name in self.tools

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "tools": list(self.tools),
            "prompt_ids": dict(self.prompt_ids),
            "model": self.model,
            "limits": dict(self.limits),
            "data_scope": self.data_scope,
            "risk": self.risk,
            "domains": list(self.domains),
            "keywords": list(self.keywords),
            "intents": list(self.intents),
            "max_turns": self.max_turns,
            "instructions_file": self.instructions_file,
            "enabled": self.enabled,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    # -- 规则匹配 -----------------------------------------------------------
    def match_score(self, text: str) -> tuple[int, list[str]]:
        """规则路由打分：返回 (分数, 命中的关键词)。

        与 `SkillMetadata.match_score` 同构（关键词 +2 / 开头 +1 / 正则 +3）。
        阶段 6 的 Supervisor 用它做规则兜底路由。
        """
        if not text or not self.enabled:
            return 0, []
        lowered = text.lower()
        score = 0
        hits: list[str] = []
        seen: set[str] = set()

        for keyword in self.keywords:
            kw = keyword.lower()
            if not kw or kw in seen:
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
                # 无效正则不应让整个注册表挂掉
                continue

        return score, hits

    def to_prompt_line(self) -> str:
        """给 LLM 路由用的一行描述（短、紧凑）。"""
        tools = ", ".join(self.tools) if self.tools else "无"
        return f"- {self.name}: {self.description} [工具: {tools}] [域: {self.data_scope}]"


class AgentRegistry:
    """业务 Agent 注册表。

    与 `SkillRegistry` 同构：扫描根目录、建立 name -> spec 索引、
    支持运行时注册（测试 / 动态扩展用）。
    """

    def __init__(self, root: str | Path | None = None, roots: Iterable[str | Path] | None = None):
        if roots is not None:
            self.roots = [Path(r) for r in roots]
        elif root is not None:
            self.roots = [Path(root)]
        else:
            self.roots = [AGENTS_ROOT]
        self.root = self.roots[0]
        self._specs: dict[str, AgentSpec] = {}
        self._paths: dict[str, Path] = {}
        self._load_errors: list[tuple[str, str]] = []

    # -- 加载 ---------------------------------------------------------------
    def scan(self) -> "AgentRegistry":
        """扫描所有根目录下含 agent.yaml 的子目录。"""
        self._specs.clear()
        self._paths.clear()
        self._load_errors.clear()

        for root in self.roots:
            self._scan_root(root)

        logger.info(
            "agent registry loaded: %d agents (errors=%d) roots=%s",
            len(self._specs), len(self._load_errors), [str(r) for r in self.roots],
        )
        return self

    def _scan_root(self, root: Path) -> None:
        """扫描单个根目录。"""
        if not root.exists():
            logger.warning("agent root not found: %s", root)
            return

        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_")):
                continue
            metadata_file = child / AGENT_METADATA_FILENAME
            if not metadata_file.exists():
                continue
            try:
                data = parse_agent_yaml(metadata_file.read_text(encoding="utf-8"))
                spec = AgentSpec.from_dict(data)
                if not spec.name:
                    spec.name = child.name
                spec.validate()
            except Exception as exc:
                self._load_errors.append((child.name, str(exc)))
                logger.exception("load agent spec failed agent=%s", child.name)
                continue
            if not spec.enabled:
                logger.info("agent disabled: %s", spec.name)
                continue
            self._specs[spec.name] = spec
            self._paths[spec.name] = child

    def register(self, spec: AgentSpec, path: Path | None = None) -> None:
        """运行时注册一个 Agent（测试 / 动态扩展用）。"""
        spec.validate()
        self._specs[spec.name] = spec
        if path is not None:
            self._paths[spec.name] = Path(path)

    # -- 查询 ---------------------------------------------------------------
    def get(self, name: str) -> AgentSpec | None:
        return self._specs.get(name)

    def has(self, name: str) -> bool:
        return name in self._specs

    def names(self) -> list[str]:
        return list(self._specs.keys())

    def all(self) -> list[AgentSpec]:
        return list(self._specs.values())

    def path_of(self, name: str) -> Path | None:
        return self._paths.get(name)

    def by_domain(self, domain: str) -> list[AgentSpec]:
        """按业务域筛 Agent。"""
        return [s for s in self._specs.values() if domain in s.domains]

    def by_data_scope(self, scope: str) -> list[AgentSpec]:
        """按数据域筛 Agent。"""
        return [s for s in self._specs.values() if s.data_scope == scope]

    @property
    def load_errors(self) -> list[tuple[str, str]]:
        return list(self._load_errors)

    def __len__(self) -> int:
        return len(self._specs)

    def __contains__(self, name: object) -> bool:
        return name in self._specs

    def to_dict(self) -> dict[str, Any]:
        return {name: spec.to_dict() for name, spec in self._specs.items()}

    def to_prompt_lines(self) -> str:
        """给 LLM 路由用的全部 Agent 描述。"""
        return "\n".join(spec.to_prompt_line() for spec in self._specs.values())

    # -- 规则路由（阶段 6 兜底用） -------------------------------------------
    def route_by_rules(self, text: str) -> AgentSpec | None:
        """按关键词/正则打分选一个 Agent。

        分数相同时**不选**（返回 None）—— 让上层走模型路由。
        理由：平票说明规则无法判断，硬选一个比不选更糟。
        """
        scored: list[tuple[int, AgentSpec]] = []
        for spec in self._specs.values():
            score, _ = spec.match_score(text)
            if score > 0:
                scored.append((score, spec))

        if not scored:
            return None
        scored.sort(key=lambda item: item[0], reverse=True)
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            logger.info(
                "agent rule routing tie between %s and %s, deferring to model",
                scored[0][1].name, scored[1][1].name,
            )
            return None
        return scored[0][1]


# 全局默认注册表（惰性加载）
_registry: AgentRegistry | None = None


def get_agent_registry(refresh: bool = False) -> AgentRegistry:
    """获取全局业务 Agent 注册表（首次调用时扫描）。"""
    global _registry
    if _registry is None or refresh:
        _registry = AgentRegistry().scan()
    return _registry


def set_agent_registry(registry: AgentRegistry | None) -> None:
    """替换全局注册表（测试注入）。"""
    global _registry
    _registry = registry
