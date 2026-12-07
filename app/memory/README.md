# 记忆体系

> 第六阶段（任务书第五阶段）交付物。位置：`app/memory/`
>
> **2026-12 客服化改造**：`EmotionProfile`（情感画像）已移除。
> 画像抽象为**可插拔 Profile Provider**（`app/memory/profile_provider.py`），
> 且**只注入脱敏摘要** —— 完整手机号、地址、订单信息一律不进入提示词。

## 三层结构

```
┌─ 短期记忆（工作记忆）  app/memory/short_term.py   进程内，token 预算窗口
│     BudgetedMemory —— 按 token 裁剪，保 system + 首轮 + 最近 N 轮
│
├─ 长期记忆              app/memory/long_term.py    MySQL 独立表，跨会话
│     memory_long_term  —— 情景记忆：会话级结论摘要
│     memory_fact       —— 语义记忆：跨会话的稳定事实
│
└─ 客户上下文            app/memory/profile_provider.py   可插拔 Provider，always 注入
      默认 NullProfileProvider（返回空）；阶段 4 接入 CRM 后替换
      只注入脱敏摘要：会员等级 / 历史工单数 / 投诉偏好 / 联系方式掩码
```

## 一、短期记忆：token 预算裁剪（5.1）

### 原实现的问题

`app/schema.py` 的 `Memory` 是朴素的「保留最后 100 条消息」：

| 问题 | 后果 |
|---|---|
| 不看 token | 100 条消息可能 3 万 token，也可能 500 token，差异巨大 |
| 硬切 | 丢掉最老的消息，而那往往包含**用户最初的核心诉求** |
| 切在消息中间 | `tool_call` / `tool_result` 必须成对，单独保留会直接让模型 API 报 400 |

### 新实现

```python
memory = BudgetedMemory(max_tokens=4000)
memory.add_message(msg)
model_messages = memory.trimmed_messages()   # 裁剪后的消息
```

裁剪规则（**按轮整轮丢弃**）：

1. **system 消息全部保留** —— 角色提示、Skill 指令、记忆上下文都不能丢
2. **首轮保留** —— 用户最初的核心诉求
3. **最近 N 条保留** —— 保证对话连贯
4. 剩余轮次从最老开始整轮丢弃，直到进预算
5. **tool 配对保护** —— assistant 带 `tool_calls` 但对应 tool 结果被丢弃时，
   这条 assistant 也一起丢

### token 估算

不引入 tiktoken（多一个依赖 + 中英文分词不准）。用经验公式：

```
中文：1 字 ≈ 1 token
英文：4 字符 ≈ 1 token
再乘 0.9 安全系数
```

误差 10~20%，对"控制预算"足够（宁可估高留少）。

## 二、长期记忆：独立建表（5.2）

按用户确认的方案：**数据库单独建表存 MySQL**。

### 为什么不复用 `chat_message`

| | `chat_message` | `memory_long_term` / `memory_fact` |
|---|---|---|
| 内容 | LangChain 消息 JSON（原始逐条） | 提炼后的结构化结论 |
| 粒度 | 单条消息 | 会话级 / 事实级 |
| 查询模式 | 按 session_id 顺序回放 | 按 user_id + 重要度/置信度召回 |
| 生命周期 | 会话级 | 跨会话，长期累积 |

混在一张表会让索引和清理策略都变复杂。

### `memory_long_term`（情景记忆）

| 字段 | 说明 |
|---|---|
| `user_id` / `conversation_id` / `task_id` | 归属 |
| `summary` | 会话结论摘要（≤4000 字） |
| `key_points` | 关键点（JSON 数组） |
| `topics` | 话题（逗号分隔） |
| `importance` | 重要度 1-5，召回时按此排序 |
| `hit_count` / `last_hit_at` | 召回统计 |

> **注**：物理列 `emotion_tags` 在数据库中保留（向后兼容 schema），
> 但 ORM 已不再映射、代码不再写入 —— 迁移脚本会清理其数据。

### `memory_fact`（语义记忆）

| 字段 | 说明 |
|---|---|
| `fact_key` / `fact_value` | 事实键值（如 `customer_channel` / `官方商城`） |
| `category` | `profile` / `preference` / `service` / `general` |
| `confidence` | 置信度 0-100 |
| `hit_count` | 被召回次数 |
| `source` | `llm_extract` / `manual` / `rule` |

