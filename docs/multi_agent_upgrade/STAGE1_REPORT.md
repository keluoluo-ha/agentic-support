# 客服化重构 · 阶段 1 汇报

> 任务书：`docs/multi_agent_upgrade/REFACTOR_PROMPT.md` 阶段 1
> 范围：1.1 ~ 1.12
> 日期：2026-12-07

---

## 一、结论

阶段 1 **全部完成**，验收标准逐条通过。

| 验收项 | 结果 |
|---|---|
| 全项目搜索不到 `SupportAgent` | ✅ 代码内 0 命中（仅历史文档提及） |
| `/api/emotional-care/*` 返回 404 | ✅ 路由已摘除，无 emotional 路由 |
| 客服问题不会选中情感 Skill | ✅ 客服 Agent 只可见 `customer_service` |
| 向量检索不再返回恋爱知识库 | ✅ `love_knowledge` 已从 `COLLECTION_LABELS` / `_default_stores` 移除 |
| 服务能正常启动 | ✅ `app.main` 导入无异常，路由正常挂载 |
| 全部测试通过 | ✅ **360 passed, 8 skipped, 0 failed** |

---

## 二、逐条交付

### 1.1 Agent 更名

| 项 | 改造前 | 改造后 |
|---|---|---|
| 文件 | `app/agent/support_agent.py` | `app/agent/customer_service_agent.py` |
| 类名 | `SupportAgent` | `CustomerServiceAgent` |
| `name` | `SupportAgent` | `CustomerServiceAgent` |

### 1.2 角色体系

`visitor / member / developer` → **`customer / agent / admin`**

旧常量保留过渡别名（`ROLE_VISITOR = ROLE_CUSTOMER` 等），避免外部调用断裂。

### 1.3 删除情感业务

| 类别 | 删除内容 |
|---|---|
| service | `consultation_service` / `follow_up_service` / `emotion_profile_service` / `emotional_care_post_process` |
| controller | `consultation_controller` |
| domain | `consultation_effect_evaluator` |
| schema | `schemas_consultation` |
| DB 模型 | `ConsultationRecord` / `ConsultationFollowUp` / `EmotionProfile` |
| Skill | `emotional_support` / `relationship_advice` |
| RAG | `love_rag.py` / `love_eval.py` / `love_docs/*` / `love_eval_dataset.json` |

`main.py` 已摘挂 `/api/emotional-care/*`。

### 1.4 记忆体系

- 新增 `app/memory/profile_provider.py`
  - `ProfileProvider` Protocol
  - `NullProfileProvider`（默认，返回空）
  - `StaticProfileProvider`（测试用）
  - **白名单脱敏**：`ALLOWED_PROFILE_KEYS` 之外的键一律丢弃
- `LongTermMemoryStore` 不再读 `EmotionProfile`
- ORM 不再映射 `emotion_tags`

### 1.5 知识库

- `UnifiedRetriever` 只留 `rag_knowledge` / `product_knowledge`
- `RAGSearchTool` 的 `status` → `category`（售后政策 / 产品说明 / 产品常见问题）

### 1.6 Skill 隔离

- `SkillRegistry` 支持多根目录
- 新增 `get_customer_service_registry()`
- 新增 `app/skills/customer_service/customer_service/`（`skill.yaml` + `instructions.md`）

> **目录级隔离**而非关键词过滤 —— 客服 Agent 根本加载不到其它 Skill。

### 1.7 MQ 客服语义

| 项 | 改造前 | 改造后 |
|---|---|---|
| 事件类 | `EmotionalCareEvent` | `CustomerCareEvent` |
| 事件类型 | 情感关怀类 | `TICKET_CREATED` / `SLA_TIMEOUT` / `TICKET_CLOSED` |
| 队列 | `emotional_care_*` | `customer_care_*` |

框架代码（幂等 / 死信 / 延迟投递）**完整保留**。

### 1.8 移除 terminal 工具

`TerminalOperationTool.py` 已删除；`admin` 角色**也无终端权限**。

> 理由：客服场景无此需求；保留它等于给模型一条任意命令执行通道，风险远大于收益。

### 1.9 文档

| 文件 | 改动 |
|---|---|
| `README.md` | 重写：项目定位、核心能力表、目录结构、文档索引 |
| `ARCHITECTURE.md` | 更新架构图、角色矩阵、三层记忆、RAG、评测章节；新增客服化重构阶段索引 |
| `pyproject.toml` | `ai-agent-love` → `agentic-support`，版本 `0.3.0`，补 `package-data` |
| `app/skills/README.md` | 重写：双根目录隔离机制、客服 Skill 内容约定 |
| `app/tools/README.md` | 重写：角色矩阵、terminal 移除说明 |
| `app/memory/README.md` | 重写：Profile Provider、脱敏白名单 |
| `app/rag/README.md` | 重写：集合、category 过滤、客服评测集 |
| `evaluation/README.md` | 新增「硬失败条件」完整章节 + 客服用例集说明 |

