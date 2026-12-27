"""app/views/config/priority_apply.py：設定的來源優先順序和資料庫不同時的提示與套用。

生效譯文依資料庫儲存的優先序選出，儲存設定不會直接改變它。順序不同時在資料庫資訊列顯示提示，使用者
先預覽會換掉多少內容，再決定套用。預覽與套用要掃描整個資料庫，都在頁面擁有的背景工作執行。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

import flet as ft

from app.services_impl.moddb_source_service import (
    apply_configured_priority,
    preview_configured_priority,
    priority_label,
    priority_state,
)
from app.tasks.operation_registry import (
    CancellationPolicy,
    ShutdownPolicy,
    launch_page_operation,
)
from app.ui import kit
from app.ui.design import C
from translation_tool.utils.log_unit import log_debug, log_error

_SHOWN_EXAMPLES = 5


def _summary(preview) -> str:
    """預覽結果的說明文字。"""
    unsure = (
        f"\n另有 {preview.uncertain:,} 筆其他原文因優先順序紀錄遺失，"
        "無法確認原本選用哪個來源。"
        if preview.uncertain
        else ""
    )
    if not preview.source_changes:
        return f"套用後不會換掉任何生效譯文。{unsure}"
    counts = (
        f"套用後有 {preview.source_changes:,} 筆改用其他來源，其中 "
        f"{preview.text_changes:,} 筆的譯文會不同、"
        f"{preview.review_changes:,} 筆的審核狀態會不同。"
    )
    lines = [
        counts,
        *(
            f"・{item.key}：{item.old_zh_tw[:40]} → {item.new_zh_tw[:40]}"
            for item in preview.examples[:_SHOWN_EXAMPLES]
        ),
    ]
    return "\n".join(lines) + unsure


class PriorityApplyNotice(ft.Column):
    """設定和資料庫的來源優先序不同時才顯示。"""

    def __init__(self, on_applied: Callable[[], None] | None = None) -> None:
        self._on_applied = on_applied  # 資料庫的優先序已改變，其他顯示要更新
        self.message = ft.Text("", size=12, color=C.GOLD, selectable=True)
        self.detail = ft.Text("", size=11.5, color=C.MUTED, selectable=True)
        self.preview_btn = kit.button(
            "預覽套用後的差異", "ghost", size="sm", on_click=self._on_preview
        )
        self.apply_btn = kit.button(
            "套用到資料庫", "primary", size="sm", on_click=self._on_apply
        )
        self._preview = None
        self._busy = False
        self._outdated = False  # 背景工作期間設定或資料庫換了，結果不能再用
        super().__init__(
            [
                self.message,
                self.detail,
                ft.Row([self.preview_btn, self.apply_btn], spacing=8),
            ],
            spacing=4,
            visible=False,
        )

    def refresh(self) -> None:
        """依已儲存的設定重新比對；之前的預覽作廢。"""
        if self._busy:
            self._outdated = True
            return
        self._preview = None
        self.detail.value = ""
        state = priority_state()
        pending = state is not None and state.pending
        self.visible = state is not None and (pending or bool(state.unknown))
        self.preview_btn.visible = pending
        self._sync_buttons()
        if not self.visible:
            return
        if state.unknown:
            codes = "、".join(map(str, state.unknown))
            self.detail.value = (
                f"資料庫的順序含有未登錄的來源代碼：{codes}（已保留原值）。"
            )
        if not pending:
            self.message.value = "資料庫的來源優先順序需要確認。"
        elif state.problem:
            self.message.value = (
                f"{state.problem}。重新套用來源優先順序之前，資料庫不會寫入。"
            )
        else:
            self.message.value = (
                "設定的來源優先順序還沒有套用到資料庫，目前沿用資料庫的順序：\n"
                f"{priority_label(state.current)}"
            )

    def _sync_buttons(self) -> None:
        self.preview_btn.disabled = self._busy
        self.apply_btn.visible = self._preview is not None
        self.apply_btn.disabled = self._busy

    def _on_preview(self, _e=None) -> None:
        self._run(
            "預覽來源優先順序",
            "正在比對資料庫，請稍候…",
            preview_configured_priority,
            self._show_preview,
        )

    def _on_apply(self, _e=None) -> None:
        preview = self._preview
        if preview is None:
            return
        self._run(
            "套用來源優先順序",
            "正在套用並重新計算生效譯文，請稍候…",
            lambda: apply_configured_priority(preview),
            self._show_applied,
        )

    def _show_preview(self, preview) -> None:
        self._preview = preview
        self.detail.value = _summary(preview)

    def _show_applied(self, _result) -> None:
        self.refresh()
        self.visible = True
        self.message.value = "✅ 來源優先順序已套用到資料庫。"
        self.preview_btn.visible = False

    def _run(self, name: str, busy_text: str, work: Callable, done: Callable) -> None:
        """在背景執行 ``work``，回到 UI 執行緒後以 ``done`` 顯示結果。"""
        if self._busy:
            return
        self._busy = True
        self.detail.value = busy_text
        self._sync_buttons()
        self._safe_update()
        page = self._page_or_none()
        if page is None:
            self._finish(*self._attempt(work), done)
            return

        def background() -> None:
            result, error = self._attempt(work)

            async def apply_on_ui() -> None:
                self._finish(result, error, done)

            try:
                page.run_task(apply_on_ui)
            except RuntimeError as exc:  # 頁面已銷毀，沒有東西可更新
                log_debug(f"{name}結果略過（頁面已關閉）：{exc}")

        if not launch_page_operation(
            page,
            background,
            name=name,
            owner="config-priority-apply",
            cancellation=CancellationPolicy.NON_CANCELLABLE,
            shutdown=ShutdownPolicy.DRAIN_ONLY,
        ):
            self._finish(None, RuntimeError("應用程式正在關閉"), done)

    @staticmethod
    def _attempt(work: Callable):
        try:
            return work(), None
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            log_error(f"來源優先順序處理失敗：{exc}", exc_info=True)
            return None, exc

    def _finish(self, result, error: Exception | None, done: Callable) -> None:
        self._busy = False
        outdated, self._outdated = self._outdated, False
        if outdated:
            self.refresh()
            self.detail.value = "處理期間設定已經改變，請重新預覽。"
        elif error is None:
            done(result)
        else:
            self._preview = None
            self.detail.value = f"沒有套用任何變更：{error}"
        self._sync_buttons()
        self._safe_update()
        # 套用期間設定改變或中途失敗時，資料庫也可能已經不同
        if done == self._show_applied and self._on_applied is not None:
            self._on_applied()

    def _page_or_none(self):
        try:
            return self.page
        except RuntimeError:  # 尚未掛上頁面（單元測試或建構期間）
            return None

    def _safe_update(self) -> None:
        try:
            self.update()
        except RuntimeError as exc:  # 尚未掛上頁面時不影響設定頁
            log_debug(f"PriorityApplyNotice 更新略過：{exc}")
