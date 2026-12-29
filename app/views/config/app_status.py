"""app/views/config/app_status.py：設定頁的「程式與資料庫狀態」。

版本與路徑立即顯示；資料庫的部分要完整核對保護清單，掛上頁面時在背景查一次，
之後只有設定指到別的資料庫或使用者按「重新檢查」才再查，不隨畫面更新重複掃描。
"""

from __future__ import annotations

from datetime import datetime

import flet as ft

from app.services_impl.app_status_service import (
    ARCHIVE_BROKEN,
    ARCHIVE_DISABLED,
    ARCHIVE_ENABLED,
    ARCHIVE_NEVER,
    KIND_PACKAGED,
    KIND_SOURCE,
    PROTECTION_BLOCKED,
    PROTECTION_DATABASE,
    PROTECTION_FILE,
    PROTECTION_OFF,
    PROTECTION_UNKNOWN,
    BuildInfo,
    DatabaseStatus,
    database_signature,
    database_status,
    priority_label,
    program_status,
)
from app.tasks.operation_registry import (
    CancellationPolicy,
    ShutdownPolicy,
    launch_page_operation,
)
from app.ui import kit
from app.ui.design import C
from translation_tool.utils.log_unit import log_debug, log_error

UNKNOWN = "無法判定"
_LABEL_WIDTH = 96
_ARCHIVE = {
    ARCHIVE_ENABLED: ("封存中", C.EM),
    ARCHIVE_NEVER: ("未啟用", C.MUTED),
    ARCHIVE_DISABLED: ("已停用", C.MUTED),
    ARCHIVE_BROKEN: ("異常，已停止寫入", C.RED),
}
_PROTECTION = {
    PROTECTION_OFF: ("未啟用", C.MUTED),
    PROTECTION_FILE: ("檔案保護", C.EM),
    PROTECTION_DATABASE: ("庫內保護", C.EM),
    PROTECTION_BLOCKED: ("異常，已停止寫入", C.RED),
    PROTECTION_UNKNOWN: (UNKNOWN, C.GOLD),
}
Line = tuple[str, str]  # (文字, 顏色)


def local_time(value: datetime) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def program_lines(build: BuildInfo) -> dict[str, Line]:
    """版本、commit 與建置時間；沒有可靠資料就寫明未知。"""
    if build.kind == KIND_SOURCE:
        return {
            "版本": (build.label, C.TEXT),
            "執行來源": ("從原始碼執行", C.TEXT),
        }
    if build.kind != KIND_PACKAGED:
        return {
            "版本": ("版本未知（成品缺少有效的建置資訊）", C.GOLD),
            "執行來源": ("打包成品", C.TEXT),
        }
    changed = "（含未提交的變更）" if build.dirty else ""
    return {
        "版本": (build.label, C.TEXT),
        "commit": (f"{build.commit}{changed}", C.GOLD if build.dirty else C.TEXT),
        "建置時間": (local_time(datetime.fromisoformat(build.built_at)), C.TEXT),
        "執行來源": ("打包成品", C.TEXT),
    }


def _with(line: Line, detail: str) -> Line:
    return (f"{line[0]}：{detail}" if detail else line[0], line[1])


