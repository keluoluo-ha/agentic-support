# 客服化重构 · 阶段 2 汇报

> 任务书：`docs/multi_agent_upgrade/REFACTOR_PROMPT.md` 阶段 2
> 范围：2.1 ~ 2.5 + 测试 + 文档
> 日期：2026-12-07

---

## 一、结论

阶段 2 **全部完成**，验收标准逐条通过。

| 验收项 | 结果 |
|---|---|
| 同一 `chatId` 连续两次请求，第二次模型能看到第一次的问答 | ✅ 已验证 |
| 流式请求的轨迹中出现记忆上下文步骤 | ✅ `MEMORY_CONTEXT` **始终**记录 |
| 传 `role=developer` 无法获得 `terminal` | ✅ 且**任何** role 参数都被忽略 |
| 全部测试通过 | ✅ **382 passed, 8 skipped, 0 failed** |

> **迁移脚本未执行** —— 按你的要求保留，旧项目仍需用到。
> `scripts/migration_s4_drop_emotional_data.sql` /
> `.pg.sql` / `migration_s4_drop_emotional_queues.py` 已就绪，随时可手动执行。

---

## 二、逐条交付

### 2.1 `run_stream` 补 `load_memory_context()` + Trace

**问题**：非流式 `run()` 调了 `load_memory_context()`，流式 `run_stream()` **漏了**。
后果有两个：

1. SSE 请求（**生产主链路**）根本不加载长期记忆和客户上下文；
2. 两条路径行为不一致 —— 同一套代码两个语义。

**修复**：`app/agent/base.py` 的 `run_stream()` 在 `on_user_input()` 之后
补上 `load_memory_context()` 调用。

**顺带修复**：原先 `load_memory_context()` 只在 `context.text` **非空**时
才记录 `MEMORY_CONTEXT` 步骤。这导致"没有长期记忆"时轨迹里**看不到**这一步 ——
无法区分"没加载"和"加载了但为空"。现在**始终**记录，并用 `extra` 标注原因：

```python
extra={"chars": 0, "skipped": True, "reason": "no_user_id"}
extra={"chars": 0, "degraded": True, "reason": "build_failed"}
```

### 2.2 `ToolCallAgent` 支持 `llm=None` 注入

**问题**：`self.llm = LLM()` 把模型名硬编码为 `"qwen-plus"`，
`config.LLM_MODEL_NAME` 形同虚设 —— 改环境变量不生效。

**修复**：

```python
# app/agent/toolcall_agent.py
def __init__(self, tools: ToolCollection, llm: LLM | None = None):
    ...
    self.llm = llm if llm is not None else LLM(model=config.LLM_MODEL_NAME)
```

`CustomerServiceAgent` 同步透传 `llm=`。

**附带**：`CustomerServiceAgent` 新增 `use_skill_llm: bool = True` 参数。
原先关闭 Skill LLM 通道只能靠 `agent.skill_selector.use_llm = False`
在构造**之后**改；现在可以在构造时关掉 —— 测试注入 FakeLLM 时必须关，
否则 Skill 路由会"吃掉"脚本队列里的第一个响应。

### 2.3 新增 `AgentRunner`

新建 `app/agent/runner.py`，把原先散在 `manus_controller.chat_stream` 里的
5 件事收敛到一处：

| 原位置 | 新位置 |
|---|---|
| 构造 Agent | `AgentRunner._build_agent` |
| 构造 Harness | `AgentRunner.run_stream` |
| 任务落库 | `AgentRunner.run_stream` |
| SSE 事件转换 | **留在 controller**（只做协议转换） |
| 结束持久化 | `AgentRunner._persist_*` |

**多轮上下文**（本次最重要的用户可见改进）：

```
请求开始 → 按 chatId 从 chat_message 读最近 6 轮 → 注入 Agent 短期记忆
请求结束 → 把本轮用户消息 + 最终回复写回 chat_message
```

