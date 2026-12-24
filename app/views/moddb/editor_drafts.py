"""Mod DB 編輯框草稿的常駐狀態與資料庫值比較契約。"""

from __future__ import annotations

from app.services_impl.moddb_service import EntryRow

EFFECTIVE_TARGET_LABEL = "目前譯文・zh_tw"
UNSAVED_TARGET_LABEL = "未儲存草稿・zh_tw"
MACHINE_TARGET_LABEL = "機翻 AI 草稿（尚未寫入）"
STALE_DRAFT_NOTICE = "資料庫中的這筆資料已更新；輸入框仍是你尚未儲存的內容。"


class EditorDraftStore:
    """以條目 id 保存同一資料庫中尚未寫入的編輯框內容。"""

    def __init__(self) -> None:
        self._values: dict[int, str] = {}
        self._saved: dict[int, str] = {}

    def clear(self) -> None:
        """資料庫切換時清除舊資料庫的草稿。"""
        self._values.clear()
        self._saved.clear()

    def remember(self, entry: EntryRow | None, value: str | None) -> None:
        """只保存與目前資料庫譯文不同的內容，避免把已儲存值當成草稿。

        剛寫入的內容即使因來源優先序而不是生效譯文，也不算草稿；
        畫面上的列還沒重新載入時尤其如此。
        """
        if entry is None:
            return
        current = value or ""
        if current == self._saved.get(entry.id) and current != (entry.zh_tw or ""):
            self._values.pop(entry.id, None)
            return
        # 編輯框已不是「剛寫入但未生效」的狀態，標記到此失效
        self._saved.pop(entry.id, None)
        if current == (entry.zh_tw or ""):
            self._values.pop(entry.id, None)
        else:
            self._values[entry.id] = current

    def get(self, entry_id: int) -> str | None:
        """取得指定條目的未儲存內容。"""
        return self._values.get(entry_id)

    def discard(self, entry_id: int) -> None:
        """放棄指定條目的未儲存內容。"""
        self._values.pop(entry_id, None)

    def mark_saved(self, entry_id: int, text: str) -> None:
        """``text`` 已寫入資料庫：丟掉草稿，之後也不要把這段文字當成草稿。"""
        self.discard(entry_id)
        self._saved[entry_id] = text


def editor_target_label(
    entry: EntryRow | None, text: str, machine_drafts: dict[int, str]
) -> str:
    """格式差異檢視要如實標示正在檢查的是生效譯文還是哪一種草稿。"""
    if entry is None or text == (entry.zh_tw or ""):
        return EFFECTIVE_TARGET_LABEL
    if not entry.zh_tw and text == machine_drafts.get(entry.id):
        return MACHINE_TARGET_LABEL
    return UNSAVED_TARGET_LABEL


def stale_draft_notice(panel, previous: EntryRow | None) -> str:
    """背景快照換掉目前條目的原文或譯文時，整理暫存內容並回傳要顯示的提醒。

    使用者自己打的內容保留並提醒資料已更新；只是系統預填的機翻草稿則讓位給新譯文。
    呼叫前要先用舊的列 ``remember`` 目前輸入框內容。
    """
    current = panel.selected
    if previous is None or current is None or previous.id != current.id:
        return ""
    if (previous.zh_tw, previous.en_us, previous.check_source) == (
        current.zh_tw,
        current.en_us,
        current.check_source,
    ):
        return ""
    draft = panel._editor_drafts.get(current.id)
    if draft is None or draft == current.zh_tw:
        return ""
    if not previous.zh_tw and draft == panel.drafts.get(current.id):
        panel._editor_drafts.discard(current.id)
        return ""
    return STALE_DRAFT_NOTICE


def reset_editor_for_database_change(panel) -> None:
    """資料庫身分改變時清除所有舊資料庫專屬的常駐狀態。"""
    panel._editor_drafts.clear()
    panel.entry_ids = None
    panel.drafts.clear()
    panel._flagged_batch += 1
    panel._show_flagged_banner()
    panel.selected = None
    panel.detail = None
    panel.tw_field.value = ""
    panel.saved_text.value = ""
    panel._review_preview = []
    panel._show_editor(None)
