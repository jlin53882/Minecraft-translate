"""條目完整歷史的查詢與單一來源回復（畫面只透過這裡使用資料庫層）。"""

from __future__ import annotations

from translation_tool.translation_db.history_evidence import SourceState
from translation_tool.translation_db.history_restore import (
    AFTER,
    BEFORE,
    HistoryRestoreError,
    HistoryRestorePreview,
)
from translation_tool.translation_db.history_timeline import (
    HistoryEvent,
    HistoryFilter,
    HistoryPage,
)

_ARCHIVE_NOTES = {
    "never": "這個資料庫沒有啟用歷史封存：超出保留筆數或隨條目刪除的紀錄已經不在，以下不是完整歷史。",
    "disabled": "歷史封存已停用：停用之後刪除的紀錄查不到，以下可能不是完整歷史。",
}


def archive_note(page: HistoryPage) -> tuple[str, bool]:
    """封存狀態的說明，以及是否需要提醒使用者歷史可能不完整。"""
    status = page.archive
    if status.state == "enabled" and not status.problem:
        if status.gaps:
            return "歷史封存曾經停用，停用期間刪除的紀錄查不到。", True
        return "歷史封存啟用中；啟用之前刪除的紀錄查不到。", False
    if status.state in _ARCHIVE_NOTES and not status.problem:
        return _ARCHIVE_NOTES[status.state], True
    return f"歷史封存異常（{status.problem}）：以下可能不完整，而且不能回復。", True


__all__ = [
    "AFTER",
    "BEFORE",
    "HistoryEvent",
    "HistoryFilter",
    "HistoryPage",
    "HistoryRestoreError",
    "HistoryRestorePreview",
    "SourceState",
    "archive_note",
]
