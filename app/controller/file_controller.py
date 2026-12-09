"""PDF 文件接口（`/api/files/pdf/*`）。

阶段 10.1：**要求鉴权**。

权限
----
`pdf_generate` 是 `min_role=agent` 的工具（`app/tools/registry.py`）——
customer 不该能生成/下载 PDF。所以这两个接口要求 **agent 及以上**。

`/pdf/list` 为什么要鉴权
----------------------
它会列出工作目录里所有 PDF 的文件名 —— 那是**服务端文件系统的信息**。
不鉴权的话，任何人都能枚举出系统生成过哪些报告。
"""
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from app.auth import Principal, get_principal
from app.config import PDF_SAVE_DIR
from app.tools.registry import ROLE_ADMIN, ROLE_AGENT

router = APIRouter(prefix="/files", tags=["files"])

# 允许的角色（agent 及以上）
FILE_ROLES = (ROLE_AGENT, ROLE_ADMIN)


def _require_file_role(principal: Principal) -> Principal:
    """要求 agent 及以上角色。"""
    if principal.role not in FILE_ROLES:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "FORBIDDEN",
                "message": "文件接口需要 agent 及以上权限",
            },
        )
    return principal


def _pdf_dir() -> Path:
    path = Path(PDF_SAVE_DIR).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_pdf_path(filename: str) -> Path:
    if not filename or Path(filename).name != filename:
        raise HTTPException(status_code=400, detail="非法文件名")
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="非法文件名")
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="仅支持下载 PDF 文件")
    candidate = (_pdf_dir() / filename).resolve()
    try:
        candidate.relative_to(_pdf_dir())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="路径越界") from exc
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return candidate


@router.get("/pdf/list")
def list_pdfs(principal: Principal = Depends(get_principal)):
    _require_file_role(principal)
    files = sorted(
        path.name
        for path in _pdf_dir().iterdir()
        if path.is_file() and path.suffix.lower() == ".pdf"
    )
    return {"directory": str(_pdf_dir()), "files": files}


@router.get("/pdf/{filename}")
def download_pdf(filename: str, principal: Principal = Depends(get_principal)):
    _require_file_role(principal)
    path = _safe_pdf_path(filename)
    return FileResponse(path, media_type="application/pdf", filename=path.name)
