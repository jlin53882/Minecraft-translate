# 翻譯批次 token 預算

## 設計目的

只用「項目數」（`initial_batch_size_*`）決定批次大小時，長短內容被當成一樣大，
要撞到輸出截斷才縮小重送，被截斷的那次呼叫會白白消耗 RPD 與整批輸入 TPM。
因此切批時同時估算 token，在送出前就把批次控制在預算內。

## 行為

| 階段 | 內容 |
|---|---|
| 觀測 | `call_gemini_requests(..., meta_out=dict)` 回報 `finishReason`、`promptTokenCount`、`candidatesTokenCount`、`thoughtsTokenCount`；回傳值仍是字串 |
| 截斷診斷 | 截斷時 log 一行 `[截斷診斷]`：原因（`MAX_TOKENS` 或 `STOP` 但 JSON 壞）、送出筆數、估算與實際 token |
| 上限 | Gemini 送 `generationConfig.maxOutputTokens`（預設 65536），避免模型重複輸出燒光額度；ChatGPT 不送輸出上限（批次翻譯與智慧校對都一樣），改由本地輸出保護擋住重複輸出（見下方「ChatGPT 本地輸出保護」） |
| 切批 | `lm_batch_budget.select_batch_size`：`character` 模式由前往後線性累加；`tiktoken_calibrated` 模式先以 `1、2、4…` 做指數探測找出超出預算的前綴，再用二分搜尋找出最大可用前綴。兩者都以項目數上限／輸出 token 預算／輸入 token 預算中先到者為準，永遠只取輸入的**前綴** |
| 學習 | 依 profile（lang / ftb / kubejs / md / patch）保存。`MAX_TOKENS` 截斷 → 輸出預算減半；連續成功 → 緩慢回升到設定值 |
| 校正 | 成功回應後，以實際輸出（`candidates` + 思考 token）用 EMA 校正「輸出 / 輸入」係數 |

三個切批位置共用同一份估算與學到的預算：`lm_translator_shared_loop`（外層）、
`lm_translator.translate_directory_generator`、`lm_translator_main.translate_batch_smart`（內層 state machine）。

### Gemini flash-lite 的每批上限與思考強度

flash-lite 一批塞太多筆時品質會下降，而且它預設幾乎不思考。`gemini_prompt_strategy` 為 `detailed-v1`（預設），而且設定檔啟用了 Gemini 3 系列的 flash-lite 時
（`translation_tool/core/provider_prompts.py`）：

| 設定 | 預設 | 作用 |
|---|---|---|
| `lm_translator.gemini_lite_batch_size` | 40 | 各類型每批最多幾筆；與 `initial_batch_size_*` 取較小者。品質優先可改成 10，請求次數約為四倍；`0` 不另外限制 |
| `lm_translator.gemini_thinking_level` | `high` | 送出 `generationConfig.thinkingConfig.thinkingLevel`；其他模型不送這個欄位 |

- 只要有一個啟用的模型是 flash-lite，整個模型池都套用每批上限：換模型重試時沿用同一批，隨時可能輪到 flash-lite。只啟用其他模型時不受影響。
- 失敗縮批的下限改為上限的四分之一（不高於 `min_batch_size`），否則 40 筆的批次低於 `min_batch_size` 就無法再縮。
- 每次請求（含品質重送）最多附上 4,000 token 的對話歷史，最近一組就超過時不附；批次變小、請求變多，完整歷史會重送很多次。session 仍保留 32,000 token，供同模組的其他類型使用。
- 以上（思考強度、每批上限、縮批下限與歷史）都只作用在實際套用專用提示詞的批次；自訂或空白提示詞與 Markdown 批次和 `current` 相同。
- 思考 token 計入 `maxOutputTokens`，也會納入上面的輸出係數校正。

### 估算方式（純本地，不呼叫 `countTokens`）

- 預設 `algorithm=tiktoken_calibrated`，以 `o200k_base` 計算 prompt 與序列化 payload，
  再套用校正係數；目前係數是以 `gemini-3.1-flash-lite` 的 `countTokens` 實測資料取得。
