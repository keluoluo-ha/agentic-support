"""护栏（Guardrails）总入口（阶段 4.7）。

两个方向：

| 方向 | 模块 | 拦什么 |
|---|---|---|
| **输入** | `input_guard` | 提示词注入特征、危险命令 |
| **输出** | `output_guard` | 工具输出里的敏感信息、外部内容打不可信标记 |

护栏的统一原则：**拦截不抛 500**。

命中护栏时，走的是"转成一条 Observation 回灌模型 + 记 Trace"的路子 ——
模型自己向用户解释为什么做不了，而不是整个请求崩掉。

理由：护栏是**业务连续性**的一部分。如果命中护栏就 500，
用户看到的是"系统错误"，而不是"这个请求我不能按你说的做"——
后者对客服场景才是有用信息。

> 阶段 4 的护栏是**基线版**：规则明确、无误报优先。
> 后续阶段可以在此基础上加语义检测，但那时应该**保留**这里的规则层
> 作为确定性的第一道防线。
"""
from app.guardrails.input_guard import (
    GuardrailVerdict,
    block_message,
    check_input,
)
from app.guardrails.output_guard import (
    OutputGuardResult,
    UNTRUSTED_PREFIX,
    UNTRUSTED_SUFFIX,
    guard_output,
    is_untrusted_tool,
    sanitize,
)

__all__ = [
    "GuardrailVerdict",
    "OutputGuardResult",
    "block_message",
    "check_input",
    "guard_output",
    "is_untrusted_tool",
    "sanitize",
    "UNTRUSTED_PREFIX",
    "UNTRUSTED_SUFFIX",
]
