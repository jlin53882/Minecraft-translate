"""「其他原文」頁籤需要的資料庫常數與型別（View 不直接 import 引擎）。"""

from __future__ import annotations

from translation_tool.translation_db.schema import SRC_MANUAL
from translation_tool.translation_db.variant_edits import (
    ExpectedState,
    VariantHistoryRow,
    VariantTarget,
)
from translation_tool.translation_db.variant_listing import (
    STATUS_ALL,
    STATUS_TRANSLATED,
    STATUS_UNTRANSLATED,
    VariantListRow,
)

__all__ = [
    "SRC_MANUAL",
    "STATUS_ALL",
    "STATUS_TRANSLATED",
    "STATUS_UNTRANSLATED",
    "ExpectedState",
    "VariantHistoryRow",
    "VariantListRow",
    "VariantTarget",
]