**置信度合并规则**：
- 同值再次写入 → 置信度 +5（更确定）
- 异值写入 → 取两者较高置信度，新值覆盖

## 二·五、记忆治理（阶段 3.3）

长期记忆是**跨会话**的，泄露面比单次对话大得多。三个治理问题：

| 问题 | 后果 |
|---|---|
| 敏感信息原样入库 | 手机号/地址/身份证长期留存 |
| **实时业务事实被当成稳定事实** | 订单早发货了，模型还在用过期事实回答 —— 不报错，只是**一本正经地说错话** |
| 冲突事实无法裁决 | 两条事实一起塞给模型，模型自己挑 —— 结果不可复现 |

`app/memory/governance.py` 的治理流程：

```
脱敏 → 实时业务事实黑名单 → 冲突检测 → 按来源优先级合并
```

### 脱敏

`redact()` 处理**明确敏感**的模式：手机号、身份证、银行卡、邮箱、详细地址、运单号。
只处理明确模式，不做"猜测式"脱敏 —— 过度脱敏会把正常内容也毁掉。

### 实时业务事实黑名单

判据：**「这个值明天还成立吗？」** 不成立的就不该记。

| 类别 | 例子 |
|---|---|
| 订单状态 | "订单还在运输中" |
| 库存 | "暂时无货" |
| 余额/账单 | "余额是 128.50 元" |
| 金额 | "退款 99 元已到账" |
| 时效承诺 | "3 天内到账" |
| 运单号/订单号 | "订单号 ABC1234567" |

### 来源优先级

```
rule(40) > session(30) > customer(20) > global(10)
```

规则最高 —— 它来自系统的确定性判断，最可信。
全局最低 —— 公开常识不该覆盖用户的具体信息。

冲突时**来源优先级高的覆盖低的**；同优先级则保留旧值（不静默改写）。

### 写入侧 + 读取侧

- **写入侧**：`MemoryManager.persist_session()` 过治理器，通过才写库；
- **读取侧**：`build_context()` 召回时再过滤一次 —— 老数据没经过治理，
  召回时也拦一道。

治理结果记入 Trace（`StepKind.MEMORY_PERSIST`）—— "为什么这句话没被记住"可追溯。

```python
from app.memory.governance import MemoryGovernance

gov = MemoryGovernance()
result = gov.govern_summary("您的订单SF1234567890还在运输途中。")
# -> action=reject_volatile, reason="包含实时业务事实（运单号），不适合写入长期记忆"
```

## 三、客户上下文：可插拔 Profile Provider（5.3）

### 为什么抽象成 Provider

阶段 1 尚未接入 CRM —— 此时**不应该有任何业务画像**。但阶段 4 会接入，
需要会员等级、历史工单数、投诉偏好等上下文。

于是把"画像"抽象成一个 **Protocol**：

```python
class ProfileProvider(Protocol):
    def load_profile(self, user_id: str) -> dict[str, Any]: ...
```

实现方：

| 实现 | 用途 |
|---|---|
| `NullProfileProvider` | **默认**。返回空 dict —— 保证提示词里不出现任何未脱敏业务数据 |
| `StaticProfileProvider` | 测试与离线联调用（从固定字典读） |
| `CustomerProfileProvider` | 阶段 4 接入 CRM 后实现（经 `CustomerPort`） |

### 脱敏白名单

只有 `ALLOWED_PROFILE_KEYS` 里的键会进入提示词，其余一律丢弃：

| 键 | 含义 |
|---|---|
| `membership_level` | 会员等级 |
| `ticket_count` | 历史工单数 |
| `complaint_preference` | 投诉偏好（脱敏摘要） |
| `preferred_contact` | 常用联系方式（掩码） |
| `service_notes` | 其他稳定偏好摘要 |

> **完整手机号、地址、订单信息一律不进入提示词。**

### 渲染结果

```
## 客户上下文
- 会员等级：金卡
- 历史工单数：5
- 投诉偏好：偏好电话回访
- 常用联系方式：138****8000
- 服务备注：工作日下午联系更方便
```