用的是**已有的短期记忆**（`BudgetedMemory`），不是长期记忆表 ——
长期记忆存"稳定偏好"，多轮上下文是"本次会话的最近内容"，语义不同，
混在一起会导致上下文被截断得莫名其妙。

**实测**（`chatId=chat-verify`）：

```
第二次调用看到的消息：
  [user     ] 我的订单到哪了？        ← 第一轮提问
  [assistant] 第一轮的回答：您的订单在处理中。  ← 第一轮回答
  [user     ] 还需要多久？             ← 本轮提问

历史写回：
  [user     ] 我的订单到哪了？
  [assistant] 第一轮的回答：您的订单在处理中。
  [user     ] 还需要多久？
  [assistant] 第二轮的回答：是的，还在处理中。
```

### 2.4 移除对请求参数 `role` 的信任 ⚠️ 安全修复

**问题**：`?role=admin` 让**客户端可以自行声明自己的权限** —— 这等于没有权限控制。
虽然阶段 1 已移除 `terminal`，但文件写入类工具（`file_operation` /
`pdf_generate` / `resource_download`）仍可越权。

**方案**：鉴权接入前，所有外部请求一律按**最低权限**（customer）执行。

```python
# 改造前
agent = CustomerServiceAgent(role=normalize_role(role))   # ← 参数说了算

# 改造后
agent = CustomerServiceAgent(role=DEFAULT_ROLE)           # ← 固定最低权限
```

`role` 参数**保留在 HTTP 签名里**（前端还在传，删了会破坏），
但值被忽略并记一条 warning 便于发现异常调用。

需要更高权限的调用方（内部服务、坐席工作台）走**进程内调用**，
直接给 `AgentRunner` 传 `role=` —— 不经过 HTTP 查询参数。

**实测**：

```
HTTP role=None       -> 实际角色=customer  写工具可见=False
HTTP role=admin      -> 实际角色=customer  写工具可见=False
HTTP role=agent      -> 实际角色=customer  写工具可见=False
HTTP role=developer  -> 实际角色=customer  写工具可见=False
HTTP role=superuser  -> 实际角色=customer  写工具可见=False
```

### 2.5 ContextVar 贯穿 + 提示词哈希

**新建 `app/agent/context.py`**：

```python
with execution_context(task_id=run_id, user_id=uid, root_task_id=run_id):
    ...  # 整条调用链的任何位置都能 current_task_id()
```

选 ContextVar 而不是全局变量，两个决定性理由：

| 性质 | 普通全局变量 | ContextVar |
|---|---|---|
| 异步隔离 | ❌ 并发请求会串号 | ✅ 每个 Task 各自一份 |
| 隐式传递 | ✅ | ✅ 不改函数签名 |

`root_task_id`（根任务）与 `task_id`（当前任务）分层：
Single Agent 模式两者相同；Multi Agent 模式（阶段 5）子 Agent 的 `task_id` 不同
但 `root_task_id` 继承自父级 —— 按根任务聚合轨迹时跨多层仍能串起来。

**提示词哈希**：`AgentTrace` 的 MODEL_CALL 步骤新增 `prompt_hash`
（SHA-256 前 16 位），由 system prompt + 记忆上下文 + Skill 指令 +
next/rereading prompt 计算。

> **只存哈希不存内容** —— 提示词可能含业务信息，存进 Trace 等于复制一份数据出去；
> 哈希既能回答"变没变"，又不泄露内容。
> 分隔符 `\x00` 保证 `"ab"+"c"` 与 `"a"+"bc"` 不撞哈希。

---

## 三、新增测试

`tests/test_agent_runner.py` —— **20 条**，全部离线：

