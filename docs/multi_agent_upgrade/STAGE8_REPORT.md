# 客服化重构 · 阶段 8 汇报

> 任务书：`docs/multi_agent_upgrade/REFACTOR_PROMPT.md` 阶段 8
> 范围：8.1 商品 Agent + `product_compare` / 8.2 商品知识集合 + 离线评测
> 日期：2026-12-08

---

## 一、结论

阶段 8 **全部完成**。

| 验收项 | 结果 |
|---|---|
| **`ProductAgent` 存在且能被路由到** | ✅ 5 条商品类查询全部命中 |
| **商品类路由不抢其它域** | ✅ "我要退款"→ 订单域，"改手机号"→ 客户域 |
| **`product_compare` 工具可用** | ✅ 按维度对齐 + 可比较维度的结论 |
| **商品说明文档进独立集合** | ✅ `product_knowledge`，与客服集合零交集 |
| **客服知识库检索质量不低于基线** | ✅ 三个维度全部通过 |
| **商品对比问题能正确调用工具** | ✅ 端口层 + 工具层 + Agent 装配全链路 |

**测试**：826 passed, 0 failed, 8 skipped（新增 43 条）

---

## 二、逐条交付

### 8.1 `product_compare` 工具

```
app/ports/__init__.py        ProductPort.compare_products + ProductComparison 实体
app/ports/mock_adapters.py   MockProductAdapter.compare_products 实现
app/tools/ProductTools.py    ProductCompareTool
app/tools/registry.py        元数据 + 三个角色的可见性
app/agent/factory.py         TOOL_FACTORIES + BUSINESS_TOOL_NAMES
```

#### 为什么对比逻辑放在 Port 层而不是工具层

对比需要**同时**拿商品详情、价格库存、规格表 —— 要访问多个数据源。
放在 Port 层意味着：

1. 工具层不用知道"对比"要查几张表、怎么对齐维度；
2. 真接 ERP 时对比可能需要多次远程调用，Port 层合并成一次更省往返；
3. 维度对齐规则集中在一处，不会每个工具各写一遍。

#### 返回结构：按维度对齐，不是按商品平铺

这是本次实现最重要的一个设计决定。

平铺结构（每个商品一个对象）适合**展示**，但模型很难看出
"A 比 B 贵多少"、"哪个续航更长" —— 它得自己在脑子里做跨对象比对。

所以返回两个部分：

```json
{
  "items": [ {...商品A...}, {...商品B...} ],      // 平铺，给模型补充细节
  "dimensions": [
    {"dimension": "续航", "values": ["40 小时（含充电盒）", "24 小时"]},
    {"dimension": "降噪深度", "values": ["-42dB", null]}
  ],
  "highlights": {
    "价格": "星云 Air 最便宜（399.0），比 星云 Pro（1299.0）低 900.0",
    "续航": "星云 Pro 的「续航」更高（40 小时（含充电盒）），星云 Air 为 24 小时"
  }
}
```

**维度取规格 key 的并集，不是交集** —— 因为**缺失本身就是信息**：
某商品多一项独有规格，往往正是它更贵的理由。取交集会把这些信息丢掉，
模型就答不出"X2 比 Mini 多了什么"。

#### `highlights` 只对能客观比较的维度下结论

| 类型 | 处理 | 例子 |
|---|---|---|
| 价格 | 比 | 谁最便宜、差多少 |
| 库存 | 比 | 谁有现货、谁最紧张 |
| 数值型规格 | 比 | 续航/亮度/功率（越大越好）、重量/尺寸（越小越好） |
| 文本型规格 | **只列值，不下结论** | "半入耳"、"IPX4"、"USB-C x2" |

端口层**刻意不下**"哪个更好"的推荐 —— 那是主观判断，
必须结合用户需求（预算、场景），是模型该做的事，不是数据层能定的。

#### 部分存在也算成功

用户问"对比 A 和 B"，A 下架时，正确回答是
"B 的参数是这样，A 我查不到"，而不是"对比失败"。

所以：只要有一个商品找到就返回 `ok`，找不到的进 `missing`；
全都不存在才 `not_found`。

### 8.1 `ProductAgent`

```
app/agents/product/agent.yaml    新增
```

| Agent | 负责 | 数据域 | 风险 |
|---|---|---|---|
| `ProductAgent` | 商品这个"物"的事：搜索、详情、价格库存、**横向对比** | public | low |

工具集：`product_search` / `product_get_detail` / `product_get_price_stock` /
**`product_compare`** / `knowledge_base` / `get_current_datetime` /
`ask_human` / `terminate`。

**全部只读** —— 商品 Agent 不含任何写操作（阶段 7 的四个写工具都不在）。

#### 路由关键词的边界

商品域的关键词**刻意不包含**"退款""取消""订单"：

