# KubeJS／FTB Quests 流水線（`kubejs_ftb_pipeline`）

入口：`app/views/kubejs_ftb_pipeline_view.py`。

側欄的「KubeJS / FTB 流水線」頁與任務翻譯頁的 FTB Quests、KubeJS Tooltips 分頁使用同一個元件與同一套流程。

這一頁是模組包根目錄 overlay 工作流，不是 Resource Pack 打包器。它沿用
`pack_sources.scan_pack_sources`、ModDB `TranslationDB` 與
`pack_output.export_pack_overlay`，因此不另建資料庫、也不執行來源內的 JavaScript。

## 使用流程

```mermaid
flowchart LR
  A[輸入路徑] --> B[有限深度來源辨識]
  B --> C{多個根目錄?}
  C -- 是 --> D[使用者明確選擇]
  C -- 否 --> E[預覽掃描]
  D --> E
  E --> F[隔離/正式 ModDB 同步]
  F --> G[既有有效譯文計畫]
  G --> H[staging overlay]
  H --> I[JSON/JS/SNBT 驗證與同 scanner 重掃]
  I --> J{驗證通過?}
  J -- 否 --> K[保留 manifest，不發布]
  J -- 是 --> L[原子發布 overlay]
```

## 根目錄與輸出契約

來源可直接選模組包根、`kubejs`、`config` 或解壓後的 wrapper。探索最多四層，
拒絕 symlink、junction 與其他 reparse point；多個候選不會取第一個，也不會合併。
輸出固定相對模組包根目錄：

```text
<overlay>/kubejs/assets/<namespace>/lang/zh_tw.json
<overlay>/kubejs/client_scripts/<relative>.js
<overlay>/kubejs/.minecraft-translate/
<overlay>/config/ftbquests/quests/<relative>.snbt
<overlay>/config/ftbquests/quests/lang/<target-locale>.snbt
```

`config/ftbquests` 與原始 `kubejs/*.js` 不會放入 Resource Pack ZIP。每次執行
會建立 `run_id`、`pack_scope`、kind 統計、問題明細、輸出計畫與驗證結果的
`manifest.json`（放在 app 資料根目錄的 `pipeline_runs/<run_id>/`，與 config、快取同一處，不會在來源或輸出目錄旁留下資料夾），並分開寫入 `metadata/source_mapping.json`、
`metadata/translation_plan.json`、`reports/scan_report.json`、
`reports/coverage.json`、`reports/execution.json`、`reports/format_issues.json`、
`reports/writeback_diff.json`。每筆來源 mapping 都包含 selector、source hash 與
overlay target path。手動步驟 2 的預覽使用 SQLite 唯讀連線；填了輸出目錄時會在系統暫存目錄完整產生與驗證 overlay（沒填輸出目錄就只預覽同步計畫）；正式執行先 staging，通過來源 hash、
selector、檔案格式與重掃驗證後才發布。

執行可選「完整掃描（非破壞同步）」或「增量同步（只處理來源 hash 變更）」。
兩者都使用同一套 scanner／ingest；完整模式不刪除有效翻譯，增量模式只略過已存在
且來源身份與 hash 完全相同的條目，仍會保留完整掃描 coverage。

## 介面與步驟

頁面版面與「一鍵製作」相同：左欄為「專案路徑」與「流水線步驟」，右欄為「執行狀態」與日誌。

- 專案路徑：讀取來源（模組包根目錄）。分析來源後，候選根目錄與 overlay 輸出目錄在一鍵執行的精靈中設定。
- 流水線步驟：每一步有獨立的「執行」按鈕。
  1. 分析來源：只做候選探索，不寫入。
  2. 預覽同步計畫：dry-run，唯讀開啟 ModDB，不寫入資料庫。
  3. 同步 ModDB：寫入來源條目與 manifest；不輸出 overlay 檔案。
  4. 輸出 overlay：正式發布，需先通過同一 scanner 的驗證。