注入位置：`BaseAgent._build_system_msgs()` 里，**角色 prompt 之后、Skill 指令之前**。

> 超预算时优先保住客户上下文（`render_context` 的裁剪逻辑把它放在第一块）。
>
> **情感字段（情绪评分/情绪标签/压力等级等）不再支持，也不再输出。**

### 切换 Provider

```python
store = get_long_term_store()
store.set_profile_provider(CustomerProfileProvider(crm_port))
```

`LongTermMemoryStore` 构造时也可直接传入。Provider 抛异常时**降级为空画像**，
绝不影响对话主链路。

## 四、MemoryManager：Agent 侧唯一入口

```python
manager = get_memory_manager()

# 注入模型的上下文
context = manager.build_context(user_id)      # -> MemoryContext(text, profile, facts, summaries)

# 给模型的消息（已裁剪）
messages = manager.model_messages()

# 会话结束写回
manager.persist_session(user_id, conversation_id, summary="...", topics=[...])
```

Agent 侧接入：

```
BaseAgent.run()
  └─ 收到 user_prompt
       ├─ update_memory(...)             -> 短期记忆
       ├─ on_user_input(...)              -> Skill 选择（S4）
       └─ load_memory_context()           -> 客户上下文 + 长期记忆（S6）
  └─ think()
       └─ model_messages = memory_manager.model_messages()   # token 预算裁剪
```

## 五、降级原则

**记忆层的任何失败都不能影响对话主链路。**

| 场景 | 行为 |
|---|---|
| DB 不可用 | 长期记忆为空，Agent 照常工作 |
| `recall` 抛异常 | `MemoryContext.degraded=True`，注入空上下文 |
| Profile Provider 抛异常 | 降级为空画像，不影响主链路 |
| 无 `user_id` | 不注入任何记忆上下文 |
| 建表失败 | `create_tables()` 捕获，不阻断服务启动 |

## 六、顺带修复的 P1 Bug

`app/chatmemory/MySQLChatMemory.py` 第一阶段审查发现的**表名不匹配**：

- ORM 模型表名是 `chat_message`
- 裸 SQL 查的是 `message_store`

→ **任何调用都会直接报 "table doesn't exist"**。而且这个类从未被接入 Agent 执行链路。

修复内容：
1. 表名统一为 `chat_message`
2. 去掉 `echo=True`（原本把所有 SQL 打到 stdout）
3. 复用项目统一的 `SessionLocal`，不再自己 `create_engine`（避免连接池重复）
4. 修正缓存判断（原来用 falsy，空列表也会触发查库 → 缓存永不生效）

## 七、测试

```bash
python -m pytest tests/test_memory.py tests/test_memory_db.py \
                 tests/test_memory_agent_integration.py -v
```

| 文件 | 覆盖 |
|---|---|
| `test_memory.py` | token 估算、裁剪规则、渲染、**情感字段不出现**、降级 |
| `test_memory_db.py` | 长期记忆 CRUD、置信度合并、**Profile Provider 召回**（真实 MySQL） |
| `test_memory_agent_integration.py` | 注入、裁剪、Trace、故障降级 |

## 八、设计取舍

| 决策 | 理由 |
|---|---|
| **不引入 tiktoken** | 多一个依赖；中英文分词不准；经验公式误差够用 |
| **不引入向量库做记忆检索** | 条目量级是"每人几十条"，`user_id` + 重要度/置信度排序足够；向量检索是过度设计 |
| **画像抽象成 Provider 而非直接删掉** | 阶段 1 无 CRM，但阶段 4 需要；用 Protocol 预留接入点，且保证当前不注入任何业务数据 |
| **只注入脱敏摘要 + 白名单过滤** | 完整手机号/地址/订单进提示词 = 泄露风险；白名单是最后一道防线，实现方也绕不过去 |
| **摘要用规则版而非 LLM 摘要** | 真实调用有成本 + DashScope 账期不稳定；最终回复本身就是最好的摘要 |
| **按轮而非按条裁剪** | 按条会切坏 tool 配对，直接让模型 API 报 400 |
| **长期记忆独立建表** | 粒度/查询模式/生命周期都与 `chat_message` 不同 |
