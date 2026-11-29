"""app/views/moddb/scan_panel.py：掃描匯入（選版本 → 選匯入來源與路徑 → 掃描 → 結果）。

匯入來源：mods 資料夾只掃 jar；模組包資料夾另外讀 KubeJS／FTB Quests，模組包版本
取自實際找到的根目錄；翻譯 ZIP 匯入已翻譯的 zh_tw。都不會讀所選路徑以外的內容。

掃描在背景執行緒進行（``run_moddb_scan_service``），畫面以輪詢同步進度與日誌，
流程與機器翻譯頁相同。已存在的條目一律跳過（只新增、不覆蓋）。
"""

from __future__ import annotations

import asyncio
import threading

import flet as ft

from app.services_impl.moddb_service import (
    SRC_CUSTOM,
    SRC_I18N,
    SRC_JAR_TW,
    SRC_MANUAL,
    SRC_SUBTITLE,
    ScanOptions,
    current_settings,
    pack_format_hint,
    run_moddb_scan_service,
    version_choices,
)
from app.tasks.operation_registry import launch_page_operation
from app.tasks.task_session import TaskSession, tag_session
from app.ui import design, kit
from app.ui.design import C
from app.ui.poller import PollerHandle
from app.ui.snack import show_snack
from app.ui.status_chip import apply_status_style, make_status_chip, set_chip_status
from app.ui.update_scope import update_regions
from app.views._log import LogView, load_ui_logging_config
from app.views.moddb.formatting import format_count
from app.views.moddb.version_diff_dialog import VersionDiffDialog
from translation_tool.utils.config_manager import load_config
from translation_tool.utils.log_unit import log_info, log_warning

_POLL_INTERVAL_SEC = 0.2
# 翻譯 ZIP 匯入時可選的「譯文來源」標記（預設：自訂補充）
ZIP_SOURCES = (SRC_CUSTOM, SRC_SUBTITLE, SRC_I18N, SRC_JAR_TW, SRC_MANUAL)

JAR_TR_SUB = "以來源「模組自帶繁中」「簡中轉繁」匯入"
RULES_SUB = "與語系合併相同：自帶繁中與簡轉繁後的文字都會套用「替換規則」"
ZIP_JAR_TR_LABEL = "讀取模組自帶 zh_cn"
ZIP_JAR_TR_SUB = (
    "翻譯 ZIP 的 zh_tw 固定逐字匯入；開啟才會一併讀取內附的 zh_cn（簡轉繁後才套規則）"
)
ZIP_RULES_SUB = "只作用在 zh_cn 簡轉繁後的文字；zh_tw 仍逐字匯入、不套用替換規則"
ZIP_RULES_NEEDS_CN_SUB = "需先開啟「讀取模組自帶 zh_cn」才能套用替換規則"
ZIP_CONVERT_NEEDS_CN_SUB = "需先開啟「讀取模組自帶 zh_cn」才有簡中可轉繁"
CONVERT_CN_SUB = "只在沒有繁中時補上，標記為「簡中轉繁」"
JAR_CONVERT_NEEDS_CN_SUB = "需先開啟「讀取模組自帶 zh_tw／zh_cn」才有簡中可轉繁"
JAR_TR_LABEL = "讀取模組自帶 zh_tw／zh_cn"
PACK_ROW_SUB_PACK_MODE = (
    "從所選資料夾（或其下的 overrides 等子資料夾）掃描 kubejs 與 config/ftbquests/quests，"
    "不讀所選資料夾以外的內容；只收靜態可定位文字，不執行 JS，也不把任務檔直接當成 Resource Pack"
)
SCAN_MODES = [
    ("jar", "mods 資料夾（jar）"),
    ("pack", "模組包資料夾"),
    ("zip", "翻譯 ZIP（已翻譯）"),
]
# 各匯入來源的路徑標題、輸入框提示與未選路徑時的狀態文字
MODE_PATH_TEXT = {
    "jar": (
        "mods 資料夾",
        "只掃這個資料夾內的 jar，不讀 KubeJS／FTB Quests",
        "請先選擇 mods 資料夾",
    ),
    "pack": (
        "模組包根目錄",
        "讀取其中的 mods jar、kubejs 與 config/ftbquests；不會讀這個資料夾以外的內容",
        "請先選擇模組包根目錄",
    ),
    "zip": (
        "翻譯 ZIP（檔案或資料夾）",
        "請選擇 ZIP 檔，或放有 ZIP 的資料夾",
        "請先選擇 ZIP 檔或資料夾",
    ),
}
PACK_ROW_SUB_ZIP_MODE = (
    "選擇資料夾時，一併匯入其中 kubejs 與 config/ftbquests/quests 的譯文"
    "（zh_tw 以所選「譯文來源標記」匯入）；單一 ZIP 檔也會讀取其中的這兩個目錄"
)