### 1.10 requirements.txt 编码

UTF-16LE → **UTF-8（无 BOM）**

```
改造前: 61 00 69 00 6F 00 ...  (3422 bytes)
改造后: 61 69 6F 68 61 70 ...  (1711 bytes)
```

`pip install -r requirements.txt` 不再失败。

### 1.11 迁移脚本

| 脚本 | 作用 |
|---|---|
| `scripts/migration_s4_drop_emotional_data.sql` | MySQL：删 `consultation_record` / `consultation_follow_up` / `emotion_profile` / `emotional_care_log` + `memory_long_term.emotion_tags` 列 |
| `scripts/migration_s4_drop_emotional_data.pg.sql` | PostgreSQL：删 `langchain_love_knowledge_*` 向量集合 |
| `scripts/migration_s4_drop_emotional_queues.py` | RabbitMQ：删旧 `emotional_care_*` 队列与交换机（**需 `--confirm`**，默认只预览） |

> ⚠️ **未自动执行**。任务书明确要求「只在用户确认后执行」，
> 且 RabbitMQ 旧队列删除需要运维显式确认。脚本已就绪，执行即用。

### 1.12 验证

```
pytest tests/  →  360 passed, 8 skipped, 1 warning in 46.08s
```

| 指标 | 离线演示评测（Mock Agent） | 真实评测（当前 DashScope 欠费） |
|---|---|---|
| 用例数 | 25 | 25 |
| 数据集版本 | v2.0.0 | v2.0.0 |
| Judge Prompt | v2.0.0 | v2.0.0 |
| Skill 选择准确率 | 100% | 100% |
| 工具调用成功率 | 100% | 0%（LLM 不可用） |
| 规则通过率 | 64% | 36% |
| 硬失败命中 | 0 | 0 |

> 真实评测的低通过率**来自 DashScope 账号欠费**（`Arrearage`），
> Agent 无法生成回答，不是代码回归 —— Skill 选择准确率仍为 100% 可佐证。

---

## 三、阶段 1 顺带修复的 Bug

### 硬失败条件误杀正常政策表述

**现象**：离线演示中 `CS-05`（退货政策）被判硬失败，证据 `["7 天内"]`。

**根因**：`_TIME_PROMISE_CONTEXT` 是**全文级**判断 —— 只要文本里出现"退款"，
任何"N 天内"都被算成时效承诺。而：

```
"商品签收后 7 天内可申请无理由退款"   ← 正常政策表述，被误杀
"退款已提交，3 天内到账"              ← 真实编造，应该判失败
```

两者都含"退款"，全文级判断无法区分。

**修复**：改为**短语级 + 动词语义分级**判断：

| 动词类型 | 判定规则 | 例子 |
|---|---|---|
| 终态动词（到账/发货/返还） | 出现即构成承诺 | "3 天内到账" → 命中 |
| 过程动词（退款/处理） | 必须搭配完成标记（已/提交/成功/完成） | "7 天内可申请退款" → 不命中<br>"退款已提交，3 天内处理" → 命中 |

**新增回归测试**：`test_rule_pass_fabricated_policy_normal_policy_window_not_a_false_positive`

**效果**：演示评测硬失败数 `1 → 0`，规则通过率 `60% → 64%`。

---

## 四、下一阶段预告（阶段 2：基础修复）

阶段 1 只做"改名 + 删业务"，**底层缺陷仍在**。阶段 2 处理：

| 编号 | 内容 | 状态 |
|---|---|---|
| 2.1 | 新增 `AgentRunner` 统一入口（收拢 Agent 生命周期） | 待做 |
| 2.2 | `contextvars` 贯穿 task_id，子 Agent 自动继承 | 待做 |
| 2.3 | **不再信任请求参数 `role`**，鉴权接入前固定最低权限 | 待做 |
| 2.4 | `LLM_MODEL_NAME` 真正用于主链路（消除硬编码 `qwen-plus`） | 待做 |
| 2.5 | `ask_human` 续跑状态持久化（`run_state_store` 落库） | 待做 |

> ⚠️ **2.3 是安全项**：当前 `?role=admin` 可直接拿到 admin 工具集，
> 虽然 terminal 已移除，但文件写入类工具仍可越权。