- 若 tiktoken 套件未安裝、encoding 無法載入，或某次編碼失敗，會靜默 fallback 到字元估算：system prompt 的
  ASCII／CJK／其他非 ASCII 為 `0.10 / 0.85 / 1.50`，項目為 `0.22 / 0.62 / 1.50`，
  輸入每個項目加 `38`，輸出 JSON 包裝每個項目加 `12` token。
- 輸出 token 預估仍採原文的字元估算 × `output_token_factor`（預設 1.5）+ 輸出包裝成本；
  成功回應的 `candidatesTokenCount + thoughtsTokenCount` 只用 EMA 校正係數，並不改成直接採用 tiktoken 的精確值。
- 輸入另外計入 system prompt、批次相關的官方／已審核術語提示，以及同一模組 session 保留的對話歷史；這些都只影響輸入預算，不會混入翻譯輸出 KPI。

這組係數不是宣稱 tiktoken 等同 Gemini 或 ChatGPT tokenizer；它是以目前 `config.json` 的實際
翻譯提示詞與 Gemini `countTokens` 觀測值校正出的本地批次規劃器。要重新校正時可直接調整
`config.json` 中 `lm_translator.token_estimator` 下列欄位。`token_estimator.*` 是進階設定，
不會出現在一般設定頁；缺少欄位會使用上述預設值。校正限制是：目前以 30 組 Gemini
`countTokens` 測試群組取得約 2.83% 的群組平均誤差，個別案例仍可能超過 5%，且尚未驗證
ChatGPT tokenizer 的準確度。

設定值的限制如下：字元係數與 item overhead 必須是有限的非負數；
`tiktoken_prompt_scale`／`tiktoken_payload_scale` 必須是有限的正數；
`tiktoken_item_overhead_tokens` 必須是有限的非負數；`tiktoken_request_bias` 則是有限數字，
可以為負數（預設 `-451.55`）。

| 設定 | 用途 |
|---|---|
| `algorithm` | `tiktoken_calibrated`（預設）或 `character`；tiktoken 不可用時自動 fallback |
| `tiktoken_encoding` | tiktoken encoding，預設 `o200k_base` |
| `tiktoken_prompt_scale`、`tiktoken_payload_scale` | prompt／payload 的 provider 校正倍率 |
| `tiktoken_request_bias`、`tiktoken_item_overhead_tokens` | 每次請求與每筆 item 的校正項 |
| `prompt_ascii_tokens_per_char`、`prompt_cjk_tokens_per_char`、`prompt_other_tokens_per_char` | 固定提示詞、重試提示詞與歷史訊息的字元係數 |
| `item_ascii_tokens_per_char`、`item_cjk_tokens_per_char`、`item_other_tokens_per_char` | 翻譯 payload 內容與格式 metadata 的字元係數 |
| `input_item_overhead_tokens` | 輸入 JSON item／欄位的額外成本 |
| `output_item_overhead_tokens` | 輸出 item 包裝成本，也用於實際輸出用量校正 |

### 什麼時候縮小學到的預算

| 情況 | 是否縮小 | 原因 |
|---|---|---|
| 回應被截斷，`finishReason=MAX_TOKENS` 或沒有 meta | 是 | token 上限造成 |
| 回應被截斷，`finishReason=STOP` | 否 | 模型正常結束卻產出壞 JSON，不是大小問題，交給既有的項目數縮小 |
| 漏翻，`finishReason=MAX_TOKENS` | 是 | |
| 漏翻，其他 | 否 | 多半是模型略過項目 |

### 終止保證與契約

- 每次截斷後重試的批次都嚴格變小：先縮小學到的預算；若縮小後批次沒變，才走既有的項目數縮小（有下限，縮到極限就放棄該批並回填原文、標記 `_untranslated`）。
- 不能再縮小的批次如果是回覆格式不符（漏答、id 錯誤、JSON 不完整、沒有 JSON 或空回覆），而且這一批沒有任何模型回報過 `MAX_TOKENS`，會以原內容重送一次；每一批只有一次；預算縮減讓筆數變少後算新的一批，筆數沒變少就不再重送。重送後又遇到限流或連線錯誤時，同一批最多再重試 `CONTRACT_RESEND_MAX_RETRY_ROUNDS`（5）輪（ChatGPT 與連線層沿用各自較小的上限），仍不順就回填原文並繼續後面的批次。
- 回傳維持「輸入前綴、依位置對應」的契約（與翻譯結果的 completion contract 相同），不會錯位，不重翻、不漏翻。

