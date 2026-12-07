"""第四阶段测试：Skill Registry / Selector / Loader。

覆盖任务书第六阶段：
- 6.1 Skill 元数据管理（skill.yaml + instructions.md，动态加载）
- 6.2 Skill 选择（基于意图匹配）
- 规则通道（主）/ LLM 通道（增强）/ 降级 三条路径

2026-12 客服化改造：情感类 Skill（emotional_support / relationship_advice）
已移除，新增独立根目录下的客服 Skill（customer_service）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.skills.loader import SkillLoader
from app.skills.metadata import (
    SkillMetadata,
    dumps_metadata,
    load_metadata_file,
    parse_simple_yaml,
)
from app.skills.registry import (
    SkillRegistry,
    customer_service_skills_root,
    get_customer_service_registry,
    get_registry,
)
from app.skills.selector import SkillSelection, SkillSelector
from tests.fakes import FakeLLM

SKILL_ROOT = Path(__file__).resolve().parents[1] / "app" / "skills"


# ---------------------------------------------------------------------------
# 元数据解析
# ---------------------------------------------------------------------------

def test_parse_simple_yaml_scalars_lists_and_types():
    text = """
name: demo
description: 演示技能
version: 2.0.0
priority: 30
enabled: false
keywords:
  - 关键词一
  - 关键词二
tools: [read, write]
"""
    data = parse_simple_yaml(text)
    assert data["name"] == "demo"
    assert data["description"] == "演示技能"
    assert data["version"] == "2.0.0"
    assert data["priority"] == 30
    assert data["enabled"] is False
    assert data["keywords"] == ["关键词一", "关键词二"]
    assert data["tools"] == ["read", "write"]


def test_parse_simple_yaml_ignores_comments_and_blank_lines():
    text = """
# 这是注释

