from app.agent.toolcall_agent import ToolCallAgent
from app.skills.loader import SkillLoader
from app.skills.registry import get_customer_service_registry
from app.skills.selector import SkillSelector
from app.tools.AskHumanTool import AskHumanTool
from app.tools.RAGSearchTool import RAGSearchTool
from app.tools.WebSearchTool import WebSearchTool
from app.tools.DateTimeTool import DateTimeTool
from app.tools.TerminateTool import TerminateTool
from app.tools.FileOperationTool import FileOperationTool
from app.tools.PDFGenerationTool import PDFGenerationTool
from app.tools.ResourceDownloadTool import ResourceDownloadTool
from app.tools.WebScrapingTool import WebScrapingTool
from app.tools.registry import DEFAULT_ROLE
from app.tools.tool_collection import ToolCollection
from app.prompts import SYSTEM_PROMPT, NEXT_STEP_PROMPT, REREADING_PROMPT


class CustomerServiceAgent(ToolCallAgent):
    """企业智能客服 Agent（单 Agent 模式）。

    装配客服人设提示词、通用工具集与 Skill 系统。
    Multi-Agent 相关组件（Supervisor / Registry / AgentAsTool）**不得**在本类引用，
    以保证 Single Agent 路径与 Multi-Agent 模块完全解耦。
    """

    name: str = "CustomerServiceAgent"

    def __init__(
        self,
        *,
        role: str = DEFAULT_ROLE,
        enable_skills: bool = True,
        skill_llm=None,
        default_skill: str | None = None,
    ):
        """参数
            role: 会话角色，决定哪些工具可见（customer / agent / admin）。
                   越权工具不会出现在给模型的 function calling 参数里。
            enable_skills: 是否接入 Skill 系统。
            skill_llm: Skill 择优用的 LLM（None 表示用 Agent 自己的 LLM）。
        """
        # 1. 组装工具（ToolCollection 内部按 role 过滤可见性）
        tools = ToolCollection(
            DateTimeTool(),
            WebSearchTool(),
            RAGSearchTool(),
            AskHumanTool(),
            TerminateTool(),
            FileOperationTool(),
            PDFGenerationTool(),
            ResourceDownloadTool(),
            WebScrapingTool(),
            role=role,
        )
        # 2. 传给父类 → 父类存为 self.available_tools
        super().__init__(tools)

        # 3. 设角色 prompt（提示词统一放在 app/prompts.py）
        self.system_prompt = SYSTEM_PROMPT
        self.next_prompt = NEXT_STEP_PROMPT
        self.rereading_prompt = REREADING_PROMPT

        # 4. 接入 Skill 系统（第四阶段）
        #    enable_skills=False 时行为与接入前完全一致。
        #
        #    2026-12：只装载**客服专属 Skill 根目录**
        #    （app/skills/customer_service/），确保不会选中任何其它 Skill。
        if enable_skills:
            registry = get_customer_service_registry()
            selector = SkillSelector(
                registry,
                default_skill=default_skill,
                llm=skill_llm,
                # owner=self -> 每次都从 Agent 取当前 llm，
                # 避免缓存旧引用（Agent 的 llm 可能在构造后被替换）
                owner=self,
            )
            self.attach_skills(selector, SkillLoader(registry))