## 設定（`lm_translator` 區段）

| 鍵 | 預設 | 說明 |
|---|---|---|
| `token_budget_enabled` | `true` | `false` = 回到舊行為，只看項目數 |
| `max_input_token_budget` | `256000` | 單批輸入 token 上限，避免單次呼叫吃掉太多 TPM；ChatGPT 實際使用值還會取全域值與模型覆寫上限的較小值 |
| `max_output_tokens` | `65536` | Gemini 的輸出上限，同時是單批輸出預算的來源；ChatGPT 不送這個欄位，只用它估算切批；`0` = 不送輸出上限，切批退回 `65536` |
| `output_token_factor` | `1.5` | 預期輸出 / 輸入係數，範圍 0.3~6.0，會依實際用量校正 |
| `budget_min_scale` | `0.0625` | 撞牆後輸出預算最多縮到設定值的幾倍 |
| `budget_recover_after` | `3` | 連續成功幾批後開始回升 |
| `budget_recover_factor` | `1.5` | 每次回升的倍率（> 1，最大 4） |
| `retry_same_as_source` | `true` | 同一批中譯文與原文相同的項目，在持久化前只重新確認一次 |

缺少的鍵由預設值補上；型別或範圍錯誤在載入設定時就會報錯（`ConfigValidationError`）。

### 單批輸出預算

單批輸出預算沒有獨立設定，直接取輸出上限（`BudgetConfig.from_config` 呼叫 `output_budget_from_caps`），所以預算不會超過 API 會截斷的上限：

- Gemini：取已啟用模型中「有效上限」的最小值，有效上限為該模型的 `max_output_tokens` 覆寫，沒有覆寫則用全域值。
- ChatGPT：只用全域 `max_output_tokens`（Gemini 模型的覆寫不適用）。
- 沒有任何正整數上限（全域為 `0` 且無覆寫），或已啟用的 Gemini 模型全都明確設成 `0` 時，退回預設 `65536`（全域值不會被任何模型使用，不拿來當預算）。
- 舊設定檔留有 `max_output_token_budget`（設定頁不再顯示）時，它只當額外的上限：預算取 `min(上述結果, max_output_token_budget)`，所以不會超過輸出上限，原本刻意設小的單批大小也維持不變。它實際壓低預算時，日誌警告一次並提示可從設定檔移除；不是正整數時忽略。
- 撞牆後的學習縮放（`budget_min_scale` 等）仍作用在這個預算上。

### ChatGPT 本地輸出保護

`call_gemini_requests` 分派到 ChatGPT 時不送 `max_output_tokens`，呼叫端給的上限改成 `output_guard_tokens` 傳給 `call_chatgpt_responses`：

- `_consume_stream` 以 `estimate_text_tokens` 累計串流輸出文字的估算 token，超過 `output_guard_tokens × OUTPUT_GUARD_MARGIN`（1.5）時關閉串流，拋出 `ChatGPTAPIError("incomplete")`。
- 批次翻譯（`_handle_chatgpt_api_error`）與智慧校對把 `incomplete` 當成截斷，縮小批次後重試。
- 批次翻譯的上限是該模型的輸出上限（`_provider_request_kwargs` 的 `output_cap`）；智慧校對是 `smart_review_max_output_tokens`（預設 16384）。
- 估算只算可見輸出，不含推理 token；上限不是正整數時不保護。

### 注意：`max_output_tokens` 不可超過模型上限

65536 等於 Gemini 2.5 Flash 與 3.1 Flash Lite 的上限 65,536，但**高於** Gemini 2.0 Flash 的 8,192。
啟用會超限的模型時 API 會回 400；偵測到 `maxOutputTokens` 或 `max_output_tokens` 相關的 400 時會直接拋出明確錯誤
（請調低 `max_output_tokens`，或設為 `0`），不會一路縮小批次後把每一批都放棄。

