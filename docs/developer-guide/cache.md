# Cache 系統架構

> 更新：2026-03-30（由 `cache_store.py`、`cache_manager.py`、`cache_search.py` 逆向文件化）

---

## 目的

避免對相同原文重複呼叫 LLM。翻譯前先查 cache，命中則直接回傳；未命中才翻譯並寫入 cache。

---

## 核心元件

| 元件 | 檔案 | 職責 |
|------|------|------|
| CacheRuntimeState | `cache_store.py` | 持有翻譯快取本體（thread-safe dict） |
| cache_manager | `cache_manager.py` | 公開 API façade，協調載入/儲存/查詢 |
| cache_search | `cache_search.py` | SQLite FTS5 全文搜尋引擎（低層實作） |
| cache_search_facade | `cache_search_facade.py` | 搜尋 API façade，封裝 FTS5 / 模糊比對 |
| cache_overview | `cache_overview.py` | cache 概覽（各 type 統計資訊）建構 |
| cache_loader | `cache_loader.py` | 從磁碟讀取 cache 檔案 |
| cache_shards | `cache_shards.py` | 滾動分片管理（每片 2500 筆） |

---

## Cache 類型

```
CACHE_TYPES = ["lang", "patchouli", "ftbquests", "kubejs", "md"]
```

每個類型對應一種翻譯來源，各自獨立儲存。

---

## 資料結構

```python
CacheRuntimeState:
  translation_cache: dict[str, dict[str, Any]]   # {cache_type: {key: {src, dst, mod, path}}}
  cache_file_path: dict[str, Path]              # 各類型對應的磁碟檔案
  initialized: bool
  session_new_entries: dict[str, dict[str, Any]]  # 本次執行階段新增的項目（flush 前暂存）
  is_dirty: dict[str, bool]                    # 是否有未儲存的變更
  cache_lock: threading.RLock                   # 執行緒安全鎖
```

**Cache 條目格式**：
```python
{
    "src": "原始英文文字",   # 翻譯前
    "dst": "譯後繁體中文",   # 翻譯後
    "mod": "mod_id",         # 可選：所屬模組
    "path": "lang/en_us.json" # 可選：來源檔案
}
```

---

## 儲存格式：滾動分片

- 每個 cache_type 的資料寫入**分片檔案**（shard）
- 分片容量：**2500 筆/片**
- 目前的分片讀不出來時（內容損壞或被其他程式鎖住）保留原檔、改寫下一片，不以新內容取代
- 檔案命名：`{cache_type}_{流水號}.json`（例如 `lang_00001.json`，遞增流水號）
- 活躍分片標記：`cache_dir/.active`（目前使用中的分片編號）
- 另有時間戳分片 `{cache_type}_{mmddHHMMSS}-{seq}.json`：翻譯頁的「每次寫入新快取分片」開啟、或快取管理頁的「新分片」會整批寫入一個獨立檔案，不動 `.active`。載入時依 `.shard_order` 的寫入序號由舊到新覆蓋，與檔名無關；不提供合併分片
- `.active` 可能指向不存在的編號分片（只用過時間戳分片時）；快取管理頁此時顯示「沒有可補滿的編號分片」

容量滿時自動輪轉（`force_rotate_shard()` 可強制新建分片）。

---

## 翻譯快取鍵與升版

共用 LM 翻譯的快取鍵由
`translation_tool/core/lm_translator_shared_cache.py` 的 `CacheRule.make_key`
統一建立；翻譯入口、批次翻譯與智慧校對不可各自拼接另一套鍵。當條目帶有模組身分或
pack scope 時，使用結構化的 **v3** 鍵，欄位依序保留鍵模式、來源路徑、原文（path
模式除外）、模組 ID、pack scope 與來源語系，並以長度前綴分隔，避免路徑或文字本身的
分隔符造成碰撞。

