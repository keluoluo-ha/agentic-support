# 企业智能客服 Agent（agentic-support）

> 个人独立开发 · 企业级智能客服系统 Python 版
> 手写 ReAct Agent + Skill 路由 + 工具权限治理 + 三层记忆 + RAG 统一检索 + 双层评测体系

---

## 项目简介

这是一个面向**企业客服**场景的 AI Agent 系统。用户以客户身份与客服 Agent 进行多轮对话，
系统会按需**选择 Skill**（客服规范 / 日常咨询 / 文件处理）、
**检索客服知识库**（pgvector + 自适应阈值 + 引用标注）、
**调用工具**（受角色权限管控）、**注入记忆**（客户上下文 + 长期记忆 + token 预算短期窗口），
并产出完整的**执行轨迹**（Trace）供审计与离线评测。

工程上从"能跑"做到了"**可解释、可度量、可回归**"：

- 每次执行都有结构化 Trace（只记决策，不记思维链，全部脱敏）；
- 每次改动都能用评测集量化影响，**区分"修好了"和"打坏了"**；
- 失败能被自动归因到**具体阶段和具体文件**，而不是只说"这次没过"。

> **2026-12 改造说明**：本项目由「情感陪伴 Agent」重构为企业客服 Agent。
> 情感业务（情感画像 / 恋爱知识库 / 情感关怀闭环 / 情感 Skill）已整体移除，
> 详见 [`docs/multi_agent_upgrade/REFACTOR_PROMPT.md`](docs/multi_agent_upgrade/REFACTOR_PROMPT.md)。

---

## 核心能力

| 模块 | 说明 |
|---|---|
| 🧠 手写 ReAct Agent | `BaseAgent → ReActAgent → ToolCallAgent → CustomerServiceAgent`，未使用 LangChain AgentExecutor |
| 🎯 Skill 路由 | 规则通道（零 LLM 调用）+ LLM 择优 + **reconcile 裁决** + 自动降级；Skill 配置文件驱动、**新增无需改代码**；客服 Skill **独立根目录隔离**；**四段式回答结构** |
| 🔐 工具权限治理 | 按角色（customer / agent / admin）过滤工具可见性，越权工具模型**根本看不到**；文件工具工作目录隔离 + 敏感文件黑名单；**无 `terminal` 工具**；**HTTP 请求参数 `role` 不可信，一律最低权限** |
| 🧩 执行控制层 | 轻量 Harness：步数上限、工具次数、单次超时、总超时、任务取消、检查点复用 |
| 🚪 统一执行入口 | `AgentRunner` 收拢构造/落库/SSE/持久化；ContextVar 贯穿 task_id / user_id，子 Agent 自动继承 |
| 📝 提示词注册表 | 提示词外置为 **YAML + 版本 + 契约**，哈希入 Trace；**AgentFactory** 按配置装配 Agent |
| 🧠 记忆治理 | 长期记忆写入前**脱敏 + 实时业务事实过滤 + 冲突按来源优先级裁决** |
| 🧩 业务 Port 层 | 5 个 Port（客户/商品/订单/物流/审计）+ Mock 适配器；**归属校验与掩码在 Port 层** |
| 🔒 双向护栏 | **输入**拦注入与危险命令，**输出**脱敏 + 外部内容打"不可信资料"标记；拦截**不抛 500** |
| 💬 多轮上下文 | 按 `chatId` 加载最近 6 轮历史 + 请求结束写回，模型能记住上一轮说了什么 |
| 💾 三层记忆 | 短期 token 预算窗口 + 长期情景/语义记忆（MySQL 独立表）+ **可插拔客户上下文（脱敏摘要）** |
| 📚 RAG 统一检索 | 自适应相似度阈值（0.30 → 0.15 → 0.05）、多集合覆盖、内容去重、引用标注 |
| 🎫 工单事件闭环 | RabbitMQ 事件驱动：会话结束建工单 → SLA 超时催办 → 工单关闭满意度回访（幂等 + 死信兜底） |
| 📊 双层评测体系 | 规则层（确定性事实）+ LLM-as-Judge（主观质量四维度），**LLM 不可用自动降级且不伪装** |
| 🚫 硬失败条件 | 编造政策 / 未确认就执行写操作 / 泄露他人信息 / 索取验证码 / 越权工具 —— **命中即判失败，不被 Judge 高分抵消** |
| 🔍 失败归因 | 阶段（Where）+ 根因（Why）两级定位，每个根因给出证据、排查方向、**建议改动的文件** |
| 📈 回归对比 | 基线 vs 当前：自动区分 fixed / broken，可接 CI 门禁 |
| 🌍 Web API | FastAPI，SSE 流式协议（前端 `ai-love-uniapp`），轨迹/任务可观测接口 |

