# Minecraft 格式碼：解析、reset 政策與診斷

`§`／`&` 格式碼的語意只定義在 `translation_tool/core/minecraft_format.py`（純函式，不依賴 Flet、SQLite
或 app 層，只讀取文字、不改內容）。格式診斷、資料庫品質把關、機器翻譯的遮蔽檢查與樣式預覽都由此取得
格式碼位置、樣式狀態與 reset 判定；View 透過 `app/services_impl/minecraft_format_service.py` 取用。

## 解析

| 項目 | 規則 |
| --- | --- |
| `§` 碼 | `0-9a-f`（顏色）、`k-o`（樣式）、`r`（reset），大小寫都接受 |
| `&` 碼 | 同上，只接受小寫；`\&` 與帶 query 網址裡的 `&參數=` 是一般文字 |
| 樣式狀態 | `TextStyleState`：顏色碼清掉樣式，`r` 清掉全部 |
| 可見片段 | `styled_runs` 去掉格式碼後依序附上樣式 |

`&` 是否當成格式碼由 `ampersand_formatting(kind, source)` 決定，只看類型與**原文**，不從譯文猜：

- `ftb_quests`、`ftb_quest_lang`、`kubejs_lang`、`kubejs_script`：一律是格式碼。
- 其他類型：原文本身有 `&` 顏色或樣式碼（前一個字元不是英文字母）才是。

## 診斷

`analyze_format_diagnostics`（`translation_tool/core/format_diagnostics.py`）回傳三種資訊：

| 欄位 | 意義 | 是否阻擋 |
| --- | --- | --- |
| `diagnostics`、`guide_issues` | 佔位符、色碼、標記、換行、指南結構的差異；`has_issues` 為真 | 是 |
| `advisory_items`（文字版 `advisories`） | 非阻擋提示，每項帶穩定類別 `FormatAdvisory.category`：`reset`（樣式疑點）、`argument_count`（參數引用次數變動）、`argument_order`（參數順序調換）、`format_uncertain`（printf 格式無法可靠解析）、`argument_conversion`（參數格式改為 %s）、`literal_percent`（新增字面百分號）、`hidden_character`（原文沒有的控制字元、私用區字元或零寬字元，沒有原文時不提示） | 否 |
| `soft_newline_note` | 可重排換行的數量差異 | 否 |

阻擋問題影響品質旗標（`mismatch`）、修復候選、沿用與輸出把關，以及人工儲存／審核的二次確認。
`advisories` 只顯示在畫面（「需人工確認：【類別】…」），不影響上述任何一項，第一次讀取時才計算。參數相關的提示另有品質旗標位元（`argument_count`、`argument_order`、`format_uncertain`、`argument_conversion`、`literal_percent`），可在條目清單篩選，與 `mismatch`／`consistent` 獨立；外語原文條目另有 `source_divergence` 與 `foreign_source`（見下方「外語原文的比對依據」）。

兩種格式改變只算提示：

- `argument_conversion`：某個參數在原文只以純 `%d` 引用、譯文只以純 `%s` 引用（兩側編號都確定，見 `PrintfContract.conversions`）。`%s` 接受任何參數，遊戲照常顯示，但數字不再依地區格式化。反向（`%s` → `%d`）、帶旗標寬度精度（`%,d`、`%5d`）、其他 conversion，以及同一參數在任一側還有其他格式時，仍是硬錯誤；其他參數的差異照常回報（`%d %d` 寫成 `%s` 仍缺第 2 個參數）。
- `literal_percent`：原文至少有一個參數引用，譯文在執行期範圍內多出字面 `%%`（`FormatDiagnosticsResult.added_literal_percent`）。原文的 `%%` 被刪除、原文沒有參數，或差異落在手冊範例文字中，仍是硬錯誤。

### 外語原文的比對依據

