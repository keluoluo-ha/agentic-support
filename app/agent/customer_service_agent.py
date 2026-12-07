from app.agent.toolcall_agent import ToolCallAgent
from app.skills.loader import SkillLoader
from app.skills.registry import get_customer_service_registry
from app.skills.selector import SkillSelector
from app.tools.AskHumanTool import AskHumanTool
from app.tools.CustomerTools import (
    CustomerGetMembershipTool,
    CustomerGetProfileTool,
    CustomerListServiceHistoryTool,
)
from app.tools.LogisticsTools import (
    LogisticsListExceptionsTool,
    LogisticsTrackTool,
)
from app.tools.OrderTools import (
    OrderGetStatusTool,
    OrderGetTool,
    OrderListRecentTool,
)
from app.tools.ProductTools import (
    ProductGetDetailTool,
    ProductGetPriceStockTool,
    ProductSearchTool,
)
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
        llm=None,
        use_skill_llm: bool = True,
    ):
        """参数
            role: 会话角色，决定哪些工具可见（customer / agent / admin）。
                   越权工具不会出现在给模型的 function calling 参数里。
            enable_skills: 是否接入 Skill 系统。
            skill_llm: Skill 择优用的 LLM（None 表示用 Agent 自己的 LLM）。
            llm: 模型客户端（阶段 2）。None 时按 `config.LLM_MODEL_NAME` 构造默认实例；
                 测试可注入 FakeLLM。
            use_skill_llm: 是否允许 Skill 选择走 LLM 通道（阶段 2）。
                   关闭后只走规则通道 —— 零额外 LLM 调用、结果确定。
                   测试注入 FakeLLM 时应关闭，否则 Skill 路由会"吃掉"脚本队列里
                   的第一个响应，导致 Agent 首轮的 tool_call 丢失。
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
            # 阶段 4：业务查询工具（订单/物流/会员/商品）
            CustomerGetProfileTool(),
            CustomerGetMembershipTool(),
            CustomerListServiceHistoryTool(),
            ProductSearchTool(),
            ProductGetDetailTool(),
            ProductGetPriceStockTool(),
            OrderGetTool(),
            OrderListRecentTool(),
            OrderGetStatusTool(),
            LogisticsTrackTool(),
            LogisticsListExceptionsTool(),
            role=role,
        )
        # 2. 传给父类 → 父类存为 self.available_tools
        #    阶段 2：llm 透传，模型名走 config.LLM_MODEL_NAME
        super().__init__(tools, llm=llm)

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
                use_llm=use_skill_llm,
            )
            self.attach_skills(selector, SkillLoader(registry))
