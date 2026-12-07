# 工作目录

本目录是 Agent 文件类工具（`file_operation` / `pdf_generate` / `resource_download`）的**唯一**可写范围。

## 为什么

第五阶段安全加固前的 `FileOperationTool.root_dir` 默认是项目根目录 `.`，
意味着模型可以直接读到项目根下的 `.env`（含 API Key、数据库口令）——
这是第一阶段审查发现的 P0 越权问题。

现在：
- `file_operation` 的 `root_dir` = `<项目根>/workspace`
- `pdf_generate` 输出到 `workspace/pdf_reports/`
- `resource_download` 下载到 `workspace/downloads/`

源码、配置、密钥全部在工作目录之外，**物理上不可达**。

## 额外保护

即便有人显式把 `root_dir` 指到项目根，黑名单仍然生效：

- 文件名：`.env` / `id_rsa` / `credentials` / `master.key` 等
- 扩展名：`.key` / `.pem` / `.pfx` / `.p12` / `.jks` 等
- 目录名：`.git` / `.ssh` / `.aws` / `.gnupg` / `.docker` 等

## 约定

Agent 产出的文件放这里，按类别分目录（如 `pdf_reports/`、`downloads/`）。
不要把需要提交到版本库的产物放在这里（工作目录已在 `.gitignore` 中）。