KubeJS／FTB 任務語言檔沒有 `en_us` 時，掃描以其他語系當原文，`en_us` 欄位存的可能是外語。`check_source` 以 `entry_origin.source_locale` 判斷每個條目的來源狀態（`source_status_sql`）：

| 狀態 | 條件 | 格式檢查 |
|---|---|---|
| `english` | 來源語系是 `en_us` 或其他 `en_*` | 只比對儲存的原文 |
| `assumed` | 語系不由語言檔決定的種類，或沒有來源紀錄的 FTB 任務語言檔 | 只比對儲存的原文 |
| `inferred` | 外語來源的 KubeJS 語言條目，同遊戲版本、同 namespace（`mod_id` 第一個 `@` 之前）有相同 key 的非空 `lang` 條目 | 儲存的原文與推定英文一起判斷 |
| `foreign` | 明確的外語來源，沒有英文對照 | 只比對儲存的原文，另加 `foreign_source` 提示 |
| `unknown` | 沒有語系、多個來源語系不一致，或沒有來源紀錄的 KubeJS 語言條目 | 同 `foreign` |

`inferred` 條目的格式狀態由 `quality.compare_source_pair` 決定：譯文分別與兩個原文比對，以具體問題（類別、方向、識別）對照。兩邊都指出的同一個問題才是不一致（品質旗標 `mismatch`、清單狀態、人工儲存與審核的二次確認）；同一個問題兩邊數量不同時，較小的數量是共同部分，差額屬於數量較多的一邊；結構說明（尖括號欄位、開闔順序）兩邊文字不同時，推定英文的說明也列為差異。兩份原文的色碼不同（`§b…` 與 `§a…`）而譯文的同類色碼（§ 或 & 的 16 色，不含粗體、重設等格式碼）淨數量比兩邊都少時，少的數量（扣掉已是共同具體問題的部分）列為共同的色碼缺漏，訊息列出兩邊的色碼、不推定哪一個正確，計入的單邊項目不再重複列出（`_shared_color_omissions`）。只有一邊指出的問題通常是外語原文本身與英文不同（版本、段落、自行翻譯的欄位），列為 `source_divergence` 提示。`consistent` 只在兩邊都沒有任何問題時成立：沒有共同問題、但兩邊結果不同時只設 `source_divergence`，清單狀態是 `source_divergence`（列上的提示圖示說明未確認格式完全一致）；有共同問題時設 `mismatch`，兩邊另有差異才同時設 `source_divergence`，清單狀態都是 `mismatch`。只有來源差異的條目，「特殊字元相符」篩選與批次審核的「只收格式一致」都不納入。參數提示同理：兩邊都有同一個具體提示（類別與說明相同）才設該提示位元，只有一邊有也算 `source_divergence`。編輯框下方的提示列出共同問題與共同提示，只有一邊指出的項目逐項標明是哪個原文（`format_issue_rendering.editor_hint_notes` 搭配 `entry_source_pair`）；差異預覽的高亮仍以儲存的原文標示。

唯讀開啟、還沒有 `entry_origin.source_locale` 欄位的舊資料庫（`TranslationDB.has_source_locale` 為否）不查推定英文：格式檢查只用儲存的原文，`foreign_source`／`source_divergence` 篩選沒有結果，特殊字元修復不處理依語系選擇原文的種類。這種連線另建只存在於連線內的暫存檢視 `entry_origin`（原欄位加上 `NULL AS source_locale`），讀取來源語系的查詢（條目詳情、AI 修復預覽、智慧審查、參考譯文）都視為語系不明，`source_locales_for_entries` 一律回傳 `None`；不寫入資料庫檔案，可寫開啟時由 v16 遷移補上實際欄位。

`foreign_source` 標示原文語系不確定（`foreign`、`unknown`）的條目，這些條目的格式結果只能以外語原文為準。英文對照或來源紀錄改變時，觸發器（`qflags_sibling_*`、`qflags_origin_*`，以 `idx_qflags_kubejs_sibling` 找出同 key 的 KubeJS 條目）把受影響的條目標成待重算。特殊字元修復只處理 `english`、`assumed` 條目（見 `trusted_source_sql`），自動修復的跨版本同步也只寫入原文可信的其他版本；人工確認後套用（`quality_repair_review`）是使用者確認了這段原文的譯文，同內容的其他版本照常同步。

