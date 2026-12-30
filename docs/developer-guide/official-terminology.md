# 官方術語解析與單獨成句 allowlist

機翻 prompt 與智慧校對 evidence 共用同一個 resolver：
`OfficialLocaleIndex.official_terminology_matches_for_item`（`translation_tool/core/official_locale.py`）。
兩端只透過 `translation_tool/core/terminology_model.py` 的 adapter 轉成各自輸出，不各自組術語。

## 官方語系檔的完整性驗證

載入時（`_load_index`）會對 `assets/official_locales/minecraft/` 的 `en_us.json`、`zh_cn.json`、`zh_tw.json`
計算 SHA-256 並與 `manifest.json` 比對；任何一項不符，整個官方索引就停用（`available=False`），官方精確翻譯與官方術語都不會注入。

- 雜湊前會把 CRLF 正規化為 LF（`_file_sha256`）：這些檔案是 JSON，字串中的換行必須跳脫，真正的 CR／LF 只會出現在 token 之間的空白，所以 Windows 的 `core.autocrlf=true` 或解壓縮工具造成的換行轉換不會讓驗證失敗；內容被改動或損壞時雜湊仍然不符。
- 警告文字分三種：`官方語系完整性驗證失敗：<檔名>（內容的 SHA-256 與 manifest 不符…）`、`找不到或無法讀取 Minecraft 官方語系`（檔案不存在或無法讀取）、`Minecraft 官方語系檔案格式無效`（JSON 無法解析或結構錯誤）。
- 版本庫以 `.gitattributes` 的 `-text` 保存 LF，`tests/test_official_locale_line_endings.py` 檢查磁碟上的檔案沒有 CRLF；測試見 `tests/test_official_locale_integrity.py`。
- `-text` 讓 Git 取出時不做換行轉換：新 clone 或重新取出（`git checkout -- assets/official_locales/minecraft`）得到的是 LF，與 manifest 的雜湊一致；已經被舊設定轉成 CRLF 的工作區不會被 `.gitattributes` 改回，但雜湊前的 LF 正規化讓它們仍能通過驗證。

## 命中優先順序

| 順序 | `match_type` | 說明 |
|---|---|---|
| 0 | `exact_key` | 來源 key 與英文都與官方記錄一致 |
| 1 | `exact_text` | 整句恰為官方完整翻譯且目標唯一 |
| 2 | `official_phrase`／`standalone_allowlist` | 多詞官方片語；或單獨成句且在 allowlist 內的單詞 |
| 3 | `source_substring` | 長文中的官方單詞／複合詞拆出的單詞（詞界匹配） |

同一來源出現兩個互相衝突的目標時整筆排除（`exact_key` 例外）；較長片語涵蓋的較短詞不重複送出；每筆最多 6 個術語。

## 單獨成句為什麼預設不命中

官方複合詞（例如 `Max Absorption`、`Acacia Wood`、`Acacia Planks`）可推導出單詞，但推導結果常是片段：
`Max`→最大傷害值、`Wood`→塊、`Planks`→材。來源整句恰為這類詞時，resolver 不套用子字串／複合詞術語，
避免把片段當成權威譯名送給模型。`Blocker` 這類只是包含 `Block` 字母的詞，由詞界規則排除。

## 譯文有沒有用到術語

品質重試前後都用 `terminology_issues` 檢查譯文：目標詞含中文時，只要譯文裡出現就算採用（中文沒有空格，不套用詞界，
「橡木橋」有用到「橡木」）；純 ASCII 的目標（例如縮寫）遵守詞界。少了術語的譯文會再問一次模型，而重試結果仍少術語時會保留第一次譯文，
所以這裡誤判會同時增加請求，並丟掉已修好格式的重試結果。

比對原文前會略過方括號連結的圓括號目標（含冒號的頁面、物品與網址）：`item://minecraft:iron_ore` 的 `item` 要原樣保留，不是要翻成「物品」的詞。
方括號裡的文字照常比對。

## 不強制的單詞

`terminology_model.CONTEXT_DEPENDENT_WORDS` 列出原版譯法不能套到模組文字的單詞，`exact_key` 以外的命中一律略過：
原版的意思只是其中一種（`Lead` 是拴繩，模組裡多半是金屬鉛；`Charge`、`Bolt`、`Target`），或推導出的目標只適用原版的某個名稱
（`Pale`→中間縱帶、`Step`→最大行走）。列為必用術語會要求模型用錯的譯名，也會讓正確的重試結果因「術語未命中」被退回，
智慧校對則會把正確的譯文改掉。多詞片語（`Stone Bricks`）與原版自己的鍵不受影響；模組已審核的術語照常採用。

更新名單：執行 `python -m tools.report_standalone_term_candidates context --db <資料庫>`，`listed` 為 `false` 的是新出現的單詞，
看過實際譯文後再加入。名單裡的單詞沒有列出時，
可能是多數譯文已採用原版譯法，也可能只是已審核的譯文不到 15 筆；看過筆數與譯文後再決定要不要移除。

## 單獨成句 allowlist

`terminology_model.STANDALONE_ALLOWLIST`（`{正規化英文: 繁中目標}`）是人工審核過的子集。單獨成句時只有同時滿足下列條件才命中，
`match_type` 與 `usage` 都是 `standalone_allowlist`，並保留官方推導來源 key 作為 provenance：

1. 詞在 allowlist 內。
2. 目前官方語系的複合詞推導目標與 allowlist 目標一致（語系更新造成漂移時不放行）。
3. 官方語系沒有整句恰為該詞的完整條目（有的話由 `exact_text` 處理）。

### 新增 allowlist 項目的審核方式

1. 執行 `python -m tools.report_standalone_term_candidates candidates`，取得候選：來源、目標、推導 key、出現次數、旗標。
2. 只考慮名詞性材質／物件，且目標不是單字片段（旗標含 `single_char_target` 者需逐一審核，`Wood`、`Planks` 這類片段不放行）。
   動詞、屬性前綴（`Max`、`Step`）、形容詞（`Wooden`）、泛用 UI 詞（`Block`）不放行。
3. 用官方語系確認詞單獨使用時譯名唯一、沒有同名完整條目。
4. 在 `tests/data/standalone_term_fixture.json` 加上期望目標，並用
   `python -m tools.report_standalone_term_candidates effect --fixture tests/data/standalone_term_fixture.json`
   確認新增誤匹配為 0。
5. 在 `tests/test_official_standalone_allowlist.py` 補命中案例；危險詞維持「不命中」測試。

不可直接移除 `official_terminology_matches_for_item` 中對「單獨成句的子字串／複合詞」的略過。

## Mod DB 受益統計（唯讀）

`python -m tools.report_standalone_term_candidates moddb --db <translations.db>` 以唯讀連線統計
單獨成句條目總數、有效未審核數、allowlist 命中數與依模組／術語分布，不寫入資料庫。
