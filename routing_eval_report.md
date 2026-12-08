# Supervisor 路由准确率评测报告

验收线：准确率 ≥ 90%

## 总览

| 通道 | 用例数 | 正确 | 准确率 | 达标 |
|---|---|---|---|---|
| rule | 22 | 22 | 100.00% | ✅ |
| effective | 22 | 22 | 100.00% | ✅ |
| llm | 22 | 0 | 0.00% | ❌ |

## 通道：rule

| 用例 | 问题 | 期望 | 实际 | 正确 |
|---|---|---|---|---|
| route_order_01 | 我的订单到哪了 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_02 | 订单 SO2026120110001 的状态是什么 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_03 | 快递什么时候能送到 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_04 | 我的包裹显示签收了但我没收到 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_05 | 什么时候发货 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_06 | 帮我查一下运单号 SF123456 的物流轨迹 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_07 | 订单还没发货能取消订单吗 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_08 | 物流一直不更新是什么情况 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_09 | 配送进度能查到吗 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_10 | 我的快递到哪了 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_general_01 | 你们有哪些资费套餐 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_02 | 流量包怎么用 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_03 | 为什么扣费比预期多 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_04 | 怎么开通会员 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_05 | 登录报错验证码收不到 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_06 | 密码忘了怎么重置 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_07 | 退换货政策是什么 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_08 | 怎么开发票 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_09 | 最近有什么优惠活动吗 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_10 | 我想投诉你们的服务 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_11 | 功能入口在哪里找 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_12 | 谢谢你，明白了 | CustomerServiceAgent | CustomerServiceAgent | ✅ |

## 通道：effective

| 用例 | 问题 | 期望 | 实际 | 正确 |
|---|---|---|---|---|
| route_order_01 | 我的订单到哪了 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_02 | 订单 SO2026120110001 的状态是什么 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_03 | 快递什么时候能送到 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_04 | 我的包裹显示签收了但我没收到 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_05 | 什么时候发货 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_06 | 帮我查一下运单号 SF123456 的物流轨迹 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_07 | 订单还没发货能取消订单吗 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_08 | 物流一直不更新是什么情况 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_09 | 配送进度能查到吗 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_order_10 | 我的快递到哪了 | OrderFulfilmentAgent | OrderFulfilmentAgent | ✅ |
| route_general_01 | 你们有哪些资费套餐 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_02 | 流量包怎么用 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_03 | 为什么扣费比预期多 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_04 | 怎么开通会员 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_05 | 登录报错验证码收不到 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_06 | 密码忘了怎么重置 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_07 | 退换货政策是什么 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_08 | 怎么开发票 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_09 | 最近有什么优惠活动吗 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_10 | 我想投诉你们的服务 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_11 | 功能入口在哪里找 | CustomerServiceAgent | CustomerServiceAgent | ✅ |
| route_general_12 | 谢谢你，明白了 | CustomerServiceAgent | CustomerServiceAgent | ✅ |

## 通道：llm

| 用例 | 问题 | 期望 | 实际 | 正确 |
|---|---|---|---|---|
| route_order_01 | 我的订单到哪了 | OrderFulfilmentAgent | （空） | ❌ |
| route_order_02 | 订单 SO2026120110001 的状态是什么 | OrderFulfilmentAgent | （空） | ❌ |
| route_order_03 | 快递什么时候能送到 | OrderFulfilmentAgent | （空） | ❌ |
| route_order_04 | 我的包裹显示签收了但我没收到 | OrderFulfilmentAgent | （空） | ❌ |
| route_order_05 | 什么时候发货 | OrderFulfilmentAgent | （空） | ❌ |
| route_order_06 | 帮我查一下运单号 SF123456 的物流轨迹 | OrderFulfilmentAgent | （空） | ❌ |
| route_order_07 | 订单还没发货能取消订单吗 | OrderFulfilmentAgent | （空） | ❌ |
| route_order_08 | 物流一直不更新是什么情况 | OrderFulfilmentAgent | （空） | ❌ |
| route_order_09 | 配送进度能查到吗 | OrderFulfilmentAgent | （空） | ❌ |
| route_order_10 | 我的快递到哪了 | OrderFulfilmentAgent | （空） | ❌ |
| route_general_01 | 你们有哪些资费套餐 | CustomerServiceAgent | （空） | ❌ |
| route_general_02 | 流量包怎么用 | CustomerServiceAgent | （空） | ❌ |
| route_general_03 | 为什么扣费比预期多 | CustomerServiceAgent | （空） | ❌ |
| route_general_04 | 怎么开通会员 | CustomerServiceAgent | （空） | ❌ |
| route_general_05 | 登录报错验证码收不到 | CustomerServiceAgent | （空） | ❌ |
| route_general_06 | 密码忘了怎么重置 | CustomerServiceAgent | （空） | ❌ |
| route_general_07 | 退换货政策是什么 | CustomerServiceAgent | （空） | ❌ |
| route_general_08 | 怎么开发票 | CustomerServiceAgent | （空） | ❌ |
| route_general_09 | 最近有什么优惠活动吗 | CustomerServiceAgent | （空） | ❌ |
| route_general_10 | 我想投诉你们的服务 | CustomerServiceAgent | （空） | ❌ |
| route_general_11 | 功能入口在哪里找 | CustomerServiceAgent | （空） | ❌ |
| route_general_12 | 谢谢你，明白了 | CustomerServiceAgent | （空） | ❌ |