printf 參數契約由 `translation_tool/core/printf_contract.py` 解析與比較（`parse_printf`、`compare_printf_contract`），`analyze_format_diagnostics` 在任一側含 `%` 時建立 `printf_contract`：契約等價時放寬 raw token 的差異並產生提示；契約不同而 raw token 沒有差異時（`%s %d` → `%d %s`）由 `printf_contract_diagnostics` 補上以 `%編號$格式` 識別的硬錯誤。AI 重試的 `token_issues_for_kind` 呼叫同一個函式，所以最終寫入檢查與重試判定一致。

位置標示：缺少的標在原文、多出的標在譯文（`highlight_occurrences`）。該側同一標記的出現次數等於差異數時
位置是確定的；`&` 色碼與自訂標記（`<tag>`）數量只差一部分時，標示全部候選位置並註明無法確定是哪一個。
色碼與一般標記只比對數量；已知成對標記的開闔順序與指令行的欄位位置另有結構檢查（見下方「結構檢查」）。

## printf 格式（Java Formatter）

printf 格式分三層，都是純 Python（執行時不需要 JDK）：

| 模組 | 責任 |
| --- | --- |
| `translation_tool/core/java_format.py` | `parse_java_spec`：依 Java Formatter 語法 `%[編號$][旗標][寬度][.精度][t|T]conversion` 解析單一寫法為 `JavaSpec`，並依 Java 的檢查順序（編號 → 重複旗標 → 寬度 → 精度 → 各 conversion 的規則）回報靜態錯誤；`runtime_error`、`accepted_arg_types` 描述參數型別造成的執行期例外 |
| `translation_tool/core/format_tokens.py` | `scan_text`：掃描整段文字，替每個 `%` 決定角色（`PercentRole`），`format_tokens` 回傳受保護的 token |
| `translation_tool/core/printf_contract.py` | `parse_printf` 建立參數引用清單，`compare_printf_contract` 比較兩側的 `PrintfContract`；`simulate_printf` 供校對畫面預覽 |

支援 conversion `b B h H s S c C d o x X e E f g G a A`、日期時間 `t`／`T` 與全部後綴、`%n`、`%%`、明確編號 `n$`（不推進未編號的計數）與相對參照 `<`（沿用前一個參數）。基準規格是 Java 17 與 21（Minecraft 1.18–1.20.4 跑 Java 17，1.20.5 起跑 Java 21）；Formatter 規格在 17、21、25 相同。

### 方言

`FormatDialect` 決定哪些寫法算格式：

| 方言 | 用途 | 規則 |
| --- | --- | --- |
| `compatible` | 所有分析的預設：來源不確定的模組文字（混合文件掃描政策） | 網址內的百分號編碼不是格式、Patchouli 巨集整段是一個 token、可能是一般文字的寫法標為 `ambiguous`；手冊類型的行內程式碼、圍欄與連結目標是範例，不參與參數契約 |
| `java` | 確知字串直接交給 `java.util.Formatter` | 純格式器語法：每個 `%` 都是格式寫法，Java 不接受的是 `malformed`；網址、巨集、色碼與手冊範例都不遮住其中的 `%`（`https://example.com/my%20file` 的 `%20f` 是浮點參數） |
| `minecraft` | 確知字串是 Minecraft 原生 translatable（語系載入後） | 依原生 translatable 的格式樣式（`format_tokens._MINECRAFT_FORMAT_RE`，編號只收 ASCII 數字）：只有 `%s`、`%n$s`（n ≥ 1）是參數、`%%` 是字面百分號，其他每個 `%`（`%d`、`%n`、`%5d`、`%<s`、`%1$%`、`50% de`）都是 `malformed`。不模擬各版本載入語系檔時的預處理，也不以 Java 對照測試驗證 |

