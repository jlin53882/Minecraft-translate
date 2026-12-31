# Mod DB View 架構

`ModDbView`（`app/views/moddb_view.py`）維持資料庫連線與頁籤生命週期；`EntriesPanel`（`app/views/moddb/entries_panel.py`）負責條目篩選、編輯與背景刷新。資料庫查詢與寫入經由 `app/services_impl/moddb_service.py`，核心資料存取由 `translation_tool/translation_db/` 提供。資料清理的重複鍵流程由 `duplicate_cleanup_dialog.py` 負責獨立的預覽／套用／復原更新邊界，不把路徑別名合併邏輯塞回條目面板。

掃描頁的匯入來源分成 mods 資料夾（只掃 jar）、模組包資料夾（jar 加 KubeJS／FTB Quests）
與翻譯 ZIP，三者都只讀所選路徑本身與底下，不往上層找模組包根目錄。KubeJS／FTB Quests 由
`translation_tool.translation_db.pack_sources` 做唯讀、非執行式的靜態擷取，再交給與 jar
相同的 `scan_ingest` 分類；`entry_origin` 保存 pack scope、相對來源路徑、selector、hash
與格式 profile。這個 provenance 層是共用資料契約，不把格式專用的回寫器塞進資料庫 repository。
`resource_pack` 只收可部署的 assets；FTB config 與 KubeJS script 的輸出責任仍由各自 pipeline
維持，未知或動態內容只進 content issue，不產生可誤用的翻譯列。

## 查詢快照與分頁

背景 worker 的唯讀連線使用 `translation_tool/translation_db/read_cache.py` 的有界 JSON
快取，每個消費者取得自己的解碼結果，不共用可變物件。快取鍵包含資料世代、資料庫檔案
身分與 WAL 狀態；寫入交易不讀取或發布共用結果。統計仍可使用資料庫內的世代快取。

一般條目分頁先以篩選、排序所需的最少資料表取得當頁 ID，再載入完整欄位；唯讀分頁的
兩階段查詢位於同一讀取交易，避免中間寫入造成頁面不一致。品質掃描的結果可快取當頁 ID
與總數，完整列仍從相同資料快照取得。快取有容量與筆數上限，不保證第一次查詢或大量批次
工作的固定完成時間；資料變動後須重新計算。

## 更新邊界與回應速度

Flet 的 `update()` 成本與被走訪的控制項數成正比：`page.update()` 會 diff 整棵樹，連頁籤切換、
狀態列刷新都要付出 Mod DB 頁數千個控制項的成本。因此 `ModDbView`、`OverviewPanel`／
`EntriesPanel`／`ScanPanel`／`TranslatePanel`，以及 `EntriesPanel` 的 `filter_card`、`list_view`、
`editor_card`、`history_card` 都用 `app/ui/update_scope.py` 的 `isolate` 標成更新邊界，
由擁有者以 `update_regions` 明確更新；各頁籤提供 `flush()` 把整個頁籤送到畫面，
`EntriesPanel.flush_all` 用於來源不明的變更，熱路徑只更新變動的區塊。新增會改動邊界內控制項的
程式時，必須呼叫對應的更新，否則畫面不會變。

畫面執行緒不碰資料庫的規則：翻頁、選取、輸入影響預覽、儲存／還原／審核與批次機翻範圍計數
都在 worker 執行，結果以請求序號（`_select_ticket`、`ReviewScopeController` 的影響預覽序號、
`ModDbView` 的快照 generation 與請求內容比對）判斷是否過期；沒有背景排程的頁面
（`app/ui/page_post.py` 的 `has_background_scheduler` 為假，例如單元測試）同步執行。
快照世代是否被外部寫入改變，由 worker 讀完後比對（`_mark_snapshot_generation`），
UI 執行緒不在共用連線上查詢，避免與正在寫入的 worker 搶同一把鎖。

模組分工：`entry_row_tile.py`（固定列數的 `EntryTilePool`）、`entry_selection.py`（選取與詳情載入）、
`entry_metadata.py`（`build_entry_metadata`：出處、引用與「另有 N 個原文版本」的其他原文清單）、`entry_variant_actions.py`（`adopt_current_translation`：沒有譯文的其他原文旁「沿用目前譯文」的背景寫入與結果提示）、`entry_writes.py`（`run_write`、儲存、還原與寫入後重整）、`entry_save_result.py`（`apply_save_result`：背景儲存結果的畫面套用，來源優先序資訊由 worker 算好）、`background_read.py`（`run_read`：
審核範圍預覽這類背景唯讀工作）、`review_scope_dialog.py`（`compute_impact`、審核確認與解除審核）、
`operation_summaries.py`（清理、批次取代、批量／單筆審核的預覽與結果文字，以及機翻頁各模式的卡片標題
`translation_kpi_titles`；同一個操作的預覽與結果共用欄位與用語）。批次取代可替換筆數達 `LARGE_REPLACE_THRESHOLD` 時，最後確認附加 `batch_replace_scale_warning` 的寫入時間與背景機翻提醒。

掃描頁的 `ScanPanel._apply_summary` 在預覽與實際掃描填同一組卡片，預覽時在卡片說明標示「預覽（未寫入）」（卡片保留說明列，高度一致）；

品質把關：人工儲存與審核前，譯文與原文的特殊字元不一致時要對同一段文字再按一次才放行（`entry_writes.needs_format_ack`，儲存與審核各自確認；有推定英文原文的條目只認兩個原文都指出的問題，見 `blocking_format_issues`）。清單列的品質狀態為 `source_divergence`（兩個原文的比對結果不同、沒有共同問題）時，`entry_row_tile` 顯示提示圖示，說明未確認格式完全一致、不阻擋儲存；編輯框提示的第一行也說明這點（`format_issue_rendering._pair_notes`）。版本差異審核的逐筆套用在參考譯文格式不一致時同樣要再確認一次（`reference_issues`、`ApplyItem.confirmed_quality`，確認按鈕標籤列出全部原因），「保留目標譯文」遇到格式不一致的目標也要再按一次（`target_issues`）；批次套用與匯入後自動沿用略過這類條目並計入 `quality_blocked`，同文統一的 `SameTextApplyResult.quality_blocked` 同理。掃描摘要另列本次匯入的譯文中格式不一致的筆數（`format_mismatch`，只提示、不改變匯入結果）。
機翻頁的 `TranslatePanel._apply_translation_summary` 同樣處理，第四張卡在兩種情況都是整個範圍仍未翻譯的筆數。

更新範圍的補充規則：

- 對話框（`BulkReviewDialog`、`VersionDiffDialog`、`SameTextReviewDialog`、`CleanupDialog`、`SpeciesCandidateDialog`、`SmartReviewDialog`、
  `RepairReviewer`）開啟前以 `isolate` 標成更新邊界，內容只由 `update_regions(self.dialog)`（智慧校對
  是 `SmartReviewContext.update`，其 `dialog` 由 `SmartReviewDialog` 設定）更新；對話框內不得呼叫
  `page.update()`，否則整頁走訪一次要數十到上百毫秒。`app/ui/dialogs.py` 的縮放處理也逐一更新視窗。
- 條目寫入完成由 `entry_writes.after_data_change` 收尾：背景模式只觸發上層快照（`_refresh_active_panel`
  以 `show_loading` 顯示輕量提示），整個面板由快照套用後的 `flush` 重畫一次，回傳值表示編輯區是否
  由快照重畫。`ModDbView._request_panel_refresh` 先把讀取交給 worker，再重畫載入中提示。
  載入期間 `EntriesPanel.set_data_loading(True)` 停用批次取代、批量審核、版本差異審核與 Smart Review 等依賴
  範圍資料的入口，快照套用後才恢復；按鈕的停用狀態一改變就直接更新這四顆按鈕，不依賴 `FilterFlush`
  的差異比對（篩選卡可能在載入中被搜尋欄等事件整張送出，比對記錄不知道畫面上已是停用）。
