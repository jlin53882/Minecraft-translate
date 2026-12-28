"""「完整歷史」視窗：查詢一個條目的現行與封存紀錄，預覽並回復單一來源。

讀取與預覽在背景執行；確認回復走 ``entry_writes.run_write``，由資料庫層在寫入交易內重新核對。
視窗關閉、換頁或重新查詢後才回來的讀取結果會被丟棄。
"""

from __future__ import annotations

import sqlite3

import flet as ft

from app.services_impl.moddb_history_service import (
    HistoryEvent,
    HistoryFilter,
    HistoryPage,
    HistoryRestoreError,
    HistoryRestorePreview,
    archive_note,
)
from app.services_impl.moddb_service import custom_date_bounds
from app.services_impl.moddb_source_service import source_catalog_for, source_label
from app.ui import design, kit
from app.ui.design import C
from app.ui.dialogs import close_page_dialog
from app.ui.snack import show_snack
from app.ui.update_scope import update_regions
from app.views.moddb import entry_writes
from app.views.moddb.background_read import run_read
from app.views.moddb.history_events import EventActions, event_card, restore_preview
from translation_tool.utils.log_unit import log_exception, log_info, log_warning

PAGE_SIZE = 20
ALL_SOURCES = "all"
OWNER = "moddb-history"


