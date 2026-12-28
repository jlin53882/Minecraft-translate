"""一筆歷史紀錄能證明哪個來源在操作前後的內容；證據不完整就說明缺什麼，不猜測。

各操作寫入歷史的欄位不同（例如人工儲存的 ``old_zh_tw`` 是當時的生效譯文，不是人工列的舊內容），
解讀規則集中在這裡。只有譯文、校驗者、審核狀態與修訂序號都有紀錄，才算證明了那個狀態；
「當時沒有這個來源」也要有對應的紀錄，欄位空白不等於不存在。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from translation_tool.translation_db.schema import SRC_AI_REPAIR, SRC_MANUAL

_STATUSES = (None, "unreviewed", "reviewed", "legacy_unknown")
# 舊內容記在 ``prev_manual``
_ROW_WRITES = (
    "manual",
    "batch_replace",
    "smart_review_apply",
    "review",
    "review_unmark",
)
_REPAIRS = ("quality_repair", "quality_repair_review", "ai_retranslate")
# 舊內容記在 ``old_zh_tw``
_REVERTS = ("revert", "batch_revert")
# 這些操作沒有記來源時，寫入的一律是人工列
_MANUAL_BY_DEFAULT = ("manual", "batch_replace", "review", "batch_revert")


@dataclass(frozen=True)
class SourceState:
    """一個來源在某個時間點的內容；``exists=False`` 表示當時沒有這個來源。"""

    exists: bool
    zh_tw: str = ""
    checker: str = ""
    review_status: str | None = None


ABSENT = SourceState(False)


@dataclass(frozen=True)
class Evidence:
    """``before``／``after`` 為 ``None`` 時不能回復，原因在對應的 ``*_problem``。"""

    source: int | None
    before: SourceState | None = None
    after: SourceState | None = None
    before_problem: str = ""
    after_problem: str = ""


def _recorded(
    text: str | None, checker: str | None, status: str | None, revision: int | None
) -> tuple[SourceState | None, str]:
    missing = [
        name
        for name, value in (
            ("譯文", text),
            ("校驗者", checker),
            ("修訂序號", revision),
        )
        if value is None
    ]
    status = status or None  # 空字串代表當時沒有審核狀態
    if status not in _STATUSES:
        missing.append("可辨識的審核狀態")
    if missing:
        return None, f"紀錄缺少{'、'.join(missing)}"
    return SourceState(True, text or "", checker or "", status), ""


def _before(row: Mapping[str, Any], source: int) -> tuple[SourceState | None, str]:
    action = row["action"]
    revision, checker = row["prev_revision"], row["prev_checker"]
    text = row["old_zh_tw"]
    if action in _ROW_WRITES:
        text = row["prev_manual"]
    elif source == SRC_AI_REPAIR and action in _REPAIRS:
        text = row["repair_prev_zh_tw"]
        if text is None and revision is not None and action != "ai_retranslate":
            text = row["old_zh_tw"]  # 直接改寫既有的修正列；AI 重翻記的則是原 AI 譯文
    if revision is None and row["new_revision"] is not None:
        if action in _ROW_WRITES or action in _REVERTS:
            absent = checker is None and not text
            if action in _ROW_WRITES:
                absent = absent and text is None
        else:
            absent = source == SRC_AI_REPAIR and text is None
        if absent:
            return ABSENT, ""
    status = row["prev_review_status"]
    if action == "review_unmark" and status == "legacy_unknown":
        return None, "紀錄分不出審核狀態原本是空白還是舊版標記"
    return _recorded(text, checker, status, revision)


def _records_deletion(row: Mapping[str, Any]) -> bool:
    """還原時刪掉來源列的寫法；譯文有值而校驗者空缺是紀錄不完整，不是刪除。"""
    if row["source_id"] == SRC_AI_REPAIR and row["new_checker"] == "":
        return True  # 還原特殊字元修復時，新譯文仍記著修復前的文字
    return row["new_checker"] is None and not row["new_zh_tw"]


def _after(row: Mapping[str, Any]) -> tuple[SourceState | None, str]:
    if (
        row["action"] in _REVERTS
        and row["new_revision"] is None
        and row["prev_revision"] is not None
        and not row["new_review_status"]
        and _records_deletion(row)
    ):
        return ABSENT, ""
    return _recorded(
        row["new_zh_tw"],
        row["new_checker"],
        row["new_review_status"],
        row["new_revision"],
    )


def read_evidence(row: Mapping[str, Any]) -> Evidence:
    """解讀一筆歷史紀錄；``row`` 是 ``history`` 的欄位名稱與值，缺少的欄位視為沒有紀錄。"""
    action, source = row["action"], row["source_id"]
    known = (*_ROW_WRITES, *_REPAIRS, *_REVERTS, "review_clear")
    if action not in known:
        problem = "這種操作沒有保存可以回復的內容"
        return Evidence(source, None, None, problem, problem)
    if source is None and action in _MANUAL_BY_DEFAULT:
        source = SRC_MANUAL
    if source is None:
        problem = "紀錄沒有寫明是哪個來源"
        return Evidence(None, None, None, problem, problem)
    before, before_problem = _before(row, source)
    after, after_problem = _after(row)
    return Evidence(source, before, after, before_problem, after_problem)


__all__ = ["ABSENT", "Evidence", "SourceState", "read_evidence"]