沒有模組身分與 pack scope 的舊條目仍沿用既有鍵格式，讓既有快取可以相容讀取；這不代表
不同來源可以共用新條目。非 `en_us` 的來源語系會成為快取身分的一部分，無法判定來源語系
的條目使用 `unknown:<entry_id>` 隔離，而且不會被當成可接受的快取命中。命中前仍會驗證
原文與格式，不能只因為鍵相同就套用譯文。

v3 是**翻譯語意鍵版本**，不是 SQLite schema、快取分片容量或分片檔案格式版本。若鍵的
欄位、來源身分或命中條件改變，必須同步升級鍵版本、補上碰撞／跨來源／跨語系回歸測試，
並在變更說明中記錄相容策略；不要以刪除整個快取目錄代替版本化設計。

## Cache 查找流程

```
lm_translator_main 翻譯一個 key:
  │
  ├─→ get_from_cache(type, key)
  │     └─→ 回傳 dst（string）或 None
  │
  ├─ Cache HIT → 直接使用，不呼叫 LLM
  │
  └─ Cache MISS → 呼叫 LLM → add_to_cache(type, key, src, dst)
                         └─→ 寫入 session_new_entries（記憶體）
                             └─→ session 結束 → save_translation_cache()
                                   └─→ 寫入磁碟分片
```

---

## 搜尋功能

`cache_search_facade.py` 封裝兩種搜尋，對外統一 API：

| 功能 | 實作 | 用法 |
|------|------|------|
| 全文搜尋 | SQLite FTS5 | `search_cache(query, cache_type, limit)` |
| 模糊比對 | difflib SequenceMatcher | `find_similar_translations(text, threshold=0.6)` |

> 低層實作在 `cache_search.py`；一般呼叫端應使用 `cache_manager` façade 的
> `search_cache()` / `find_similar_translations()`，而非直接引用 `cache_search.py`。

---

## 關鍵 API 一覽

```python
# 初始化（app 啟動時自動呼叫）
initialize_translation_cache()

# 查詢
get_from_cache(cache_type, key) -> str | None     # 回傳 dst
get_cache_entry(cache_type, key) -> dict | None    # 回傳完整條目

# 新增（記憶體）
add_to_cache(cache_type, key, src, dst, mod=..., path=...)
add_to_cache_batch(cache_type, [(key, src, dst), ...])

# 儲存（磁碟）
save_translation_cache(cache_type)                  # 將 session_new_entries flush 到分片

# 分片管理
get_active_shard_id(cache_type) -> str
force_rotate_shard(cache_type) -> bool

# 搜尋（由 cache_search_facade 提供）
search_cache(query, cache_type=None, limit=50)
find_similar_translations(text, threshold=0.6)
get_search_engine()                                 # 取得搜尋引擎實例
rebuild_search_index()                               # 重建所有類型索引
rebuild_search_index_for_type(cache_type)            # 重建指定類型索引
```

---

## 與翻譯流程的關係

在 `lm_translator_shared_loop.py` 的翻譯迴圈中：

1. 迴圈每次處理的 key，先查 `get_from_cache()`
2. 命中則直接 append 到結果；未命中才送 LLM
3. LLM 回傳後，`add_to_cache()` 寫入 session_new_entries
4. 整批完成後 `save_translation_cache()` 一次性寫入磁碟

---

## 注意事項

- **永久保存**：cache 不會過期，設計上永久保留所有翻譯記錄
- **寫入安全**：`add_to_cache()`、`add_to_cache_batch()`、`save_translation_cache()` 等寫入 API
  內部透過 `cache_lock`（`threading.RLock`）保護，確保多執行緒安全。
- **讀取安全**：`get_from_cache()`、`get_cache_entry()` 等讀取 API **不拿 lock**，直接讀取
  `translation_cache` dict。Python GIL 使簡單 dict 讀取（`dict.get()`）具備原子性，
  故在 Flet UI 背景執行緒中使用是安全的；但**不支援 read-then-write 的複合操作**。
- **延遲寫入**：翻譯結果先寫記憶體（`session_new_entries`），session 結束才 flush 磁碟，避免大量小寫入
