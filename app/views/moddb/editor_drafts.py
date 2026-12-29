"""Mod DB 編輯框草稿的常駐狀態與資料庫值比較契約。"""

from __future__ import annotations

from app.services_impl.moddb_service import EntryRow
from app.services_impl.moddb_translate_drafts import MachineDraft
from app.views.moddb.entry_writes import identity_of
from app.views.moddb.machine_drafts import show_flagged_banner

EFFECTIVE_TARGET_LABEL = "目前譯文・zh_tw"
UNSAVED_TARGET_LABEL = "未儲存草稿・zh_tw"
MACHINE_TARGET_LABEL = "機翻 AI 草稿（尚未寫入）"
STALE_DRAFT_NOTICE = "資料庫中的這筆資料已更新；輸入框仍是你尚未儲存的內容。"
REPLACED_ENTRY_NOTICE = (
    "原本選取的條目已經不存在，這裡是另一個條目；先前未儲存的內容沒有帶過來。"
)
SOURCE_CHANGED_WARNING = (
    "原文在你輸入之後已經改變；請對照目前的原文，確定要儲存請再按一次"
)


class EditorDraftStore:
    """以條目身分保存同一資料庫中尚未寫入的編輯框內容。

    編號在條目刪除後會給別的條目使用，所以不以編號對應；草稿另記下輸入時的原文，
    原文換掉之後內容仍保留，但儲存前要使用者再確認一次。
    """

    def __init__(self) -> None:
        self._values: dict[tuple[str, ...], tuple[str, str]] = {}  # （內容, 原文）
        self._saved: dict[tuple[str, ...], str] = {}

    def clear(self) -> None:
        """資料庫切換時清除舊資料庫的草稿。"""
        self._values.clear()
        self._saved.clear()

    def remember(
        self, entry: EntryRow | None, value: str | None, prefill: str | None = None
    ) -> None:
        """只保存使用者改過的內容，避免把已儲存值或沒動過的機翻預填（``prefill``）當成草稿。

        剛寫入的內容即使因來源優先序而不是生效譯文，也不算草稿；
        畫面上的列還沒重新載入時尤其如此。
        """
        if entry is None:
            return
        key = identity_of(entry)
        current = value or ""
        untouched = (entry.zh_tw or "") if prefill is None else prefill
        if current == self._saved.get(key) and current != (entry.zh_tw or ""):
            self._values.pop(key, None)
            return
        # 編輯框已不是「剛寫入但未生效」的狀態，標記到此失效
        self._saved.pop(key, None)
        if current == untouched and not self._typed(entry, current, prefill):
            self._values.pop(key, None)
        elif self.get(entry) != current:  # 內容沒變就保留輸入當時的原文
            self._values[key] = (current, entry.en_us)

    def _typed(self, entry: EntryRow, current: str, prefill: str | None) -> bool:
        """已有人工草稿時，內容剛好和機翻預填相同、或刻意清空，仍是使用者自己的內容。"""
        typed = self.get(entry)
        return typed is not None and (
            (prefill is not None and current == prefill) or current == typed == ""
        )

    def get(self, entry: EntryRow) -> str | None:
        """取得這個條目的未儲存內容。"""
        draft = self._values.get(identity_of(entry))
        return draft[0] if draft is not None else None

    def discard(self, entry: EntryRow) -> None:
        """放棄這個條目的未儲存內容。"""
        self._values.pop(identity_of(entry), None)

    def mark_saved(self, entry: EntryRow, text: str) -> None:
        """``text`` 已寫入資料庫：丟掉草稿，之後也不要把這段文字當成草稿。"""
        self.discard(entry)
        self._saved[identity_of(entry)] = text

    def take_source_warning(self, entry: EntryRow, text: str) -> str | None:
        """草稿是對照別的原文輸入時回傳提醒；提醒過一次就改記目前的原文。"""
        key = identity_of(entry)
        draft = self._values.get(key)
        if draft is None or draft[0] != text or draft[1] == entry.en_us:
            return None
        self._values[key] = (text, entry.en_us)
        return SOURCE_CHANGED_WARNING


def remember_editor(panel) -> None:
    """切換條目或重載前保存輸入框；沒動過的機翻預填不算人工草稿。"""
    prefill = panel._prefill.text if panel._prefill is not None else None
    panel._editor_drafts.remember(panel.selected, panel.tw_field.value, prefill)


def editor_target_label(
    entry: EntryRow | None, text: str, prefill: MachineDraft | None
) -> str:
    """格式差異檢視要如實標示正在檢查的是生效譯文還是哪一種草稿。"""
    if entry is None or text == (entry.zh_tw or ""):
        return EFFECTIVE_TARGET_LABEL
    if prefill is not None and text == prefill.text:
        return MACHINE_TARGET_LABEL
    return UNSAVED_TARGET_LABEL


def stale_draft_notice(panel, previous: EntryRow | None) -> str:
    """背景快照換掉目前條目的原文或譯文時，整理暫存內容並回傳要顯示的提醒。

    使用者自己打的內容保留並提醒資料已更新；沒動過的機翻預填不在草稿裡，直接讓位給新譯文。
    呼叫前要先用舊的列 ``remember_editor``。
    """
    current = panel.selected
    if previous is None or current is None or previous.id != current.id:
        return ""
    if identity_of(previous) != identity_of(current):
        unsaved = panel._editor_drafts.get(previous) is not None
        return REPLACED_ENTRY_NOTICE if unsaved else ""
    if (previous.zh_tw, previous.en_us, previous.check_source) == (
        current.zh_tw,
        current.en_us,
        current.check_source,
    ):
        return ""
    draft = panel._editor_drafts.get(current)
    if draft is None or draft == current.zh_tw:
        return ""
    return STALE_DRAFT_NOTICE


def reset_editor_for_database_change(panel) -> None:
    """資料庫身分改變時清除所有舊資料庫專屬的常駐狀態。"""
    panel._editor_drafts.clear()
    panel.entry_ids = None
    panel.drafts.clear()
    panel._flagged_batch += 1
    panel._prefill = None
    show_flagged_banner(panel)
    panel.selected = None
    panel.detail = None
    panel.tw_field.value = ""
    panel.saved_text.value = ""
    panel._review_preview = []
    panel._show_editor(None)