- `apply_filter_options` 回傳選項或選值是否改變，並把有變的下拉選單登記到 `FilterFlush`；
  `EntriesPanel.flush_filter_options` 只更新這幾個下拉選單（選項很多的模組選單 diff 成本高，
  整張 `filter_card` 更貴），進階條件摘要、錯誤文字與四個資料操作按鈕（載入中停用）的狀態與上次送出的不同時
  只更新 `filter_actions_row`／錯誤文字；只有 `flush_all`（來源不明的變更）才重畫整張 `filter_card`。
  `flush` 在清單、編輯區與記錄之後才呼叫 `flush_filter_options`。
- 清單：`EntryTilePool.set_rows` 回傳內容有變的列，`EntriesPanel` 只更新這些列（儲存／審核／還原／解除審核
  通常只有一列）；有變的列超過 `MAX_ROW_UPDATES`、或清單進出空狀態時回傳 `None`，改更新整個 `list_view`。
- 寫入完成（`entry_writes.after_data_change`、`entry_save_result.apply_save_result`）先交出背景重載請求，再顯示提示；
  重載會重畫編輯區與影響預覽，所以儲存結果不另外重算影響預覽、也不先重畫編輯區。
- `TranslatePanel` 的範圍變更：`flush_loading` 只更新載入提示與筆數文字、`flush_refresh` 只更新筆數文字與
  有變的下拉選單（`ModDbView._flush_loading`／`_update_panel` 在頁籤已顯示時才走這兩條）；上限欄位逐字輸入只更新
  `count_text`。工作結束後的範圍筆數交給 `_request_scope_refresh`（背景快照），畫面執行緒不查資料庫。
- `SmartReviewDialog` 建構期間 `SmartReviewContext.building` 為真，面板初始化的 `update()` 不做事；「歷史批次」
  分頁切到時才讀取與繪製（開啟視窗不讀歷史），因為歷史卡片很多時整個視窗的 patch 可達 100 KB。
- 沒有畫面變更的事件處理函式（全域按鍵 `KeyboardShortcutHandler.handle_keyboard`、
  `EntriesPanel._on_search_input`）呼叫 `suppress_auto_update`，避免 Flet 在事件後補一次自動更新。
- 畫面執行緒連線上的 `TranslationDB._persist_stat_cache` 以 `busy_timeout = 0` 寫入：其他連線持有
  寫入鎖時直接放棄這次快取寫入，不凍結畫面。

## 學名候選流程

`SpeciesCandidateDialog` 開啟時先顯示呼叫端帶入的預填值，再以維護型背景作業建立模組、類型與目前生效來源選單（`species_scope_options` 與 `species_kind_options`）；任一選擇變更時在背景重算另外兩者，不重新掃描資料庫。切換範圍只清除舊掃描結果，不會自動重新掃描；關閉視窗會丟棄晚到的範圍結果。

條目校對工具列的「審核工具」選單項目「掃描學名」依目前 `version`、`mod_id` 與 `kind` 開啟 `SpeciesCandidateDialog`。對話框分成兩個階段：

1. `scan_species_candidates` 以 `QualityFilter` 的 `species_name`（預設）或 `species_format`（對話框的放寬選項）呼叫 `TranslationDB.list_entries`，由 SQL 預篩加 `is_species_candidate` 判斷取出候選，不逐筆載入整個版本；候選不設上限，對話框用 `kit.Pager` 每頁 `PAGE_SIZE` 筆顯示。`species_name` 要求值符合 `is_potential_species_name` 的格式，且 key 有 `has_species_key_hint` 的提示詞（`SPECIES_KEY_HINTS`）或值含雜交／亞種／變種記號。
2. 使用者按單筆「查詢」或「查詢全部候選」後，背景作業才呼叫 `lookup_species`。批次查詢屬於頁面而不是對話框：`bulk_lookup_for(page)` 回傳頁面共用的 `SpeciesBulkLookup`，它以 `tag_session` 建立的 `TaskSession`（`view_key="moddb"`）和 `launch_page_operation` 執行，可由 `SpeciesBulkLookup.stop` 或頂列任務取消；對話框與 `SpeciesSuggestion` 透過 `add_listener` 以弱參照訂閱 `lookup`／`finished` 事件，「背景執行」（`_run_in_background`）、「開啟條目」與 Esc 關閉只退訂；「關閉」（`_close`）先呼叫 `SpeciesBulkLookup.stop` 再關閉。結果是 `SpeciesLookup`（`found`／`not_found`／`rate_limited`／`error`），回到 UI 執行緒顯示；不會寫入 `entry`、`translation` 或 `effective`。

條目校對的建議區另有「學名」分頁，由 `app/views/moddb/species_suggestion.py` 的 `SpeciesSuggestion` 負責：只讀 `cached_species_lookup`（不連線），查詢時才用 `lookup_species`，結果回到 UI 後經 `EntriesPanel._on_species_changed` 重繪；「套用」呼叫 `EntriesPanel._apply_suggestion` 只更新譯文框。

每個候選列同時提供 `開啟條目`，透過 `EntriesPanel.select` 回到編輯器。掃描與查詢使用 `launch_page_operation`、`CommitPolicy.EPHEMERAL` 與 generation 檢查；視窗關閉或範圍過期時丟棄晚到結果。批次查詢使用 `CancellationPolicy.COOPERATIVE`，每筆查詢前檢查 `_cancel` 事件；`launch_page_operation` 拒絕啟動時由呼叫端還原忙碌狀態。每次只重建完成的那一筆候選列，批次進度由 `_flush` 節流重繪。

## AI 智慧校對候選

Smart Review 的執行分頁與歷史分頁共用 `smart_review_planner.py`：新批次由新到舊讀取**目前版本**的可解析 JSON manifest，直到選取的條目都找到結果（上限 `REUSE_MAX_RUNS` 份），依完整 CAS 快照選擇最新可重用結果；`applied`／`no_change` 僅在快照有效且啟用跳過時重用，`ready` 保留待審查，暫時失敗或未完成的最新結果才可在這個上限內回看較舊有效結果。執行前預覽透過 `include_context=False` 與 `compare_context=False` 只讀取 CAS 欄位，不為每筆候選建立 local context；背景工作會回報目前候選、同版本歷史 JSON 分片與規劃比對階段，且預覽的 `actual_ai_count` 才是批次估算的分子。預覽的重用數量是快速估算，真正執行仍建立完整 context 並依完整 CAS 指紋規劃。原批次續跑由 `prepare_smart_review_resume` 重新核對 SQLite 現況，沿用原 `run_id`；歷史頁先顯示指定 run 的狀態確認視窗，模型和批次大小可輸入覆寫，確認後才把該 run 的完整範圍／原上限同步回執行頁再啟動。晚到的初始範圍查詢不能覆蓋這份快照；執行 log 以資料層重新驗證後的實際數量為準，續跑 ETA 只用本次新增處理量與準備完成後的耗時計算。未變更 CAS 欄位的候選沿用 JSON context，只有快照變動時才重建 context；人工修改造成的失效候選寫入 `attempt_history`，只將可重試的項目排回 `pending`，並把 `quota_exhausted`／`auth_required` 等執行層停止原因與未送出數量保留在 metrics。這些判定同時供唯讀預覽、背景 job 與歷史卡片使用。

批量審核與 Smart Review 的範圍控制項都只顯示真正有未審核候選的選項：批量審核的模組、類型與來源（`bulk_review_scope_options`、`bulk_review_kind_options`）互相縮減，選擇變更時在背景重算，結果依資料世代快取。開啟對話框、切換版本／品質條件時同樣使用維護型背景作業，舊結果以序號驗證，不會覆蓋新條件。查詢結果以序號驗證，舊結果不會覆蓋新條件；範圍變更只更新預填值、來源選單與筆數估算，不能繞過使用者明確按下預覽、掃描或開始按鈕。

