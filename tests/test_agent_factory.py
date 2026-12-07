"""AgentFactory 测试（阶段 3.1）。

验证：按配置装配 Agent，工具集/提示词/Skill 都受配置控制。
"""
import pytest

from app.agent.factory import AgentConfig, AgentFactory, build_tools


class TestBuildTools:
    def test_builds_configured_tools(self):
        tools = build_tools(AgentConfig(tool_names=("get_current_datetime", "terminate")))
        names = sorted(getattr(t, "name") for t in tools)
        assert names == ["get_current_datetime", "terminate"]

    def test_unknown_tool_is_skipped(self):
        tools = build_tools(AgentConfig(tool_names=("get_current_datetime", "no_such_tool")))
        assert len(tools) == 1

    def test_empty_config(self):
        assert build_tools(AgentConfig(tool_names=())) == []


class TestAgentFactory:
    def test_creates_agent_with_prompts(self):
        agent = AgentFactory().create()
        assert agent.system_prompt
        assert agent.next_prompt
        assert agent.rereading_prompt
        assert "客服" in agent.system_prompt

    def test_agent_has_skills_attached(self):
        agent = AgentFactory().create()
        assert agent.skill_selector is not None
        assert agent.skill_loader is not None
        # 客服 Skill 根目录里的三个领域 Skill 都在
        assert agent.skill_selector.registry.has("account_billing")
        assert agent.skill_selector.registry.has("order_after_sales")
        assert agent.skill_selector.registry.has("product_inquiry")

    def test_can_disable_skills(self):
        agent = AgentFactory().create(skill_root=None)
        assert agent.skill_selector is None

    def test_role_limits_tools(self):
        """customer 角色看不到文件操作类工具。"""
        agent = AgentFactory().create(role="customer")
        names = {p["name"] for p in agent.available_tools.to_params()}
        assert "knowledge_base" in names
        assert "file_operation" not in names

    def test_agent_role_sees_more_tools(self):
        agent = AgentFactory().create(role="agent")
        names = {p["name"] for p in agent.available_tools.to_params()}
        assert "file_operation" in names

    def test_prompt_hashes(self):
        hashes = AgentFactory().prompt_hashes()
        assert "customer_service.system" in hashes
        assert len(hashes["customer_service.system"]) == 16

    def test_config_to_dict(self):
        data = AgentConfig().to_dict()
        assert data["role"] == "customer"
        assert "knowledge_base" in data["tool_names"]

    def test_overrides_take_effect(self):
        agent = AgentFactory().create(role="agent")
        names = {p["name"] for p in agent.available_tools.to_params()}
        assert "pdf_generate" in names