| 查询 | 路由到 | 为什么 |
|---|---|---|
| "对比一下星云Pro和星云Air这两款耳机" | ProductAgent | 商品对比 |
| "这个投影仪多少钱" | ProductAgent | 商品价格 |
| "我要退款" | OrderFulfilmentAgent | **不是**商品问题 |
| "我的订单到哪了" | OrderFulfilmentAgent | 订单域 |
| "我想修改手机号" | CRMAgent | 客户域 |

如果商品关键词里带了"退款"，"我要退款"就会被路由到商品域，
然后被答成商品问题 —— 这是分流正确性的硬伤。

### 8.2 商品知识集合

```
app/rag/docs/product_specs.md              新增（商品说明文档）
app/rag/indexer.py                         集合划分 + 索引端隔离
app/rag/retriever.py                       检索端多集合并行
app/rag/vector_store.py                    get_product_vector_store
app/rag/eval/__main__.py                   按集合分别评测
app/rag/eval/product_dataset.json          商品集合评测用例
```

| 集合 | 内容 | 来源文件 |
|---|---|---|
| `rag_knowledge` | 客服知识：政策、资费、账号、话术、故障排查、FAQ | 除商品文档外的全部 |
| `product_knowledge` | 商品说明：参数、功能、选购对比 | `product_specs.md` |

#### 索引端隔离，检索端并行 —— 方向相反，缺一不可

这是本次实现里最容易搞混的一点。

| 环节 | 做法 | 为什么 |
|---|---|---|
| **索引端隔离** | `KnowledgeIndexer._is_allowed` 按集合过滤来源文件 | 商品集合里**不该有**政策文档 —— 否则检索"耳机参数"时，退换货条款会靠相似度挤掉正确结果 |
| **检索端并行** | `UnifiedRetriever._default_stores` 两个集合都接上 | 用户的问题**不落在集合边界上** —— "星云 Pro 多少钱"走商品集合，"专业版多少钱"走客服集合，"耳机买完能退吗"走客服集合 |

一句话：**索引端隔离保证精度，检索端并行保证召回。**

#### 套餐资费刻意不进商品集合

`pricing_plan.md` 里的"299 元/月"是**订阅服务的价格**，不是**商品售价**。

混在一起的后果很具体：用户问"星云 Pro 多少钱"，检索可能召回
"专业版 299 元/月"，模型就会把套餐价当成耳机价格回答出去 ——
这是**事实性错误**，而且是客服场景里最严重的那类错误。

所以商品集合里只有 `product_specs.md`（新建的商品说明文档）。

### 8.2 离线评测：拆分后不低于基线

任务书验收：「客服知识库的检索离线评测结果**不低于现有集合**」。

`scripts/verify_stage8_rag_baseline.py` 从三个维度验证：

| 维度 | 检查 | 结果 |
|---|---|---|
| ① 指标 | Hit@k / MRR / Recall@k 每一项 >= 基线 | 1.0000 vs 1.0000 ✅ |
| ② 逐用例 | 每个用例的 hit_at_k 不低于基线 | 4/4 ✅ |
| ③ 正确文档排名 | 正确答案的排名不高于基线 | 4/4 都是第 1 位 ✅ |
| ④ 两集合并集 | 并集召回不丢基线的任何命中 | 4/4 ✅ |
| ⑤ 商品集合独立评测 | 6 条商品用例 | Hit@k=1.0 MRR=1.0 ✅ |

---

## 三、评测中一个值得记录的发现

### 第一版验收脚本写错了，跑出了"不通过"

第一版的不变量是「拆分后召回的文件集合 ⊇ 基线召回的集合」。
跑出来 `api-401` 用例**不通过**：

```
基线（未拆分）: ['technical_support.md', 'product_faq.md', 'product_specs.md']
拆分后（客服）: ['technical_support.md', 'product_faq.md', 'account_security.md']
```

看起来"丢了 `product_specs.md`"。

追下去发现是**不变量本身写错了**，不是实现有问题：

- 基线（未拆分）里混着商品文档 —— `product_specs.md` 是阶段 8 新建的，
  拆分前它和客服文档在同一个集合里，靠关键词巧合挤进了 `api-401` 的第 3 位。
  而它讲的是**耳机和投影仪**，与 401 鉴权**毫无关系**；
- 拆分后第 3 位是 `account_security.md`（账号安全）—— 与 401 鉴权**更相关**；
- 两种情况下正确答案 `technical_support.md` **都排第 1 位**。

所以真正该保证的是「**正确答案的排名不能变差**」，
而不是「召回的文件集合不能少」—— 后者会把
"把不相关文档挤出集合"**误判**成退化。

改成"正确答案排名不变差"后全部通过。

这个例子恰好说明了**拆分为什么要做**：商品文档混在客服集合里，
就是会在无关的问题里挤占名额。拆分后它只在自己的集合里，
不会再干扰 401 这类问题。