`entry_filters.py` 的 `批量審核` 按鈕只建立 `BulkReviewDialog`，並把 EntriesPanel 目前的版本、模組、類型與 effective source 預填進對話框；預填不會自動產生預覽或執行，使用者仍須明確按下預覽與確認。`智慧校對` 按鈕只建立 `SmartReviewDialog`，並把 EntriesPanel 的版本、模組、kind、effective source、未審核狀態與搜尋條件帶入；不把模型流程塞入 `EntriesPanel`。視窗只是外殼，三個分頁各自一個模組：`SmartReviewRunPanel`（範圍設定、進度、統計與 log）、`SmartReviewReviewer`（每頁一筆的逐筆審查）、`SmartReviewBatchReviewer`（分頁勾選與批量處理）、`SmartReviewHistory`（歷史批次）。`SmartReviewContext` 集中保存 UI 世代與資料庫身分（世代值取 `cache_generation_nowait`，不等共用連線的鎖）；執行頁的預估文字只以 `update_regions(estimate_text, plan_preview_text)` 更新，候選計數與歷史規劃的背景查詢帶 `QueryInterrupt`，被新請求取代或視窗隱藏時中斷；審查／歷史分頁的初始資料讀取透過 `run_background` 啟動（審查分頁讀取共用批次摘要前先呼叫兩個面板的 `show_run_loading` 顯示讀取中），逐筆／批量面板內的換頁／換筆則用 `run_inline` 在同一個 UI 事件內完成，兩者都會檢查世代、資料庫身分與呼叫端的 `still_valid`。校對本身由 `SmartReviewJob` 執行（頁面層級單例，`job_for_page`），以 `TaskSession` 登記進度與 log，關閉視窗不會中斷。服務層 `moddb_smart_review_service.py` 重新以資料庫 path、priority 與 config 開啟連線；`translation_tool/translation_db/smart_review.py` 是 facade，實作依職責分在同目錄的 `smart_review_*.py`：候選 snapshot（`smart_review_filters.py`）、typed local context（`smart_review_context.py`）、provider structured output（`smart_review_provider.py`、`smart_review_request.py`、`smart_review_repair.py`）、批次流程（`smart_review_run.py`）、JSON 批次持久化（`smart_review_runs.py`、`smart_review_projection.py`）與 CAS apply（`smart_review_apply.py`）。預覽使用唯讀連線，執行與套用透過 `launch_page_operation` 在背景進行。

`SmartReviewDialog` 的審查內容區使用獨立的寬高設定，且在頁面尺寸變更時沿用同一組設定；逐筆與批量工具列以可收合 `SectionCard` 保留摘要資訊又能讓出檢視空間。開啟審查批次時先載入逐筆模式，只有切換到批量模式才呼叫 `SmartReviewBatchReviewer.load_run`，避免隱藏控制項啟動候選分頁查詢。
智慧校對套用成功後，`open_smart_review` 會先以 `refresh_entry_filter(panel, keep_selection=True)` 重載目前條目頁，再通知 `ModDbView` 外層狀態變更，確保條目列表旁的來源／審核標籤與中央編輯器同步。
條目編輯器在目前生效譯文為 `reviewed` 或相容舊資料的 `legacy_unknown` 時才顯示「解除人工審核」；動作以目前譯文、來源、審核者與狀態作 CAS，只把狀態改回 `unreviewed`，不改譯文或來源，並寫入可由 `revert_update()` 還原的 `review_unmark` history。CAS 失敗時重新載入目前條目，不把舊畫面當成成功。
`SmartReviewRunPanel` 開啟或變更範圍時，會以唯讀 count query 顯示符合範圍的未審核 AI 譯文總數、本次上限與批次數；上限輸入 `0` 代表不限，每批筆數仍必須大於 `0`。歷史規劃預覽會捕捉完整範圍、開關、model 與資料庫查詢世代，晚到的舊結果不得覆蓋新預估；模型切換也明確失效並重算預覽。預覽第二行與計畫摘要共用同一個 `actual_ai_count`，再以使用者填入的 batch size 計算批次，避免同時顯示兩個不同口徑的數字。預覽的背景查詢只建立無 context 的候選快照，並以階段訊息回報長時間 JSON 讀取；預覽結果是可重用數量估算，真正執行仍建立完整 context 並依完整 CAS 指紋規劃。plan 的 `actual_ai_count` 語義是 unique candidate 已進入 provider request 邊界，真正的 network attempt 另由 `network_attempts` 診斷指標表示。機翻、既有譯文修復與 Smart Review 都透過 `translation_tool/core/common_batch_executor.py` 的共用批次生命週期回報安全結構化事件；各自的 candidate、prompt、provider retry、validation、CAS／快取／JSON 寫入仍由專屬策略保留。Smart Review 事件分別記錄 batch start、外層 attempt、provider API、底層 network attempt、HTTP／timeout／connection 錯誤分類、Retry-After、配額等待、retry backoff、回應解析與 JSON 寫入耗時；重試等待期間仍透過 `TaskSession` 更新 UI，不把 retry backoff 混入配額等待。完成時再寫入 selection／planning／prompt／API／配額／retry／解析／驗證／寫入／total 的 monotonic timing、valid／invalid／needs_context／no_change／suggest_revision 與 validation error 分布。事件不得包含 API key、完整 prompt、完整 response 或錯誤原文。事件欄位由 `translation_tool/core/batch_events.py` 的 `BATCH_EVENT_SCHEMA_VERSION` 版本化 schema 定義：core 只輸出 canonical 欄位（耗時一律是毫秒 `*_ms`，嘗試序號是 `attempt`，批次序號是 `batch_index`），耗時累加統一經過 `BatchTiming.add()`；舊版 `*_seconds`、`smart_review_attempt` 等欄位只由 `to_legacy_event()` 在進度回呼與持久化 metrics 的輸出邊界補上。事件的中文日誌只由 `format_batch_event()` 產生，`smart_review_job.py` 透過 service 層呼叫它，讀到舊歷史事件時會先 `canonicalize_event()`。

### Mod DB 資料變更與 resident UI 狀態

所有會提交 Mod DB 寫入的面板完成回呼，都必須通知 `ModDbView._on_database_changed`（EntriesPanel 仍保留 `_on_entries_changed` 相容轉接）。這個共通入口會遞增資料世代、使 overview／entries／scan／translate 的快照與 pending 結果失效，刷新目前頁籤，並把隱藏頁籤留在待刷新狀態。EntriesPanel 在寫入後的 row 重載不能取代這個入口，因為模組／來源選項、分頁、總覽 KPI 與其他已掛載頁籤可能仍是 resident snapshot。

EntriesPanel 的編輯器另有獨立的 resident 草稿契約：`EditorDraftStore.remember()` 以條目身分（類型、版本、模組、鍵；編號會重複使用，不能當鍵）保存編輯框相對於目前資料庫值的差異，並記下輸入時的原文；原文換掉後草稿仍保留，但 `take_source_warning` 讓第一次儲存只提醒、不寫入；`apply_refresh_snapshot` 在替換清單與詳情前先呼叫它，`_show_editor` 再以草稿優先於資料庫快照。完整刷新仍可更新清單、篩選選項、審核標籤與統計，但不會覆蓋未儲存輸入。資料庫身分改變時，先清除草稿並重置選取條目、詳情與編輯框，再套用新資料庫的清單或背景快照，避免相同條目 id 把舊資料庫草稿帶入新資料庫。儲存回呼只有在編輯框仍等於剛寫入的原始文字時才清除，儲存完成後繼續輸入則保留並標示尚未儲存。草稿儲存元件位於 `app/views/moddb/editor_drafts.py`，讓 resident state 的規則可獨立維護與測試。

資料庫身分 transition 的共通 owner 是 `EntriesPanel._sync_database_identity`，實際清理由 `editor_drafts.reset_editor_for_database_change` 集中處理。身分改變包含從未知身分恢復為實際資料庫；除了人工草稿、選取與詳情，也必須使機翻 `entry_ids`、`drafts`、`_flagged_batch` 與審查預覽失效，不能只清理編輯框。`ModDbView._validate_entries_snapshot` 是 Entries 快照的套用邊界：完整與 filter-only 背景快照都必須同時符合請求身分、快照身分、目前 panel 身分與 `db_generation`；身分不符時清除舊 scope 並重新載入資料庫，資料代次不符時丟棄快照並重新查詢。過期快照不可把舊資料庫的 source scope、清單或批次條件套用到新資料庫。

