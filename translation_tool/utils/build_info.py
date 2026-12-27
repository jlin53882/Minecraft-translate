"""執行中的程式是哪一個版本：成品讀取建置時附帶的 ``build_info.json``，原始碼執行為開發版。"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from datetime import datetime

from translation_tool.utils.app_paths import get_resource_root, is_frozen

FILE_NAME = "build_info.json"
KIND_SOURCE = "source"
KIND_PACKAGED = "packaged"
KIND_UNKNOWN = "unknown"


@dataclass(frozen=True)
class BuildInfo:
    """``kind`` 為 ``unknown`` 時其他欄位都不可信，保持空白。"""

    kind: str
    version: str = ""
    commit: str = ""
    dirty: bool = False
    built_at: str = ""  # ISO 8601，UTC

    @property
    def label(self) -> str:
        """狀態列與設定頁共用的簡短版本文字。"""
        if self.kind == KIND_UNKNOWN or not self.version:
            return "版本未知"
        return f"v{self.version}" + (" 開發版" if self.kind == KIND_SOURCE else "")


def read_build_info() -> BuildInfo:
    """讀取版本資訊；成品缺檔或內容不完整時回傳 ``unknown``，不以其他檔案猜測。"""
    root = get_resource_root()
    if not is_frozen():
        # 原始碼目錄可能留有上次建置的 build_info.json，和目前的程式無關，不採用
        try:
            text = (root / "pyproject.toml").read_text(encoding="utf-8")
            version = str(tomllib.loads(text)["project"]["version"])
        except (OSError, ValueError, KeyError):
            version = ""
        return BuildInfo(KIND_SOURCE, version)
    try:
        data = json.loads((root / FILE_NAME).read_text(encoding="utf-8"))
        info = BuildInfo(
            KIND_PACKAGED,
            data["version"],
            data["commit"],
            data["dirty"],
            data["built_at"],
        )
        datetime.fromisoformat(info.built_at)
        valid = (
            all(isinstance(v, str) and v for v in (info.version, info.commit))
            and type(info.dirty) is bool
        )
    except (OSError, ValueError, KeyError, TypeError):
        valid = False
    return info if valid else BuildInfo(KIND_UNKNOWN)


__all__ = [
    "FILE_NAME",
    "KIND_PACKAGED",
    "KIND_SOURCE",
    "KIND_UNKNOWN",
    "BuildInfo",
    "read_build_info",
]
