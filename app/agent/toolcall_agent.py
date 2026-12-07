"""Tool-calling Agent：把 LLM 的 function calling 接到工具执行上。

第二阶段修复清单（对应第一阶段审查报告 C1~C6）：
- C1：`resume_with_human_reply` 调用的 `restore_run_state` 已补齐，续跑链路不再崩；
- C2/C3：工具异常不再终止对话，改为分类后回灌 Observation；
- C4：工具参数 JSON 解析加保护，非法 JSON 转成参数错误回灌；
- C5：未知工具名转成 ToolNotFoundError，不再抛裸 KeyError；
- C6：新增模型调用 Token 统计、工具调用次数上限、单步耗时记录；
- 额外：重复的同一工具调用（相同 name+args）会被识别并记录，避免模型空转。

对外接口（run / run_stream / resume_with_human_reply / save_run_state）保持不变，
前端 SSE 协议不变。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from app.agent.exceptions import (
    AgentError,
    ErrorCategory,
    ErrorCode,
    ToolArgumentError,
    ToolNotFoundError,
    classify_exception,
)
from app.agent.run_state_store import AgentRunState, run_state_store
from app.agent.react_agent import ReActAgent
from app.agent.trace import StepKind, StepStatus, hash_prompt, summarize_text
from app import config
from app.llm import LLM
from app.schema import AgentState, Message, ToolCall, Function
from app.skills.loader import SkillLoader
from app.skills.selector import SkillSelection, SkillSelector
from app.tools.tool_collection import ToolCollection

logger = logging.getLogger(__name__)

# 同一工具 + 同一参数的连续重复调用次数上限，超过则视为模型空转
MAX_IDENTICAL_CALLS = 2


class ToolCallAgent(ReActAgent):
    def __init__(self, tools: ToolCollection, llm: LLM | None = None):
        """参数
            tools: 工具集合（内部按角色过滤可见性）。
            llm:   模型客户端。None 时按 `config.LLM_MODEL_NAME` 构造默认实例。

        阶段 2 修复：原先 `self.llm = LLM()` 把模型名硬编码为 "qwen-plus"，
        `config.LLM_MODEL_NAME` 形同虚设；且测试无法注入 FakeLLM。
        """
        super().__init__()
        self.available_tools = tools
        # 会话角色写入 Trace（第五阶段 8.2），便于事后审计"这次执行允许用哪些工具"
        role = getattr(tools, "role", None)
        if role:
            self.trace.session_role = role
        # 阶段 2：模型名走配置，不再硬编码；允许注入（测试用 FakeLLM）
        self.llm = llm if llm is not None else LLM(model=config.LLM_MODEL_NAME)
        self.tool_calls_buffer: list[ToolCall] = []
        self.pending_tool_calls: list[ToolCall] = []
        self._call_signature_counter: dict[str, int] = {}
        # 可选的工具执行器（Harness 注入）。签名：
        #   async (tool_name, args, tool_call_id, step_id) -> (result_text, checkpoint)
        # 为 None 时走默认路径（直接 execute，无超时/重试/检查点）。
        self.tool_executor = None
        # Skill 系统（第四阶段）：可选注入，未注入则完全不影响原有行为
        self.skill_selector: SkillSelector | None = None
        self.skill_loader: SkillLoader | None = None
        self.current_skills: list[str] = []
        self.skill_selection: SkillSelection | None = None

    # -- prompt -------------------------------------------------------------
    def _build_system_msgs(self):
        msgs = []
        if self.system_prompt:
            msgs.append(Message.system_message(self.system_prompt))
        # 阶段 4.7：护栏拦截说明 —— 告诉模型"这条请求已被安全策略拦下"，
        # 让它向用户解释并转向能提供的服务，而不是尝试照做。
        guard_note = getattr(self, "guard_note", None)
        if guard_note:
            msgs.append(Message.system_message(guard_note))
        # 记忆上下文注入（第六阶段）：画像 + 长期记忆
        memory_context = getattr(self, "memory_context", "")
        if memory_context:
            msgs.append(Message.system_message(memory_context))
        # Skill 指令注入（第四阶段）：只有已加载的 Skill 才注入
        skill_context = getattr(self, "skill_context", "")
        if skill_context:
            msgs.append(Message.system_message(skill_context))
        if self.next_prompt:
            msgs.append(Message.system_message(self.next_prompt))
        if getattr(self, "rereading_prompt", None):
            msgs.append(Message.system_message(self.rereading_prompt))
        return msgs

    def attach_prompt_hashes(self, hashes: dict[str, str]) -> None:
        """登记本次执行使用的提示词哈希（阶段 3.1）。

        记入 Trace 后，事后能核对"这次执行用的是哪版提示词"——
        提示词迭代是客服系统的高频操作，没有这个就说不清效果变化
        到底来自哪次改动。
        """
        if hashes:
            self.trace.prompt_hashes = dict(hashes)

    # -- think --------------------------------------------------------------
    async def think(self) -> bool:
        """非流式推理：调 LLM，判断是否要调工具。"""
        sys_msgs = self._build_system_msgs()
        # 短期记忆按 token 预算裁剪（第六阶段 5.1）
        model_messages = self.memory_manager.model_messages()
        started = time.perf_counter()
        try:
            resp, usage = self.llm.ask_tool_with_usage(
                messages=model_messages,
                system_msgs=sys_msgs,
                tools=self.available_tools.to_params(),
            )
        except Exception as exc:
            error = classify_exception(exc)
            self._record_model_step(error=error, elapsed_ms=(time.perf_counter() - started) * 1000)
            raise error
        content = resp.content or ""
        tool_calls = resp.tool_calls or []

        self._record_model_step(
            elapsed_ms=(time.perf_counter() - started) * 1000,
            prompt_chars=sum(len(m.content or "") for m in model_messages),
            completion_chars=len(content),
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
            tool_call_count=len(tool_calls),
        )

        if tool_calls:
            assistant_msg = Message.from_tool_calls(tool_calls, content)
            self.memory.add_message(assistant_msg)
            self.tool_calls_buffer = tool_calls
            return True  # -> 需要执行工具
        self.memory.add_message(Message.assistant_message(content))
        self.last_step_answer = content
        return False

    async def think_stream(self):
        """流式推理：把文本 token 逐个 yield；有工具调用就拼好 buffer。"""
        sys_msgs = self._build_system_msgs()
        # 短期记忆按 token 预算裁剪（第六阶段 5.1）
        model_messages = self.memory_manager.model_messages()
        text_parts: list[str] = []
        tool_calls_dicts = None
        usage_acc = None
        started = time.perf_counter()

        try:
            for kind, payload in self.llm.ask_tool_stream(
                messages=model_messages,
                system_msgs=sys_msgs,
                tools=self.available_tools.to_params(),
            ):
                if kind == "text":
                    text_parts.append(payload)
                    yield payload  # 直接把 token 抛给上层（打字机来源）
                elif kind == "tool_calls":
                    tool_calls_dicts = payload
                elif kind == "usage":
                    usage_acc = payload
        except Exception as exc:
            error = classify_exception(exc)
            self._record_model_step(error=error, elapsed_ms=(time.perf_counter() - started) * 1000)
            raise error

        full_content = "".join(text_parts)

        self._record_model_step(
            elapsed_ms=(time.perf_counter() - started) * 1000,
            prompt_chars=sum(len(m.content or "") for m in model_messages),
            completion_chars=len(full_content),
            prompt_tokens=usage_acc.prompt_tokens if usage_acc else 0,
            completion_tokens=usage_acc.completion_tokens if usage_acc else 0,
            total_tokens=usage_acc.total_tokens if usage_acc else 0,
            tool_call_count=len(tool_calls_dicts or []),
        )

        if tool_calls_dicts:
            calls = [
                ToolCall(id=d["id"], function=Function(name=d["name"], arguments=d["arguments"]))
                for d in tool_calls_dicts
            ]
            self.memory.add_message(Message.from_tool_calls(calls, full_content))
            self.tool_calls_buffer = calls
        else:
            self.memory.add_message(Message.assistant_message(full_content))
            self.last_step_answer = full_content

    def _record_model_step(
        self,
        *,
        elapsed_ms: float = 0.0,
        prompt_chars: int = 0,
        completion_chars: int = 0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        tool_call_count: int = 0,
        error: AgentError | None = None,
    ) -> None:
        """记录一次模型调用的 Trace，并累加 Token 用量。"""
        self.execution.add_tokens(prompt_tokens, completion_tokens)
        self.trace.record(
            StepKind.MODEL_CALL,
            status=StepStatus.FAILED if error else StepStatus.OK,
            model=self.llm.model,
            prompt_chars=prompt_chars,
            completion_chars=completion_chars,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            elapsed_ms=elapsed_ms,
            error_code=str(error.code) if error else None,
            error_category=str(error.category) if error else None,
            error_message=error.message if error else None,
            # 阶段 2：提示词哈希入库 —— 事后可核对"这次执行用的是哪版提示词"
            prompt_hash=hash_prompt(
                self.system_prompt,
                getattr(self, "memory_context", ""),
                getattr(self, "skill_context", ""),
                self.next_prompt,
                getattr(self, "rereading_prompt", None),
            ),
            extra={"tool_call_count": tool_call_count},
        )

    # -- act ----------------------------------------------------------------
    async def act(self) -> str:
        """执行工具：逐个调用，失败转 Observation 回灌，不中断整轮对话。"""
        for tc in self.tool_calls_buffer:
            name = tc.function.name

            # --- 参数解析（C4 修复） ---
            args = self._parse_arguments(tc)

            if name == "ask_human":
                self.state = AgentState.WAITING_FOR_HUMAN
                self.pending_tool_calls = self.tool_calls_buffer[self.tool_calls_buffer.index(tc):]
                return "__ASK_HUMAN__: " + json.dumps(args, ensure_ascii=False)

            # --- 工具调用预算（C6） ---
            self._check_tool_call_budget()

            # --- 重复调用检测 ---
            if self._is_repeated_call(name, args):
                message = (
                    f"[工具调用失败] 错误类型: {ErrorCode.TOOL_UNKNOWN} | "
                    f"原因: 工具 {name} 以完全相同的参数被连续调用 {MAX_IDENTICAL_CALLS} 次仍未成功，"
                    "请停止重复，改为调整参数或换用其它方案。"
                )
                self.update_memory("assistant", f"[重复调用拦截] {name}")
                self.update_memory("user", message)
                self._record_tool_call(name, summarize_text(json.dumps(args, ensure_ascii=False)), "", status="FAILED")
                continue

            started = time.perf_counter()
            try:
                if self.tool_executor is not None:
                    # 走 Harness：带单次超时 + 可恢复错误有限重试 + 检查点复用
                    result_text, _checkpoint = await self.tool_executor(
                        name, args, tool_call_id=tc.id, step_id=self.trace.next_step_id()
                    )
                else:
                    result = await self.available_tools.execute(name, args)
                    result_text = str(result)
            except Exception as exc:
                error = classify_exception(exc, tool_name=name)
                observation = error.to_observation()
                logger.warning("tool failed name=%s code=%s message=%s", name, error.code, error.message)
                # 关键修复：失败原因回灌给模型，模型可以改参数重试
                self.memory.add_message(Message.tool_message(observation, name, tc.id))
                self._record_tool_call(
                    name,
                    summarize_text(json.dumps(args, ensure_ascii=False)),
                    summarize_text(observation),
                    status="FAILED",
                    error=error,
                    elapsed_ms=(time.perf_counter() - started) * 1000,
                    tool_call_id=tc.id,
                )
                continue

            elapsed_ms = (time.perf_counter() - started) * 1000
            self.memory.add_message(Message.tool_message(result_text, name, tc.id))
            self._record_tool_call(
                name,
                summarize_text(json.dumps(args, ensure_ascii=False)),
                summarize_text(result_text),
                status="OK",
                elapsed_ms=elapsed_ms,
                tool_call_id=tc.id,
            )
            self._call_signature_counter.pop(self._signature(name, args), None)

            # Terminate
            if name == "terminate":
                self.state = AgentState.FINISHED
                return result_text

        return None

    def _parse_arguments(self, tc: ToolCall) -> dict[str, Any]:
        """解析工具入参：非法 JSON / 非对象都转成参数错误，不再抛裸异常。"""
        raw = tc.function.arguments or "{}"
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            error = ToolArgumentError("工具参数不是合法 JSON", tool_name=tc.function.name, detail=str(exc))
            self.memory.add_message(Message.tool_message(error.to_observation(), tc.function.name, tc.id))
            self._record_tool_call(
                tc.function.name, summarize_text(raw), summarize_text(error.to_observation()),
                status="FAILED", error=error, tool_call_id=tc.id,
            )
            return {}
        if not isinstance(parsed, dict):
            error = ToolArgumentError("工具参数必须是 JSON 对象", tool_name=tc.function.name)
            self.memory.add_message(Message.tool_message(error.to_observation(), tc.function.name, tc.id))
            self._record_tool_call(
                tc.function.name, summarize_text(raw), summarize_text(error.to_observation()),
                status="FAILED", error=error, tool_call_id=tc.id,
            )
            return {}
        return parsed

    @staticmethod
    def _signature(name: str, args: dict[str, Any]) -> str:
        try:
            payload = json.dumps(args, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            payload = str(args)
        return f"{name}:{payload}"

    def _is_repeated_call(self, name: str, args: dict[str, Any]) -> bool:
        signature = self._signature(name, args)
        count = self._call_signature_counter.get(signature, 0) + 1
        self._call_signature_counter[signature] = count
        return count > MAX_IDENTICAL_CALLS

    # -- Skill ---------------------------------------------------------------
    def attach_skills(self, selector: SkillSelector | None = None, loader: SkillLoader | None = None) -> None:
        """接入 Skill 系统（第四阶段）。不接入则行为完全不变。"""
        self.skill_selector = selector
        self.skill_loader = loader

    async def _run_skill_selection(self, user_input: str) -> SkillSelection | None:
        """异步执行 Skill 选择（规则通道同步，LLM 通道会阻塞，故放线程里跑）。"""
        if self.skill_selector is None:
            return None
        import asyncio

        return await asyncio.to_thread(self.select_skill, user_input)

    async def on_user_input(self, user_input: str) -> None:
        """收到用户输入 -> 选择并加载 Skill（第四阶段）。"""
        await self._run_skill_selection(user_input)

    def select_skill(self, user_input: str, *, context: str = "") -> SkillSelection | None:
        """根据用户输入选择 Skill，并加载其指令。

        选择通道与降级逻辑全在 SkillSelector 里；这里只负责：
        1. 调用选择器；2. 加载指令；3. 写入 Trace；4. 记入统一执行状态。
        """
        if self.skill_selector is None:
            return None

        selection = self.skill_selector.select(user_input, context=context)
        self.skill_selection = selection

        # 阶段 3.2：跨域信号写入执行状态（控制器据此决定是否切 Multi 模式）
        self.execution.is_cross_domain = selection.is_cross_domain
        self.execution.cross_domains = list(selection.rule_domains)
        self.execution.suggested_mode = selection.suggested_mode

        self.trace.record(
            StepKind.SKILL_SELECTION,
            skill_name=selection.skill_name,
            skill_reason=selection.reason[:200],
            extra={
                "channel": selection.channel,
                "confidence": round(selection.confidence, 3),
                "matched_keywords": selection.matched_keywords[:8],
                "candidates": selection.candidates[:8],
                "llm_error": selection.llm_error,
                # 阶段 3.2：reconcile 与跨域信号
                "reconcile_note": selection.reconcile_note,
                "rule_domains": list(selection.rule_domains),
                "is_cross_domain": selection.is_cross_domain,
                "suggested_mode": selection.suggested_mode,
            },
        )

        if not selection.skill_name:
            return selection

        if self.skill_loader is not None:
            loaded = self.skill_loader.load(selection.skill_name)
            if loaded is not None:
                self.current_skills = [loaded.name]
                self.execution.add_skill(
                    loaded.name,
                    version=loaded.version,
                    reason=selection.reason[:120],
                )
                self.trace.selected_skills = list(self.current_skills)
                self.skill_context = self.skill_loader.build_context([loaded])
        return selection

    # -- 运行态持久化 -------------------------------------------------------
    def attach_harness(self, harness: Any) -> None:
        """把 Harness 接进本 Agent：工具执行走 Harness 的超时/重试/检查点通道。"""
        self.tool_executor = harness.execute_tool
        self.max_steps = harness.limits.max_steps
        self.max_tool_calls = harness.limits.max_tool_calls
        self.total_timeout = harness.limits.total_timeout

    def save_run_state(self, run_id: str, chat_id: str | None = None) -> None:
        pending = getattr(self, "pending_tool_calls", [])
        run_state_store.save(AgentRunState(
            run_id=run_id,
            memory=list(self.memory.messages),
            steps=self.current_steps,
            state=self.state,
            pending_tool_calls=[call.model_dump() for call in pending],
            chat_id=chat_id,
        ))

    async def resume_with_human_reply(self, run_id: str, answer: str, chat_id: str | None = None):
        """ask_human 被用户回答后续跑（原实现因缺少 restore_run_state 必崩，见 C1）。"""
        run_state = run_state_store.get(run_id)
        if run_state is None:
            raise LookupError("runId不存在或已过期")
        self.restore_run_state(run_state)
        pending = getattr(self, "pending_tool_calls", [])
        if not pending:
            raise ValueError("该运行当前不在等待人工回答状态")
        human_call = pending[0]
        self.memory.add_message(Message.tool_message(answer, "ask_human", human_call.id))
        self.pending_tool_calls = []
        self.state = AgentState.RUNNING
        async for event in self.run_stream(None, run_id=run_id, chat_id=chat_id or run_state.chat_id):
            if event["type"] == "done" and self.state != AgentState.WAITING_FOR_HUMAN:
                run_state_store.delete(run_id)
            yield event