class ScanPanel(ft.Column):
    """掃描匯入頁籤。"""

    def __init__(
        self,
        page: ft.Page,
        file_picker: ft.FilePicker,
        get_db,
        on_finished=None,
        *,
        defer_initial_refresh: bool = False,
    ):
        super().__init__(expand=True, spacing=12, scroll=ft.ScrollMode.AUTO)
        self._page = page
        self.file_picker = file_picker
        self._get_db = get_db
        self._on_finished = on_finished
        self.session: TaskSession | None = None
        self._running = False
        self._poller = PollerHandle()
        self._versions: list[str] = []
        self._db_versions: set[str] = set()
        self.mode = "jar"
        self._last_scan_version = ""
        self._last_reuse_history_id: int | None = None
        self.refresh_indicator = ft.Text(
            "背景更新版本清單中…", size=12, color=C.MUTED, visible=False
        )

        self._build_version_card()
        self._build_options_card()
        self._build_run_card()
        self.controls = [
            self.refresh_indicator,
            ft.Row(
                [
                    ft.Container(self.version_card, expand=1),
                    ft.Container(self.options_card, expand=1),
                ],
                spacing=12,
                vertical_alignment=ft.CrossAxisAlignment.START,
            ),
            self.run_card,
        ]
        # ModDbView defers this until the scan tab is selected. The overview
        # loader owns the first database connection and must not be preceded by
        # a synchronous open from this hidden panel during page construction.
        if not defer_initial_refresh:
            self.refresh_versions()

    # ------------------------------------------------------------------ 建構
    def _build_version_card(self) -> None:
        self.version_field = kit.text_field(
            "遊戲版本",
            value=current_settings().version,
            on_change=self._on_version_typed,
            expand=True,
        )
        self.version_hint = kit.hint_text("")
        self.version_search = kit.text_field(
            hint="搜尋版本",
            icon=ft.Icons.SEARCH,
            on_change=lambda _e: self._render_versions(),
        )
        self.version_list = ft.ListView(spacing=0, height=170)
        self.version_card = kit.section_card(
            "1　選擇遊戲版本（可輸入自訂版本或從下方清單選擇）",
            ft.Column(
                [
                    self.version_field,
                    self.version_hint,
                    self.version_search,
                    ft.Container(
                        self.version_list,
                        bgcolor=C.PANEL2,
                        border=ft.Border.all(1, C.LINE),
                        border_radius=design.RADIUS_CONTROL,
                    ),
                    kit.hint_text(
                        "與資源包打包頁共用同一份版本清單。這批 jar 全部歸入所選版本；1.12 以前的 .lang 格式不處理。"
                    ),
                ],
                spacing=10,
            ),
            icon=ft.Icons.SELL_OUTLINED,
            tone="dia",
        )

    def _build_options_card(self) -> None:
        self.mode_seg = kit.Segmented(
            SCAN_MODES,
            "jar",
            self._on_mode,
        )
        self.path_label = kit.section_label(MODE_PATH_TEXT["jar"][0])
        self.path_field = kit.text_field(
            hint=MODE_PATH_TEXT["jar"][1],
            icon=ft.Icons.FOLDER_OUTLINED,
            mono=True,
            expand=True,
            path=True,
        )
        self.zip_pick_btn = kit.pick_button(
            ft.Icons.FOLDER_ZIP_OUTLINED, "選擇 ZIP 檔", self._pick_zip
        )
        self.zip_pick_btn.visible = False
        self._source_touched = False
        self.source_dd = kit.dropdown(
            label="譯文來源標記",
            dense=True,
            value=str(SRC_CUSTOM),
            options=[],
            on_select=self._on_source_selected,
        )
        self._refresh_source_options()
        self.source_dd.visible = False
        self.mode_note = kit.hint_text(
            "ZIP 內的 lang／patchouli 的 zh_tw 一律不判讀、不清理、不套規則，直接匯入（包含沒有中文的值）。"
            "ZIP 沒有 en_us 時原文先留空，之後掃描同版本的 jar 會自動補上。"
        )
        self.mode_note.visible = False
        self.clean_row = kit.SwitchRow(
            "判斷並清理英文內容",
            "開：與機器翻譯相同，只匯入需要翻譯的英文（略過技術 ID、過短字串等）；關：所有英文字串逐字匯入",
            True,
        )
        self.nested_row = kit.SwitchRow(
            "掃描內嵌 jar",
            "META-INF/jarjar、META-INF/jars 內的子模組；翻譯 ZIP 則掃描 ZIP 內任何位置的 jar",
            True,
        )
        self._jar_mode_values: dict[kit.SwitchRow, bool] = {}
        self.jar_tr_row = kit.SwitchRow(
            JAR_TR_LABEL, JAR_TR_SUB, True, on_change=self._on_jar_tr_change
        )
        self.reuse_row = kit.SwitchRow(
            "沿用其他版本已審核的相同譯文",
            "匯入後，內容相同（類型、模組、鍵值、原文）且其他版本已審核的譯文會套用到這次新增或有變動的條目；"
            "各版本譯文不一致者只列出，不會處理",
            True,
        )
        self.cn_row = kit.SwitchRow(
            "簡中自動轉繁（OpenCC s2twp）",
            CONVERT_CN_SUB,
            True,
        )
        self.rules_row = kit.SwitchRow("套用替換規則", RULES_SUB, True)
        self.book_row = kit.SwitchRow(
            "包含手冊、指南與進度文字",
            "Patchouli 手冊、Guide 指南、Advancement 進度內文也匯入，供跨版本沿用",
            True,
            divider=False,
        )
        self.pack_row = kit.SwitchRow(
            "包含 KubeJS／FTB Quests", PACK_ROW_SUB_PACK_MODE, True, divider=False
        )
        # mods 資料夾只掃 jar，KubeJS／FTB 改由模組包資料夾或翻譯 ZIP 匯入
        self.pack_row.visible = False
        self.options_card = kit.section_card(
            "2　選擇匯入來源與選項",
            ft.Column(
                [
                    self.mode_seg,
                    self.path_label,
                    ft.Row(
                        [
                            self.path_field,
                            self.zip_pick_btn,
                            kit.pick_button(
                                ft.Icons.FOLDER_OPEN_OUTLINED,
                                "選擇資料夾",
                                self._pick_folder,
                            ),
                        ],
                        spacing=8,
                    ),
                    self.source_dd,
                    self.mode_note,
                    self._build_scan_option_rows(),
                    kit.hint_text(
                        "已存在的條目一律跳過（只新增、不覆蓋）；原文已變動者另存為其他原文，並另外回報。"
                        "先預覽用相同規則統計各項數字，但不寫入。"
                    ),
                ],
                spacing=10,
            ),
            icon=ft.Icons.FOLDER_OPEN,
            tone="gold",
        )

    def _build_scan_option_rows(self) -> ft.Column:
        """建立可切換的掃描選項；新增格式選項集中在這裡維護。"""
        return ft.Column(
            [
                self.clean_row,
                self.nested_row,
                self.jar_tr_row,
                self.reuse_row,
                self.cn_row,
                self.rules_row,
                self.book_row,
                self.pack_row,
            ],
            spacing=0,
        )

    def _build_run_card(self) -> None:
        self.status_chip = make_status_chip("尚未開始")
        apply_status_style(self.status_chip, "neutral")
        self.progress_bar = kit.progress_bar(0, "em", height=8)
        ui_cfg = load_ui_logging_config(load_config)
        self.log_view = LogView(
            page=self._page,
            mode="tail",
            tail_lines=ui_cfg.get("tail_lines", 250),
            height=0,
            expand=False,
        )
        self.log_view.visible = False
        self.start_btn = kit.button(
            "開始掃描", "primary", icon=ft.Icons.PLAY_ARROW, on_click=self.start_clicked
        )
        self.preview_btn = kit.button(
            "先預覽（不寫入）",
            "secondary",
            icon=ft.Icons.VISIBILITY_OUTLINED,
            on_click=lambda e: self.start_clicked(e, dry_run=True),
        )
        self.cancel_btn = kit.button(
            "取消",
            "secondary",
            icon=ft.Icons.STOP,
            on_click=self.cancel_clicked,
            disabled=True,
        )
        # 預覽與實際掃描共用這組卡片；保留說明列讓同一列卡片等高
        cards = [
            kit.stat_card(
                label, "—", icon=icon, tone=tone, expand=1, reserve_delta_space=True
            )
            for label, icon, tone in (
                ("新增條目", ft.Icons.ADD_CIRCLE_OUTLINE, "em"),
                ("補入新來源譯文", ft.Icons.PLAYLIST_ADD, "dia"),
                ("已存在，略過", ft.Icons.SKIP_NEXT, "neutral"),
                ("原文已變動", ft.Icons.COMPARE_ARROWS, "gold"),
                ("沒有語言檔的檔案", ft.Icons.INSERT_DRIVE_FILE_OUTLINED, "neutral"),
                ("失敗（整包未寫入）", ft.Icons.ERROR_OUTLINE, "red"),
            )
        ]
        (
            self.stat_new,
            self.stat_added,
            self.stat_skip,
            self.stat_changed,
            self.stat_nolang,
            self.stat_failed,
        ) = cards
        self.stats_row = ft.Row(cards, spacing=10)
        self.reuse_text = ft.Text("", size=12.5, color=C.MUTED, expand=True)
        self.reuse_btn = kit.button(
            "檢視版本差異",
            "secondary",
            icon=ft.Icons.COMPARE_ARROWS,
            size="sm",
            on_click=self._open_version_diff,
        )
        self.reuse_row_summary = ft.Row(
            [self.reuse_text, self.reuse_btn],
            spacing=10,
            visible=False,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        self.run_card = kit.section_card(
            "3　掃描",
            ft.Column(
                [
                    ft.Row(
                        [
                            self.start_btn,
                            self.preview_btn,
                            self.cancel_btn,
                            self.status_chip,
                        ],
                        spacing=10,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    self.progress_bar,
                    self.log_view,
                    self.stats_row,
                    self.reuse_row_summary,
                ],
                spacing=12,
            ),
            icon=ft.Icons.RADAR,
            tone="em",
        )

    # ------------------------------------------------------------ 譯文來源
    def _on_source_selected(self, _e=None) -> None:
        self._source_touched = True

    def _refresh_source_options(self) -> None:
        """預設值取自 config 的 translation_db.zip_source（沒設定則「自訂補充」），
        每次切到本頁籤重讀；使用者在畫面上手動選過就保留他的選擇。
        """
        # 選項順序跟隨設定的 translation_db.priority（優先序高的在前）
        settings = current_settings()
        allowed = [
            *ZIP_SOURCES,
            *settings.source_catalog.selectable_custom_codes,
        ]  # 自訂來源也能當 ZIP 的來源標記
        order = [c for c in settings.priority if c in allowed]
        order += [c for c in allowed if c not in order]
        kit.set_dropdown_options(
            self.source_dd, [(str(c), settings.source_catalog.label(c)) for c in order]
        )
        if not self._source_touched:
            default = settings.zip_source
            if default not in allowed:
                default = SRC_CUSTOM
            self.source_dd.value = str(default)

    # --------------------------------------------------------------- 版本清單
    def refresh_versions(self) -> None:
        self._refresh_source_options()
        db = self._get_db()
        self._db_versions = set(db.versions()) if db else set()
        self._versions = version_choices(db)
        self._render_versions()
        self._on_version_typed()

    def apply_refresh_snapshot(self, snapshot: dict) -> None:
        """Apply the background-loaded version choices and database markers."""
        self._refresh_source_options()
        self._versions = snapshot.get("versions", [])
        self._db_versions = snapshot.get("database_versions", set())
        self._render_versions()
        self._on_version_typed()
        self.refresh_indicator.value = str(snapshot.get("error") or "")
        self.refresh_indicator.visible = bool(snapshot.get("error"))

    def _render_versions(self) -> None:
        q = (self.version_search.value or "").strip().lower()
        chosen = (self.version_field.value or "").strip()
        in_db = self._db_versions
        rows: list[ft.Control] = []
        for label in self._versions:
            if q and q not in label.lower():
                continue
            rows.append(
                ft.Container(
                    ink=True,
                    on_click=lambda _e, v=label: self._choose_version(v),
                    padding=ft.Padding.symmetric(horizontal=12, vertical=7),
                    bgcolor=C.EM_BG if label == chosen else None,
                    border=ft.Border.only(bottom=ft.BorderSide(1, C.LINE)),
                    content=ft.Row(
                        [
                            ft.Text(
                                label,
                                size=13,
                                color=C.TEXT,
                                weight=ft.FontWeight.W_500
                                if label == chosen
                                else ft.FontWeight.W_400,
                                expand=True,
                            ),
                            *([kit.chip("資料庫已有", "em")] if label in in_db else []),
                            ft.Text(
                                pack_format_hint(label),
                                size=11,
                                color=C.DIM,
                                font_family=design.FONT_MONO,
                            ),
                        ]
                    ),
                )
            )
        self.version_list.controls = rows or [
            kit.hint_text("沒有符合的版本；可直接在上方輸入")
        ]

    def _choose_version(self, label: str) -> None:
        self.version_field.value = label
        self._on_version_typed()
        self._safe_update()

    def _on_version_typed(self, _e=None) -> None:
        version = self.version()
        self.start_btn.content = self._start_label()
        self.version_hint.value = pack_format_hint(version)
        self._render_versions()

    def version(self) -> str:
        return (self.version_field.value or "").strip()

    # ------------------------------------------------------------------ 事件
    def _pick_folder(self, _e) -> None:
        self._page.run_task(self._async_pick_folder)

    def _pick_zip(self, _e) -> None:
        self._page.run_task(self._async_pick_zip)

    async def _async_pick_zip(self) -> None:
        result = await self.file_picker.pick_files(
            dialog_title="選擇翻譯 ZIP",
            allow_multiple=False,
            allowed_extensions=["zip"],
        )
        if result:
            self.path_field.value = result[0].path
            self._safe_update()

    async def _async_pick_folder(self) -> None:
        result = await self.file_picker.get_directory_path()
        if result:
            self.path_field.value = result
            self._safe_update()

    def _on_mode(self, key: str) -> None:
        """切換匯入來源：mods 資料夾（只掃 jar）、模組包資料夾（jar 加 KubeJS／FTB）
        或翻譯 ZIP（已翻譯，zh_tw 直接匯入）。"""
        self.mode = key
        zip_mode = key == "zip"
        label, hint, _missing = MODE_PATH_TEXT[key]
        self.path_label.value = label
        self.path_field.hint_text = hint
        self.zip_pick_btn.visible = zip_mode
        self.source_dd.visible = zip_mode
        self.mode_note.visible = zip_mode
        self._apply_mode_locked_rows(zip_mode)
        self.pack_row.visible = key != "jar"
        self.pack_row.set_sub(
            PACK_ROW_SUB_ZIP_MODE if zip_mode else PACK_ROW_SUB_PACK_MODE
        )
        self.start_btn.content = self._start_label()
        self._safe_update()

    def _apply_mode_locked_rows(self, zip_mode: bool) -> None:
        """翻譯 ZIP 的 zh_tw 固定匯入，開關改管 zh_cn；替換規則只在讀 zh_cn 時可開。

        切回 jar 模式時還原標題、說明與使用者原本的選擇。
        """
        if zip_mode:
            self.jar_tr_row.set_label(ZIP_JAR_TR_LABEL)
            self.jar_tr_row.set_sub(ZIP_JAR_TR_SUB)
            self._refresh_zip_rules_row()
            return
        self.jar_tr_row.set_label(JAR_TR_LABEL)
        self.jar_tr_row.set_sub(JAR_TR_SUB)
        saved = self._jar_mode_values.pop(self.rules_row, None)
        if saved is not None:
            self.rules_row.value = saved
        self.rules_row.set_disabled(False)
        self.rules_row.set_sub(RULES_SUB)
        self._refresh_jar_convert_row()

    def _refresh_zip_rules_row(self) -> None:
        """ZIP 模式：zh_cn 關閉時，簡轉繁與替換規則都鎖成關閉；重新開啟時還原先前的選擇。"""
        has_cn = self.jar_tr_row.value
        for row, on_sub, off_sub in (
            (self.rules_row, ZIP_RULES_SUB, ZIP_RULES_NEEDS_CN_SUB),
            (self.cn_row, CONVERT_CN_SUB, ZIP_CONVERT_NEEDS_CN_SUB),
        ):
            if has_cn:
                saved = self._jar_mode_values.pop(row, None)
                if saved is not None:
                    row.value = saved
                row.set_disabled(False)
                row.set_sub(on_sub)
                continue
            if not row.disabled_state:
                self._jar_mode_values[row] = row.value
            row.value = False
            row.set_disabled(True)
            row.set_sub(off_sub)

    def _refresh_jar_convert_row(self) -> None:
        """mods 模式：沒讀自帶 zh_cn 就沒有簡中可轉繁，簡轉繁鎖成關閉並還原先前選擇。"""
        row = self.cn_row
        if self.jar_tr_row.value:
            saved = self._jar_mode_values.pop(row, None)
            if saved is not None:
                row.value = saved
            row.set_disabled(False)
            row.set_sub(CONVERT_CN_SUB)
            return
        if not row.disabled_state:
            self._jar_mode_values[row] = row.value
        row.value = False
        row.set_disabled(True)
        row.set_sub(JAR_CONVERT_NEEDS_CN_SUB)

    def _on_jar_tr_change(self, _e=None) -> None:
        if self.mode == "zip":
            self._refresh_zip_rules_row()
        else:
            self._refresh_jar_convert_row()
        self._safe_update()

    def _start_label(self) -> str:
        verb = "匯入" if self.mode == "zip" else "掃描"
        version = self.version()
        return f"開始{verb} {version}" if version else f"開始{verb}"

    def build_options(self, *, dry_run: bool = False) -> ScanOptions:
        translated = self.mode == "zip"
        if not dry_run:
            self._last_scan_version = self.version()
        return ScanOptions(
            version=self.version(),
            read_jar_translations=self.jar_tr_row.value,
            convert_cn=self.cn_row.value and self.jar_tr_row.value,
            scan_nested=self.nested_row.value,
            include_patchouli=self.book_row.value,
            apply_rules=self.rules_row.value and self.jar_tr_row.value
            if translated
            else self.rules_row.value,
            dry_run=dry_run,
            clean_english=self.clean_row.value,
            translated=translated,
            translation_source=int(self.source_dd.value or SRC_CUSTOM),
            include_pack_content=self.mode != "jar" and self.pack_row.value,
            reuse_reviewed=bool(self.reuse_row.value),
        )

    def start_clicked(self, _e=None, *, dry_run: bool = False) -> None:
        if self._running:
            show_snack(self._page, "掃描正在執行中", C.GOLD)
            return
        folder = (self.path_field.value or "").strip()
        if not self.version():
            log_warning("Mod 資料庫掃描未開始：尚未選擇或輸入遊戲版本")
            self._set_status("請先選擇或輸入遊戲版本", "red")
            self._safe_update()
            return
        if not folder:
            log_warning("Mod 資料庫掃描未開始：尚未選擇來源路徑")
            self._set_status(MODE_PATH_TEXT[self.mode][2], "red")
            self._safe_update()
            return
        self.session = tag_session(
            TaskSession(), "Mod 資料庫掃描", "moddb", page=self._page
        )
        self._set_status("預覽中" if dry_run else "掃描中", "dia")
        self._set_running(True)
        self.progress_bar.value = 0
        self.log_view.clear()
        self.log_view.height = 0
        self._reset_stats()
        self._safe_update()
        launched = launch_page_operation(
            self._page,
            lambda: run_moddb_scan_service(
                folder, self.build_options(dry_run=dry_run), self.session
            ),
            name="Mod 資料庫掃描",
            owner="moddb-scan",
            task_session=self.session,
            fallback_launcher=lambda target: threading.Thread(
                target=target, daemon=True
            ).start(),
        )
        if not launched:
            self._set_running(False)
            self._set_status("應用程式正在關閉，未啟動掃描", "gold")
            show_snack(self._page, "應用程式正在關閉，無法啟動新任務", C.GOLD)
            self._safe_update()
            return
        self._running = True
        if not self._poller.running:
            self._poller.start(self._page, self._poll)

    def cancel_clicked(self, _e=None) -> None:
        if self.session is None or not self._running:
            return
        self.session.request_cancel()
        log_info("Mod 資料庫掃描：使用者要求取消，等待目前處理中的檔案停止")
        self.cancel_btn.disabled = True
        self._set_status("取消中…", "gold")
        self._safe_update()

    def will_unmount(self) -> None:
        self._poller.stop()

    def resume(self) -> None:
        """重新掛載（換頁後切回來）：任務還在追蹤就接續輪詢，已結束的補上最終狀態與摘要。"""
        if self.session is not None and self._running and not self._poller.running:
            self._poller.start(self._page, self._poll)

    def _abort_polling(self) -> None:
        """輪詢失敗時收尾：恢復按鈕、狀態標明原因，避免畫面卡在「掃描中」。"""
        self._running = False
        self._set_running(False)
        self._set_status("畫面更新失敗，請查看日誌（任務可能已結束）", "red")
        self._safe_update()

    # ------------------------------------------------------------------ 輪詢
    async def _poll(self, alive=lambda: True) -> None:
        while alive() and self._running:
            try:
                self.sync_from_session()
            except Exception as exc:  # noqa: BLE001 - 輪詢失敗不能讓畫面永遠卡在「執行中」
                log_warning(f"掃描輪詢中止：{exc!r}")
                self._abort_polling()
                break
            if alive() and self._running:
                await asyncio.sleep(_POLL_INTERVAL_SEC)

    def sync_from_session(self) -> None:
        session = self.session
        if session is None:
            return
        snap = session.snapshot()
        self.progress_bar.value = float(snap.get("progress", 0) or 0)
        log_entries = snap.get("logs", []) or []
        self.log_view.sync_entries(log_entries, update=False)
        has_logs = bool(log_entries)
        self.log_view.height = 180 if has_logs else 0
        self.log_view.visible = has_logs
        status = (snap.get("status") or "").upper()
        if status in ("DONE", "ERROR"):
            summary = snap.get("summary") or {}
            if status == "ERROR":
                self._set_status("掃描發生錯誤", "red")
            elif getattr(session, "cancel_requested", False):
                self._set_status("已取消", "gold")
            elif summary.get("dry_run"):
                self._set_status("預覽完成", "em")
            else:
                self._set_status("掃描完成", "em")
            self._apply_summary(summary)
            self._running = False
            self._set_running(False)
            if self._on_finished and not summary.get("dry_run"):
                self._on_finished()
            self.refresh_versions()
        self._safe_update()

    def _apply_summary(self, s: dict) -> None:
        """預覽與實際掃描填同一組卡片（後端用相同規則分類）；預覽在說明標示未寫入。"""
        if not s:
            return
        preview = "預覽（未寫入）" if s.get("dry_run") else ""
        found = s.get("items_found") or 0
        self.stat_new.set_value(
            format_count(s.get("new_entries")),
            delta=("預覽・" if preview else "") + f"讀到 {found:,} 項",
        )
        adopted = s.get("adopted") or 0
        self.stat_added.set_value(
            format_count(s.get("added_translations")),
            delta="・".join(
                p
                for p in (preview, f"另補上原文 {adopted:,} 筆" if adopted else "")
                if p
            ),
        )
        self.stat_skip.set_value(format_count(s.get("existing")), delta=preview)
        self.stat_changed.set_value(format_count(s.get("en_changed")), delta=preview)
        self.stat_nolang.set_value(format_count(s.get("jars_without_lang")))
        skipped = s.get("skipped_nested") or 0
        self.stat_failed.set_value(
            format_count(s.get("jars_failed")),
            delta=f"另略過內嵌 jar {skipped:,} 個" if skipped else "",
        )
        self._apply_reuse_summary(s)

    def _apply_reuse_summary(self, s: dict) -> None:
        """顯示匯入後沿用其他版本已審核譯文的結果；有衝突或保留項目時可開啟差異審核。"""
        applied = s.get("reuse_applied") or 0
        conflicts = s.get("reuse_conflicts") or 0
        kept = s.get("reuse_skipped_reviewed") or 0
        changed = s.get("reuse_source_changed") or 0
        blocked = s.get("reuse_quality_blocked") or 0
        mismatch = s.get("format_mismatch") or 0
        by_jar = s.get("reuse_jar_english") or 0
        self._last_reuse_history_id = s.get("reuse_history_id")
        self.reuse_row_summary.visible = bool(
            applied or conflicts or kept or changed or blocked or mismatch
        )
        self.reuse_text.value = (
            f"沿用其他版本已審核譯文 {applied:,} 筆"
            + (f"（其中原文不同但 jar 英文相同 {by_jar:,} 筆）" if by_jar else "")
            + f"・衝突未處理 {conflicts:,} 筆"
            f"・目標已審核而保留 {kept:,} 筆・原文不同待判斷 {changed:,} 筆"
            f"・特殊字元與原文不一致未沿用 {blocked:,} 筆"
            + (
                f"\n本次匯入的譯文中特殊字元與原文不一致 {mismatch:,} 筆（仍已匯入）"
                if mismatch
                else ""
            )
        )

    def _open_version_diff(self, _e=None) -> None:
        version = self._last_scan_version or self.version()
        if self._get_db() is None or not version:
            show_snack(self._page, "目前沒有可用的資料庫版本。", C.GOLD)
            return
        VersionDiffDialog(
            self._page,
            self._get_db,
            version,
            lambda _r: self._on_finished and self._on_finished(),
            last_history_id=self._last_reuse_history_id,
        ).open()

    def _reset_stats(self) -> None:
        for card in (
            self.stat_new,
            self.stat_added,
            self.stat_skip,
            self.stat_changed,
            self.stat_nolang,
            self.stat_failed,
        ):
            card.set_value("—", delta="")
        self.reuse_row_summary.visible = False

    def _set_running(self, running: bool) -> None:
        self.start_btn.disabled = running
        self.preview_btn.disabled = running
        self.cancel_btn.disabled = not running

    def _set_status(self, text: str, tone: str = "neutral") -> None:
        set_chip_status(self.status_chip, text, tone)

    def flush(self) -> None:
        """把這個頁籤的變更送到畫面；頁籤是更新邊界，頁面層級的 update 不會更新它。"""
        update_regions(self)

    def _safe_update(self) -> None:
        self.flush()