- 一鍵執行（標頭金色按鈕）：開啟三步設定精靈（1/3 → 3/3）。輸出目的地（overlay 輸出目錄）與讀取來源一樣放在頁面的「專案路徑」卡，未填時，精靈最後一步的「確認並執行」會擋下並提示。
  1. 來源與來源類型：有效來源根目錄（多個候選時必須選擇）、同步模式（完整／增量）、
     KubeJS／FTB Quests 來源類型。未分析來源、多個候選未選或來源類型都未選時不能前進。
  2. 翻譯設定：「LM 翻譯待處理」開關（一鍵執行會直接翻譯並發布）與「讀取 zh_cn 語系檔」勾選（預設值取自設定 `translator.pack_read_zh_cn`，預設開；關閉後掃描來源時不讀 zh_cn，只用 en_us 與 zh_tw，只影響本次掃描，DB 內先前由 zh_cn 建立的條目與譯文照舊保留並輸出；第 3 步摘要會列出此選項）。
     「遊戲版本」只在這一步選擇一次，同時是 ModDB 版本與 LM 目標版本，不再有獨立的全域版本沿用開關。下拉只列資料庫已有的版本，不能手動輸入新版本；分析來源時會從來源資料夾或 zip 內的
     `manifest.json`、`modrinth.index.json`、`mmc-pack.json`、`minecraftinstance.json`、`instance.cfg` 偵測版本並預選。使用者自選的版本不會被之後的偵測覆蓋。未選版本時不能前進。偵測到的版本即使資料庫還沒有也會預選並列入選項（同步 ModDB 時才建立）。手動步驟（預覽／同步）也使用這裡選的版本，所以精靈不要求先填輸出目的地；輸出目的地未填時擋在最後一步。
  3. 確認並執行：列出以上設定，按「確認並執行」直接以 `dry_run=False, publish=True` 執行：
  掃描來源、同步 ModDB、LM 翻譯（若啟用），再於輸出目錄旁的 staging 產生 overlay，通過來源 hash、
  重掃描驗證後才發布。一鍵流程沒有獨立預覽；overlay 階段的各步驟（規劃、來源驗證、寫入暫存、重掃描、
  發布）都會寫進畫面日誌。

## 不輸出的譯文

未審核的 AI 譯文（AI 機翻、AI 補譯修正）數字或方向與原文明顯衝突時（`TranslationDB.is_untrusted_conflict`），不寫入輸出，
其餘照常輸出；條目列在報告與 manifest 的 `held_back`。模組包既有語系檔裡完全相同的舊譯文不刪改（可能是使用者自己寫的，也不一定有原文可以退回），只列在 `held_back_left` 提醒；重新翻譯或校對後再輸出就會換掉。讀不懂的既有檔案也列出，不影響發布。先前由本工具部署的鍵照部署紀錄還原。人工、模組自帶、匯入與已審核的譯文一律輸出。

## 部分輸出

預設任何一個來源檔有問題就整批不發布。精靈第 2 步的「允許部分輸出」（預設關閉）開啟後，
`export_pack_overlay(allow_partial=True)` 以「寫進同一個輸出檔的所有來源」為一組處理：

- 有問題的整組略過，其餘照常驗證並發布到 `<輸出目錄>-partial`，上一份完整輸出不受影響。沒有任何問題時仍發布到原輸出目錄。
- 略過的分類是 `source_missing`（來源檔不存在）、`source_changed`（內容與掃描時不同，或路徑變成連結）、
  `source_unreadable`（掃描時讀不到；選擇來源語系的同一範圍內有檔案或資料夾讀不到時，不輸出以英文以外語系為原文的內容）、`conflict`（內容衝突）、
  `unsupported`（格式不支援）、`verify_failed`（寫入後重讀驗證未通過）。每組都列出來源、譯文筆數、原因、下一步，
  以及其中有幾筆已由其他檔案輸出（例如任務語系檔合併成單一檔案）。
- 無法原樣寫回的 Component JSON 任務欄位（例如同一個鍵重複出現）、語系 JSON 裡格式不符的鍵維持原文並逐筆列出，同檔的其他文字照常翻譯。
- 資料庫不能用（設定的檔案不見、被占用超過 30 秒、損壞、版本太新、缺少必要的資料表或欄位）時，預覽與正式執行都停止並說明原因；設定指定的檔案不見時不會另外建立一個空資料庫。
- 發布時先把舊輸出改名為 `.<輸出目錄>.backup-<識別碼>` 再換上新輸出。程式在這之間被中止時，下一次正式輸出會先接回舊輸出（`_recover_interrupted_publish`）；有多份無法判斷時停止並列出名稱。
- 沒有任何內容可發布時視為失敗，不建立輸出目錄；逐檔原因仍寫進 `reports/format_issues.json`。
- 狀態為 `partial` 時，畫面狀態顯示「部分輸出」，摘要、manifest 與輸出目錄內的標記檔都會寫明不是完整翻譯。
- LM 翻譯失敗或整個來源目錄不存在時，仍然停止發布。

## 任務裡的文字元件

