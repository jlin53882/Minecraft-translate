"""Collapsed time, translation-quality and ordering controls for Mod DB entries."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import date, datetime

import flet as ft

from app.services_impl.moddb_service import (
    QUALITY_TOKEN_CATEGORIES,
    QualityFilter,
    TimeFilter,
    custom_date_bounds,
    format_taipei_time,
    quick_date_bounds,
)
from app.ui import kit
from app.ui.design import C
from app.ui.page_post import has_background_scheduler
from app.ui.snack import show_snack
from app.ui.update_scope import update_regions
from app.views.moddb.background_read import run_read

QUALITY_TOKEN_CATEGORY_LABELS = {
    "all": "所有類別",
    "placeholder": "佔位符",
    "minecraft": "Minecraft 色碼 §",
    "patchouli": "Patchouli 提示",
    "newline": "換行",
    "color": "FTB 色碼 &",
    "markup": "KubeJS 自訂標記",
    "guide": "Guide 結構",
    "other": "其他格式",
}


NO_DATA_HINT_BUSY = "正在查詢資料實際落在哪段期間…"


def picked_date(value: date | datetime) -> date:
    """日曆回傳的時間是 UTC（台灣的 10/11 00:00 會是 10/10 16:00Z），要換回本地日期。"""
    if not isinstance(value, datetime):
        return value
    if value.tzinfo is None:
        return value.date()
    offset = value.utcoffset()
    if offset is not None and not offset and value.time() == datetime.min.time():
        return value.date()  # 已經是「當天 UTC 零點」，直接就是選到的日期
    return value.astimezone().date()


class AdvancedFilters:
    def __init__(self, on_change: Callable[[], None]):
        self._on_change = on_change
        self._time_bounds: tuple[str, str] | None = None
        self._sort_desc = False
        self._last_sort = "default"
        self._hint_ticket = 0
        self._hint_pending = None  # 背景查詢中的篩選條件
        self._hint_ready: tuple | None = (
            None  # (篩選條件, 提示)；只供緊接的重畫取用一次
        )
        self._build_time_controls()
        self._build_quality_controls()
        self._build_sort_control()
        self._build_panel()

    def _build_time_controls(self) -> None:
        self.toggle_button = kit.button(
            "進階篩選", "ghost", size="sm", on_click=self._toggle
        )
        self.clear_button = kit.button(
            "清除篩選",
            "secondary",
            size="sm",
            on_click=self._clear,
            tooltip="清除目前已套用的進階篩選條件",
        )
        self.clear_button.visible = False
        self.active_text = ft.Text("", size=11.5, color=C.MUTED, expand=True)
        self.error_text = ft.Text("", size=11.5, color=C.RED, visible=False)
        self.time_kind = self._dropdown(
            "時間依據",
            [
                ("none", "不限時間"),
                ("entry_created", "條目匯入時間"),
                ("translation_created", "來源首次匯入時間"),
                ("effective_updated", "目前譯文更新時間"),
                ("manual_activity", "人工操作時間"),
            ],
            "none",
        )
        self.time_preset = self._dropdown(
            "日期範圍",
            [
                ("all", "不限"),
                ("today", "今天"),
                ("yesterday", "昨天"),
                ("7d", "近 7 天"),
                ("30d", "近 30 天"),
                ("custom", "自訂日期"),
            ],
            "all",
        )
        self.start_date = kit.text_field(
            "起始日", hint="YYYY-MM-DD", width=150, on_submit=self._custom_changed
        )
        self.end_date = kit.text_field(
            "結束日", hint="YYYY-MM-DD", width=150, on_submit=self._custom_changed
        )
        self.start_pick = kit.button(
            "選起始日",
            "ghost",
            size="sm",
            icon=ft.Icons.CALENDAR_MONTH,
            on_click=lambda _e: self._pick_date(self.start_date, "起始日"),
            tooltip="用日曆選日期，不必手動輸入",
        )
        self.end_pick = kit.button(
            "選結束日",
            "ghost",
            size="sm",
            icon=ft.Icons.CALENDAR_MONTH,
            on_click=lambda _e: self._pick_date(self.end_date, "結束日"),
            tooltip="用日曆選日期，不必手動輸入",
        )
        self.unknown_policy = self._dropdown(
            "未知日期",
            [("include", "包含未知"), ("exclude", "排除未知"), ("only", "只看未知")],
            "include",
        )
        self.activity_action = self._dropdown(
            "操作類型",
            [
                ("all", "所有人工操作"),
                ("edit", "手動儲存"),
                ("review", "審核"),
                ("batch", "批次操作"),
                ("revert", "還原"),
            ],
            "all",
        )

    def _build_quality_controls(self) -> None:
        self.quality_status = self._dropdown(
            "品質狀態",
            [
                ("all", "不限品質"),
                ("mismatch", "特殊字元不一致"),
                ("consistent", "特殊字元相符"),
                ("whitespace", "前後空白或換行"),
                ("argument_order", "參數順序調換（提示）"),
                ("argument_count", "參數引用次數變動（提示）"),
                ("format_uncertain", "格式無法可靠解析（提示）"),
                ("argument_conversion", "參數格式改為 %s（提示）"),
                ("literal_percent", "新增字面百分號（提示）"),
                ("foreign_source", "原文語系不確定（提示）"),
                ("source_divergence", "外語原文與推定英文結果不同（提示）"),
                ("unknown_source", "原文未知"),
                ("missing_translation", "尚無譯文"),
                ("species_name", "疑似學名文字"),
                ("species_format", "疑似學名格式"),
            ],
            "all",
        )
        self.direction = self._dropdown(
            "不一致方向",
            [("all", "多字或少字"), ("missing", "少了 token"), ("extra", "多了 token")],
            "all",
        )
        self.brace_word = self._dropdown(
            "大括號詞彙",
            [("all", "不限"), ("has", "含 {單字}")],
            "all",
        )
        self.category = self._dropdown(
            "格式／標記類別",
            [
                (category, QUALITY_TOKEN_CATEGORY_LABELS[category])
                for category in QUALITY_TOKEN_CATEGORIES
            ],
            "all",
        )

    def _build_sort_control(self) -> None:
        self.sort = self._dropdown(
            "排序",
            [
                ("default", "模組／鍵值"),
                ("entry_newest", "依匯入時間"),
                ("effective_updated_newest", "依譯文更新時間"),
                ("manual_activity_newest", "依人工操作時間"),
            ],
            "default",
        )
        self.sort_direction = kit.button(
            "",
            "ghost",
            size="sm",
            on_click=self._toggle_sort_direction,
            tooltip="切換日期排序方向",
        )
        self._refresh_sort_direction()

    def _build_panel(self) -> None:
        for control in (
            self.time_kind,
            self.time_preset,
            self.unknown_policy,
            self.activity_action,
            self.quality_status,
            self.direction,
            self.category,
            self.brace_word,
            self.sort,
        ):
            control.on_select = self._selection_changed
        self.panel = ft.Column(
            [
                ft.Row(
                    [
                        self.time_kind,
                        self.time_preset,
                        self.start_date,
                        self.start_pick,
                        self.end_date,
                        self.end_pick,
                    ],
                    spacing=8,
                    wrap=True,
                ),
                ft.Row(
                    [self.unknown_policy, self.activity_action, self.quality_status],
                    spacing=8,
                    wrap=True,
                ),
                ft.Row(
                    [
                        self.direction,
                        self.category,
                        self.brace_word,
                        self.sort,
                        self.sort_direction,
                    ],
                    spacing=8,
                    wrap=True,
                ),
                self.error_text,
            ],
            spacing=8,
            visible=False,
        )

    @staticmethod
    def _dropdown(
        label: str, options: list[tuple[str, str]], value: str
    ) -> ft.Dropdown:
        control = kit.dropdown(
            label=label, dense=True, width=185, value=value, options=[]
        )
        kit.set_dropdown_options(control, options)
        return control

    def _toggle(self, _e=None) -> None:
        self.panel.visible = not self.panel.visible
        self.set_summary()

    def _pick_date(self, field: ft.TextField, label: str) -> None:
        """用日曆選日期；選完填入欄位並立即套用篩選。"""
        page = self.panel.page
        try:
            initial = date.fromisoformat((field.value or "").strip())
        except ValueError:
            initial = None

        def chosen(event: ft.ControlEvent) -> None:
            value = event.control.value
            if not isinstance(value, date):
                return
            field.value = picked_date(value).isoformat()
            auto_basis = self._ensure_time_kind()
            note = (
                "；「時間依據」原本是不限時間，已自動設為「條目匯入時間」，可在左邊更改"
                if auto_basis
                else ""
            )
            self.time_preset.value = "custom"
            update_regions(self.panel)
            if not (self.start_date.value and self.end_date.value):
                # 自訂區間需要起訖兩個日期；另一個還沒選時不套用，也不顯示錯誤
                other = "結束日" if field is self.start_date else "起始日"
                show_snack(
                    page,
                    f"已選擇{label} {field.value}，還需要選擇{other}，兩個日期都選好才會套用篩選{note}",
                    C.GOLD,
                )
                return
            self._custom_changed()
            if not self.error_text.visible:
                show_snack(page, f"已套用{label} {field.value}{note}", C.EM)

        locale = ft.Locale("zh", "TW")
        configuration = page.locale_configuration or ft.LocaleConfiguration()
        supported = list(configuration.supported_locales or [])
        if not any(str(item) == str(locale) for item in supported):
            # 日曆的月份與星期要中文，Flutter 需要該語系先列入支援清單。
            configuration.supported_locales = [*supported, locale]
            page.locale_configuration = configuration
        page.show_dialog(
            ft.DatePicker(
                locale=locale,
                value=initial,
                first_date=date(2015, 1, 1),
                last_date=date(2100, 12, 31),
                help_text=f"選擇{label}",
                confirm_text="確定",
                cancel_text="取消",
                on_change=chosen,
            )
        )

    def _direction_names(self) -> tuple[str, str]:
        """(遞減, 遞增) 的完整說明；模組／鍵值依字母，其他依日期。"""
        if str(self.sort.value or "default") == "default":
            return "遞減（Z→A，模組與鍵值由後往前）", "遞增（A→Z，模組與鍵值由前往後）"
        return "遞減（新→舊，最近的在最上面）", "遞增（舊→新，最早的在最上面）"

    def _refresh_sort_direction(self) -> None:
        desc, asc = self._direction_names()
        current, other = (desc, asc) if self._sort_desc else (asc, desc)
        self.sort_direction.text = "遞減 ↓" if self._sort_desc else "遞增 ↑"
        self.sort_direction.icon = (
            ft.Icons.ARROW_DOWNWARD if self._sort_desc else ft.Icons.ARROW_UPWARD
        )
        self.sort_direction.tooltip = (
            f"目前排序方向：{current}。點一下切換為{other}。"
            "方向套用在左邊「排序」所選的依據上。"
        )

    def _toggle_sort_direction(self, _e=None) -> None:
        page = self.panel.page
        self._sort_desc = not self._sort_desc
        self._refresh_sort_direction()
        self.sort_direction.update()
        self._on_change()
        desc, asc = self._direction_names()
        show_snack(
            page,
            f"排序已改為{desc if self._sort_desc else asc}；清單已依新方向重新載入",
            C.EM,
        )

    def _selection_changed(self, _e=None) -> None:
        current_sort = str(self.sort.value or "default")
        if current_sort != self._last_sort:
            # 換排序依據時回到該依據的自然方向：模組／鍵值由 A 到 Z，日期由新到舊
            self._last_sort = current_sort
            self._sort_desc = current_sort != "default"
        self._refresh_sort_direction()
        if self.time_preset.value == "custom":
            self._time_bounds = None
            self.error_text.visible = False
            self.error_text.value = ""
        else:
            try:
                self._time_bounds = quick_date_bounds(
                    str(self.time_preset.value or "all")
                )
                self.error_text.visible = False
                self.error_text.value = ""
            except ValueError as exc:
                self.error_text.visible = True
                self.error_text.value = str(exc)
        self._on_change()

    def _clear(self, _e=None) -> None:
        """清除已套用的進階條件，並通知條目頁重新載入清單。"""
        if self.set_summary() == 0:
            return
        self.reset()
        self._on_change()

    def _ensure_time_kind(self) -> bool:
        """日期條件需要「時間依據」才會生效；沒選時自動用條目匯入時間。"""
        if str(self.time_kind.value or "none") != "none":
            return False
        if not (self.start_date.value or self.end_date.value):
            return False
        self.time_kind.value = "entry_created"
        return True

    def _custom_changed(self, _e=None) -> None:
        self.time_preset.value = "custom"
        self._ensure_time_kind()
        try:
            self._time_bounds = custom_date_bounds(
                self.start_date.value or "", self.end_date.value or ""
            )
            self.error_text.visible = False
            self.error_text.value = ""
        except ValueError as exc:
            self._time_bounds = None
            self.error_text.visible = True
            self.error_text.value = str(exc)
        self._on_change()

    def reset(self) -> None:
        """Clear all advanced conditions without triggering a database refresh."""
        self.time_kind.value = "none"
        self.time_preset.value = "all"
        self.start_date.value = ""
        self.end_date.value = ""
        self.unknown_policy.value = "include"
        self.activity_action.value = "all"
        self.quality_status.value = "all"
        self.direction.value = "all"
        self.category.value = "all"
        self.brace_word.value = "all"
        self.sort.value = "default"
        self._sort_desc = False
        self._last_sort = "default"
        self._refresh_sort_direction()
        self._time_bounds = None
        self.error_text.value = ""
        self.error_text.visible = False
        self.set_summary()

    def announce_no_data(self, get_db, get_criteria) -> str | None:
        """清單為空時：有日期條件就提示資料實際落在哪段期間（彈出提醒並回傳同一段文字）。"""
        try:
            db = get_db()
            hint = None if db is None else self.no_data_hint(db, get_criteria())
        except (ValueError, sqlite3.Error):
            return None  # 條件本身無效時，清單已另外顯示錯誤
        if hint:
            show_snack(self.panel.page, hint, C.GOLD)
        return hint

    def no_data_hint_text(
        self, page, get_db, get_criteria, refresh: Callable[[], bool]
    ) -> str | None:
        """清單為空時要顯示的日期範圍說明；查詢資料範圍不在畫面執行緒執行。

        沒有日期條件回傳 None；背景查詢中回傳等待提示；查完後呼叫 ``refresh()``
        （回傳 True 表示空清單仍適用並已重畫，這時才彈出提醒）讓畫面再取一次結果。
        背景結果回來時篩選條件已經改了就丟棄。沒有背景排程的頁面（單元測試）同步查詢。
        """
        if not has_background_scheduler(page):
            return self.announce_no_data(get_db, get_criteria)
        try:
            criteria = get_criteria()
        except ValueError:
            return None
        spec = criteria.time
        if spec is None or (spec.start_utc is None and spec.end_utc is None):
            return None
        ready, self._hint_ready = self._hint_ready, None
        if ready is not None and ready[0] == criteria:
            return ready[1]
        if self._hint_pending == criteria:
            return NO_DATA_HINT_BUSY
        db = get_db()
        if db is None:
            return None
        self._hint_ticket += 1
        ticket = self._hint_ticket

        def apply(hint, error) -> None:
            if ticket != self._hint_ticket:
                return  # 又發出了新的查詢
            self._hint_pending = None
            if error is not None:
                if isinstance(error, ValueError | sqlite3.Error):
                    self._hint_ready = (criteria, None)
                    refresh()  # 失敗：撤掉等待提示（不再重查）
                    return
                raise error
            try:
                current = get_criteria()
            except ValueError:
                return
            if current != criteria:
                return  # 查詢期間篩選條件已經改了
            self._hint_ready = (criteria, hint)
            if refresh() and hint:
                show_snack(page, hint, C.GOLD)

        self._hint_pending = criteria
        if not run_read(
            page,
            lambda: self.no_data_hint(db, criteria),
            apply,
            name="Mod 資料庫日期範圍查詢",
            owner="moddb-no-data-hint",
        ):
            self._hint_pending = None
            return None
        return NO_DATA_HINT_BUSY

    def no_data_hint(self, db, criteria) -> str | None:
        """日期範圍查無資料時，說明所選時間依據的資料實際落在哪段期間；沒有日期條件則不提示。"""
        spec = criteria.time
        if spec is None or (spec.start_utc is None and spec.end_utc is None):
            return None
        return self._range_message(*db.time_data_range(criteria))

    def _range_message(self, earliest: str | None, latest: str | None) -> str:
        basis = next(
            (o.text for o in self.time_kind.options if o.key == self.time_kind.value),
            "所選時間依據",
        )
        if earliest is None or latest is None:
            return f"「{basis}」在目前的其他篩選條件下沒有任何時間資料，請改選其他時間依據。"
        return (
            f"所選日期範圍內沒有資料。「{basis}」的資料只落在 "
            f"{format_taipei_time(earliest)[:10]} ～ {format_taipei_time(latest)[:10]}"
            "，請把日期調整到這段期間內。"
        )

    def time_filter(self) -> TimeFilter | None:
        # Invalid custom dates remain an error even if another filter control is
        # changed or the time-kind dropdown is temporarily set to "none".
        if self.time_preset.value == "custom" and self.error_text.visible:
            raise ValueError(self.error_text.value)
        kind = str(self.time_kind.value or "none")
        if self.time_preset.value == "custom":
            bounds = custom_date_bounds(
                self.start_date.value or "", self.end_date.value or ""
            )
        elif self.time_preset.value == "all":
            bounds = None
        else:
            bounds = self._time_bounds
        if self.error_text.visible:
            raise ValueError(self.error_text.value)
        if kind == "none":
            return None
        unknown_policy = (
            str(self.unknown_policy.value or "include")
            if kind == "translation_created"
            else "exclude"
        )
        if (
            bounds is None
            and kind != "manual_activity"
            and not (kind == "translation_created" and unknown_policy != "include")
        ):
            return None
        start, end = bounds if bounds else (None, None)
        return TimeFilter(
            kind=kind,
            start_utc=start,
            end_utc=end,
            unknown_policy=unknown_policy,
            action=(
                str(self.activity_action.value or "all")
                if kind == "manual_activity"
                else "all"
            ),
        )

    def quality_filter(self) -> QualityFilter:
        return QualityFilter(
            status=str(self.quality_status.value or "all"),
            direction=str(self.direction.value or "all"),
            token_category=str(self.category.value or "all"),
        )

    @property
    def has_brace_word(self) -> bool:
        return self.brace_word.value == "has"

    @property
    def sort_by(self) -> str:
        value = str(self.sort.value or "default")
        # 下拉選單被程式直接改值、還沒走 _selection_changed 時，方向用該依據的預設方向
        descending = self._sort_desc if value == self._last_sort else value != "default"
        if value == "default":
            return "default_desc" if descending else "default"
        if not descending:
            return value.replace("_newest", "_oldest")
        return value

    def set_summary(self) -> int:
        count = 0
        try:
            count += int(self.time_filter() is not None)
        except ValueError:
            count += 1
        if self.quality_filter().active:
            count += 1
        if self.has_brace_word:
            count += 1
        if self.sort_by != "default":
            count += 1
        # Flet 的 Button 標籤放在 content，沒有 text 屬性
        if self.panel.visible:
            self.toggle_button.content = "收合進階篩選"
        else:
            self.toggle_button.content = f"進階篩選（{count}）" if count else "進階篩選"
        self.active_text.value = f"已套用 {count} 項進階條件" if count else ""
        self.clear_button.visible = bool(count)
        return count