class HistoryDialog:
    """``panel`` 是條目校對面板；視窗固定顯示開啟當時選取的條目。"""

    def __init__(self, panel) -> None:
        self._panel = panel
        self._page = panel._page
        self._db = panel.db()
        self._entry = panel.selected
        self._identity = entry_writes.identity_of(panel.selected)
        self._catalog = source_catalog_for(self._db)
        self._sources: tuple[int, ...] = ()
        self._offset = 0
        self._total = 0
        self._generation = 0
        self._busy = False
        self._closed = False
        self._preview: HistoryRestorePreview | None = None
        self._wanted = HistoryFilter()
        self._actions = EventActions(self._start_preview, self._to_editor)
        self._build_filters()
        self._build_body()

    # ------------------------------------------------------------------ 版面
    def _build_filters(self) -> None:
        self.source_dd = kit.dropdown(label="來源", width=150, value=ALL_SOURCES)
        self._show_source_options()
        self.start_field = kit.text_field("起始日", hint="YYYY-MM-DD", width=125)
        self.end_field = kit.text_field("結束日", hint="YYYY-MM-DD", width=125)
        self.batch_field = kit.text_field("批次", hint="開頭幾碼即可", width=130)
        self.copies_box = ft.Checkbox(
            label="逐份顯示", width=120, value=False, tooltip="不折疊同一次操作的副本"
        )
        self.search_btn = kit.button(
            "查詢", "secondary", icon=ft.Icons.SEARCH, on_click=self._search
        )
        self.filters = ft.Row(
            [
                self.source_dd,
                self.start_field,
                self.end_field,
                self.batch_field,
                self.copies_box,
                self.search_btn,
            ],
            spacing=8,
            wrap=True,
        )

    def _build_body(self) -> None:
        self.status = kit.hint_text("")
        self.notice = ft.Text("", size=12.5, visible=False)  # 提示訊息會被視窗遮住
        self.archive_hint = kit.hint_text("")
        self.events = ft.Column(
            spacing=10,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )
        self.newer_btn = kit.button(
            "較新", "ghost", size="sm", on_click=lambda _e: self._turn(-PAGE_SIZE)
        )
        self.older_btn = kit.button(
            "較舊", "ghost", size="sm", on_click=lambda _e: self._turn(PAGE_SIZE)
        )
        self.back_btn = kit.button("返回歷史", "secondary", on_click=self._back)
        self.confirm_btn = kit.button("確認回復", "primary", on_click=self._confirm)
        self.close_btn = kit.button("關閉", "secondary", on_click=self._close)
        self.pager = ft.Row([self.newer_btn, self.status, self.older_btn], spacing=8)
        self.body = ft.Column(
            [self.notice, self.filters, self.archive_hint, self.events, self.pager],
            spacing=10,
            width=820,
            height=600,
        )
        self.dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text(
                f"完整歷史：{self._entry.mod_id} · {self._entry.key}",
                size=17,
                color=C.TEXT,
            ),
            content=self.body,
            actions=[self.back_btn, self.confirm_btn, self.close_btn],
            actions_alignment=ft.MainAxisAlignment.END,
            shape=ft.RoundedRectangleBorder(radius=design.RADIUS_CARD),
            on_dismiss=self._dismissed,
        )
        self._sync()

    def _show_source_options(self) -> None:
        self.source_dd.options = [
            ft.DropdownOption(key=ALL_SOURCES, text="全部來源"),
            *(
                ft.DropdownOption(key=str(code), text=source_label(code, self._catalog))
                for code in self._sources
            ),
        ]

    def _sync(self) -> None:
        """依目前狀態決定顯示哪些控制項與能不能按。"""
        reviewing = self._preview is not None
        self.filters.visible = self.pager.visible = not reviewing
        self.back_btn.visible = self.confirm_btn.visible = reviewing
        self.confirm_btn.disabled = self._busy or bool(
            reviewing and self._preview.problem
        )
        for button in (self.back_btn, self.close_btn, self.search_btn):
            button.disabled = self._busy
        self.newer_btn.disabled = self._busy or self._offset == 0
        self.older_btn.disabled = self._busy or self._offset + PAGE_SIZE >= self._total

    def _redraw(self) -> None:
        self._sync()
        if not self._closed:
            update_regions(self.dialog)

    def _tell(self, text: str, color: str) -> None:
        """在視窗內顯示結果；同時送出提示，視窗已關閉時仍看得到。"""
        self.notice.value, self.notice.color = text, color
        self.notice.visible = True
        show_snack(self._page, text, color)
        self._redraw()

    # ------------------------------------------------------------------ 查詢
    def open(self) -> None:
        self._page.show_dialog(self.dialog)
        self._load()

    def _search(self, _e=None) -> None:
        self.notice.visible = False
        try:
            bounds = custom_date_bounds(
                self.start_field.value or "", self.end_field.value or ""
            )
        except ValueError as exc:
            self._tell(str(exc), C.GOLD)
            return
        since, until = bounds or ("", "")
        source = self.source_dd.value
        self._wanted = HistoryFilter(
            since=since,
            until=until,
            source=None if source in (None, ALL_SOURCES) else int(source),
            batch=(self.batch_field.value or "").strip(),
        )
        self._offset = 0
        self._load()

    def _turn(self, step: int) -> None:
        self.notice.visible = False
        self._offset = max(0, self._offset + step)
        self._load()

    def _load(self) -> None:
        wanted, offset = self._wanted, self._offset
        merge_copies = not self.copies_box.value
        self._read(
            "讀取條目歷史",
            "正在讀取歷史…",
            lambda: self._db.history_page(
                self._entry.id,
                wanted,
                offset=offset,
                limit=PAGE_SIZE,
                merge_copies=merge_copies,
                identity=self._identity,
                en_us=self._entry.en_us,
            ),
            self._show_page,
        )

    def _read(self, name: str, waiting: str, work, show) -> None:
        """背景唯讀工作；失敗時保留目前畫面並說明原因。"""
        self._generation += 1
        generation = self._generation
        self._busy = True
        self.status.value = waiting

        def apply(value, error) -> None:
            if self._closed or generation != self._generation:
                return
            self._busy = False
            try:
                if error is None:
                    show(value)
                else:
                    self._read_failed(name, error)
            finally:  # 內容組不出來時，關閉與查詢仍要能按
                self._redraw()

        self._redraw()
        if not run_read(self._page, work, apply, name=name, owner=OWNER):
            self._busy = False
            self.status.value = f"{name}無法啟動，或應用程式正在關閉。"
            self._redraw()

    def _read_failed(self, name: str, error: BaseException) -> None:
        if isinstance(error, HistoryRestoreError):
            log_warning(f"{name}停止：{error}")
            self.status.value = str(error)
        elif isinstance(error, (sqlite3.Error, ValueError, OSError)):
            log_warning(f"{name}失敗：{error!r}")
            self.status.value = f"{name}失敗：{error}"
        else:
            raise error
        self._tell(self.status.value, C.GOLD)

    def _show_page(self, page: HistoryPage) -> None:
        if not page.events and self._offset and page.total:
            self._offset = 0
            self._load()
            return
        self._total = page.total
        if page.sources != self._sources:
            self._sources = page.sources
            self._show_source_options()
        note, warn = archive_note(page)
        self.archive_hint.value = note
        self.archive_hint.color = C.GOLD if warn else C.DIM
        first = self._offset + 1 if page.events else 0
        last = self._offset + len(page.events)
        self.status.value = (
            f"第 {first}–{last} 筆，符合 {page.total} 筆；原始紀錄共 {page.recorded} 份"
        )
        self.events.controls = [
            event_card(event, self._catalog, self._actions) for event in page.events
        ] or [kit.hint_text("沒有符合條件的歷史紀錄")]

    # ------------------------------------------------------------------ 回復
    def _start_preview(self, event: HistoryEvent, side: str) -> None:
        if self._busy or self._closed:
            return
        self.notice.visible = False
        self._read(
            "預覽歷史回復",
            "正在預覽…",
            lambda: self._db.preview_history_restore(event, side),
            self._show_preview,
        )

    def _show_preview(self, preview: HistoryRestorePreview) -> None:
        self._preview = preview
        self.events.controls = [restore_preview(preview, self._catalog)]

    def _back(self, _e=None) -> None:
        self._preview = None
        self._load()

    def _confirm(self, _e=None) -> None:
        preview = self._preview
        if preview is None or preview.problem or self._busy or self._closed:
            return
        self._busy = True
        self._redraw()
        launched = entry_writes.run_write(
            self._page,
            lambda: self._db.apply_history_restore(preview, actor=entry_writes.ACTOR),
            self._restored,
            name="歷史回復",
            owner=OWNER,
            label="歷史回復結果",
            on_failure=self._release,
        )
        if not launched:
            self._release()
            self._tell("歷史回復無法啟動，或應用程式正在關閉。", C.GOLD)

    def _release(self) -> None:
        """結果送不回畫面時只收回忙碌狀態；可能在背景執行緒呼叫，不更新控制項。"""
        self._busy = False

    def _restored(self, _result, error: BaseException | None) -> None:
        self._busy = False
        where = f"{self._entry.mc_version} {self._entry.mod_id} {self._entry.key}"
        if error is None:
            log_info(f"Mod 資料庫歷史回復：{where}")
            entry_writes.after_data_change(self._panel)
            self._tell("已回復，並新增一筆歷史", C.EM)
        elif isinstance(error, HistoryRestoreError):
            log_warning(f"Mod 資料庫歷史回復停止：{where}（{error}）")
            self._tell(str(error), C.GOLD)
        elif isinstance(error, (sqlite3.Error, ValueError)):
            log_exception(f"Mod 資料庫歷史回復失敗：{where}")
            self._tell(f"回復失敗，沒有寫入：{error}；詳情見後台 log", C.RED)
        else:
            self._redraw()
            raise error
        if not self._closed:
            self._back()  # 內容已經不同，預覽一律作廢

    # ------------------------------------------------------------------ 其他
    def _to_editor(self, text: str) -> None:
        if self._busy or self._closed:
            return
        self.notice.visible = False
        self._read(
            "帶入編輯器",
            "正在核對條目…",
            lambda: self._db.check_entry_identity(
                self._entry.id, self._identity, self._entry.en_us
            ),
            lambda _checked: self._fill_editor(text),
        )

    def _fill_editor(self, text: str) -> None:
        selected = self._panel.selected
        if (
            selected is None
            or selected.id != self._entry.id
            or entry_writes.identity_of(selected) != self._identity
            or selected.en_us != self._entry.en_us
            or self._panel.db() is not self._db
        ):
            self.status.value = "編輯區的條目或原文已經不同，沒有帶入。"
            self._tell(self.status.value, C.GOLD)
            return
        self._close()
        self._panel._apply_suggestion(text)

    def _close(self, _e=None) -> None:
        if not self._closed:
            self._dismissed()
            # 提示訊息也在對話框堆疊裡，pop_dialog() 可能關到它而不是這個視窗
            close_page_dialog(self._page, self.dialog)

    def _dismissed(self, _e=None) -> None:
        self._closed = True
        self._preview = None


def open_history(panel) -> None:
    """開啟目前選取條目的完整歷史。"""
    if panel.selected is None or panel.db() is None:
        return
    if not callable(getattr(panel._page, "show_dialog", None)):
        show_snack(panel._page, "目前畫面無法顯示視窗。", C.GOLD)
        return
    HistoryDialog(panel).open()


__all__ = ["HistoryDialog", "open_history"]