| 组 | 覆盖 |
|---|---|
| ① ContextVar | 设置/还原、异常安全、嵌套继承、**并发异步隔离** |
| ② 提示词哈希 | 稳定性、边界不撞哈希、Trace 记录 |
| ③ 记忆上下文 | 流式/非流式**都**有 `MEMORY_CONTEXT` 步骤 |
| ④ LLM 注入 | 可注入、默认走 `config.LLM_MODEL_NAME` |
| ⑤ 角色鉴权 | RunRequest.role 不越权、进程内可申请更高权限 |
| ⑥ 多轮上下文 | **第二次能看到第一次**、写回、**加载失败降级**、无 chatId 不加载 |
| ⑦ ContextVar 可见性 | **工具执行时能读到 task_id / user_id** |
| ⑧ 单例 | `get_agent_runner()` 是单例 |

---

## 四、既有测试的调整

阶段 2 改变了三处既有行为，对应测试必须同步 —— **不是把断言改松，而是改对**：

| 测试 | 原断言 | 新断言 | 原因 |
|---|---|---|---|
| `test_tool_role_api.py::test_chat_agent_role_has_write_tools` | `role=agent` → 有 `file_operation` | `role=agent` → **无** `file_operation` | 参数不可信 |
| `test_tool_role_audit.py::test_trace_records_agent_role` | 落库 `agent` | 落库 `customer` | 同上 |
| `test_tool_role_audit.py::test_trace_records_admin_role` | 落库 `admin` | 落库 `customer` | 同上 |

另加一条**新**测试守住"审计不能撒谎"：
`test_internal_agent_records_its_real_role` —— 进程内构造的 Agent 仍如实记录
自己的真实角色（`admin` 就记 `admin`），只是 HTTP 层不给这个权力。

其余测试的注入点从 `controller.CustomerServiceAgent` 迁移到
`runner._agent_factory`（Agent 构造逻辑已收敛到 Runner）。

---

## 五、顺带修的问题

| 问题 | 修复 |
|---|---|
| `MEMORY_CONTEXT` 步骤只在有内容时记录 | 始终记录，`extra` 标注 `skipped` / `degraded` 及原因 |
| `load_memory_context` 遇 `user_id` 为空直接 return，不留痕 | 同样留痕（`reason=no_user_id`） |
| Skill LLM 通道只能事后关 | 新增 `use_skill_llm` 构造参数 |
| `run()` 里 `agent` 变量声明了但没赋值（`run()` 非流式） | `RunResult.agent` 补齐 |

---

## 六、下一阶段预告（阶段 3：Single Agent 客服化完善）

| 编号 | 内容 |
|---|---|
| 3.1 | `CustomerServiceAgent` 工具集/提示词/Skill 由 `AgentFactory` 按配置装配；`app/prompts.py` 拆成**提示词注册表 + YAML**（带 `id / version / output_contract`，加载时算 `prompt_hash` 入 Trace） |
| 3.2 | 客服 Skill 扩充为**账号与账单 / 订单与售后 / 商品咨询**；`SkillSelector` 增加**规则与模型 reconcile**（规则强命中不被低置信度模型推翻）；识别**跨域问题**并向控制器返回"建议切 Multi 模式"信号 |
| 3.3 | 长期记忆写入前**治理**：脱敏 → 冲突检测 → 按来源优先级（规则 > 会话 > 客户 > 全局）合并；**禁止**把订单状态/库存/运单号/余额等实时业务事实写入长期记忆 |
| 3.4 | `UnifiedRetriever` 外补一层**轻量 RAG 编排**：查询计划 → 查询改写 → 检索 → 重排 → 答案结构化；答案固定输出 `conclusion / key_rules / suggested_actions / coverage_note` 四段 |
| 3.5 | 客服知识集合按"售后政策 / 产品说明 / 产品常见问题"整理，索引脚本按集合隔离，**不得清空其他集合** |

> **3.3 值得单独提醒**：现在长期记忆会把对话里的稳定偏好写进去。
> 阶段 3 要加"实时业务事实"黑名单 —— 否则"我的订单号是 X"会被记进长期记忆，
> 下一轮当成事实复用，而订单状态早就变了。这是客服系统里很容易踩的坑。
