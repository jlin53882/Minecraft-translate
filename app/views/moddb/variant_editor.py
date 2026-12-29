"""「其他原文」頁籤的右側編輯區：主原文對照、譯文輸入、格式提示與操作按鈕。

控制項只建立一次，換選取時填入新內容（輸入框不會被重新掛載）。資料讀取與寫入都在
``VariantsPanel``／``variant_actions``；本模組只擁有畫面狀態與未儲存草稿。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

import flet as ft

from app.services_impl.moddb_format_diff_service import analyze_format_diagnostics
from app.services_impl.moddb_guide_service import is_guide_kind
from app.services_impl.moddb_service import whitespace_note
from app.services_impl.moddb_source_service import source_label, source_tone
from app.services_impl.moddb_variants_service import (
    SRC_MANUAL,
    ExpectedState,
    VariantHistoryRow,
    VariantTarget,
)
from app.ui import design, kit
from app.ui.debounce import Debouncer
from app.ui.design import C
from app.ui.page_post import has_background_scheduler
from app.ui.update_scope import update_regions
from app.views.moddb.editor_drafts import (
    EFFECTIVE_TARGET_LABEL,
    UNSAVED_TARGET_LABEL,
)
from app.views.moddb.format_diff_review import FormatDiffReview
from app.views.moddb.formatting import kind_label
from app.views.moddb.mc_text_preview import MinecraftTextPreview
from app.views.moddb.text_compare import text_control
from app.views.moddb.variant_side import build_history, build_suggestions

# 對照區的固定高度：長段落（指南、手冊）在區塊內捲動，不會把編輯框推出畫面
SOURCE_BOX_HEIGHT = 140
MAIN_TRANSLATION_BOX_HEIGHT = 84
EDIT_DEBOUNCE_SECONDS = 0.25
TAB_SUGGESTIONS = "suggestions"
TAB_HISTORY = "history"


@dataclass(frozen=True)
class EditorActions:
    """編輯區按鈕交給頁籤處理的動作。"""

    save: Callable[[], None]
    review: Callable[[bool], None]
    adopt: Callable[[], None]
    delete: Callable[[], None]
    revert: Callable[[Any, VariantHistoryRow, tuple[str, str]], None]
    step: Callable[[int], None]


def state_of(row) -> ExpectedState:
    """清單列顯示的生效譯文（寫入時用來確認畫面沒有過期）。"""
    if not row.zh_tw:
        return ExpectedState()
    return ExpectedState(row.source, row.zh_tw, row.review_status)


def target_of(row) -> VariantTarget:
    """清單列指的是哪一份其他原文（寫入時用來確認編號沒有換成別的原文）。"""
    return VariantTarget(
        row.variant_id, row.mc_version, row.kind, row.mod_id, row.key, row.en_us
    )


def _text_box(title: str, body: ft.Control, height: int, tone: str) -> ft.Container:
    """唯讀對照框；色調與格式差異檢視一致（原文 ``dia``、譯文 ``em``）。"""
    palette = design.tone(tone)
    return ft.Container(
        expand=True,
        padding=12,
        bgcolor=C.PANEL2,
        border_radius=design.RADIUS_CONTROL,
        border=ft.Border.all(1, palette.line),
        content=ft.Column(
            [
                ft.Text(title, size=12, color=palette.fg),
                ft.Column([body], scroll=ft.ScrollMode.AUTO, expand=True),
            ],
            spacing=6,
            tight=True,
        ),
        height=height,
    )


class VariantEditor:
    """一份其他原文的編輯區。"""

    def __init__(self, page, actions: EditorActions) -> None:
        self._page = page
        self._actions = actions
        self.row = None
        self.busy = False
        self._catalog = None
        self._detail = None
        # 原文身分 -> (未儲存內容, 開始編輯時的生效譯文)
        self._drafts: dict[VariantTarget, tuple[str, ExpectedState]] = {}
        self._debounce = Debouncer(lambda: self._page, EDIT_DEBOUNCE_SECONDS)
        self._build_inputs()
        self._build_buttons()
        self.control = ft.Column(
            self._build_cards(),
            spacing=12,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )

    def _build_cards(self) -> list[ft.Control]:
        """編輯與建議／記錄兩張卡片（配色與條目校對一致）。"""

        def body(controls: list[ft.Control]) -> ft.Column:
            return ft.Column(
                controls,
                spacing=10,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            )

        return [
            kit.section_card(
                "編輯",
                body(
                    [
                        self.header,
                        self.compare,
                        self.main_translation,
                        self.review_panel.control,
                        self.preview.control,
                        self._build_button_row(),
                    ]
                ),
                icon=ft.Icons.EDIT_OUTLINED,
                tone="em",
            ),
            kit.section_card(
                "建議與記錄",
                body([self.side_tabs, self.side_col]),
                icon=ft.Icons.HISTORY,
                tone="gold",
            ),
        ]

    def _build_inputs(self) -> None:
        self.header = ft.Row(vertical_alignment=ft.CrossAxisAlignment.START)
        self.compare = ft.Row(
            spacing=12, vertical_alignment=ft.CrossAxisAlignment.START
        )
        self.main_translation = ft.Row()
        self.tw_field = kit.text_field(
            None,
            hint="請輸入這份原文的繁體中文譯文",
            multiline=True,
            min_lines=5,
            max_lines=16,
            on_change=lambda _e: self._on_typed(),
        )
        self.source_chip = ft.Container()
        self.token_hint = ft.Text("", size=12, color=C.GOLD, visible=False)
        self.review_panel = FormatDiffReview(
            context_label="其他原文",
            editable_control=self.tw_field,
            edit_notice=self.token_hint,
            initial_tab="edit",
        )
        self.preview = MinecraftTextPreview()
        self.side_tabs = kit.Segmented(
            [(TAB_SUGGESTIONS, "翻譯建議"), (TAB_HISTORY, "修改記錄")],
            TAB_SUGGESTIONS,
            lambda _key: self._render_side(update=True),
        )
        self.side_col = ft.Column(
            spacing=8, horizontal_alignment=ft.CrossAxisAlignment.STRETCH
        )

    def _build_buttons(self) -> None:
        small = {"size": "sm"}
        self.prev_btn = kit.button(
            "上一筆",
            "secondary",
            icon=ft.Icons.CHEVRON_LEFT,
            on_click=lambda _e: self._actions.step(-1),
            **small,
        )
        self.next_btn = kit.button(
            "下一筆",
            "secondary",
            icon=ft.Icons.CHEVRON_RIGHT,
            on_click=lambda _e: self._actions.step(1),
            **small,
        )
        self.delete_btn = kit.button(
            "刪除這份原文",
            "danger",
            icon=ft.Icons.DELETE_OUTLINE,
            on_click=lambda _e: self._actions.delete(),
            **small,
        )
        self.adopt_btn = kit.button(
            "沿用目前譯文",
            "secondary",
            icon=ft.Icons.CONTENT_COPY_OUTLINED,
            on_click=lambda _e: self._actions.adopt(),
            tooltip="檢查格式後，直接把條目目前的譯文存成這份原文的譯文（未審核）",
            **small,
        )
        self.reset_btn = kit.button(
            "還原輸入", "ghost", on_click=lambda _e: self._reset_input(), **small
        )
        self.copy_src_btn = kit.button(
            "複製原文到譯文",
            "ghost",
            on_click=lambda _e: self.replace_text(self.row.en_us),
            **small,
        )
        self.copy_main_btn = kit.button(
            "帶入條目譯文",
            "ghost",
            on_click=lambda _e: self.replace_text(self.row.main_zh),
            tooltip="把條目目前的譯文放進輸入框修改（不會自動儲存）",
            **small,
        )
        self.review_btn = kit.button(
            "審核（確認目前譯文）",
            "gold",
            icon=ft.Icons.VERIFIED_OUTLINED,
            on_click=lambda _e: self._actions.review(True),
            **small,
        )
        self.unreview_btn = kit.button(
            "解除人工審核",
            "danger",
            icon=ft.Icons.REMOVE_DONE,
            on_click=lambda _e: self._actions.review(False),
            **small,
        )
        self.save_btn = kit.button(
            "儲存",
            "primary",
            icon=ft.Icons.CHECK,
            on_click=lambda _e: self._actions.save(),
        )

    def _build_button_row(self) -> ft.Column:
        return ft.Column(
            [
                ft.Row(
                    [self.reset_btn, self.copy_src_btn, self.copy_main_btn],
                    spacing=8,
                    wrap=True,
                ),
                ft.Row(
                    [self.review_btn, self.unreview_btn, self.save_btn],
                    spacing=8,
                    alignment=ft.MainAxisAlignment.END,
                    wrap=True,
                ),
            ],
            spacing=8,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )

    # ------------------------------------------------------------------ 顯示
    def show(
        self, row, catalog, *, version: str, has_prev: bool, has_next: bool
    ) -> None:
        """填入一份其他原文；輸入框優先顯示它的未儲存草稿。"""
        same = self.row is not None and self._key(self.row) == self._key(row)
        self.row, self._catalog = row, catalog
        if not same:
            self._detail = None
        self._debounce.cancel()
        draft = self._drafts.get(self._key(row))
        self.tw_field.value = draft[0] if draft else row.zh_tw
        self.prev_btn.disabled = not has_prev
        self.next_btn.disabled = not has_next
        self._fill_header(row, version)
        self._fill_compare(row)
        self._fill_source_chip(row)
        self._refresh_hints()
        self._render_side()

    def _fill_header(self, row, version: str) -> None:
        title = ft.Column(
            [
                ft.Text(
                    row.key,
                    size=14,
                    weight=ft.FontWeight.BOLD,
                    color=C.TEXT,
                    selectable=True,
                ),
                kit.hint_text(f"{row.mod_id} · {kind_label(row.kind)} · {version}"),
            ],
            spacing=2,
            expand=True,
        )
        buttons: list[ft.Control] = [self.prev_btn, self.next_btn]
        if not row.zh_tw and row.main_zh:  # 放在標題列：不必捲動就能看到
            buttons.append(self.adopt_btn)
        buttons.append(self.delete_btn)
        self.header.controls = [title, ft.Row(buttons, spacing=8, wrap=True)]

    def _fill_compare(self, row) -> None:
        self.compare.controls = [
            _text_box(
                "條目主原文",
                text_control(row.main_en, show_diff=False),
                SOURCE_BOX_HEIGHT,
                "dia",
            ),
            _text_box(
                "這份其他原文（紅底為與主原文不同處）",
                text_control(row.en_us, row.main_en),
                SOURCE_BOX_HEIGHT,
                "dia",
            ),
        ]
        main: ft.Control = (
            text_control(row.main_zh, show_diff=False)
            if row.main_zh
            else ft.Text("（條目尚無譯文）", size=12.5, color=C.DIM, italic=True)
        )
        self.main_translation.controls = [
            _text_box("條目目前譯文", main, MAIN_TRANSLATION_BOX_HEIGHT, "em")
        ]

    def _fill_source_chip(self, row) -> None:
        self.source_chip.content = kit.chip(
            source_label(row.source, self._catalog, row.review_status)
            if row.zh_tw
            else "尚無譯文",
            source_tone(row.source) if row.zh_tw else "neutral",
        )

    def set_detail(self, detail) -> None:
        """背景讀回的記錄與建議（``None`` 表示載入中）。"""
        self._detail = detail
        self._render_side()

    def _render_side(self, *, update: bool = False) -> None:
        if self.row is None:
            return
        if self._detail is None:
            controls: list[ft.Control] = [kit.hint_text("載入中…")]
        elif self.side_tabs.value == TAB_HISTORY:
            controls = build_history(
                self._detail,
                self._catalog,
                on_revert=partial(self._actions.revert, self.row),
                busy=self.busy,
            )
        else:
            controls = build_suggestions(
                self._detail,
                self._catalog,
                current=self.tw_field.value or "",
                on_apply=self.replace_text,
            )
        self.side_col.controls = controls
        if update:
            update_regions(self.side_col)

    # ------------------------------------------------------------------ 輸入
    @staticmethod
    def _key(row) -> VariantTarget:
        return target_of(row)

    def text(self) -> str:
        """輸入框內容（原樣；前後空白與換行是譯文的一部分）。"""
        return self.tw_field.value or ""

    def _remember_draft(self) -> None:
        if self.row is None:
            return
        key = self._key(self.row)
        if self.text() == self.row.zh_tw:
            self._drafts.pop(key, None)
            return
        base = self._drafts[key][1] if key in self._drafts else state_of(self.row)
        self._drafts[key] = (self.text(), base)

    def has_draft(self, row) -> bool:
        return self._key(row) in self._drafts

    def discard_draft(self, row) -> None:
        self._drafts.pop(self._key(row), None)

    def clear_drafts(self) -> None:
        """資料庫身分改變：舊資料庫的草稿與選取都不再適用。"""
        self._drafts.clear()
        self.row = None
        self._detail = None

    def _on_typed(self) -> None:
        self._remember_draft()
        if not has_background_scheduler(self._page):
            self._refresh_after_edit()
            return
        self._debounce.call(self._refresh_after_edit)

    def replace_text(self, text: str) -> None:
        """程式端換掉輸入框內容（複製原文、帶入譯文、套用建議）；寫入進行中不改。"""
        if self.busy:
            return
        self.tw_field.value = text
        self._remember_draft()
        self._debounce.cancel()
        self._refresh_after_edit()

    def _reset_input(self) -> None:
        if self.row is None or self.busy:
            return
        self.discard_draft(self.row)
        self.replace_text(self.row.zh_tw)

    def _refresh_after_edit(self) -> None:
        if self.row is None:
            return
        self._refresh_hints()
        update_regions(self.control)

    def cancel_pending(self) -> None:
        self._debounce.cancel()

    def set_busy(self, busy: bool) -> None:
        """寫入進行中鎖住輸入框並停用會寫入或改輸入內容的按鈕。

        寫入完成時會丟棄草稿並重新載入，期間輸入的內容會遺失，所以不接受輸入。
        """
        self.busy = busy
        self.tw_field.read_only = busy
        if self.row is not None:
            self._refresh_buttons()
            self._render_side()
            update_regions(self.control)

    def _refresh_hints(self) -> None:
        row, text = self.row, self.text()
        notes: list[str] = []
        draft = self._drafts.get(self._key(row))
        if draft and draft[1] != state_of(row):
            notes.append(
                "這份原文的譯文在你編輯期間已被更新，儲存會以輸入框內容取代目前譯文"
                f"（目前：{row.zh_tw or '尚無譯文'}）"
            )
        result = None
        if row.en_us and text.strip():
            result = analyze_format_diagnostics(row.en_us, text, kind=row.kind)
            issues = [*result.legacy_messages, *result.extra_guide_issues]
            if issues:
                notes.append(
                    "與這份原文的特殊字元不一致（流水線不會採用）：" + "、".join(issues)
                )
            notes.extend(
                f"需人工確認：{item.display}" for item in result.advisory_items
            )
        space = whitespace_note(text)
        if space:
            notes.append(space)
        self.token_hint.value = "；".join(notes)
        self.token_hint.visible = bool(notes)
        self.preview.render(
            text,
            markdown=is_guide_kind(row.kind),
            kind=row.kind,
            source=row.en_us,
        )
        self.review_panel.render(
            row.en_us,
            text,
            result,
            metadata=[self.source_chip],
            kind=row.kind,
            source_label="這份其他原文",
            target_label=EFFECTIVE_TARGET_LABEL
            if text == row.zh_tw
            else UNSAVED_TARGET_LABEL,
        )
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        row, text = self.row, self.text()
        unchanged = text == row.zh_tw
        reviewed = bool(row.zh_tw) and row.review_status == "reviewed"
        self.save_btn.disabled = (
            self.busy or not text.strip() or (unchanged and row.source == SRC_MANUAL)
        )
        self.review_btn.visible = not reviewed
        self.review_btn.disabled = self.busy or not row.zh_tw or not unchanged
        self.review_btn.tooltip = (
            "確認目前譯文為人工已審核"
            if unchanged and row.zh_tw
            else "請先儲存；只能審核已儲存的譯文"
        )
        self.unreview_btn.visible = reviewed
        self.unreview_btn.disabled = self.busy or not unchanged
        self.reset_btn.disabled = self.busy or unchanged
        self.copy_src_btn.disabled = self.busy
        self.copy_main_btn.disabled = self.busy or not row.main_zh
        self.adopt_btn.disabled = self.busy
        self.delete_btn.disabled = self.busy