`BulkReviewDialog` 是另一個 resident scope：它只顯示仍有未審核候選的模組／來源。批量審查或還原成功後，除了呼叫外層完成回呼，也必須重新啟動 `_start_scope_options_load`；否則資料庫已正確提交，但對話框下拉會保留舊 scope，直到使用者再次切換條件。資料清理／還原完成回呼同樣不可只呼叫 `OverviewPanel.refresh`，必須走上述共通入口。
`SmartReviewReviewer` 依候選狀態分兩條套用路徑：`ready` 走 `apply_smart_review_candidate`；`SMART_REVIEW_MANUAL_EDIT_STATUSES` 內的狀態（已套用、已保留原譯文、需補 context、不用改、無效、格式不符、已過期）走 `apply_smart_review_manual_edit`，載入時先以 `realign_smart_review_candidate` 對齊快照，並由 `is_manual_edit_row`、`initial_draft_text`、`manual_edit_hint` 決定草稿起點與提示。人工編輯路徑的 CAS 比對對齊後的快照，快照改變（含英文原文）只回傳 `changed`、不把候選降成 `stale`；CAS 先於格式檢查，格式檢查使用交易內的最新原文。兩條路徑寫入前都經過 `suggestion_rejection`：格式一律檢查，沒有改過的 AI 建議另外檢查數字與方向。SQLite 寫入後批次 JSON 回寫失敗時回傳 `state_sync_failed`，`_after_action` 仍重載條目頁並顯示專屬訊息，後續由 `reconcile_applied` 補回狀態。

`SmartReviewBatchReviewer` 使用 `kit.Pager` 每頁 25 筆，選取以 `run_id` 與候選 `ordinal` 保留，因此可跨頁勾選；「全選全部可套用」會在背景載入目前篩選的完整候選並只選取格式診斷通過的 `ready` 項目；「全選全部可覆蓋」則載入所有 stale 候選，只選取有草稿且格式診斷通過者。批量套用、保留原譯文與覆蓋已過期都先開確認視窗，再由 `apply_moddb_smart_review_batch_from_path` 以部分成功策略逐筆執行；前兩者呼叫原有 CAS 動作，覆蓋動作先以 `realign_smart_review_candidate` 更新 JSON 的 `current_zh_tw` 及其他快照欄位，再呼叫 `apply_smart_review_manual_edit` 以新快照做 CAS。資料庫在對齊後再次變更、已有人工審核列或格式不符時不覆蓋；每筆結果分為成功、stale／不適用、格式問題或錯誤，使用者可看到進度、取消後續項目與最終摘要。批量模式仍不會自動處理 `needs_context`、`no_change`、`invalid` 或其他人工編輯狀態。

候選卡同時顯示 AI reason 與問題類型；首次載入、重新整理與批量操作後才取回 run breakdown，單純換頁只查詢當頁，避免重複做整批統計。

批量審查的 `kit.Pager` 換頁與狀態篩選在 UI 事件內同步查詢當頁，不排入 `run_background`，所以頁碼、選取狀態和卡片內容會同一次回呼更新；「全選全部可套用／可覆蓋」這類需要讀取完整範圍的動作仍保留背景執行。

審查分頁依職責分成幾個模組，`SmartReviewReviewer` 只負責 Flet 控制項與事件串接：`SmartReviewReviewerState`（`smart_review_reviewer_state.py`）保存批次、篩選、頁碼、選取候選、草稿與請求序號，每次發出會改寫畫面的讀取就以 `begin_request` 登記序號，回呼以 `is_current` 判斷是否已過期，過期結果丟棄；使用者換筆／篩選時由 `run_inline` 在事件內呼叫 `SmartReviewCandidateLoader.read_position`，只有鄰近候選的預載才在背景執行；`SmartReviewCandidateLoader` 以同一個 `moddb_smart_review_read_session` 唯讀連線完成批次資訊、統計、目前位置與前後各一筆的讀取，並以 `remember`／`take`／`invalidate` 管理預載快取（套用、保留、存草稿、換批次、換篩選或資料庫內容改變時失效；需要 `realign` 的人工編輯候選不預載）；`SmartReviewEvidencePresenter`（`smart_review_evidence.py`）把本地證據與草稿格式診斷轉成文字，並提供依狀態決定的 `not_applicable_reason`、`manual_edit_hint`、`initial_draft_text`；`SmartReviewActionService`（`smart_review_actions.py`）呼叫 service 儲存草稿、套用或保留原譯文，並把結果整理成 `ActionOutcome`（提示訊息、顏色、是否重載條目頁）。批量模式由 `SmartReviewBatchReviewer`（`smart_review_batch_reviewer.py`）持有分頁與跨頁選取狀態，使用同一個唯讀 session 載入候選（載入、選取全部皆為單次查詢，以 `_show_load_busy`／`_hide_load_busy` 顯示不確定進度條，與批量寫入的確定進度共用 `progress_bar`）；批量寫入由 `apply_moddb_smart_review_batch_from_path` 封裝，使用既有 `TranslationDB` CAS 與歷史／projection 規則，UI 不直接逐筆碰資料庫。
候選選取由 `_dedupe_same_text_rows` 依（版本、模組、種類、英文、目前譯文、來源、審核狀態）去重，被略過的條目 id 存在候選的 `twin_entry_ids`，套用時由 `_apply_smart_review_twins` 於同一交易內只對這些條目（且上述狀態與來源語系仍相同、語系可確認者）一併寫入，其餘維持原樣並寫入 log；UI 只看到代表條目。
背景結果排回畫面執行緒統一用 `app/ui/page_post.py` 的 `post_to_ui`：頁面已卸載或排程失敗時結果回呼不會執行，呼叫端以 `on_failure` 回收純背景執行中旗標（批量審核與清理對話框的 busy state、學名對話框的掃描與單筆查詢狀態、`SpeciesSuggestion._running`、`SpeciesBulkLookup.running`、`EntriesPanel._save_running`）。這些 recovery callback 可能在 worker thread 執行，不直接觸碰 Flet controls；頁面重新掛載時由目前狀態重新同步控制項，進度通知失敗不回收。批量審核的範圍選單載入屬於維護工作，排程失敗只回收自己的 `_scope_loading`，不可清掉之後才開始的批量審核 busy state。批量審核與清理對話框另以關閉世代丟棄晚到結果，避免已關閉視窗被背景工作改寫。

`CleanupDialog` 與 `DuplicateCleanupDialog` 的長時間操作用分階段的確定進度而非不定長度進度條：`_progress_reporter` 建立 `throttled_progress`（`progress_reporter.py`，同一階段內最多每 0.1 秒一次，階段開始、結束與換階段必報）包裝的 `progress` 交給服務層，背景呼叫時只經 `_post` 排回畫面；`_show_progress` 以 `_op_token`（每次進入忙碌狀態加一）、`_closed` 與 `_busy` 丟棄過期、已結束或已關閉的回報，再由 `progress_value`／`progress_text` 更新進度條（目前階段 0～100%，不倒退）與「第 n／N 階段：階段名稱 已處理 / 總數 筆」。核心的階段管理在 `OperationProgress`（回報 `PhaseProgress`），階段數固定、略過的階段（如快取命中）不顯示，寫入路徑在交易內回報但 callback 不碰畫面。

頁籤背景快照（`panel_refresh.py` 的 `load_panel_snapshot`、`load_entries_filter_snapshot`）透過 service 的 `moddb_read_snapshot` 取得 worker 專用唯讀連線與單一讀取交易，離開時一律 rollback 並關閉；資料世代由 `database_data_generation` 讀取，內容包含 `data_gen` 與外部 SQLite 寫入序號，view 不碰連線內部，也不可直接呼叫 `_data_gen()`。因此另一個連線完成寫入時，篩選結果與清單快照會被判定為過期並重新載入。批次取代對話框、規則頁與圖示預覽頁各自維護的分頁（前後頁、跳頁輸入）與 `kit.Pager` 的頁碼按鈕語意不同，維持各自實作並由行為測試固定。

`EntriesPanel` 的換頁與篩選透過 `ModDbView._on_entries_filter_changed` 發出背景快照：只換頁時 `page_only` 為真，worker 走 `load_entries_filter_snapshot` 且不重算下拉選項；篩選條件改變時才重算選項（`filter_options_ready`）。`apply_filter_options` 回傳選項或選值是否改變，沒有改變就不登記到 `FilterFlush`，篩選列因此不會因存檔、還原或翻頁而重畫。沒有父層快照 worker 的 standalone 面板與同步 fallback 頁面，由 `entry_filters.load_filter_options_sync` 在呼叫端執行緒用同一個 scope 重算選項後交給 `apply_filter_options`；換遊戲版本時由 `load_mod_and_kind_options_sync` 重載模組與類型下拉選項。面板只決定何時重載。

