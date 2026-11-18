"""文件操作工具：在受限工作目录内读/写/列文件。

第五阶段安全加固（8.3）：
第一阶段审查发现 P0 越权 —— 原实现的 `root_dir` 默认是 `.`（项目根目录），
且没有任何敏感文件拦截，意味着模型可以读到项目根下的 `.env`（内含 API Key、
数据库口令）。本版做三件事：

1. **root_dir 收紧到专门的工作目录**（默认 `<项目根>/workspace`），
   项目源码、`.env`、数据库配置都在工作目录之外，物理上不可达；
2. **敏感文件黑名单**：即便有人把 root_dir 指到项目根，
   `.env` / `*.key` / `*.pem` / `id_rsa` 等仍然被拒绝；
3. **路径逃逸防护**：`.resolve()` + `relative_to` 校验，`../` 穿越无效。

原 `root_dir` 参数保留（向后兼容），但默认值改变，且新增 `workspace_root` 配置。
"""
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from app.tools.base_tool import BaseTool


class FileOperationInput(BaseModel):
    file_operation: Literal["read", "write", "list"] = Field(description="文件操作类型")
    path: str = Field(default=".", description="工作目录内的相对路径")
    content: str | None = Field(default=None, description="写入文件的内容")


# 敏感文件名黑名单（小写匹配）
SENSITIVE_NAMES: frozenset[str] = frozenset({
    ".env", ".env.local", ".env.production", ".env.development",
    "credentials", "secrets", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    ".netrc", ".pgpass", ".my.cnf", ".htpasswd", "shadow", "master.key",
})

# 敏感扩展名黑名单
SENSITIVE_SUFFIXES: frozenset[str] = frozenset({
    ".key", ".pem", ".pfx", ".p12", ".jks", ".keystore",
    ".pyd", ".ppk", ".asc", ".gpg",
})

# 敏感目录名（命中路径中任意一段即拒绝）
SENSITIVE_DIRS: frozenset[str] = frozenset({
    ".git", ".ssh", ".aws", ".azure", ".gnupg", ".docker",
    "secrets", "credentials",
})


def _project_root() -> Path:
    """项目根目录（app/tools/ 的上两级）。"""
    return Path(__file__).resolve().parents[2]


class FileOperationTool(BaseTool):
    name: str = "file_operation"
    description: str = "在受限工作目录内读取、写入或列出文件"
    args_schema: type[BaseModel] = FileOperationInput
    root_dir: Path = Path(".")

    def __init__(
        self,
        root_dir: str | Path | None = None,
        *,
        workspace_name: str = "workspace",
        **kwargs,
    ):
        """
        参数
            root_dir: 工作目录。None 表示用默认的 `<项目根>/workspace`。
                      显式传入时仍会套用敏感文件黑名单与路径逃逸防护。
            workspace_name: 默认工作目录名（仅在 root_dir 为 None 时使用）。
        """
        if root_dir is None:
            resolved_root = (_project_root() / workspace_name).resolve()
        else:
            resolved_root = Path(root_dir).resolve()
        super().__init__(root_dir=resolved_root, **kwargs)

    # -- 安全校验 -----------------------------------------------------------
    def _is_sensitive(self, target: Path) -> bool:
        """判断目标路径是否命中敏感文件/目录黑名单。"""
        name = target.name.lower()
        if name in SENSITIVE_NAMES:
            return True
        if target.suffix.lower() in SENSITIVE_SUFFIXES:
            return True
        # 路径中任意一段命中敏感目录名即拒绝
        for part in target.parts:
            if part.lower() in SENSITIVE_DIRS:
                return True
        return False

    def _safe_path(self, path: str) -> Path:
        """把相对路径解析为工作目录内的绝对路径，拒绝越界与敏感文件。"""
        # 绝对路径直接拒绝（工具只允许相对路径）
        candidate_raw = Path(path)
        if candidate_raw.is_absolute():
            raise PermissionError("只允许使用工作目录内的相对路径")

        candidate = (self.root_dir / candidate_raw).resolve()
        try:
            candidate.relative_to(self.root_dir)
        except ValueError as exc:
            raise PermissionError("path escapes the allowed workspace") from exc

        if self._is_sensitive(candidate):
            raise PermissionError(
                f"拒绝访问敏感文件：{candidate.name}（密钥/凭据类文件不对 Agent 开放）"
            )
        return candidate

    # -- 执行 ---------------------------------------------------------------
    def _run(
        self,
        file_operation: Literal["read", "write", "list"],
        path: str = ".",
        content: str | None = None,
    ) -> str:
        target = self._safe_path(path)
        if file_operation == "read":
            if not target.is_file():
                raise FileNotFoundError(path)
            return target.read_text(encoding="utf-8")
        if file_operation == "list":
            if not target.is_dir():
                raise NotADirectoryError(path)
            return "\n".join(sorted(item.name for item in target.iterdir()))
        if content is None:
            raise ValueError("content is required for write")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return str(target)

    async def _arun(
        self,
        file_operation: Literal["read", "write", "list"],
        path: str = ".",
        content: str | None = None,
    ) -> str:
        return self._run(file_operation, path, content)
