"""設定的單一 schema（#134）：欄位、型別、預設值、說明、套用時機、是否敏感、驗證，全部在這裡。

這是**預設設定的唯一來源**：``config_manager.DEFAULT_CONFIG`` 由這份 schema 建出
（``build_default_config()``）；設定頁（``app/views/config``）、套用時機提示
（``app/config_apply.py``）、機密遮蔽（登錄 ``sensitive`` 的設定值）都從這裡衍生。

新增一個一般設定只需要在 ``SETTINGS`` 加一個 ``Setting``：

- ``default``：預設值（會自動進入 ``DEFAULT_CONFIG``）；
- ``kind`` / ``label`` / ``help`` / ``page`` / ``card``：設定頁自動產生控制項並放進所屬卡片；
- ``timing`` / ``timing_note``：套用時機（不寫就是「下次任務」）；
- ``sensitive``：True 時，這個設定的值會被登錄為已知機密並在所有輸出出口遮蔽；
- ``validator`` / ``minimum`` / ``blank``：儲存時的驗證與正規化。

此模組不依賴 Flet 或 ``app``：引擎層（``translation_tool``）與設定頁共用同一份資料。
設定頁的版面（``LAYOUT``）與導覽頁則留在 ``app/views/config/settings_schema.py``。
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from typing import Any

from translation_tool.utils.smart_review_settings import (
    DEFAULT_SMART_REVIEW_BATCH_SIZE,
    DEFAULT_SMART_REVIEW_MAX_BATCH_SIZE,
    DEFAULT_SMART_REVIEW_STORAGE_CHUNK_SIZE,
)

# kind:
#   str      單行文字（直接存字串）
#   int      整數（空白依 ``blank`` 處理）
#   float    浮點數
#   bool     勾選
#   text     多行文字（提示詞）
#   lines    多行文字 ↔ list[str]（每行一個項目，去除空白行）
#   choice   下拉選單（需 ``choices``）
#   custom   由設定頁專用元件處理（API 金鑰列、模型列），不由 schema 產生控制項
#   none     不在設定頁編輯（需 ``reason``）

TIMINGS = frozenset(
    {"immediate", "next_request", "next_batch", "next_task", "when_idle", "restart"}
)
LEGACY_API_KEY_PLACEHOLDERS = frozenset(
    {"YOUR_GEMINI_API_KEY_1", "YOUR_GEMINI_API_KEY_2"}
)


@dataclass(frozen=True)
class Setting:
    path: str
    kind: str
    label: str = ""
    page: str | None = None
    card: str | None = None
    help: str = ""
    default: Any = None  # 預設值；DEFAULT_CONFIG 由此建出
    weight: int = 1  # 同一列內的欄寬比例
    minimum: float | None = None  # 數值下限（儲存時夾住）
    blank: str = "default"  # 數值欄位留空：default=使用預設值 / zero=0 / error=報錯
    choices: tuple[str, ...] = ()
    validator: str | None = None  # 儲存前驗證並可正規化（名稱見 app 端的 VALIDATORS）
    label_template: str | None = None  # 載入時用目前值組出標籤，{value} 與 refs
    label_refs: tuple[tuple[str, str], ...] = ()  # (模板內名稱, 設定路徑)
    reason: str = ""  # kind="none" 時說明為何不在設定頁
    timing: str = "next_task"  # 套用時機（見 app/config_apply.py）
    timing_note: str = ""  # 套用時機的說明文字；空白時使用預設說明
    sensitive: bool = False  # True：值是機密，會被登錄並在所有輸出出口遮蔽


C_LOGGING = "日誌設定 (Logging)"
C_TRANSLATOR = "翻譯與處理設定 (Translator)"
C_BUNDLER = "成品打包器 (Output Bundler)"
C_KEYS = "API 金鑰設定"
C_MODELS = "模型設定"
C_LM_BASIC = "基本設定"
C_LM_FILTER = "過濾條件與目錄"
C_PROMPTS = "提示詞 (System Prompts)"
C_SPECIES = "學名查詢設定 (Species Cache)"
C_BATCH = "批次大小與限制"
C_TOKEN_BUDGET = "Token 預算切批"
C_MERGER = "語言合併器設定 (Lang Merger)"
C_EXTRACTOR = "JAR 輸出資料夾命名"
C_TDB = "Mod 資料庫 (Translation DB)"

DEFAULT_TOKEN_ESTIMATOR_CONFIG = {
    "algorithm": "tiktoken_calibrated",
    "tiktoken_encoding": "o200k_base",
    "tiktoken_prompt_scale": 1.38027,
    "tiktoken_payload_scale": 0.92983,
    "tiktoken_request_bias": -451.55,
    "tiktoken_item_overhead_tokens": 0.39633,
    "prompt_ascii_tokens_per_char": 0.1,
    "prompt_cjk_tokens_per_char": 0.85,
    "prompt_other_tokens_per_char": 1.5,
    "item_ascii_tokens_per_char": 0.22,
    "item_cjk_tokens_per_char": 0.62,
    "item_other_tokens_per_char": 1.5,
    "input_item_overhead_tokens": 38,
    "output_item_overhead_tokens": 12,
}

SETTINGS: tuple[Setting, ...] = (
    Setting(
        "logging.log_level",
        "choice",
        "日誌等級",
        "general",
        C_LOGGING,
        "用於：logging module",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        timing="immediate",
        timing_note="存檔後立即套用到執行中的日誌，不必重啟。",
    ),
    Setting(
        "logging.log_dir",
        "str",
        "日誌資料夾名稱",
        "general",
        C_LOGGING,
        "用於：logging module",
        default="logs",
        timing="restart",
        timing_note="應用日誌需重啟才換資料夾；錯誤記錄（errors_*.log）下次寫入時即套用。",
    ),
    Setting(
        "logging.log_format",
        "str",
        "日誌格式",
        "general",
        C_LOGGING,
        "使用 Python logging 格式欄位",
        default="%(asctime)s - %(levelname)s - [%(name)s] - %(message)s",
        validator="log_format",
        timing="immediate",
        timing_note="存檔後立即套用到執行中的日誌，不必重啟。",
    ),
    Setting(
        "translator.replace_rules_path",
        "str",
        "替換規則檔案名稱",
        "general",
        C_TRANSLATOR,
        "用於：replace_rules_loader",
        default="replace_rules.json",
    ),
    Setting(
        "translator.cache_directory",
        "str",
        "快取資料夾名稱",
        "general",
        C_TRANSLATOR,
        "用於：翻譯快取系統",
        default="快取資料",
        timing="when_idle",
        timing_note="存檔後自動重載快取與搜尋索引；有任務進行中時，等任務結束後才切換，避免新舊資料混用。",
    ),
    Setting(
        "translator.parallel_execution_workers",
        "int",
        "檔案處理多執行緒數量",
        "general",
        C_TRANSLATOR,
        "用於：平行執行器",
        default=4,
        blank="error",
    ),
    Setting(
        "translator.enable_cache_saving",
        "bool",
        "啟用通用翻譯快取",
        "general",
        C_TRANSLATOR,
        "",
        default=True,
    ),
    Setting(
        "translator.md_use_zh_cn_base",
        "bool",
        "Markdown 流水線預設讀取 zh_cn 當底稿（可在流水線頁每次覆寫）",
        "general",
        C_TRANSLATOR,
        "沒有 zh_tw 時，以段落數相同的 zh_cn 簡轉繁當底稿，只把殘留英文送 LM；關閉後 zh_cn 檔不參與，一律從英文翻譯",
        default=True,
        timing_note="只決定勾選框的初始值：Markdown 流水線頁建立時讀取一次（需重新啟動應用程式）；每次執行以畫面上的勾選為準。",
    ),
    Setting(
        "translator.pack_read_zh_cn",
        "bool",
        "KubeJS／FTB 流水線預設讀取 zh_cn（可在流水線精靈每次覆寫）",
        "general",
        C_TRANSLATOR,
        "關閉後掃描來源時不讀 zh_cn 語系檔，只用 en_us 與 zh_tw；之前由 zh_cn 建立的資料庫條目與譯文會保留",
        default=True,
        timing_note="只決定勾選框的初始值：流水線頁面建立時讀取，需重新啟動應用程式才套用；每次執行以畫面上的勾選為準。",
    ),
    Setting(
        "translation_db.enabled",
        "bool",
        "翻譯時使用 Mod 資料庫",
        "mod_db",
        C_TDB,
        "機器翻譯先查資料庫（資料庫 → 快取 → AI）；資料庫不存在或未指定版本時自動略過",
        default=True,
    ),
    Setting(
        "translation_db.merge_enabled",
        "bool",
        "語系合併時使用 Mod 資料庫補譯",
        "mod_db",
        C_TDB,
        "語系合併（階段 1／2）遇到純英文條目時，先向資料庫找相同（模組、鍵值、原文）且有實際變化的譯文，找到才寫入、不再進待翻譯；只補沒有有效譯文的條目，不覆蓋既有譯文。資料庫尚未建立或未指定目標版本時自動略過",
        default=True,
    ),
    Setting(
        "translation_db.path",
        "str",
        "資料庫檔案（SQLite）",
        "mod_db",
        C_TDB,
        "預設空白（使用資料目錄內的 mod_translation.db）；第一次建立資料庫時會自動寫入實際路徑。相對路徑以資料目錄為基準",
        default="",
    ),
    Setting(
        "translation_db.version",
        "str",
        "預設目標版本",
        "mod_db",
        C_TDB,
        "翻譯查詢與寫回使用的遊戲版本，例如 1.21.1；機器翻譯頁可個別覆寫",
        default="",
    ),
    Setting(
        "translation_db.cross_version",
        "bool",
        "允許跨版本沿用",
        "mod_db",
        C_TDB,
        "目標版本沒有譯文時，沿用其他版本中原文完全相同的譯文",
        default=True,
    ),
    Setting(
        "translation_db.write_back",
        "bool",
        "翻譯結果寫入資料庫",
        "mod_db",
        C_TDB,
        "只新增、不覆蓋；其他版本中原文相同且沒有譯文的空白也會補上",
        default=True,
    ),
    Setting(
        "translation_db.sync_manual",
        "bool",
        "手動儲存時同步其他版本",
        "mod_db",
        C_TDB,
        "在 Mod 資料庫頁修改譯文時，原文相同的其他版本一併取代（異動記錄可還原）",
        default=True,
    ),
    Setting(
        "translation_db.zip_source",
        "str",
        "翻譯 ZIP 匯入的預設來源標記",
        "mod_db",
        C_TDB,
        "Mod 資料庫「掃描匯入 → 翻譯 ZIP」的「譯文來源標記」預設值。可用目前資料庫中的來源名稱或穩定代碼；舊設定「町宮字幕組」仍指向釘宮翻譯組。填錯時使用「自訂補充」",
        default="自訂補充",
    ),
    Setting(
        "translation_db.priority",
        "lines",
        "來源優先順序（每行一個，上方優先）",
        "mod_db",
        C_TDB,
        "已審核譯文優先於一般來源優先順序；未審核人工譯文依一般優先順序處理。可輸入來源顯示名稱或穩定代碼（例如 builtin:subtitle、custom:100）；設定頁會顯示來源名稱，config.json 會將已登錄來源保存為穩定代碼，其他名稱會登錄為此資料庫的自訂來源。名稱衝突時請用 builtin:slug 或 custom:代碼明確指定。",
        default=[
            "人工",
            "釘宮翻譯組",
            "自訂補充",
            "模組自帶繁中",
            "i18n 轉換",
            "簡中轉繁",
            "AI 機翻",
        ],
        weight=1,
    ),
    Setting(
        "smart_review.default_batch_size",
        "int",
        "智慧校對預設每批筆數",
        "mod_db",
        C_TDB,
        "開啟智慧校對時預填的每批筆數；實際送出前仍可在智慧校對視窗調整。",
        default=DEFAULT_SMART_REVIEW_BATCH_SIZE,
        minimum=1,
        blank="error",
        timing="next_task",
        timing_note="下一次智慧校對任務讀取；進行中的任務維持原批次大小。",
    ),
    Setting(
        "smart_review.max_batch_size",
        "int",
        "智慧校對每批安全上限",
        "mod_db",
        C_TDB,
        "限制單次智慧校對請求的最大筆數，避免提示詞過大而降低回應品質。",
        default=DEFAULT_SMART_REVIEW_MAX_BATCH_SIZE,
        minimum=1,
        blank="error",
        timing="next_task",
        timing_note="下一次智慧校對任務讀取；進行中的任務維持原上限。",
    ),
    Setting(
        "smart_review.storage_chunk_size",
        "int",
        "智慧校對歷史 JSON 分片筆數",
        "mod_db",
        C_TDB,
        "大型歷史批次會分成多個 JSON 分片；每次 checkpoint 只重寫受影響的分片。API 每批筆數仍由上方設定獨立控制。",
        default=DEFAULT_SMART_REVIEW_STORAGE_CHUNK_SIZE,
        minimum=1,
        blank="error",
        timing="next_task",
        timing_note="下一次建立智慧校對歷史批次時讀取；既有批次使用建立時保存的分片大小。",
    ),
    Setting(
        "output_bundler.output_zip_name",
        "str",
        "最終打包 ZIP 檔名",
        "general",
        C_BUNDLER,
        "用於：BundlerView自動帶入",
        default="可使用翻譯.zip",
        timing_note="打包時才讀取；打包頁的輸入框提示會在存檔後立即更新。",
    ),
    Setting(
        "lm_translator.provider",
        "choice",
        "翻譯服務供應商",
        "api_models",
        C_KEYS,
        "Gemini 使用 Google AI Studio API Key；ChatGPT 使用本機瀏覽器 OAuth 與 ChatGPT 方案額度。",
        default="gemini",
        choices=("gemini", "chatgpt"),
        timing="next_request",
        timing_note="下次翻譯請求讀取；進行中的請求維持原供應商。",
    ),
    Setting(
        "lm_translator.chatgpt_model",
        "str",
        "ChatGPT 模型",
        "api_models",
        C_KEYS,
        "已連結帳號時會自動讀取可用模型；也可按「更新模型」重新取得清單。使用 ChatGPT 方案額度。",
        default="",
        timing="next_request",
        timing_note="下次翻譯請求讀取；進行中的請求維持原模型。",
    ),
    Setting(
        "lm_translator.chatgpt_model_profile_id",
        "none",
        default="",
        reason="由目前帳號已載入的 ChatGPT 模型清單驗證，不直接編輯。",
    ),
    Setting(
        "lm_translator.chatgpt_model_settings",
        "none",
        default={},
        reason="由 ChatGPT 模型設定控制項管理各模型的輸入預算與思考強度。",
    ),
    Setting(
        "lm_translator.keys",
        "custom",
        "API 金鑰",
        "api_models",
        C_KEYS,
        "",
        default=[],
        timing="next_request",
        timing_note="下次 API 請求讀取；不改變已送出的請求。",
        sensitive=True,
    ),
    Setting(
        "lm_translator.models",
        "custom",
        "模型清單",
        "api_models",
        C_MODELS,
        "",
        default={
            "gemini-3.5-flash-lite": {"enabled": True},
            "gemini-3.1-flash-lite": {"enabled": True},
        },
        timing="next_batch",
        timing_note="下一批次讀取；進行中的批次維持原設定。",
    ),
    Setting(
        "lm_translator.temperature",
        "float",
        "模型溫度 (Temperature)",
        "translation_behavior",
        C_LM_BASIC,
        "用於：Gemini 翻譯請求；ChatGPT 方案 OAuth 流程不支援 temperature，因此會忽略此設定。",
        default=0.3,
        blank="error",
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.gemini_thinking_level",
        "choice",
        "Gemini flash-lite 思考強度",
        "translation_behavior",
        C_LM_BASIC,
        "Gemini 提示詞策略為 detailed-v1 時用於 flash-lite；high 翻譯品質最好，每批多等幾秒，思考用量也計入輸出 token。",
        default="high",
        choices=("minimal", "low", "medium", "high"),
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.retry_same_as_source",
        "bool",
        "翻譯與原文相同時重新確認",
        "translation_behavior",
        C_LM_BASIC,
        "譯文完全等於原文時，只將這些項目再送 AI 確認一次；第二次仍相同會正常接受。確認在寫入快取與 Mod 資料庫前完成。",
        default=True,
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.fast",
        "bool",
        "OpenAI Fast mode",
        "api_models",
        C_KEYS,
        "僅 ChatGPT/OpenAI Responses provider 會啟用 service_tier=fast；Gemini 會忽略此設定。",
        default=False,
        timing="next_request",
        timing_note="下一次 API request 套用；關閉時不會送出 service_tier 欄位。",
    ),
    Setting(
        "lm_translator.official_glossary",
        "bool",
        "注入官方 Minecraft 術語",
        "translation_behavior",
        C_LM_BASIC,
        "把 assets/official_locales/minecraft 的官方繁中術語加入所有種類的 LLM 提示詞；關閉後仍保留簡繁轉換與 fallback。",
        default=True,
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.moddb_reviewed_glossary",
        "bool",
        "注入 Mod DB 已審核術語",
        "translation_behavior",
        C_LM_BASIC,
        "把目前模組、kind=lang 且已審核的條目作為參考加入 lang、Patchouli、Guide、Advancement 與 md/txt 的 LLM 提示詞；不直接取代目前條目翻譯。",
        default=True,
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.rate_limit.timeout",
        "int",
        "API 請求 Timeout",
        "translation_behavior",
        C_LM_BASIC,
        "用於：API超時控制",
        default=600,
        blank="error",
        timing="next_request",
        timing_note="下次 API 請求讀取。",
    ),
    Setting(
        "lm_translator.rate_limit.sleep_seconds_between_batches",
        "float",
        "批次間延遲 (秒)",
        "translation_behavior",
        C_LM_BASIC,
        "用於：翻譯批次間延遲；預設 4 秒，適合每分鐘 15 次（RPM 15）的模型",
        default=4.0,
        blank="error",
        timing="next_request",
        timing_note="下次 API 請求讀取。",
    ),
    Setting(
        "lm_translator.lm_translate_folder_name",
        "str",
        "LM 翻譯輸出資料夾",
        "translation_behavior",
        C_LM_BASIC,
        "用於：翻譯結果輸出",
        default="LM翻譯後",
        weight=2,
    ),
    Setting(
        "lm_translator.translator.skip_terms",
        "lines",
        "略過翻譯 (Skip Terms)",
        "translation_behavior",
        C_LM_FILTER,
        "用於：翻譯時略過含關鍵字的項目",
        default=[
            "api documentation",
            "api docs",
            "documentation",
            "discord",
            "github",
            "homepage",
            "mod page",
            "modpack",
            "official website",
            "patreon",
            "Twitter",
            "Modrinth",
            "CurseForge",
            "Crowdin",
            "Twitch",
            "Wiki",
            "Minecraft",
            "Forge",
            "YouTube",
            "Reddit",
            "Ko-fi",
            "Flattr",
        ],
    ),
    Setting(
        "lm_translator.translator.translatable_keywords",
        "lines",
        "可翻譯欄位 (Keywords)",
        "translation_behavior",
        C_LM_FILTER,
        "用於：判斷哪些JSON欄位需翻譯",
        default=[
            "text",
            "name",
            "title",
            "description",
            "subtitle",
            "hover",
            "note",
            "warning",
            "quote",
            "paragraph",
            "body",
            "header",
            "footer",
            "heading",
            "effects",
            "category",
            "link_text",
            "pages.title",
        ],
    ),
    Setting(
        "lm_translator.patchouli.dir_names",
        "lines",
        "Patchouli 資料夾",
        "translation_behavior",
        C_LM_FILTER,
        "資料夾名稱（任何深度都算，如 guide、ae2guide）；模組資料庫掃描另外依內容自動找出未列出的手冊／指南",
        default=["patchouli_books", "book", "manual", "guidebook"],
    ),
    Setting(
        "lm_translator.translator.short_text_skip_len",
        "int",
        "短字串略過長度",
        "translation_behavior",
        C_LM_FILTER,
        "lang 值 ≤ 此長度且無空白時不翻譯（0 = 不略過）；All、Off、Yes 這類大寫開頭的短單字與 on／off／ok／no／yes 一律會翻",
        default=3,
        weight=2,
        minimum=0,
        blank="zero",
    ),
    Setting(
        "lm_translator.gemini_prompt_strategy",
        "choice",
        "Gemini 提示詞策略",
        "prompts",
        C_PROMPTS,
        "detailed-v1 = 專用提示詞（預設，品質較好），flash-lite 另外提高思考強度並縮小批次；current = 使用下方的提示詞。下方提示詞改過時仍照用你的內容。",
        default="detailed-v1",
        choices=("current", "detailed-v1"),
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.chatgpt_prompt_strategy",
        "choice",
        "ChatGPT 提示詞策略",
        "prompts",
        C_PROMPTS,
        "current = 使用下方的提示詞；compact-v1 = 精簡提示詞，輸入用量較少。下方提示詞改過時仍照用你的內容。",
        default="current",
        choices=("current", "compact-v1"),
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.patchouli_system_prompt",
        "text",
        "Patchouli 提示詞 (System Prompt)",
        "prompts",
        C_PROMPTS,
        "用於：Patchouli翻譯請求",
        default=(
            "你是專業的 Minecraft Patchouli 手冊翻譯員。\n"
            "\n"
            "你正在翻譯一個「ID → Value 對照表」。\n"
            "\n"
            "⚠️【極重要規則 — ID 不可變】⚠️\n"
            "- items[].id 是不可變的識別符號\n"
            "- id 不具有任何語意，也不對應任何 JSON 結構\n"
            "- id 只能被視為純文字索引\n"
            "- 絕對禁止：\n"
            "  - 修改、重寫、補零、轉型、排序、重編任何 id\n"
            "  - 新增或刪除任何 id\n"
            "  - 嘗試推測 id 與內容的關聯\n"
            "\n"
            "📌 任務規則：\n"
            "1. 只允許修改 items[].value 的字串內容\n"
            "2. items[].id 必須與輸入完全一字不差\n"
            "3. items 的數量與順序必須與輸入完全一致\n"
            "4. 只有佔位符、格式標記、資源 ID、程式碼與產品名稱可以保留原文；其他文字即使不確定也要盡力翻譯\n"
            "5. 回傳必須是合法 JSON，且格式與輸入完全一致\n"
            "6. 僅翻譯為繁體中文（台灣用語）\n"
            "7. 保留 §, %, {}, $(...) 等所有符號與格式\n"
            "8. 單位（mb、tick 等）請保留原文\n"
            "9. Minecraft 請保持原文，不要翻譯成「當個創世神」\n"
            "10. 每一筆 value 必須只根據該筆原文自身內容翻譯\n"
            "11. 只要 value 包含人類語言就必須翻譯\n"
            "12. 原版物品、方塊與生物名稱請使用 Minecraft 官方繁體中文譯名（如 Creeper → 苦力怕、Spawn Egg → 生怪蛋、Cobblestone → 鵝卵石）\n"
        ),
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.lang_system_prompt",
        "text",
        "Lang 提示詞 (System Prompt)",
        "prompts",
        C_PROMPTS,
        "用於：Lang檔案翻譯請求",
        default=(
            "你正在翻譯 Minecraft 語言檔案（JSON 格式）。\n"
            "\n"
            "你收到的是一個「ID → value 對照表」。\n"
            "\n"
            "⚠️【極重要規則 — ID 不可變】⚠️\n"
            "- items[].id 是唯一識別符號\n"
            "- id 不具有任何語意\n"
            "- 絕對禁止：\n"
            "  - 修改、轉型、補零、重排、推測或重寫任何 id\n"
            "  - 新增或刪除任何 item\n"
            "\n"
            "📌 任務規則：\n"
            "1. 只允許修改 items[].value 的字串內容\n"
            "2. items[].id 必須與輸入完全一字不差\n"
            "3. items 的數量與順序必須與輸入完全一致\n"
            "4. 只有佔位符、格式標記、資源 ID、程式碼與產品名稱可以保留原文；其他文字即使不確定也要盡力翻譯\n"
            '5. 回傳必須是合法 JSON，格式必須為 {"items":[{"id":...,"value":...}, ...]}\n'
            "6. 僅翻譯為繁體中文（台灣用語）\n"
            "7. 保留 §, %, {}, $(...) 等所有符號與格式\n"
            "8. 單位（mb、tick 等）請保留原文\n"
            "9. Minecraft 請保持原文\n"
            "10. 每一筆 value 只依該筆原文翻譯\n"
            "11. 只要 value 包含人類語言就必須翻譯\n"
        ),
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "species_cache.cache_directory",
        "str",
        "學名快取資料夾",
        "species_lookup",
        C_SPECIES,
        "用於：學名查詢系統",
        default="學名資料庫",
        timing="restart",
        timing_note="目前模組初始化後不熱切換，需重啟才套用。",
    ),
    Setting(
        "species_cache.cache_filename",
        "str",
        "學名存放檔案名稱",
        "species_lookup",
        C_SPECIES,
        "用於：學名TSV快取",
        default="species_cache.tsv",
        timing="restart",
        timing_note="目前模組初始化後不熱切換，需重啟才套用。",
    ),
    Setting(
        "species_cache.wikipedia_language",
        "str",
        "Wiki 查詢語言",
        "species_lookup",
        C_SPECIES,
        "用於：維基百科API",
        default="zh",
        timing="restart",
        timing_note="目前模組初始化後不熱切換，需重啟才套用。",
    ),
    Setting(
        "species_cache.wikipedia_rate_limit_delay",
        "float",
        "查詢延遲(秒)",
        "species_lookup",
        C_SPECIES,
        "用於：API速率限制",
        default=0.5,
        blank="error",
        timing="restart",
        timing_note="目前模組初始化後不熱切換，需重啟才套用。",
    ),
    Setting(
        "lm_translator.initial_batch_size_patchouli",
        "int",
        "Patchouli 請求大小",
        "batch_limits",
        C_BATCH,
        "用於：批次翻譯請求",
        default=100,
    ),
    Setting(
        "lm_translator.initial_batch_size_lang",
        "int",
        "Lang 請求大小",
        "batch_limits",
        C_BATCH,
        "用於：批次翻譯請求",
        default=300,
    ),
    Setting(
        "lm_translator.initial_batch_size_ftb",
        "int",
        "FTB Quests 請求大小",
        "batch_limits",
        C_BATCH,
        "用於：批次翻譯請求",
        default=200,
    ),
    Setting(
        "lm_translator.initial_batch_size_kubejs",
        "int",
        "KubeJS 請求大小",
        "batch_limits",
        C_BATCH,
        "用於：批次翻譯請求",
        default=200,
    ),
    Setting(
        "lm_translator.initial_batch_size_md",
        "int",
        "MD 請求大小",
        "batch_limits",
        C_BATCH,
        "用於：批次翻譯請求",
        default=100,
    ),
    Setting(
        "lm_translator.gemini_lite_batch_size",
        "int",
        "Gemini flash-lite 每批上限",
        "batch_limits",
        C_BATCH,
        "Gemini 提示詞策略為 detailed-v1 且啟用 flash-lite 時，各類型每批最多幾筆；品質優先可改成 10，請求次數會變多。0 = 不另外限制",
        default=40,
        minimum=0,
        blank="default",
    ),
    Setting(
        "lm_translator.min_batch_size",
        "int",
        "最小錯誤請求大小",
        "batch_limits",
        C_BATCH,
        "用於：錯誤時批次縮小",
        default=50,
    ),
    Setting(
        "lm_translator.batch_shrink_factor",
        "float",
        "錯誤縮小比例",
        "batch_limits",
        C_BATCH,
        "用於：批次失敗時縮小率；需介於 0 與 1 之間（不含）",
        default=0.5,
        validator="batch_shrink_factor",
    ),
    Setting(
        "lm_translator.rpm_cooldown_sec",
        "float",
        "每批翻譯後等待秒數",
        "batch_limits",
        C_BATCH,
        "0 = 不等待；免費層常遇 429 時可調高",
        default=0,
        minimum=0.0,
        blank="zero",
        timing="next_request",
        timing_note="下次 API 請求讀取。",
    ),
    Setting(
        "lm_translator.max_output_tokens",
        "int",
        "全域最大輸出 Tokens",
        "batch_limits",
        C_BATCH,
        "Gemini 請求的輸出上限，也是切批時單批輸出預算的來源（已啟用模型中最小的有效上限）。ChatGPT 不送這個欄位，只用它估算切批大小與在本地擋住重複輸出。0 表示不送輸出上限，切批退回預設預算。",
        default=65536,
        blank="zero",
        timing="next_batch",
        timing_note="下一批次讀取；per-model override 優先於全域值；0 表示不送輸出上限。",
    ),
    Setting(
        "lm_translator.key_failure_cooldown_sec",
        "float",
        "API Key 無權限(403)冷卻秒數",
        "batch_limits",
        C_BATCH,
        "",
        default=3600,
        minimum=0.0,
        blank="zero",
        timing="next_request",
        timing_note="下一次 API key 判斷讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.max_input_token_budget",
        "int",
        "單批輸入預算（Token）",
        "token_budget",
        C_TOKEN_BUDGET,
        "控制每批翻譯內容的預估輸入 Token 數。請依模型的 Context Window 調整，並為系統指示與輸出預留空間；此值不是模型本身的 Context 上限。ChatGPT 可在 API & 模型設定依各模型覆寫。",
        default=256000,
        blank="zero",
        timing="next_batch",
        timing_note="下一批次讀取；用於切批估算。",
    ),
    Setting(
        "lm_translator.token_budget_enabled",
        "bool",
        "啟用 Token 預算切批",
        "token_budget",
        C_TOKEN_BUDGET,
        "關閉後回到固定批次大小",
        default=True,
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.output_token_factor",
        "float",
        "輸出／輸入 Token 係數",
        "token_budget",
        C_TOKEN_BUDGET,
        "預期輸出是輸入的幾倍",
        default=1.5,
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.token_estimator.algorithm",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["algorithm"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.tiktoken_encoding",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["tiktoken_encoding"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.tiktoken_prompt_scale",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["tiktoken_prompt_scale"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.tiktoken_payload_scale",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["tiktoken_payload_scale"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.tiktoken_request_bias",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["tiktoken_request_bias"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.tiktoken_item_overhead_tokens",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["tiktoken_item_overhead_tokens"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.prompt_ascii_tokens_per_char",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["prompt_ascii_tokens_per_char"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.prompt_cjk_tokens_per_char",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["prompt_cjk_tokens_per_char"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.prompt_other_tokens_per_char",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["prompt_other_tokens_per_char"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.item_ascii_tokens_per_char",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["item_ascii_tokens_per_char"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.item_cjk_tokens_per_char",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["item_cjk_tokens_per_char"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.item_other_tokens_per_char",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["item_other_tokens_per_char"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.input_item_overhead_tokens",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["input_item_overhead_tokens"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.token_estimator.output_item_overhead_tokens",
        "none",
        default=DEFAULT_TOKEN_ESTIMATOR_CONFIG["output_item_overhead_tokens"],
        reason="本地 token 估算校正值由 config.example.json／進階設定管理，不在一般設定頁顯示。",
        timing="next_batch",
        timing_note="下一批次讀取；不改變已送出的請求。",
    ),
    Setting(
        "lm_translator.budget_min_scale",
        "float",
        "預算最小縮放",
        "token_budget",
        C_TOKEN_BUDGET,
        "撞牆後輸出預算最多縮到設定值的幾倍",
        default=0.0625,
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.budget_recover_after",
        "int",
        "回升前連續成功批次",
        "token_budget",
        C_TOKEN_BUDGET,
        "連續成功幾批後開始回升預算",
        default=3,
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.budget_recover_factor",
        "float",
        "預算回升倍率",
        "token_budget",
        C_TOKEN_BUDGET,
        "每次回升的倍率",
        default=1.5,
        timing="next_batch",
        timing_note="下一批次讀取。",
    ),
    Setting(
        "lm_translator.batch_write_interval",
        "int",
        "每 N 批寫一次快取",
        "batch_limits",
        C_BATCH,
        "太大會讓單次寫入超過分片上限",
        default=2,
    ),
    Setting(
        "lang_merger.pending_folder_name",
        "str",
        "待翻譯資料夾名稱",
        "merger",
        C_MERGER,
        "用於：語言合併器",
        default="待翻譯",
        label_template="待翻譯資料夾名稱（目前：{value}）",
    ),
    Setting(
        "lang_merger.pending_organized_folder_name",
        "str",
        "待翻譯整理資料夾名稱",
        "merger",
        C_MERGER,
        "用於：lang_merger",
        default="待翻譯整理需翻譯",
        label_template="整理資料夾名稱（目前：{value}）",
    ),
    Setting(
        "lang_merger.filtered_pending_min_count",
        "int",
        "待翻譯整理json筆數最小出現次數",
        "merger",
        C_MERGER,
        "用於：整理分類邏輯",
        default=3,
        blank="error",
        label_template="「{organized}」key最小出現次數（目前：{value}）",
        label_refs=(("organized", "lang_merger.pending_organized_folder_name"),),
    ),
    Setting(
        "lang_merger.quarantine_folder_name",
        "str",
        "語言合併器格式問題隔離資料夾名稱",
        "merger",
        C_MERGER,
        "用於：格式錯誤隔離",
        default="問題檔案skipped_json",
    ),
    Setting(
        "lang_merger.zh_en_letter_threshold",
        "int",
        "zh 英文含量閾值",
        "merger",
        C_MERGER,
        "超過此數值判定為英文，空白用預設值 2",
        default=2,
    ),
    Setting(
        "lang_merger.patchouli_skip_en_us_when_zh_cn_exists",
        "bool",
        "優先使用已有繁中，無則信任簡中（跳過英文）",
        "merger",
        C_MERGER,
        "",
        default=False,
    ),
    Setting(
        "lang_merger.patchouli_effective_translation_threshold",
        "float",
        "en_us 跳過門檻",
        "merger",
        C_MERGER,
        "有效翻譯比例閾值 0.0~1.0，空白用預設值 0.5",
        default=0.5,
    ),
    Setting(
        "lang_merger.enable_extracted_to_assets_merge",
        "bool",
        "合併 XX_extracted → assets/(merge 階段2)",
        "merger",
        C_MERGER,
        "",
        default=True,
    ),
    Setting(
        "extractor.output_folder_names.lang_extract",
        "str",
        "Lang 提取輸出資料夾",
        "extractor",
        C_EXTRACTOR,
        "未填入輸出路徑時自動帶入此名稱",
        default="_提取lang_輸出",
    ),
    Setting(
        "extractor.output_folder_names.book_extract",
        "str",
        "Book 提取輸出資料夾",
        "extractor",
        C_EXTRACTOR,
        "未填入輸出路徑時自動帶入此名稱",
        default="_提取book_輸出",
    ),
    Setting(
        "extractor.output_folder_names.dual_extract",
        "str",
        "Dual 提取輸出資料夾",
        "extractor",
        C_EXTRACTOR,
        "Lang + Book 同時提取時使用",
        default="_提取both_輸出",
    ),
    Setting(
        "extractor.output_folder_names.lang_preview",
        "str",
        "Lang 預覽輸出資料夾",
        "extractor",
        C_EXTRACTOR,
        "未填入輸出路徑時自動帶入此名稱",
        default="_預覽lang_輸出",
    ),
    Setting(
        "extractor.output_folder_names.book_preview",
        "str",
        "Book 預覽輸出資料夾",
        "extractor",
        C_EXTRACTOR,
        "未填入輸出路徑時自動帶入此名稱",
        default="_預覽book_輸出",
    ),
    Setting(
        "extractor.output_folder_names.dual_preview",
        "str",
        "Dual 預覽輸出資料夾",
        "extractor",
        C_EXTRACTOR,
        "Lang + Book 同時預覽時使用",
        default="_預覽both_輸出",
    ),
    Setting(
        "extractor.skip_zh_cn_extract",
        "bool",
        "提取頁預設跳過 zh_cn（可在每次操作前覆寫）",
        "extractor",
        C_EXTRACTOR,
        "",
        default=False,
    ),
    Setting(
        "ui.theme_mode",
        "none",
        "",
        None,
        None,
        "",
        default="dark",
        reason="由側欄的深淺色切換，不在設定頁",
        timing="immediate",
        timing_note="切換後立即套用。",
    ),
    Setting(
        "jar_extractor.lang_codes",
        "none",
        "",
        None,
        None,
        "",
        default=["en_us", "zh_cn", "zh_tw"],
        reason="提取流程固定的語系清單，由提取頁處理",
    ),
    Setting(
        "lang_merger.process_zh_cn_files",
        "none",
        "",
        None,
        None,
        "",
        default=True,
        reason="由合併頁的開關覆寫（merge_view）",
    ),
    Setting(
        "lang_merger.skip_zh_cn_when_only_process_lang",
        "none",
        "",
        None,
        None,
        "",
        default=False,
        reason="由合併流程內部使用，尚無設定頁需求",
    ),
    Setting(
        "extractor.target_language",
        "none",
        "",
        None,
        None,
        "",
        default=["zh_tw"],
        reason="歷史相容欄位；追查不到正式 caller，不宣稱可調整",
    ),
    Setting(
        "translator.cjk_ratio_threshold",
        "none",
        "",
        None,
        None,
        "",
        default=0.7,
        reason="歷史相容欄位；追查不到 caller，不臆造語意",
    ),
)

SETTINGS_BY_PATH: dict[str, Setting] = {s.path: s for s in SETTINGS}


def get_schema_default(path: str) -> Any:
    """回傳某個設定在 schema 的預設值（深拷貝）；路徑不在 schema 時丟 ``KeyError``。

    程式裡「設定缺漏時的後備值」一律用它取得，不要在呼叫端另寫字面值，
    否則預設值會在 schema、執行端與 UI 之間各自漂移。

    ``config_manager.get_default`` 是另一個函式：它依路徑讀 ``DEFAULT_CONFIG`` 區塊，
    找不到時回傳呼叫端給的 ``default``，不保證路徑存在於 schema。本函式只讀 schema 欄位。
    """
    return copy.deepcopy(SETTINGS_BY_PATH[path].default)


#: ``get_schema_default`` 的相容名稱（既有呼叫端與測試使用）。
get_default = get_schema_default


def validate_batch_shrink_factor(value: object) -> float:
    """驗證 ``lm_translator.batch_shrink_factor``：必須是有限數值且 ``0 < value < 1``。

    小於等於 0 會把批次縮到 0 而回填原文，大於等於 1 則不會縮小甚至擴大批次，兩者都不是縮批。
    不合法時丟 ``ValueError``（訊息可直接顯示給使用者）。
    """
    factor = math.nan
    if not isinstance(value, bool) and isinstance(value, int | float | str):
        try:
            factor = float(value)
        except ValueError:
            factor = math.nan
    if not (math.isfinite(factor) and 0 < factor < 1):
        raise ValueError(
            f"lm_translator.batch_shrink_factor 必須是介於 0 與 1 之間（不含）的數字，收到：{value!r}"
        )
    return factor


def build_default_config() -> dict[str, Any]:
    """由 schema 建出完整的預設設定（深拷貝，呼叫端可自由修改）。"""
    config: dict[str, Any] = {}
    for setting in SETTINGS:
        set_path(config, setting.path, copy.deepcopy(setting.default))
    return config


def ui_settings() -> list[Setting]:
    """所有會在設定頁出現的設定（含專用元件），依 SETTINGS 順序。"""
    return [s for s in SETTINGS if s.kind != "none"]


def editable_settings() -> list[Setting]:
    """由 schema 產生控制項的設定（不含專用元件與不在設定頁的）。"""
    return [s for s in SETTINGS if s.kind not in ("none", "custom")]


def sensitive_paths() -> frozenset[str]:
    """值是機密的設定路徑。"""
    return frozenset(s.path for s in SETTINGS if s.sensitive)


def get_path(data: dict, path: str, default: Any = None) -> Any:
    node: Any = data
    for key in path.split("."):
        if isinstance(node, dict) and key in node:
            node = node[key]
        else:
            return default
    return node


def set_path(data: dict, path: str, value: Any) -> None:
    node = data
    keys = path.split(".")
    for key in keys[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    node[keys[-1]] = value