---

## 技术栈

| 类别 | 技术 |
|---|---|
| 语言 | Python 3.10+ |
| Web | FastAPI + Uvicorn + SSE |
| LLM | 通义千问 qwen-plus（`app/llm.py` 自建封装，含重试 + token 统计 + 顾问拦截器） |
| Agent | **自研** ReAct 状态机 + 轻量 Harness + Skill 路由 |
| 向量库 | PostgreSQL 17 + pgvector |
| 业务库 | MySQL 8（SQLAlchemy + PyMySQL） |
| 消息队列 | RabbitMQ（pika） |
| 校验 | Pydantic v2 |

> **零新增框架依赖**：没有 LlamaIndex / Mem0 / Casbin / tiktoken / LangChain AgentExecutor。
> 全部能力在现有 SQLAlchemy + pgvector + 常量表之上实现。

---

## 快速开始

### 1. 环境准备

- Python 3.10+
- MySQL 8.0（业务库 + 对话记忆 + 长期记忆）
- PostgreSQL 17 + pgvector（RAG 向量库）
- RabbitMQ（工单事件异步链路，可选）

### 2. 安装依赖

```bash
pip install -r requirements.txt
```

### 3. 配置 `.env`

参考 `app/config.py`：

```env
DASHSCOPE_API_KEY=sk-xxxx
LLM_MODEL_NAME=qwen-plus

MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_USER=root
MYSQL_PASSWORD=xxxx
MYSQL_DATABASE=supportagent

PG_HOST=127.0.0.1
PG_PORT=5432
PG_USER=postgres
PG_PASSWORD=xxxx
PG_DB=ai_agent_support

SEARCH_API_KEY=xxxx
RABBITMQ_URL=amqp://admin:xxxx@127.0.0.1:5672/
```

### 4. 启动