`analyze_format_diagnostics`、`printf_contract_for_kind`、`relaxed_positional_identifiers`、`guide_literal_diagnostics` 與 `quality.translation_issues`／`token_issues_for_kind` 都有 keyword-only 的 `dialect`（預設 `compatible`）；指定後 token 計數、參數契約、放寬、手冊範例檢查與結果的 `dialect` 欄位都用同一方言。AI 翻譯的批次項目以 `_format_dialect` 指定（`lm_format_policy.format_dialect_for_item`），printf 提示詞、AI 重試、最終寫入檢查、快取與資料庫命中驗證（`cache_quality_issues`）以及 Mod DB 寫回前的檢查讀同一個值；未知的值直接拋錯。登錄的自訂分析器要接受 `dialect` 關鍵字參數才能指定非預設方言，否則直接失敗，不回退 `compatible`。

正式流程沒有可信的格式器來源資訊，資料庫、品質旗標與畫面一律使用 `compatible`；方言只在呼叫端確知來源時指定，不依檔案類型、語系或單一 placeholder 形狀自動判斷。原文本身在嚴格方言下不合法、譯文原樣保留時，仍只產生原文側的 `format_uncertain`，不是譯文的硬錯誤。

`runtime_printf_text(text, kind, dialect=...)` 回傳實際交給格式器的參數範圍（手冊類型在 `compatible` 下把範例換成等長空白），參數契約與 AI 提示詞的 printf 判定都依它。

### 角色

`scan_text` 為每個 `%` 指定 `PercentRole`：

| 角色 | 意義 | 是否保護 |
| --- | --- | --- |
| `argument` | 參數引用 | 是 |
| `literal`、`newline` | `%%`、`%n` | 是 |
| `malformed` | 明顯是格式、但 Java 不接受（`%0$s`、`%1$q`、結尾的 `%1$`） | 是 |
| `opaque` | 非 ASCII 數字編號，無法解析（`java` 方言是 `malformed`，Java 拋 `UnknownFormatConversionException`） | 是 |
| `ambiguous` | 空白旗標等可能是一般文字的寫法（`50% de`、`%1$s% e`） | 否，帶入契約的不確定性 |
| `invalid` | 未編號、Java 不接受、常見於一般文字（`%,x`） | 否，只產生提示 |

`compatible` 方言中不是格式的文字：`50%Speed`、`5% off`、`100%+damage`、`10%-20%`、網址的百分號編碼（`%20`、完整的 UTF-8 序列 `%E4%B8%AD`）。單獨出現的空白旗標寫法（`% d /`、`[% 5d]`）是 `argument`，接在字母或數字後、或後面接字母時是 `ambiguous`。

### 契約與不確定性

`compare_printf_contract` 回傳 `PrintfContract`：每個引用有一組候選參數編號，`ambiguous` 項目排在一般引用之前時會擴大該引用的候選。前一個參數只來自 `ambiguous` 項目的 `%<s`（`50% de %<s`）候選含 0：在某些解讀下沒有前一個參數。**硬錯誤只在每一種解讀都成立時才回報**，分兩層：

1. 逐一引用（`missing`／`extra`）：引用的每個候選（編號、描述）在另一側都不存在，或兩側都完全確定時描述／型別不同。
2. 整體關聯（`inconsistent`）：同一個 `ambiguous` 項目是否消耗參數，會同時改變後面所有一般編號與相對參照，逐一看都可能的引用合起來可能不可能。`PrintfParse.interpretations` 依 Java 規則列舉實際可能的解讀（`ambiguous` 項目分「一般文字」與「參數」兩支，明確編號不推進一般編號，`%%`、`%n` 不消耗參數也不改變前一個引用，相同狀態合併）；兩側沒有任何一組相容的解讀時是硬錯誤。相容的定義：一側每個確定引用的（編號、描述）都出現在另一側的確定引用或當成參數的 `ambiguous` 項目中；`ambiguous` 項目本身是否保留不要求，引用次數不比較。例如 `50% de chance: %s %d` → `%2$s %2$d`、`50% de chance: %s %<s` → `%1$s %2$s`；`50% de chance: %s` → `%2$s` 存在相容解讀，不報錯。

