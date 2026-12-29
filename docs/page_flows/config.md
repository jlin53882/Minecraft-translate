# 設定頁（`config`）處理流程

> 入口：`app/views/config_view.py` 的 `ConfigView`。詳細說明見 [`View 架構文件`](../developer-guide/views/CONFIG_VIEW_ARCHITECTURE.md)。

## 職責

- `ConfigView`（`app/views/config_view.py`）是設定頁的外殼：建立左側導覽與右側分類內容、頂部資料庫位置列、底部儲存列，並協調載入、儲存、未儲存變更確認與重新載入。
- 一般設定的控制項與版面由 `app/views/config/settings_schema.py` 宣告，`app/views/config/settings_form.py` 負責把宣告轉成 Flet 控制項。
- 專用元件：模型清單與金鑰列（`ConfigView` 內的 `_models_panel`、`_keys_panel`）、ChatGPT 模型設定（`_build_chatgpt_model_settings_panel`）、ChatGPT 登入面板 `ChatGPTOAuthPanel`（`app/views/config/chatgpt_oauth_panel.py`）。
- 載入、收集、驗證、寫入與重載的流程集中在 `app/views/config/config_actions.py`，磁碟讀寫由 `app/services_impl/config_service.py` 的 `load_config_json` 與 `save_config_json` 提供。

## 主要流程

### 建構與版面

```mermaid
flowchart TD
    A["ConfigView.__init__"] --> B["_init_controls：build_controls 依 editable_settings 建立控制項"]
    B --> C["建立 ChatGPT 模型與金鑰等專用控制項"]
    C --> D["DbLocationBanner，並掛上路徑與優先序檢查 hook"]
    D --> E["_bind_general_change_tracking 綁定變更事件"]
    E --> F["_build_nav_column：依 NAV_PAGES 建立導覽"]
    F --> G["_build_content_area：build_pages 產生各分類容器"]
    G --> H["_build_footer：儲存按鈕與提示文字"]
    H --> I["load_config 載入設定"]
```

導覽點擊由 `_on_nav_click` 處理。若目前有未儲存變更，先呼叫 `confirm_unsaved_changes`；否則直接 `_apply_nav` 切換分類。

### 載入設定

```mermaid
flowchart TD
    A["load_config"] --> B["load_config_transactionally"]
    B --> C["load_config_json 讀取設定"]
    C --> D["load_config_into_view 把值寫入各控制項"]
    D --> E["重新綁定金鑰欄位變更事件，更新資料庫位置列"]
    E --> F{"全部成功？"}
    F -- 是 --> G["提交 _saved_form_state 作為乾淨基準，清除復原旗標"]
    F -- 否 --> H["還原舊基準並標記 _reload_recovery_required"]
    G --> I["refresh_chatgpt_model_controls_after_reload"]
    I --> J{"view 已掛載？"}
    J -- 是 --> K["_ensure_chatgpt_models_loaded（ChatGPTOAuthPanel）"]
```

`did_mount` 在切回設定頁時再次確認資料庫位置（`db_location.safe_refresh`）並嘗試載入 ChatGPT 模型清單。

### 儲存設定

```mermaid
flowchart TD
    A["按「儲存變更」→ save_config_clicked"] --> B{"_reload_recovery_required 或 _reload_before_next_entry？"}
    B -- 是 --> C["_retry_config_reload 只重新載入，不寫檔"]
    B -- 否 --> D["save_config_from_view_with_outcome"]
    D --> E["_collect_validated_config：讀取基底設定並套用控制項值"]
    E --> F{"資料庫路徑變更且有自訂來源需檢查？"}
    F -- 是 --> G["提示檢查來源優先順序，回傳 WRITE_FAILED"]
    F -- 否 --> H["normalize_priority_config、金鑰、模型與 ChatGPT 設定收集"]
    H --> I{"provider 驗證與模型啟用數通過？"}
    I -- 否 --> G
    I -- 是 --> J["validate_output_folder_names、validate_lm_translate_folder_name、validate_config_values"]
    J --> K["_write_config_with_feedback：save_config_json 必須回傳 True"]
    K --> L{"寫入確認成功？"}
    L -- 否 --> G
    L -- 是 --> R["register_configured_sources 登錄新輸入的來源名稱"]
    R --> M["_reload_after_confirmed_write 呼叫 view.load_config"]
    M --> N{"重載成功？"}
    N -- 否 --> O["SAVED_RELOAD_FAILED：要求重新載入"]
    N -- 是 --> P["SAVED_OK：_refresh_registered_extractor_views，更新基準並刷新提示"]
```

