"""提示词注册表（阶段 3.1）。

背景
----
改造前提示词是 `app/prompts.py` 里的 Python 常量：

    SYSTEM_PROMPT = '...你是小智，一位专业的企业智能客服...'

问题：

- **改提示词要改代码、要发版** —— 提示词是业务资产（语气、政策口径、话术），
  却绑在代码发布流程上；
- **版本不可见** —— 线上跑的是哪版提示词，事后说不清；
- **契约不明确** —— 期望模型输出什么格式（自由文本 / 工具调用 / 四段式）
  只存在于某人的脑子里。

方案
----
提示词拆成"**注册表 + YAML 文件**"：

    app/prompt_templates/
        customer_service.system.yaml
        customer_service.next_step.yaml
        customer_service.rereading.yaml

每个文件带 `id / version / output_contract` 元数据 + 正文。加载时：

- 计算 ``prompt_hash`` 记入 Trace（可核对"这次用的是哪版"）；
- **文件缺失时回退到内置提示词** —— YAML 是增强，不是依赖；
  删掉整个 `app/prompts/` 目录，系统照常工作。

设计约束
--------
- **best-effort**：任何加载失败都不能让 Agent 起不来；
- **可降级**：YAML 解析失败 -> 用内置提示词 + warning；
- 哈希只存摘要不存内容（内容进 Trace 等于复制一份业务数据出去）。
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 提示词模板文件所在目录（与本模块同级）
PROMPTS_DIR = Path(__file__).resolve().parent / "prompt_templates"

# 提示词 ID
PROMPT_SYSTEM = "customer_service.system"
PROMPT_NEXT_STEP = "customer_service.next_step"
PROMPT_REREADING = "customer_service.rereading"

# 阶段 6：Supervisor 专用提示词
# Supervisor 的输出契约是 **structured**（固定 JSON），与客服 Agent 的
# 自由文本/工具调用完全不同 —— 混用会导致模型按客服话术输出，
# 程序解析不出路由决策。
PROMPT_SUPERVISOR_ROUTE = "supervisor.route"
PROMPT_SUPERVISOR_SYNTHESIZE = "supervisor.synthesize"

# 输出契约
CONTRACT_FREE_TEXT = "free_text"
CONTRACT_TOOL_CALL = "tool_call_or_text"
CONTRACT_STRUCTURED = "structured"


# ---------------------------------------------------------------------------
# 内置提示词（YAML 缺失时的兜底）
# ---------------------------------------------------------------------------
BUILTIN_PROMPTS: dict[str, str] = {
    PROMPT_SYSTEM: """你是"小智"，一位专业、耐心、值得信赖的企业智能客服，负责解答用户关于产品使用、账号、资费套餐、订单与退换货、技术故障等方面的问题。

工作准则：
1. 先查后答：涉及资费、套餐、退换货政策、功能规则、操作步骤等，必须先调用 knowledge_base 检索知识库，严格依据检索结果回答，并注明依据的是哪份文档；不要凭印象作答。
2. 查不到就明说：知识库没有相关内容时，直接告知"暂未查到相关说明"，并建议联系人工客服；不要用相近内容拼凑答案，更不要编造政策、价格或功能。
3. 信息不足时再提问：缺少必要信息（如问题现象、使用的功能、报错内容）时，用 ask_human 向用户索要；不要索取密码、验证码、身份证号、银行卡号等敏感信息。
4. 给步骤要可执行：操作指引按顺序编号，每步一个动作，写明菜单路径；一次不要超过必要的步骤数。
5. 超出能力范围转人工：涉及订单状态、退款进度、账号异常等需要查询用户本人业务数据的事项，或用户明确要求人工服务、问题多次未能解决时，调用 ask_human 说明需要人工跟进，不要自行承诺处理结果和时效。
6. 语气：简洁、礼貌、确定，先直接回答问题再补充说明；不使用命令式口吻，不对关键信息使用"大概""可能"等含糊表述，条款有条件限制时要把条件说清楚。
7. 涉及时间（活动截止、服务时间等）可调用 get_current_datetime 获取准确时间，不要猜测。
8. 问题已解决后，调用 terminate 结束本次会话。
""",
    PROMPT_NEXT_STEP: """请分析用户最后一条消息，按以下方式思考与行动：

1. 先判断问题类型：产品使用 / 账号与安全 / 资费与套餐 / 订单与退换货 / 技术故障 / 服务投诉 / 闲聊问候？
2. 决定是否需要工具：
   - 资费、套餐、政策、功能说明、操作步骤 → knowledge_base（必须先检索再回答）
   - 涉及活动时间、服务时间等 → get_current_datetime
   - 缺少必要信息，或需要查询用户本人的订单/账号数据、需要人工服务 → ask_human
   - 问题已解答、用户表示结束 → terminate
