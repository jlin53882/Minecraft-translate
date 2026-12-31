# Mod 資料庫頁（`moddb`）處理流程

> 入口：`app/views/moddb_view.py` 的 `ModDbView`。詳細說明見 [`Mod DB 文件`](../user-guide/mod-translation-db.md)。

## 職責

- `ModDbView`（`app/views/moddb_view.py`）持有唯一的資料庫連線 `_db`、四個頁籤的顯示切換，以及跨頁籤的快照失效與背景刷新。
- 四個頁籤位於 `app/views/moddb/`：`OverviewPanel`（`overview_panel.py`）、`EntriesPanel`（`entries_panel.py`）、`ScanPanel`（`scan_panel.py`）、`TranslatePanel`（`translate_panel.py`）。
- 批次取代對話框 `BatchReplaceDialog`（`batch_replace_dialog.py`）與批量審核對話框 `BulkReviewDialog`（`bulk_review_dialog.py`）、版本差異審核對話框 `VersionDiffDialog`（`version_diff_dialog.py`，另可由匯入摘要開啟）、同文一致性審核對話框 `SameTextReviewDialog`（`same_text_review_dialog.py`）由條目校對頁開啟，這些與智慧校對、掃描學名、批次取代都收在工具列的「審核工具」選單（`ReviewToolsMenu`，`review_tools_menu.py`）；AI 修復逐筆審查 `RepairReviewer`（`repair_reviewer.py`）由批次機翻的結果檢視開啟。
- 學名候選對話框 `SpeciesCandidateDialog`（`species_dialog.py`）由條目校對頁開啟；它只讀取目前範圍的 `entry.en_us`，逐筆查詢時才使用學名快取／Wikipedia API，不寫入翻譯資料表。
- 實際寫入與掃描邏輯在 `app/services_impl/` 下的 moddb 系列模組（例如 `moddb_service.py`、`moddb_translate_service.py`、`moddb_retranslate_service.py`），資料庫方法在 `translation_tool/translation_db/repository.py`。

## 主要流程

### 頁籤切換與背景資料載入

切換頁籤時，離開的頁籤會先停止輪詢，已掛載的頁籤以 `visible` 切換而不重建控制項。

唯讀背景連線可共用有容量上限的統計與分頁快取；快取依資料世代、資料庫檔案身分及
WAL 狀態隔離，寫入交易中的結果不會發布到共用快取。一般分頁先篩選與排序條目 ID，
只對當頁條目載入譯文、人工來源與歷史資料。品質篩選仍保留精確判斷；可完全用 SQL
判定的未知原文、缺少譯文與前後空白直接分頁，其餘狀態可重用同一資料快照的當頁結果。

```mermaid
flowchart TD
    A["使用者點選頁籤（kit.Segmented）"] --> B["ModDbView.show_tab"]
    B --> C["離開的面板呼叫 will_unmount 停止輪詢"]
    C --> D["首次進入才掛入 _tab_stack，其餘以 visible 切換"]
    D --> E{"目前是總覽？"}
    E -- 是 --> F["總覽需要刷新時 _request_overview_refresh"]
    E -- 否 --> G["_activate_panel"]
    G --> H{"有暫存的背景結果？"}
    H -- 是 --> I["直接 _apply_panel_refresh 套用"]
    H -- 否 --> J{"需要刷新？"}
    J -- 是 --> K["_request_panel_refresh 背景載入"]
    K --> L["_panel_refresh_request 收集篩選與頁碼"]
    L --> M["launch_page_operation 執行 load_panel_snapshot（唯讀連線）"]
    M --> N["run_task 排回 UI：_apply_panel_refresh"]
    N --> O{"generation、設定簽章、data_revision 是否仍相同？"}
    O -- 否 --> P["丟棄或重新請求"]
    O -- 是 --> Q["panel.apply_refresh_snapshot 更新畫面"]
    I --> Q
```

頁面快照的 `db_generation` 由 `database_data_generation` 提供，使用包含內部交易世代與外部 SQLite 寫入序號的快取世代。即使資料庫由另一個連線更新，篩選結果與目前清單也會在套用背景結果前失效並重新請求；不可在 view 直接讀取 `_data_gen()` 或把舊快照當成仍有效。

條目校對的換頁、搜尋、狀態／來源／模組／類型／進階篩選與資料庫寫入後的重載，都走這條背景快照：點擊當下只標示目標狀態、清單變暗並顯示載入中提示（讀取先交給 worker，再重畫提示，兩者重疊），結果以請求序號與請求內容比對判斷是否過期；只換頁（`page_only`）的請求不重算版本／模組／來源選項。選項與選值都沒變時篩選列不重畫（它的下拉選單有上千個模組選項）。模組下拉選單（條目校對、批次機翻、智慧校對執行頁、批量審核、學名查詢）都是 `kit.searchable_dropdown`：可在輸入框打字（不分大小寫）篩選，選單固定高度、顯示在控制項下方並可捲動，不會撐成佔滿畫面的長清單。沒有背景排程的頁面（單元測試）同步查詢。

搜尋、狀態、來源、審核狀態、智慧校對狀態與進階條件變更（版本、模組、類型沒換）分兩段載入（`defer_options`）：第一段只讀清單當頁與總筆數，先顯示清單；模組／來源下拉選項（需要整個版本的掃描、重畫成本也比清單高）由 `FilterOptionsLoader` 在第二段背景補上：條件穩定 0.25 秒（沒有更新的請求）才開始查，輸入中的每個字都不重算；同一時間只跑一個查詢、只保留最新請求，回來時條件已不同就丟棄，選項與選值沒變就不重畫篩選列，有變時只更新有變的下拉選單（`FilterFlush`），進階條件摘要與資料操作按鈕的狀態有變才更新那一列。搜尋框停筆 0.22 秒才查詢；條件又變了時，進行中的舊查詢會被中斷（`QueryInterrupt`，結果本來就不會顯示），新查詢不必等舊的掃完。沒有選模組／來源的搜尋，整個版本的逐列比對只掃一次（切成編號區間、多條唯讀連線同時掃），同一份分面同時回答總筆數與下拉選項。

篩選列的順序是遊戲版本、模組包版本、模組。模組包版本選單（`pack_dd`，`entry_filters._apply_pack_options`）的選項在選定遊戲版本後由 `panel_refresh._resolve_entries_scope` 以 `TranslationDB.pack_scopes` 列出（值是模組包身分「資料夾名稱@路徑雜湊」，顯示文字由 `pack_scope_options` 產生：資料夾名稱，不同位置的同名資料夾加上雜湊前六碼）；名稱只是匯入時所選資料夾或 ZIP 的名稱，自建內容也會列出；該版本沒有 KubeJS／FTB Quests 內容時只有「全部模組包版本」並停用。選了模組包版本後，`_resolve_entries_scope` 用 `TranslationDB.pack_scope_mods` 把它解析成模組清單，放進 `EntryFilter.pack_mod_ids`，條目清單、筆數與模組／類型／來源選項都用這個條件；`EntriesPanel._on_pack` 會清掉已選的模組，`EntriesPanel._on_version` 會清掉已選的模組包版本。批次取代沿用同一個 `EntryFilter`。批次機翻頁（`TranslatePanel.pack_dd`）、批量審核（`BulkReviewDialog.pack_dd`）與學名掃描（`SpeciesCandidateDialog.pack_dd`）也有同樣的選單，後兩者開啟時預填條目頁目前的模組包版本：機翻頁在畫面端用 `mods_in_pack` 把模組包版本換算成模組清單（`TranslatePanel.mod_ids`），批量審核的範圍記在 `BulkReviewPlan.pack_scope`、執行前重查用同一個範圍，學名掃描把它交給 `scan_species_candidates`。智慧校對只預填版本、模組與類型，不帶模組包版本。

### 跨版本已審核譯文沿用與版本差異審核

掃描匯入結束後（非預覽、未取消、選項「沿用其他版本已審核的相同譯文」開啟）`_reuse_reviewed_after_scan` 呼叫 `reuse_reviewed_translations`：範圍是匯入交易實際新增的條目與新增譯文的條目（`ScanReport.touched_entry_ids`，由 `ingest_many` 的 `entry_ids_out` 在交易提交後回報）。「內容相同」只有一個定義（`content_identity.py` 的 `same_content_sql`）：類型、內容模組識別、鍵值、原文都相同；跨版本沿用與版本差異審核（`cross_version_review.py`）比對原文時再放寬一層：只差大小寫或空白（`loose_text`；換行位置與 `%s`／`%S` 這類格式控制碼的大小寫有語義，不視為相同）視為相同，所以新版整合包只改了原文大小寫，譯文照樣沿用。原文真的不同時不自動沿用，但只要與目標原文夠相似（`similar_source`，`SOURCE_SIMILARITY`），差異審核的「原文不同」頁籤就會列出（`CrossVersionRow.source_changed`，附參考版本的原文），可以逐筆套用或勾選批次套用（逐筆套用到已審核的目標，或參考譯文是針對不同原文寫的，第一次按下只進入確認狀態，再按一次才套用，`_apply_one`），自動沿用只計數（`ReuseResult.source_changed`）；原文差太多（鍵值相同但內容無關）的不列。有原文相同的參考時只用那些參考。KubeJS 語系條目的原文常是整合包自帶的非英文翻譯：沒有原文相同的參考時，`mark_jar_english` 重新取出其他版本全部已審核的參考（`_fetch_candidates`，不要求來源語系相容、也不要求原文相似；整合包可能把原文從俄文換成葡萄牙文），以 `jar_english.py` 的 `jar_english` 查同命名空間、同鍵值在 jar（`kind='lang'`）的英文原文，目標與參考所在遊戲版本的 jar 英文相同（`same_jar_english`，`loose_text` 比對）就把參考縮成這些版本並標 `CrossVersionRow.jar_english_same`；自動沿用照原文相同的規則處理這些列（`ReuseResult.jar_english`、`ScanReport.reuse_jar_english`，歷史備註前綴「依 jar 英文相同，跨版本沿用自」），差異審核在「原文不同」頁籤標示（原文其實相同、只是來源語系不同時列在「差異」）；這些條目不計入「來源語系不相容而未列出」。jar 條目有 `src_change` 紀錄（匯入時發現原文變動但不改寫既有原文）時不採用。掃描匯入判斷「原文已變動」（`src_change`）時用 `same_original`（寬鬆相等且該類型品質檢查沒有硬結構差異）：同一個條目的原文只差大小寫或空白（指南連結目標等硬結構不同不算）不記錄、不算已變動，沿用既有原文並照常補譯文（例外：語言檔條目存的是修剪後的原文、這次掃描是同一段文字帶前後空白的原樣寫法，例如舊版 `.lang` 補回的 ` to`，既有與這次要寫入的繁中譯文前後空白都與新寫法相同時改存原樣寫法，譯文與審核狀態不動，`_adopts_padded_spelling`；譯文前後空白不同時維持修剪後的原文，輸出照舊由寬鬆比對補上空白）；舊版留下的這類紀錄在開啟資料庫時由 `_purge_trivial_src_changes` 刪除，用同一個定義複核（SQL 先篩候選、不把整張表讀進記憶體）。KubeJS／FTB 的 lang 內容模組識別是「命名空間@整合包資料夾名稱@路徑雜湊」，不同版本的整合包資料夾通常不同，所以內容模組識別只取 `@` 前面的命名空間，其餘內容用完整的模組識別。FTB Quests 語系的鍵值是「語系檔相對路徑|lang:語系鍵」，語系檔怎麼切分是整合包版型的細節（單檔或拆成多檔），所以內容鍵值（`content_key_sql`）只取 `|lang:` 後面的語系鍵，資料庫儲存的鍵值不變。條目清單的「版本不同」篩選與觸發器維護的 `effective.diff`、條目詳情的「同鍵值・其他版本」、儲存與審核的同步範圍、批量審核同步、翻譯頁的跨版本沿用、智慧校對的同鍵值證據、版本差異審核與匯入後自動沿用都用同一個定義，並走表達式索引 `idx_entry_content_ns`。命名空間比對是刻意的設計，沒有整合包關聯設定，所以各寫入路徑的範圍不同：儲存與人工審核的同步（`_same_content`，批量審核的同步沿用它）不要求不同版本、也不檢查來源語系，同版本的另一個整合包也在範圍內，由同步開關控制，預覽會列出每一筆；AI 寫回補空白（`write_back`）只補其他版本的空白，原文與主原文不同時改把譯文存成條目的其他原文（`variants.add_translation`，只新增、不補其他版本，主原文與 `effective` 不變，仍記錄 `src_change`；`TranslationResolver` 經 `load_mod`／`load_mod_for_priority` 併入 `variants.load_rows` 的結果，所以流水線查得到；`TranslationResolver.lookup` 依序找目標版本逐字、目標版本 `loose_text`、其他版本逐字、其他版本 `loose_text`（`ResolverStats.hit_loose` 只在實際命中時計；寬鬆命中的譯文前後空白在與查詢的原文不一致時由 `_match_edges` 改成與查詢的原文相同；`loose_text` 對格式碼與品質檢查保護的 token（`format_tokens.format_token_spans`）保留原大小寫，「視為同一句」另由知道類型的 `content_identity.same_original` 判斷（寬鬆相等，且該類型品質檢查沒有硬結構差異，例如指南的連結目標），掃描的 `_source_changed`、`write_back`、`TranslationResolver.lookup`、`variants.ensure_variant` 與 `merge_into` 都用它；`MergeDbFill` 的「資料庫值等於原文」判斷也用 `loose_text`），所以原文只差大小寫或同一行內空白時不算原文變動，`variants.ensure_variant` 也不會為它另建其他原文）；翻譯頁沿用（`reuse_from_other_versions`）要求不同版本且來源語系相容；匯入後自動沿用與版本差異審核要求來源語系相容（沿用若失敗，`_reuse_reviewed_after_scan` 只記錄警告與後台 log，不讓已提交的匯入變成失敗；匯入摘要另列「原文不同待判斷」筆數，`ReuseResult.source_changed`），且「其他版本」以 `other_version_sql` 判斷：遊戲版本不同，或 KubeJS／FTB 的同遊戲版本、不同整合包資料夾（同一整合包的 8.2 與 8.5 常標成同一個遊戲版本）。只附 `zh_cn`（或 `zh_tw`）語系檔的 KubeJS／FTB 內容，來源文字同時是 zh_tw 候選（`_with_chinese_source_translation`，簡中經 OpenCC 轉繁，來源「簡中轉繁」），不會停在「未翻譯」。對話框以 `explain_cross_version_exclusions` 說明「內容相同卻沒被列出」的條目與原因（參考已審核但來源語系與目標不相容、其他版本只有尚未審核的譯文），語系不相容的會附上目標與參考的語系例子，目標的來源語系未記錄（舊版匯入的來源紀錄沒有語系，語系視為 `unknown`）時提示重新掃描匯入目標版本，重新掃描會把來源紀錄的語系補上；對話框在參考來自不同整合包身分時標示「來自 …」，同一版本有多個整合包身分的參考時以參考條目編號區分。同一個遊戲版本可以有多個整合包版本（例如 8.1～8.5 都是 1.21.1），條目詳情的「出現於」與差異審核的參考標籤，對 KubeJS／FTB 內容會附上整合包資料夾名稱（`pack_label`，例如「1.21.1 · All the Mods 10 8.3」），目前這一筆以強調色標示。條目詳情的「相同原文・其他鍵值／模組」建議（`entry_detail` 的 `same_text`）比對原文相同、鍵值或模組不同的條目，類型範圍由 `same_text_kinds` 決定：模組內建 lang 與整合包 KubeJS lang 互通（兩者是同一種語系文字），其他類型只比同類型；最多 `text_limit` 筆，已翻譯的排前面；整合包 KubeJS 的來源標籤只顯示命名空間與整合包資料夾名稱（`_same_text_tag`，不顯示路徑雜湊）。資料庫裡沒有匯入的整合包版本（例如沒有該模組的 8.3 條目）不會出現在建議中。出現於的標籤超過 `MAX_VERSION_CHIPS` 顆時，目前這一筆排最前面，其餘收合成「另 N 個」（完整清單在提示文字）。差異審核的「參考版本」下拉選單除了各條目最近審核的版本與固定遊戲版本，也列出每個遊戲版本中的整合包版本（`reference_options`，值為「遊戲版本	整合包資料夾」，`split_reference` 拆回兩段；`TranslationDB.pack_versions` 由模組清單推得），選整合包版本時 `ref_pack` 只取該整合包資料夾的參考，目標與參考同一個遊戲版本時也可以指定其中的整合包版本；目標所在的遊戲版本有整合包時，選單也列出整個版本（「固定 X（同版本其他整合包）」，`ref_version` 為該版本、`ref_pack` 空白，`other_version_sql` 讓參考只取同版本的其他整合包資料夾）。與目標下拉選單的值完全相同的選項不列（目標是整個遊戲版本時沒有該遊戲版本，目標是某個整合包版本時沒有該整合包版本）。「目標版本」下拉選單同樣列出遊戲版本與其中的整合包版本（`target_options`），選整合包版本時 `target_pack` 只列該整合包資料夾的條目，模組下拉選單也縮成該整合包的模組（`TranslationDB.pack_mods`）。條目校對的搜尋欄位有「全部內容」「原文」「譯文」「鍵值」「模組來源」：「模組來源」比對模組識別（KubeJS／FTB 為「命名空間@整合包資料夾@路徑雜湊」，可貼上畫面所見的識別或只打整合包名稱），「全部內容」也包含模組識別，「鍵值」只比對鍵值。 參考譯文與目標原文的特殊字元不一致（`reference_issues`）時不沿用，計入 `quality_blocked`；逐筆套用需再按一次確認（`ApplyItem.confirmed_quality`），批次套用略過。