只有篩選條件改變（搜尋、狀態、來源、審核狀態、智慧校對狀態、進階條件）時，`refresh_entry_filter(defer_options=True)` 讓 worker 只讀清單與總筆數（第一段，`options_deferred`）；`ModDbView._continue_filter_options` 在清單套用後把第二段交給 `FilterOptionsLoader`（`app/views/moddb/filter_options_loader.py`），它在 worker 呼叫 `panel_refresh.load_entries_options_snapshot`，結果回到畫面執行緒後由 `ModDbView._apply_entries_options` 檢查資料世代與目前條件，才經 `EntriesPanel.apply_options_snapshot` 套用並以 `flush_filter_options` 只重畫篩選列。解析後的版本／模組／類型／來源和請求不同（`scope_changed`）時改走完整重載。載入器同一時間只跑一個查詢、只保留最新 payload，並先等條件穩定（`SETTLE_SECONDS`，等待期間被新請求取代就不查）。

條目查詢的 worker 連線由 `moddb_read_snapshot(interrupt=QueryInterrupt())` 開啟：較新的請求到來時 `_request_panel_refresh` 對進行中的查詢呼叫 `cancel()`（SQLite `interrupt` 加上 `cancel_scope` 讓平行掃描的各區間停下），worker 回報 `cancelled`，`_reload_after_cancel` 以目前條件重新載入；被中斷的結果從不顯示。

`SmartReviewDialog` 切換到「審查」時只在目前批次尚未載入時啟動 `SmartReviewReviewer.load_run` 或 `SmartReviewBatchReviewer.load_run`；兩者的資料庫讀取都透過 `SmartReviewContext.run_background`，分頁本身先立即顯示載入狀態。`SmartReviewHistory.refresh` 的批次清單與「載入更多」也透過 `run_background`，以 request sequence、資料庫身分與視窗世代丟棄晚到結果；因此切換分頁不會被歷史 JSON／SQLite 讀取卡住，也不會用舊清單覆蓋新請求。

審查中的批次與 `SmartReviewJob` 正在執行的批次相同時，`SmartReviewDialog._update_review_sync` 以 `PollerHandle` 啟動 `_poll_review`；進入審查分頁、`open_review` 與開啟視窗時重新判斷，離開審查分頁與 `_teardown` 停止。輪詢只在任務進度簽章（`_job_progress_signature`）改變時呼叫 `sync_review_panels`，由各面板的 `refresh` 在 UI 事件內同步重讀（大型批次的整批重讀約為毫秒級，因為歷史儲存保有彙總資訊）；每個面板各自記錄最後同步的簽章（`_review_synced`），沒變就不重讀。`SmartReviewReviewer.can_auto_sync` 與 `SmartReviewBatchReviewer.can_auto_sync` 讓使用者正在操作的面板（草稿未儲存、已選取候選、動作或讀取進行中）略過這一輪，不會被自動刷新洗掉。`SmartReviewBatchReviewer` 的 `on_refresh` 在使用者按「重新整理」後通知對話框，由 `_refresh_opposite_review` 讓逐筆面板一起重讀。

智慧校對有四個語意不同的狀態層，標籤各自維護、不互相硬併：（1）候選層級 `SmartReviewStatus`，條目列標記 `MARK_STYLES` 與審查頁 `FILTERS` 各自顯示文字，`tests/test_smart_review_status_contract.py` 要求兩者加上明確的「不標記／不可篩選」清單後涵蓋全部成員；（2）執行批次層級 `SmartReviewRunStatus`（`smart_review_run_status.py`），`run_status_label` 與 `run_status_color` 是執行頁、歷史頁與背景任務提示共用的單一來源，已取消與部分完成同為 gold；（3）批量審查單筆結果 `BatchOutcome`（`smart_review_batch_outcome.py`），`summarize_outcomes` 把每筆結果恰好歸入套用、保留、略過、失敗其中一組，未知字面值計入略過，所以「完成 N / M」恆等於分類加總；（4）條目生效審核狀態 `REVIEW_STATUS_LABELS`（未審核、人工已審核；歷史狀態 `legacy_unknown` 與人工已審核同標籤），與前三層無關。

條目列的智慧校對狀態標籤由 `smart_review_marks.py` 的 `smart_review_mark_chip` 繪製，資料來自 `TranslationDB.smart_review_marks`（`SmartReviewHistoryStore.latest_run_marks` 只完整解析最近一份可解析的批次檔，其餘批次只讀檔頭開始時間，並以檔案修改時間與大小快取；結構損壞的批次略過）；`panel_refresh.py` 的背景快照與 `EntriesPanel._load_list` 都會帶入 `smart_review_marks`，`entry_row_tile.py` 與詳情區的 `smart_chip` 只負責顯示。篩選則由 `entry_filters.py` 的 `smart_review_filter` 下拉（選項定義在 `smart_review_marks.py` 的 `SMART_REVIEW_FILTER_OPTIONS`）寫入 `EntryFilter.smart_review`；`TranslationDB._filter_sql` 以 `smart_review_entry_ids` 取得最近批次中符合狀態群組（`SMART_REVIEW_FILTER_GROUPS`）的條目 id，用 `json_each` 子查詢限制清單，所以清單、筆數、分頁與模組選項使用同一組條件。
智慧校對批次與候選不寫入翻譯 SQLite，而是放在資料庫同目錄的 `<資料庫檔名>.smart_review`：小批次使用 `<run_id>.json`，大型批次使用 `<run_id>.json` manifest 與 `<run_id>.chunks/*.json` 候選分片；checkpoint 只原子替換受影響分片，既有單檔 JSON 仍可讀取。套用候選時仍只在 SQLite 交易內寫入翻譯與正式 history audit。既有 SQLite 智慧校對批次保留讀取與審查相容性。

local context 的 evidence id 必須可回到資料庫 row 或 bundled official locale；同 key reviewed reference 要比對相同 kind／mod／key／英文原文，same-module reviewed lang glossary 可供 Patchouli、Guide、Advancement 使用，衝突資料帶限制與低信心標記。`smart_review_response_schema` 要求每筆具體 `reason` 且禁止外部 URL；`smart_review_candidate` 儲存 response reason、evidence、draft 與 snapshot。

候選與原有 `translation`／`effective` 解耦，批次 JSON 保存 effective 及 manual 快照。`apply_smart_review_candidate` 與 `save_smart_review_draft` 仍重新比對條目身份、原文、effective source/value/review/revision、manual row 與格式；任何差異都標成 `stale` 或拒絕草稿，不覆蓋目前資料；既有已審核 manual row 不能被智慧校對重設為未審核。套用只寫 `SRC_MANUAL` 的未審核列和 `smart_review_apply` history；`revert()` 與 `entry_activity` 已納入此 action。`保留原譯文` 只把候選標成 `rejected`，不觸碰翻譯與快取。

run 狀態會持久化為 `completed`、`partial`、`cancelled` 或 `failed`；請求失敗候選為 `request_failed`，尚未送出的取消候選為 `cancelled`，回應驗證失敗才是 `invalid`。UI 以 `Pager` 每頁最多 50 筆，顯示 reason／evidence／canonical format diagnostics，並允許人工編修、儲存 draft、套用、拒絕、上一筆／下一筆、輸入筆次跳轉與輸入 run id 重新開啟。審查導覽會沿用目前篩選的總筆數，只取得目標候選；載入期間會停用位置輸入與導覽按鈕，避免快速連點排入並行查詢。

候選列的狀態文字與按鈕必須分開放：帶 `expand` 的文字放進 `wrap=True` 的 `Row` 時 Flutter 無法排版，畫面會出現灰色圖塊。

## 格式診斷與進階篩選

View 不自行判斷格式，一律透過 `app/services_impl/moddb_format_diff_service` 取得 `analyze_format_diagnostics` 的 `FormatDiagnosticsResult`（使用者：`FormatDiffReview`、`FormatDiffViewer`、`RepairReviewer`、`EntriesPanel` 共用）。表格列由 `format_diff_review` 的診斷列與 `extra_guide_issues` 列組成，高亮、標籤與色調共用 `format_issue_rendering`；新增種類只需在診斷層登記策略，不需要在 view 加分支。

