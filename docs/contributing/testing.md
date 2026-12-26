# 測試策略說明

本文件規範測試分層、回歸流程、執行方式，以及行為風險盤點的使用原則。

## 測試組織
- **總數量**：以 `uv run --isolated python -m pytest --collect-only -q` 為準（不在文件內硬寫數字，避免過期）
- **測試分類**：
  - **單元測試**（unit）：`tests/test_*.py`
  - **表徵測試**（characterization test）：`tests/test_*_characterization.py`
- **`conftest.py` 提供的 helper functions**（**非 pytest fixture**，為一般 Python 函式，需從 `conftest` import 後直接呼叫）：
  - `temp_dir()` — 提供臨時目錄，測試結束後自動清理（內部使用 `tempfile.mkdtemp` + `shutil.rmtree`）
  - `mock_config()` — 回傳測試用 mock 設定字典（`test_mode: True`）
  - `mock_empty_config()` — 回傳空設定字典，用於測試預設值行為
  - `mock_page()`、`mock_filepicker()` — 同為一般 helper 函式，回傳 Flet 測試替身
  - `slow` marker — pytest marker，可用 `-m "not slow"` 排除慢速測試
- **真正的 pytest fixtures**（`autouse`，自動套用到每個測試）：`_isolate_test_runtime_writes`（把執行期寫入導向 `tmp_path`）、`_patch_flet_page_property`

## 各測試類型說明

以下依測試目的區分單元測試與表徵測試。

### 單元測試（unit）
位置：`tests/test_*.py`
目標：驗證每個函式邏輯正確性。涵蓋翻譯、快取、設定、UI 元件等各模組。

### 表徵測試（characterization test）
位置：`tests/test_*_characterization.py`
- `test_bundler_view_characterization.py`
- `test_config_view_characterization.py`
- `test_extractor_view_characterization.py`
- `test_icon_preview_view_characterization.py`
- `test_lm_view_characterization.py`
- `test_lookup_view_characterization.py`
- `test_merge_view_characterization.py`
- `test_qc_view_characterization.py`
- `test_rules_view_characterization.py`
- `test_translation_view_characterization.py`

目標：記錄現有 UI 行為，防止意外 regression。

### Integration / pipeline test

當風險跨越多個模組、檔案格式或輸出階段時，使用固定暫存 fixture 驗證完整資料流，
例如 export → clean → translate fixture → inject。這類測試應斷言最終輸出內容、保留欄位、
來源檔案是否未被修改，以及錯誤／計數狀態；只斷言函式被呼叫或計數器增加，不足以證明
pipeline 行為正確。

### Fake fixture 與真實服務的界線

Fake translator、fake API、固定 clock 與 `tmp_path` fixture 適合建立 deterministic
regression，能證明本地解析、轉換、輸出與錯誤處理的行為。它們不能證明供應商 API、網路、
認證、模型品質或大型真實模組包的相容性。真實網路／真實 API 不應成為一般回歸測試的必要
條件；需要時應另列為非 deterministic 的整合或人工驗收。

## 如何執行測試

```bash
uv run --isolated python -m pytest                    # 全部
uv run --isolated python -m pytest tests/test_xxx.py  # 單一檔案
uv run --isolated python -m pytest -k "cache"        # 只跑含 "cache" 的測試
uv run --isolated python -m pytest -m "not slow"     # 排除 slow marker 的測試
uv run --isolated python -m pytest -x                 # 遇錯即停
```

## CI 測試維護

[CI 工作流程](../../.github/workflows/ci.yml) 在 PR 和推送至 `main` 時執行。同一個 PR 有新提交時，請查看最新提交的結果，舊一輪可能已取消。

### 找出失敗的測試組

先看 `plan` 能否產生矩陣，再打開失敗的 `pytest` 工作，從 `Run tests` 複製完整測試名稱（含參數）。一組失敗時，其餘組仍會跑完。`test` 彙整分組結果，並要求 `plan` 成功。

| 組別 | 負責範圍 | 測試檔案範例 |
| --- | --- | --- |
| `database` | 資料庫查詢、版本、條目 | `tests/test_translation_db_core.py` |
| `quality` | 智慧校對、品質篩選、格式與參數預覽 | `tests/test_printf_mapping_panel.py` |
| `moddb` | 模組資料庫介面、掃描與輸出保護 | `tests/test_moddb_unavailable_output.py` |
| `ui` | 共用介面、設定與操作流程 | `tests/test_pipeline_one_click_dialog_behavior.py` |
| `packs` | 資源包、合併、部署與檔案格式 | `tests/test_overlay_managed_deploy.py` |
| `core` | 翻譯引擎、共用工具及其餘測試 | `tests/test_ci_pytest.py` |

`core` 也負責產生文件的一致性與連結檢查。若 `test` 通過但 CI 仍失敗，請分別查看 Java 17／21 格式對照、Java 21 工作中的 Hypothesis、PR 的 `lint` 及套件稽核 `audit`。稽核失敗時，先比對鎖定版本、公告編號與主分支結果，再查修正版及實際使用範圍。相同公告仍需追蹤。

### 在本機重現

在專案根目錄執行。對照 CI 時使用 Python 3.12、Node.js 22 和可匯入的 Tkinter。Java 對照測試的完整設定見[格式檢查說明](../developer-guide/minecraft-format.md)。