掃描匯入完成後，`_report_format_mismatch` 以品質旗標統計本次匯入的條目中譯文與原文特殊字元不一致的筆數（`TranslationDB.count_format_mismatch`，`ScanReport.format_mismatch`），掃描摘要顯示並記一則警告。只提示、不改變匯入結果：模組自帶或簡轉繁的譯文照常寫入。各輸出流程的處理不同（語系合併保留並警告；Markdown 與 KubeJS／FTB 輸出會擋下或回報），也能用條目校對的「token 不一致」篩選找出來。

「已審核」沿用全庫共用的定義（`effective_review_sql`）：舊資料的人工譯文（`legacy_unknown`，畫面同樣顯示「人工已審核」）也算已審核，可當參考，也算已審核的目標。參考譯文一致且目標尚未審核才寫入；衝突與「目標已審核且不同」只計數。目標尚未審核時一律另寫獨立的 `SRC_CROSS_VERSION` 列（已審核列贏過未審核列），目標原本的譯文與來源保留在自己的列。摘要列（`ScanPanel._apply_reuse_summary`）顯示結果並提供「檢視版本差異」，摘要帶出那個批次的還原憑據（`reuse_ticket`），對話框開啟時可直接「復原上一次沿用／套用」。

`SameTextReviewDialog`（`same_text_review_dialog.py`）由「審核工具」選單的「同文一致性審核」開啟，或由條目編輯區「相同原文」建議底部的「檢視全部不一致的譯文…」開啟（只看目前條目原文的群組）：以 `list_same_text_groups` 在背景分兩階段掃描單一遊戲版本：第一階段依條目編號分段（每段 500 個條目，段間釋放資料庫鎖、更新進度條並檢查取消，換條件或關閉時以 `QueryCancelled` 中止）只讀分群需要的欄位，留下「不分語系也不一致」的候選群組；第二階段只替候選成員以主鍵讀來源、審核狀態、revision 與來源語系，再依來源語系分組。指定原文（由條目編輯區開啟）時不掃整個版本，改用 `idx_entry_en` 查原文的常見寫法（原樣、全小寫、全大寫、首字大寫、句首大寫，搭配收合空白），再以寬鬆比對確認；其他混合大小寫或帶多餘空白的寫法只有不指定原文的完整掃描才找得到。「相同原文」指 `loose_text` 相同（不分大小寫與空白）、類型在同一個 `same_text_kinds` 群組（lang 與 KubeJS lang 互通，其他類型只和自己比）、在同一個沿用範圍（`reuse_scope`：語言檔中不含空白的單詞限同一個模組的同一種用途，很短的原文還要大小寫相同，所以 `o` 與 `O`、不同介面的 `min` 不會併組；拼句片段的前後空白也要相同，` to` 與 `to` 不併組；句子與片語不受限）、來源語系相容（模組 jar 的 lang 沒有來源紀錄，視為 en_us；語系未知的條目不併入任何群組）、原文不超過 `MAX_SOURCE_CHARS` 字；不排除任何類型，類型下拉選單只是縮小已掃出的清單。群組至少有兩種不同的非空譯文，或一種譯文加上尚未翻譯的成員才列出。群組分成「譯文不一致」（至少兩種不同譯文）與「補譯」（一種譯文加上尚未翻譯的成員）兩個分類，對話框預設顯示前者，「全選本頁」（`_select_page`）只勾選目前這一頁（`PAGE_SIZE` 組）可統一的條目、保留其他頁已勾的，「全選所有頁」（`_select_all`）勾選目前分類與篩選下所有頁，切換分類會清除勾選；開啟對話框時預設不勾選任何條目，要使用者勾選群組或按全選才會統一。換統一譯文（`_choose`）時，已等於新譯文的成員移出勾選；換之前整組可統一的成員都已勾選，就改勾新譯文下可統一的成員，部分勾選或未勾選的組別不自動補勾。模組選單只列單獨掃描仍有群組的模組（`mods_with_groups`，由不限模組的掃描結果算出），選項由 `ResultModOptions` 記住；以單一模組載入且範圍（版本、模組包、原文）沒有算過時，背景另取不限模組的結果，該模組統一後沒有群組就從選單移除（仍選著時保留顯示）。每組卡片的成員區預設收合，標題列的三態勾選方塊可不展開就勾選整組可統一的成員，展開後成員依目前譯文分組列出；候選與成員譯文中的不可見字元（空白、NBSP、全形空白、零寬字元等）以標記符號顯示，未選中的候選標出與選中統一譯文的字元差異與說明（例如全形「％」對半形「%」），提示列出差異字元的 Unicode 編號。群組內的原文只要 `loose_text` 相同就併在一起，模組包篩選對任何帶模組包身分的模組識別（`pack_scope_of` 非空，含 `kubejs_script`）都生效。統一譯文只能選已審核的譯文，候選依「有逐筆審核的成員、人工來源、成員數多」依序排序（先前同文統一抄來的不算逐筆審核，也不算人工來源，所以更正原本的條目後，預設建議是更正後的譯文），每個候選標示代表條目的來源與審核狀態（`CanonicalCandidate.source`）；沒有已審核譯文的組別照樣列出但不能套用。套用只寫入勾選的成員：尚未審核的目標另寫一列 `SRC_MANUAL` 已審核譯文（使用人工來源，因為這是使用者在同一個版本內的人工決定，不是「沿用其他版本」，也不會被之後的掃描匯入覆蓋；原本的譯文列保留），已審核的目標需先勾「包含已審核」並再確認一次，才改寫目前生效的那一列；寫入列的 checker 是 `SAME_TEXT_CHECKER`（「同文統一」，不分來源），與逐筆的人工審核區分：這些譯文照常輸出，跨版本沿用也會帶著標記沿用，但不當成翻譯其他條目的依據（`reference_review_sql`）；在編輯區逐筆審核那一筆（譯文不變也可以）之後才算。每筆在交易內重新確認目標與統一譯文的譯文、來源、審核狀態、revision 與原文（統一譯文的來源條目與目標的原文也要寬鬆相同，且在同一個沿用範圍），不同就略過並計入過期；同一批內重複的條目只套用第一筆（`SameTextApplyResult.duplicates`）。掃描結果以資料世代為鍵快取在資料庫實例上（`list_inconsistent_groups`，最多 `_CACHE_SIZE` 組），資料沒變時重新開啟對話框直接取快取，套用與復原讓世代前進而重掃。審核工具選單的每個處理函式開頭都經 `panel_ready` 檢查：資料載入中或清單有錯誤時只顯示提示、不開啟對話框。歷史是單一批次（備註「同文統一」），對話框的「復原上一次統一」呼叫 `TranslationDB.revert_update`。「保留不動」就是不勾選，不另存任何記錄。譯文以 `text_compare.text_control` 呈現：不可見字元顯示為標記、與選中統一譯文不同的字元標色，候選下方由 `compare_chips` 補上標籤與「差異：」說明。 統一譯文與目標原文的特殊字元不一致時不寫入，計入 `SameTextApplyResult.quality_blocked`。

`VersionDiffDialog`（`version_diff_dialog.py`）由條目校對工具列的「版本差異審核」或匯入摘要開啟：以 `scan_cross_version_differences` 在背景分段載入差異與衝突，同一次比對一併統計「內容相同卻沒列出」的原因（每段 500 個目標條目，只做一次跨版本 JOIN；段與段之間釋放資料庫鎖並檢查是否取消；畫面換條件或關閉時以 `QueryCancelled` 中止；整合包篩選先在 SQL 粗篩；先排除參考譯文全都與目標相同的目標，來源語系與審核時間只對剩下的已審核參考批次查詢；載入中進度列顯示「已比對 N / 總數 筆」，最多每 0.1 秒更新一次，結果依資料世代快取，資料沒變時重開對話框直接顯示），參考版本的「已審核時間」取最後一次審核事件（沒有審核歷史時退回譯文列更新時間），同一秒內以歷史編號分先後。`apply_cross_version_references` 套用：每筆在寫入交易內重新確認目標的譯文、生效來源、審核狀態與 revision，以及參考的條目編號、譯文與 revision，任何一項與畫面所見不同就略過並計入過期。目標已是已審核時改寫目標目前生效的那一列，不受來源優先序影響。批次套用以勾選決定範圍；目標已審核的條目需先勾「包含目標已審核」，並在第一次按下時要求再確認一次。`review_manual` 實作「保留目標譯文」，`revert_update` 復原套用。原文區直接顯示原字串，保留換行與空白。參考與目標譯文同樣以 `text_compare.text_control` 互相對照，並在有不可見字元、全形字元或差異可說明時以 `compare_chips` 補上標籤與說明。「原文不同」頁籤中 `jar_english_same` 的列標示「jar 英文相同」，摘要另列筆數，「全選 jar 英文相同的條目」（`_select_jar_english`，只在此頁籤且有這類列時顯示）只勾這些列；套用前一樣要再按一次確認。模組選單只列目前範圍（目標版本與整合包、參考版本與整合包）內有差異、衝突或原文不同列的模組，與同文一致性審核共用 `ResultModOptions`；選的模組不在目標版本時仍改回全部模組並重新查詢。

條目校對右側「同鍵值・其他版本」「相同原文」建議的候選譯文同樣以 `text_control` 與目前譯文比對（不可見字元標記、字元差異，`compare_chips` 補上標籤與「差異：」說明），來源原文行只標不可見字元；「套用」帶入輸入框的是原字串，不含標記。異動歷史的「原譯」與「新譯」互相比對，各來源譯文列只標不可見字元。

### 掃描匯入

```mermaid
flowchart TD
    A["按「開始掃描」或「預覽」（dry_run）"] --> B["ScanPanel.start_clicked 檢查版本與來源路徑"]
    B --> C["build_options 建立 ScanOptions"]
    C --> D["tag_session 建立 TaskSession 並顯示執行狀態"]
    D --> E["launch_page_operation 執行 run_moddb_scan_service"]
    E --> F["open_database（預覽時 create=False）"]
    F --> G["scan_folder_generator 逐步產生 log、progress、report"]
    G --> G2["_consume_scan：完成後呼叫 _reuse_reviewed_after_scan（選項開啟、非預覽、未取消）"]
    G2 --> H["_poll 每 0.2 秒呼叫 sync_from_session"]
    H --> I{"狀態為 DONE 或 ERROR？"}
    I -- 否 --> H
    I -- 是 --> J["_apply_summary 更新統計卡（預覽與實際掃描同一組卡片）並刷新版本清單"]
    J --> K{"非預覽且完成？"}
    K -- 是 --> L["ModDbView._on_scan_finished：必要時 reload_db，失效快照並刷新目前頁"]
```

匯入來源由 `ScanPanel.mode` 決定：`jar`（mods 資料夾）只掃 jar，`build_options` 一律傳 `include_pack_content=False` 並隱藏 `pack_row`；`pack`（模組包資料夾）掃 jar 並依 `pack_row` 讀取 KubeJS／FTB Quests；`zip`（翻譯 ZIP）見下文。路徑標題、提示與未選路徑的狀態文字集中在 `MODE_PATH_TEXT`。`scanner._scan_pack_content` 以 `discover_pack_roots(..., include_parents=False)` 找模組包根目錄：只看所選路徑本身與底下（最多 4 層），不把上層目錄當候選，所以模組包版本（`pack_scope`）一定來自所選路徑之內；KubeJS／FTB 流水線頁沿用預設 `include_parents=True`。FTB 的 SNBT 結尾多餘的 `}` 由 `walk_snbt_file_tolerant` 在記憶體忽略後解析（原檔不改，問題紀錄 `snbt_trailing_braces_ignored`）；輸出前驗證仍用嚴格的 `walk_snbt_file`。翻譯 ZIP 模式選資料夾時同樣會掃描模組包（`ScanOptions.translated` 時譯文改用所選來源標記）；翻譯來源只有譯文時由 `scanner._match_existing_pack` 以 `pack_scope_match.match_existing_scope`（`TranslationDB.pack_entry_keys`）對到 key 重疊度達門檻的既有模組包（可以不只一個），相符條目經 `keep_existing_originals` 只補譯文：各模組包英文相同的每一份都補，英文不同的只補進重疊度唯一最高的一份（否則不補，問題 `translation_original_differs`），沒有任何模組包有的 key 不匯入（問題 `translation_without_original`），帶英文的項目只歸在唯一最高的一份（否則不匯入，問題 `translation_pack_ambiguous`），英文與該份的既有原文不同時也不匯入（問題 `translation_original_differs`）；對到的包含輸入自己的身分時，由 `carries_translation` 判斷內容是否為譯文，是譯文（原資料夾就地翻譯後再匯入）同樣只補譯文，否則照一般匯入。選單一 ZIP 檔時由 `scanner._scan_pack_content` 先用 `pack_archive.extract_pack_members` 把 `kubejs`、`config/ftbquests/quests` 抽到暫存目錄再掃（模組包身分為 `zip_pack_scope`；整體解壓縮上限用完即停止）；這時一般 ZIP 掃描以 `ScanOptions.exclude_kubejs_pack_lang` 略過會被抽出的 KubeJS JSON 語系，避免重複匯入，其餘情況（資料夾內的 ZIP、關閉模組包掃描）KubeJS 語系仍照一般語系讀取，但與一般語系分開分組（`scanner._group_members`），不互相配對。模組包來源分析後、寫入前若已取消，不寫入條目與掃描紀錄。`ScanPanel._on_mode` 切到 ZIP 時把 `jar_tr_row` 改為「讀取模組自帶 zh_cn」（`SwitchRow.set_label`；zh_tw 固定匯入），`rules_row`、`cn_row` 只在 `jar_tr_row` 開啟時可用（`_refresh_zip_rules_row`），切回時還原；mods 模式的 `cn_row` 依 `jar_tr_row` 由 `_refresh_jar_convert_row` 鎖定。jar 之外，選項「包含 KubeJS／FTB
Quests」會透過共用的 pack source scanner 讀取 `kubejs` 與
`config/ftbquests/quests`，並沿用 `scan_ingest.py` 的預覽／實際匯入分類。腳本只做
靜態字串辨識，沒有 JavaScript 執行；每筆來源以相對路徑與 selector 保存於
`entry_origin`，因此同名檔案不會互相覆蓋。動態文字、語言 key 參考與解析失敗會進入
內容處置紀錄，不會產生假條目。KubeJS 語系（`ClientEvents.lang` 與 `kubejs/assets/<namespace>/lang/*.json`）裡值為空字串或只有空白的字串不是可翻譯條目，不會建立；掃描只把它的精確來源登記到 `stale_origins`，重掃時移除該來源的 origin。`kubejs_lang`、`ftb_quest_lang`、`ftb_quests` 與
`kubejs_script` 不會被當作一般 Resource Pack lang；回寫分別交給 KubeJS Lang、FTB
config 與 KubeJS script pipeline。
匯入選項「沿用其他版本已審核的相同譯文」（`reuse_row`，預設開啟）決定掃描完成後是否執行跨版本沿用，結果顯示在統計卡下方的摘要列（`reuse_row_summary`）。

