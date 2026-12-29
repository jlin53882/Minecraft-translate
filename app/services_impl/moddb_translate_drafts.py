"""機翻沒有寫入的 AI 譯文（特殊字元與原文不一致），附上產生當時的條目身分。

條目編號在刪除後會給別的條目使用，原文與來源語系也可能在機翻之後改變；只憑編號預填會把
譯文套到別的內容。每筆草稿記下自己的條目（同組條目各記各的），預填前逐項核對。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class MachineDraft:
    """一筆 AI 譯文與它當時對應的條目。"""

    text: str
    database: str = field(repr=False)  # 摘要會寫進記錄，不印出路徑
    kind: str
    mc_version: str
    mod_id: str
    key: str
    en_us: str
    source_locale: str | None = None

    def belongs_to(self, entry) -> bool:
        """是否是同一個條目（類型、版本、模組、鍵）；原文可能已經不同。"""
        return (self.kind, self.mc_version, self.mod_id, self.key) == (
            entry.kind,
            entry.mc_version,
            entry.mod_id,
            entry.key,
        )

    def same_entry(self, other: MachineDraft) -> bool:
        """兩筆草稿是否屬於同一個資料庫的同一個條目，而且原文與來源語系相同。"""
        return (
            self.database == other.database
            and self.source_locale == other.source_locale
            and self.fits(other)
        )

    def fits(self, entry) -> bool:
        """條目與原文都和機翻當時相同。"""
        return self.belongs_to(entry) and self.en_us == entry.en_us


@dataclass(frozen=True)
class DraftOrigin:
    """一次機翻讀取條目時的資料庫、版本與各條目的來源語系。"""

    database: str
    mc_version: str
    locales: Mapping[int, str | None]

    def draft(self, row: tuple, text: str) -> MachineDraft:
        """``row`` 是（編號, 類型, 模組, 鍵值, 原文）。"""
        entry_id, kind, mod_id, key, en_us = row
        return MachineDraft(
            text,
            self.database,
            kind,
            self.mc_version,
            mod_id,
            key,
            en_us,
            self.locales.get(entry_id),
        )


def is_from(draft: MachineDraft, identity: tuple | None) -> bool:
    """草稿是否產生自 ``identity``（路徑、裝置、檔案編號）這個資料庫。

    內容相同的另一份資料庫不算。格式與 ``TranslationDB._database_identity`` 相同。
    """
    return identity is not None and draft.database == "|".join(map(str, identity))


def plain_summary(summary: dict | None) -> dict | None:
    """機翻摘要裡的草稿換成「編號 → 譯文」，供流水線寫進 JSON 報告（不含資料庫路徑）。"""
    if summary is None:
        return None
    drafts = summary.get("flagged_entries") or {}
    texts = {entry_id: draft.text for entry_id, draft in drafts.items()}
    return {**summary, "flagged_entries": texts}


__all__ = ["DraftOrigin", "MachineDraft", "is_from", "plain_summary"]
