# 提示詞品質評測

`tools/prompt_eval.py` 比較同一個供應商的現行提示詞與專用提示詞。CI 只跑離線測試（`tests/test_prompt_eval.py`），不需要登入、金鑰、資料庫或遊戲。

## 題目檔

```json
[{"id": "Q1", "group": "一般", "type": "短詞", "kind": "lang", "key": "item.demo.lead",
  "source": "Lead", "answer": "拴繩", "reference": "鉛"}]
```

`id`、`group`、`type`、`kind`、`key`、`source` 必須是有內容的文字；`answer` 與 `reference` 可省略。有寫就必須是文字。盲評表只會出現 `reference` 以外的這些欄位；題目檔另外附的欄位不保存，也不會交給評審。任何欄位含有可辨識的金鑰時拒絕凍結；只認得固定格式的金鑰，不能取代自己檢查題目。

## 流程

```bash
python -m tools.prompt_eval freeze D:/eval/r1 --samples D:/eval/題目.json --provider chatgpt
python -m tools.prompt_eval run D:/eval/r1 --config config.json --max-requests 20 --live
python -m tools.prompt_eval blind D:/eval/r1
python -m tools.prompt_eval report D:/eval/r1 甲.json 乙.json
```

1. `freeze` 用產品的組裝程式產生兩種提示詞的請求，並把題目與請求的 SHA-256 寫進 `frozen.json`。兩種提示詞的批次、題序與內容相同，只差系統提示詞（Gemini 專用版另外附上鍵）；同模組已審核譯名不放進提示詞，避免洩漏答案。凍結後改過任何一個檔案或 `frozen.json`，後面的步驟都會停止，執行到一半改也一樣。工作夾裡已有評測檔案時不能重新凍結，請換新的資料夾。
2. `run` 沒有加 `--live` 時不送出請求。每次送出前先寫入 `ledger.jsonl`，失敗與中斷的請求也算在 `--max-requests` 內。重跑只補沒有有效結果的批次；供應商回報錯誤時立即停止，不自動重試。設定檔讀不到、數值不對、沒有金鑰或沒有登入時，記帳前就停止。每次只送一個 HTTP 請求：重新導向、登入過期或額度用完時的自動重送都會被擋下，重跑才會再送。整批譯文都空白算失敗，重跑會再試；只有部分空白時保留其他譯文，空白的題目算沒有回覆。帳本與結果都綁定這次凍結的內容，對不上就停止。同一個工作夾一次只能執行一個指令，`run` 還在跑時不能產生盲評表或報告。
3. `blind` 產生 `blind.json`（給評審）與 `blind_key.json`（評完才看）。同一題相同的譯文只出現一次，題目附的 `reference` 會混進去。評的是產品整理過的第一次回覆（例如專用提示詞會把 `§` 還原成原文的 `&`），原始回覆留在 `results.jsonl`。代碼由題號與譯文算出：補跑之後要重新執行 `blind`，沒變的譯文代碼不變，只需要補評新的代碼；評分和目前的譯文對不上，或 `blind.json` 被改過時，`report` 會停止。
4. 評審各自交一份 `{代碼: {"grade": 評等, "unusable": 是否影響使用, "reason": 理由}}`。評等是「正確」「可接受」「輕微問題」「重大錯誤」「無法判定」。
5. `report` 寫出 `report.json`。多位評審時採較嚴的評等。

## 讀報告

- `passed`：語意正確或可接受、產品檢查沒有退回，而且沒有評審判定影響使用。
- `product_rejected`：產品會要求重送的格式、數字方向與必用術語問題；只是和原文相同不算。
- `product_rejected`、`unusable` 與 `grades` 分開計算，不互相取代。
- `reversal_checked` 是有內容可以檢查的題數：原文提到方向、增減這類有相反說法的詞，或原文與譯文都有數字；格式碼與佔位符裡的數字不算。`reversal_found` 是找到衝突的題數。沒有可檢查的內容時，明細記為「未測」。
- 沒有送出的題目列在 `untested`；有送出但中斷、格式錯誤或譯文空白的列在 `unanswered`，不算通過。兩種提示詞都有譯文的題目才列入 `paired`。
- `after_product_retry` 固定是「未測」：評的是第一次回覆，不含產品的品質重送。
- `requests_attempted` 是帳本的次數，也就是扣掉的額度；連線前就失敗的那一次也算在內，所以可能比供應商實際收到的多。
- 評測使用產品的預設提示詞與全域輸出上限，不套用你自訂的提示詞或個別模型的輸出上限。
- 用量包含失敗與重跑的每一次送出。`output_tokens` 含思考用量，`thinking_tokens_reported` 是其中的思考部分；`models_requested` 是設定要求的模型，`models_reported` 是供應商回報的實際版本，沒有回報時是空的。任何一次沒有回報，`input_tokens`、`output_tokens` 就是空值，`*_reported` 是有回報的部分，`*_missing_attempts` 是沒有回報的次數。`system_tokens_estimated_sent`、`system_tokens_estimated_unsent` 是系統提示詞的估計值，分開列出已送出與未送出。

工作夾含有模組原文與模型回覆，請放在專案資料夾外，不要提交到 Git。看過結果的題目只能當回歸題，調整提示詞之後要換新的題目驗收。