語系檔存在但不是有效 JSON 時，同一個 jar 的其他內容照常匯入，該檔列入內容處置紀錄（`invalid_lang_json`）與掃描日誌，失敗統計卡顯示檔數（`unparsed_lang`）。沒有英文的語系檔只檢查能否解析，用另一份讀取額度；讀不到時記為 `unused_lang_not_checked`，該 jar 列為部分完成並在日誌顯示檔數，不影響同一個 jar 的其他內容。內嵌 jar 只走訪 `META-INF/jarjar/`、`META-INF/jars/`，以及 `SELF_LOADED_ARCHIVES` 列出的路徑（由模組自己的程式載入、不在標準位置）；掃描、JAR 提取與預覽共用同一份清單。

寫入前 `_check_pack_version` 以 `read_pack_identity` 讀所選資料夾與上一層的模組包描述檔（`manifest.json`、`modrinth.index.json`、`mmc-pack.json`、`minecraftinstance.json`、`instance.cfg`），把名稱、遊戲版本與載入器寫進日誌。遊戲版本與選擇的版本前兩段不同（例如選 26.1、模組包是 1.21.1）時不開啟資料庫也不寫入，摘要帶 `version_conflict`；使用者改選版本，或對同一來源與版本再按一次「開始掃描」才照樣寫入。預覽只記警告。沒有描述檔、描述檔版本互相矛盾或匯入翻譯 ZIP 時不阻擋。

取消掃描時 `cancel_clicked` 只呼叫 `session.request_cancel()`，等待目前處理中的檔案停止。

預覽也會把每個項目分成新增、補入新來源譯文、已存在略過、原文已變動、補上原文：分類規則在 `scan_ingest.py` 的 `ingest_groups`（原文已變動時除了 `record_src_change`，實際寫入的 `DbIngestTarget.record_variant` 還把新原文與這個項目隨附的譯文登記成條目的其他原文，預覽的 `PreviewIngestTarget` 不寫入），實際寫入用 `DbIngestTarget`、預覽用 `PreviewIngestTarget`（`TranslationDB.scan_preview_target` 只讀資料庫；還沒有資料庫時全部算新增）。預覽把這次掃描已「新增」的條目與譯文記在記憶體，後面的 jar 會像實際寫入一樣看到前面 jar 新增的內容，所以預覽與開始掃描的數字相同（jar 平行讀取、完成順序不固定，同一條目分散在多個 jar 且譯文不同時，兩次掃描各自的分類可能不同）。卡片說明在預覽時標示「預覽（未寫入）」（標題不變，避免截斷）；後台記錄的每個 jar 與最後一行摘要都用 `ingest_counts_text` 的同一組欄位。

### 條目校對與儲存

```mermaid
flowchart TD
    A["選取條目（select_entry：清單立刻標示、編輯區暫停用，背景讀 entry_detail 與影響預覽）"] --> B["編輯框輸入譯文（pending_text）"]
    B --> C["按「儲存」→ EntriesPanel._save → entry_writes.save_entry"]
    C --> C2{"譯文與原文的特殊字元不一致？（needs_format_ack）"}
    C2 -- 是，第一次 --> C3["只顯示提醒，不寫入；同一段文字再按一次才放行"]
    C2 -- 否或已確認 --> D["捕捉 entry、db、text、_flagged_batch 與同步旗標"]
    D --> E["run_write 在背景執行 db.save_manual 與來源優先序檢查"]
    E --> F["run_task 排回 entry_save_result.apply_save_result"]
    F --> G{"有錯誤？"}
    G -- 是 --> H["依 validation、database、unexpected 分類顯示提示"]
    G -- 否 --> I{"self.db() 仍是同一個物件？"}
    I -- 是 --> J["machine_drafts.resolve_flagged：新譯文已生效、與原文特殊字元一致，且 batch 與條目身分皆相符才移出 AI 異常清單"]
    J --> K["after_data_change：由上層背景快照保留頁碼、捲動與選取位置重載，並通知 ModDbView._on_entries_changed"]
    I -- 否 --> L["僅顯示結果，不改動畫面狀態"]
```

條目校對的畫面執行緒不查詢資料庫：

- **翻頁**（`kit.Pager`）只換頁碼，走 `ModDbView._on_entries_filter_changed(page_only=True)` 的背景快照；Pager 立刻標示目標頁、清單變暗並顯示「正在載入第 N 頁…」，worker 只讀當頁條目、詳情與智慧校對標籤，不重算版本／模組／來源選項。連點頁碼時較舊的結果因請求已改變而被丟棄，只套用最後一次。
- **選取條目**時 `EntriesPanel._select_ticket` 前進：被點的列立刻標示、編輯區停用（載入中不能編輯上一筆的內容，此時輸入事件被忽略，不會把上一筆內容記成新條目草稿），`entry_detail` 與影響預覽在背景讀取；結果到達時 ticket 已過期（又點了別筆，或清單被新快照取代）就丟棄。
- **輸入譯文**只立刻更新儲存／審核按鈕；格式差異、Minecraft 預覽與影響預覽（`compute_impact`）在停筆 `EDIT_DEBOUNCE_SECONDS` 後才重畫，影響預覽由背景查詢，輸入或條目又變了就丟棄。
- 儲存、還原與審核都經 `entry_writes.run_write` 在背景寫入，畫面執行緒只套用結果；寫入後的清單重載由上層背景快照完成（`prepare_reload_after_change` 保留頁碼、捲動位置，原條目消失時選同一位置的下一筆）。

背景資料庫快照即使在儲存完成後才抵達，也必須只更新條目清單、篩選選項、審核標籤與統計，不得重設使用者正在編輯的譯文。`EntriesPanel` 以條目身分（類型、版本、模組、鍵）保存編輯框相對於資料庫值的 resident 草稿，並記下輸入時的原文；`apply_refresh_snapshot` 套用新快照前先收集目前差異，`_show_editor` 優先還原該草稿。草稿會在資料庫身分改變時清除，或在儲存回呼確認編輯框仍等於剛寫入的值時清除；儲存後繼續輸入的內容會保留並明確提示尚未儲存。

### 完整歷史與回復

```mermaid
flowchart TD
    A["記錄卡按「查看完整歷史」→ open_history"] --> B["HistoryDialog._load：run_read 背景執行 db.history_page"]
    B --> C["event_card：操作、來源、差異、封存與來源條目、不能回復的原因、原始紀錄"]
    C -- 把譯文帶入編輯器 --> D["關閉視窗並填入輸入框，不儲存"]
    C -- 回到操作前／後 --> E["背景執行 db.preview_history_restore，顯示 restore_preview"]
    E -- 返回歷史 --> B
    E -- "確認回復（problem 有內容時停用）" --> F["entry_writes.run_write：db.apply_history_restore 在寫入交易內重算預覽碼"]
    F -- 相同 --> G["after_data_change 重載條目，視窗回到清單"]
    F -- "HistoryRestoreError（資料有變動或不能回復）" --> H["不寫入，提示原因並回到清單"]
    F -- 資料庫錯誤 --> I["整筆交易回復，提示並寫後台 log"]
```

- 視窗固定顯示開啟當時的條目；編輯區換了條目，或資料庫裡的條目身分、原文已經不同時，「帶入編輯器」會拒絕並提示。查詢與回復也一樣：原文在開啟視窗後被匯入更新時，不預覽、不寫入，要重新整理。
- 讀取結果以 `_generation` 比對，視窗關閉或重新查詢後才到的結果會丟棄；寫入結果一律提示。
- 封存沒有啟用、曾停用或異常時，`archive_note` 在清單上方說明歷史可能不完整。
- 回復規則與限制見 [使用說明](../user-guide/mod-translation-db.md) 的「完整歷史與回復」。

### 資料庫切換與背景快照失效

`EntriesPanel._sync_database_identity` 是資料庫身分 transition 的共通入口；身分改變時，`reset_editor_for_database_change` 必須一起清除人工草稿、選取／詳情、編輯框、機翻 `entry_ids`、機翻 `drafts`、批次世代與審查預覽。這個清理也適用於從未知身分恢復為實際資料庫，避免相同 entry id 在不同 SQLite 資料庫間重用 resident state。

`ModDbView` 的完整 Entries 快照與 filter-only 快照都帶有資料庫身分和 `db_generation`。在套用邊界由 `_validate_entries_snapshot` 檢查請求身分、快照身分、目前 panel 身分及資料代次；身分不符時清除舊 scope、重新載入資料庫並重新查詢，資料代次不符時丟棄晚到結果並重新查詢。只有通過驗證的快照可以更新清單、選項、source scope、審核標籤與統計；舊快照不得把上一個資料庫的來源範圍或批次條件套用到目前畫面。

資料清理由總覽頁的「資料清理」按鈕開啟 `CleanupDialog`（`cleanup_dialog.py`，服務層 `moddb_cleanup_service.py`）。選擇版本時 `_refresh_overview` 在背景呼叫 `cleanup_overview`，依類型與類別顯示該版本可清理的筆數（只讀，換版本時舊結果作廢）；`_export` 呼叫 `export_cleanup_report` 寫出 JSON 檢查檔，檔名由服務層 `export_cleanup` 取唯一名稱（同一秒匯出兩次、或使用者已編輯過的檔案都不會被覆蓋），內容先寫暫存檔再整個換過去。檢查檔記錄格式 `mod-db-cleanup-v2`、類型（`rule` 或 `protected`）、版本與資料庫身分（`meta.cleanup_db_id`）；格式、類型、版本、身分不符，或 `id` 不是正整數、`id` 重複、`delete` 不是布林值的項目一律拒絕或略過。

**掃描迭代造成的重複鍵**：`CleanupDialog` 的「掃描重複鍵」開啟獨立的 `DuplicateCleanupDialog`。核心只把指南／Patchouli 檔案鍵套用既有語系路徑正規化；同版本、同模組、同類型、同正規化鍵且原文相同的候選才列為可安全合併。翻譯來源內容衝突、原文不同、跨版本或跨模組的項目只列為需人工確認，不會自動合併。掃描匯入時若只有唯一別名且原文相同，也會重用既有條目，避免日後再建立第三筆；已有多個別名時則保持保守，交給清理功能處理。

重複鍵視窗的掃描範圍可明確選擇**遊戲版本、模組與內容類型**（全部、Guide 或 Patchouli）。開啟視窗會先做一次唯讀預覽；切換任一範圍後，舊預覽立即失效，必須按「預覽／重新掃描」才能重新建立可套用計畫。結果以卡片列出狀態、模組／類型、規範化鍵、原文與實際來源路徑；「可安全合併」與「需人工確認」分開標色，人工候選會顯示翻譯衝突或原文不同的原因。預覽 token 同時綁定資料快照與版本／模組／類型範圍，避免把不同範圍誤當成同一份計畫。這樣可以先縮小到單一版本／模組／類型核對，再執行合併，不必從一個扁平清單猜測範圍。

**預覽與刪除的契約**：`_preview` 呼叫 `preview_cleanup`（在 `_read_snapshot` 的一致讀取內重新檢查檔案內標記要刪除的項目），得到的 `CleanupPlan.token` 是檢查檔內容、資料庫身分、版本、類型、可刪條目與各自完整資料狀態的 SHA-256。`_apply` 把這個 token 交給 `apply_cleanup(path, expected_token)`，核心在寫入交易內重新計算同一份計畫，token 不同就丟 `CleanupPlanChanged`、不刪任何東西，要求重新預覽。畫面端在換版本（`_on_version`）、換檢查檔（`_on_report`）、重新整理清單、匯出或刪除後都作廢預覽結果；`_apply` 另外確認預覽時的資料庫、版本（`CleanupPlan.version`）和目前選的檢查檔都沒變。

**每個項目的檢查**（`_item_problem`）：條目存在、版本與類型正確、類型／模組／鍵值與檢查檔一致、原文雜湊相同、目前規則仍判為「不該收」，而且目前類別和檢查檔記錄的類別相同（類別變了要重新匯出）。

一般檢查檔不列入、也不會刪除有譯文、生效譯文或歷史紀錄的條目。這些「符合規則但已有譯文或歷史」的條目（總覽顯示的「另有 N 筆」）由「匯出已有譯文的項目」按鈕另外處理：`_export` 帶 `with_translation` 時呼叫 `export_protected_report`。每筆標記 `has_translation`，列出所有來源的譯文（來源代碼與 `source_catalog` 的名稱、`zh_tw`、`zh_cn`、checker、審核狀態、是否為生效來源、是否被截斷）和最近幾筆歷史，並帶 `_translation_states` 算出的完整狀態指紋（條目、所有來源譯文、生效譯文與歷史每個欄位的 SHA-256）。`apply_cleanup` 對這類項目要求指紋與匯出時一致（否則略過為「譯文或歷史已變動」）；`has_translation` 只在 `protected` 類型的檢查檔有效，一般檢查檔裡標這個旗標的項目會略過。

**預設 `delete`**：類別在 `STRONG_CATEGORIES`（`multiblock`、`meta_key`、`placeholder`、`lang_key`，看結構就能確定）時，只有人工來源的譯文或歷史含中文才預設 `false`；其他類別（包含指南的 `license`、`name_list`、`key_value`、`code`、`data`、形狀推測的 `not_text`、`code_value`、`no_letters`、`field_name`，以及語言檔的 `blank_source`）只要任何來源的譯文或歷史含中文就預設 `false` 並加上 `review` 說明，由使用者確認後再改成 `true`。`CleanupReport` 區分 `exported_total`（檢查檔列出的筆數）、`default_selected`（預設刪除）與 `review_required`（待人工確認），畫面三者並列顯示。

`blank_source` 是語言檔裡原文為空字串或只有空白、且生效繁中譯文為空的條目；只匯入翻譯 ZIP、已有繁中譯文的「原文未知」條目不算。條目可能仍有簡中或其他來源的譯文，所以它不是強類別。清理候選清單依資料世代與 `CLEANUP_RULES_VERSION` 快取在資料庫內；判定規則（`entry_cleanup_category` 與它使用的 `text_sniffer` 規則）改變時要遞增該版本，舊清單才會失效。

刪除（`apply_cleanup`）在單一交易內把整批存進 `cleanup_batch`（含譯文、生效譯文、歷史與沒有外鍵的 `src_change` 原文變更紀錄）再刪除。還原（`_revert`）呼叫 `revert_cleanup`，回傳 `RevertResult`：原編號還沒被用掉就沿用，被用掉就改用新編號並重新對應子表的 `entry_id`；譯文的 `revision` 還原成快照當時的值；生效譯文依目前優先序重算；原位置已有同一條目（重新掃描出來）的項目不覆蓋，保留為待還原並列在 `RevertResult.conflicts`，批次要全部還原才設定 `reverted_at`，進度記在 `meta` 的 `cleanup_restored:<批次>`，可以重試。`CleanupDialog._load_batch_info` 用 `cleanup_batches` 列出所有尚未完全還原的批次（新的在前），`batch_dd` 選哪一批就還原哪一批。