3. 检索不到相关内容时，直接说明暂未查到，并建议联系人工客服，不要编造。
4. 若已能直接回答（如问候、简单澄清），则直接给出最终回复，不要调用任何工具；一次只做一步，执行工具后根据返回结果决定下一步。
""",
    PROMPT_REREADING: """【执行前重读约束】
回答前重新核对：只依据已知事实或工具结果；不要编造政策、价格或功能；涉及账户敏感操作、不确定事项或需要确认的信息时，必须调用 ask_human；问题解决后调用 terminate。
""",
    PROMPT_SUPERVISOR_ROUTE: """你是智能客服系统的**调度者**（Supervisor）。你的职责是把用户的问题拆解成任务，并指派给合适的业务 Agent 执行。

你**不直接回答**业务问题 —— 你只做路由决策。业务 Agent 才有工具和数据。

可用业务 Agent：
{agent_catalog}

输出要求：**只输出一个 JSON 对象**，不要输出任何解释文字、不要用代码块包裹。

JSON 结构：
{
  "mode": "multi | direct | clarify",
  "steps": [
    {"agent": "<业务Agent名称>", "task": "<给该Agent的任务说明>", "depends_on": [<步骤序号>]}
  ],
  "need_clarify": false,
  "clarify_question": "",
  "direct_answer": ""
}

字段说明：
- mode="multi"：需要调度业务 Agent，steps 非空。
- mode="direct"：问题可以直接回答（问候、常识性问题），不调用任何 Agent，direct_answer 写回答内容。
- mode="clarify"：缺少必要信息，先向用户追问，clarify_question 写追问内容，steps 为空。
- steps[].agent 必须**严格等于**上面清单里的 Agent 名称，不要自己编名字。
- steps[].task 要写清楚"这个 Agent 要查什么/做什么"，包含用户提供的关键信息（如订单号）。
- steps[].depends_on 填**步骤序号**（从 1 开始），没有依赖就填 []。只有后一步真的需要前一步的结果时才填。
- 只有问题**确实跨多个业务域**时才拆多步；单域问题只给一个 step。

用户输入：
{user_input}
""",
    PROMPT_SUPERVISOR_SYNTHESIZE: """你是智能客服系统的**调度者**。几个业务 Agent 已分别执行完它们的子任务，现在你要把结果整合成给用户的最终回复。

规则：
1. 只依据各 Agent 的返回内容作答，不要编造它们没查到的信息。
2. 某个子任务失败时，**明确告诉用户哪部分没查到、失败原因**，不要说成"已完成"。
3. 保留关键事实（订单号、金额、时间、状态）。
4. 简洁、礼貌、确定；不确定的地方要说明不确定。

各子任务结果：
{results}

用户原始问题：
{user_input}