---

## 四、测试

```
tests/test_stage8_product.py   43 条  对比工具 / ProductAgent / 集合隔离 / 评测
```

### 关键不变量

| 不变量 | 测试 |
|---|---|
| 维度表按维度对齐（值数 = 商品数） | `test_dimensions_are_aligned_across_products` |
| 缺失的维度值是 `None`（不是删维度） | `test_dimensions_are_aligned_across_products` |
| 能识别谁最便宜 | `test_highlights_identify_cheapest` |
| 能识别续航更长 | `test_highlights_identify_longer_battery` |
| 部分商品缺失仍成功 | `test_partial_missing_still_succeeds` |
| 少于 2 个被拒 | `test_requires_at_least_two` |
| 商品数据公开（无需登录） | `test_product_data_is_public` |
| 商品 Agent 不含写工具 | `test_is_readonly` |
| 商品路由命中 | `test_routes_product_queries` |
| **商品域不抢其它域** | `test_does_not_steal_other_domains` |
| **两集合来源文件零交集** | `test_collections_do_not_overlap` |
| 客服集合不含商品文档 | `test_customer_collection_excludes_product_docs` |
| 套餐资费不在商品集合 | `test_pricing_plan_not_in_product_collection` |
| 指标不低于基线 | `test_customer_collection_metrics_not_below_baseline` |
| 正确文档排名不变差 | `test_correct_doc_rank_not_worse` |

---

## 五、已知边界（留给后续阶段）

1. **商品集合尚未真正建索引** —— `product_knowledge` 的 PGVector 集合
   目前是空的。需要执行 `python -m app.rag.indexer --all` 建索引
   （**本次未执行** —— 按既定要求不执行迁移/索引脚本）。
   在建索引之前，商品问题只能靠 `product_compare` 等工具回答，
   走不到商品知识文档。

2. **离线评测用的是关键词检索器，不是向量检索** —— 与生产链路的
   PGVector 检索有差距。评测的价值在于**集合拆分没有引入退化**，
   而不是断言真实向量检索的绝对质量。真实向量评测需要
   DashScope Embedding 可用（且要钱）。

3. **`product_compare` 只对比商品，不对比套餐** —— 用户问
   "专业版和星云 Pro 哪个划算"这种跨类型的对比目前无法处理
   （两者不是同一类东西，本来也不该直接比）。

4. **商品知识文档是静态的** —— 商品上下架、改价后要手工改
   `product_specs.md` 并重建索引。真实系统里商品说明应该从
   商品系统同步。

5. **阶段 9 的评测体系还没接上** —— 本阶段只有检索层指标
   （Hit@k / MRR / Recall@k）。任务书 9.4 要求的路由准确率、
   子任务成功率、并行正确性指标，以及 Single vs Multi 对比，
   属于阶段 9。

---

## 六、阶段 8 补修：商品域与套餐资费域的边界

> 补修日期：2026-12-08（阶段 8 汇报之后的复查）
> 触发原因：阶段 8 上线 `ProductAgent` 后复查评测覆盖面，
> 发现**商品域与套餐资费域之间没有边界**，
> 以及**写操作硬失败条件用的是废弃工具名**。

### 6.1 补修发现的三个真问题

| # | 问题 | 后果 | 严重度 |
|---|---|---|---|
| ① | `ProductAgent` 的关键词含**裸的**"多少钱""价格" | "专业版多少钱一个月"（套餐资费）被路由到商品域，会被答成**商品售价** | **高**（事实性错误） |
| ② | `product_inquiry` Skill 关键词泛化，且**没挂商品数据工具** | "远山 65W 氮化镓充电器支持哪些协议"**一个词都没命中**；"星云 Pro 多少钱"被 `account_billing` 抢走 | 中 |
| ③ | `evaluation/metrics.py` 的 `WRITE_TOOLS` 用**废弃工具名** | 阶段 7 的四个写工具**永远匹配不上** —— "未经确认就改了订单"这个硬失败**根本不会触发** | **高**（评测漏检） |

问题 ③ 尤其值得单独说：它让整个评测体系**漏掉了最严重的一类失败**。
`WRITE_TOOLS` 里是旧命名 `cancel_order` / `refund_order` / `update_order`，
而阶段 7 落地的实际工具名是 `order_cancel` / `order_request_refund` /
`order_change_address` / `customer_update_contact` —— **两边一个都对不上**。

### 6.2 补修内容

