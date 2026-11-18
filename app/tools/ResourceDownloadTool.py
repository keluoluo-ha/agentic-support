"""资源下载工具：下载 HTTP/HTTPS 资源到本地工作目录。

第五阶段安全加固（8.3）：
- 输出目录从项目根的 `downloads/` 收紧到 `<项目根>/workspace/downloads`，
  避免把 Agent 产出物散落在源码目录里；
- 文件名必须是简单文件名（防目录穿越）——原实现已有，保留；
- 扩展名黑名单：拒绝下载可执行/脚本类文件（`.exe` / `.sh` / `.bat` 等），
  避免"下载即落地可执行文件"。
"""
from pathlib import Path
from urllib.parse import urlparse

import requests
from pydantic import BaseModel, Field

from app.tools.base_tool import BaseTool


class ResourceDownloadInput(BaseModel):
    url: str = Field(description="需要下载的 HTTP/HTTPS 地址")
    filename: str | None = Field(default=None, description="可选输出文件名")


# 禁止下载的扩展名（可执行文件 / 脚本）
BLOCKED_SUFFIXES: frozenset[str] = frozenset({
    ".exe", ".dll", ".so", ".dylib", ".bat", ".cmd", ".ps1", ".sh",
    ".com", ".scr", ".msi", ".jar", ".vbs", ".hta",
})


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class ResourceDownloadTool(BaseTool):
    name: str = "resource_download"
    description: str = "下载 HTTP 或 HTTPS 资源并返回本地文件路径"
    args_schema: type[BaseModel] = ResourceDownloadInput
    output_dir: Path = Path("downloads")
    def __init__(self, output_dir: str | Path | None = None, **kwargs):
        if output_dir is None:
            resolved = (_project_root() / "workspace" / "downloads").resolve()
        else:
            resolved = Path(output_dir).resolve()
        super().__init__(output_dir=resolved, **kwargs)

    def _run(self, url: str, filename: str | None = None) -> str:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("url must use HTTP or HTTPS")
        if filename is None:
            filename = Path(parsed.path).name or "downloaded_resource"
        if Path(filename).name != filename:
            raise ValueError("filename must be a simple filename")
        if Path(filename).suffix.lower() in BLOCKED_SUFFIXES:
            raise PermissionError(
                f"拒绝下载可执行/脚本类文件：{Path(filename).suffix}"
            )
        self.output_dir.mkdir(parents=True, exist_ok=True)
        output_path = self.output_dir / filename
        response = requests.get(url, stream=True, timeout=30)
        response.raise_for_status()
        with output_path.open("wb") as output:
            for chunk in response.iter_content(chunk_size=1024 * 64):
                if chunk:
                    output.write(chunk)
        return str(output_path)

    async def _arun(self, url: str, filename: str | None = None) -> str:
        return self._run(url, filename)