格式碼語意與 reset 政策見 [Minecraft 格式碼文件](../minecraft-format.md)。畫面端的分工：

- `format_issue_rendering`：`highlight_targets` 依缺少／多出選出要標示的一側，`editor_hint_notes` 產生編輯框下方提示（阻擋問題、可重排換行、需人工確認；提示文字取自 `FormatAdvisory.display`，帶類別標籤）；有推定英文原文的條目傳入 `entry_source_pair` 的結果，阻擋問題與參數提示只列兩個原文都指出的項目，只有一邊指出的逐項標明來源。
- `printf_mapping_panel`：`PrintfMappingPanel` 附在 `FormatDiffReview`（條目校對、AI 修復審查、其他原文編輯）與 `FormatDiffViewer` 的差異預覽中，資料只取自 `FormatDiagnosticsResult.printf_contract`（不掃描全文、不計算參數編號）。收合時不建立內容，同一份診斷結果只建立一次；修改模擬值只呼叫 `simulate_printf` 重畫兩側預覽，並以 `update_regions` 直接更新兩個預覽控制項（面板常在隔離的編輯卡或對話框內，`page.update()` 走不到），不重新分析、不寫入資料庫、不發 AI 請求。參數超過 `MAX_ARGUMENT_ROWS` 個時只逐一列出前面這些的對應列與模擬值輸入框，其餘以預設值模擬並註明筆數；順序標示（`MAX_ORDER_SPANS`）、判定訊息（`MAX_GRADE_LINES`）與預覽（`MAX_PREVIEW_CHARS`）也有上限，超出的部分以「顯示其餘 N …」按鈕展開成一段可選取的文字，展開只重建面板、不重新分析，避免控制項數量隨參數成長。引用編號不確定的以 `[?]` 標示，`%n` 在預覽顯示為換行；契約狀態為 `none` 但任一側有 `%n`／`%%` 時面板仍可開啟。模擬值依參數編號與型別沿用，原文改變（換了條目）時清空。非阻擋提示（`FormatAdvisory`，含 `format_uncertain`）只顯示，不影響儲存、審核的二次確認，也不消耗 AI 重試。
- 條目校對與其他原文編輯區的 `MinecraftTextPreview.render` 以該列的 `kind` 與原文呼叫 `ampersand_formatting`（`app/services_impl/minecraft_format_service.py`），再交給 `mc_text_spans`。
- `editor_drafts`：`EditorDraftStore` 保存未寫入的編輯框內容，`mark_saved` 讓剛寫入但未生效（來源優先序）的文字不被當成草稿；`editor_target_label` 決定譯文面板標題。
- `machine_drafts`：機翻待確認清單與預填。`EntriesPanel.drafts` 的每一筆是 `MachineDraft`（`app/services_impl/moddb_translate_drafts.py`），清單以編號列出，但預填、移出清單與通知機翻頁都以草稿自己記的身分核對。目前條目適用的草稿放在 `EntriesPanel._prefill`，`remember_editor` 用它分辨沒動過的預填與人工輸入。
- `machine_draft_dialog`：未寫入 AI 譯文的唯讀清單，由 `result_inspector` 開啟，只讀草稿、不查資料庫。
- `EntriesPanel.apply_refresh_snapshot` 在目前條目的資料列改變時重建編輯區，讓輸入框、診斷、高亮與預覽對應同一份資料。

`AdvancedFilters` 的 `sort_by` 由排序下拉值與方向狀態組合：`default`／`default_desc` 與各日期排序的 `*_newest`／`*_oldest`；日期欄位由 `picked_date` 轉成本地日期，日期條件在「時間依據」為不限時間時會自動改用條目匯入時間。。清單因日期範圍而為空時，`EntriesPanel._render_list` 呼叫 `AdvancedFilters.no_data_hint_text`：由 `TranslationDB.time_data_range` 查出該時間依據實際最早／最晚時間，顯示在空狀態並彈出提示。查詢以 `run_read` 在背景執行，不佔用畫面執行緒；查詢期間空狀態顯示等待提示，結果回來後經 `EntriesPanel._on_no_data_hint` 重畫空清單，篩選條件在查詢期間改變或清單已有資料時結果被丟棄（`_hint_ticket` 與條件比對）。沒有背景排程的頁面同步查詢（`announce_no_data`）。

進階篩選的「大括號詞彙」：`AdvancedFilters.has_brace_word` 經 `entry_filters.entry_filter` 寫入 `EntryFilter.has_brace_word`；`TranslationDB._filter_sql` 以 `_BRACE_WORD_GLOB` 比對 `e.en_us` 與 `f.zh_tw`（只比對文字，不經品質旗標）；`option_facets.summary_eligible` 與 `panel_refresh._resolve_entries_scope` 把它視為已篩選，所以模組、類型與來源選單也依條件縮小。

模組包版本篩選不另外寫一套查詢：`panel_refresh._resolve_entries_scope` 在背景執行緒把選到的模組包版本解析成 `EntryFilter.pack_mod_ids`（該模組包的模組識別清單），`TranslationDB._filter_sql` 與 `option_facets` 的摘要查詢都以 `mod_id IN (...)` 套用，已選模組時以模組為準。面板只保存模組包身分與解析結果（`EntriesPanel.pack`、`EntriesPanel.pack_mod_ids`），不在 UI 執行緒查資料庫。選單的值一律是模組包身分（`pack_scope_of`），顯示文字與說明集中在 `moddb_service` 的 `pack_scope_options`、`PACK_SCOPE_HINT`、`NO_PACK_SCOPE_HINT`；頁面層需要由模組清單換算時用 `pack_scopes_of`、`mods_in_pack`，不直接匯入翻譯核心。

會影響結果範圍的條件同時作用於模組、類型與目前生效來源選單：模組與來源由 `panel_refresh._resolve_entries_scope` 交給 `TranslationDB.filter_option_values`，類型由 `TranslationDB.kind_option_values` 產生，兩者都使用與條目列相同的 predicate（類型選單排除類型本身的選擇，因此不會只剩下已選的類型）。它會保留使用者目前選定、但在新條件下沒有交集的模組／來源，讓查詢結果正確顯示為空；不可因為選單沒有交集而清除條件並放寬到其他範圍。

## 修復結果逐筆審查

`RepairReviewer`（`repair_reviewer.py`）只負責畫面與草稿：寫入、原因分類與重設基準都在 `app/services_impl/moddb_retranslate_service`。`apply_and_record_repair_review` 回傳 `applied`、`already_applied`、`stale` 或 `stale:<原因>`（原因由 `_diagnose_stale_review_item` 依資料庫現值判斷），View 依原因顯示說明；`rebase_repair_review_item` 以現值重設審查基準，供「重新讀取」使用。已套用與保留舊譯文的項目是完成狀態，草稿唯讀，不會被編輯或重新讀取降回待審查。審查項目狀態（`pending`／`kept_old`／`applied`／`stale`／`invalid`）、套用結果與未寫入原因集中定義在 `translation_tool/translation_db/repair_status.py`（`RepairReviewStatus`、`RepairApplyOutcome`、`RepairStaleReason`），值即 sidecar 檔存的字串；它與智慧校對候選的狀態是兩套詞彙，不可混用，View 與 service 不寫裸字面值（`tests/test_repair_status_contract.py`），View 經 `moddb_repair_review_store`、`moddb_retranslate_service` 取用。

## 維護邊界

### 翻譯範圍計數與批次規劃