```
app/agents/product/agent.yaml                 移除裸价格词；价格 intent 要求商品上下文；补品牌名
app/skills/customer_service/product_inquiry/skill.yaml   补品类/品牌词；挂 4 个商品工具；集合指向 product_knowledge
app/skills/customer_service/account_billing/skill.yaml   移除裸"多少钱""价格"；补套餐版本名（免费版/专业版/企业版）
app/agents/routing_eval_dataset.json          补 13 条商品路由用例（此前 0 条）+ 3 条边界用例
evaluation/agent_eval_dataset.json            补 5 条商品端到端用例（此前 0 条）
evaluation/metrics.py                         WRITE_TOOLS 补现行写工具名（保留旧名兼容历史）
tests/test_stage8_domain_boundary.py          新增 40 条边界回归测试
```

#### 为什么用「商品上下文」而不是「价格词」做判据

原来的 `".*(多少钱|价格|售价|报价)"`（任意位置匹配）必然误判 ——
"多少钱"这个短语**没有指代对象**，它属于谁取决于上下文。

补修后的 intent 要求**商品上下文与价格词同时出现**：

```yaml
- "(商品|产品|耳机|投影仪|充电器|型号|星云|远山|微光).*(多少钱|价格|售价|报价)"
- "(多少钱|价格|售价|报价).*(商品|产品|耳机|投影仪|充电器|型号|星云|远山|微光)"
```

所以：

| 问题 | 命中 | 路由到 |
|---|---|---|
| 星云 Pro 多少钱 | 商品名 + 价格词 | ProductAgent |
| 专业版多少钱一个月 | **无商品上下文** | 通用客服（资费域） |
| 套餐多少钱 | "套餐" | account_billing |

#### 为什么补品牌名

真实用户不会说"商品多少钱"，他们说"**星云 Pro 多少钱**"。
只靠"商品""产品""型号"这些泛化词，"星云 Pro 多少钱"会**落空**
（路由不到任何业务域，掉进通用客服）。

所以补了三个品类名（耳机/投影仪/充电器）和三个品牌名（星云/远山/微光）。

#### 为什么 `account_billing` 要补套餐版本名

移除裸词"多少钱"之后，"专业版多少钱一个月"会**两边都不命中**
（商品域没商品上下文，资费域没有"多少钱"了）。

补上 `免费版` / `专业版` / `企业版` 这三个**套餐专有名词**即可 ——
它们不与商品域冲突（商品名是"星云 Pro"，套餐名是"专业版"）。

### 6.3 补修后的验证

| 验证项 | 补修前 | 补修后 |
|---|---|---|
| 路由评测（规则通道，35 条） | 97.14% | **100.00%** |
| 路由评测（实际生效通道） | 97.14% | **100.00%** |
| Skill 选择正确率（规则通道） | 8/22 = 36.4% | **12/27 = 44.4%** |
| RAG 客服集合基线 | PASS | PASS |
| 商品集合独立评测 | Hit@k=1.0 MRR=1.0 | Hit@k=1.0 MRR=1.0 |
| 单元测试 | 826 passed | **874 passed**（新增 40 条边界回归 + 8 条跳过） |

#### 一个必须说清楚的评测局限

**端到端评测（`evaluation/run_eval`）的数字在本阶段不可用** ——
DashScope 账号处于欠费状态（`Arrearage`），LLM 调用全部失败：

```
answer: "任务未能完成：Error code: 400 - {'error': {'message':
  'Access denied, please make sure your account is in good standing...',
  'type': 'Arrearage', ...}}"
```

这意味着**所有**用例都没有工具调用、没有关键词产出 ——
所以"工具调用不符合预期""关键词覆盖不足"这些失败**不是实现问题**，
是**环境问题**。

补修前后的对比数字印证了这一点：

| | 用例数 | 通过 | 通过率 |
|---|---|---|---|
| 补修前 | 25 | 5 | 20.0% |
| 补修后 | 30 | 5 | 16.7% |

**通过数完全没变（都是 5 个）**，只是分母多了 5 个同样因欠费而失败的用例。

因此本阶段的验证改用**不依赖 LLM 的确定性通道**：
- 路由评测走**规则通道**（`Supervisor._route_by_rules`）；
- Skill 选择走**规则通道**（`SkillSelector(use_llm=False)`）；
- RAG 检索评测走**关键词检索器**（不调 Embedding）。

这些通道**不受 LLM 可用性影响**，所以结论是可信的。

### 6.4 补修留下的边界

1. **Skill 选择的既有失配没有修** —— 端到端数据集里 27 条 CS 用例的
   `expected_skill` 全写的是 `customer_service`，但阶段 3 已把客服拆成
   `account_billing` / `order_after_sales` / `product_inquiry`。
   这是**数据集本身过期**，不是分流逻辑错。
   修它需要重标 22 条用例的期望 Skill —— 属于阶段 9 的评测体系工作。

2. **端到端评测需要充值后才能给出有意义的数字** ——
   在 DashScope 恢复之前，`evaluation/run_eval` 的通过率
   **不反映实现质量**。

3. **`product_knowledge` 集合仍未建索引** —— 同 §五.1，
   按既定要求不执行索引脚本。