任務本體的 `title`、`subtitle`、`description` 可以是 Component JSON（例如可點擊跳頁的文字）。掃描時由
`translation_tool/core/text_component.py` 逐段取出玩家看得到的文字：`text`、`fallback`、`with`／`extra` 裡的文字，
以及 `show_text` 的滑鼠提示。每段是一筆條目，選擇器是 `<欄位>@json:<元件內路徑>`，所以同一句話連到不同頁面時各自獨立。
同一個元件的幾段在同一批送給模型時，提示詞會依畫面順序列出完整的句子（`split_sentence_section`），滑鼠提示另成一組。
輸出時只替換這幾段字串，跳頁目標、動作、翻譯鍵、樣式、欄位順序與空白都照原檔。同一欄只譯了一部分時，其餘各段維持原文。

元件無法確定能寫回原位時（鍵重複、所在物件沒有檔案內唯一的 `id`、放在標題清單裡，JSON 寫壞，或文字直接寫在 `translate`；沒有點的單字分不出是文字還是翻譯鍵，也算文字），該欄維持原文並列為
`ftb_component_json_unsupported`，同檔的其他文字照常輸出。
重新掃描時，任務檔裡屬於舊版檔案內容的元件片段來源會清除（譯文與歷史保留），不會擋住同檔的其他譯文。

語系檔的說明可能把一般文字和整行的 Component JSON 混在一起，這種條目整段翻譯；譯文裡的 JSON 不完整、改到可見文字以外的內容，或多出原文沒有的元件時，
視為格式錯誤，處理方式與少了色碼相同。物品 NBT（獎勵、圖示、任務條件）裡的文字元件不處理。

## 模組已有繁中的鍵不覆蓋

KubeJS 語系 JSON 的原文來自英文與中文以外的語系（例如整合包只放 `pt_br.json`），而同一遊戲版本的模組條目
（`kind='lang'`、同命名空間與鍵值）已有繁中譯文時，由模組決定譯文（`translation_tool/translation_db/mod_provided.py`）：

- 資源包或 `mods/` 的 jar 真的含有該鍵的繁中：overlay 不寫入，鍵數記在 `mod_provided_skipped`。
- 沒有任何檔案提供：overlay 寫入模組條目的譯文，鍵數記在 `mod_provided_unconfirmed`，避免玩家看到英文。

資源包以 `export_pack_overlay(resource_pack=…)` 指定的為準；未指定時看 `options.txt` 啟用的資源包，
並依載入順序由較高優先序的資源包決定。優先序低於指定資源包者不列入，只有它們提供的鍵會寫進 overlay。jar 內嵌的 jar 不展開。
模組條目沒有譯文（或譯文只是照抄英文）、模組沒有該鍵、原文是 `en_us`／`zh_cn`／`zh_tw`，以及 `ClientEvents.lang`
腳本來源都照常輸出。來源檔驗證涵蓋全部計畫（含被略過的鍵），任一來源過期就不發布。

## 部署紀錄：舊譯文不回流

overlay 的 `kubejs/.minecraft-translate/` 記錄本工具寫入的每個鍵與腳本，並保存寫入前的原始內容
（`translation_tool/translation_db/managed_kubejs.py`）。它要跟 `kubejs/` 一起部署。之後掃描與輸出都先把已部署的內容還原成來源：

- 值和紀錄相同：本工具寫入的舊譯文，還原成原始值；原始檔沒有該鍵就移除。
- 本工具寫過、但現值和紀錄不同的鍵：手動修改，保留現值並列在 `manual_kept`；改回作者原值也算。
  要改用資料庫譯文時，先從 `zh_tw.json` 刪除該鍵再輸出。
- 腳本以整檔判斷：和部署時相同才從原始檔重新產生。只要不同就保留不覆蓋，列在 `manual_kept`，
  包含完整換回原文、改排版、刪減、清空與模組包更新成新版；掃描仍讀原始檔，不把譯文當成原文。
- `manual_kept` 依檔案現況列出，不論本次有沒有該檔的候選譯文。部署後被刪除的檔案列在 `managed_deleted`：
  腳本不會重新建立，紀錄保留；語系檔整個刪除等於刪除所有鍵，仍有譯文時會重新產生並出現在預覽的 `add`。
- 先前部署過、本次沒有候選或整組略過的檔案維持現狀，列在 `managed_untouched`。

要讓手動修改過的腳本重新接受譯文，先把它換回原文，再明確指定該檔：

```text
python tools/deploy_overlay.py status  <模組包>
python tools/deploy_overlay.py reapply <模組包> --script client_scripts/x.js
python tools/deploy_overlay.py reapply <模組包> --script client_scripts/x.js --plan-id <預覽的 plan_id> --backup <備份資料夾>
```