`panel_refresh._load_translate_snapshot` 在背景刷新時只讀取版本／模組／類型清單、未翻譯筆數、可沿用筆數與相同原文合併後的組數（`count_untranslated_merged`，依請求中的模組與類型計算，交給 `TranslatePanel._set_count_text` 的 `merged_groups`），避免每次範圍變更都載入整個版本並建立翻譯 session。`TranslatePanel` 以這些數字顯示快速批次估算；按下預覽或開始機翻後，`moddb_translate_service` 才合併相同原文（`moddb_translate_merge.select_merged_rows`）、建立完整 items、附加同模組 session 與已審核術語，並由共用 planner 產生精確批次數。預覽摘要的送 AI 筆數與涵蓋條目數存進 `TranslatePanel._preview_plan`，同範圍的範圍說明改用這兩個數字（`translation_scope_text` 的 `preview_counts`）；卡片說明文字由 `operation_summaries` 的 `translation_preview_target_text` 與 `translation_written_delta` 產生。預覽與實際翻譯仍使用相同的批次規劃路徑；格式修復的即時進度會快取剩餘 canonical plan，只有批次容量、token 預算或 session history 使下一批大小改變時才重新規劃剩餘範圍。

「單次上限」欄位逐字輸入時由 `TranslatePanel._limit_debouncer`（`Debouncer`，`LIMIT_TYPING_DELAY`）延遲：停頓或按 Enter 時 `TranslatePanel._commit_limit` 才取消等待中的計時並呼叫 `_on_limit_changed` 重算範圍，數值沒變就不重算；既有的格式修復預覽在輸入當下就作廢（候選集依舊上限產生），只有重算範圍才延遲；欄位不用失焦觸發（避免重繪造成的失焦立刻重算，也保留 `SyncTextField` 的失焦同步）。格式修復預覽（`retranslation_controller.preview`）開始前先 `_commit_limit`，避免等待中的變更之後清掉這次預覽；`will_unmount` 取消等待中的計時。範圍列的模組包版本與模組連動由 `PackModScope` 負責，類型選單由 `KindScopeDropdown`（`kind_scope_dropdown.py`）負責選項與選值；兩者都不查資料庫，清單來自背景快照或 `refresh_scope`。格式修復執行中的進度面板是 `repair_card.RepairProgressPanel`（版面、`show_live` 更新與 `reset`），`TranslatePanel` 只在 `_apply_repair_live` 準備即時資料後交給它。

批次機翻的「包含其他原文」開關（`TranslatePanel.variants_row`，預設關閉）決定 `TranslateOptions.include_variants`，並納入 `TranslatePanel._scope_key` 與背景刷新請求的 `variants` 鍵（`ModDbView`）。`panel_refresh._translate_scope_counts` 是範圍筆數的唯一計算處：開關開啟時未翻譯筆數與合併組數都加上沒有譯文的其他原文（`count_scope_untranslated`、`count_untranslated_variants`），畫面執行緒的同步後備路徑（`TranslatePanel._refresh_counts`）走同一組函式。候選的組裝在 `app/services_impl/moddb_translate_variants.py`：其他原文以負的變體編號接在條目列後面，`moddb_translate_service._load_merged_selection` 只在條目已讀完時接上，之後合併、分批、品質檢查沿用條目的流程；寫回走 `TranslationDB.write_back`，原文與主原文不同的結果存成其他原文（`WriteBackStats.variant_written`），負編號不是條目，品質退回時不進可開啟的清單（`_record_quality_rejection`）。「修復既有譯文」不受這個開關影響。

格式修復卡片（`create_repair_card`）的「只有換行數不同」與「連已審核的譯文一起修復」兩個開關都接到 `TranslatePanel._on_repair_candidate_rule_changed`：候選規則改變時清掉既有預覽、需重新預覽；`TranslatePanel.build_options` 把後者轉成 `TranslateOptions.repair_include_reviewed`。

Mod DB 譯文修復（`moddb_retranslate_service`）在項目上掛 `_quality_gate`（`_repair_validation_issues`），翻譯端的品質重試因此使用與寫回驗證相同的規則；重試結果由 `_count_quality_retry` 累計到報告。

`TranslatePanel` 依 `summary["status"]` 顯示結果：`CANCELLED` 為「已取消」、`DONE_WITH_WARNINGS` 為「機翻完成（有警告）」（有品質拒絕、來源回填、MAX_TOKENS、回應格式錯誤或未解決的品質重試時）、其他非 `DONE` 為「未完成（狀態）」。`TaskSession.status` 仍只有 `DONE`／`ERROR`。畫面日誌每批一行，完整品質清單由 `moddb_translate_report` 寫入 `logging.log_dir` 下的報告檔，畫面只顯示數量與路徑。

- `app/services_impl/moddb_species_service.py` 不依賴 Flet，只處理候選資料結構、資料庫分頁與學名規則。
- `app/views/moddb/species_dialog.py` 只處理視窗控制項、掃描與單筆查詢的背景作業，以及結果呈現。
- `app/views/moddb/species_bulk_lookup.py` 負責批次查詢的背景工作、任務膠囊進度、停止條件與事件通知，不持有任何控制項。
- 學名快取的網路請求與快取檔案格式由 `translation_tool/utils/species_cache.py` 管理（相同學名同時查詢只送一次請求，等待者共用同一次結果，包括查無與暫時失敗；暫時失敗不寫入快取，之後仍可重試。快取寫入有鎖）；Mod DB 功能不重複實作 API 或快取。

## 審核工具選單

條目校對工具列只有一顆「審核工具 ▾」選單按鈕（`ReviewToolsMenu`，`review_tools_menu.py`，外觀同 `kit.button` 的 secondary／sm）。選單分兩組、中間以分隔線隔開：批量審核、版本差異審核、同文一致性審核；智慧校對、掃描學名、批次取代。項目的處理函式由 `entry_filters._build_controls` 傳入（`TOOL_BULK_REVIEW` 等鍵值對應 `ReviewToolsMenu.items`）。資料載入中或清單有錯誤時 `EntriesPanel._update_data_actions` 呼叫 `ReviewToolsMenu.set_disabled`，整個選單與所有項目一起停用；已經打開的選單仍點得到項目，所以 `entry_filters` 的每個 `open_*` 處理函式開頭都呼叫 `panel_ready`，載入中或清單有錯誤時只顯示提示；狀態改變時直接重送選單控制項，篩選列的差異比對（`FilterFlush._state`）也以 `ReviewToolsMenu.disabled` 判斷。

## 同文一致性審核

`SameTextReviewDialog`（`same_text_review_dialog.py`）由「審核工具」選單開啟，或由條目編輯區「相同原文」建議底部的「檢視全部不一致的譯文…」開啟（`entry_filters.open_same_text_review`，`en_us` 預先限定為目前條目的原文）。範圍是單一遊戲版本，可再選模組與類型群組；模組包版本沿用條目校對目前選的模組包（`pack_scope`）。資料處理在 `translation_tool/translation_db/same_text_review.py`（`SameTextReviewMixin`）：`list_inconsistent_groups` 分兩階段：依條目編號分段掃描分群（每段 `_ID_CHUNK` 筆，走 `idx_entry_version`／`idx_entry_mod`，段間釋放資料庫鎖、回報進度、檢查取消），再用 `_fetch_details` 只替候選成員讀來源語系等欄位；指定 `en_us` 時改由 `_rows_by_en_us` 走 `idx_entry_en`（`_case_variants` 列出會查的寫法），群組鍵是（`same_text_kinds` 類型群組、來源語系、`loose_text` 原文、`reuse_scope` 沿用範圍），原文超過 `MAX_SOURCE_CHARS` 的條目不納入。每組以 `CanonicalCandidate` 列出已審核的譯文當統一譯文（預設建議：成員最多、人工來源優先），沒有已審核候選的組別（`SameTextGroup.applicable` 為 False）只列出不能套用。`apply_canonical` 在同一個交易內以 `SameTextApplyItem` 的預期狀態做 CAS 後寫入，同一批歷史可由 `TranslationDB.revert` 復原。對話框只負責範圍選單、分類（`CATEGORY_INCONSISTENT` 譯文不一致、`CATEGORY_FILL` 補譯，切換時清除勾選）、類型與「可統一／無已審核譯文」篩選（`filter_groups`、`kind_options`）、群組分頁（`PAGE_SIZE`）、統一譯文選擇（`chosen_text`；整組已勾選時換統一譯文會改勾新譯文下可統一的成員）、勾選（`selectable`、`selected_items`）、只列有群組模組的模組選單（`ResultModOptions`、`mods_with_groups`）與按鈕；目標已審核的成員需先勾「包含已審核」，覆蓋已審核譯文時第一次按下只進入確認狀態（`overwrite_count`）。開啟時不勾選任何條目（`default_selection`）。群組卡片由上而下是原文與統計、統一譯文候選、可收合的成員區：成員區標題列（群組三態勾選方塊＋「成員 N 筆（可統一・已勾選）」＋展開箭頭）永遠顯示，不展開也能勾選整組（`selection_state`、`_toggle_group`）；逐筆清單預設收合，展開時才建立（`_toggle_expand`、`_member_list`），依目前譯文分組（`bucket_members`，最多 `MEMBER_LIMIT` 筆，其餘顯示「另 N 筆」）。譯文呈現由共用的 `text_compare.py` 負責（見下方「可比對譯文呈現」）：不可見字元以標記符號顯示，未選中的候選與成員譯文標出與選中統一譯文的差異，候選下方的「含不可見字元」「含全形」標籤與「差異：…」說明由 `compare_chips` 產生；`same_text_review_text.py` 只保留成員依目前譯文分組（`bucket_members`）與群組勾選三態（`selection_state`）。載入與寫入都透過 `launch_page_operation` 在背景進行，結果以世代序號驗證。