name: demo   # 行尾注释
"""
    data = parse_simple_yaml(text)
    assert data["name"] == "demo   # 行尾注释"


def test_metadata_roundtrip():
    metadata = SkillMetadata(
        name="x", description="d", version="1.2.3",
        keywords=["a"], tools=["t"], priority=7, enabled=True,
    )
    text = dumps_metadata(metadata)
    reparsed = parse_simple_yaml(text)
    assert reparsed["name"] == "x"
    assert reparsed["version"] == "1.2.3"
    assert reparsed["keywords"] == ["a"]
    assert reparsed["priority"] == 7


def test_real_skill_files_parse():
    """实际落盘的 skill.yaml 必须都能解析。"""
    checked = 0
    for directory in sorted(SKILL_ROOT.rglob("*")):
        if not directory.is_dir():
            continue
        metadata_file = directory / "skill.yaml"
        if not metadata_file.exists():
            continue
        metadata = load_metadata_file(metadata_file)
        assert metadata.name, f"{directory.name} 缺少 name"
        assert metadata.keywords, f"{directory.name} 缺少 keywords"
        assert metadata.version
        checked += 1
    assert checked >= 3


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------

def test_registry_scans_all_skills():
    """默认注册表只包含通用 Skill，情感 Skill 已下线。"""
    registry = get_registry(refresh=True)
    assert registry.load_errors == []
    for name in ("daily_consultation", "document_processing"):
        assert registry.has(name), f"缺少 skill: {name}"
        assert registry.path_of(name) is not None
    # 情感 Skill 已彻底移除
    assert not registry.has("emotional_support")
    assert not registry.has("relationship_advice")


def test_customer_service_registry_is_isolated():
    """客服注册表只含客服 Skill，不会加载其它根目录的 Skill。"""
    registry = get_customer_service_registry(refresh=True)
    assert registry.has("customer_service")
    assert not registry.has("daily_consultation")
    assert not registry.has("document_processing")
    assert not registry.has("emotional_support")
    assert registry.load_errors == []


def test_customer_service_skills_root_exists():
    assert customer_service_skills_root().exists()


def test_registry_get_and_by_scenario():
    registry = get_customer_service_registry(refresh=True)
    metadata = registry.get("customer_service")
    assert metadata is not None
    assert metadata.description
    service = registry.by_scenario("customer_service")
    assert any(s.name == "customer_service" for s in service)


def test_registry_skips_broken_skill(tmp_path):
    """坏掉的 skill.yaml 不应让整个注册表挂掉。"""
    (tmp_path / "good").mkdir()
    (tmp_path / "good" / "skill.yaml").write_text("name: good\nkeywords:\n  - a\n", encoding="utf-8")
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "skill.yaml").write_text("name: bad\nkeywords:\n  - a\n", encoding="utf-8")
    # 制造一个坏文件
    (tmp_path / "bad2").mkdir()
    (tmp_path / "bad2" / "skill.yaml").write_bytes(b"\xff\xfe\x00invalid")

    registry = SkillRegistry(tmp_path).scan()
    assert registry.has("good")
    assert registry.load_errors  # 坏文件被记录


def test_registry_disabled_skill_not_registered(tmp_path):
    directory = tmp_path / "off"
    directory.mkdir()
    (directory / "skill.yaml").write_text("name: off\nenabled: false\nkeywords:\n  - a\n", encoding="utf-8")
    registry = SkillRegistry(tmp_path).scan()
    assert not registry.has("off")


# ---------------------------------------------------------------------------
# 选择器：规则通道
# ---------------------------------------------------------------------------

@pytest.fixture()
def selector():
    return SkillSelector(get_customer_service_registry(refresh=True), default_skill="customer_service", llm=None)


@pytest.mark.parametrize(("text", "expected"), [
    # 阶段 3.2：客服 Skill 拆成账号账单 / 订单售后 / 商品咨询三个领域，
    # 通用 customer_service 降为兜底。路由期望同步更新。
    ("我要转人工客服", "customer_service"),
    ("我的订单要退款，怎么处理", "order_after_sales"),
    ("我要投诉这个问题", "order_after_sales"),
    ("登录不上密码忘了", "account_billing"),
    ("怎么开发票", "account_billing"),
    ("这个产品参数有什么区别", "product_inquiry"),
])
def test_rule_channel_selects_expected_skill(selector, text, expected):
    selection = selector.select(text)
    assert selection.skill_name == expected
    assert selection.channel == "rule"


def test_fallback_prefers_general_skill(selector):
    """阶段 3.2：没有领域关键词时走通用兜底，而不是 priority 最高的领域 Skill。

    "你好"只是打招呼，不该加载一整套售后规范。
    """
    selection = selector.select("你好")
    assert selection.skill_name == "customer_service"
    assert selection.channel == "default"


def test_rule_channel_works_without_llm(selector):
    """规则通道完全不依赖 LLM。"""
    assert selector.llm is None
    selection = selector.select("我要转人工")
    assert selection.skill_name == "customer_service"
    assert selection.is_confident


def test_no_match_falls_back_to_default(selector):
    selection = selector.select("zzzz qqqq")
    assert selection.channel == "default"
    assert selection.skill_name == "customer_service"
    assert selection.confidence < 0.5


def test_match_score_deduplicates_case_insensitive_keywords():
    metadata = SkillMetadata(name="t", keywords=["pdf", "PDF", "Pdf"])
    score, hits = metadata.match_score("生成 pdf 报告")
    # 去重生效：只命中一次(+2)，且位置靠前额外 +1
    assert len(hits) == 1
    assert score == 3

    # 位置靠后则不加位置分
    score_late, _ = metadata.match_score("x" * 30 + " pdf")
    assert score_late == 2


def test_match_score_intent_regex_gives_higher_weight():
    metadata = SkillMetadata(name="t", keywords=["退款"], intents=["(退款).*(怎么办)"])
    keyword_only, _ = metadata.match_score("我要退款")
    both, _ = metadata.match_score("我要退款怎么办")
    assert both > keyword_only


def test_invalid_intent_regex_does_not_crash():
    metadata = SkillMetadata(name="t", intents=["(unclosed"])
    score, hits = metadata.match_score("任意文本")
    assert score == 0


def test_priority_breaks_ties():
    """同分时按 priority 取高者。"""
    registry = SkillRegistry()
    registry.register(SkillMetadata(name="low", keywords=["测试"], priority=1))
    registry.register(SkillMetadata(name="high", keywords=["测试"], priority=99))
    selector = SkillSelector(registry)
    assert selector.select("测试一下").skill_name == "high"


# ---------------------------------------------------------------------------
# 选择器：LLM 通道 + 降级
# ---------------------------------------------------------------------------

def test_llm_channel_used_when_no_rule_match():
    llm = FakeLLM(["customer_service"])
    selector = SkillSelector(get_customer_service_registry(refresh=True), llm=llm)
    selection = selector.select("zzz qqq 完全没有关键词")
    assert selection.channel == "llm"
    assert selection.skill_name == "customer_service"


def test_llm_channel_passes_message_objects():
    """LLM 通道必须传 Message 对象（LLM 层按 Message.to_dict 序列化）。

    回归测试：曾因传 raw dict 导致 'dict' object has no attribute 'to_dict'，
    LLM 通道 100% 降级失效。
    """
    from app.schema import Message

    captured = {}

    class CapturingLLM:
        def ask_tool(self, messages, system_msgs=None, tools=None):
            captured["messages"] = messages
            return type("R", (), {"content": "customer_service"})()

    selector = SkillSelector(get_customer_service_registry(refresh=True), llm=CapturingLLM())
    selection = selector.select("zzz qqq 完全没有关键词")

    assert selection.channel == "llm"
    assert selection.skill_name == "customer_service"
    # 传的是 Message 对象，且能被 LLM 层序列化
    assert all(isinstance(m, Message) for m in captured["messages"])
    assert captured["messages"][0].to_dict()["role"] == "user"
    assert "customer_service" in captured["messages"][0].content


def test_llm_channel_uses_owner_current_llm():
    """回归测试：selector 必须用 owner（Agent）**当前**的 llm。

    曾经的 Bug：CustomerServiceAgent 在构造时把 `self.llm` 传给 selector，
    之后 Agent 的 llm 被替换成 FakeLLM，selector 仍持有旧的真实 LLM
    -> 以为在用 Mock，实际在调真实付费接口（且欠费时静默降级，掩盖了问题）。
    """
    from app.schema import Message

    class Owner:
        def __init__(self):
            self.llm = FakeLLM(["customer_service"])

    owner = Owner()
    selector = SkillSelector(get_customer_service_registry(refresh=True), owner=owner)
    assert selector.llm is None  # 没显式传 llm

    selection = selector.select("zzz qqq 完全没有关键词")
    assert selection.channel == "llm"
    assert selection.skill_name == "customer_service"
    # 用的确实是 owner 的 llm
    assert len(owner.llm.calls) == 1


def test_llm_channel_reflects_llm_replacement():
    """owner 换 llm 后，selector 要立刻用新的。"""
    class Owner:
        def __init__(self):
            self.llm = FakeLLM(["customer_service"])

    owner = Owner()
    selector = SkillSelector(get_registry(refresh=True), owner=owner)
    selector.select("zzz qqq")
    assert len(owner.llm.calls) == 1

    # 换成新的 llm
    owner.llm = FakeLLM(["daily_consultation"])
    selection = selector.select("zzz qqq")
    assert selection.skill_name == "daily_consultation"
    assert len(owner.llm.calls) == 1


def test_llm_channel_handles_dict_response():
    """LLM 返回 dict（部分 SDK 形态）也要能解析。"""

    class DictLLM:
        def ask_tool(self, messages, system_msgs=None, tools=None):
            return {"content": "customer_service"}

    selector = SkillSelector(get_customer_service_registry(refresh=True), llm=DictLLM())
    selection = selector.select("zzz qqq")
    assert selection.channel == "llm"
    assert selection.skill_name == "customer_service"


def test_llm_channel_parses_name_with_extra_text():
    llm = FakeLLM(["根据你的描述，我选择 customer_service 这个技能"])
    selector = SkillSelector(get_customer_service_registry(refresh=True), llm=llm)
    selection = selector.select("zzz qqq")
    assert selection.skill_name == "customer_service"


def test_llm_failure_degrades_to_fallback_not_crash():
    """LLM 欠费/异常时必须静默降级，不能影响主链路。"""

    class BrokenLLM:
        def ask_tool(self, messages, system_msgs=None, tools=None):
            raise RuntimeError("Error code: 400 - Arrearage (欠费)")

    selector = SkillSelector(get_customer_service_registry(refresh=True), llm=BrokenLLM())
    selection = selector.select("zzz qqq 完全没有关键词")
    assert selection.channel == "fallback"
    assert selection.llm_error is not None
    assert selection.skill_name  # 仍然返回一个可用 Skill


def test_llm_empty_response_degrades():
    llm = FakeLLM([""])
    selector = SkillSelector(get_customer_service_registry(refresh=True), llm=llm)
    selection = selector.select("zzz qqq")
    assert selection.channel in ("fallback", "default")
    assert selection.skill_name


def test_llm_unparsable_response_degrades():
    llm = FakeLLM(["!!!完全无法识别!!!"])
    selector = SkillSelector(get_customer_service_registry(refresh=True), llm=llm)
    selection = selector.select("zzz qqq")
    assert selection.channel in ("fallback", "default")
    assert selection.skill_name


def test_use_llm_false_skips_llm_entirely():
    llm = FakeLLM(["customer_service"])
    selector = SkillSelector(get_customer_service_registry(refresh=True), llm=llm)
    selection = selector.select("zzz qqq", use_llm=False)
    assert selection.channel == "default"


def test_constructor_use_llm_false_is_respected():
    """构造参数 `use_llm=False` 必须生效（回归修复）。

    原实现在"规则未命中"分支写的是 `(use_llm is None or use_llm)`，
    语义变成"None 时一律走 LLM 通道"，导致构造参数被静默忽略。
    调用方（包括测试）无法关闭 LLM 通道。
    """
    llm = FakeLLM(["customer_service"])
    selector = SkillSelector(get_customer_service_registry(refresh=True), llm=llm, use_llm=False)
    selection = selector.select("zzz qqq")
    assert selection.channel == "default", "use_llm=False 时不应走 LLM 通道"
    assert llm.calls == [], "use_llm=False 时不应发起 LLM 调用"


def test_constructor_use_llm_true_still_uses_llm():
    """对称验证：use_llm=True 时 LLM 通道仍可走。"""
    llm = FakeLLM(["customer_service"])
    selector = SkillSelector(get_customer_service_registry(refresh=True), llm=llm, use_llm=True)
    selection = selector.select("zzz qqq")
    assert selection.channel == "llm"
    assert selection.skill_name == "customer_service"


# ---------------------------------------------------------------------------
# 加载器
# ---------------------------------------------------------------------------

def test_loader_reads_instructions():
    loader = SkillLoader(get_customer_service_registry(refresh=True))
    loaded = loader.load("customer_service")
    assert loaded is not None
    assert "客服" in loaded.instructions
    assert loaded.version
    assert "knowledge_base" in loaded.tools


def test_loader_missing_skill_returns_none():
    loader = SkillLoader(get_customer_service_registry(refresh=True))
    assert loader.load("no_such_skill") is None


def test_loader_caches_and_invalidates():
    loader = SkillLoader(get_customer_service_registry(refresh=True))
    loader.load("customer_service")
    assert "customer_service" in loader.loaded_names()
    loader.invalidate("customer_service")
    assert "customer_service" not in loader.loaded_names()


def test_loader_truncates_long_instructions():
    loader = SkillLoader(get_customer_service_registry(refresh=True), max_instruction_chars=10)
    loaded = loader.load("customer_service")
    assert loaded.truncated is True
    assert len(loaded.instructions) == 10


def test_loader_build_context_contains_skill_name():
    loader = SkillLoader(get_customer_service_registry(refresh=True))
    loaded = loader.load("customer_service")
    context = loader.build_context([loaded])
    assert "customer_service" in context
    assert "推荐工具" in context


def test_loader_context_empty_for_no_skills():
    loader = SkillLoader(get_customer_service_registry(refresh=True))
    assert loader.build_context([]) == ""


def test_loader_load_many():
    loader = SkillLoader(get_customer_service_registry(refresh=True))
    loaded = loader.load_many(["customer_service", "no_such_skill", "nope"])
    assert len(loaded) == 1