def database_lines(status: DatabaseStatus) -> dict[str, Line]:
    """資料庫各項狀態；讀不到時一律寫「無法判定」，不顯示成正常或未啟用。"""
    if not status.exists:
        return {"資料庫": ("尚未建立", C.GOLD)}
    unknown = (UNKNOWN, C.GOLD)
    lines = {"資料庫": ("可以讀取", C.EM)}
    if status.problem:
        lines["資料庫"] = (f"{UNKNOWN}：{status.problem}", C.RED)
        lines |= dict.fromkeys(
            ("寫入限制", "結構版本", "筆數", "來源優先序", "歷史封存"), unknown
        )
    else:
        priority = status.priority
        lines |= {
            "寫入限制": (
                (f"不能寫入：{status.write_problem}", C.GOLD)
                if status.write_problem
                else ("沒有發現", C.TEXT)
            ),
            "結構版本": (status.schema_version or UNKNOWN, C.TEXT),
            "筆數": (
                f"{status.entries:,} 筆條目，{status.translated:,} 筆有生效譯文",
                C.TEXT,
            ),
            "來源優先序": (
                (priority_label(priority.codes), C.TEXT)
                if priority.codes
                else (f"異常，已停止寫入：{priority.problem}", C.RED)
                if priority.exists
                else ("尚未設定", C.MUTED)
            ),
            "歷史封存": _with(
                _ARCHIVE.get(status.archive, unknown), status.archive_problem
            ),
        }
    count = f"{status.protected:,} 筆" if status.protected else ""
    lines["保護清單"] = _with(
        _PROTECTION[status.protection], status.protection_problem or count
    )
    lines["最近備份"] = (
        (f"{status.backup[0]}（{local_time(status.backup[1])}）", C.TEXT)
        if status.backup
        else ("未知（資料庫旁沒有本程式建立的備份）", C.MUTED)
    )
    return lines


def _row(label: str, line: Line) -> ft.Row:
    return ft.Row(
        [
            ft.Text(label, size=11.5, color=C.DIM, width=_LABEL_WIDTH),
            ft.Text(line[0], size=11.5, color=line[1], selectable=True, expand=True),
        ],
        spacing=8,
        vertical_alignment=ft.CrossAxisAlignment.START,
    )


def _path_of(signature: tuple | None):
    return signature[0] if signature else None