重複鍵合併使用獨立的 `duplicate_merge_batch` 快照，不與刪除垃圾條目的批次混用。預覽 token 包含所有候選、條目狀態與翻譯衝突判定；套用時在同一個 SQLite 交易內重新計算，資料在預覽後變動就拒絕。合併前保存條目、翻譯、生效譯文、歷史與原文變更紀錄；復原前會比對合併後 survivor 的狀態，若使用者已修改就只回報衝突、不覆蓋新資料。這個流程的驗收必須同時核對原文、鍵值、翻譯來源、生效文字、歷史與復原後筆數，不能只看合併後的數量。

**清理的確定進度**：資料清理與重複鍵清理的匯出（一般與已有譯文）、預覽、刪除／合併、還原都顯示確定進度，不用不定長度的進度條。服務層與核心的對應函式（`export_cleanup`、`preview_cleanup`、`apply_cleanup`、`revert_cleanup`、`preview_duplicate_cleanup`、`apply_duplicate_cleanup`、`revert_duplicate_cleanup` 與核心的 `cleanup_candidates` 等）都接受選用的 `progress`，回報 `PhaseProgress`（第幾階段、共幾階段、階段名稱、已處理、總數）。每個操作的階段數與名稱固定（例如清理預覽三階段：讀取條目、計算狀態指紋、檢查有無譯文與歷史；刪除五階段；重複鍵合併六階段），核心以 `OperationProgress`（`operation_progress.py`）管理：每個階段各自從 0 計到該階段的筆數，階段內 `done` 單調遞增、結束時補滿（階段內資料已消失或被略過的筆數補算），進度條只在階段內前進、不會倒退，也不編造百分比。階段沒有工作可做時（例如掃描結果命中資料世代快取）不回報該階段，下一階段仍用自己的編號，所以畫面上編號可能直接從「第 2／N 階段」開始。寫入路徑（刪除、合併、還原）在原本的單一 ATOMIC 交易內由同一個執行緒回報，不拆交易，callback 只排程不碰畫面，取消行為不變。畫面端 `CleanupDialog` 與 `DuplicateCleanupDialog` 的 `_progress_reporter` 用 `throttled_progress`（`progress_reporter.py`）節流（同一階段內最多每 0.1 秒一次，階段開始、結束與換階段必報），`_show_progress` 在視窗已關閉、操作已結束或已被新操作取代（`_op_token` 不符）時略過，並顯示「第 2／3 階段：讀取條目 1,200 / 8,000 筆」（只有一個階段時省略「第 n／N 階段」）。

人工審核走 `ReviewScopeController`（`review_scope_dialog.py`）：先過 `entry_writes.needs_format_ack`（譯文與原文的特殊字元不一致時，同一段文字要再按一次，儲存與審核各自確認），`confirm` 以 `run_read`（`background_read.py`）在背景呼叫 `preview_manual_review`，查詢期間「審核」按鈕停用並顯示「查詢中…」（`_set_previewing`，成功、被拒絕、失敗、無法啟動或已換條目都會恢復原標籤），結果回到畫面執行緒後才顯示影響範圍（又按一次或已換條目時丟棄舊結果）；確認視窗內有「同步審核其他版本」開關，預設沿用編輯面板的同步開關，切換時同樣在背景重算範圍、只更新這個視窗；確定後 `execute` 以 `entry_writes.run_write` 呼叫 `review_manual`。批量審核由 `BulkReviewDialog` 負責：選一個版本、模組、類型與一個「目前生效來源」（模組、類型與來源都可選全部），預設只審核格式檢查通過的條目、不同步其他版本；從條目頁開啟時，會把目前版本、模組、類型與目前生效來源預填到對話框，但不會自動產生預覽或執行，仍須使用者按「產生預覽」。`_preview` 呼叫 `preview_bulk_review` 產生預覽（每頁 50 筆，可逐筆排除）：找出符合條件的條目是單一 SQL，沒有可量測的進度，只顯示「正在找出符合條件的條目…」並維持不確定進度；開啟同步時接著分批查其他版本快照，`progress(done, total)` 回報後狀態改為「正在整理 N / M 筆…」並顯示確定進度（`_show_preview_progress`，每秒最多 10 次，已過期、已關閉或已結束的預覽不更新）；`_confirm` 呼叫 `execute_bulk_review`，完成後可用 `_revert`（`revert_update`）整批還原；還原是單一交易，沒有可量測的進度，只顯示「正在還原本次批量審核，請稍候…」與不確定進度，並停用預覽、還原與關閉按鈕。來源選「全部來源」時，後端以 `source=None` 涵蓋所選版本／模組的所有目前生效來源。選項改變時舊預覽立即失效；確認時資料庫會重算範圍，與預覽不同就拒絕並要求重新預覽。批量審核或還原完成後，對話框若仍開啟會重新查詢「仍有未審核候選」的模組／來源選項，因此剛完成的模組會立即消失、還原後會立即恢復；外層 EntriesPanel 與其他 Mod DB 頁籤則走共通資料變更失效流程。審核只標示審核狀態，不改變生效來源：編輯面板以 `source_chip`（來源）與 `review_chip`（人工已審核）兩個標籤並列，條目列表與來源譯文列表同樣分開顯示；「審核狀態」篩選與「目前生效來源」篩選互相獨立、可組合。

條目編輯器的「解除人工審核」只在目前生效譯文標為「人工已審核」時顯示（包含舊資料相容的 `legacy_unknown`）。它以畫面上的譯文、來源、審核者與狀態執行 CAS；成功後保留譯文與來源、只改成未審核，並新增 `review_unmark` history，所以仍可從歷史還原。寫入在背景執行（`run_write`），按下後按鈕先停用；完成後由 `entry_writes.after_data_change` 保留頁碼與捲動位置重載。若資料庫在操作前已被其他流程更新，CAS 會拒絕並重載條目，不會清除新的審核結果。

#### AI 智慧校對（本地候選）

智慧校對的新批次先以共用 planner 依目前 DB 快照規劃：可選擇沿用**目前遊戲版本**先前的結果：由新到舊讀取可解析的 JSON manifest，只取目前選取的條目，直到每個條目都找到可重用的結果為止（上限 `REUSE_MAX_RUNS` 份、`REUSE_MAX_CANDIDATES` 筆，含其他版本最多完整解析 `REUSE_MAX_MANIFESTS` 份批次檔；排序仍會讀每份批次檔開頭的時間），所以輪流校對多個模組也不會重送；只有完整 CAS 快照、local context、provider 與 model 相容的 `applied`／`no_change` 結果才可跳過；缺少 provider/model metadata 的舊歷史在指定模型時保守地不重用；每個批次記錄校對規則指紋（`smart_review_rules.py`：提示詞、語系補充與回應格式），指紋不同或沒有指紋的 AI 結果、數字或方向與原文衝突的 AI 建議都重新送審，已套用與已拒絕的人工決定不受影響，筆數顯示在預估文字（`rules_changed_count`）；以不同規則續跑的批次會清空指紋；`ready` 保留為待人工審查，不計入「AI 不用修改」。最新批次若只有 `request_failed`、`pending` 或 `cancelled`，會在同一個讀取上限內繼續往回找較舊的有效結果。執行前預覽與真正執行使用同一套 planner，但為避免大量候選建立 context，預覽只比對 CAS 欄位，結果是可重用數量估算；真正執行仍以完整 local context/CAS 驗證為準。預覽期間會依序顯示目前候選、同版本歷史 JSON 與比對階段，避免大量資料讀取時看起來沒有反應。

歷史卡片上的「繼續未完成校對」會先讀取**該卡片的單一 `run_id`**，以確認視窗顯示版本、範圍、模型、批次大小、原批次／已處理／待續跑筆數與狀態分布；模型和每批筆數都是可編輯輸入，不寫死在 UI。確認後才切換到「執行」分頁並顯示可見提示，再驗證原 provider/model，以原 `run_id` 重新預檢目前有效來源、revision、local context 與人工快照；provider 初始化成功後才會在同一個跨程序寫入鎖內取得批次所有權並改成 `running`，避免初始化失敗或雙重續跑留下錯誤狀態。續跑先快速比對 CAS 欄位；未變更候選沿用 JSON 已保存的 context，只有條目快照真的變動時才重建 local context。已完成且快照仍有效的候選保留，`pending`／取消／請求失敗及人工修改造成的失效候選才重新入列，範圍外候選維持排除並記錄原因。恢復不會把 `applied`／`rejected` 轉回 `ready`，舊結果會留在 `attempt_history`，配額耗盡、授權失敗、未真正送出與實際送出的候選分開記帳。
續跑確認資料套用到執行頁後，版本、模組、類型、來源、搜尋、原上限與模型／每批輸入會與該 `run_id` 的快照一致；初始範圍查詢若晚到會被丟棄，不得把畫面改回舊選擇。執行 log 會先列出確認的批次、模型與輸入，範圍重新驗證完成後再列出實際原批次、既有處理與本次待處理筆數。續跑進度同時顯示累計總進度與本次新增處理量，剩餘時間只依本次新增處理量計算，並從範圍準備完成後開始計時。

智慧校對的本地證據（同 key、術語表、同文、`@` 前面模組名稱的 lang 退路）只採用與候選來源語系相容的已審核列（`_LocalContextBuilder._locale_ok`），官方 Minecraft 術語只用於 en_us 或語系未知的候選；未知語系的參考不相容，KubeJS 腳本與 FTB 任務結構語系未知時以 en_us 比對。

KubeJS／FTB 項目的本地證據：同模組包沒有的已審核術語，會退回 `@` 前面模組名稱的已審核 lang（`smart_review_context._lang_name_fallback_context`），只補同包沒有的原文、譯法不唯一者不提供，最多 6 筆。補相鄰鍵的證據（`smart_review_escalation.adjacent_key_context`）先只讀相鄰範圍的（id, key），依「父鍵／子鍵／手足 → name／title／description／tooltip 等欄位優先 → 共同前綴 → 鍵名」排序後取前 12 筆，再為被選中的條目讀英文與譯文，不受同父鍵手足數量或插入順序影響。

智慧校對的第一次判斷若回覆 `needs_context`，同一批次內會補上相鄰鍵證據（`smart_review_escalation.adjacent_key_context`：父鍵、子鍵、同父鍵手足，含它們的英文與譯文；同 key 與同文雙胞胎條目不算相鄰，已審核譯文優先，其次非 AI 的未審核譯文並標示 `unreviewed`，都沒有則只留英文；AI 自己產生且未審核的譯文不附）後只對這些條目再問一次；通過同一組 strict 驗證才會取代原結果，請求失敗則維持第一次結果。第一次請求的 payload 不變，所以歷史重用不受影響；模型引用的相鄰鍵會寫進 reason，不放進 `evidence_ids`（已保存的 context 不含相鄰鍵）。採用第二次判斷時會記下相鄰鍵的指紋；之後的新批次要沿用時，`adjacent_evidence_is_stale` 發現相鄰鍵已不同就只重送該條目，沒有指紋但理由引用了相鄰鍵的舊紀錄也會重送。執行前的預估不查這一項。仍缺資料的條目（例如沒有任何描述的設定選項名稱）維持「需補 context」，這是預期結果。

批量審核開啟時先顯示預填範圍，再以維護型背景查詢建立有未審核候選的模組與類型清單；模組、類型與目前生效來源三個選單互相縮減，只列出在其他選擇下仍有未審核候選的選項（例如選了模組後，類型清單只剩該模組有未審核候選的類型）。選擇變更時在背景重算，查詢結果依資料世代快取。智慧校對執行分頁同樣在背景載入只列有未審核候選的模組與來源，模組切換只重用已載入的映射，不重新查詢整個資料庫。這些都是範圍預填與選單過濾，不會自動產生預覽、掃描或開始執行；切換條件時舊的晚到查詢結果會被丟棄。範圍選單背景工作若因頁面卸載而無法回傳，只結束自己的 loading 標記，不得清掉同一對話框後續已開始的審核 busy 狀態。

Mod DB 的資料清理／還原也是資料庫變更：完成回呼會經 `ModDbView` 的共通失效入口，遞增資料世代、清除待套用快照，刷新目前可見頁籤並把隱藏頁籤標記為待刷新；不能只重繪總覽，否則條目列、分頁、選取詳情或批次範圍可能暫時保留已刪除資料。

條目校對工具列的「智慧校對」開啟 `SmartReviewDialog`，視窗分成「執行」「審查」「歷史批次」三個分頁，以 `Segmented` 切換；「審查」分頁再以 `Segmented` 切換逐筆與批量模式。

審查對話框使用較大的響應式內容區，逐筆與批量工具列都可收合，讓原文、譯文、草稿與 AI 說明保有足夠檢視空間。開啟批次時只先以背景工作載入目前選擇的審查模式；切換到批量模式才以背景工作載入候選分頁，避免隱藏的批量面板重複讀取，也不阻塞分頁切換。

