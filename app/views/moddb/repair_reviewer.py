"""Single-entry, bounded-control review of rejected AI repair drafts."""

from __future__ import annotations

import asyncio

import flet as ft

from app.services_impl import moddb_repair_review_store
from app.services_impl.moddb_format_diff_service import analyze_format_diagnostics
from app.services_impl.moddb_repair_review_store import (
    REPAIR_FINISHED_STATUSES,
    REPAIR_REVIEW_STATUS_LABELS,
    REPAIR_UNRESOLVED_STATUSES,
    RepairReviewStatus,
    RepairStaleReason,
)
from app.services_impl.moddb_retranslate_service import (
    RepairApplyOutcome,
    apply_and_record_repair_review,
    rebase_repair_review_item,
    repair_output_issues_for_kind,
    split_stale_reason,
    status_after_apply,
)
from app.ui import design
from app.ui.design import C
from app.ui.snack import show_snack
from app.ui.sync_text_field import SyncTextField
from app.ui.update_scope import isolate, update_regions
from app.views.moddb.format_diff_review import FormatDiffReview
from app.views.moddb.format_diff_viewer import FormatDiffViewer
from app.views.moddb.formatting import format_count
from app.views.moddb.source_text_label import source_text_label, source_text_name
from app.views.moddb.text_compare import compare_chips, text_control

# 套用被拒絕時的原因說明（``stale:<原因>`` 的原因部分）；空字串是沒有可歸類的原因。
_STALE_MESSAGES = {
    RepairStaleReason.CHANGED: "目前譯文已和審查時不同（可能已被其他操作改過）；草稿保留，請按「重新讀取」以目前譯文為基準。",
    RepairStaleReason.NOT_NEEDED: "目前譯文已經沒有格式問題，不需要修復；草稿保留。",
    RepairStaleReason.MISSING: "找不到這筆譯文，或資料庫已不是建立這次審查的那一個；草稿保留。",
    RepairStaleReason.UNCLASSIFIED: "沒有寫入：草稿與目前譯文相同，或資料已變動；草稿保留，可按「重新讀取」以目前譯文為基準。",
}
_FINISHED_MESSAGE = "這筆已完成審查，不能再從這裡修改；要再修改譯文，請到條目校對編輯。"
_REBASE_MESSAGES = {
    "rebased": ("已重新讀取：以目前譯文為基準，草稿保留，可再次套用。", C.EM),
    "not_needed": ("目前譯文已經沒有格式問題，不需要修復。", C.GOLD),
    "missing": ("找不到這筆譯文，或資料庫已不是建立這次審查的那一個。", C.GOLD),
}


