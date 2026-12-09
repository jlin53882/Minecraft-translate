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
| `advisory_items`（文字版 `advisories`） | 非阻擋提示，每項帶穩定類別 `FormatAdvisory.category`：`reset`（樣式疑點）、`argument_count`（參數引用次數變動）、`argument_order`（參數順序調換）、`format_uncertain`（printf 格式無法可靠解析） | 否 |
| `soft_newline_note` | 可重排換行的數量差異 | 否 |

阻擋問題影響品質旗標（`mismatch`）、修復候選、沿用與輸出把關，以及人工儲存／審核的二次確認。
`advisories` 只顯示在畫面（「需人工確認：【類別】…」），不影響上述任何一項，第一次讀取時才計算。參數相關的三種提示另有品質旗標位元（`argument_count`、`argument_order`、`format_uncertain`），可在條目清單篩選，與 `mismatch`／`consistent` 獨立。

printf 參數契約由 `translation_tool/core/printf_contract.py` 解析與比較（`parse_printf`、`compare_printf_contract`），`analyze_format_diagnostics` 在任一側含 `%` 時建立 `printf_contract`：契約等價時放寬 raw token 的差異並產生提示；契約不同而 raw token 沒有差異時（`%s %d` → `%d %s`）由 `printf_contract_diagnostics` 補上以 `%編號$格式` 識別的硬錯誤。AI 重試的 `token_issues_for_kind` 呼叫同一個函式，所以最終寫入檢查與重試判定一致。

位置標示：缺少的標在原文、多出的標在譯文（`highlight_occurrences`）。該側同一標記的出現次數等於差異數時
位置是確定的；`&` 色碼與自訂標記（`<tag>`）數量只差一部分時，標示全部候選位置並註明無法確定是哪一個。
色碼與標記只比對數量，不檢查順序與開闔配對。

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