- **執行**（`SmartReviewRunPanel`）：沿用 EntriesPanel 的版本、模組、kind、目前生效來源與搜尋條件，另有校對模型、上限與每批筆數；模型由設定中的第一個啟用選項帶入，但執行頁與續跑確認視窗都可直接輸入，批次大小由設定帶入但可編輯。開啟或變更範圍後在背景以唯讀快速預估顯示「範圍候選、歷史重用後估算送 AI 的筆數與約幾批」；這個預估只比對 CAS 欄位，不建立完整 local context，不能當成實際送出數量。預估文字（候選筆數、歷史規劃）的更新只重畫這兩段文字，不重畫整個視窗；搜尋條件、上限與模型的輸入不觸發 Flet 的自動整窗更新，停筆 0.3 秒後才重新預估。上限與模型不影響候選範圍，變更時只重讀歷史規劃，不重數候選筆數；範圍（版本、模組、類型、來源、搜尋）變更時才重數候選。範圍又變了或視窗隱藏時，進行中的候選計數與歷史規劃查詢會被中斷（結果本來就不會顯示）。視窗的資料庫身分（`SmartReviewContext.db_identity`）在畫面執行緒取得，世代值用 `TranslationDB.cache_generation_nowait`（另用一條唯讀連線讀已提交的值），寫入或長查詢佔著共用連線的鎖時也不會卡住畫面。按「開始智慧校對」後，執行前會以相同 scope、目前版本的歷史與完整 local context 重新建立 `EXACT_EXECUTION` 計畫，並以精確計畫的數量建立 run record；執行 log 與 run metrics 的精確計畫／實際 API 數量才是權威。候選依來源語系分組、每個請求只含單一語系，所以每一組最後一批可能比設定的批次大小短；自適應批次大小只會因真正的失敗（超過輸入預算、回應被截斷或結構錯誤）縮小，語系分組造成的短批次不影響後續批次，預估批數也依語系分組各自進位（`_planned_batch_count`）。每批預設值、API 安全上限與歷史 JSON 分片大小由設定頁「智慧校對」區塊的 `smart_review.default_batch_size`（預設 20）、`smart_review.max_batch_size`（預設 50）與 `smart_review.storage_chunk_size`（預設 200）控制。本次處理上限輸入 `0` 代表不限；每批筆數仍必須大於 `0`。按「開始智慧校對」後設定欄位鎖定，畫面顯示進度條、已處理筆數、預估剩餘時間、有效／無效／請求錯誤統計與逐批執行紀錄（`LogView`，可只看警告與錯誤）；每批紀錄會分開顯示搜尋準備、配額等待、API、解析、驗證、JSON 寫入與 retry backoff 耗時，並即時記錄 batch start、Smart Review 外層 attempt、底層 network attempt、HTTP／timeout／connection 錯誤分類、Retry-After 與恢復事件。結束後再顯示 selection、planning、prompt、API、配額等待、retry backoff、解析、驗證、寫入與 total 的 monotonic timing、結果分類與 validation error 分布，並可「前往審查候選」。
- **背景執行**：校對由頁面層級的 `SmartReviewJob` 持有（`job_for_page`），以 `TaskSession` 登記到任務管理，所以頂列任務膠囊會顯示進度；關閉視窗只停止畫面輪詢，不會中斷校對，重新開啟時 `attach` 會接續顯示進度與 log，完成時若視窗已關閉會以提示訊息通知。同一時間只允許一個校對在執行。停止按鈕只停止後續批次，已送出的 API 回應返回後由核心寫入 `partial` 或 `cancelled`。
- **審查**（`SmartReviewReviewer`）：每頁只顯示一筆候選，「上一筆／下一筆」就是換頁；預設只看「可套用」佇列，沒有可套用候選時改看全部，也可依狀態（已套用、已保留原譯文、需補 context、無效等）篩選，篩選器會顯示各狀態筆數。位置欄可直接輸入 1-based 筆次後按 Enter 跳轉，例如輸入 `20` 顯示第 20 / N 筆。目前譯文卡與 AI 建議卡以 `text_compare.text_control` 互相比對：不可見字元顯示為標記、與對方不同的字元標色，卡片下方由 `compare_chips` 補上標籤與「差異：」說明；原文卡只標記不可見字元。可編輯草稿欄不套用任何標記，套用與儲存一律使用原字串。左側是英文原文、目前譯文與來源、AI 建議、理由與可展開的本地證據，右側是可編輯草稿、格式診斷與動作按鈕。不能操作的按鈕會變灰並說明原因；草稿有格式問題時不能儲存或套用，避免 service 把候選鎖成 `invalid_format`。換筆前會自動儲存格式正確且有修改的草稿，套用或保留原譯文後會更新統計並顯示佇列中的下一筆；同一篩選範圍的換筆會重用已取得的總筆數；載入某一筆時，同一次唯讀查詢會一併取回前後各一筆並預載，換筆優先顯示預載的候選而不再開資料庫，套用或保留之後的狀態統計與下一筆也在同一個連線內讀取；背景載入期間鎖定導覽以避免快速連點造成並行查詢，且每次載入都有請求序號，較舊的非同步結果晚到時會被丟棄，不會覆蓋較新的筆次或篩選；套用成功後會重載目前條目頁並保留選取項目，讓左側條目旁的來源／審核標籤同步更新。
- **批量審查**（`SmartReviewBatchReviewer`）：每頁顯示 25 筆候選，`kit.Pager` 切換頁面，勾選狀態以候選 `ordinal` 保存所以可跨頁選取。「原文」「目前」「建議」三列（`build_batch_text_line`，`compare=True`）同樣以標記顯示不可見字元，目前與建議互相標出差異，維持最多 3 行加省略號；AI 理由與問題類型列維持純文字。預設顯示 `ready`，沒有可套用候選時改顯示全部狀態；「全選本頁」保留格式問題候選供批量保留原譯文，「全選全部可套用」則背景載入完整篩選範圍，只選取格式診斷通過的項目；另有「全選全部可覆蓋」載入所有 stale 候選，只選取有草稿且格式通過者。批量套用／保留／覆蓋前都顯示確認視窗，執行時由 `apply_moddb_smart_review_batch_from_path` 逐筆沿用 CAS，顯示即時進度並允許停止後續項目；「批量覆蓋已過期」是獨立且明確的動作，會先以 `realign_smart_review_candidate` 將 JSON 的 `current_zh_tw` 快照更新成資料庫目前譯文，再以人工編輯 CAS 套用草稿／AI 建議，資料庫在對齊後再次變更或已有人工審核的項目會略過。完成後摘要區分已套用、已保留、過期／不適用、格式問題與失敗，成功結果會重載條目頁的來源／審核標籤。

逐筆審查會在原文、目前譯文及人工編輯欄位上方獨立顯示 AI 理由與問題類型，本地證據可展開查看；批量候選卡也會直接顯示理由與問題類型。批量首次載入、重新整理與批量操作後才更新整批狀態統計，單純換頁只讀取當頁候選，以避免反覆顯示候選分頁載入並減少唯讀查詢。批量載入候選分頁、「選取全部」與「選取全部已過期」都是單次唯讀查詢、無法得知進度，因此載入期間顯示不確定進度條與狀態文字並停用批量按鈕，載入完成或失敗後收起。

審查導覽的同步邊界：切換到「審查」分頁時，分頁立即顯示，尚未載入的批次資料由背景工作讀取；從「歷史批次」或執行結果開啟審查時，兩個審查面板在共用批次摘要讀取期間顯示「正在載入批次…」（`show_run_loading`），並作廢先前批次未完成的讀取；逐筆審查的上一筆／下一筆、位置跳轉與狀態篩選，以及批量審查的狀態篩選與 `kit.Pager` 換頁，仍在使用者事件內同步讀取當頁。鄰近候選預載、全選完整範圍與真正的批次套用／保留／覆蓋也維持背景執行。審查面板以請求序號丟棄晚到結果，避免快速切換範圍或批次時舊資料覆蓋新畫面。

審查中的批次就是背景正在執行的批次（`SmartReviewJob` 執行中且 `run_id` 相同）時，`SmartReviewDialog` 以 `PollerHandle` 輪詢（`_poll_review`，間隔 `_REVIEW_SYNC_SECONDS`）：任務進度（階段、已處理、有效、無效、請求錯誤）改變時呼叫 `sync_review_panels`，讓逐筆與批量面板重新讀取目前批次的狀態統計與清單，不必手動重整或重開頁面；批次結束後再補同步一次最終狀態。正在操作的面板不被洗掉：批量面板有選取、讀取中或動作進行中，逐筆面板有進行中的動作或尚未儲存的草稿編輯時（`can_auto_sync` 為假），這一輪略過，下一輪再試。離開審查分頁或關閉視窗會停止輪詢。批量面板的「重新整理」除了更新自己，也會讓逐筆面板重新讀取，兩個模式的數量保持一致。

智慧校對歷史的重新整理與「載入更多」使用背景工作；切換分頁先顯示「正在讀取批次清單」，完成後才更新卡片，讀取失敗會保留在歷史分頁顯示錯誤。背景結果仍受視窗世代、資料庫身分與 request sequence 保護。
- **相同原文去重**：選取候選時，同版本、同模組、同種類、英文原文與用途（`usage_key`，語言檔的單詞才看 key）相同，且目前譯文、生效來源與審核狀態也相同的條目只留第一筆，其餘不送模型、不進審查清單，它們的 id 記在代表候選的 `twin_entry_ids`，所以 `smart_review_candidates` 回傳的筆數可能少於範圍內條目數。套用代表條目時（`apply_smart_review_candidate` 與 `apply_smart_review_manual_edit` 的同一個交易內）由 `_apply_smart_review_twins` 只對 `twin_entry_ids` 內、且狀態仍與代表條目套用前相同的條目寫入同一份譯文（所以以搜尋字串等條件限縮的批次不會寫到範圍外的條目），每筆各自新增 `smart_review_apply` history（note 為 `run=<id>; twin_of_ordinal=<n>`，可用條目 history 還原）；已有人工審核列的條目不覆蓋。目前狀態不同的同文條目各自成為候選。
- **人工編輯套用**：除了可套用（`ready`）以外，已套用、已保留原譯文、需補 context、AI 認為不用改、無效、格式不符與已過期的候選都能在審查分頁直接編輯並套用。載入這些候選時先呼叫 `realign_smart_review_candidate` 把快照對齊目前資料庫，畫面顯示的「目前譯文」就是現況；草稿起點依序取已存草稿、AI 建議、目前譯文（已套用則直接取目前資料庫值）。按鈕顯示「重新套用」（已套用）或「套用修改」，走 `apply_smart_review_manual_edit`：只覆蓋同一個來源 6 的未審核人工列並新增 `smart_review_apply` history，成功後候選一律標為已套用，可用條目 history 還原。草稿與目前譯文相同時回報沒有變更；對齊後資料庫又被他處修改（含英文原文）時先回報「已變更」、重新載入這筆且不改候選狀態，格式檢查使用交易內的最新原文；既有人工已審核列不會被覆蓋；格式不合格、空白，或沒改過而且數字、方向與原文衝突的 AI 建議不能套用，也不會把候選鎖成 `invalid_format`。譯文已寫入 SQLite 但批次 JSON 狀態回寫失敗（重試 3 次後）時回傳 `state_sync_failed`，畫面提示譯文已寫入、可由條目歷史還原；SQLite 不回滾，下次載入批次時 `reconcile_applied` 依 history 的 `applied_batch` 補回已套用，不會重複套用。這些狀態不提供儲存草稿與保留原譯文，未套用的修改換筆後不保留；舊版 SQLite 批次不支援人工編輯套用。
- **批次與批量結果的標籤**：執行頁結果、歷史頁狀態膠囊與視窗關閉後的提示訊息使用同一份批次狀態標籤（完成 em、部分完成與已取消 gold、意外中斷與失敗 red）；批量審查結果摘要把每筆結果歸入已套用、已保留原譯文、略過、失敗其中一類，「完成 N / M」的 N 等於四類加總，未預期的結果碼也計入略過而不會漏算。
- **條目列狀態標籤**：條目校對的每一列與右側詳情，會以 `smart_review_mark_chip` 顯示該條目在**最近一次批次**的處理結果（已套用、保留原譯文、AI 不用改、需補 context、無效、格式不符、已過期；待審查的 `ready` 不標記），tooltip 帶批次編號與驗證原因。標記由 `TranslationDB.smart_review_marks` 在載入條目頁的背景快照中取得，取得前會先以 SQLite 套用紀錄對帳最近批次（僅在 `history` 最大 id 變動時才執行），所以批次狀態回寫失敗後不必先開智慧校對也能看到已套用；只完整解析最近一份可解析的批次檔（其餘批次只讀檔頭的開始時間，並以修改時間與大小快取），結果每個資料庫目錄只保留一份，換頁只多做檔案 stat；`candidates` 不是清單的損壞批次會記錄警告並略過，改用次新批次；套用後重載條目頁即同步更新。條目校對篩選列另有「智慧校對（最近批次）」下拉（全部、有處理結果、已套用、無效／格式不符、已過期、需補 context、AI 認為不用改、已保留原譯文），選擇後以 `EntryFilter.smart_review` 只列最近一次批次中處於該狀態的條目，可與版本、模組、來源、搜尋等條件疊加；沒有批次或沒有符合的條目時清單為空。
- **歷史批次**（`SmartReviewHistory`）：以卡片列出最近的批次（時間、模型、範圍、處理與有效／無效／錯誤筆數），資料庫標記為執行中但實際沒有在跑的批次顯示「可能已中斷」；「開啟審查」直接載入該批次，也可展開「進階」貼上 `run_id` 開啟。批次清單在切到這個分頁時才讀取與繪製，開啟視窗本身不讀歷史。新批次與候選存放在資料庫旁的 `.smart_review` 目錄，不增加翻譯 SQLite；小批次維持 `<run_id>.json` 單檔，大批次使用 `<run_id>.json` manifest 加上 `<run_id>.chunks/*.json` 分片，更新候選時只原子重寫受影響分片。舊版單檔 JSON 仍可讀取；套用時才把正式翻譯與 audit history 寫入 SQLite。

模型輸出先經嚴格 JSON、具體 `reason`、證據 ID、決策值與 `translation_issues` 驗證，再寫入該批次 JSON。候選含可追溯的 `db:<entry_id>`／`official:<key>` local context；同 key reference 另外要求英文原文相同，Patchouli／Guide／Advancement 會取得同模組 reviewed lang 術語，衝突證據會降為需人工判斷。

```mermaid
flowchart TD
    A[條目校對按「智慧校對」] --> B[SmartReviewDialog]
    B --> C[執行分頁：唯讀估算筆數與批次]
    C --> D[SmartReviewJob 背景分批呼叫本地 AI，進度與 log 即時顯示]
    D --> E{嚴格驗證回應}
    E -- 通過 --> F[保存 reason／evidence／no_change／needs_context／ready]
    E -- 回應格式錯誤 --> G[保存 invalid]
    E -- API 失敗 --> H[保存 request_failed]
    F --> I[審查分頁：每頁一筆，人工編修草稿]
    I -- 保留原譯文 --> J[rejected，不改翻譯]
    I -- 儲存草稿 --> K[draft_zh_tw，不改翻譯]
    I -- 套用 --> L[CAS 比對完整快照與 manual row]
    L -- 成功 --> M[SRC_MANUAL 未審核＋history]
    L -- 變動／已審核人工列 --> N[stale，拒絕覆蓋]
    I -- 非 ready 狀態：對齊現況後編輯 --> O[apply_smart_review_manual_edit 覆蓋同一人工列]
    O -- 成功 --> P[已套用＋history，條目列標籤更新]
    O -- 變動／已審核人工列 --> Q[只提示並重載，候選狀態不變]
```

「套用」只新增或更新來源 6 的未審核人工譯文，原 AI／其他來源列保留；不會自動標記人工已審核。套用前會再次驗證條目身份、effective 值、revision、既有 manual 快照與格式，成功後可從該筆 `smart_review_apply` history 使用既有還原流程回復。格式診斷只協助人工檢查，術語準確率需使用人工標註 evaluator，不能用格式通過率代替。

#### 學名候選掃描

`SpeciesCandidateDialog` 開啟時先顯示預填的版本／模組／類型／來源，再以維護型背景作業建立模組、類型與來源選單；三者互相縮減，只列出在其他選擇下仍有學名候選的選項，選擇變更時在背景重算，不會同步掃描資料庫。切換範圍只清除舊掃描結果，使用者仍須按「掃描候選」才會執行掃描；關閉視窗後的晚到選項結果會被丟棄。

```mermaid
flowchart TD
    A["條目校對按「掃描學名」"] --> B["SpeciesCandidateDialog"]
    B --> C["scan_species_candidates 以品質篩選取出目前版本／模組／類型的候選"]
    C --> D["is_species_candidate：格式判斷＋key 學名提示"]
    D --> E["顯示候選、模組、類型與鍵值"]
    E --> F{"按哪個操作？"}
    F -- "查詢／重試" --> G["lookup_species 查快取／Wikipedia"]
    F -- "查詢全部候選" --> H["SpeciesBulkLookup 在背景逐筆查詢；頂列任務顯示進度，可按停止或從任務取消"]
    F -- "開啟條目" --> I["關閉視窗並 EntriesPanel.select"]
    G --> J["顯示中文名稱、找不到或可重試的失敗"]
    H --> J
```

進階篩選的「品質狀態 → 疑似學名文字」（`QualityFilter` 的 `species_name`）用同一組規則在條目清單列出疑似學名條目，不需開啟對話框。對話框預設只收 key 帶有 `latin`、`scientific` 等提示（或值含 ×、var.、subsp. 記號）且格式像學名的條目；勾選「包含沒有學名 key 的候選」才退回只看格式。候選數量不設上限，對話框以頁碼切換（每頁 50 筆）；掃描時學名快取裡已有確定結果的候選（查到名稱或查無）直接顯示，「查詢全部候選」只查其餘的；查無的列有「再查一次」，以 `refresh` 略過快取重新連線。種以下的名稱查無時，列上附上一層物種的名稱（`parent_name`／`parent_value`），只供參考；上一層查詢限流或失敗時改顯示失敗原因，批次查詢也會依 `SpeciesLookup.rate_limited`／`SpeciesLookup.failed` 停止或累計連續失敗。候選的完成狀態看 `SpeciesLookup.complete`：原名稱確定查無但上一層還沒查過或查詢失敗（`parent_resolved` 為 False，例如重新啟動後快取只有原名稱的查無）時，該列顯示「補查上一層」，「查詢全部候選」也會把它納入，只補查上一層物種，不重查原名稱。
進階篩選的「大括號詞彙 → 含 {單字}」（`EntryFilter.has_brace_word`）只依文字比對原文與目前生效譯文（`{[^0-9@} ]*}`），不經品質旗標；`{0}`、`{}`、`{@pagebreak}` 不算，可與其他條件並用。

