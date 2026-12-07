# 业务 Port 层

> 阶段 4 交付物。位置：`app/ports/`

业务数据（客户、会员、商品、订单、物流）的**稳定抽象层**。

## 为什么要有这一层

如果工具直接读数据库 / 直接调 HTTP：

- 换数据源（接真 CRM）就要改工具代码；
- 测试必须连真实数据库，跑不起来也污染数据；
- **归属校验这类安全逻辑会散落在各个工具里，容易漏掉一处**。

Port 层把这三件事收敛到一处。

## 五个 Port

| Port | 负责 | 方法 |
|---|---|---|
| `CustomerPort` | 客户档案与会员 | `get_customer` / `get_membership` / `list_service_history` |
| `ProductPort` | 商品与价格库存 | `search_products` / `get_product_detail` / `get_price_stock` |
| `OrderPort` | 订单 | `get_order` / `list_recent_orders` / `get_order_status` |
| `LogisticsPort` | 物流 | `track` / `list_exceptions` |
| `AuditPort` | 业务审计 | `record` |

## 两条核心约束

### 1. 归属校验在 Port 层

`customer_id` 不匹配的订单/物流一律按 **"不存在"** 处理，而不是"无权限"。

理由：告诉用户"这个订单存在但不是你的"等于**泄露了订单存在性**，本身���是信息泄露。

更进一步：**"订单不存在"和"订单属于他人"两种情况的返回值完全一致**
（连错误文案都不带订单号）。若两者有任何差异，攻击者就能用差异枚举出真实存在的订单号。

```python
adapter = MockOrderAdapter()
adapter.get_order("SO2026120310003", "C1001").error   # "未找到该订单"
adapter.get_order("SO9999999999",  "C1001").error     # "未找到该订单"  ← 完全相同
```

### 2. 掩码在 Port 层

手机号、地址、收货人姓名在 Port 返回前就掩掉。

脱敏放在最底层，才能保证**"没有工具忘记脱敏"**比"每个工具都记得脱敏"可靠。

| 字段 | 规则 | 示例 |
|---|---|---|
| 手机号 | 前 3 后 4 | `138****8000` |
| 邮箱 | 保留首 2 尾 1 | `zh***i@example.com` |
| 姓名 | 保留首尾 | `张*` / `欧**` |
| 地址 | 保留到区/县 | `北京市海淀区****` |

> 地址掩码的实现有个坑：不能取最后一个 `市/区/县` 标记 ——
> 「北京市海淀区」会截到「北京市」就停，丢掉区级信息。
> 正确做法是**优先找区/县**（更细），找不到再退回市。

## 统一返回格式

Port 返回 `PortResult`，工具层包成统一 JSON：

```json
{
  "ok": true,
  "data": {...},
  "as_of": "2026-12-08 09:00:00",
  "source": "mock",
  "error": null
}
```

| 字段 | 含义 |
|---|---|
| `ok` | 业务上是否成功 |
| `data` | 业务数据 |
| `as_of` | **数据截止时间** |
| `source` | 数据来源（mock / crm / erp） |
| `error` | 失败原因 |

**为什么 `as_of` 重要**："截至 12-08 09:00 的数据显示已发货"和"已发货"是两种承诺。
前者可核查，后者不可核查 —— 模型该说哪种，取决于它有没有拿到 `as_of`。

**为什么 `ok=false` 不是异常**："查不到订单"是**正常业务结果**，不是错误。
抛异常会让模型以为工具坏了从而反复重试；返回 `ok=false` 让模型据此改话术
（"未查询到您的订单"）。

## Mock 适配器

`app/ports/mock_adapters.py`，数据在 `fixtures/business_data.json`。

Mock **不是"假的数据"** —— 它们完整实现了生产适配器必须具备的两条性质
（归属校验 + 掩码）。测试里过不了的归属校验，生产里同样过不了。

| 适配器 | 覆盖 |
|---|---|
| `MockCustomerAdapter` | 3 个客户 + 会员 + 6 条历史工单 |
| `MockProductAdapter` | 5 个商品 + 价格库存（含 1 个缺货） |
| `MockOrderAdapter` | 5 个订单 + 状态快照 |
| `MockLogisticsAdapter` | 3 个运单 + 2 条物流异常 |

> Mock 的 `as_of` 用**固定时间戳**（`2026-12-08 09:00:00`）而不是当前时间 ——
> Mock 数据是静态的，用真实当前时间会让 `as_of` 看起来像实时数据，
> 那是在**对模型撒谎**。

## 接入真 CRM / ERP

实现同样的 Port 接口即可，工具层不用改：

```python
class RealCustomerAdapter:
    def get_customer(self, customer_id: str) -> PortResult:
        resp = crm_http.get(f"/customers/{customer_id}", timeout=3)
        data = resp.json()
        return ok(
            CustomerProfile(
                customer_id=customer_id,
                name=data["name"],
                membership_level=data["level"],
                phone_masked=mask_phone(data["phone"]),   # 掩码仍在本层做
                ...
            ).to_dict(),
            as_of=resp.headers["Date"],
            source="crm",
        )
```

**注意掩码要留在适配器里**，不能推到工具层 —— 换了适配器就容易漏。

## 审计

`app/ports/audit.py` 记录**每一次业务数据访问**：谁、在哪个任务、调了哪个工具、
查了什么、结果如何。

与 `agent_trace` 的分工：

| | `agent_trace` | `business_audit_log` |
|---|---|---|
| 记录什么 | Agent 的**决策过程** | **业务数据的访问行为** |
| 面向谁 | 排查 Agent 行为 | 审计"谁查了谁的订单" |
| 保留期 | 短（调试用） | 长（合规用） |

**写入失败绝不影响主流程** —— 审计是辅助手段，不是主链路的一环。
真出问题要有日志，但不能因此让客服挂掉。