`save_config_clicked` 會依結果設定 `_last_save_outcome`，供未儲存確認框判斷下一步。

### 未儲存變更確認

```mermaid
flowchart TD
    A["切換分類或離開頁面"] --> B{"requires_exit_confirmation？"}
    B -- 否 --> C["直接繼續"]
    B -- 是 --> D["confirm_unsaved_changes 顯示 AlertDialog"]
    D --> E{"使用者選擇"}
    E -- 留在此頁 --> F["finish_unsaved_dialog(continue_navigation=False)"]
    E -- 放棄變更 --> G["discard_unsaved_changes → load_config，再繼續導覽"]
    E -- 儲存並繼續 --> H["handle_unsaved_dialog_save 以不顯示 snack 的方式儲存"]
    H --> I{"儲存結果"}
    I -- 成功 --> J["finish_unsaved_dialog 後顯示成功訊息"]
    I -- 重載失敗 --> K["改為復原用按鈕（重試重新載入）"]
    I -- 驗證或寫入失敗 --> L["留在對話框顯示錯誤，變更保留"]
```

關閉對話框時 `finish_unsaved_dialog` 會檢查 `page.pop_dialog()` 回傳的物件是否就是本對話框，不符合就不繼續導覽。外部關閉（dismiss）一律視為留在此頁。

### 變更偵測

- `_bind_change_tracking` 為控制項的 `on_change`、`on_select`、`on_blur` 串接 `_on_form_changed`。
- `_capture_form_state` 收集所有控制項值、金鑰、模型列與 ChatGPT 模型設定，`has_unsaved_changes` 以此與 `_saved_form_state` 比較。
- `_refresh_dirty_state` 依狀態更新底部提示文字與儲存按鈕文字（「儲存變更」、「儲存所有設定」或「重新載入設定」）。

## 背景任務與 UI 更新

設定的讀寫都在 UI 執行緒同步完成。掃描整個資料庫的工作（清除自訂來源、預覽與套用來源優先順序）經 `launch_page_operation` 在背景執行，見下方「狀態與資料」。另一個例外是 `ChatGPTOAuthPanel.ensure_models_loaded`：在帳號已連結但模型清單未驗證時，若頁面提供 `page.run_task`，會排程一次非同步的模型清單載入。

## 狀態與資料