「查詢全部候選」交給頁面共用的 `SpeciesBulkLookup`（`species_bulk_lookup.py`，用 `bulk_lookup_for` 取得）執行：它有自己的 `TaskSession`，頂列任務膠囊顯示進度並可取消。查詢中對話框多一個「背景執行」：收起視窗、只退訂事件，查詢繼續進行；「關閉」會停止查詢再關閉視窗。「開啟條目」與 Esc 等非按鈕關閉都視同背景執行。完成或停止時以提示訊息回報摘要。重新開啟對話框時接回進行中的查詢與它的候選範圍；查詢期間不能重新掃描或逐筆查詢。遇到限流或連續 `MAX_CONSECUTIVE_FAILURES` 筆失敗會自動停止。掃描與單筆查詢的結果在視窗關閉後會被 generation 丟棄。查詢結果只更新學名快取，不會自動改寫翻譯。

條目校對右側建議區有第三個分頁「學名」（`SpeciesSuggestion`）：目前條目原文像學名時，顯示學名快取中的中文名稱與「套用」（只把名稱帶入譯文框，不儲存）；還沒查過就顯示「查詢維基百科」，失敗顯示「重試」。上次查詢是暫時性失敗時（`retry_needs_refresh`），「重試」與對話框的「重試」、「查詢全部候選」都略過快取重新連線，所以「再查一次」逾時後的重試不會被舊的查無紀錄擋下；「補查上一層」仍走快取，不重查已確定查無的原名稱。背景批次查詢每查到一筆，這個分頁就重繪，目前條目的結果會即時出現；分頁自己的查詢結果（包含「再查一次」的失敗）優先；只有快取在那次查詢之後又被更新，且更新後查到名稱，或已完整（查無且上一層物種也有結果）而分頁的結果還是失敗或上一層待查時，才改顯示快取的結果。查無時顯示「再查一次」；有上一層物種的名稱時另顯示「套用參考名稱」，同樣只帶入譯文框；上一層還沒有確定結果時顯示「補查上一層」。從對話框按「開啟條目」會直接切到這個分頁（`EntriesPanel.open_species_entry`）。

查詢結果分為找到、查無（確定結果）與請求過於頻繁、連線失敗（可重試，不寫入快取）。批次查詢遇到限流、連續 3 筆失敗或使用者按「停止查詢」時停止，已完成的結果保留；失敗的候選列顯示「重試」。

記錄卡上的還原按鈕由 `_revert`（`entry_writes.revert_update`）處理。

**還原前核對身分**：歷史編號與條目編號在刪除後都會重複使用，所以畫面不能只記編號。`entry_detail` 讀取記錄時，以及批量審核、同文統一、跨版本沿用與掃描後沿用寫入時，都會記下還原憑據 `RevertTicket`：資料庫檔案、條目的類型／版本／模組／鍵／原文、那筆記錄的全部欄位，以及同一批次所有記錄、條目身分與原文的摘要（從畫面讀取、超過 2,000 筆的批次改記資料世代，之後有任何寫入就要重新整理）。`TranslationDB.revert_update` 在寫入交易內逐項核對，再還原同一批次的所有記錄與一併退回的審核標記。任何一項不同、任何一筆之後又被修改，或批次的部分記錄已移到封存時，丟出 `RevertChanged`，整批不寫入，畫面顯示原因。其他原文的還原同樣核對資料庫、那筆記錄與這份原文的譯文和記錄摘要（`revert_variant_history`）。只要回到單一來源的某一筆記錄，使用「查看完整歷史」。

#### 格式診斷顯示與進階篩選

條目校對、AI 修復審查與批次取代預覽共用同一份格式診斷：`analyze_format_diagnostics` 依條目種類的策略回傳 `FormatDiagnosticsResult`，畫面不自行判斷格式。批次取代預覽的前後比對（`format_quality_comparison`）在一般 token 類型、取代前後的譯文都沒有格式符號、自訂標記或色碼，且原文沒有 reset 碼時，結果只取決於原文：只分析一次，原文也沒有標記時直接判定沒有問題。

- 差異預覽的摘要、檢查表與原文／譯文高亮都讀同一份結果（`format_issue_rendering` 的 `diagnostic_label`、`diagnostic_spans`）。可計數的標記（佔位符、色碼、Patchouli 巨集、指南標記）各有一列，顯示原文數量、譯文數量與缺少／多出的處理建議。
- 缺少的項目在原文面板（金色底）、多出的在譯文面板（紅色底）標示（`highlight_targets`）。`&` 色碼與自訂標記只能確定部分位置時，標示全部候選並註明（`location_note`）。
- reset 碼數量可隨語序增減；不阻擋但需要看過的疑點（`advisory_items`：樣式重設、參數引用次數變動、參數順序調換、格式無法可靠解析、參數格式改為 %s、新增字面百分號；只有在每一種解讀都出錯時 printf 才算硬錯誤，無法確定的寫法一律歸為「格式無法可靠解析」，AI 重試不因這些提示消耗次數）以「需人工確認：【類別】…」列在問題之外，不觸發儲存／審核的二次確認。規則見 [Minecraft 格式碼文件](../developer-guide/minecraft-format.md)。
- 含 printf 參數（或只有 `%n`、`%%`）時，差異預覽下方有「顯示參數對應與模擬預覽」開關（`PrintfMappingPanel`）：展開才建立內容，列出兩側每個參數的編號、格式、引用次數與順序（引用編號不確定的標 `[?]`），並以可編輯的模擬值預覽兩側顯示結果；參數很多時只列出前 `MAX_ARGUMENT_ROWS` 個參數列與輸入框（其餘以預設值模擬），順序標示、判定訊息與預覽也各有上限（`MAX_ORDER_SPANS`、`MAX_GRADE_LINES`、`MAX_PREVIEW_CHARS`），超出的部分以「顯示其餘 N …」按鈕展開成一段可選取的文字；改模擬值或展開只重畫，不改譯文、不寫資料庫、不呼叫 AI；同一條目修改譯文時保留輸入的模擬值，換到原文不同的條目時重設。
- 進階篩選的「品質狀態」另有「參數順序調換（提示）」「參數引用次數變動（提示）」「格式無法可靠解析（提示）」「參數格式改為 %s（提示）」「新增字面百分號（提示）」「原文語系不確定（提示）」「外語原文與推定英文結果不同（提示）」，由品質旗標位元直接分頁，與「特殊字元不一致」互不包含。有推定英文原文的外語 KubeJS 條目只在兩份原文都沒有指出問題時才算「特殊字元相符」；只有來源差異的條目歸在「外語原文與推定英文結果不同」，清單列顯示提示圖示（未確認格式完全一致、不阻擋儲存），批次審核的「只收格式一致」也不納入。
- 外語來源的 KubeJS 條目有同 namespace 模組語言檔的英文對照時（`EntryRow.check_source`），清單狀態、篩選與人工儲存／審核的二次確認只認兩個原文都指出的問題（`entry_writes.blocking_format_issues`）；確認快照包含兩個原文，任一個改變都要重新確認。編輯框下方的提示只把共同問題列為不一致，只有一邊指出的項目逐項標明是哪個原文（`entry_source_pair`）；差異預覽的高亮仍以儲存的原文標示。規則見 [Minecraft 格式碼文件](../developer-guide/minecraft-format.md)。
- 譯文面板標題依內容顯示「目前譯文」「未儲存草稿」或「機翻 AI 草稿（尚未寫入）」（`editor_target_label`）。背景快照換掉目前條目的原文或譯文時重建編輯區：使用者打的草稿保留並提示資料已更新（`stale_draft_notice`），系統預填的機翻草稿讓位給新譯文。
- 機翻草稿（`MachineDraft`）記下產生當時的資料庫、類型、版本、模組、鍵、原文與來源語系，同組條目各記各的。預填前逐項核對（`machine_drafts.fitting_draft`）：不符時不預填，並顯示當時的譯文供查閱。結果來自另一個資料庫時，`machine_drafts.accept_drafts` 拒絕開啟清單並提示，機翻頁的結果保留；切回原資料庫仍可檢視。沒動過的預填不會變成人工草稿，「還原輸入」回到預填內容；使用者改過的內容照人工草稿保存。
- 儲存時再核對一次：資料庫檔案已換成另一個就不寫入，預填過機翻草稿的條目另外核對草稿的資料庫、條目與原文，並在寫入交易內核對來源語系（`save_manual(source_locale=…)`），不同就拒絕，輸入內容都保留。
- 批次機翻頁「檢視」旁的清單圖示開啟 `machine_draft_dialog`：直接列出這次未寫入的全部 AI 譯文與當時的條目、原文，不查資料庫、只供查閱。條目已刪除、已有譯文或換了資料庫時也看得到全文；存檔處理完的條目會移出。
- 背景快照後仍選取同一筆時，草稿清單或來源語系有變就重填編輯區（`machine_drafts.editor_is_outdated`）；清除清單後不會留下舊的預填。已有人工草稿時，內容剛好和機翻預填相同、或刻意清空，仍算人工草稿。
- 流水線的報告是 JSON，機翻草稿先由 `plain_summary` 換成「編號 → 譯文」，不含資料庫路徑。
- 草稿跟著條目身分，不跟著編號：編號改給別的條目後，草稿不會填進新條目，並提示原條目已不存在。原文在輸入之後改變時，第一次按儲存只提醒對照新原文，再按一次才寫入；資料庫的原文比畫面新時拒絕儲存，要先重新整理。
- Minecraft 預覽依條目種類與原文決定是否解讀 `&`（`ampersand_formatting`），顯示顏色、粗體、斜體、底線與刪除線。
- Patchouli `<link;分類;顯示文字[;start]>` 標籤只比對分類與 `start`，第三欄的顯示文字可翻譯。
- 指南的空行（只算內容之間，文字開頭與結尾的空行不計）、區塊前綴順序、硬換行與獨立成行的元件（整行只有 `<Tag/>` 或 `$(br2)` 這類不含文字的標記）沒有可計數標記，由 `FormatDiagnosticsResult.extra_guide_issues` 提供白話說明（例如元件被移動時說明是哪個元件、該放回哪裡），檢查表以「指南結構」列顯示並標明位置無法可靠判定。已有結構化診斷涵蓋的訊息不會重複出現。
- 進階篩選的起訖日可用日曆選取（`AdvancedFilters._pick_date`，繁體中文語系）；日曆回傳的 UTC 時間以 `picked_date` 換回本地日期，起訖兩個日期都選好才立即套用（只選一個時提示還需要另一個，不顯示錯誤）。「時間依據」為不限時間時，選日期會自動改用條目匯入時間，並在提示訊息說明。日期範圍查無資料時，清單空狀態與彈出提示會說明該時間依據實際有資料的期間（`AdvancedFilters.no_data_hint_text`，資料來自 `TranslationDB.time_data_range`）；查詢在背景執行（`run_read`），查詢期間空狀態先顯示「正在查詢資料實際落在哪段期間…」，結果回來時若篩選條件已改變或清單已有資料就丟棄；沒有背景排程的頁面同步查詢（`announce_no_data`）。不會自動放寬或改動使用者輸入的日期。
- 會影響結果範圍的篩選條件（模組、來源、類型、條目狀態、審核狀態、智慧校對狀態、搜尋與進階時間／品質）啟用時，模組、類型與目前生效來源選單會依相同條件縮減，類型選單也只列出在目前條件下確實有條目的類型；若目前選值在新條件下沒有交集，仍保留該選值並顯示空結果，不會清除選值後改查其他模組或來源。
- 排序旁的方向按鈕對每種排序依據有效：模組／鍵值預設遞增、日期排序預設遞減，切換後立即重新載入並跳出訊息；換排序依據或重設時回到預設方向。

### 批次機翻與異常清單

翻譯頁的範圍刷新只查詢未翻譯與可沿用筆數，畫面上的批次數是快速估算（標示「粗估」）；不會在每次版本或模組篩選變更時建立完整翻譯項目。同一範圍（版本、模組、類型、上限、是否沿用）按過預覽後，範圍說明改用預覽精確規劃的批數（「預覽規劃 N 批」）；範圍改變、開始執行，或範圍刷新得到的未翻譯／可沿用筆數和預覽時不同（其他操作改了資料）時回到粗估。按「預覽」或「開始機翻」後，服務層才依篩選後的項目、`cache_type`／`_batch_group`、session 與固定提示詞 token 重新執行精確批次規劃。

範圍列依序是遊戲版本、模組包版本、模組、類型與單次上限。單次上限逐字輸入時不重算範圍：停止輸入約 0.7 秒、或按 Enter 才重算筆數（`TranslatePanel._commit_limit`），輸入中不會被背景重載打斷。類型選單（`TranslatePanel.kind_dd`，`KindScopeDropdown`）列出該遊戲版本資料庫裡出現過的類型（`TranslationDB.kinds`），預設「全部類型」；換版本後選的類型不在新清單裡時退回全部。選了類型時 `TranslateOptions.kind` 讓未翻譯計數、可沿用計數、待翻列（`untranslated_entries`）、沿用其他版本（`reuse_from_other_versions`）與結束後的範圍計數都只算這個類型；背景範圍快照（`panel_refresh._load_translate_snapshot`）以請求中的 `kind` 計數並回傳 `kinds`。

範圍卡的開關「包含其他原文」（`TranslatePanel.variants_row`，預設關閉；不持久化，與「先沿用其他版本的相同譯文」一樣每次開啟預設）決定 `TranslateOptions.include_variants`：勾選後，沒有譯文的其他原文（`variants.UNTRANSLATED_SQL`：沒有任何非空譯文；候選列表 `variants.untranslated_rows` 與範圍筆數 `variants.count_untranslated` 共用這一份條件）也成為候選。候選列用負的變體編號（`moddb_translate_variants.variant_candidate_rows`，格式與條目相同，所以合併相同原文、分批、品質檢查都不必改），排在條目後面，只在條目已讀完時接上（`_load_merged_selection` 的 `load`）；與條目原文相同的其他原文合併成同一組、只送 AI 一次。翻完由 `TranslationDB.write_back` 寫回：原文與條目主原文不同時存成該條目的其他原文（來源 AI 機翻、不補其他版本、不動主原文與生效譯文），統計 `variant_written` 並計入 `written`。其他原文沒有可沿用的跨版本譯文，不受「先沿用其他版本」影響；品質檢查與條目相同（以這份原文對照譯文），不一致時不寫入，也不列進可在條目校對開啟的清單（負編號不是條目，`_record_quality_rejection`）。範圍筆數（`panel_refresh._load_translate_snapshot`、`TranslatePanel._refresh_counts`）、預覽的「此範圍仍未翻譯」與結束後的剩餘筆數（`count_scope_untranslated`）都把其他原文算進去。預覽與日誌的說明帶「其中其他原文 N 份」（`TranslateReport.variant_candidates`）。單次上限為 0（不限）時一律讀整個範圍，沒有未翻譯條目、只有其他原文的模組也在內；有上限時先讀條目的前綴，條目讀完才接其他原文。翻譯快取鍵不含原文，條目與它自己的其他原文共用同一個快取鍵、後寫入的覆蓋前一筆；取用快取時仍會比對原文，所以不會取錯譯文，只是另一方的快取會失效而重送。