class RepairReviewer:
    def __init__(self, page, store_path: str, run_id: str, on_close=None) -> None:
        self.page = page
        self.store_path = store_path
        self.run_id = run_id
        self.on_close = on_close
        self.status_filter = RepairReviewStatus.PENDING.value
        self.page_size = 100
        self.page_offset = 0
        self.filtered_count = 0
        self.closed = False
        self.item_indices: list[int] = []
        self.position = 0
        self.item: dict | None = None
        self.group_members: list[dict] = []
        self.draft: ft.TextField | None = None
        self.format_status = ft.Text("", size=12, color=C.MUTED)
        self.format_diff_viewer = FormatDiffViewer(switch_label="顯示格式差異")
        self.format_review = FormatDiffReview(
            context_label="AI 修復預覽",
            panel_width=240,
        )
        self.status = ft.Text("", size=13, weight=ft.FontWeight.BOLD, color=C.MUTED)
        self.applying = False
        self.previous_button = ft.OutlinedButton(
            "上一筆", icon=ft.Icons.ARROW_BACK, on_click=lambda _e: self._move(-1)
        )
        self.next_button = ft.OutlinedButton(
            "下一筆", icon=ft.Icons.ARROW_FORWARD, on_click=lambda _e: self._move(1)
        )
        self.keep_button = ft.OutlinedButton(
            "保留舊譯文", icon=ft.Icons.RESTORE, on_click=self._keep_old
        )
        self.reload_button = ft.OutlinedButton(
            "重新讀取", icon=ft.Icons.REFRESH, on_click=self._reload
        )
        self.apply_button = ft.FilledButton(
            "確認套用", icon=ft.Icons.CHECK, on_click=self._apply
        )
        self.close_button = ft.TextButton(
            "關閉", icon=ft.Icons.CLOSE, on_click=lambda _e: self._close()
        )
        self.action_buttons = [
            self.previous_button,
            self.next_button,
            self.keep_button,
            self.reload_button,
            self.apply_button,
            self.close_button,
        ]
        self.status_filter_control = None
        self.progress_bar = ft.ProgressBar(
            value=0, height=5, color=C.EM, bgcolor=C.TRACK
        )
        self.body = ft.Column([], height=660, scroll=ft.ScrollMode.AUTO, spacing=12)
        self.position_text = ft.Text(
            "", size=13, color=C.TEXT, weight=ft.FontWeight.W_600
        )
        self.content_box = ft.Container(content=self.body, width=1120, height=720)
        self.apply_confirmation_dialog: ft.AlertDialog | None = None
        self._pending_apply_value: str | None = None
        self.dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("AI 修復結果・逐筆審查"),
            content=self.content_box,
            actions=self._actions(),
        )

    def open(self) -> None:
        self.filtered_count = moddb_repair_review_store.index_count(
            self.store_path, self.run_id, self.status_filter, grouped=True
        )
        if not self.filtered_count:
            self.status_filter = "all"
            self.filtered_count = moddb_repair_review_store.index_count(
                self.store_path, self.run_id, self.status_filter, grouped=True
            )
        self.page_offset = 0
        self._load_index_page()
        if not self.filtered_count:
            return
        page_width = getattr(self.page, "width", None)
        page_height = getattr(self.page, "height", None)
        width = min(1120, max(420, float(page_width) - 32)) if page_width else 1120
        height = min(760, max(500, float(page_height) - 80)) if page_height else 760
        self.content_box.width = width
        self.content_box.height = height
        self.body.height = height - 28
        self._render()
        isolate(self.dialog)  # 視窗是更新邊界：頁面層級的更新不走訪它的內容
        self.page.show_dialog(self.dialog)

    def _load_index_page(self) -> None:
        self.item_indices = moddb_repair_review_store.indices(
            self.store_path,
            self.run_id,
            self.status_filter,
            limit=self.page_size,
            offset=self.page_offset,
            grouped=True,
        )

    def _actions(self):
        return [
            ft.Row(
                [
                    ft.Row(
                        [self.previous_button, self.next_button],
                        spacing=6,
                        wrap=True,
                    ),
                    ft.Row(
                        [
                            self.keep_button,
                            self.reload_button,
                            self.close_button,
                            self.apply_button,
                        ],
                        spacing=6,
                        wrap=True,
                    ),
                ],
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                wrap=True,
            )
        ]

    @staticmethod
    def _pending_count(counts: dict[str, int]) -> int:
        return sum(counts.get(status, 0) for status in REPAIR_UNRESOLVED_STATUSES)

    def _status_summary(self, counts: dict[str, int], total: int) -> str:
        pending = self._pending_count(counts)
        return (
            f"待確認 {format_count(pending)} · "
            f"已套用 {format_count(counts.get(RepairReviewStatus.APPLIED, 0))} · "
            f"保留舊譯文 {format_count(counts.get(RepairReviewStatus.KEPT_OLD, 0))} · "
            f"未寫入 {format_count(counts.get(RepairReviewStatus.STALE, 0))} / {total}"
        )

    def _update_progress(self, counts: dict[str, int], total: int) -> None:
        current = self.page_offset + self.position + 1
        self.position_text.value = (
            f"第 {current} / {self.filtered_count} 筆\n"
            f"{self._status_summary(counts, total)}"
        )
        self.progress_bar.value = (
            min(1.0, current / self.filtered_count) if self.filtered_count else 0
        )

    def _card(
        self,
        title: str,
        value: str,
        *,
        tone: str = "neutral",
        height: int | None = None,
        base: str | None = None,
        base_label: str = "",
    ) -> ft.Container:
        """唯讀文字卡：不可見字元以標記顯示；給 ``base_label`` 時與 ``base`` 比對差異。

        只影響顯示，``value`` 不變；``height`` 固定時文字仍可在卡片內捲動。
        """
        tone_colors = {
            "neutral": (C.MUTED, C.PANEL, C.LINE),
            "gold": (C.GOLD, C.GOLD_BG, C.GOLD),
            "dia": (C.DIA, C.DIA_BG, C.DIA),
        }
        color, bgcolor, line = tone_colors.get(tone, tone_colors["neutral"])
        if value:
            text = text_control(value, base)
            text.height = height
        else:
            text = ft.Text(
                "（無內容）", size=13, color=C.TEXT, selectable=True, height=height
            )
        notes = compare_chips(value, base, base_label=base_label) if base_label else []
        return ft.Container(
            content=ft.Column(
                [ft.Text(title, size=11.5, color=color), text, *notes],
                spacing=8,
                tight=True,
            ),
            padding=ft.Padding.symmetric(horizontal=14, vertical=12),
            bgcolor=bgcolor,
            border=ft.Border.all(1, line),
            border_radius=design.RADIUS_CONTROL,
        )

    def _source_text(self, item: dict) -> str:
        """「原來源 #2」；同一組相同內容有多個來源時列出全部，確認後一併套用。"""
        sources = sorted(
            {int(m.get("source_id", 0)) for m in self.group_members}
            | {int(item.get("source_id", 0))}
        )
        if len(sources) <= 1:
            return f"原來源 #{item.get('source_id', '')}"
        listed = "、".join(f"#{s}" for s in sources)
        return f"原來源 {listed}（相同內容，共 {len(sources)} 個來源，一併審查）"

    def _identity_card(self, item: dict) -> ft.Container:
        identity = ft.Row(
            [
                ft.Text(str(item.get("version") or ""), size=12, color=C.MUTED),
                ft.Text("·", size=12, color=C.DIM),
                ft.Text(str(item.get("mod_id") or ""), size=12, color=C.MUTED),
                ft.Text("·", size=12, color=C.DIM),
                ft.Text(str(item.get("kind") or ""), size=12, color=C.MUTED),
                ft.Text("·", size=12, color=C.DIM),
                ft.Text(
                    self._source_text(item),
                    size=12,
                    color=C.GOLD,
                ),
            ],
            spacing=6,
            wrap=True,
        )
        return ft.Container(
            content=ft.Column(
                [
                    identity,
                ],
                spacing=8,
            ),
            padding=ft.Padding.symmetric(horizontal=14, vertical=11),
            bgcolor=C.PANEL2,
            border=ft.Border.all(1, C.LINE),
            border_radius=design.RADIUS_CONTROL,
        )

    def _review_columns(self, item: dict) -> ft.Row:
        available = float(self.content_box.width or 1120)
        column_width = max(300, (available - 16) / 2)
        left = ft.Column(
            [
                self._card(
                    source_text_name(item.get("kind"), item.get("source_locale")),
                    str(item.get("en_us") or ""),
                    tone="dia",
                ),
                self._card(
                    "保留中的舊譯文",
                    str(item.get("old_translation") or ""),
                    tone="gold",
                    base=str(item.get("ai_translation") or ""),
                    base_label="AI 結果",
                ),
                self._card(
                    "未寫入的 AI 結果",
                    str(item.get("ai_translation") or ""),
                    base=str(item.get("old_translation") or ""),
                    base_label="舊譯文",
                ),
            ],
            spacing=10,
            width=column_width,
        )
        draft_card = ft.Container(
            content=ft.Column(
                [
                    ft.Text(
                        "AI 草稿（可編輯）",
                        size=13,
                        weight=ft.FontWeight.W_600,
                        color=C.EM,
                    ),
                    ft.Text(
                        "可直接修改；內容會即時保存為草稿，格式檢查結果會顯示在下方。",
                        size=11.5,
                        color=C.MUTED,
                    ),
                    self.format_status,
                    self.format_review.control,
                ],
                spacing=10,
            ),
            padding=ft.Padding.symmetric(horizontal=14, vertical=14),
            bgcolor=C.PANEL,
            border=ft.Border.all(1, C.EM_LINE),
            border_radius=design.RADIUS_CONTROL,
            width=column_width,
        )
        return ft.Row(
            [left, draft_card],
            spacing=16,
            wrap=True,
            vertical_alignment=ft.CrossAxisAlignment.START,
        )

    def _update_dialogs(self) -> None:
        """只重畫審查視窗（含套用確認視窗），不走訪整個頁面。"""
        update_regions(self.dialog, self.apply_confirmation_dialog)

    def _render(self) -> None:
        if not self.item_indices:
            counts = moddb_repair_review_store.status_counts(
                self.store_path, self.run_id, grouped=True
            )
            total = sum(counts.values())
            self.item = None
            self.draft = None
            self.position_text.value = self._status_summary(counts, total)
            self.status.value = "此篩選目前沒有項目。請切換審查篩選或關閉視窗。"
            self.status.color = C.MUTED
            self.body.controls = [
                self.position_text,
                self._filter_control(),
                self.status,
            ]
            self._update_dialogs()
            return
        index = self.item_indices[self.position]
        self.item = moddb_repair_review_store.load_item(
            self.store_path, self.run_id, index
        )
        if self.item is None:
            self.status.value = "無法載入此筆審查資料。"
            self._update_dialogs()
            return
        self.group_members = [
            moddb_repair_review_store.load_item(self.store_path, self.run_id, i)
            for i in moddb_repair_review_store.group_indices(
                self.store_path, self.run_id, index
            )
        ]
        self.group_members = [m for m in self.group_members if m is not None]
        self._show_review_status(
            self.item.get("review_status", RepairReviewStatus.PENDING)
        )
        counts = moddb_repair_review_store.status_counts(
            self.store_path, self.run_id, grouped=True
        )
        total = sum(counts.values())
        self._update_progress(counts, total)
        item = self.item
        self.draft = SyncTextField(
            label="修改後的譯文",
            value=str(item.get("draft") or ""),
            multiline=True,
            min_lines=10,
            max_lines=16,
            height=360,
            read_only=self._is_finished(),
            width=max(240.0, float(self.content_box.width or 1120) / 2 - 36),
            on_change=self._draft_changed,
        )
        self.format_review.set_editable_control(self.draft)
        self._update_format_status(
            str(item.get("en_us") or ""),
            str(item.get("draft") or ""),
            kind=str(item.get("kind") or "lang"),
        )
        status_filter = self._filter_control()
        self.body.controls = [
            self.position_text,
            status_filter,
            self.status,
            self.progress_bar,
            ft.Text(
                str(item.get("key") or ""),
                size=13,
                color=C.TEXT,
                selectable=True,
                font_family=design.FONT_MONO,
            ),
            self._identity_card(item),
            self._review_columns(item),
        ]
        self._update_dialogs()

    def _filter_control(self):
        status_filter = ft.Dropdown(
            label="審查篩選",
            value=self.status_filter,
            width=190,
            options=[
                ft.dropdown.Option(str(key), label)
                for key, label in (
                    *REPAIR_REVIEW_STATUS_LABELS.items(),
                    ("all", "全部狀態"),
                )
            ],
        )
        status_filter.on_select = self._change_filter
        self.status_filter_control = status_filter
        status_filter.disabled = self.applying
        return status_filter

    def _update_format_status(
        self, source: str, draft: str, *, kind: str = "lang"
    ) -> None:
        diff_result = analyze_format_diagnostics(source, draft, kind=kind)
        messages = [*diff_result.legacy_messages, *diff_result.extra_guide_issues]
        if messages:
            self.format_status.value = "格式檢查：" + "；".join(messages)
            self.format_status.color = C.GOLD
        elif diff_result.advisories:
            self.format_status.value = "格式檢查通過；需人工確認：" + "；".join(
                item.display for item in diff_result.advisory_items
            )
            self.format_status.color = C.GOLD
        else:
            self.format_status.value = "格式檢查通過。"
            self.format_status.color = C.EM
        self.format_diff_viewer.render(source, draft, diff_result, kind=kind)
        self.format_review.render(
            source,
            draft,
            diff_result,
            kind=kind,
            source_label=source_text_label(
                kind, (self.item or {}).get("source_locale")
            ),
            target_label="AI 修復草稿・zh_tw",
        )

    def _is_finished(self) -> bool:
        return (
            bool(self.item)
            and self.item.get("review_status") in REPAIR_FINISHED_STATUSES
        )

    def _draft_changed(self, _event=None) -> None:
        if self.applying or self.item is None or self.draft is None:
            return
        self._save_draft(status=RepairReviewStatus.PENDING)
        self._update_format_status(
            str(self.item.get("en_us") or ""),
            self.draft.value or "",
            kind=str(self.item.get("kind") or "lang"),
        )
        self._update_dialogs()

    def _show_review_status(self, status: str) -> None:
        source_id = self.item.get("source_id", "?") if self.item else "?"
        messages = {
            RepairReviewStatus.APPLIED: (
                f"✓ 已套用至原來源 #{source_id}；修復內容與歷史紀錄已保存。",
                C.EM,
            ),
            RepairReviewStatus.KEPT_OLD: (
                "已保留舊譯文；沒有寫入翻譯資料，也沒有新增歷史。",
                C.EM,
            ),
            RepairReviewStatus.STALE: (
                _STALE_MESSAGES[RepairStaleReason.UNCLASSIFIED],
                C.GOLD,
            ),
            RepairReviewStatus.INVALID: (
                "此筆草稿待確認，可由你決定是否套用。",
                C.GOLD,
            ),
            RepairReviewStatus.PENDING: ("待審查：尚未套用。", C.MUTED),
        }
        message, color = messages.get(status, ("", C.MUTED))
        self.status.value = message
        self.status.color = color

    def _save_draft(self, _event=None, status=None) -> None:
        if self.applying:
            return
        if self.item is None or self.draft is None or self._is_finished():
            return
        value = self.draft.value or ""
        if status is None:
            unchanged = value == str(self.item.get("draft") or "")
            status = (
                self.item.get("review_status", RepairReviewStatus.PENDING)
                if unchanged
                else RepairReviewStatus.PENDING
            )
        self.item["draft"] = value
        self.item["review_status"] = status
        indices = {int(self.item["item_index"])} | {
            int(m["item_index"])
            for m in self.group_members
            if m.get("review_status") not in REPAIR_FINISHED_STATUSES
        }
        for index in sorted(indices):
            moddb_repair_review_store.save_review_state(
                self.store_path, self.run_id, index, status, value
            )

    def _move(self, delta: int) -> None:
        if self.applying or not self.item_indices:
            if not self.applying and not self.item_indices:
                show_snack(self.page, "目前篩選沒有可移動的審查項目。", C.DIA)
            return
        self._save_draft()
        target = self.position + delta
        if 0 <= target < len(self.item_indices):
            self.position = target
            self._render()
        elif (
            delta > 0
            and self.page_offset + len(self.item_indices) < self.filtered_count
        ):
            self.page_offset += self.page_size
            self.position = 0
            self._load_index_page()
            self._render()
        elif delta < 0 and self.page_offset > 0:
            self.page_offset = max(0, self.page_offset - self.page_size)
            self._load_index_page()
            self.position = len(self.item_indices) - 1
            self._render()
        else:
            message = (
                "已經是最後一筆，沒有下一筆待審查項目。"
                if delta > 0
                else "已經是第一筆，沒有更早的待審查項目。"
            )
            show_snack(self.page, message, C.DIA, duration=2600)

    def _change_filter(self, event) -> None:
        if self.applying:
            return
        self._save_draft()
        self.status_filter = event.control.value or "all"
        self.filtered_count = moddb_repair_review_store.index_count(
            self.store_path, self.run_id, self.status_filter, grouped=True
        )
        self.page_offset = 0
        self._load_index_page()
        self.position = 0
        self._render()

    def _keep_old(self, _event=None) -> None:
        if self.applying or self.item is None:
            return
        if self.item.get("review_status") in REPAIR_FINISHED_STATUSES:
            show_snack(self.page, "這筆項目已經完成審查，無需再次處理。", C.DIA)
            return
        self._save_draft(status=RepairReviewStatus.KEPT_OLD)
        self.status.value = "已保留舊譯文；沒有寫入翻譯資料，也沒有新增歷史。"
        self.status.color = C.EM
        self._render()

    def _apply(self, _event=None) -> None:
        if self.applying:
            return
        self._save_draft()
        if self.item is None or self.draft is None:
            show_snack(self.page, "目前沒有可套用的審查項目。", C.DIA)
            return
        if self.item.get("review_status") in REPAIR_FINISHED_STATUSES:
            show_snack(self.page, "這筆項目已經完成審查，無需再次套用。", C.DIA)
            return
        value = self.draft.value or ""
        if not value.strip():
            show_snack(self.page, "AI 草稿不能是空白，請先輸入翻譯內容。", C.GOLD)
            return
        issues = repair_output_issues_for_kind(
            str(self.item.get("en_us") or ""),
            value,
            kind=str(self.item.get("kind") or "lang"),
            allow_actual_newlines=not self.item.get("strict_newline"),
        )
        if issues:
            self._open_apply_confirmation(value, issues)
            return
        self._start_apply(value)

    def _open_apply_confirmation(self, value: str, issues: list[str]) -> None:
        self._pending_apply_value = value
        details = "\n".join(f"・{issue}" for issue in issues)
        self.apply_confirmation_dialog = ft.AlertDialog(
            modal=True,
            title=ft.Row(
                [
                    ft.Icon(ft.Icons.WARNING_AMBER, color=C.GOLD),
                    ft.Text("確認套用格式仍有差異"),
                ],
                spacing=8,
            ),
            content=ft.Column(
                [
                    ft.Text("這份草稿仍有格式檢查問題，但可以由人工確認後套用："),
                    ft.Container(
                        content=ft.Text(details, color=C.GOLD, selectable=True),
                        padding=ft.Padding.symmetric(horizontal=12, vertical=10),
                        bgcolor=C.GOLD_BG,
                        border=ft.Border.all(1, C.GOLD),
                        border_radius=design.RADIUS_CONTROL,
                    ),
                    ft.Text("請確認是否仍要寫入翻譯資料與歷史紀錄。", color=C.MUTED),
                ],
                tight=True,
                spacing=12,
            ),
            actions=[
                ft.TextButton(
                    "返回修改", on_click=lambda _e: self._dismiss_apply_confirmation()
                ),
                ft.FilledButton(
                    "仍要套用",
                    icon=ft.Icons.CHECK,
                    on_click=lambda _e: self._confirm_apply_with_issues(),
                ),
            ],
        )
        show_dialog = getattr(self.page, "show_dialog", None)
        if callable(show_dialog):
            show_dialog(self.apply_confirmation_dialog)
        else:
            self._pending_apply_value = None
            self.apply_confirmation_dialog = None
            show_snack(
                self.page,
                "草稿仍有格式差異，目前頁面無法開啟確認視窗。",
                C.GOLD,
            )

    def _dismiss_apply_confirmation(self) -> None:
        self._pending_apply_value = None
        self.apply_confirmation_dialog = None
        pop_dialog = getattr(self.page, "pop_dialog", None)
        if callable(pop_dialog):
            pop_dialog()

    def _confirm_apply_with_issues(self) -> None:
        value = self._pending_apply_value
        self._dismiss_apply_confirmation()
        if value is not None:
            self._start_apply(value)

    def _start_apply(self, value: str) -> None:
        self.status.value = "正在重新驗證來源與 revision…"
        self.applying = True
        self._set_controls_disabled(True)
        self._update_dialogs()
        run_task = getattr(self.page, "run_task", None)
        if callable(run_task):
            run_task(self._apply_async, dict(self.item), value)
        else:
            self.applying = False
            self._set_controls_disabled(False)
            self.status.value = "目前頁面無法啟動背景工作，草稿已保存。"
            self._update_dialogs()

    async def _apply_async(self, item: dict, value: str) -> None:
        try:
            result = await asyncio.to_thread(
                apply_and_record_repair_review,
                item.get("database_identity", ""),
                self.store_path,
                self.run_id,
                item,
                value,
            )
        except Exception as exc:  # noqa: BLE001 - keep the draft and show the worker failure
            if not self.closed:
                self.applying = False
                self._set_controls_disabled(False)
                self.status.value = f"套用失敗，草稿已保留：{exc}"
                self.status.color = C.GOLD
                self._update_dialogs()
            return
        if self.closed:
            return
        self.applying = False
        self._set_controls_disabled(False)
        status = status_after_apply(result)
        reason = split_stale_reason(result)
        if result == RepairApplyOutcome.ALREADY_APPLIED:
            applied_text = "目前譯文已經等於這份草稿（先前已套用過），不需要再寫入。"
        else:
            applied_text = "已套用，原來源與歷史均已保留。"
        outcome_text = (
            applied_text
            if status == RepairReviewStatus.APPLIED
            else _STALE_MESSAGES.get(
                reason, _STALE_MESSAGES[RepairStaleReason.UNCLASSIFIED]
            )
        )
        self.filtered_count = moddb_repair_review_store.index_count(
            self.store_path, self.run_id, self.status_filter, grouped=True
        )
        self.page_offset = min(
            self.page_offset,
            max(0, ((self.filtered_count - 1) // self.page_size) * self.page_size),
        )
        self._load_index_page()
        if self.item_indices:
            self.position = min(self.position, len(self.item_indices) - 1)
        self._render()
        if self.item and self.item.get("item_index") == item.get("item_index"):
            self.status.value = outcome_text
            self.status.color = C.EM if status == RepairReviewStatus.APPLIED else C.GOLD
            self._update_dialogs()
        counts = moddb_repair_review_store.status_counts(
            self.store_path, self.run_id, grouped=True
        )
        pending = self._pending_count(counts)
        if status == RepairReviewStatus.APPLIED:
            message = (
                f"✅ 已套用，原來源與歷史均已保留。剩餘待確認 {pending} 筆。"
                if pending
                else "✅ 已套用最後一筆待確認內容，審查完成。"
            )
            show_snack(self.page, message, C.EM, duration=3200)
        else:
            show_snack(
                self.page,
                f"這次沒有覆蓋原內容。{outcome_text}",
                C.GOLD,
                duration=3600,
            )

    def _reload(self, _event=None) -> None:
        """以資料庫目前的譯文重設這筆審查的基準（草稿保留），讓它可以再次套用。"""
        if self.applying or self.item is None:
            return
        if self._is_finished():
            self.status.value = _FINISHED_MESSAGE
            self.status.color = C.GOLD
            self._update_dialogs()
            return
        self.applying = True
        self._set_controls_disabled(True)
        self.status.value = "正在重新讀取目前譯文…"
        self._update_dialogs()
        run_task = getattr(self.page, "run_task", None)
        if callable(run_task):
            run_task(self._reload_async, dict(self.item))
        else:
            self.applying = False
            self._set_controls_disabled(False)
            self.status.value = "目前頁面無法啟動背景工作。"
            self._update_dialogs()

    async def _reload_async(self, item: dict) -> None:
        try:
            result = await asyncio.to_thread(
                rebase_repair_review_item,
                item.get("database_identity", ""),
                self.store_path,
                self.run_id,
                item,
            )
        except Exception as exc:  # noqa: BLE001 - keep the review as it was
            result = ""
            message, color = f"重新讀取失敗，審查資料沒有變動：{exc}", C.GOLD
        else:
            message, color = _REBASE_MESSAGES.get(
                result, ("重新讀取沒有變更審查資料。", C.GOLD)
            )
        if self.closed:
            return
        self.applying = False
        self._set_controls_disabled(False)
        if result == "rebased":
            self._load_index_page()
            self._render()
        self.status.value = message
        self.status.color = color
        self._update_dialogs()

    def _close(self) -> None:
        if self.applying:
            return
        self._save_draft()
        self.closed = True
        self.page.pop_dialog()
        if self.on_close is not None:
            self.on_close(
                moddb_repair_review_store.status_counts(
                    self.store_path, self.run_id, grouped=True
                )
            )

    def _set_controls_disabled(self, disabled: bool) -> None:
        for button in self.action_buttons:
            button.disabled = disabled
        if self.status_filter_control is not None:
            self.status_filter_control.disabled = disabled
        if self.draft is not None:
            self.draft.read_only = disabled or self._is_finished()


def open_repair_reviewer(page, store_path: str, run_id: str, on_close=None) -> None:
    RepairReviewer(page, store_path, run_id, on_close=on_close).open()