## 已知限制

- 預算是程序內的記憶，重啟後從設定值重新開始學習。
- 學到的預算依 profile 保存，不分模型；同一 profile 換模型時不會重置。
- Token budget 欄位可在設定頁「批次與限制」編輯；same-as-source 確認開關位於「翻譯行為設定」的「基本設定」卡。

### 批次間隔與 RPM

`lm_translator.rate_limit.sleep_seconds_between_batches` 是 provider／model 共用的請求最小間隔，預設為 `4` 秒，對每分鐘 15 次（RPM 15）的模型提供基本節流。正常批次、同一次翻譯因 token 或截斷而縮成的內部批次，以及品質 retry 都經過同一個可取消的 request slot；等待中的任務取消時會歸還尚未送出的 slot，已送出的請求不會回收。設定為 `0` 才會停用這個間隔。API 回傳的 `Retry-After` 會推遲同一 provider／model 的共用時鐘，不會讓品質 retry 直接進入第二輪重試；換 Key 緩衝或其他錯誤退避仍由各自流程負責。

request slot 在真正發送前仍可取消，但一旦提交就固定保留，不能被另一個等待者重用。中間等待者取消時，後續未提交的等待者會重新排列；新的 `Retry-After` 也會重新推遲尚未送出的等待者。正式 Gemini／OpenAI 路線將 shared loop 的額外 sleep 設為 `0`，避免與 request slot 雙重等待；shared loop 的 sleep 參數只保留給自訂或測試 translator。

## 依供應商切換的提示詞

`lm_translator.gemini_prompt_strategy` 預設是 `detailed-v1`，設定檔沒有這一欄也一樣；`lm_translator.chatgpt_prompt_strategy` 預設是 `current`。
`current` 送出設定頁的提示詞，行為與沒有專用提示詞時相同。使用 `detailed-v1`（Gemini）或 `compact-v1`（ChatGPT），而且設定頁的提示詞維持預設內容時，
`provider_prompts.build_batch_prompt` 改用專用提示詞；內容改過就照設定送出。改回 `current` 下一批就恢復。
日後修改專用提示詞要新增版本名稱，不直接覆寫已發布的版本。
是否為預設值以正規化後的 SHA-256 判斷，涵蓋曾經提供過的每一版預設值，所以設定檔存著舊版預設值也會套用。
修改 schema 的預設提示詞時，要把新內容的雜湊加進 `_SHIPPED_PROMPT_HASHES`（有測試把關）。

| | Gemini | ChatGPT |
|---|---|---|
| 內容 | 逐步說明加範例，依 lang／KubeJS／FTB／Patchouli 附加規則 | 精簡規則，lang 與 Patchouli 各有換行補充 |
| 官方術語 | 只當參考；查詢前去掉色碼與複數，缺少時不重送 | 逐筆必用，缺少時重送 |
| 同模組已審核譯名 | 逐筆必用，缺少時重送 | 逐筆必用，缺少時重送 |
| 項目的鍵 | 每一筆都附上；多詞項目只取末 120 字 | 只有需要判斷用途的短字串附上 |

「官方術語不重送」只在實際套用專用提示詞時成立；改過提示詞或 `md` 批次照原本規則。兩者都保留來源語系補充；`md` 批次有自己的結構規則，一律使用設定頁的提示詞與格式契約。智慧校對有自己的提示詞，不受影響。

## 譯文與原文相同時重新確認

`lm_translator.retry_same_as_source` 預設為 `true`。每個成功批次中，完全等於原文且含有 alphabetic character 的項目會單獨組成候選 payload；不使用 whitelist、字串長度或格式 heuristic。第二次沿用同一 profile prompt、model、API key、temperature、structured-output contract 與同一模組的 client-side session history，並附加一次確認說明。相同批次內的「相同譯文」與「格式不一致」候選會合併為一次品質 retry；`lang`、`patchouli`、`ftbquests`、`kubejs` 與 `md` 都走共用 batch contract。

