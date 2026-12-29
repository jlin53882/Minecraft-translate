"""「其他原文」頁籤的寫入動作：儲存、審核、還原與刪除（背景寫入、訊息與後台記錄）。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

import flet as ft

from app.ui import design, kit
from app.ui.design import C
from app.ui.snack import show_snack
from app.views.moddb import entry_writes
from app.views.moddb.formatting import clip_text
from app.views.moddb.variant_editor import state_of, target_of
from translation_tool.utils.log_unit import log_exception, log_info, log_warning

ACTOR = "使用者"
SAVED_MESSAGE = "已儲存這份原文的譯文"
SAVED_NOT_EFFECTIVE_MESSAGE = "已儲存，但優先序較高的來源譯文仍然生效"
UNCHANGED_MESSAGE = "譯文沒有變更"
REVIEWED_MESSAGE = "已審核這份原文的譯文"
UNREVIEWED_MESSAGE = "已解除人工審核"
REVERTED_MESSAGE = "已還原這次更新"
DELETED_MESSAGE = "已刪除這份其他原文"


def save(panel) -> None:
    """儲存輸入框內容為目前選取原文的人工譯文。"""
    row, db = panel.editor.row, panel.get_db()
    if row is None or db is None:
        return
    text, expected = panel.editor.text(), state_of(row)

    def done(outcome) -> None:
        panel.editor.discard_draft(row)
        if not outcome.effective:
            _finish(panel, SAVED_NOT_EFFECTIVE_MESSAGE, C.GOLD)
        else:
            _finish(panel, SAVED_MESSAGE if outcome.changed else UNCHANGED_MESSAGE)

    _write(
        panel,
        row,
        "儲存",
        lambda: db.save_variant_translation(
            target_of(row), text, expected, actor=ACTOR
        ),
        done,
    )


def review(panel, reviewed: bool) -> None:
    """審核或解除審核目前選取原文的生效譯文。"""
    row, db = panel.editor.row, panel.get_db()
    if row is None or db is None:
        return
    expected = state_of(row)
    _write(
        panel,
        row,
        "審核" if reviewed else "解除審核",
        lambda: db.review_variant_translation(
            target_of(row), expected, reviewed=reviewed, actor=ACTOR
        ),
        lambda _r: _finish(panel, REVIEWED_MESSAGE if reviewed else UNREVIEWED_MESSAGE),
    )


def revert(panel, record, database: str) -> None:
    """還原一筆修改記錄；``record`` 與 ``database`` 是顯示記錄時讀到的。"""
    row, db = panel.editor.row, panel.get_db()
    if row is None or db is None:
        return

    def done(_count) -> None:
        panel.editor.discard_draft(row)
        _finish(panel, REVERTED_MESSAGE)

    _write(
        panel,
        row,
        "還原",
        lambda: db.revert_variant_history(
            target_of(row), record, database, actor=ACTOR
        ),
        done,
    )


def confirm_delete(panel) -> None:
    """跳出確認視窗；確認後刪除目前選取的其他原文。"""
    row = panel.editor.row
    if row is None:
        return
    show_dialog = getattr(panel.page_handle, "show_dialog", None)
    if not callable(show_dialog):
        show_snack(panel.page_handle, "目前畫面無法顯示確認視窗，未刪除。", C.GOLD)
        return

    def confirm(_e=None) -> None:
        panel.page_handle.pop_dialog()
        _delete(panel, row)

    show_dialog(
        ft.AlertDialog(
            modal=True,
            title=ft.Text("刪除這份其他原文？", size=18, color=C.TEXT),
            content=ft.Column(
                [
                    ft.Text(f"{row.mod_id} · {row.key}", size=13, color=C.TEXT),
                    kit.hint_text(clip_text(row.en_us, 200)),
                    kit.hint_text(
                        "會一併刪除它的譯文與修改記錄，無法復原；條目本身與主原文不受影響。"
                        "之後掃描到同一段原文時會重新登記（沒有譯文）。"
                    ),
                ],
                spacing=8,
                tight=True,
                width=480,
            ),
            actions=[
                kit.button(
                    "取消",
                    "secondary",
                    on_click=lambda _e: panel.page_handle.pop_dialog(),
                ),
                kit.button("刪除", "danger", on_click=confirm),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
            shape=ft.RoundedRectangleBorder(radius=design.RADIUS_CARD),
        )
    )


def _delete(panel, row) -> None:
    db = panel.get_db()
    if db is None:
        return

    def done(_result) -> None:
        panel.editor.discard_draft(row)
        _finish(panel, DELETED_MESSAGE)

    _write(
        panel,
        row,
        "刪除",
        lambda: db.delete_variant(target_of(row)),
        done,
    )


def _finish(panel, message: str, color=C.EM) -> None:
    show_snack(panel.page_handle, message, color)
    panel.after_write()


def _write(
    panel, row, verb: str, work: Callable[[], Any], done: Callable[[Any], None]
) -> None:
    """背景寫入一個動作：進行中停用按鈕，被拒絕或資料庫錯誤時顯示原因並記後台 log。"""
    if panel.editor.busy:
        return
    where = f"{panel.version} {row.mod_id} {row.key}"
    panel.editor.set_busy(True)

    def apply(result, error) -> None:
        panel.editor.set_busy(False)
        if error is None:
            log_info(f"Mod 資料庫其他原文{verb}：{where}")
            done(result)
        elif isinstance(error, ValueError):
            log_warning(f"Mod 資料庫其他原文{verb}被拒絕：{where}（{error}）")
            show_snack(panel.page_handle, str(error), C.GOLD)
            panel.after_write()  # 多半是畫面過期：重新載入
        elif isinstance(error, sqlite3.Error):
            log_exception(f"Mod 資料庫其他原文{verb}失敗：{where}")
            show_snack(
                panel.page_handle,
                f"{verb}失敗（資料庫錯誤：{error}）；詳情見後台 log",
                C.RED,
            )
        else:
            raise error

    launched = entry_writes.run_write(
        panel.page_handle,
        work,
        apply,
        name=f"其他原文{verb}",
        owner="moddb",
        label=f"其他原文{verb}",
        on_failure=lambda: panel.editor.set_busy(False),
    )
    if not launched:
        panel.editor.set_busy(False)
        show_snack(panel.page_handle, f"{verb}無法啟動，或應用程式正在關閉。", C.GOLD)
