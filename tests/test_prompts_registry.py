"""提示词注册表测试（阶段 3.1）。

覆盖：
1. YAML 能被解析（两段式格式）；
2. 哈希稳定且随内容变化；
3. 文件缺失时回退到内置提示词（不崩）。
"""
import pytest

from app.prompts_registry import (
    BUILTIN_PROMPTS,
    CONTRACT_FREE_TEXT,
    PROMPT_NEXT_STEP,
    PROMPT_REREADING,
    PROMPT_SYSTEM,
    PromptRegistry,
    compute_hash,
    get_prompt_registry,
    load_prompt_file,
    parse_prompt_yaml,
)


class TestParseYaml:
    def test_parses_header_and_body(self):
        meta, body = parse_prompt_yaml(
            "id: a.b\nversion: 1.2.3\noutput_contract: free_text\n---\n正文内容\n第二行"
        )
        assert meta["id"] == "a.b"
        assert meta["version"] == "1.2.3"
        assert meta["output_contract"] == "free_text"
        assert body == "正文内容\n第二行"

    def test_body_keeps_special_characters(self):
        """正文是自由文本 —— 冒号、引号、缩进都不该被 YAML 语法吃掉。"""
        text = 'id: x\n---\n他说："你好: 是的"\n  - 列表项\n'
        _meta, body = parse_prompt_yaml(text)
        assert '"你好: 是的"' in body
        assert "- 列表项" in body

    def test_no_separator(self):
        meta, body = parse_prompt_yaml("id: x\nversion: 1.0")
        assert meta["id"] == "x"
        assert body == ""

    def test_empty(self):
        meta, body = parse_prompt_yaml("")
        assert meta == {}
        assert body == ""


class TestHash:
    def test_hash_is_stable(self):
        assert compute_hash("abc") == compute_hash("abc")

    def test_hash_changes_with_content(self):
        assert compute_hash("abc") != compute_hash("abd")

    def test_hash_length(self):
        assert len(compute_hash("abc")) == 16

    def test_empty_hash(self):
        assert compute_hash("") == compute_hash("")


class TestRegistry:
    def test_loads_builtin_prompts(self):
        registry = PromptRegistry().load()
        assert registry.get(PROMPT_SYSTEM) is not None
        assert registry.get(PROMPT_NEXT_STEP) is not None
        assert registry.get(PROMPT_REREADING) is not None

    def test_yaml_overrides_builtin(self):
        """YAML 存在时用它，不用内置版本。"""
        registry = get_prompt_registry()
        prompt = registry.get(PROMPT_SYSTEM)
        assert prompt is not None
        assert prompt.source == "yaml"
        assert prompt.version == "2.0.0"
        assert prompt.output_contract == CONTRACT_FREE_TEXT

    def test_missing_directory_falls_back_to_builtin(self, tmp_path):
        """目录不存在 -> 回退内置提示词，不崩。"""
        registry = PromptRegistry(directory=tmp_path / "nope").load()
        prompt = registry.get(PROMPT_SYSTEM)
        assert prompt is not None
        assert prompt.source == "builtin"
        assert prompt.content == BUILTIN_PROMPTS[PROMPT_SYSTEM].strip()

    def test_broken_yaml_file_falls_back(self, tmp_path):
        """损坏的 YAML 文件被跳过，内置提示词仍在。"""
        (tmp_path / "customer_service.system.yaml").write_text(
            "id: customer_service.system\n---\n", encoding="utf-8"
        )
        registry = PromptRegistry(directory=tmp_path).load()
        prompt = registry.get(PROMPT_SYSTEM)
        assert prompt is not None
        assert prompt.source == "builtin"
        assert registry.load_errors

    def test_hashes_map(self):
        registry = get_prompt_registry()
        hashes = registry.hashes()
        assert PROMPT_SYSTEM in hashes
        assert len(hashes[PROMPT_SYSTEM]) == 16

    def test_content_of_unknown_id_is_empty(self):
        assert get_prompt_registry().content("no.such.prompt") == ""


class TestAppPrompts:
    def test_system_prompt_not_empty(self):
        from app.prompts import SYSTEM_PROMPT

        assert SYSTEM_PROMPT
        assert "客服" in SYSTEM_PROMPT

    def test_function_accessors(self):
        from app.prompts import (
            get_next_step_prompt,
            get_rereading_prompt,
            get_system_prompt,
        )

        assert get_system_prompt()
        assert get_next_step_prompt()
        assert get_rereading_prompt()
