"""本次機翻沒有寫入的 AI 譯文清單：直接讀草稿，不查資料庫，只供查閱。

條目已刪除、編號換給別的條目、已經有譯文，或目前開的是另一個資料庫時，條目校對不會列出
那一筆；這裡仍看得到當時的條目、原文與完整譯文。
"""

from __future__ import annotations

from collections.abc import Iterable

import flet as ft

from app.services_impl.moddb_translate_drafts import MachineDraft
from app.ui import kit
from app.ui.design import C
from app.ui.snack import show_snack
from app.ui.update_scope import update_regions
from app.views.moddb.source_text_label import source_text_name

PAGE_SIZE = 50
NOTE = "這些 AI 譯文的特殊字元與原文不一致，沒有寫入資料庫。這裡只供查閱；要修正請按「檢視」。"


def _draft_card(draft: MachineDraft) -> ft.Container:
    return ft.Container(
        content=ft.Column(
            [
                ft.Text(
                    f"{draft.mc_version} · {draft.mod_id} · {draft.kind}",
                    size=12,
                    color=C.MUTED,
                ),
                ft.Text(draft.key, size=12.5, selectable=True),
                ft.Text(
                    source_text_name(draft.kind, draft.source_locale),
                    size=11,
                    color=C.MUTED,
                ),
                ft.Text(draft.en_us, selectable=True),
                ft.Text("未寫入的 AI 譯文", size=11, color=C.MUTED),
                ft.Text(draft.text, selectable=True),
            ],
            spacing=3,
            tight=True,
        ),
        padding=10,
        border=ft.Border.all(1, C.LINE),
        border_radius=8,
    )


def open_machine_drafts(page, drafts: Iterable[MachineDraft]) -> None:
    """開啟唯讀清單；一次只畫一頁，避免上千張卡片拖慢畫面。"""
    show_dialog = getattr(page, "show_dialog", None)
    if not callable(show_dialog):
        show_snack(page, "目前畫面無法顯示 AI 譯文清單。", C.GOLD)
        return
    items = list(drafts)
    cards = ft.ListView(spacing=8, expand=True)

    def show(number: int) -> None:
        start = (number - 1) * PAGE_SIZE
        cards.controls = [_draft_card(d) for d in items[start : start + PAGE_SIZE]]

    def turn(number: int) -> None:
        show(number)
        update_regions(cards)

    show(1)
    pager = kit.Pager(len(items), page_size=PAGE_SIZE, on_change=turn, unit="筆")
    show_dialog(
        ft.AlertDialog(
            modal=True,
            title=ft.Text("本次未寫入的 AI 譯文"),
            content=ft.Container(
                content=ft.Column(
                    [ft.Text(NOTE, size=12, color=C.MUTED), cards, pager], spacing=8
                ),
                width=820,
                height=560,
            ),
            actions=[ft.TextButton("關閉", on_click=lambda _e=None: page.pop_dialog())],
        )
    )