```powershell
uv sync --frozen --all-groups
# 單一失敗案例
uv run --frozen python -m pytest -q "tests/test_moddb_unavailable_output.py::test_merge_stops_and_keeps_the_previous_output[busy]"
# 整組重現，將 moddb 換成上表的組別名稱
uv run --frozen python -m pytest -p tools.ci_pytest --ci-group moddb -q --durations=10
# 完整收集與全套執行
uv run --frozen python -m pytest --collect-only -q
uv run --frozen python -m pytest -q
```

單組輸出中的 `deselected` 是分給其他組或被篩選掉的案例。`skipped` 是已選取但略過的案例，加上 `-rs` 可查看原因。單跑通過而整組失敗時，先檢查測試順序、共用快取、暫存檔與尚未釋放的連線。

### 新增、移動或重新分組

1. 新增符合 pytest 收集規則的測試檔。[分組程式](../../tools/ci_pytest.py) 取檔名去掉 `test_` 與副檔名，依 `PREFIXES` 順序採用第一個符合的前綴。其餘名稱含 `_view` 或 `dialog` 時歸入 `ui`，最後才歸入 `core`。同一檔案的參數化案例都在同一組。
2. 先確認新測試能被收集，再指定預期組別和檔案執行 `--collect-only`。若結果為零，檢查名稱與前綴順序。增加組別時同步更新分組規則、[分組測試](../../tests/test_ci_pytest.py) 的範例及上表。矩陣直接讀取 `GROUPS`，毋須另列檔名清單。調整 `core` 名稱時也要同步更新工作流程中的文件檢查條件。
3. 以下兩行指令分別列出矩陣及執行全套測試。CI 的 `core` 組會保留分組前的完整清單，分組自測逐組重播選取過程，核對每個案例恰好出現一次。若在本機指定單一檔案，則只能核對那個檔案。

```powershell
uv run --frozen python tools/ci_pytest.py
uv run --frozen python -m pytest -q
```

### 排查效能與計時失敗

- 先比較數次相同環境下的 `--durations=10`。分清楚等待 runner、安裝、收集與案例執行的時間。若同一組經常最晚完成，優先檢查慢案例，再考慮依功能移動整批測試。以 `plan` 開始至 `test` 結束衡量等待時間，另計所有 runner 的總用量。
- 長文字面板每次用 3,000 個參數建立新面板，量三次首次展開。每次都核對呈現內容，中位數須小於一秒。失敗時查看三次量測、單跑與整組的差異，並檢查是否提前建立元件或重複繪製。
- SQLite 鎖定案例使用測試資料庫和真實連線。`_shorten_sqlite_wait` 只把指定測試的 SQLite 鎖定等待縮短為 50 毫秒，與應用層重試分開。檢查取消、保留舊成品及檢查點、解鎖後重跑等結果。驗證等待解鎖成功的案例保留預設等待時間。
- 提交分組或計時變更前，重跑受影響組別，確認最新提交的所有分組與 `test` 都成功。修改文件後執行 `uv run --frozen python tools/check_doc_links.py`。

## Bug regression workflow

遇到 production bug 時，依下列順序建立可維護的證據：

```text
Production bug
→ failing regression
→ search the same bug class and adjacent callers
→ focused GREEN test
→ impacted subsystem / pipeline tests
→ full regression
→ real-Flet acceptance when UI or runtime behavior is affected
```

測試新增或修正後，先確認失敗測試確實重現問題，再確認 GREEN 測試斷言輸出、狀態、事件或
檔案內容。搜尋同一 bug class 的目的，是避免只修一個字串或單一路徑而漏掉相鄰格式、狀態
與 caller；測試數量本身不代表行為覆蓋完整。

## 覆蓋率

目前 `pyproject.toml` 與 `uv.lock` **沒有安裝 pytest-cov**，因此不得把
`pytest --cov` 當成既定命令。若日後核准 coverage 工具，先加入 dev
dependency、更新 lock，再以「風險 × 覆蓋」使用，不設全專案百分比門檻。
引擎風險路徑的行為證據以對應測試的 assertion 為準（輸出、狀態、事件或檔案內容），
不以測試數量、import 測試或 mock 被呼叫推論行為覆蓋率。

## 真實 UI 與效能驗收

- 真實 Flet 截圖／跨頁任務矩陣：`docs/contributing/ui-visual-acceptance.md`
- 可重現效能契約：`docs/developer-guide/performance.md`

## 變更與測試層級

- 純函式、格式解析、錯誤分類：unit／characterization。
- 跨檔案格式、輸出寫回、checkpoint、cache 或翻譯流程：integration／pipeline fixture。
- Flet layout、Dialog、導航、任務生命週期或 renderer 行為：real-Flet／Playwright acceptance，
  並依 `docs/contributing/ui-visual-acceptance.md` 的契約人工檢查截圖。
- 高風險引擎路徑、取消／恢復、資料遺失或覆寫風險：先跑 focused regression，再跑受影響
  subsystem，最後視範圍執行 full regression。

## 新增測試的 SOP

1. 在 `tests/test_<module>.py` 新增（若無則新建）
2. 視需要使用 pytest 內建 fixtures（如 `tmp_path`、`monkeypatch`），或從 `conftest.py` import 共用 helper 函式（`temp_dir`、`mock_config` 等）
3. 測試函式命名：`test_<function>_<scenario>`
4. 提交前確認 `uv run pytest` 全部通過

## 注意事項

- **不要 mock 太多層次**：unit test 應隔離，專注單一函式邏輯
- **characterization test 用 `-x`**：遇錯即停，防止意外通過
- **測試失敗時**：第一步先確認是否為 CI 環境差異（如 `charset_normalizer` 的虛擬環境問題）
