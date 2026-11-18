# 记忆体系

> 第六阶段（任务书第五阶段）交付物。位置：`app/memory/`

## 三层结构

```
┌─ 短期记忆（工作记忆）  app/memory/short_term.py   进程内，token 预算窗口
│     BudgetedMemory —— 按 token 裁剪，保 system + 首轮 + 最近 N 轮
│
├─ 长期记忆              app/memory/long_term.py    MySQL 独立表，跨会话
│     memory_long_term  —— 情景记忆：会话级结论摘要
│     memory_fact       —— 语义记忆：跨会话的稳定事实
│
└─ 情感画像              app/db/models.py           EmotionProfile，always 注入
      情绪评分 / 情绪标签 / 长期问题 / 趋势 / 压力 / 风险等级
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

1. **system 消息全部保留** —— 角色提示、Skill 指令、记忆画像都不能丢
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
| `topics` / `emotion_tags` | 话题 / 情绪标签（逗号分隔） |
| `importance` | 重要度 1-5，召回时按此排序 |
| `hit_count` / `last_hit_at` | 召回统计 |

### `memory_fact`（语义记忆）

| 字段 | 说明 |
|---|---|
| `fact_key` / `fact_value` | 事实键值（如 `occupation` / `研究生`） |
| `category` | `profile` / `preference` / `relation` / `goal` / `general` |
| `confidence` | 置信度 0-100 |
| `hit_count` | 被召回次数 |
| `source` | `llm_extract` / `manual` / `rule` |

**置信度合并规则**：
- 同值再次写入 → 置信度 +5（更确定）
- 异值写入 → 取两者较高置信度，新值覆盖

## 三、情感画像（5.3）

按用户确认的方案：**画像每次都注入**（`always`）。

`EmotionProfile` 表在第一阶段就已存在但**从未被使用**。现在召回时一起读出来：

```
## 用户画像
- 当前情绪评分：35/100
- 情绪标签：焦虑, 孤独
- 长期关注的问题：异地恋, 沟通
- 情绪趋势：IMPROVING
- 压力水平：HIGH
- 风险等级：LOW
- 历史咨询次数：5
```

注入位置：`BaseAgent._build_system_msgs()` 里，**角色 prompt 之后、Skill 指令之前**。

> 超预算时优先保住画像（`render_context` 的裁剪逻辑把画像放在第一块）。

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
       └─ load_memory_context()           -> 画像 + 长期记忆（S6）
  └─ think()
       └─ model_messages = memory_manager.model_messages()   # token 预算裁剪
```

## 五、降级原则

**记忆层的任何失败都不能影响对话主链路。**

| 场景 | 行为 |
|---|---|
| DB 不可用 | 长期记忆为空，Agent 照常工作 |
| `recall` 抛异常 | `MemoryContext.degraded=True`，注入空上下文 |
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

| 文件 | 用例 | 覆盖 |
|---|---|---|
| `test_memory.py` | 28 | token 估算、裁剪规则、渲染、降级 |
| `test_memory_db.py` | 13 | 长期记忆 CRUD、置信度合并、画像召回（真实 MySQL） |
| `test_memory_agent_integration.py` | 6 | 注入、裁剪、Trace、故障降级 |

## 八、设计取舍

| 决策 | 理由 |
|---|---|
| **不引入 tiktoken** | 多一个依赖；中英文分词不准；经验公式误差够用 |
| **不引入向量库做记忆检索** | 条目量级是"每人几十条"，`user_id` + 重要度/置信度排序足够；向量检索是过度设计 |
| **画像 always 注入** | 画像是核心上下文，条件注入会漏掉关键情绪信息 |
| **摘要用规则版而非 LLM 摘要** | 真实调用有成本 + DashScope 账期不稳定；最终回复本身就是最好的摘要 |
| **按轮而非按条裁剪** | 按条会切坏 tool 配对，直接让模型 API 报 400 |
| **长期记忆独立建表** | 粒度/查询模式/生命周期都与 `chat_message` 不同 |
