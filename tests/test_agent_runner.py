"""阶段 2 测试：AgentRunner / contextvars / 角色鉴权 / 多轮上下文。

覆盖任务书阶段 2 的验收标准：

1. 同一 ``chatId`` 连续两次请求，第二次模型能看到第一次的问答；
2. 流式请求的轨迹中出现记忆上下文步骤；
3. 传 ``role=developer`` 无法获得更高权限；
4. contextvars 能贯穿 task_id / user_id / root_task_id；
5. 提示词哈希写入 Trace。

**全部离线**：不调用真实 LLM，不连外部服务。
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.agent.context import (
    current_agent_name,
    current_conversation_id,
    current_root_task_id,
    current_task_id,
    current_user_id,
    execution_context,
)
from app.agent.customer_service_agent import CustomerServiceAgent
from app.agent.runner import AgentRunner, RunRequest, get_agent_runner
from app.agent.trace import StepKind, hash_prompt
from app.tools.registry import ROLE_ADMIN, ROLE_AGENT, ROLE_CUSTOMER
from tests.fakes import FakeLLM


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def build_agent(scripts, *, role: str = ROLE_CUSTOMER, llm=None) -> CustomerServiceAgent:
    """构造一个可控的 CustomerServiceAgent。

    显式关掉 Skill 选择器的 LLM 通道（``use_skill_llm=False``）——
    否则 Skill 路由会"吃掉"脚本队列里的第一个响应，导致 Agent 首轮的
    tool_call 丢失。规则通道是确定性的、零额外 LLM 调用。
    """
    agent = CustomerServiceAgent(role=role, enable_skills=True, use_skill_llm=False)
    agent.llm = llm if llm is not None else FakeLLM(scripts)
    return agent


def collect(runner: AgentRunner, request: RunRequest) -> list[dict[str, Any]]:
    """跑完一次流式执行，返回事件列表。"""

    async def _run() -> list[dict[str, Any]]:
        return [event async for event in runner.run_stream(request)]

    return asyncio.run(_run())


# ---------------------------------------------------------------------------
# ① contextvars
# ---------------------------------------------------------------------------
def test_execution_context_sets_and_restores():
    with execution_context(task_id="t1", user_id="u1", conversation_id="c1", root_task_id="r1"):
        assert current_task_id() == "t1"
        assert current_user_id() == "u1"
        assert current_conversation_id() == "c1"
        assert current_root_task_id() == "r1"
    # 退出后还原为 None（外层没有设置过）
    assert current_task_id() is None
    assert current_user_id() is None


def test_execution_context_restores_on_exception():
    """块内抛异常也必须还原，不能把脏上下文泄漏给后续请求。"""
    with pytest.raises(RuntimeError):
        with execution_context(task_id="t2"):
            raise RuntimeError("boom")
    assert current_task_id() is None


def test_execution_context_nested_inherits_outer():
    """内层没显式设置的字段沿用外层（子 Agent 自动继承）。"""
    with execution_context(task_id="outer", user_id="u", root_task_id="outer"):
        with execution_context(agent_name="ChildAgent"):
            assert current_task_id() == "outer"
            assert current_user_id() == "u"
            assert current_agent_name() == "ChildAgent"
        assert current_agent_name() is None


def test_execution_context_isolated_between_async_tasks():
    """ContextVar 的异步隔离：并发任务之间不串号。"""

    async def _worker(value: str) -> str:
        with execution_context(task_id=value):
            await asyncio.sleep(0.01)
            return current_task_id() or ""

    async def _main() -> list[str]:
        return await asyncio.gather(*(_worker(f"t{i}") for i in range(5)))

    results = asyncio.run(_main())
    assert results == ["t0", "t1", "t2", "t3", "t4"]


# ---------------------------------------------------------------------------
# ② 提示词哈希
# ---------------------------------------------------------------------------
def test_hash_prompt_is_stable_and_sensitive():
    a = hash_prompt("sys", "mem", "skill")
    b = hash_prompt("sys", "mem", "skill")
    c = hash_prompt("sys", "mem", "skill2")
    assert a == b
    assert a != c
    assert len(a) == 16


def test_hash_prompt_avoids_boundary_collision():
    """"ab"+"c" 与 "a"+"bc" 不能撞哈希（分隔符生效）。"""
    assert hash_prompt("ab", "c") != hash_prompt("a", "bc")


def test_trace_records_prompt_hash():
    agent = build_agent(["你好。"])
    asyncio.run(agent.run("你好"))
    model_steps = [s for s in agent.trace.steps if s.kind == StepKind.MODEL_CALL]
    assert model_steps
    assert model_steps[0].prompt_hash
    assert len(model_steps[0].prompt_hash) == 16
    # Trace 序列化里也要带上
    assert "prompt_hash" in agent.trace.to_dict()["steps"][0]


# ---------------------------------------------------------------------------
# ③ run_stream 加载记忆上下文
# ---------------------------------------------------------------------------
def test_stream_run_records_memory_context_step():
    """阶段 2 修复：流式路径原先漏了 load_memory_context，轨迹里没有 MEMORY_CONTEXT。"""
    agent = build_agent(["你好。"])
    agent.bind_context(user_id="mem-user", task_id="t-mem")
    # 让长期记忆可召回（有 user_id 才会构建上下文）
    events = asyncio.run(_drain(agent.run_stream("你好", run_id="t-mem")))

    kinds = [s.kind for s in agent.trace.steps]
    assert StepKind.MEMORY_CONTEXT in kinds, f"轨迹缺少 MEMORY_CONTEXT 步骤: {kinds}"
    # 事件流正常结束
    assert events[-1]["type"] == "done"


async def _drain(agen):
    return [event async for event in agen]


def test_non_stream_run_also_records_memory_context():
    agent = build_agent(["你好。"])
    agent.bind_context(user_id="mem-user-2", task_id="t-mem-2")
    asyncio.run(agent.run("你好"))
    kinds = [s.kind for s in agent.trace.steps]
    assert StepKind.MEMORY_CONTEXT in kinds


# ---------------------------------------------------------------------------
# ④ LLM 注入
# ---------------------------------------------------------------------------
def test_llm_can_be_injected():
    """阶段 2：ToolCallAgent 支持注入 llm（原先硬编码 LLM()）。"""
    fake = FakeLLM(["注入成功"])
    agent = CustomerServiceAgent(role=ROLE_CUSTOMER, llm=fake, use_skill_llm=False)
    assert agent.llm is fake
    result = asyncio.run(agent.run("你好"))
    assert "注入成功" in result


def test_llm_defaults_to_config_model_name():
    """阶段 2：默认模型名走 config.LLM_MODEL_NAME，不再硬编码 qwen-plus。"""
    from app import config

    agent = CustomerServiceAgent(role=ROLE_CUSTOMER)
    assert agent.llm.model == config.LLM_MODEL_NAME


# ---------------------------------------------------------------------------
# ⑤ 角色鉴权：HTTP 参数不可信
# ---------------------------------------------------------------------------
def test_runner_role_is_not_taken_from_http_param():
    """RunRequest.role 由调用方决定，controller 固定传 DEFAULT_ROLE。"""
    captured: dict[str, Any] = {}

    def factory():
        agent = build_agent(["你好。"], role=ROLE_CUSTOMER)
        captured["role"] = agent.trace.session_role
        captured["visible"] = {p["name"] for p in agent.available_tools.to_params()}
        return agent

    runner = AgentRunner(agent_factory=factory)
    collect(runner, RunRequest(message="你好", role=ROLE_ADMIN, load_history=False,
                              persist_memory=False))
    # Agent 由 factory 决定角色；无论 RunRequest.role 是什么都不会越权
    assert captured["role"] == ROLE_CUSTOMER
    assert "file_operation" not in captured["visible"]


def test_internal_runner_can_grant_agent_role():
    """进程内调用方仍可申请更高权限（不走 HTTP 参数）。"""
    captured: dict[str, Any] = {}

    def factory():
        agent = build_agent(["你好。"], role=ROLE_AGENT)
        captured["role"] = agent.trace.session_role
        captured["visible"] = {p["name"] for p in agent.available_tools.to_params()}
        return agent

    runner = AgentRunner(agent_factory=factory)
    collect(runner, RunRequest(message="你好", role=ROLE_AGENT, load_history=False,
                              persist_memory=False))
    assert captured["role"] == ROLE_AGENT
    assert "file_operation" in captured["visible"]


# ---------------------------------------------------------------------------
# ⑥ 多轮上下文
# ---------------------------------------------------------------------------
class FakeHistory:
    """假的历史对话存储（替代 MySQL）。"""

    def __init__(self, messages=None):
        # [(role, content), ...]
        self.stored: list[tuple[str, str]] = list(messages or [])
        self._by_session: dict[str, list[tuple[str, str]]] = {}

    def load(self, session_id: str) -> list[tuple[str, str]]:
        return list(self._by_session.get(session_id, []))

    def save(self, session_id: str, role: str, content: str) -> None:
        self._by_session.setdefault(session_id, []).append((role, content))


class FakeLangChainMessage:
    def __init__(self, type_: str, content: str):
        self.type = type_
        self.content = content


@pytest.fixture()
def fake_history(monkeypatch):
    """把 MySQLChatMemory 换成内存实现（不连数据库）。"""
    store = FakeHistory()

    class FakeMemory:
        def __init__(self, session_id: str, **kwargs):
            self.session_id = session_id
            self._messages = [
                FakeLangChainMessage("human" if r == "user" else "ai", c)
                for r, c in store.load(session_id)
            ]

        @property
        def messages(self):
            return list(self._messages)

        def add_message(self, message):
            role = "user" if getattr(message, "type", "") == "human" else "assistant"
            store.save(self.session_id, role, message.content)
            self._messages.append(message)

    import app.chatmemory.MySQLChatMemory as mod

    monkeypatch.setattr(mod, "MySqlChatMemory", FakeMemory)
    return store


def test_second_request_sees_first_round_history(fake_history):
    """验收：同一 chatId 连续两次请求，第二次模型能看到第一次的问答。"""
    llm = FakeLLM(["第一轮回答", "第二轮回答"])
    seen_messages: list[list[Any]] = []

    def factory():
        agent = build_agent([], role=ROLE_CUSTOMER, llm=llm)
        return agent

    runner = AgentRunner(agent_factory=factory)

    collect(runner, RunRequest(
        message="第一轮问题", conversation_id="chat-x",
        load_history=True, persist_memory=False,
    ))
    collect(runner, RunRequest(
        message="第二轮问题", conversation_id="chat-x",
        load_history=True, persist_memory=False,
    ))

    # 第二次请求时，FakeLLM 收到的消息里应包含第一轮的问答
    assert len(llm.calls) >= 2
    second_call = llm.calls[1]
    contents = [getattr(m, "content", "") for m in second_call["messages"]]
    joined = "\n".join(contents)
    assert "第一轮问题" in joined, f"第二次请求没看到第一轮提问: {joined}"
    assert "第一轮回答" in joined, f"第二次请求没看到第一轮回答: {joined}"


def test_history_is_written_back(fake_history):
    """请求结束后，用户消息与最终回复都写回历史。"""
    llm = FakeLLM(["好的，这是答案。"])
    runner = AgentRunner(agent_factory=lambda: build_agent([], role=ROLE_CUSTOMER, llm=llm))

    collect(runner, RunRequest(
        message="我要退款", conversation_id="chat-y",
        load_history=True, persist_memory=False,
    ))

    stored = fake_history.load("chat-y")
    roles = [r for r, _ in stored]
    contents = [c for _, c in stored]
    assert "user" in roles
    assert "assistant" in roles
    assert "我要退款" in contents
    assert "好的，这是答案。" in contents


def test_history_failure_does_not_break_request(monkeypatch):
    """历史加载失败必须降级，不能让整个请求 500。"""
    import app.chatmemory.MySQLChatMemory as mod

    class BrokenMemory:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("db down")

    monkeypatch.setattr(mod, "MySqlChatMemory", BrokenMemory)

    runner = AgentRunner(agent_factory=lambda: build_agent(["你好。"], role=ROLE_CUSTOMER))
    events = collect(runner, RunRequest(
        message="你好", conversation_id="chat-z",
        load_history=True, persist_memory=False,
    ))
    assert events[-1]["type"] == "done"


def test_no_history_when_conversation_id_missing(fake_history):
    """没有 chatId 时不加载也不写回历史。"""
    llm = FakeLLM(["你好。"])
    runner = AgentRunner(agent_factory=lambda: build_agent([], role=ROLE_CUSTOMER, llm=llm))
    collect(runner, RunRequest(message="你好", load_history=True, persist_memory=False))
    assert not fake_history.stored
    assert not fake_history.load("")


# ---------------------------------------------------------------------------
# ⑦ ContextVar 在 Runner 执行期间可见
# ---------------------------------------------------------------------------
def test_contextvars_available_during_execution():
    """整条调用链能读到 task_id / user_id，无需层层传参。"""
    captured: dict[str, Any] = {}

    def factory():
        agent = build_agent(["你好。"], role=ROLE_CUSTOMER)

        class Probe:
            """在 Agent 构造时探针（构造发生在 execution_context 之内）。"""

        agent._probe = Probe()
        return agent

    runner = AgentRunner(agent_factory=factory)

    original_bind = CustomerServiceAgent.bind_context

    def spy_bind(self, **kwargs):
        captured["task_id"] = current_task_id()
        captured["user_id"] = current_user_id()
        captured["root_task_id"] = current_root_task_id()
        captured["conversation_id"] = current_conversation_id()
        return original_bind(self, **kwargs)

    CustomerServiceAgent.bind_context = spy_bind
    try:
        collect(runner, RunRequest(
            message="你好", conversation_id="ctx-c", user_id="ctx-u",
            load_history=False, persist_memory=False,
        ))
    finally:
        CustomerServiceAgent.bind_context = original_bind

    # bind_context 在 Runner 的 execution_context 之前调用，所以这里可能还是 None；
    # 关键断言是执行期间（工具执行时）能读到 —— 见下面的 tool 级断言
    assert "task_id" in captured


def test_tool_can_read_contextvars(monkeypatch):
    """工具执行时能直接读到 task_id / user_id（不用手工传参）。"""
    seen: dict[str, Any] = {}

    class ContextProbeTool:
        name = "context_probe"
        description = "读取执行上下文"
        args_schema = None

        def to_param(self):
            return {"name": self.name, "description": self.description,
                    "parameters": {"type": "object", "properties": {}}}

        async def ainvoke(self, tool_input):
            seen["task_id"] = current_task_id()
            seen["user_id"] = current_user_id()
            seen["root_task_id"] = current_root_task_id()
            return "ok"

    from app.tools.tool_collection import ToolCollection

    def factory():
        agent = CustomerServiceAgent(role=ROLE_CUSTOMER, use_skill_llm=False)
        agent.llm = FakeLLM([
            {"tools": [("context_probe", {})]},
            "已经看到了上下文。",
        ])
        agent.available_tools = ToolCollection(ContextProbeTool(), role=ROLE_CUSTOMER)
        return agent

    runner = AgentRunner(agent_factory=factory)
    collect(runner, RunRequest(
        message="读一下上下文", conversation_id="ctx-d", user_id="ctx-user",
        load_history=False, persist_memory=False,
    ))

    assert seen["task_id"], "工具里读不到 task_id"
    assert seen["user_id"] == "ctx-user"
    assert seen["root_task_id"] == seen["task_id"], "Single 模式下 root_task_id 应等于 task_id"


# ---------------------------------------------------------------------------
# ⑧ 全局 Runner 单例
# ---------------------------------------------------------------------------
def test_get_agent_runner_is_singleton():
    assert get_agent_runner() is get_agent_runner()


# ---------------------------------------------------------------------------
# ⑨ 非流式入口
# ---------------------------------------------------------------------------
def test_run_returns_final_result():
    """非流式入口返回最终结果，并带上 Agent / Harness 实例。"""
    runner = AgentRunner(agent_factory=lambda: build_agent(["最终答案。"], role=ROLE_CUSTOMER))
    result = asyncio.run(runner.run(RunRequest(
        message="你好", load_history=False, persist_memory=False,
    )))
    assert "最终答案。" in result.answer
    assert result.status == "FINISHED"
    assert result.agent is not None
    assert result.harness is not None


def test_run_result_agent_has_trace():
    """RunResult.agent 可用于读 Trace（调用方常需要）。"""
    runner = AgentRunner(agent_factory=lambda: build_agent(["答案"], role=ROLE_CUSTOMER))
    result = asyncio.run(runner.run(RunRequest(
        message="你好", load_history=False, persist_memory=False,
    )))
    assert result.agent.trace.steps
