"""第五阶段测试：统一 Tool Registry 治理 + 角色权限 + 文件工具安全加固。

覆盖任务书第八阶段：
- 8.1 工具注册表（统一元数据管理）
- 8.2 工具权限控制（按角色/会话声明）
- 8.3 文件工具越权修复
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.agent.exceptions import ToolNotFoundError, ToolPermissionError
from app.agent.support_agent import SupportAgent
from app.tools.DateTimeTool import DateTimeTool
from app.tools.FileOperationTool import FileOperationTool
from app.tools.PDFGenerationTool import PDFGenerationTool
from app.tools.RAGSearchTool import RAGSearchTool
from app.tools.ResourceDownloadTool import ResourceDownloadTool
from app.tools.TerminateTool import TerminateTool
from app.tools.TerminalOperationTool import TerminalOperationTool
from app.tools.WebSearchTool import WebSearchTool
from app.tools.registry import (
    DEFAULT_ROLE,
    ROLE_DEVELOPER,
    ROLE_MEMBER,
    ROLE_TOOLS,
    ROLE_VISITOR,
    ToolMetadata,
    ToolRegistry,
    role_at_least,
)
from app.tools.tool_collection import ToolCollection


def build_tools():
    return ToolCollection(
        DateTimeTool(),
        WebSearchTool(),
        RAGSearchTool(),
        TerminateTool(),
        FileOperationTool(),
        PDFGenerationTool(),
        ResourceDownloadTool(),
        TerminalOperationTool(),
    )


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------

def test_registry_registers_tool_with_default_metadata():
    registry = ToolRegistry([DateTimeTool(), TerminalOperationTool()])
    assert len(registry) == 2
    assert registry.has("get_current_datetime")
    assert registry.metadata("terminal").risk == "high"
    assert registry.metadata("terminal").read_only is False
    assert registry.metadata("get_current_datetime").read_only is True


def test_registry_custom_metadata_overrides_default():
    registry = ToolRegistry([DateTimeTool()])
    registry.register_metadata(ToolMetadata(name="get_current_datetime", description="自定义", risk="low"))
    assert registry.metadata("get_current_datetime").description == "自定义"


def test_registry_rejects_tool_without_name():
    class NoName:
        name = ""
    with pytest.raises(ValueError):
        ToolRegistry([NoName()])


def test_role_at_least():
    assert role_at_least(ROLE_DEVELOPER, ROLE_MEMBER)
    assert role_at_least(ROLE_MEMBER, ROLE_MEMBER)
    assert not role_at_least(ROLE_VISITOR, ROLE_MEMBER)
    assert not role_at_least(ROLE_MEMBER, ROLE_DEVELOPER)


# ---------------------------------------------------------------------------
# 角色权限
# ---------------------------------------------------------------------------

def test_visitor_cannot_see_write_or_exec_tools():
    tools = build_tools()
    tools.set_role(ROLE_VISITOR)
    visible = {t.name for t in tools.visible_tools}
    assert "file_operation" not in visible
    assert "pdf_generate" not in visible
    assert "resource_download" not in visible
    assert "terminal" not in visible
    # 只读工具可见
    assert "web_search" in visible
    assert "knowledge_base" in visible


def test_member_can_write_but_not_execute_commands():
    tools = build_tools()
    tools.set_role(ROLE_MEMBER)
    visible = {t.name for t in tools.visible_tools}
    assert "file_operation" in visible
    assert "pdf_generate" in visible
    assert "terminal" not in visible


def test_developer_can_use_all_tools():
    tools = build_tools()
    tools.set_role(ROLE_DEVELOPER)
    visible = {t.name for t in tools.visible_tools}
    assert "terminal" in visible
    assert "file_operation" in visible


def test_to_params_only_exposes_visible_tools():
    """关键：越权工具不能出现在给模型的 function calling 参数里。"""
    tools = build_tools()
    tools.set_role(ROLE_VISITOR)
    names = {p["name"] for p in tools.to_params()}
    assert "terminal" not in names
    assert "file_operation" not in names
    assert "web_search" in names


def test_member_to_params_includes_file_tools():
    tools = build_tools()
    tools.set_role(ROLE_MEMBER)
    names = {p["name"] for p in tools.to_params()}
    assert "file_operation" in names
    assert "terminal" not in names


def test_denied_tools_listed():
    tools = build_tools()
    tools.set_role(ROLE_VISITOR)
    denied = tools.denied_tools
    assert "terminal" in denied
    assert "file_operation" in denied
    assert "web_search" not in denied


def test_default_role_is_member():
    tools = build_tools()
    assert tools.role == DEFAULT_ROLE == ROLE_MEMBER


def test_role_tool_table_covers_all_registered_tools():
    """每个工具都必须出现在某个角色的允许表里，否则永远不可达。"""
    registry = ToolRegistry(build_tools().all_tools())
    union = set()
    for names in ROLE_TOOLS.values():
        union.update(names)
    for name in registry.names():
        assert name in union, f"工具 {name} 不在任何角色的允许列表里"


# ---------------------------------------------------------------------------
# 执行时权限（纵深防御）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_execute_unknown_tool_raises_tool_not_found():
    tools = build_tools()
    with pytest.raises(ToolNotFoundError):
        await tools.execute("no_such_tool", {})


@pytest.mark.asyncio
async def test_execute_denied_tool_raises_permission_error():
    """模型幻觉出越权工具名时，执行侧必须拦截。"""
    tools = build_tools()
    tools.set_role(ROLE_VISITOR)
    with pytest.raises(ToolPermissionError):
        await tools.execute("terminal", {"command": "echo hi"})


@pytest.mark.asyncio
async def test_execute_visible_tool_succeeds():
    tools = build_tools()
    tools.set_role(ROLE_DEVELOPER)
    result = await tools.execute("get_current_datetime", {})
    assert result


# ---------------------------------------------------------------------------
# SupportAgent 角色接入
# ---------------------------------------------------------------------------

def test_support_agent_default_role_member():
    agent = SupportAgent()
    assert agent.available_tools.role == ROLE_MEMBER
    names = {p["name"] for p in agent.available_tools.to_params()}
    assert "file_operation" in names
    assert "terminal" not in names


def test_support_agent_visitor_role_hides_write_tools():
    agent = SupportAgent(role=ROLE_VISITOR)
    names = {p["name"] for p in agent.available_tools.to_params()}
    assert "file_operation" not in names
    assert "terminal" not in names


def test_support_agent_developer_role_has_terminal():
    agent = SupportAgent(role=ROLE_DEVELOPER)
    names = {p["name"] for p in agent.available_tools.to_params()}
    assert "terminal" in names


def test_support_agent_role_can_switch_at_runtime():
    agent = SupportAgent(role=ROLE_VISITOR)
    agent.available_tools.set_role(ROLE_DEVELOPER)
    names = {p["name"] for p in agent.available_tools.to_params()}
    assert "terminal" in names


# ---------------------------------------------------------------------------
# 文件工具安全加固（8.3）
# ---------------------------------------------------------------------------

def test_file_tool_default_root_is_workspace_not_project_root():
    """默认 root 必须是 workspace/，不是项目根（.env 越权修复）。"""
    tool = FileOperationTool()
    assert tool.root_dir.name == "workspace"
    assert tool.root_dir.parent.name == "ai-agent-love-python"
    # 项目根的 .env 必须在 root 之外
    env_path = tool.root_dir.parent / ".env"
    assert tool.root_dir not in env_path.parents


def test_file_tool_rejects_env_read():
    tool = FileOperationTool()
    with pytest.raises(PermissionError):
        tool._run("read", "../.env")


def test_file_tool_rejects_sensitive_names():
    tool = FileOperationTool()
    for name in (".env", "id_rsa", "server.pem", "private.key"):
        with pytest.raises(PermissionError):
            tool._run("read", name)


def test_file_tool_rejects_sensitive_dirs():
    tool = FileOperationTool()
    with pytest.raises(PermissionError):
        tool._run("read", ".git/config")
    with pytest.raises(PermissionError):
        tool._run("read", "../.ssh/id_rsa")


def test_file_tool_rejects_path_traversal():
    tool = FileOperationTool()
    with pytest.raises(PermissionError):
        tool._run("read", "../../../etc/passwd")


def test_file_tool_rejects_absolute_path():
    tool = FileOperationTool()
    with pytest.raises(PermissionError):
        tool._run("read", "C:/Windows/win.ini")


def test_file_tool_allows_normal_file_in_workspace(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    tool = FileOperationTool(root_dir=root)
    (root / "note.txt").write_text("hello", encoding="utf-8")
    assert tool._run("read", "note.txt") == "hello"


def test_file_tool_write_and_list(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    tool = FileOperationTool(root_dir=root)
    tool._run("write", "sub/out.txt", content="data")
    assert (root / "sub" / "out.txt").read_text(encoding="utf-8") == "data"
    assert "out.txt" in tool._run("list", "sub")


def test_file_tool_blacklist_applies_even_with_explicit_root(tmp_path):
    """即便显式指定 root_dir 指到项目根，敏感文件仍被拉黑。"""
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    tool = FileOperationTool(root_dir=tmp_path)
    with pytest.raises(PermissionError):
        tool._run("read", ".env")


def test_resource_download_blocks_executable_suffix():
    tool = ResourceDownloadTool()
    with pytest.raises(PermissionError):
        tool._run("https://example.com/x.exe", filename="x.exe")


def test_resource_download_output_inside_workspace():
    tool = ResourceDownloadTool()
    assert "workspace" in tool.output_dir.parts


def test_pdf_output_inside_workspace():
    tool = PDFGenerationTool()
    assert "workspace" in tool.output_dir.parts