整體關聯的診斷識別碼是 `INCONSISTENT_ARGUMENTS`（`%?`），無法指出單一出錯的參數，位置標示兩側全部引用、信心為 `unknown`；放寬只移除參數寫法的逐一差異，不移除這項錯誤，色碼、字面百分號等其他類別照常回報。列舉有上限：參數寫法 `MAX_SEQUENCE`（256）、每一步的不同解讀 `MAX_INTERPRETATIONS`（64）、兩側解讀的配對 `MAX_INTERPRETATION_PAIRS`（1024）；超過任一上限不判定，維持 `format_uncertain`，逐一引用已證明的硬錯誤照常回報。最壞情況約數十毫秒。其餘情況產生不阻擋的提示 `format_uncertain`。`ambiguous` 項目超過 `MAX_AMBIGUOUS`（16）時，候選不再擴大、也不做缺少證明或解讀列舉，成本維持線性。

受保護的 token（`%S`、`%n`、`%tY`、`%<s`、`%o`、`%h`、`%B` 等）原樣通過比對，刪除是硬錯誤；`%<s` 沿用前一個參數，`%s %<s` 與 `%1$s %1$s` 等價，刪掉 `%<s` 與刪掉重複的引用一樣只產生引用次數提示。引用次數與順序提示（`argument_count`、`argument_order`）可同時出現；數量不同時，順序比較兩側共有描述各自第一次出現的先後。原文本身的問題（`%<s` 前面沒有參數、結尾的 `%3$`、`% s`、`%0.3f`）在譯文原樣保留時只產生原文側的 `format_uncertain`，不觸發 AI 重試。

### 結構檢查

`analyze_format_diagnostics` 另外檢查兩項結構（硬錯誤，標記類）：

- 指令用法行的尖括號欄位依指令與子指令比對。指令行是去掉行首空白後以 `/` 開頭的行，可先有 Patchouli 巨集，或譯者加上、以冒號結尾的短標籤（`語法：/tbsiege <start|stop>`）；`https://` 不是指令行。欄位挪到別的指令時識別為 `slot-layout:<指令>`。
- 已知成對標籤必須依序闔上：`<b><i>Text</i></b>` 寫成 `<b><i>文字</b></i>` 識別為 `tag-order:…`。

### 與 AI 翻譯與品質旗標

AI 翻譯送出前**不遮蔽** printf 參數，模型看到原樣文字，由共用的品質檢查（`lm_format_retry.quality_issues`，最終把關 `translation_issues`）判定；非阻擋提示不消耗 AI 重試，硬錯誤才帶 `format_issues` 重試。指南與 Patchouli 富文字仍使用既有的遮蔽；保護標記都完整還原時，重試判定在原文空間比對。批次中任一項原文有執行期的 printf 參數、`%%` 或 `%n` 時，系統提示加上一次 `PRINTF_FORMAT_POLICY_PROMPT`（編號規則、格式描述不可改、換序改用明確編號）。判定範圍與品質檢查相同：依 `kind_for_item`（含 `db_ident`／`cache_type`）與項目方言取 `runtime_printf_text`，原文用未遮蔽的 `source_text`；只有一般百分比文字、網址編碼或手冊範例（行內程式碼、圍欄、連結目標）時不加。批次 Token 估算以實際組好的提示詞計算，已涵蓋這個條件段落。品質重試指示（`QUALITY_RETRY_INSTRUCTION`）說明「參數 N 的 …」的意思與修正方式，智慧審查的提示詞也要求換序使用明確編號。品質旗標的判定規則改變時遞增 `quality_flags.SCHEMA_VERSION`（目前為 `"23"`）；任何較舊版本標記的旗標都會在開啟資料庫時重算，內容、人工審核狀態與歷史不修改。