- 持久化資料：`config.json`，由 `save_config_json` 寫入；寫入後以 `load_config_json` 重新讀取作為畫面來源。
- 既存 `config.json` 無法解析時，儲存會被拒絕並提示原因（原檔位元組不變、表單內容保留）；檔案不存在的首次儲存仍會建立檔案。
- 基準狀態：`_saved_form_state`（最近一次成功載入或儲存的表單快照）。
- 復原旗標：`_reload_recovery_required`（寫入成功但畫面重載失敗）、`_reload_before_next_entry`（先前確認過的過期畫面需在進入前重載）、`_reload_exit_acknowledged`（單次允許離開）。
- 對話框狀態：`_unsaved_dialog_open`、`_unsaved_dialog_resolved`、`_unsaved_dialog_continue`。
- 控制項映射：`controls_map` 以設定路徑（例如 `translation_db.path`）為鍵。金鑰與模型列不在此映射中，另有 `key_fields` 與 `models_column`。
- 資料庫位置列 `DbLocationBanner`（`app/views/config/db_location.py`）顯示實際路徑與檔案狀態，路徑與優先序欄位變更時重新檢查。「清除未使用的自訂來源」（`DbLocationBanner._on_prune`）掃描資料庫引用較耗時，經 `launch_page_operation` 在背景執行（`prune_unused_custom_sources_report`），執行期間按鈕停用並顯示忙碌文字；完成後在事件迴圈顯示結果並依路徑是否已儲存還原按鈕，失敗時寫後台日誌並顯示失敗原因。
- 來源優先順序提示 `PriorityApplyNotice`（`app/views/config/priority_apply.py`）在位置列重新整理時以 `priority_state` 比對已儲存的設定與資料庫，順序不同、資料庫的紀錄遺失或無法解讀、或含有未登錄的來源代碼才顯示。「預覽套用後的差異」（`preview_configured_priority`）只讀取；「套用到資料庫」（`apply_configured_priority`）以同一份預覽寫入，預覽後設定、資料庫檔案或資料改變、或會改到受保護條目時不套用並顯示原因。背景工作期間重新整理過，就捨棄結果並要求重新預覽。儲存設定時若資料庫已停止寫入、無法登錄新的來源名稱，設定照常儲存，並提示處理後再儲存一次。
- 程式與資料庫狀態 `AppStatusPanel`（`app/views/config/app_status.py`）在位置列下方，平常只顯示一行摘要（版本、資料庫、歷史封存、保護清單，異常時標示為紅色），按「詳細資料」展開。版本、commit、建置時間、執行來源、程式與資料位置立即顯示；資料庫的寫入限制（和實際寫入前的判定相同，含來源優先序）、結構版本、筆數、來源優先序、歷史封存、保護清單與最近備份由 `database_status` 唯讀查詢。掛上頁面時在背景查一次，結果以檔案編號、時間與大小為鍵快取（同一路徑換成另一個檔案也算變動）；`refresh` 只比對檔案資訊，設定指到別的資料庫才重新查詢，其他變動只提示按「重新檢查」。套用來源優先順序後（`PriorityApplyNotice` 的 `on_applied`）一律重查；查詢期間收到的重查要求在完成後執行，查詢期間設定換了資料庫就捨棄結果改查新的，同一個檔案有變動則照常顯示並提示重新檢查。查詢失敗時記住是哪個資料庫，換了資料庫後自動重查。最近備份只認本程式會建立的動作名稱。讀不到資料庫時各項顯示「無法判定」；保護清單分成未啟用、檔案保護、庫內保護、異常已停止寫入與無法判定。

## 錯誤處理

- 輸出資料夾名稱無效（提取輸出後綴，或「LM 翻譯輸出資料夾」不是單一資料夾名稱，例如路徑、`..`、Windows 保留名稱）：`validate_output_folder_names`／`validate_lm_translate_folder_name` 拋出 `ConfigValidationError`，記錄警告並以錯誤原因提示，不寫入。「LM 翻譯輸出資料夾」留空表示使用預設值 `LM翻譯後`。
- 「錯誤縮小比例」（`lm_translator.batch_shrink_factor`）必須是有限數值且 `0 < 值 < 1`：`_from_control_value` 以 `validate_batch_shrink_factor` 檢查，不合法（0、1 以上、負數、`nan`、`inf`、非數字）時走下方「收集或驗證失敗」流程，不寫入，不會默默擴大批次或縮到 0。
- 其他收集或驗證失敗（例如 `validate_config_values` 拋出錯誤）：`_collect_validated_config` 記錄含堆疊的 log（經 `redact_text` 遮蔽），顯示「設定驗證失敗」提示，不寫入。
- 寫入回傳值不是 `True`，或例外發生：視為無法確認寫入，變更保留在頁面上，提示使用者檢查 `config.json`。
- 寫入成功但重載失敗：結果為 `SAVED_RELOAD_FAILED`，頁面進入復原模式，儲存按鈕改為「重新載入設定」，離開前會再次確認。
- 載入失敗：`load_config_transactionally` 還原舊基準後重新拋出例外，由呼叫端處理。
- 提供者為 `gemini` 時，金鑰會先經 `validate_api_keys_from_ui` 檢查；提供者為 `chatgpt` 且未選擇模型時拒絕儲存，並提示先登入。
- 提供者為 `gemini` 時若沒有任何啟用中的模型，且先前有啟用模型或本次模型設定有變更，拒絕儲存。
