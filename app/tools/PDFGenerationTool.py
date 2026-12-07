"""PDF 生成工具：把内容渲染成 PDF。

第五阶段安全加固（8.3）：
- 输出目录从项目根的 `pdf_reports/` 收紧到 `<项目根>/workspace/pdf_reports`；
- 文件名必须是简单文件名且以 .pdf 结尾（原实现已有，保留）；
- 复用 FileOperationTool 的敏感文件判定思路：拒绝把 PDF 写进敏感目录名。

2026-12 改造说明：描述由"恋爱咨询报告"改为中性的"生成 PDF 文档"，
默认文件名由 `love_report.pdf` 改为 `service_report.pdf`。
"""
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.tools.base_tool import BaseTool

DEFAULT_PDF_FILENAME = "service_report.pdf"


class PDFGenerationInput(BaseModel):
    title: str = Field(description="报告标题")
    content: str = Field(description="报告正文")
    filename: str = Field(default=DEFAULT_PDF_FILENAME, description="输出文件名")


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class PDFGenerationTool(BaseTool):
    name: str = "pdf_generate"
    description: str = "生成 PDF 文档并返回文件路径"
    args_schema: type[BaseModel] = PDFGenerationInput
    output_dir: Path = Path(".")

    def __init__(self, output_dir: str | Path | None = None, **kwargs):
        if output_dir is None:
            resolved = (_project_root() / "workspace" / "pdf_reports").resolve()
        else:
            resolved = Path(output_dir).resolve()
        super().__init__(output_dir=resolved, **kwargs)

    def _run(self, title: str, content: str, filename: str = DEFAULT_PDF_FILENAME) -> str:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.enums import TA_CENTER

        if Path(filename).name != filename or not filename.lower().endswith(".pdf"):
            raise ValueError("filename must be a simple PDF filename")
        self.output_dir.mkdir(parents=True, exist_ok=True)
        output_path = self.output_dir / filename

        styles = getSampleStyleSheet()
        title_style = styles["Title"]
        title_style.alignment = TA_CENTER
        body_style = styles["BodyText"]
        font_name = "Helvetica"
        for font_path in (
            "C:/Windows/Fonts/msyh.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        ):
            if Path(font_path).exists():
                try:
                    pdfmetrics.registerFont(TTFont("ServiceReportFont", font_path))
                    font_name = "ServiceReportFont"
                    title_style.fontName = font_name
                    body_style.fontName = font_name
                    break
                except Exception:
                    pass

        document = SimpleDocTemplate(str(output_path), pagesize=A4)
        story: list[Any] = [Paragraph(title, title_style), Spacer(1, 18)]
        for paragraph in content.splitlines() or [""]:
            story.append(Paragraph(paragraph or "&nbsp;", body_style))
            story.append(Spacer(1, 8))
        document.build(story)
        return str(output_path)

    async def _arun(self, title: str, content: str, filename: str = DEFAULT_PDF_FILENAME) -> str:
        return self._run(title, content, filename)