```mermaid
flowchart TD
    A["按「開始機翻」或「預覽」→ TranslatePanel.start_clicked"] --> B["build_options 建立 TranslateOptions"]
    B --> C["launch_page_operation 執行 run_moddb_translate_service"]
    C --> D["open_database(create=False) 後 _select_rows"]
    D --> E{"reuse_other_versions 且非預覽？"}
    E -- 是 --> F["reuse_from_other_versions 沿用譯文（不呼叫 AI）"]
    E -- 否 --> G["_load_merged_selection 取得待翻列（有上限時讀前綴與相關模組）"]
    F --> G
    G --> G2["select_merged_rows 合併相同原文，上限套在送 AI 筆數"]
    G2 --> H{"預覽或無待翻列？"}
    H -- 是 --> I["寫入摘要後結束"]
    H -- 否 --> J["_translate_rows 分批送 AI（只送代表條目）"]
    J --> K{"translation_issues 特殊字元與指南標記是否一致？"}
    K -- 是 --> L["代表與同組條目放入 buffer，_flush_buffer 呼叫 db.write_back"]
    K -- 否 --> M["連同條目身分記入 report.flagged_entries，不寫入"]
    M --> N["結果檢視的異常按鈕 → ModDbView.open_flagged"]
    N --> O["EntriesPanel.show_flagged：核對資料庫後只列異常條目，身分與原文相符才預填 AI 譯文"]
```

相同原文只送 AI 一次（`app/services_impl/moddb_translate_merge.py`）：類型相同、內容模組識別相同（`content_mod_value`，KubeJS／FTB 語系不分模組包版本）、原文完全相同，且來源語系的批次身分相同（預設語系與無法確認的語系同一組，其他語系各自一組）的條目併成一組；語言檔（含 KubeJS）中不含空白的原文（`min`、`N`、` to`、單詞）意思取決於用途，分組鍵另外加上用途（`lm_format_policy.usage_key`）：鍵的類別是遊戲內容名稱（`NAME_USAGES`：方塊與物品同一類，流體、實體、效果、附魔、生態域各一類）以類別為用途，介面、提示與設定等其他類別只認同一個鍵。用途不同就各自送 AI（`merge_key`；規則固定，不隨短字串略過設定變動），送出的項目附上鍵（`build_payload_item` 的 `key` 欄位，系統提示詞附 `LANG_KEY_CONTEXT_PROMPT`）；帶前後空白的單字片段（中間沒有空白，且很短或整段是字母數字，例如 ` and `、` nand `，以及掃描補回的時間格式 ` %1$ss `；只看原文，不看目前的短字串設定，前後空白以 Unicode 空白判斷），AI 譯文寫回時改用原文的前後空白（`with_fragment_edges`，` and ` 譯成 `與` 時寫回 ` 與 `）。範圍說明的快速估算 `count_untranslated_merged` 用同一個規則分組。原文為空或只有空白的條目沒有可送 AI 的內容，`select_merged_rows` 不納入分組（不計入 `candidates`、`ai_items`）。每組依查詢順序的第一筆是代表條目，只有它送 AI；代表的譯文通過品質檢查後，同組條目以相同譯文一起寫回（`_write_back_items`），代表被品質檢查拒絕或回填原文時整組都不寫入；被品質檢查拒絕時同組條目也列進待人工確認，預填同一個譯文，計入 `flagged`。翻譯快取只記錄代表條目。單次上限算的是組數：沒有上限、或前綴會讀到範圍四分之一以上時，`_load_merged_selection` 讀出整個範圍再分組；其他情況先依查詢順序讀一段前綴（組數不足上限就加倍），再重讀這些組所屬命名空間（含所有模組包版本）的全部待翻列，結果與讀出整個範圍再分組相同，上限之內的組別即使同組條目排在後面也一併納入。`_select_rows` 與範圍估算 `estimate_scope_plan` 共用這個讀取。

`TranslateReport` 的 `candidates` 是涵蓋的條目數，`ai_items` 是實際送 AI 的筆數，`merged` 是合併掉的條目數；`written` 與 `remaining` 以條目計，AI 回傳、品質拒絕、回填原文與批次進度（「總進度」的分母是 `ai_items`）以送 AI 筆數計。有合併時，預覽日誌、開始時的 🔗 日誌、結束摘要（畫面與後台）、後台多行摘要都會寫出「相同原文合併」的筆數；預覽的「將送 AI 翻譯」卡片顯示 `ai_items`，「此範圍仍未翻譯」卡片的說明列出條目數與送 AI 筆數（`translation_preview_target_text`），實際機翻的「已寫入」卡片說明附上合併筆數（`translation_written_delta`）。背景範圍快照不建立項目，而是以 `TranslationDB.count_untranslated_merged`（依類型、內容模組識別、原文 `GROUP BY` 的組數）估算合併後的筆數，範圍說明在預覽前寫「相同原文合併後約 N 筆要送 AI」，並用它限制本次送 AI 的估算筆數（`translation_scope_text` 的 `merged_groups`）；這個估算不分來源語系、也不扣除可沿用的條目。同範圍預覽後改用預覽的送 AI 筆數與涵蓋條目數（`translation_scope_text` 的 `preview_counts`）。

### AI 修復既有譯文與逐筆審查

修復有兩種模式：`quality_mismatch`（來源譯文特殊字元修復）與 `same_source_ai`（舊 AI 同原文重翻）。先預覽、再確認、最後才送 AI。

修復與「1　選擇要機翻的範圍」共用同一組遊戲版本、模組與單次上限（`TranslatePanel.build_options`），AI 修復的快取寫入也遵循「每次寫入新快取分片」；「類型」與「先沿用其他版本的相同譯文」只影響一般機翻（修復在預覽中另有類型篩選）。修復卡片頂端以 `repair_card.SCOPE_HINT` 說明這點。

`quality_mismatch` 預設略過已審核的條目：「已審核」與全庫共用定義一致（`is_effectively_reviewed`，對應 `effective_review_sql` 的 `reviewed`／`legacy_unknown`，所以舊資料的人工譯文也算），任何來源都適用。預覽（`_limited_repair_snapshot`）、執行後的剩餘候選（`_remaining_candidate_count`）用同一條規則，預覽文字與結果摘要列出「略過已審核」筆數（`skipped_reviewed_candidates`）。開啟「連已審核的譯文一起修復」（`TranslateOptions.repair_include_reviewed`）後才把已審核條目送 AI；修復寫入後人工來源改為未審核，非人工來源在退回未審核會讓別的來源取代生效時保留原文。寫入時 `replace_translation_quality_mismatch` 以 `allow_reviewed` 在交易內再確認一次：沒開啟時，預覽後才被審核的條目以 `skipped_changed` 略過，「同步到其他版本」也不改寫其他版本已審核的列。逐筆審查的人工確認（`quality_repair_review`）不受此開關限制。

`quality_mismatch` 一律不處理原文不是可信英文的條目（`check_source.TRUSTED_SOURCE_STATUSES` 以外：外語來源的 KubeJS／FTB 任務語言檔、語系不明或多個來源語系不一致）：以外語原文重翻會讓譯文退化，即使同 namespace 有推定的英文對照也不送 AI。`iter_repairable_translation_entries` 不產生這些列，改呼叫 `on_untrusted_source`；預覽在套用單次上限前計數，預覽文字與結果摘要列出「略過原文不是英文或語系不明」筆數（`skipped_untrusted_source_candidates`）。寫入時 `replace_translation_quality_mismatch` 在交易內以 `trusted_source_sql` 再確認一次，預覽後來源紀錄改變的條目以 `skipped_changed` 略過。

```mermaid
flowchart TD
    A["批次機翻頁籤選擇修復模式，按「預覽候選譯文」"] --> B["retranslation_controller.preview"]
    B --> C["背景 _query_preview：preview_same_source_ai_retranslation_from_path（不呼叫 AI）"]
    C --> D["_schedule_result 排回 UI：apply_preview_result"]
    D --> E{"generation 與資料庫識別仍相同？"}
    E -- 否 --> F["丟棄舊預覽"]
    E -- 是 --> G["refresh_preview_cards 分頁顯示候選"]
    G --> H["按「開始修復」→ retranslation_controller.confirm 顯示確認框"]
    H --> I["TranslatePanel._start_retranslation 再次比對預覽與資料庫識別"]
    I --> J["launch_page_operation 執行 run_moddb_retranslate_service"]
    J --> K["quality_mismatch 時建立 review store run"]
    K --> L["_translate_snapshot 逐批呼叫 _run_repair_batch（內含 translate_batch_smart）"]
    L --> M["_finalize_batch_results → _finalize_result 驗證每筆結果"]
    M --> N{"驗證結果"}
    N -- 通過 --> O["_replace_candidate_translation（CAS 更新，保留歷史）"]
    N -- 不一致 --> P["_mark_flagged：保留舊譯文，append_item 寫入審查清單"]
    N -- 缺漏或格式錯誤 --> Q["_mark_failed：保留舊譯文"]
    P --> R["摘要 flagged 數，_on_repair_review_changed 更新卡片"]
    R --> S["結果檢視 → open_repair_reviewer"]
    S --> T["RepairReviewer 逐筆編輯草稿（_save_draft）"]
    T --> U{"格式檢查有問題？"}
    U -- 是 --> V["確認框：仍要套用才繼續"]
    U -- 否 --> W["_start_apply → run_task → apply_and_record_repair_review（worker thread）"]
    V --> W
    W --> X["replace_translation_quality_mismatch 驗證 revision 後寫入"]
    X --> Y["同組 matching_items 的其他條目一併套用，save_review_state 記錄 applied 或 stale"]
```

套用被拒絕時，`_diagnose_stale_review_item` 依資料庫現值分類原因並隨結果回傳（`stale:changed`、`stale:not_needed`、`stale:missing`；沒有可歸類原因時是 `stale`），畫面逐項說明：`changed` 現值與審查時不同、`not_needed` 現值已沒有格式問題、`missing` 找不到該列或資料庫已不是建立審查的那一個。現值已等於草稿（先前已套用過）時回傳 `already_applied`，狀態記為 `applied`。

逐筆審查的「保留中的舊譯文」與「未寫入的 AI 結果」兩張卡以 `text_compare.text_control` 互相比對（不可見字元標記、差異標色與 `compare_chips` 說明），只影響顯示，草稿欄與寫入值不變。「重新讀取」（`RepairReviewer._reload`）呼叫 `rebase_repair_review_item`：以資料庫現值取代審查項目記錄的舊譯文與 revision，狀態回到待審查、草稿保留，之後可再次套用；現值已沒有格式問題時不改審查資料。已套用或保留舊譯文的項目是完成狀態：草稿唯讀、不會降回待審查，按「重新讀取」只會提示要修改請到條目校對編輯。摘要與篩選把被拒絕的項目統稱「未寫入」，原因在項目畫面與提示訊息中說明。

### 批次取代

```mermaid
flowchart TD
    A["條目校對按「批次取代」→ open_batch_replace"] --> B{"清單含未寫入草稿？"}
    B -- 是 --> C["拒絕並提示先離開草稿檢視"]
    B -- 否 --> D["BatchReplaceDialog.open"]
    D --> E["輸入尋找與取代文字，選擇範圍與是否同步其他版本"]
    E --> F["_start_preview → db.preview_batch_replace（背景 TaskSession）"]
    F --> G["_sync_worker 讀取進度，完成後 _finish_preview 顯示 plan"]
    G --> H{"含品質惡化項目？"}
    H -- 是 --> I["必須勾選品質警告確認"]
    H -- 否 --> J["_open_final_confirmation"]
    I --> J
    J --> K["勾選最終確認後 _confirm_apply"]
    K --> L["db.execute_batch_replace（交易內重新檢查快照）"]
    L --> M["_finish_apply → EntriesPanel._after_batch_replace 重載並通知總覽"]
```

寫入前在同一個交易內只依條目 id 讀回預覽要寫入的條目（`TranslationDB._planned_changes_stale`），與預覽快照逐欄比對（舊譯文、來源、審核狀態、revision、人工譯文與原文都要相同），根條目另外要仍符合篩選條件；任一筆不同就整批拒絕並提示重新預覽。不重新掃描整個範圍，所以檢查時間只跟要寫入的筆數有關。範圍內其他條目在預覽後的變動（例如背景機翻新增的譯文）不會讓預覽失效，也不會被這次寫入，要納入就重新預覽。

可替換筆數達 `LARGE_REPLACE_THRESHOLD`（1 萬筆）時，最後確認視窗多一行 `batch_replace_scale_warning`：預估寫入秒數、寫入不可取消，期間正在執行的背景機翻可能因資料庫被鎖定而寫入失敗並停止，並建議先停止機翻或縮小篩選範圍。

跳過原因清單由 `_start_skipped_load` 以同樣的背景作業機制載入。

### 預覽與執行結果

同一個操作的預覽與執行結果用同一組欄位與用語，文字集中在 `operation_summaries.py`（純函式）；結果只多出寫入後才知道的數字，後台記錄與畫面訊息用同一段文字。

| 操作 | 預覽 | 執行結果 |
|---|---|---|
| 掃描匯入 | 新增／補入／略過／原文已變動／補上原文（卡片說明標「預覽（未寫入）」）；匯入後沿用的摘要列：沿用／衝突未處理／目標已審核保留（預覽不執行沿用，不顯示） | 同一組卡片與數字；沿用摘要只在實際掃描後出現 |
| 資料清理 | `cleanup_plan_lines`：檢查檔標記與可刪筆數、各類別筆數、已有譯文或歷史的筆數、逐項略過原因 | 同一組欄位（「已刪除」），提示訊息另附略過總數 |
| 批次取代 | `batch_replace_counts_text`：可替換、含跨版本、略過、品質惡化、品質混合變化（最後確認視窗用相同用語） | `batch_replace_result_text`：已替換＋同一組欄位（跨版本與品質筆數取自送出寫入的預覽計畫），另加被來源優先序遮住的筆數 |
| 批量審核 | 符合、納入、同步其他版本（其中改寫不同譯文） | `bulk_review_result_text`：納入、已審核、同步其他版本（附預覽筆數）、已被其他操作改動而略過 |
| 單筆人工審核 | 審核版本（含本版本，卡片說明「本版本＋同步 N 個」）、略過版本 | `manual_review_result_text`：已審核 N 個版本（本版本＋同步）、略過的版本 |
| 批次機翻 | 卡片標題標「預覽」：可沿用（估算）、將送 AI 翻譯（約幾批）、特殊字元不一致（執行後才檢查）、此範圍仍未翻譯 | 沿用、已寫入、特殊字元不一致、此範圍仍未翻譯（`scope_remaining`，完成的執行結束後重算；取消、中止或資料庫錯誤時不重算，改顯示本次未寫入筆數），說明列出本次未寫入筆數 |
| 譯文修復 | 符合條件的來源項目、本次處理來源項目 | 本次處理來源項目＋更新與各項略過 |

機翻頁四張卡在各模式的標題由 `translation_kpi_titles` 提供。

## 背景任務與 UI 更新

