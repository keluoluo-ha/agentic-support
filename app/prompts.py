# app/prompts.py
# 集中管理 Agent 的提示词，方便后续调参与维护
#
# 阶段 3.1 改造：提示词从**Python 常量**迁移到 **YAML 文件 + 提示词注册表**。
#
#   真正的内容在 app/prompt_templates/*.yaml，由 app/prompts_registry.py 加载：
#   - 带 id / version / output_contract 元数据；
#   - 加载时计算 prompt_hash，可记入 Trace 核对版本；
#   - 文件缺失/损坏时回退到内置提示词（注册表里的 BUILTIN_PROMPTS）。
#
# 本模块保留同名常量，**向后兼容** —— 现有调用方（`from app.prompts import SYSTEM_PROMPT`）
# 无需改动，但拿到的已经是注册表里的内容（YAML 优先）。
#
# 为什么保留这一层而不是让调用方直接用注册表：
#   常量导入是"模块加载时求值"的写法，改了 YAML 需要重启进程才生效。
#   这里刻意额外提供**函数式**取值（见下方 get_* 函数），让 YAML 改动能被感知。

from app.advisor.rereading_advisor import RereadingAdvisor
from app.prompts_registry import (
    PROMPT_NEXT_STEP,
    PROMPT_REREADING,
    PROMPT_SYSTEM,
    get_prompt_registry,
)


def _load(prompt_id: str) -> str:
    """从提示词注册表取提示词正文。

    注册表内部有缓存。改完 YAML 后调用
    ``get_prompt_registry().load(force=True)`` 即可生效，不需要重启进程。
    """
    content = get_prompt_registry().content(prompt_id)
    if content:
        return content
    # 注册表也没拿到（极端情况）—— 退回重读顾问的兜底
    return RereadingAdvisor().build_prompt()


def get_system_prompt() -> str:
    """客服系统提示词。"""
    return _load(PROMPT_SYSTEM)


def get_next_step_prompt() -> str:
    """下一步行动提示词。"""
    return _load(PROMPT_NEXT_STEP)


def get_rereading_prompt() -> str:
    """执行前重读约束提示词。"""
    return _load(PROMPT_REREADING)


# ---------------------------------------------------------------------------
# 向后兼容的模块级常量
#
# ⚠️ 这些是**导入时求值**的快照。改了 YAML 不会自动更新它们 ——
# 需要重新导入模块（或 load(force=True) 后重启）。
# 新代码请用上面的函数式取值。
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = _load(PROMPT_SYSTEM)
NEXT_STEP_PROMPT = _load(PROMPT_NEXT_STEP)
REREADING_PROMPT = _load(PROMPT_REREADING)