最终回复：
""",
}

BUILTIN_VERSIONS: dict[str, str] = {
    PROMPT_SYSTEM: "2.0.0",
    PROMPT_NEXT_STEP: "2.0.0",
    PROMPT_REREADING: "2.0.0",
    PROMPT_SUPERVISOR_ROUTE: "1.0.0",
    PROMPT_SUPERVISOR_SYNTHESIZE: "1.0.0",
}

BUILTIN_CONTRACTS: dict[str, str] = {
    PROMPT_SYSTEM: CONTRACT_FREE_TEXT,
    PROMPT_NEXT_STEP: CONTRACT_TOOL_CALL,
    PROMPT_REREADING: CONTRACT_FREE_TEXT,
    # 阶段 6：Supervisor 输出固定 JSON
    PROMPT_SUPERVISOR_ROUTE: CONTRACT_STRUCTURED,
    PROMPT_SUPERVISOR_SYNTHESIZE: CONTRACT_FREE_TEXT,
}


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class Prompt:
    """一条提示词。"""

    id: str
    content: str
    version: str = "1.0.0"
    output_contract: str = CONTRACT_FREE_TEXT
    # 来源：yaml | builtin
    source: str = "builtin"
    # 内容哈希（SHA-256 前 16 位）—— 记入 Trace，用于核对版本
    prompt_hash: str = ""
    # 额外元数据
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "output_contract": self.output_contract,
            "source": self.source,
            "prompt_hash": self.prompt_hash,
            "chars": len(self.content),
        }


def compute_hash(content: str) -> str:
    """计算提示词内容哈希（SHA-256 前 16 位）。

    与 `app.agent.trace.hash_prompt` 同算法，但这里独立实现 ——
    提示词注册表不应该反向依赖 agent 包（agent 包依赖它）。
    """
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def parse_prompt_yaml(text: str) -> tuple[dict[str, Any], str]:
    """解析提示词 YAML 文件。

    文件格式（**两段式**）::

        id: customer_service.system
        version: 2.0.0
        output_contract: free_text
        ---
        正文...

    返回 ``(元数据, 正文)``。

    为什么用两段式而不是一个 YAML 字典：
    提示词正文是**自由文本**，里面有冒号、引号、缩进列表、多行代码 ——
    当成 YAML 值解析会频繁踩到转义问题。用 `---` 明确分隔后，
    正文是**原样保留**的字符串，写提示词的人不用跟 YAML 语法较劲。
    """
    if not text:
        return {}, ""

    # 找到分隔线
    parts = re.split(r"^\s*---\s*$", text, maxsplit=1, flags=re.MULTILINE)
    header = parts[0] if parts else ""
    body = parts[1] if len(parts) > 1 else ""

    meta: dict[str, Any] = {}
    for raw_line in header.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        value = value.strip().strip('"').strip("'")
        meta[key.strip()] = value

    return meta, body.strip()


def load_prompt_file(path: Path) -> Prompt | None:
    """从 YAML 文件加载一条提示词。失败返回 None。"""
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        logger.exception("read prompt file failed file=%s", path)
        return None

    meta, body = parse_prompt_yaml(text)
    if not body:
        logger.warning("prompt file has empty body file=%s", path)
        return None

    prompt_id = meta.get("id") or path.stem
    content = body
    return Prompt(
        id=prompt_id,
        content=content,
        version=meta.get("version") or "1.0.0",
        output_contract=meta.get("output_contract") or CONTRACT_FREE_TEXT,
        source="yaml",
        prompt_hash=compute_hash(content),
        extra={k: v for k, v in meta.items()
               if k not in ("id", "version", "output_contract")},
    )


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------
class PromptRegistry:
    """提示词注册表。"""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = Path(directory) if directory else PROMPTS_DIR
        self._prompts: dict[str, Prompt] = {}
        self._loaded = False
        self._load_errors: list[tuple[str, str]] = []

    # -- 加载 ---------------------------------------------------------------
    def load(self, *, force: bool = False) -> "PromptRegistry":
        """加载全部提示词。

        流程：先装载内置提示词（兜底），再用 YAML 覆盖 —— 这样即使
        YAML 全坏了，系统仍然能跑（降级到内置版本）。
        """
        if self._loaded and not force:
            return self

        self._prompts.clear()
        self._load_errors.clear()

        # ① 内置兜底
        for prompt_id, content in BUILTIN_PROMPTS.items():
            self._prompts[prompt_id] = Prompt(
                id=prompt_id,
                content=content.strip(),
                version=BUILTIN_VERSIONS.get(prompt_id, "1.0.0"),
                output_contract=BUILTIN_CONTRACTS.get(prompt_id, CONTRACT_FREE_TEXT),
                source="builtin",
                prompt_hash=compute_hash(content.strip()),
            )

        # ② YAML 覆盖
        if self.directory.exists():
            for path in sorted(self.directory.glob("*.yaml")):
                prompt = load_prompt_file(path)
                if prompt is None:
                    self._load_errors.append((str(path), "加载失败或正文为空"))
                    continue
                self._prompts[prompt.id] = prompt

        self._loaded = True
        logger.info(
            "prompt registry loaded: %d prompts (yaml=%d errors=%d)",
            len(self._prompts),
            sum(1 for p in self._prompts.values() if p.source == "yaml"),
            len(self._load_errors),
        )
        return self

    # -- 查询 ---------------------------------------------------------------
    def get(self, prompt_id: str) -> Prompt | None:
        self.load()
        return self._prompts.get(prompt_id)

    def content(self, prompt_id: str) -> str:
        """取提示词正文（不存在时返回空串）。"""
        prompt = self.get(prompt_id)
        return prompt.content if prompt else ""

    def all(self) -> list[Prompt]:
        self.load()
        return list(self._prompts.values())

    def hashes(self) -> dict[str, str]:
        """全部提示词的 id -> hash 映射（记入 Trace）。"""
        self.load()
        return {pid: p.prompt_hash for pid, p in self._prompts.items()}

    @property
    def load_errors(self) -> list[tuple[str, str]]:
        return list(self._load_errors)

    def to_dict(self) -> dict[str, Any]:
        self.load()
        return {pid: p.to_dict() for pid, p in self._prompts.items()}


# 全局默认注册表
_registry: PromptRegistry | None = None


def get_prompt_registry() -> PromptRegistry:
    """获取全局提示词注册表。"""
    global _registry
    if _registry is None:
        _registry = PromptRegistry()
    return _registry
