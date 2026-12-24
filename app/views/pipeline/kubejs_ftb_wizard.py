"""KubeJS／FTB 一鍵執行精靈：三步對話框（1/3 → 3/3）。

精靈持有所有執行設定（候選根目錄、同步模式、來源類型、LM 翻譯、overlay 輸出目錄），
遊戲版本在第 2 步與 Mod 資料庫一起選擇；頁面保留來源路徑、輸出目的地與步驟按鈕。第 3 步「確認並執行」列出所有設定；輸出目的地未填時擋在這一步，確認後直接執行並發布 overlay。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import flet as ft

from app.ui import kit
from app.ui.design import C
from app.ui.dialogs import close_page_dialog, present_page_dialog, set_dialog_feedback
from app.views.pipeline.pipeline_forms import build_pipeline_dialog, dialog_button

if TYPE_CHECKING:  # pragma: no cover - 僅供型別標註
    from app.views.kubejs_ftb_pipeline_view import KubejsFtbPipelineView

STEP_COUNT = 3
_STEP_TITLES = ("來源與來源類型", "翻譯設定", "確認並執行")


class KubejsFtbWizard:
    """一鍵執行精靈；每次切換步驟都重建對話框內容，與模組包一鍵製作的做法一致。"""

    def __init__(self, view: KubejsFtbPipelineView) -> None:
        self._view = view
        self._step = 1
        self._dialog: ft.AlertDialog | None = None
        # 校驗訊息放在對話框內：SnackBar 會被 modal 擋住，使用者看不到。
        self._feedback = ft.Text("", size=12, color=C.GOLD, visible=False)

    # ------------------------------------------------------------ 開啟／關閉

    def open(self) -> None:
        """從第 1 步開始顯示精靈。"""
        self._step = 1
        self._show(first=True)

    def _close(self, _e=None) -> None:
        if self._dialog is not None:
            close_page_dialog(self._view._page, self._dialog)
        self._dialog = None

    # ------------------------------------------------------------ 畫面

    def _show(self, *, first: bool = False) -> None:
        page = self._view._page
        new_dialog = build_pipeline_dialog(
            page,
            title=_STEP_TITLES[self._step - 1],
            content=self._step_content(),
            actions=self._step_actions(),
            step_label=ft.Text(
                f"{self._step}/{STEP_COUNT}",
                size=12,
                color=C.MUTED,
                weight=ft.FontWeight.W_500,
            ),
            icon=ft.Icons.FLASH_ON,
            tone="gold",
        )
        if self._dialog is not None:
            close_page_dialog(page, self._dialog)
        self._dialog = new_dialog
        present_page_dialog(page, new_dialog)

    def _step_content(self) -> ft.Control:
        builders = {
            1: self._content_source,
            2: self._content_translate,
            3: self._content_summary,
        }
        return ft.Column(
            [builders[self._step](), self._feedback], spacing=12, tight=True
        )

    def _step_actions(self) -> list[ft.Control]:
        """每一步都有取消；第 1 步沒有上一步，最後一步的主要動作是確認並執行。"""
        cancel = dialog_button("取消", self._close)
        if self._step == STEP_COUNT:
            primary = dialog_button(
                "確認並執行", self._finish, role="primary", icon=ft.Icons.PUBLISH
            )
        else:
            primary = dialog_button("下一步", self._next, role="primary")
        if self._step == 1:
            return [cancel, primary]
        return [cancel, dialog_button("上一步", self._back), primary]

    # ------------------------------------------------------------ 各步驟內容

    def _content_source(self) -> ft.Control:
        view = self._view
        return ft.Column(
            [
                kit.section_label("來源路徑（在主頁面設定）"),
                ft.Text(
                    view.source_field.value or "尚未選擇來源",
                    size=13,
                    color=C.TEXT,
                    selectable=True,
                ),
                view.root_dropdown,
                kit.hint_text(
                    "多個候選時必須明確選擇；尚未分析來源時請先在主頁面按「分析來源」。"
                ),
                view.scan_mode,
                ft.Row([view.include_kubejs, view.include_ftb], spacing=16, wrap=True),
            ],
            spacing=12,
            tight=True,
        )

    def _content_translate(self) -> ft.Control:
        view = self._view
        return ft.Column(
            [
                view.translate_missing,
                kit.hint_text(
                    "開啟後，同步 ModDB 之後會翻譯待處理條目；預覽不會翻譯。"
                ),
                view.read_zh_cn,
                kit.hint_text(
                    "關閉後掃描來源時不讀 zh_cn 語系檔，只用 en_us 與 zh_tw；預設值在設定頁「翻譯與處理設定」。"
                ),
                view.allow_partial,
                kit.hint_text(
                    "關閉時任何來源有問題就不發布。開啟後略過有問題的檔案，其餘輸出到「輸出目錄-partial」，並列出每個略過檔案的原因。"
                ),
                view.lm_db_options.card,
            ],
            spacing=12,
            tight=True,
        )

    def _content_summary(self) -> ft.Control:
        view = self._view
        rows = [
            ("來源", view.source_field.value or "—"),
            ("有效來源根目錄", view.root_dropdown.value or "—"),
            ("遊戲版本", view.game_version() or "—"),
            ("同步模式", "完整掃描" if view.scan_mode.value == "full" else "增量同步"),
            ("來源類型", _source_label(view)),
            ("LM 翻譯待處理", "開啟" if view.translate_missing.value else "未啟用"),
            ("讀取 zh_cn", "開啟" if view.read_zh_cn.value else "關閉"),
            ("允許部分輸出", "開啟" if view.allow_partial.value else "關閉"),
            ("翻譯資料庫", _db_label(view)),
            ("Overlay 輸出目錄", view.output_field.value or "—"),
        ]
        return ft.Column(
            [
                ft.Text(f"{label}：{value}", size=13, color=C.TEXT, selectable=True)
                for label, value in rows
            ]
            + [
                kit.hint_text(
                    "按「確認並執行」會掃描來源、同步 ModDB，並在驗證通過後直接寫入 overlay 輸出目錄；不會另外預覽。"
                )
            ],
            spacing=10,
            tight=True,
        )

    # ------------------------------------------------------------ 導覽與驗證

    def _next(self, _e=None) -> None:
        problem = self._step_problem(self._step)
        if problem is not None:
            set_dialog_feedback(
                self._view._page, self._feedback, f"⚠️ {problem[0]}", problem[1]
            )
            return
        self._feedback.value = ""
        self._feedback.visible = False
        self._step += 1
        self._show()

    def _back(self, _e=None) -> None:
        self._step -= 1
        self._show()

    def _finish(self, _e=None) -> None:
        problem = self._step_problem(STEP_COUNT)
        if problem is not None:
            set_dialog_feedback(
                self._view._page, self._feedback, f"⚠️ {problem[0]}", problem[1]
            )
            return
        self._close()
        self._view._begin_one_click_publish()

    def _step_problem(self, step: int) -> tuple[str, str] | None:
        view = self._view
        if step == 1:
            if not view._candidates:
                return "請先在主頁面按「分析來源」", C.GOLD
            if len(view._candidates) > 1 and not view.root_dropdown.value:
                return "來源有多個候選，請先選擇有效來源根目錄", C.GOLD
            if not (view.include_kubejs.value or view.include_ftb.value):
                return "至少選擇 KubeJS 或 FTB Quests", C.RED
        if step == 2 and not view.game_version():
            return "請先選擇遊戲版本", C.RED
        if step == STEP_COUNT and not (view.output_field.value or "").strip():
            return "一鍵執行會發布 overlay，請先在主頁面填寫輸出目的地", C.RED
        return None


def _db_label(view: KubejsFtbPipelineView) -> str:
    use_db, _version = view.translation_db_choice()
    return "使用" if use_db else "未使用（LM 翻譯會略過）"


def _source_label(view: KubejsFtbPipelineView) -> str:
    kinds = []
    if view.include_kubejs.value:
        kinds.append("KubeJS")
    if view.include_ftb.value:
        kinds.append("FTB Quests")
    return "、".join(kinds) or "—"


__all__ = ["STEP_COUNT", "KubejsFtbWizard"]