批次切分估算會在功能開啟時預留 retry prompt 的輸入 token；實際 retry 估算會包含追加後的 prompt、同批初始 user/model conversation history，以及帶有 `retry_reasons`／`format_issues` 的完整候選 payload。若超過 `max_input_token_budget` 就保留第一次結果，不發出 retry。結果依原 ID 與位置合併回第一批，processed/checkpoint 數量不變。此步驟在 shared loop 寫 Cache、Mod DB 建立 write-back 前完成。第二次仍相同會作為一般結果接受，並可正常寫入 Cache 與 Mod DB；技術錯誤或 structured response 無效時保留第一次結果。使用者取消仍依既有 cancellation contract 中止。

### 官方語系與模組術語

- `assets/official_locales/minecraft/` 固定保存 `en_us.json`、`zh_cn.json`、`zh_tw.json` 與完整性 `manifest.json`，不依 Minecraft 版本分資料夾。
- 語系合併對所有種類共用 `key + en_us + zh_cn` 的官方精確命中；沒有命中時才回到既有 OpenCC 與 `replace_rules.json`。既有輸出資料夾人工譯文與資料庫有效譯文仍優先保留。
- LLM 每批會把相關官方 Minecraft 術語加入中文提示詞。Mod DB 已審核 `lang` 譯文以同一模組與目前 Minecraft 版本為範圍，只有本批原文中出現的術語才會注入 `lang`、Patchouli、Guide、Advancement 與 `md`／`.txt` 路線；術語可出現在句子中，使用大小寫不敏感的詞界判斷，避免把 `Pressured` 誤當成 `Pressure`。同一英文在目前範圍內有多個繁中譯文時會隔離，不任意選第一筆，也不直接覆蓋目前翻譯。資料庫先以模組與版本一次取得有界的已審核候選，再用共享前綴索引做批次文字匹配，避免每 200 筆來源重跑一組 SQL `OR` 條件；沒有本批來源時不查詢整個模組。
- Mod DB 批次以 `(cache_type, batch_group)` 分界；同一模組的不同 kind 批次共用一個 client-side session，模型收到的是同一段歷史，不同模組彼此隔離。預覽、AI 翻譯與 AI 修正翻譯共用相同的 planner 與固定 prompt token 估算；批次內容與動態提示詞的 token 會計入輸入預算，但翻譯輸出 KPI 只計算原始 key/value 內容。開始前的批次數是以當下 session 歷史為基準的下界估算；成功批次會增加 session 歷史，錯誤處理也可能縮小後續批次，因此實際 HTTP 請求數可能高於預估。
- 所有翻譯來源的命中都必須通過同一個品質准入。AI 回應、Mod DB 命中、一般快取命中與 `.md` 舊 `patchouli` fallback 都會檢查 token 與 Guide/Patchouli 硬結構；不一致的命中會回到 AI 待翻譯清單，並禁止寫入快取或 Mod DB。品質 retry 若發生 provider 錯誤，只更新必要的健康狀態與共用冷卻，不進入一般錯誤狀態機，也不增加 retry 次數；第一次有效譯文仍是回退值。

## 相關檔案

- `translation_tool/core/lm_batch_budget.py`：估算、切批、學習狀態
- `translation_tool/core/lm_api_client.py`：`maxOutputTokens`、`meta_out`
- `translation_tool/core/lm_translator_main.py`：截斷診斷、學習與重試
- 測試：`tests/test_lm_batch_budget.py`、`tests/test_lm_api_client_meta.py`、`tests/test_lm_token_budget_integration.py`、`tests/test_config_token_budget.py`

### Per-model 上限（PR-5）

`lm_translator.models.<model>.max_output_tokens` 是 optional override。未設定或為 `null` 時回退到全域 `lm_translator.max_output_tokens`；設為 `0` 時不送輸出上限。ChatGPT 批次翻譯不送輸出上限；Gemini 仍依模型限制處理。舊版只含 `enabled` 的 models schema 不需要 migration。
- 根目錄 `conftest.py`：測試間重置學到的預算