- 資料庫的讀取與寫入主要透過 `launch_page_operation`（`app/tasks/operation_registry.py`）執行；批次取代改由 `launch_batch_replace_job` 啟動。只有缺少 `run_task` 的精簡頁面（例如測試用頁面）才會在當前執行緒直接套用結果。
- 結果一律以 `page.run_task` 排回 UI 執行緒，worker 本身不操作 Flet 控制項。
- 掃描與機翻以 `_poll` 協程每 0.2 秒讀取 `TaskSession.snapshot()`；離開頁籤時 `will_unmount` 停止輪詢，切回來時 `resume` 接續。
- 批次取代對話框以 `_sync_worker` 輪詢，並以 `generation` 判斷結果是否仍有效。
- 更新範圍：`ModDbView`、四個頁籤、條目頁的篩選列／清單／編輯區／記錄都是更新邊界（`app/ui/update_scope.py` 的 `isolate`），頁面層級的 `page.update()`（狀態列、Key 輪詢）不會走進這棵樹；各處以 `update_regions` 只更新實際變動的區塊（頁籤切換更新分頁堆疊與目前頁籤，翻頁更新清單與頁碼，選取更新兩個清單列、編輯區與記錄）。事件處理函式沒有明確更新時，Flet 只會自動更新最近的邊界；確定沒有畫面變更的事件（全域按鍵、搜尋框逐字輸入）呼叫 `suppress_auto_update` 讓 Flet 略過這次自動更新。
- 對話框（批量審核、資料清理、學名、智慧校對、修復審查）本身也是更新邊界：內容只由自己的 `update_regions(dialog)`／`SmartReviewContext.update` 更新，頁面層級的更新（任務事件、Key 輪詢）不會走訪對話框內的數千個控制項；視窗尺寸隨頁面縮放時由 `app/ui/dialogs.py` 逐一更新視窗。
- 條目寫入（儲存、還原、審核、解除審核）完成後只顯示輕量的載入中提示，整個條目面板在背景快照套用後重畫一次；篩選列只在選項或選值改變時才重畫。
- 畫面執行緒連線上的統計快取寫入（`stat_cache`）不等待其他連線的寫入鎖；掃描或批次寫入進行時，畫面執行緒的讀取不會因此凍結。
- 條目清單列由 `EntryTilePool` 一次建好 50 列並原地更新內容（只改文字、顏色與 `visible`），翻頁不新增或移除控制項；連續點選時只重畫選取狀態改變的兩列。
- 寫入後重載套用時只更新內容有變的列（`EntryTilePool.set_rows` 回傳有變的列；超過 `MAX_ROW_UPDATES` 列改更新整個清單）；寫入完成先交出背景重載請求再顯示提示，儲存結果不另外重算影響預覽或重畫編輯區。
- 批次機翻的範圍變更（版本、模組、類型、上限）只更新筆數文字與有變的下拉選單（`TranslatePanel.flush_loading`／`flush_refresh`）；上限欄位逐字輸入只更新 `count_text`；工作結束後的範圍筆數交給背景快照。批次規劃用的 tokenizer 在 App 啟動時由背景預先載入（`warm_token_encoder`），第一次預覽不會讓事件迴圈停住。

## 禁止改寫的條目清單

清單可以是資料庫檔案旁的 `protected_entries.txt`（一行一個條目編號，`#` 之後是註解），或用 `tools/protection.py` 存進資料庫。
清單內的條目不能被任何操作改寫：
人工編輯、審核、批次、同文統一、智慧校對、AI 修復、機翻寫回、掃描匯入、跨版本沿用、清理刪除與復原都一樣。
檢查由 `ProtectedEntries` 在可寫連線上以暫存觸發器執行並指出條目；資料庫內的清單另有永久觸發器（`entry_protection.py`），
其他程式寫入時也有效。兩種清單都沒有時完全不影響寫入。狀態與維護命令見
[Mod 翻譯資料庫](../user-guide/mod-translation-db.md)的「保護清單」。

- 碰到清單內的條目時整個操作回復，不會只寫入一部分；錯誤訊息會指出條目編號。
- 寫入相同內容（例如重新掃描到一樣的譯文）不算改寫；替清單條目登記或刪除其他原文算改寫。
- 來源優先序的改變若會換掉清單條目的生效譯文或審核狀態，就不套用並指出條目；資料庫內的清單連同譯文、只換來源也不接受。
- 清單有看不懂的行時拒絕以可寫方式開啟資料庫，避免誤以為有保護。
- 清單在開啟資料庫時讀取，修改後要重新開啟才生效；資料庫內的清單變更後，已開啟的連線會拒絕寫入。直接用其他 SQLite 工具寫入不受清單檔限制。
- 資料庫內的清單異常，或和旁邊的清單檔不同時，拒絕以可寫方式開啟並說明原因。

## 狀態與資料

- `ModDbView` 狀態：`_db`、`_db_loaded`、`_db_sig`（資料庫路徑與來源優先序簽章）、`_data_revision`（資料變動計數）、`_panel_refresh_generation`、`_panel_refresh_needed`、`_pending_panel_results`。
- 背景載入使用唯讀連線（`open_database(create=False, readonly=True)`），並在套用前比對 generation、簽章與 `data_revision`。
- `EntriesPanel` 的 AI 異常清單狀態：`entry_ids`、`drafts`、`_flagged_batch`。每次 `machine_drafts.set_flagged` 會把 `_flagged_batch` 加一。
- 修復審查草稿存放在資料庫旁的 sidecar 檔（`moddb_repair_review_store.store_path`，後綴 `.repair-review.sqlite3`）。
- 從 `history`、`variant_history` 刪除的列由資料庫觸發器存進封存表（`translation_tool/translation_db/history_archive.py`）；封存結構異常時拒絕可寫開啟與寫入交易。
- 譯文變更的歷史紀錄存於資料庫 `history` 表，畫面上的還原以 `RevertTicket` 核對後整批進行（見 `translation_tool/translation_db/history_revert.py` 的 `revert_update`）。

## 錯誤處理

- 開啟資料庫失敗時，服務層回傳 `database_problem()` 的說明並呼叫 `session.set_error()`；總覽則顯示錯誤並保留頁面。
- 手動儲存：`ValueError` 顯示驗證訊息；`sqlite3.Error` 提示資料庫可能被鎖定；其他例外記錄後台 log。
- 機翻：單一批次經 `translation_issues` 判斷不一致的譯文不寫入，只記錄（指南條目另檢查連結目標、標籤與前綴）；寫入失敗最多重試 `DB_FLUSH_RETRIES` 次，仍失敗則停止後續翻譯。連續 `ABORT_AFTER_FAILURES` 筆未成功會中止，通常代表 API 金鑰或模型設定有問題。
- 修復：寫入時以 compare-and-set 比對舊譯文與 revision，資料已變動時記為 `cas_changed` 並跳過；審查套用時若版本已變動，該筆記為 `stale` 且草稿保留。
- 機翻日誌分流：畫面日誌每批只有一行（正常批次「成功 | 總進度」；有回填原文或品質不符時「寫入 N/M」與未寫入數量），後台 `[BatchResult]` 與最終摘要由同一份 `TranslateReport` 計數產生。品質不符的完整清單由 `moddb_translate_report` 寫入 `<logging.log_dir>/<YYYYMMDD>/quality-issues-<task_id>.json`（與 `app.log` 同一個資料夾）（依批次分組、相同項目去重並記錄出現次數、檔頭有中文欄位說明）與同名 `.csv`（Excel 表格版），畫面只顯示數量與檔案路徑；替換規則衝突明細（以翻譯器實際套用的規則計算）每天一份 `replace-rule-conflicts.json`（只偵測，不修改規則）。後台結束摘要為多行中文，完整明細在報告檔。回應契約錯誤（重複 id、id 不符、結構無效）只記後台 `[ResponseContractError]`（類型、批次大小、縮批前後、是否最終成功）。
- 機翻最終狀態：有品質拒絕、來源回填、MAX_TOKENS、契約失敗、未解決的品質 retry 時（範圍內仍未翻譯的筆數只是統計，不單獨觸發警告），摘要狀態為 `DONE_WITH_WARNINGS`；`TaskSession.status` 仍是 `DONE`，後台「任務結束」紀錄會同時標出摘要狀態。單筆超出安全預算的政策（原文回填、不寫快取與資料庫）只套用於帶 `_batch_group` 的 Mod DB 項目。單筆超限只比較項目本身與設定的硬上限（不含提示詞、session 歷史與學到的輸出預算縮放）；JSON 不完整時只有供應商回報 MAX_TOKENS 才記為 MAX_TOKENS，其餘記為回應格式錯誤。
- 取消：掃描、機翻與修復都以 `session.request_cancel()` 請求取消，已提交的批次保留。
- 輪詢或畫面更新失敗時 `_abort_polling` 會恢復按鈕並顯示「畫面更新失敗」，不會永久停在執行中。

## 條目詳情的其他原文

條目詳情（`app/views/moddb/entry_metadata.py` 的 `build_entry_metadata`，由 `entries_panel` 傳入來源目錄）在「鍵值相同、原文不同」時列出「另有 N 個原文版本（流水線專用）」：每份其他原文（`TranslationDB.entry_detail` 的 `EntryDetail.variants`，`variants.entry_variants` 依資料庫共用優先序挑每份的生效譯文，新的在前）顯示原文，以及譯文與來源，或「尚無譯文」；最多展開 `MAX_VARIANTS_SHOWN` 份、每份原文與譯文最多 `MAX_VARIANT_CHARS` 字，其餘收合成「另有 N 份較舊的原文未展開」，避免長段落把儲存與審核按鈕推到畫面外。這些譯文只供一鍵流水線與機器翻譯頁查詢，不是本條目的譯文，不影響上方的生效譯文。資料庫升級時 `schema._migrate_variant_backfill_v19` 呼叫 `variants.backfill_from_src_change`，把既有 `src_change` 登記成沒有譯文的其他原文（找不到條目或與主原文相同的略過，冪等）；與主原文只差大小寫或空白（`same_original`）、而且沒有任何譯文的其他原文，在開啟資料庫時由 `schema._purge_trivial_variants`（`variants.purge_trivial_untranslated`）刪除，因為這種原文的 AI 譯文會被 `write_back` 存到主條目，其他原文本身永遠沒有譯文，留著會讓批次機翻每次都重送。

條目詳情的「沿用目前譯文」（`entry_variant_actions.adopt_current_translation`）只出現在沒有譯文的其他原文旁、且條目有目前譯文時：按下後以 `entry_writes.run_write` 背景呼叫 `TranslationDB.adopt_current_translation_for_variant`，在同一個交易內檢查畫面上的譯文仍是目前生效譯文、其他原文仍存在且還沒有任何譯文（流水線剛寫入的 AI 譯文不會被蓋過）、`translation_issues` 沒有特殊字元差異，才用 `variant_edits.adopt` 寫成來源「人工」、未審核的其他原文譯文；被拒絕時只顯示原因並記後台 log，資料庫錯誤記 `log_exception`，背景無法啟動時也提示，成功後 `entry_writes.after_data_change` 重整並顯示「已沿用目前譯文給這份原文」。資料庫清理（`CleanupMixin._snapshot_entries`／`_restore_children`）與路徑別名合併（`DuplicateCleanupMixin._merge_duplicate_entry`）分別以 `variants.snapshot`／`variants.restore` 與 `variants.merge_into` 處理其他原文與譯文：刪除前存進快照、還原時以新編號寫回（舊快照沒有這兩張表則略過）、合併時併進保留的條目（與保留條目主原文相同的不搬，同一份其他原文只補缺的來源，同一來源譯文不同時保留條目優先，還原合併批次可找回被合併條目的那筆）。合併還原判斷保留條目有沒有被改動的指紋（`_duplicate_states`）對其他原文只納入內容（`variants.content_fingerprint`：原文、來源、譯文、審核狀態，不含編號與每次重掃都會更新的 `last_seen`），而且條目沒有其他原文時完全不加入，所以沒有這兩張表時建立的舊批次、合併後重掃的批次都能還原；合併後才在其他原文上新增譯文（例如按「沿用目前譯文」或流水線寫回）會被視為保留條目已被改動，還原時保留並報告衝突，不會靜默丟掉。

## 「其他原文」頁籤

頁籤排在「條目校對」之後，瀏覽鍵值相同、原文與條目主原文不同的內容（`VariantsPanel`，`app/views/moddb/variants_panel.py`）：左側清單、右側編輯區（`VariantEditor`）：上方把主原文與這份其他原文並排（`text_compare.text_control`，不同的字元紅底），下方編輯譯文、預覽，以及「翻譯建議」「修改記錄」。

- 總覽的「其他原文」卡片：數字是全部版本的其他原文份數，下方列出其中尚無譯文的份數（`variants.totals`）；「檢視」呼叫 `ModDbView.open_variants`，清掉模組、譯文狀態與搜尋（`VariantsPanel.reset_filters`，版本與草稿保留）後切到本頁籤。
- 篩選：遊戲版本（只列有其他原文的版本）、模組、譯文狀態（全部／沒有譯文／已有譯文，「沒有譯文」與批次機翻同一個 `variants.UNTRANSLATED_SQL`）、關鍵字（鍵值、模組、其他原文、主原文，按 Enter）；每頁 `PAGE_SIZE` 份，新建立的在前。
- 載入：頁籤自己負責，不走 `panel_refresh` 的共用快照流程（`moddb_view.SELF_LOADING_TABS`）。`VariantsPanel.reload` 以 `run_read` 在 worker 呼叫 `TranslationDB.list_variants`／`variant_versions`／`variant_mods`（`variant_listing.list_page`），結果排回畫面執行緒；每次請求遞增世代，較舊的結果丟棄；頁碼超出（資料變少）回到最後一頁。
- 過期：資料庫被寫入（`ModDbView._invalidate_database_snapshots`）時 `VariantsPanel.mark_stale`，目前就在這個頁籤時由 `_refresh_active_panel` 重新載入，在別的頁籤時回來才載入（`VariantsPanel.activate`）；離開頁籤時還在途中的載入由 `will_unmount` 丟棄並標成過期。切到頁籤時 `ModDbView.show_tab` 先送出分頁堆疊的顯示狀態，載入中也看得到頁籤。
- 選取與記錄：選取一筆後 `VariantsPanel._load_detail` 以 `run_read` 呼叫 `TranslationDB.variant_detail` 讀記錄、可還原編號與建議，較舊的請求丟棄；離開頁籤時還沒回來（或沒能啟動）的讀取會把頁籤標成過期，下次顯示時重讀。儲存後該筆若離開目前篩選，清單停在同一個位置的下一筆。
- 草稿：`VariantEditor` 以原文身分（`VariantTarget`：變體編號、版本、類型、模組、鍵值、原文）保存未儲存內容，切換選取與重新載入後保留；資料庫路徑改變時清除。編輯期間生效譯文被別處更新時，輸入框下方提醒。預覽依這份原文與類型解讀 `&` 色碼；輸入框下方列出特殊字元不一致與「需人工確認」，差異面板標明目前譯文或未儲存草稿。
- 儲存（`variant_actions.save` → `TranslationDB.save_variant_translation`）：空白拒絕；編號上已不是畫面那份原文（`VariantTarget`，儲存、審核、還原、刪除都比對）或畫面上的生效譯文過期時拒絕；生效中的人工譯文沒有變更時不寫入；寫成人工、未審核，必要時把其他來源的已審核標記退回（同一批次）；儲存後仍由優先序較高的來源生效時顯示提示。特殊字元不一致只提醒、不阻擋。
- 審核／解除審核（`review_variant_translation`）：只作用在已儲存的生效譯文；輸入框與譯文不同時審核按鈕停用。
- 還原（`revert_variant_history`）：只有 `variant_edits.revertible_ids` 列出的記錄有按鈕（每個來源最新一筆尚未還原、且內容仍是它寫入的結果）；原本沒有譯文的列還原成空字串。
- 刪除（`variant_actions.confirm_delete` → `delete_variant`）：確認視窗後刪除，譯文與記錄隨外鍵刪除；之後掃描到同一段原文重新登記。
- 沿用目前譯文：只在這份原文沒有譯文、而條目有目前譯文時出現；與條目詳情共用 `entry_variant_actions.adopt_for_variant`（過期與特殊字元不一致時拒絕並顯示原因）。
- 寫入共通：背景執行、進行中鎖住譯文輸入框、停用寫入與改輸入內容的按鈕（複製、帶入、還原輸入、套用建議不動作）；被拒絕顯示原因並寫後台 warning，資料庫錯誤寫後台 log；成功或過期都使所有快照失效並重新載入。
- 沒有其他原文或沒有資料庫時右側顯示說明；載入失敗顯示錯誤並在下次顯示時重試。
- 機器翻譯其他原文在批次機翻頁勾選「包含其他原文」；沒勾選時範圍說明列出未計入的份數（`excluded_variants`）。