- `status` 只列出手動修改與被刪除的檔案，不需要先輸出 overlay。
- `reapply` 在部署紀錄記下使用者的同意（先備份，可用 `rollback` 回復），腳本內容不變；之後照常輸出與部署才會寫入譯文。
- 同意只適用該實例資料夾裡、確認當下的那一版內容，成功套用一次就失效。之後再改檔、刪檔，或把實例複製到別處，
  都恢復手動修改的保護；輸出時發現內容已不同就移除同意，之後換回原文也要重新確認。還沒有譯文時同意會留著。
- 內容不是紀錄裡的原文時拒絕：分不出是手動修改還是模組包的新版，不可拿舊原文覆蓋。訊息會指出原文的保存位置。
  要以模組包的新版腳本為來源時，從 `manifest.json` 刪除該檔的項目再重新掃描。

紀錄損壞、缺少清單，或上次部署沒有完成（`deploying.json` 還在）時，掃描與輸出都會停止，不把舊譯文當成來源。

沒有紀錄的模組包不清理任何內容：既有 `zh_tw.json` 裡仍帶著模組已提供的鍵時，數量記在 `mod_provided_retained`，
讀不到的檔案記在 `mod_provided_unchecked`，畫面日誌會提示。FTB Quests 檔案不在紀錄範圍，仍以既有 `zh_tw` 為基底。

FTB Quests 的語系檔（`lang/<語系>/`）支援 `.snbt` 與 `.json5`（`translation_tool/plugins/ftbquests/ftbquests_json5.py`）；JSON5 語系檔以一般 JSON 寫到
`lang/zh_tw/` 的同名檔案，不保留註解；既有繁中的其他鍵照留，它缺少的鍵以英文補齊並照英文檔排序。可讀的寫法是雙引號字串加上註解、結尾逗號與沒有引號的鍵，其他 JSON5 寫法（例如單引號字串）或同一個鍵重複出現時，會回報無法解析並略過該檔。任務本體只支援 `.snbt`：`.json5` 任務檔（例如 26.1 的模組包）不回寫，
裡面直接寫了標題或說明、或讀不出來時，日誌與執行紀錄會列出檔案數、每個檔案的路徑與原因，其他來源照常處理與發布，
執行狀態是「完成但有警告」；允許部分輸出時是「部分輸出」。模組包沒有部署紀錄、也沒有任何候選譯文時不發布 overlay，並提示確認模組包、版本與來源類型。

## 部署與回復

`tools/deploy_overlay.py`（`translation_tool/translation_db/overlay_deploy.py`）提供預覽、部署與回復；部署前先關閉遊戲。

```text
python tools/deploy_overlay.py preview  <overlay> <模組包> [--resource-pack ZIP] [--replace-pack 檔名]
python tools/deploy_overlay.py apply    <overlay> <模組包> --plan-id <預覽的 plan_id> --backup <備份資料夾> [--resource-pack ZIP] [--replace-pack 檔名]
python tools/deploy_overlay.py rollback <備份資料夾/deploy-…> <模組包> [--skip-conflicts]
```

- 只部署 `kubejs/` 與指定的資源包。任務檔沒有部署紀錄，部署後會被重新掃描成原文，所以含任務檔的 overlay 一律拒絕。
- 部署前核對 overlay 與輸出時完全相同、模組包從輸出開始後沒有被改過；指定的資源包不存在就停止。
- 模組已有繁中而略過的鍵，部署時的模組、資源包與順序必須提供和輸出時相同的內容，否則停止。
- 譯文依據的來源檔（例如 `en_us.json`）在輸出後被改過時列為衝突，要重新掃描與輸出。
- 預覽可以列出風險，能不能套用看 `can_apply` 與 `refusals`。`apply` 要帶預覽的 `plan_id`；預覽之後 overlay、來源檔、
  模組包檔案、部署紀錄、模組、資源包內容、啟用狀態或順序有任何改變，識別就不同，要重新預覽。
  先前部署過的檔案一律比對內容與是否存在，包含手動修改過、本次沒有候選譯文的腳本；存在卻讀不到時停止。
- 一起部署的資源包尚未在 `options.txt` 啟用時會提示，要由使用者在遊戲內啟用，工具不改 `options.txt`。
  它和已啟用的資源包有任何鍵文字不同時一律停止（列在 `inactive_conflicts`），`--replace-pack` 也不能略過：
  同意取代不代表已啟用。已啟用但排在下層時，被上層蓋住的鍵列在 `hidden_by_higher_packs`，維持使用者的順序。
