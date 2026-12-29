"""「其他原文」編輯區下方的翻譯建議與修改記錄清單（只畫控制項）。"""

from __future__ import annotations

from collections.abc import Callable

import flet as ft

from app.services_impl.moddb_service import format_taipei_time
from app.services_impl.moddb_source_service import source_label
from app.services_impl.moddb_variants_service import VariantHistoryRow
from app.ui import kit
from app.ui.design import C
from app.views.moddb.formatting import clip_text
from app.views.moddb.history_events import action_label
from app.views.moddb.text_compare import text_control

ORIGIN_LABELS = {
    "main": "條目主原文的譯文（原文不同）",
    "entry": "原文相同的條目",
    "variant": "原文相同的其他原文",
}
HISTORY_SHOWN = 30


def build_suggestions(
    detail, catalog, *, current: str, on_apply: Callable[[str], None]
) -> list[ft.Control]:
    """參考譯文清單；「套用」只把原字串帶入輸入框，不會自動儲存。"""
    if not detail.suggestions:
        return [kit.hint_text("沒有原文相同的既有譯文可參考")]
    controls: list[ft.Control] = []
    for item in detail.suggestions:
        body = text_control(item.zh_tw, size=14, show_diff=False)
        body.expand = True
        controls.append(
            ft.Column(
                [
                    ft.Row(
                        [
                            body,
                            kit.button(
                                "套用",
                                "secondary",
                                size="sm",
                                disabled=item.zh_tw == current,
                                on_click=lambda _e, t=item.zh_tw: on_apply(t),
                            ),
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.START,
                    ),
                    ft.Row(
                        [
                            kit.chip(ORIGIN_LABELS[item.origin], "neutral"),
                            kit.chip(
                                source_label(item.source, catalog, item.review_status),
                                "neutral",
                            ),
                            kit.hint_text(
                                f"{item.mc_version} · {item.mod_id} · {item.key}"
                            ),
                        ],
                        spacing=6,
                        wrap=True,
                    ),
                ],
                spacing=4,
            )
        )
    controls.append(kit.hint_text("按「套用」把譯文帶入輸入框（不會自動儲存）。"))
    return controls


def build_history(
    detail,
    catalog,
    *,
    on_revert: Callable[[VariantHistoryRow, str], None],
    busy: bool = False,
) -> list[ft.Control]:
    """修改記錄，新的在前；只有目前仍可還原的記錄有「還原」按鈕。"""
    if not detail.history:
        return [kit.hint_text("還沒有人工操作記錄")]
    controls: list[ft.Control] = []
    for event in detail.history[:HISTORY_SHOWN]:
        head: list[ft.Control] = [
            ft.Text(
                f"{action_label(event.action)}・"
                f"{source_label(event.source, catalog)}・{event.actor or '—'}",
                size=11.5,
                color=C.MUTED,
                expand=True,
            ),
            ft.Text(format_taipei_time(event.at), size=11, color=C.DIM),
        ]
        lines: list[ft.Control] = [ft.Row(head)]
        if event.old_zh_tw != event.new_zh_tw:
            lines.append(
                ft.Text(
                    f"原譯：{clip_text(event.old_zh_tw, 200) or '（尚無譯文）'}",
                    size=12,
                    color=C.MUTED,
                    selectable=True,
                )
            )
        lines.append(
            ft.Text(
                f"譯文：{clip_text(event.new_zh_tw, 200) or '（尚無譯文）'}",
                size=12.5,
                color=C.TEXT,
                selectable=True,
            )
        )
        if event.id in detail.revertible:
            lines.append(
                kit.button(
                    "還原這次更新",
                    "ghost",
                    size="sm",
                    disabled=busy,
                    on_click=lambda _e, record=event: on_revert(
                        record, detail.database
                    ),
                )
            )
        controls.append(ft.Column(lines, spacing=3))
    older = len(detail.history) - HISTORY_SHOWN
    if older > 0:
        controls.append(kit.hint_text(f"另有 {older} 筆較舊的記錄未列出"))
    return controls