連結的格式說明也依內容加入：批次裡有 `<link;…>` 才加 `LINK_TAG_FORMAT_POLICY_PROMPT`，有 `](` 才加 `MARKDOWN_LINK_FORMAT_POLICY_PROMPT`。判斷以第一次送出的整批為準；品質重試接續同一段對話，沿用這一批的系統提示（printf 的條件段落也一樣），不依重試的項目重組。AI 新譯文另由 `lost_link_issues` 核對方括號連結圓括號裡的目標（含冒號者）有沒有少，前面缺了左方括號的不算完整連結；少了就重試，重試後仍少則不採用。這項檢查不放進快取與資料庫命中共用的 `cache_quality_issues`，因為已審核的人工譯文可能刻意調整連結。所有種類（含 Guide／Patchouli 與 FTB 任務）的 AI 新譯文都適用；Guide／Patchouli 另有結構檢查。

### 校對畫面的參數對應面板

`app/views/moddb/printf_mapping_panel.py` 的 `PrintfMappingPanel` 只讀取 `printf_contract`。為避免控制項數量隨參數成長，有上限：`MAX_ARGUMENT_ROWS`（40 個參數列與輸入框）、`MAX_ORDER_SPANS`（每側 60 段順序色塊）、`MAX_GRADE_LINES`（12 行硬錯誤／提示）、`MAX_PREVIEW_CHARS`（預覽 4000 字，截斷會註明）。超出的部分以「顯示其餘 N …」按鈕展開成一段可選取的文字，展開只重建面板、不重新分析。引用編號不確定的以 `[?]` 標示，`%n` 在預覽中顯示為換行，模擬值標示為「模擬參數，非遊戲實際傳入值」。

### 官方 Formatter 對照測試

- `tests/test_java_format_oracle.py` 透過 `tools/java_format_validator/`（`FormatOracle.java` 與 `oracle_client.py`）執行真正的 `java.util.Formatter`：比對 Python 預測的結果（成功或例外類別），並檢查把每個引用改寫成明確編號加標準化描述後，Java 的輸出完全相同。沒有 JDK 時略過，`REQUIRE_JAVA_ORACLE=1` 時改為失敗；`JAVA_ORACLE_PROFILE=full` 跑 12,000 個產生的案例（固定 seed 20261210）與固定案例。
- `tests/test_format_properties.py` 使用 Hypothesis；`HYPOTHESIS_PROFILE=full` 時每個性質跑 2,000 個案例（derandomized）。
- CI 的 `format-oracle` job（`.github/workflows/ci.yml`）在 JDK 17 與 21 跑對照測試，並跑完整的 Hypothesis 設定。

第三方資料與授權見專案根目錄的 `THIRD_PARTY_NOTICES.md`。

## reset 政策

reset 碼（`§r`、`§R`、`&r`）的數量可以隨語序增減。數量不同時由 `assess_reset_change` 比較原文與譯文的
**顯示效果**；沒有可確定的違規才不列為問題（`relaxed_reset_identifiers`）。不做 reset 的一對一配對。

不放寬、維持數量比對的情況：原文為空；欄位沒有把 `&` 當格式碼時的 `&r`。

### 阻擋

reset 數量不同，且符合任一情況：

