"""產生 Actions 測試矩陣，並在明確載入此 pytest 外掛時選取一組。"""

from __future__ import annotations

import json
from pathlib import Path

# 依測試檔名的功能前綴分組。先比對專用領域，再比對共用畫面。
PREFIXES = {
    "database": (
        "translation_db",
        "resolver",
        "variant",
        "effective_",
        "bulk_review",
        "same_text",
        "cross_version",
    ),
    "quality": (
        "smart_review",
        "quality",
        "printf",
        "format",
        "minecraft_format",
        "java_format",
        "repair_review",
        "qc_",
    ),
    "moddb": ("moddb",),
    "ui": (
        "view",
        "ui_",
        "shell",
        "pipeline",
        "app_",
        "config",
        "design_",
        "task_",
        "theme",
        "snack",
        "page_",
    ),
    "packs": (
        "pack",
        "overlay",
        "kube",
        "jar",
        "resource",
        "ftb",
        "patchouli",
        "zip",
        "lang",
        "merge",
        "extract",
        "modpack",
        "scan",
        "snbt",
        "quest",
        "book",
        "file_",
        "content_",
        "source_",
        "output",
        "export",
        "compare_pack",
        "translation_path",
        "skip_zh",
        "zh_cn",
    ),
}
GROUPS = (*PREFIXES, "core")


def group_for(path: Path) -> str:
    name = path.stem.removeprefix("test_")
    for group, prefixes in PREFIXES.items():
        if name.startswith(prefixes):
            return group
    if "_view" in name or "dialog" in name:
        return "ui"
    return "core"


def pytest_addoption(parser):
    parser.addoption("--ci-group", choices=GROUPS, required=True)


def pytest_collection_modifyitems(config, items):
    """沿用 pytest 的實際收集結果，保留參數化測試及原有順序。"""
    group = config.getoption("--ci-group")
    if group == "core":
        # 分組自測也要能發現其他組別的遺漏，保留本次收集在篩選前的清單。
        config._ci_unfiltered_items = items.copy()
    selected, deselected = [], []
    for item in items:
        if group_for(item.path) == group:
            selected.append(item)
        else:
            deselected.append(item)
    config.hook.pytest_deselected(items=deselected)
    items[:] = selected


if __name__ == "__main__":
    print("groups=" + json.dumps(GROUPS))