- `options.txt` 存在卻讀不出啟用清單，或已啟用的資源包有讀不到的語系檔時，停止部署。
- 部署會取代已啟用資源包現在採用的文字時，預覽在 `replaced_pack_texts` 依資源包逐鍵列出；`resourcepacks/`
  已有同名但內容不同的檔案時（不論是否啟用），`replaced_pack_file` 列出兩邊的雜湊、繁中鍵的增刪改與新舊值，
  以及新增、變更、移除的其他檔案。兩者都要以 `--replace-pack 檔名` 逐包同意才會寫入。工具分不出那是準備停用的
  舊翻譯包，還是刻意保留的自訂包；要保留自訂包的個別文字時，部署後在
  `kubejs/assets/<命名空間>/lang/zh_tw.json` 改回，之後的輸出會當成手動修改保留。
- 同意取代不代表可以停用舊資源包。`retirement` 逐包列出「部署後再停用該包」會改變的每個鍵（鍵取自舊包本身，
  不限資料庫或新包有的鍵）、停用前後的文字、回退來源與風險類型，`retirement_combined` 列出全部一起停用才會出現的差異。
  風險分成不同的中文、繁中語言檔保留的非中文文字、回到英文、沒有任何來源，以及沒有檢查（原版、內嵌 jar、讀不到的來源）；
  `other_namespaces` 標出其他命名空間裡同名而文字不同的鍵，實際採用哪個要進遊戲確認。工具不建議、也不執行停用。
- 先備份原檔再逐檔原子替換，替換前再核對一次現值；途中失敗會自動回復（期間被其他程式改過的檔案保留現狀），程式被強制結束時用備份資料夾回復。
- 部署途中模組包內有 `kubejs/.minecraft-translate/deploying.json`；程式被強制結束而留下它時，用其中記錄的備份回復，
  或重新套用同一份 overlay。
- 寫入完成後再核對一次：寫入的檔案或沒有寫入的受管檔案在途中改變時，部署回復並拒絕，改變後的內容保留。
- 暫存檔名帶有該次部署的標籤；程式被強制結束後，接續或回復時只清理帶有該標籤的檔案。
- 回復途中同樣留有這個標記，部署紀錄最後才還原；回復被中止時，以同一份備份再執行一次即可完成（備份資料夾移動過也可以）。
  回復後的紀錄由備份算出並原子替換，紀錄與它引用的原始檔核對無誤後才移除標記；缺少備份內容時，動手前就停止。
  標記還在時，缺少或壞掉的紀錄視為半成品重建，原內容另存到備份資料夾；沒有標記時不猜測，列為衝突並停止。
- 回復只處理該次部署動過的檔案；之後又被改過的檔案列為衝突，預設不動任何檔案。以 `--skip-conflicts` 保留那些檔案時，
  部署紀錄也保留它們的項目，其中的譯文之後不會被當成原文。紀錄本身在部署後又被其他動作改過時，整組紀錄與原始檔都保留。
- 部署不刪除檔案；不再提供的舊譯文由還原後的內容取代。

## 翻譯與責任邊界

本頁負責來源覆蓋率、DB 同步、既有有效譯文回寫與輸出證據。啟用 LM 翻譯時，
同一個流水線 session 會呼叫共用 ModDB 翻譯入口（與模組包一鍵製作使用同一套批次、
快取與格式診斷），不在此頁複製第二套翻譯引擎。Smart Review 仍在既有校對頁處理。

合法跳過、unsupported、parse failure 與 selector conflict 都留在 manifest／DB
問題紀錄，不計入已完成回寫，也不以成功檔案數冒充逐條驗證成功。

## 比對新舊成品

`tools/compare_pack_output.py` 比對兩份成品（資料夾或 ZIP，只讀），在換用新成品之前找出會失去中文的內容：

```text
python tools/compare_pack_output.py <舊成品> <新成品> [--csv 明細.csv] [--json 摘要.json]
```

- 語系檔（`zh_tw.json`）逐鍵分成新增、改變、移除、失去中文與格式標記改變；腳本與任務檔逐段比對字串，指南等文字檔逐行比對。引號外的內容不同（例如檔案截斷）或段數不同時列為「無法逐段比對」。同一段文字只有部分變回英文時列為「改變」，要看明細。部署紀錄不列入比對。
- 結束碼：`0` 沒有失去中文、格式標記改變或無法逐段比對；`1` 有，需要逐項確認；`2` 無法比對（檔案損壞、讀不到，或任一份沒有任何中文譯文）。
- 只比較兩份檔案的內容，不代表遊戲實際載入的結果；模組或其他資源包提供的文字不在比對範圍。
