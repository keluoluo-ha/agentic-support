"""校验文档里引用的文件路径是否真实存在。"""
from __future__ import annotations

import os
import re
import sys

DOCS = [
    "十阶段改造总结.md",
    "ARCHITECTURE.md",
    "README.md",
    "项目总结与面试准备.md",
    "evaluation/README.md",
    "app/skills/README.md",
    "app/tools/README.md",
    "app/memory/README.md",
    "app/rag/README.md",
]

PATTERN = re.compile(r"`([A-Za-z_][\w/\.\-]*\.(?:py|md|json|sql|toml))`")

total_missing = 0
for doc in DOCS:
    if not os.path.exists(doc):
        print(f"[SKIP] {doc} not found")
        continue
    text = open(doc, encoding="utf-8").read()
    refs = set(PATTERN.findall(text))
    missing = []
    for ref in sorted(refs):
        if "/" not in ref:
            continue
        if not os.path.exists(ref):
            missing.append(ref)
    status = "OK" if not missing else f"MISSING {len(missing)}"
    print(f"[{status}] {doc}  (refs={len(refs)})")
    for m in missing:
        print(f"    -> {m}")
        total_missing += 1

print()
print("total missing:", total_missing)
sys.exit(0 if total_missing == 0 else 1)