class AppStatusPanel(ft.Column):
    """版本、路徑與資料庫狀態；只讀取。平常只顯示一行摘要，異常時摘要標示為紅色。"""

    def __init__(self) -> None:
        self.summary = ft.Text("", size=11.5, color=C.MUTED, expand=True)
        self.program = ft.Column(spacing=2)
        self.database = ft.Column(spacing=2)
        self.note = ft.Text("", size=11.5, color=C.DIM)
        self.check_btn = kit.button(
            "重新檢查",
            "ghost",
            size="sm",
            icon=ft.Icons.REFRESH,
            on_click=lambda _e: self.check(force=True),
        )
        self.detail_btn = kit.button(
            "詳細資料",
            "ghost",
            size="sm",
            icon=ft.Icons.EXPAND_MORE,
            on_click=self._toggle_details,
        )
        self.details = ft.Column(
            [
                self.program,
                self.database,
                ft.Row([self.check_btn, self.note], spacing=8),
            ],
            spacing=2,
            visible=False,
        )
        self._version = ""
        self._signature: tuple | None = None  # 目前顯示的結果對應的檔案狀態
        self._asked: tuple | None = None  # 進行中的檢查開始時的檔案狀態
        self._mounted = False
        self._busy = False
        self._again = False  # 檢查期間設定重新整理過，完成後再比對一次
        self._force_again = False  # 檢查期間要求重查，這次的結果可能已經過期
        super().__init__(
            [
                kit.section_label("程式與資料庫狀態"),
                ft.Row([self.summary, self.detail_btn], spacing=8),
                self.details,
            ],
            spacing=2,
        )
        self._show_program()

    def _show_program(self) -> None:
        current = program_status()
        lines = program_lines(current.build) | {
            "程式位置": (str(current.program_dir), C.TEXT),
            "資料位置": (str(current.data_dir), C.TEXT),
        }
        self.program.controls = [_row(label, line) for label, line in lines.items()]
        self._version = lines["版本"][0]
        self.summary.value = self._version

    def _toggle_details(self, _e=None) -> None:
        self.details.visible = not self.details.visible
        self.detail_btn.icon = (
            ft.Icons.EXPAND_LESS if self.details.visible else ft.Icons.EXPAND_MORE
        )
        self._safe_update()

    def _summarize(self, lines: dict[str, Line]) -> None:
        """摘要列出版本與三項狀態；任何一項異常都列出來並標示為紅色。"""
        shown = [
            f"{label} {text}"
            for label, (text, color) in lines.items()
            if color == C.RED or label in ("資料庫", "歷史封存", "保護清單")
        ]
        self.summary.value = "｜".join([self._version, *shown])
        broken = any(color == C.RED for _text, color in lines.values())
        self.summary.color = C.RED if broken else C.MUTED

    def did_mount(self) -> None:
        self.check()

    def refresh(self) -> None:
        """設定頁重新整理時呼叫：只比對檔案資訊，換了資料庫才重新查詢。"""
        if not self._mounted:
            return  # 由 did_mount 查詢
        current = self._current_signature()
        if self._busy:
            self._again = True
        elif _path_of(current) != _path_of(self._signature):
            self.check()
        elif current != self._signature:
            self.note.value = "資料庫在檢查後有變動，請重新檢查。"

    def check(self, *, force: bool = False) -> None:
        """在背景查詢資料庫狀態；正在查詢時要求 ``force``，完成後會再查一次。"""
        page = self._page_or_none()
        if self._busy:
            self._force_again |= force
            return
        if page is None:
            return
        self._busy = self._mounted = True
        self._asked = self._current_signature()
        self.check_btn.disabled = True
        self.note.value = "正在檢查資料庫…"
        self._safe_update()

        def background() -> None:
            result = self._attempt(force)

            async def apply_on_ui() -> None:
                self._finish(*result)

            try:
                page.run_task(apply_on_ui)
            except RuntimeError as exc:  # 頁面已銷毀，沒有東西可更新
                log_debug(f"資料庫狀態結果略過（頁面已關閉）：{exc}")

        if not launch_page_operation(
            page,
            background,
            name="檢查資料庫狀態",
            owner="config-app-status",
            cancellation=CancellationPolicy.NON_CANCELLABLE,
            shutdown=ShutdownPolicy.DRAIN_ONLY,
        ):
            self._finish(None, RuntimeError("應用程式正在關閉"))

    @staticmethod
    def _current_signature() -> tuple | None:
        try:
            return database_signature()
        except Exception as exc:  # noqa: BLE001 - 設定讀不到時由檢查結果說明原因
            log_debug(f"無法取得資料庫檔案資訊：{exc!r}")
            return None

    @staticmethod
    def _attempt(force: bool):
        try:
            return database_status(force=force), None
        except Exception as exc:  # noqa: BLE001 - 查詢失敗也要顯示「無法判定」並恢復按鈕
            log_error(f"檢查資料庫狀態失敗：{exc}", exc_info=True)
            return None, exc

    def _finish(self, result, error: Exception | None) -> None:
        self._busy = False
        self.check_btn.disabled = False
        again, self._again = self._again, False
        force, self._force_again = self._force_again, False
        current = self._current_signature()
        checked = self._asked if result is None else result[0]
        if force or _path_of(checked) != _path_of(current):
            self.check(force=force)  # 結果已過期，或設定已換成別的資料庫：不顯示
            return
        if result is None:
            self._signature = checked  # 記住失敗的是哪個資料庫，換掉之後才會重查
            lines = {"資料庫": (f"{UNKNOWN}：{error}", C.RED)}
            self.note.value = ""
        else:
            self._signature, status = result
            lines = {"資料庫路徑": (str(status.path), C.TEXT)} | database_lines(status)
            self.note.value = f"檢查時間 {local_time(datetime.now().astimezone())}"
            if checked != current:
                self.note.value += "；檢查期間資料庫有變動，請重新檢查。"
        self.database.controls = [_row(label, line) for label, line in lines.items()]
        self._summarize(lines)
        self._safe_update()
        if again and result is None:
            self.check()
        elif again:
            self.refresh()

    def _page_or_none(self):
        try:
            return self.page
        except RuntimeError:  # 尚未掛上頁面（單元測試或建構期間）
            return None

    def _safe_update(self) -> None:
        try:
            self.update()
        except RuntimeError as exc:  # 尚未掛上頁面時不影響設定頁
            log_debug(f"AppStatusPanel 更新略過：{exc}")