```bash
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

接口文档：http://127.0.0.1:8000/docs

> MySQL 为强依赖（启动自动建表）；RabbitMQ / pgvector 为延迟连接，
> 未启动时仅相关接口不可用，不影响服务整体启动。

---

## 目录结构

```
├── app/
│   ├── main.py                 # FastAPI 入口
│   ├── config.py               # 环境变量配置
│   ├── agent/                  # ★ 执行层
│   │   ├── base.py             #   执行循环 + 状态管理
│   │   ├── react_agent.py      #   ReAct 状态机
│   │   ├── toolcall_agent.py   #   工具执行 + Skill 注入
│   │   ├── customer_service_agent.py  #   业务装配（客服人设 + 客服 Skill 根）
│   │   ├── runner.py           #   ★ AgentRunner：统一执行入口
│   │   ├── context.py          #   ★ ContextVar：task_id / user_id 贯穿
│   │   ├── harness.py          #   执行控制（步数/超时/取消/检查点）
│   │   ├── state.py            #   统一执行状态
│   │   ├── trace.py            #   执行轨迹（脱敏）
│   │   ├── exceptions.py       #   异常分类与稳定错误码
│   │   ├── checkpoint.py       #   检查点
│   │   ├── task_store.py       #   任务持久化
│   │   ├── trace_store.py      #   轨迹持久化
│   │   ├── run_state_store.py  #   续跑状态
│   │   └── factory.py          #   ★ AgentFactory：按配置装配 Agent
│   ├── prompt_templates/       # ★ 提示词 YAML（id / version / 契约）
│   ├── prompts_registry.py     # ★ 提示词注册表（加载 + 哈希 + 降级）
│   ├── ports/                  # ★ 业务 Port 层（5 个 Port + Mock 适配器）
│   ├── guardrails/             # ★ 双向护栏（输入注入 / 输出脱敏与打标）
│   ├── skills/                 # ★ Skill 系统（客服 Skill 独立根目录）
│   ├── tools/                  # ★ 工具集 + 注册表与权限治理（无 terminal）
│   ├── memory/                 # ★ 三层记忆 + Profile Provider + 记忆治理
│   ├── rag/                    # RAG 检索 + 统一检索层 + 编排层 + 索引器 + 离线评测
│   ├── chatmemory/             # File / MySQL 对话记忆
│   ├── mq/                     # RabbitMQ 工单事件、发布者、消费者
│   ├── services/               # 业务服务层
│   ├── domain/                 # 领域逻辑
│   ├── controller/             # 路由（对话 / 文件）
│   └── db/                     # SQLAlchemy 模型与会话
├── evaluation/                 # ★ 评测体系（规则 + Judge + 归因 + 回归）
├── scripts/                    # 离线演示脚本 + 数据迁移脚本
├── tests/                      # 单元 + 集成 + 端到端测试
├── ARCHITECTURE.md             # ★ 架构文档（数据流 / 设计决策 / 阶段索引）
└── requirements.txt
```

---

## 测试

```bash
python -m pytest tests/ -q
```

**全部使用 Mock，零真实付费调用。**

| 文件 | 覆盖 |
|---|---|
| `test_agent_execution.py` | 执行循环、状态机、异常分类 |
| `test_harness.py` / `test_harness_api.py` | 执行控制、取消、超时、检查点 |
| `test_skills.py` / `test_skill_*_integration.py` / `test_skill_api.py` | Skill 路由、指令注入、**客服 Skill 根目录隔离** |
| `test_tool_registry.py` / `test_tool_audit.py` / `test_tool_role_*.py` | 工具权限、文件安全、审计、**terminal 不可达**、**HTTP role 参数被忽略** |
| `test_agent_runner.py` | **AgentRunner / ContextVar / 多轮上下文 / 提示词哈希** |
| `test_agent_factory.py` | **AgentFactory 按配置装配 Agent** |
| `test_prompts_registry.py` | **提示词 YAML 解析 / 哈希 / 降级回退** |
| `test_memory*.py` | 三层记忆、DB 集成、持久化、**客户上下文脱敏**、**记忆治理** |
| `test_rag_retriever.py` / `test_rag_eval.py` / `test_rag_orchestrator.py` / `test_rag_indexer.py` | 统一检索、客服知识库离线评测、**编排层**、**索引分类元数据** |
| `test_business_tools.py` / `test_business_e2e.py` | **11 个业务工具**、Port 归属校验、掩码、统一返回格式、审计 |
| `test_guardrails.py` | 输入注入/危险命令拦截、输出脱敏与打标、Trace 记录 |
| `test_evaluation.py` / `test_attribution_regression.py` | 评测规则、Judge、**硬失败条件**、归因、回归对比 |
| `test_e2e_integration.py` | **全链路联调**（SSE → Agent → Skill → 工具 → 记忆 → Trace → 评测） |

---

## 评测与回归

```bash
# 离线评测（LLM 不可用时 Judge 自动降级为规则打分，报告会明确标注）
python -m evaluation.run_eval --offline

# 回归对比：与基线快照比对，区分"修好了"和"打坏了"
python -m evaluation.run_eval --offline --name current \
    --baseline evaluation_reports/baseline.snapshot.json
```

产物：`evaluation_reports/*.md` + `*.json`

详见 [`evaluation/README.md`](evaluation/README.md)。

---

## 文档索引

| 文档 | 内容 |
|---|---|
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | 整体架构、数据流、关键设计决策、阶段索引 |
| [`docs/multi_agent_upgrade/REFACTOR_PROMPT.md`](docs/multi_agent_upgrade/REFACTOR_PROMPT.md) | **客服化改造任务书**（分阶段实施计划与验收标准） |
| [`evaluation/README.md`](evaluation/README.md) | 评测体系：双层评测、硬失败条件、降级机制、归因、回归对比 |
| [`app/skills/README.md`](app/skills/README.md) | Skill 系统设计与扩展指南（含客服根目录隔离） |
| [`app/tools/README.md`](app/tools/README.md) | 工具注册表、角色权限、文件安全 |
| [`app/memory/README.md`](app/memory/README.md) | 三层记忆体系 + Profile Provider |
| [`app/rag/README.md`](app/rag/README.md) | RAG 统一检索层与客服离线评测 |
| [`app/ports/README.md`](app/ports/README.md) | **业务 Port 层**：归属校验、掩码、统一返回格式、审计 |
| [`app/guardrails/README.md`](app/guardrails/README.md) | **护栏**：输入拦截、输出脱敏与"不可信资料"标记 |
| [`十阶段改造总结.md`](十阶段改造总结.md) | 历史改造总结（情感时代） |
| [`项目总结与面试准备.md`](项目总结与面试准备.md) | 简历与面试问答 |

---

## 作者

- **克洛洛哈**（[GitHub](https://github.com/keluoluo-ha)）