| 情況 | 例（原文 → 譯文） |
| --- | --- |
| 顏色或樣式碼本身不一致 | `&aA&r` → `&b甲&r` |
| 當成一般文字的 reset 字樣數量不同 | `\&r` 被刪掉或增加 |
| 原文有未套樣式的文字，譯文整段都套了樣式（或反過來） | `&aGreen&r tail` → `&a綠色 尾端` |
| reset 緊接格式碼，樣式沒套到任何文字 | `&aA&r B` → `&a&r&r甲 乙` |
| 原文的某個樣式沒有套到任何譯文文字 | `&aA&r &lB&r` → `&a甲&r &l&r&r乙` |
| 原文結尾刻意延續樣式，譯文結尾狀態不同 | `Go &a` → `&a前往&r` |
| 原文結尾沒有樣式、譯文結尾仍套用（FTB 以外） | `x &aA&r` → `甲 &a乙`（`lang`），會染到後面接上的文字 |

「文字」指含有字母或數字的片段；空白、標點與字面 `\n` 不算。

### 需人工確認

| 情況 | 說明 |
| --- | --- |
| 原文結尾沒有樣式、譯文結尾仍套用（`ftb_quests`、`ftb_quest_lang`） | FTB 每段文字各自顯示，不會染到下一段 |
| 原文樣式延續到結尾，譯文多了結尾 reset（FTB 以外） | 後面接上的文字不再延續樣式 |
| 套用樣式的段落數量與原文不同 | 顏色／樣式碼一致時才提示 |
| 兩種樣式新增直接相接、中間沒有 reset | 顏色／樣式碼一致時才提示 |
| reset 數量相同、只是移位 | 即使可確定顯示不同，也只提示 |

### 正常

| 情況 | 例 |
| --- | --- |
| 語序調整後多一個把樣式收回預設的 reset | `&aA&r then &bB` → `然後&b乙&r、&a甲&r` |
| 沒有作用的 reset（前後都是預設樣式） | `&aA&r B` → `&r&a甲&r 乙` |
| FTB 譯文結尾多寫 reset | `…&b油井` → `…&b油井&r` |

### 限制

判定只看樣式，不理解語意：看不出哪個詞應該上色。reset 移位或段落切法改變而顏色碼一致時，最多給
「需人工確認」，譯文把顏色套在錯的詞上不會被擋下。

## 各使用端

| 使用端 | 行為 |
| --- | --- |
| `token_issues_for_kind`（AI 回應把關） | 套用同一 reset 政策 |
| `inspect_shielded_translation`（指南段落遮蔽檢查） | 只用於指南流程，以 `kind="guide"` 判定，所以結尾樣式未收回一律阻擋 |
| `format_quality_comparison`（批次取代預覽） | 原文含 reset 時，取代前後各自分析 |
| `repair_input_issues_from_counts` | 只有數量、沒有文字，不放寬 reset |
| 品質旗標（`entry.qflags`） | 判定結果改變時遞增 `quality_flags.SCHEMA_VERSION`，下次可寫開啟時重算；只改衍生欄位 |
| 預覽（`app/ui/mc_text.py`） | `mc_text_spans(..., ampersand=...)`；顏色、粗體、斜體、底線與刪除線可疊加 |

## 測試

`tests/test_minecraft_format.py`（解析與 reset 政策）、`tests/test_minecraft_format_surfaces.py`
（畫面高亮、旗標重算、批次比對）、`tests/test_moddb_stale_diagnostics.py`（編輯框與診斷對應同一份資料）。

printf 格式：`tests/test_format_v2_matrix.py`（回歸矩陣）、`tests/test_format_v2_ai_flow.py`（以模擬 provider 驅動 AI 批次）、
`tests/test_java_format_oracle.py`（真 Java Formatter 對照）、`tests/test_format_properties.py`（Hypothesis 性質測試）。
執行方式：

```text
python -m pytest tests/test_format_v2_matrix.py tests/test_format_v2_ai_flow.py -q
python -m pytest tests/test_java_format_oracle.py -q          # 需要 JDK，沒有時略過
REQUIRE_JAVA_ORACLE=1 JAVA_ORACLE_PROFILE=full python -m pytest tests/test_java_format_oracle.py -q
HYPOTHESIS_PROFILE=full python -m pytest tests/test_format_properties.py -q
```
