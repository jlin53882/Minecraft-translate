"""條目校對裡的機翻草稿：待確認清單、預填，以及草稿還適不適用的判斷。

草稿以條目編號列出，但編號會重用、原文與來源語系也會改變，所以每次使用前都以草稿自己記下的
身分核對（``MachineDraft``）；不適用時不預填，並顯示當時的譯文供查閱。
"""

from __future__ import annotations

from app.services_impl.moddb_service import EntryRow
from app.services_impl.moddb_translate_drafts import MachineDraft, is_from
from app.ui.design import C
from app.ui.snack import show_snack
from app.views.moddb.formatting import clip_text

FOREIGN_DRAFTS_NOTICE = (
    "這次機翻的結果屬於另一個資料庫，沒有套用到目前的資料庫；切回原本的資料庫即可檢視。"
)
PREFILL_NOTICE = "已預填本次機翻的 AI 譯文（特殊字元與原文不一致，尚未寫入）"


def fitting_draft(
    draft: MachineDraft | None,
    entry: EntryRow,
    source_locale: str | None,
    identity: tuple | None,
) -> MachineDraft | None:
    """可以預填給 ``entry`` 的草稿；資料庫（``identity``）、條目、原文或來源語系和機翻當時不同時回傳 None。"""
    if draft is None or entry.zh_tw or not draft.fits(entry):
        return None
    if not is_from(draft, identity):
        return None
    return draft if draft.source_locale == source_locale else None


def prefill_notice(panel, entry: EntryRow) -> str:
    """說明譯文框預填了機翻草稿，或草稿為什麼不適用；沒有草稿時是空字串。"""
    draft = panel.drafts.get(entry.id)
    if draft is None or entry.zh_tw:
        return ""
    if panel._prefill is not None:
        return PREFILL_NOTICE
    return (
        "這個編號的條目、原文或來源語系在機翻之後已經改變，當時的 AI 譯文不適用，沒有預填；"
        "全文可在批次機翻頁「檢視」旁的清單查閱"
        f"（{draft.mod_id}／{draft.key}：{clip_text(draft.text, 200)}）"
    )


def editor_basis(panel) -> tuple[MachineDraft | None, str | None]:
    """決定目前條目預填內容的草稿與來源語系。"""
    detail = panel.detail
    return panel.drafts.get(detail.entry.id), detail.source_locale


def load_prefill(panel, entry: EntryRow) -> None:
    """換成 ``entry`` 適用的預填草稿，並記下依據，供背景快照判斷要不要重填。"""
    panel._editor_basis = draft, source_locale = editor_basis(panel)
    panel._prefill = fitting_draft(draft, entry, source_locale, panel._db_identity)


def editor_is_outdated(panel, previous: EntryRow | None) -> bool:
    """快照帶來別的條目，或同一筆的內容、草稿清單、來源語系在填入編輯區之後改變。"""
    if panel.selected != previous:
        return True
    return panel.detail is not None and editor_basis(panel) != panel._editor_basis


def accept_drafts(
    panel, drafts: dict[int, MachineDraft], identity: tuple | None
) -> bool:
    """草稿是否來自 ``identity`` 這個資料庫；來自別的資料庫時提示使用者，機翻頁的結果保留。"""
    if all(is_from(draft, identity) for draft in drafts.values()):
        return True
    show_snack(panel._page, FOREIGN_DRAFTS_NOTICE, C.GOLD)
    return False


def set_flagged(
    panel, entry_ids: list[int] | None, drafts: dict[int, MachineDraft]
) -> None:
    """換一份待確認清單；``entry_ids`` 為 None 表示回到一般清單。"""
    panel._flagged_batch += 1
    panel.entry_ids = entry_ids
    panel.drafts = drafts
    show_flagged_banner(panel)


def show_flagged_banner(panel) -> None:
    panel.flagged_banner.visible = panel.entry_ids is not None
    if panel.entry_ids is not None:
        panel.flagged_text.value = (
            f"只顯示本次機翻「特殊字元與原文不一致」的 {len(panel.entry_ids):,} 筆"
            "（AI 譯文尚未寫入，已預填在譯文框；修正後儲存即可，或按「清除篩選」）"
        )


def resolve_flagged(panel, entry: EntryRow, flagged_batch: int) -> None:
    """待確認清單裡的條目已手動儲存：移出清單並通知機翻頁扣掉數量。

    條目編號只在同一個資料庫、同一份清單內有意義：儲存期間換過清單就不動新清單；
    編號已經換成別的條目時，機翻的那一筆仍未處理。
    """
    if flagged_batch != panel._flagged_batch or entry.id not in (panel.entry_ids or ()):
        return
    draft = panel.drafts.get(entry.id)
    if draft is None or not draft.belongs_to(entry):
        return
    panel.entry_ids = [i for i in panel.entry_ids if i != entry.id]
    panel.drafts = {k: v for k, v in panel.drafts.items() if k != entry.id}
    show_flagged_banner(panel)
    if panel._on_flagged_resolved is not None:
        panel._on_flagged_resolved(entry.id, draft)