## 可比對譯文呈現

`text_compare.py` 把譯文呈現成可比對的唯讀 `ft.Text`，供同文一致性審核與版本差異審核共用，只影響畫面：標記只存在於 `ft.TextSpan`，不修改也不回傳加了標記的字串，複製與寫入的譯文不變。`text_control(text, base, ...)` 以 `plan_segments` 切片：不可見字元（前後與連續空白、NBSP、全形空白、零寬字元、Tab、換行）顯示為標記符號（`marked_indexes`、`marker_glyph`），與 `base` 不同的字元加底色（`diff_ranges`：短譯文不套用相似度門檻，較長且整句不同時不標，任一邊超過 `MAX_DIFF_CHARS` 時不做字元級比對），格式碼與佔位符（`&a`、`§a`、`%s`）淡化為等寬字，提示列出差異與不可見字元的 Unicode 編號與名稱（`difference_tooltip`）；`highlight` 換差異底色，`code_dim`、`mark_invisible`、`show_diff`、`max_lines` 可個別關閉或限制。`compare_notes` 說明差在哪（多出／缺少的不可見字元、全形半形互換），`compare_chips` 組出標籤列與「差異：」一行，沒有可說的內容時回傳空清單。以上純邏輯函式不需要建立畫面即可測試。條目校對的建議清單（`suggestions.py`）與異動歷史（`history_renderer.py`）也使用它：「同鍵值・其他版本」「相同原文」的候選譯文與目前譯文比對（`text_control(candidate, current)`，標籤與「差異：」說明由 `compare_chips(base_label="目前譯文")` 產生，原有來源標籤以 `lead` 帶入），原文行只標不可見字元；「套用」帶入的永遠是原字串。歷史的「原譯」「新譯」互相比對（前綴在文字片段之外），沒有舊譯時與各來源譯文列都只標不可見字元，不逐列計算差異。批次取代預覽卡片（`batch_replace_preview._diff_line`）的「舊／新」兩行互為 `base`，只標出這次取代改變的字元與前後空白；批量審核候選列（`BulkReviewDialog._text_line`）用 `show_diff=False` 只顯示不可見字元標記，先以 `formatting.clip_text` 截斷（不折疊空白）再呈現，結尾空白不會被吃掉。

## 完整歷史視窗

`HistoryDialog`（`history_dialog.py`）擁有篩選、分頁、忙碌狀態與預覽；`history_events.py` 只把一筆 `HistoryEvent` 或一個 `HistoryRestorePreview` 組成畫面（`event_card`、`restore_preview`），不讀資料庫，操作名稱的對照 `ACTION_LABELS` 也在這裡，供記錄卡與其他原文的修改記錄共用。畫面經 `app/services_impl/moddb_history_service.py` 使用資料庫層；能不能回復、為什麼不能回復由資料庫層決定，畫面只顯示原因。預覽與清單共用同一個視窗，不疊第二層對話框。

## 版本差異審核

`entry_filters.py` 的 `版本差異審核` 按鈕只建立 `VersionDiffDialog`，傳入目前版本與外層資料變更回呼；匯入頁摘要的「檢視版本差異」另外傳入自動沿用的歷史編號。對話框的資料處理在 `translation_tool/translation_db/cross_version_review.py`（`CrossVersionReviewMixin`）：`scan_differences` 分段讀取差異並同時統計未列出原因（可取消，只做一次跨版本 JOIN，以 `progress(已處理, 總數)` 回報進度，`VersionDiffDialog._show_progress` 節流後顯示在確定進度的 `ProgressBar`；`CrossVersionReviewMixin.scan_cross_version_differences` 以資料世代為鍵快取結果；`list_differences` 與 `explain_exclusions` 是只取其中一半的包裝），`apply_references` 在同一個交易內以 `ApplyItem` 的預期狀態（譯文、生效來源、審核狀態、revision）做 CAS 後寫入，`reuse_reviewed` 供匯入後自動沿用，`explain_exclusions`（`ExclusionSummary`）說明內容相同卻沒被列出的條目與原因；UI 只負責分頁、勾選與按鈕，橘色說明列由 `VersionDiffDialog._render_exclusions` 顯示。載入與寫入都透過 `launch_page_operation` 在背景進行，結果以世代序號驗證，關閉視窗或換條件時載入查詢經 `QueryCancelled` 中止。原文只淡化格式碼並標出不可見字元；參考譯文與目標譯文各自以 `text_control` 對照另一側（目標以預設參考為基準，衝突時不標），標色沿用綠色（參考）與目標色調，並在下方以 `compare_chips` 補上不可見字元／全形標籤與「差異：…」說明（沒有可說的內容時不顯示）。目標與參考下拉選單的選項由 `target_options`、`reference_options` 產生（值為「遊戲版本	整合包資料夾」，`split_reference` 拆回兩段，`TranslationDB.pack_versions` 提供整合包資料夾），對應後端的 `target_pack`、`ref_pack`；頁籤分為差異、衝突與原文不同（`CrossVersionRow.source_changed`，`source_changed_rows` 取出），原文不同的條目可以批次勾選（`selectable` 只排除衝突與未納入的目標已審核），批次套用前由 `_source_changed_count` 要求再確認一次；KubeJS 語系條目原文不同但 jar 英文相同時，核心的 `mark_jar_english` 標上 `CrossVersionRow.jar_english_same` 並只留相符的參考，對話框以標籤顯示，`_select_jar_english` 只勾這些列；勾選範圍是目前頁籤（`_batch_rows`），切換頁籤時清除。

### 「其他原文」頁籤的邊界

`VariantsPanel`（`variants_panel.py`）擁有篩選狀態、清單、分頁、選取與資料載入；`VariantEditor`（`variant_editor.py`）擁有右側編輯區的控制項（只建立一次）、未儲存草稿與按鈕狀態，不讀寫資料庫；`variant_side.build_suggestions`／`build_history` 只畫建議與記錄清單；寫入在 `variant_actions.py`（儲存、審核、還原、刪除，經 `entry_writes.run_write` 背景執行，進行中停用寫入按鈕）。資料層寫入在 `variant_edits.py`（以畫面上的生效譯文 `ExpectedState` 比對，過期即拒絕），`TranslationDB` 介面由 `VariantEditsMixin`（`variant_edit_ops.py`）提供。資料由 `TranslationDB.list_variants`（`variant_listing.list_page`）提供：SQL 以變體驅動、依變體編號倒序取當頁編號（沒有臨時排序），再用編號讀完整欄位並在記憶體挑每份原文的生效譯文。頁籤不使用 `panel_refresh` 的共用快照（`SELF_LOADING_TABS`），自己用 `run_read` 載入並以世代丟棄過期結果；`ModDbView` 只負責切換（`show_tab` 的 `variants` 分支、總覽卡片使用的 `open_variants`）、資料庫變更時 `mark_stale` 與 `will_unmount`。「沿用目前譯文」走 `entry_variant_actions.adopt_for_variant`，與條目詳情共用，兩邊的拒絕條件與提示一致。頁籤不依賴 `EntriesPanel`，格式差異檢視與樣式預覽重用 `FormatDiffReview`、`MinecraftTextPreview`。
