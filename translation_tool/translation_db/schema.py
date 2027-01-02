"""schema.py

Mod 翻譯資料庫（SQLite）的資料表結構、來源代碼與連線設定。

資料模型（譯文跟「內容」綁定，版本只是標示內容出現在哪個遊戲版本）：

- ``entry``：某個遊戲版本中的一個可翻譯項目 ``(類型, 版本, 模組, 鍵值) → 原文``。
  「相同內容」以 ``(類型, 模組, 鍵值, 原文)`` 判斷，可橫跨版本。
- ``translation``：掛在 entry 上的譯文，同一個 entry 可有多個來源，每個來源最多一筆。
- ``effective``：每個 entry 依來源優先序選出的「生效譯文」，寫入時維護，讀取不必重算。
- ``history``：手動更新、AI 舊譯文重翻與還原的異動紀錄；一般每個條目保留最近五筆，
  另外保留最近一次人工審核；尚未完成 JSON 對帳的智慧校對 marker 會暫時保留。
- ``src_change``：掃描／翻譯時發現「鍵值相同但原文已變動」的紀錄（歷史，不影響查詢）。
- ``entry_variant`` / ``variant_translation``：同一個條目的「其他原文」及其譯文，結構與
  ``entry`` / ``translation`` 同形；由 ``variants.py`` 獨佔讀寫（見 ADR 0007）。
- ``scan_run``：掃描紀錄。
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from translation_tool.translation_db.required_structure import (
    CORE_TABLES,
    missing_structure,
)

_LOG = logging.getLogger(__name__)

KEEP_REVIEW_FLAG = "keep_review_on_text_change"  # 交易內暫時存在的 meta 旗標
SCHEMA_VERSION = 20

KIND_LANG = "lang"
KIND_PATCHOULI = "patchouli"
KIND_GUIDE = "guide"  # 指南（.md／.txt 文字檔，依段落切成條目）
KIND_ADVANCEMENT = "advancement"  # 進度的顯示文字（data/<模組>/advancement(s)/）
KIND_KUBEJS_SCRIPT = "kubejs_script"  # KubeJS 靜態可定位的 literal 文字
KIND_KUBEJS_LANG = "kubejs_lang"  # KubeJS Lang JSON／ClientEvents.lang 語系
KIND_FTB_QUESTS = "ftb_quests"  # FTB Quests 任務本體的 literal 欄位
KIND_FTB_QUEST_LANG = "ftb_quest_lang"  # FTB Quests 語系 SNBT

# DB kind → translation cache bucket. The LM prompt is selected from this
# bucket, so all producers of DB-backed translation items must use this map.
_CACHE_TYPE_BY_KIND = {
    KIND_LANG: KIND_LANG,
    KIND_PATCHOULI: KIND_PATCHOULI,
    KIND_GUIDE: "md",
    KIND_ADVANCEMENT: KIND_PATCHOULI,
    # Keep the existing plugin-specific cache/profile contracts.  Mapping
    # these entries to generic lang/patchouli would make ModDB translation use
    # the wrong prompt, batch budget, and cache namespace.
    KIND_KUBEJS_SCRIPT: "kubejs",
    KIND_KUBEJS_LANG: "kubejs",
    KIND_FTB_QUESTS: "ftbquests",
    KIND_FTB_QUEST_LANG: "ftbquests",
}


def cache_type_for_kind(kind: str | None) -> str:
    """回傳資料庫條目種類共用的翻譯快取分桶。"""
    return _CACHE_TYPE_BY_KIND.get(str(kind or ""), KIND_PATCHOULI)


# 來源代碼（寫入資料庫後不可更動）
SRC_AI = 0
SRC_JAR_TW = 1
SRC_JAR_CN = 2  # 簡中經 OpenCC 轉繁
SRC_SUBTITLE = 3  # 釘宮翻譯組（舊設定別名：町宮字幕組）
SRC_I18N = 4
SRC_CUSTOM = 5
SRC_MANUAL = 6
SRC_AI_REPAIR = 7
SRC_CROSS_VERSION = 8  # 沿用其他版本已審核的譯文（獨立一列，不覆寫目標原本的來源）
# 由模型產生的譯文；未審核時不能當成可信譯文（見 ``TranslationDB.is_untrusted_conflict``）
AI_SOURCES = (SRC_AI, SRC_AI_REPAIR)

SOURCE_NAMES: dict[int, str] = {
    SRC_AI: "AI 機翻",
    SRC_JAR_TW: "模組自帶繁中",
    SRC_JAR_CN: "簡中轉繁",
    SRC_SUBTITLE: "釘宮翻譯組",
    SRC_I18N: "i18n 轉換",
    SRC_CUSTOM: "自訂補充",
    SRC_MANUAL: "人工",
    SRC_AI_REPAIR: "AI補譯修正",
    SRC_CROSS_VERSION: "跨版本沿用",
}

BUILTIN_SOURCE_NAMES: dict[int, str] = dict(SOURCE_NAMES)

# 「同文統一」批次寫入列的 checker。譯文是從另一個條目抄來的，沒有人逐筆看過這一筆，
# 所以可以輸出，但不能當成翻譯其他條目的依據（``sql_helpers.reference_review_sql``）。
SAME_TEXT_CHECKER = "同文統一"

# 使用者在設定「來源優先順序」輸入的新名稱會成為自訂來源：代碼從這裡開始往上配發，
# 登錄在資料庫 meta（custom_sources），寫入後不可更動、不重複使用。
CUSTOM_SOURCE_BASE = 100


# 預設優先序（先者優先）；已校驗（checker 不為空）者永遠最優先
DEFAULT_PRIORITY: tuple[int, ...] = (
    SRC_MANUAL,
    SRC_SUBTITLE,
    SRC_CUSTOM,
    SRC_JAR_TW,
    SRC_I18N,
    SRC_JAR_CN,
    SRC_AI,
)

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entry (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,
    mc_version TEXT NOT NULL,
    mod_id     TEXT NOT NULL,
    key        TEXT NOT NULL,
    en_us      TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (kind, mc_version, mod_id, key)
);
CREATE INDEX IF NOT EXISTS idx_entry_content ON entry (kind, mod_id, key, en_us);
-- Mod DB 已審核術語候選依模組與版本快取；最終術語上限在 Python 衝突排除後套用。
CREATE INDEX IF NOT EXISTS idx_entry_kind_mod_key ON entry (kind, mod_id, key);
CREATE INDEX IF NOT EXISTS idx_entry_mod ON entry (mc_version, mod_id);
CREATE INDEX IF NOT EXISTS idx_entry_list_order
    ON entry (mc_version, mod_id, kind, key, id);
CREATE INDEX IF NOT EXISTS idx_entry_mod_id ON entry (mod_id);
-- 版本內依編號排序（兩段式排序的第二段：沒有活動時間或更新時間的條目）
CREATE INDEX IF NOT EXISTS idx_entry_version ON entry (mc_version);
CREATE INDEX IF NOT EXISTS idx_entry_en ON entry (en_us);

CREATE TABLE IF NOT EXISTS translation (
    id         INTEGER PRIMARY KEY,
    entry_id   INTEGER NOT NULL REFERENCES entry (id) ON DELETE CASCADE,
    source     INTEGER NOT NULL,
    zh_tw      TEXT NOT NULL DEFAULT '',
    zh_cn      TEXT NOT NULL DEFAULT '',
    checker    TEXT NOT NULL DEFAULT '',
    review_status TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revision   INTEGER NOT NULL DEFAULT 0,
    UNIQUE (entry_id, source)
);

CREATE TABLE IF NOT EXISTS effective (
    entry_id INTEGER PRIMARY KEY REFERENCES entry (id) ON DELETE CASCADE,
    zh_tw    TEXT NOT NULL,
    source   INTEGER NOT NULL,
    checker  TEXT NOT NULL DEFAULT '',
    review_status TEXT
);

CREATE TABLE IF NOT EXISTS history (
    id          INTEGER PRIMARY KEY,
    entry_id    INTEGER NOT NULL REFERENCES entry (id) ON DELETE CASCADE,
    batch       TEXT NOT NULL,
    at          TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    actor       TEXT NOT NULL DEFAULT '',
    action      TEXT NOT NULL,
    old_zh_tw   TEXT NOT NULL DEFAULT '',
    new_zh_tw   TEXT NOT NULL DEFAULT '',
    prev_manual TEXT,
    prev_checker TEXT,
    prev_review_status TEXT,
    new_checker TEXT,
    new_review_status TEXT,
    prev_revision INTEGER,
    new_revision INTEGER,
    source_id   INTEGER,
    repair_prev_zh_tw TEXT,
    note        TEXT NOT NULL DEFAULT '',
    -- JSON 投影尚未確認時的 recovery marker 不得被歷史保留清理掉。
    projection_state TEXT NOT NULL DEFAULT 'projected'
);
CREATE INDEX IF NOT EXISTS idx_history_entry ON history (entry_id);
CREATE INDEX IF NOT EXISTS idx_history_entry_id_desc ON history (entry_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_history_batch ON history (batch);
CREATE INDEX IF NOT EXISTS idx_history_entry_action_at ON history (entry_id, action, at);
-- 智慧校對套用紀錄對帳：依 note 前綴（run=<id>; ordinal=）取範圍，只索引套用紀錄
CREATE INDEX IF NOT EXISTS idx_history_smart_review_apply
    ON history (note) WHERE action='smart_review_apply';

CREATE TABLE IF NOT EXISTS src_change (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,
    mc_version  TEXT NOT NULL,
    mod_id      TEXT NOT NULL,
    key         TEXT NOT NULL,
    old_en      TEXT NOT NULL,
    new_en      TEXT NOT NULL,
    detected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (kind, mc_version, mod_id, key, new_en)
);

-- 同一條目的其他原文（entry.en_us 是主原文）；譯文掛在 variant_translation，
-- 與 entry／translation 同形，日後要升級成「鍵值＋原文」完整變體模型只需搬資料。
CREATE TABLE IF NOT EXISTS entry_variant (
    id         INTEGER PRIMARY KEY,
    entry_id   INTEGER NOT NULL REFERENCES entry (id) ON DELETE CASCADE,
    en_us      TEXT NOT NULL,
    first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (entry_id, en_us)
);

CREATE TABLE IF NOT EXISTS variant_translation (
    id         INTEGER PRIMARY KEY,
    variant_id INTEGER NOT NULL REFERENCES entry_variant (id) ON DELETE CASCADE,
    source     INTEGER NOT NULL,
    zh_tw      TEXT NOT NULL DEFAULT '',
    zh_cn      TEXT NOT NULL DEFAULT '',
    checker    TEXT NOT NULL DEFAULT '',
    review_status TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revision   INTEGER NOT NULL DEFAULT 0,
    UNIQUE (variant_id, source)
);

CREATE INDEX IF NOT EXISTS idx_entry_variant_text ON entry_variant (en_us);

-- 其他原文的人工操作記錄（儲存、沿用、審核、還原）；old_*／new_* 是該來源列操作前後的內容
CREATE TABLE IF NOT EXISTS variant_history (
    id                INTEGER PRIMARY KEY,
    variant_id        INTEGER NOT NULL REFERENCES entry_variant (id) ON DELETE CASCADE,
    batch             TEXT NOT NULL,
    at                TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    actor             TEXT NOT NULL DEFAULT '',
    action            TEXT NOT NULL,
    source            INTEGER NOT NULL,
    old_zh_tw         TEXT NOT NULL DEFAULT '',
    old_checker       TEXT NOT NULL DEFAULT '',
    old_review_status TEXT,
    new_zh_tw         TEXT NOT NULL DEFAULT '',
    new_checker       TEXT NOT NULL DEFAULT '',
    new_review_status TEXT
);
CREATE INDEX IF NOT EXISTS idx_variant_history_variant
    ON variant_history (variant_id, id);

-- 統計快取：依 meta.data_gen（每次寫入交易遞增）判斷是否過期，跨連線、跨重啟都有效
CREATE TABLE IF NOT EXISTS stat_cache (
    key   TEXT PRIMARY KEY,
    gen   TEXT NOT NULL,
    value TEXT NOT NULL
);

-- 資料庫清理批次：刪除前的整批快照（JSON），供還原
CREATE TABLE IF NOT EXISTS cleanup_batch (
    id          TEXT PRIMARY KEY,
    mc_version  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    entry_count INTEGER NOT NULL,
    payload     TEXT NOT NULL,
    reverted_at TEXT
);

-- 路徑別名合併批次：與「刪除垃圾條目」分開保存，允許安全預覽與復原。
CREATE TABLE IF NOT EXISTS duplicate_merge_batch (
    id          TEXT PRIMARY KEY,
    mc_version  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    group_count INTEGER NOT NULL,
    entry_count INTEGER NOT NULL,
    payload     TEXT NOT NULL,
    reverted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_duplicate_merge_batch_created
    ON duplicate_merge_batch (created_at DESC);

CREATE TABLE IF NOT EXISTS scan_run (
    id          INTEGER PRIMARY KEY,
    mc_version  TEXT NOT NULL,
    folder      TEXT NOT NULL,
    started_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    stats       TEXT NOT NULL DEFAULT '{}'
);

-- 來源內容的完整處置紀錄。有效內容進 entry；無法安全輸出的內容也必須
-- 留下可查的 pending／parse_failed／excluded 紀錄，不能只存在 UI 日誌或被靜默丟棄。
-- scan_run_id 為 NULL 時代表流水線 manifest 的處置紀錄。
CREATE TABLE IF NOT EXISTS content_issue (
    id            INTEGER PRIMARY KEY,
    scan_run_id   INTEGER REFERENCES scan_run (id) ON DELETE CASCADE,
    origin        TEXT NOT NULL,
    mc_version    TEXT NOT NULL,
    context       TEXT NOT NULL,
    source_archive TEXT NOT NULL,
    source_member TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL,
    status        TEXT NOT NULL,
    reason        TEXT NOT NULL,
    detail        TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (
        origin, mc_version, context, source_archive, source_member,
        kind, status, reason
    )
);
CREATE INDEX IF NOT EXISTS idx_content_issue_context
    ON content_issue (mc_version, context, origin, id DESC);
CREATE INDEX IF NOT EXISTS idx_content_issue_status
    ON content_issue (status, created_at DESC);

-- 可安全回寫來源的精確身分；一個 entry 可由多個 pack／來源引用，
-- 但每個來源檔案與 selector 只保留一份 metadata。
CREATE TABLE IF NOT EXISTS entry_origin (
    id             INTEGER PRIMARY KEY,
    entry_id       INTEGER NOT NULL REFERENCES entry (id) ON DELETE CASCADE,
    pack_scope     TEXT NOT NULL DEFAULT '',
    source_kind    TEXT NOT NULL,
    source_path    TEXT NOT NULL,
    selector       TEXT NOT NULL,
    source_hash    TEXT NOT NULL DEFAULT '',
    format_profile TEXT NOT NULL DEFAULT '',
    source_locale  TEXT,
    created_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (entry_id, pack_scope, source_kind, source_path, selector)
);
CREATE INDEX IF NOT EXISTS idx_entry_origin_entry ON entry_origin (entry_id);
CREATE INDEX IF NOT EXISTS idx_entry_origin_scope
    ON entry_origin (pack_scope, source_kind, source_path);
-- idx_entry_origin_locale 會在所有來源語系 migration 完成後建立。
-- 不可在這裡建立：舊版 entry_origin 尚未有 source_locale 時，
-- CREATE INDEX 會先於 v16 migration 失敗，導致 migration 永遠無法開始。

-- 跨格式引用（例如 FTB Quests 的 {my_pack.quest.start}）不建立重複 entry；
-- 只保存來源位置、目標 key 與目前可否解析到語言定義。
CREATE TABLE IF NOT EXISTS source_reference (
    id              INTEGER PRIMARY KEY,
    mc_version      TEXT NOT NULL,
    pack_scope      TEXT NOT NULL DEFAULT '',
    source_kind     TEXT NOT NULL,
    source_path     TEXT NOT NULL,
    selector        TEXT NOT NULL,
    target_kind     TEXT NOT NULL DEFAULT 'lang',
    target_mod_id   TEXT NOT NULL DEFAULT '',
    target_key      TEXT NOT NULL,
    target_locale   TEXT NOT NULL DEFAULT 'en_us',
    status          TEXT NOT NULL DEFAULT 'pending',
    detail          TEXT NOT NULL DEFAULT '',
    target_entry_id INTEGER REFERENCES entry (id) ON DELETE SET NULL,
    source_hash     TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (
        mc_version, pack_scope, source_kind, source_path, selector,
        target_kind, target_mod_id, target_key, target_locale
    )
);
CREATE INDEX IF NOT EXISTS idx_source_reference_scope
    ON source_reference (pack_scope, source_kind, source_path);
CREATE INDEX IF NOT EXISTS idx_source_reference_target
    ON source_reference (target_kind, target_mod_id, target_key, status);
"""


def connect(path: str | Path, *, readonly: bool = False) -> sqlite3.Connection:
    """開啟資料庫連線（可跨執行緒使用，呼叫端自行加鎖）。

    ``readonly=True`` 以唯讀 URI 開啟，不會建立檔案也不會寫入。
    """
    p = Path(path)
    if readonly:
        conn = sqlite3.connect(
            f"{p.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False
        )
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(p, check_same_thread=False)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if not readonly:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    # 數十萬筆條目的掃描／統計查詢：加大頁面快取、暫存放記憶體、用記憶體映射讀取
    conn.execute("PRAGMA cache_size = -131072")  # 128 MB
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA mmap_size = 268435456")  # 256 MB
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """建立或更新翻譯資料庫的 schema、索引與目前 schema version。"""
    from translation_tool.translation_db import history_archive

    conn.executescript(_DDL)
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_entry_origin_locale "
            "ON entry_origin (entry_id, source_locale)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_effective_source_review "
            "ON effective (source, review_status)"
        )
        _install_content_index(conn)
        _install_schema_v3_objects(conn)
        history_archive.install_new(conn)
        conn.commit()
        _install_smart_review_objects(conn)
        _install_derived_tables(conn)
        return
    # 這次讀取只是「可能需要升級」的提示：另一個程序可能已經先完成 migration。
    # 權威版本必須在取得寫鎖後重讀（見 _run_next_migration）。
    version = stored_schema_version(conn)
    while version < SCHEMA_VERSION:
        version = _run_next_migration(conn, version)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_entry_origin_locale "
        "ON entry_origin (entry_id, source_locale)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_effective_source_review "
        "ON effective (source, review_status)"
    )
    _install_content_index(conn)
    _install_schema_v3_objects(conn)
    conn.commit()
    _purge_trivial_src_changes(conn)
    _purge_trivial_variants(conn)
    _install_smart_review_objects(conn)
    _install_derived_tables(conn)


def _purge_trivial_variants(conn: sqlite3.Connection) -> None:
    """刪除與主原文只差大小寫或空白、沒有譯文的其他原文（升級回填留下的舊資料）。"""
    from translation_tool.translation_db import variants

    removed = variants.purge_trivial_untranslated(conn)
    if removed:
        _LOG.info("[資料庫] 清掉 %d 筆與主原文只差大小寫或空白的其他原文", removed)


def _purge_trivial_src_changes(conn: sqlite3.Connection) -> None:
    """刪除舊版留下、只差大小寫或空白（且沒有硬結構差異）的「原文已變動」紀錄。

    每次開啟檢查一次：SQL 先篩出候選（只掃 ``src_change`` 一次，不把整張表讀進 Python），
    沒有要刪的就不寫入（不留標記，也不改動資料）。SQL 的 ``lower`` 只處理 ASCII，非 ASCII
    的大小寫差異不會被清掉。
    """
    from .content_identity import same_original  # 與 schema 互相引用，延後匯入

    # SQL 先以「去掉空白、不分大小寫（ASCII）後相同」篩出候選，Python 只複核這些列；
    # 不必把整張表讀進記憶體逐列比對
    compact = "lower(replace(replace(replace(replace({0}, ' ', ''), char(9), ''), char(10), ''), char(13), ''))"
    trivial = [
        row[0]
        for row in conn.execute(
            "SELECT id, kind, old_en, new_en FROM src_change "
            f"WHERE {compact.format('old_en')} = {compact.format('new_en')}"
        )
        # 與掃描判斷「原文已變動」同一個定義（含該類型品質檢查的硬結構，例如指南連結目標）
        if same_original(row[1], row[2] or "", row[3] or "")
    ]
    for start in range(0, len(trivial), 500):
        chunk = trivial[start : start + 500]
        conn.execute(
            f"DELETE FROM src_change WHERE id IN ({','.join('?' * len(chunk))})",
            chunk,
        )
    if trivial:
        conn.commit()


def _install_content_index(conn: sqlite3.Connection) -> None:
    """跨版本內容比對的表達式索引（定義見 ``content_identity``）；已存在就略過。"""
    from .content_identity import (  # 與 schema 互相引用，延後匯入
        INDEX_NAME,
        create_index_sql,
    )

    wanted = create_index_sql()
    stored = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (INDEX_NAME,)
    ).fetchone()
    # 同名但定義不同（內容鍵值的定義改過）的舊索引要換掉，否則查詢雖然正確卻用不到索引
    if stored is not None and _normalized_sql(stored[0]) != _normalized_sql(
        wanted.replace(" IF NOT EXISTS", "")
    ):
        conn.execute(f"DROP INDEX IF EXISTS {INDEX_NAME}")
    conn.execute(wanted)


def _normalized_sql(sql: str | None) -> str:
    return " ".join((sql or "").split()).lower()


def _run_next_migration(conn: sqlite3.Connection, version: int) -> int:
    """從 ``version`` 升到下一版；回傳此後的 schema 版本。

    版本以取得寫鎖（``BEGIN IMMEDIATE``）後重讀的為準：等鎖期間若別的程序已升級，
    這裡看到不同的版本就放棄本次 migration（v2 回填等不是冪等，重跑會蓋掉人工審核）。
    備份也在寫鎖內建立，但使用獨立的讀取連線；``Connection.backup`` 不能在同一連線
    持有寫鎖時執行，獨立讀取連線則能看見已提交的 WAL 資料，同時不會讓其他 writer
    在備份與 migration 之間插入資料。
    ``init_schema`` 開頭的 ``executescript`` 會隱式 commit，交易從這裡才開始。
    """
    from translation_tool.translation_db import history_archive

    next_version = version + 1
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = stored_schema_version(conn)
        if current != version:
            conn.rollback()
            return current
        _backup_for_migration(conn, next_version)
        _migrate_to(conn, next_version)
        history_archive.follow_schema(conn)
        conn.execute(
            "UPDATE meta SET value=? WHERE key='schema_version'",
            (str(next_version),),
        )
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return next_version


def _backup_for_migration(conn: sqlite3.Connection, next_version: int) -> Path | None:
    if next_version == 2:
        return _backup_before_review_migration(conn)
    if next_version == 3:
        return _backup_before_time_migration(conn)
    if next_version == 4:
        return _backup_before_source_history_migration(conn)
    if next_version == 5:
        return _backup_before_ai_repair_source_migration(conn)
    if next_version == 6:
        return _backup_before_independent_review_migration(conn)
    if next_version == 7:
        return _backup_before_smart_review_migration(conn)
    if next_version == 8:
        return _backup_before_smart_review_draft_migration(conn)
    if next_version == 9:
        return _backup_before_history_retention_migration(conn)
    if next_version == 10:
        return _backup_before_history_projection_migration(conn)
    if next_version == 11:
        return _backup_before_content_issue_migration(conn)
    if next_version == 12:
        return _backup_before_duplicate_merge_migration(conn)
    if next_version == 13:
        return _backup_before_entry_origin_migration(conn)
    if next_version == 14:
        return _backup_before_source_reference_migration(conn)
    if next_version == 15:
        return _backup_before_entry_origin_scope_migration(conn)
    if next_version == 16:
        return _backup_before_entry_origin_locale_migration(conn)
    if next_version == 17:
        return _backup_before_entry_origin_locale_repair_migration(conn)
    if next_version == 18:
        return _backup_before_entry_variant_migration(conn)
    if next_version == 19:
        return _backup_before_variant_backfill_migration(conn)
    if next_version == 20:
        return _schema_backup(conn, 20)
    return None


def _create_migration_backup(
    conn: sqlite3.Connection, source_path: Path, backup_path: Path
) -> Path:
    """在 ``conn`` 的寫鎖下，以獨立讀取連線建立一致的旁側備份。"""
    target = sqlite3.connect(backup_path)
    source = None
    try:
        source = connect(source_path, readonly=True)
        source.backup(target)
    except BaseException:
        backup_path.unlink(missing_ok=True)
        raise
    finally:
        if source is not None:
            source.close()
        target.close()
    return backup_path


def _migrate_to(conn: sqlite3.Connection, next_version: int) -> None:
    if next_version == 2:
        _migrate_review_state_v2(conn)
    elif next_version == 3:
        _migrate_time_and_revision_v3(conn)
    elif next_version == 4:
        _migrate_source_history_v4(conn)
    elif next_version == 5:
        _migrate_ai_repair_source_v5(conn)
    elif next_version == 6:
        _migrate_independent_review_v6(conn)
    elif next_version == 7:
        _migrate_smart_review_v7(conn)
    elif next_version == 8:
        _migrate_smart_review_v8(conn)
    elif next_version == 9:
        _migrate_history_retention_v9(conn)
    elif next_version == 10:
        _migrate_history_projection_state_v10(conn)
    elif next_version == 11:
        _migrate_content_issue_v11(conn)
    elif next_version == 12:
        _migrate_duplicate_merge_v12(conn)
    elif next_version == 13:
        _migrate_entry_origin_v13(conn)
    elif next_version == 14:
        _migrate_source_reference_v14(conn)
    elif next_version == 15:
        _migrate_entry_origin_scope_v15(conn)
    elif next_version == 16:
        _migrate_entry_origin_locale_v16(conn)
    elif next_version == 17:
        _migrate_entry_origin_locale_repair_v17(conn)
    elif next_version == 18:
        _migrate_entry_variant_v18(conn)
    elif next_version == 19:
        _migrate_variant_backfill_v19(conn)
    elif next_version == 20:
        _migrate_variant_history_v20(conn)


def _install_derived_tables(conn: sqlite3.Connection) -> None:
    """安裝並填入觸發器維護的衍生資料（可隨時重算，不需先備份）。

    全庫統計摘要（``stat_summary``）、條目最近人工活動（``entry_activity``）、
    ``effective`` 的衍生欄位（``effective_columns``）與條目品質旗標（``quality_flags``）。
    """
    # 這些模組引用本模組的來源代碼，延後載入以免循環匯入
    from translation_tool.translation_db import (
        change_tracker,
        effective_columns,
        entry_activity,
        quality_flags,
        stat_summary,
    )

    stat_summary.install(conn)
    entry_activity.install(conn)
    effective_columns.install(conn)
    quality_flags.install(conn)
    # 最後安裝：前面各模組的回填寫入不應被當成外部寫入
    change_tracker.install(conn)


def _backup_before_review_migration(conn: sqlite3.Connection) -> Path | None:
    """在審核狀態遷移前建立一致的 SQLite 旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v2-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_review_state_v2(conn: sqlite3.Connection) -> None:
    """加入明確審核狀態並保留 v1 人工來源資訊。"""
    for table, column in (
        ("translation", "review_status"),
        ("effective", "review_status"),
        ("history", "prev_checker"),
        ("history", "prev_review_status"),
        ("history", "new_checker"),
        ("history", "new_review_status"),
    ):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    conn.execute(
        "UPDATE translation SET review_status='legacy_unknown' WHERE source=?",
        (SRC_MANUAL,),
    )
    conn.execute(
        "UPDATE effective SET review_status=(SELECT review_status FROM translation "
        "WHERE translation.entry_id=effective.entry_id "
        "AND translation.source=effective.source)"
    )
    conn.execute("DELETE FROM stat_cache")
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('data_gen', '1') "
        "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1"
    )


def _backup_before_time_migration(conn: sqlite3.Connection) -> Path | None:
    """在加入時間戳與修訂版本前保留一致的 v2 旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v3-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_time_and_revision_v3(conn: sqlite3.Connection) -> None:
    """加入可保留未知值的首次時間戳與遞增資料列修訂版。"""
    translation_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(translation)")
    }
    if "created_at" not in translation_columns:
        # Old rows remain NULL: updated_at is not evidence of first import.
        conn.execute("ALTER TABLE translation ADD COLUMN created_at TEXT")
    if "revision" not in translation_columns:
        conn.execute(
            "ALTER TABLE translation ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"
        )
    history_columns = {row[1] for row in conn.execute("PRAGMA table_info(history)")}
    for column in ("prev_revision", "new_revision"):
        if column not in history_columns:
            conn.execute(f"ALTER TABLE history ADD COLUMN {column} INTEGER")
    max_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM translation").fetchone()[0]
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('translation_revision_seq', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=MAX(CAST(value AS INTEGER), CAST(excluded.value AS INTEGER))",
        (str(max_id),),
    )
    conn.execute("DELETE FROM stat_cache")
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('data_gen', '1') "
        "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1"
    )
    _install_schema_v3_objects(conn)


def _backup_before_source_history_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在歷史資料加入來源身分前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v4-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_source_history_v4(conn: sqlite3.Connection) -> None:
    """記錄修復變更的來源資料列，讓歷史可以還原。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(history)")}
    if "source_id" not in columns:
        conn.execute("ALTER TABLE history ADD COLUMN source_id INTEGER")


def _backup_before_ai_repair_source_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在加入 AI 修復復原資訊前建立旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v5-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_ai_repair_source_v5(conn: sqlite3.Connection) -> None:
    """保存先前的修復來源值，讓移動修復可以復原。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(history)")}
    if "repair_prev_zh_tw" not in columns:
        conn.execute("ALTER TABLE history ADD COLUMN repair_prev_zh_tw TEXT")


def _backup_before_independent_review_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在把審核移回原始來源前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v6-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_independent_review_v6(conn: sqlite3.Connection) -> None:
    """把人工審核資料移回提供相同文字的來源。"""
    if "review_status" not in {
        row[1] for row in conn.execute("PRAGMA table_info(translation)")
    }:
        return
    saved = conn.execute("SELECT value FROM meta WHERE key='priority'").fetchone()
    order = [
        int(part)
        for part in (saved[0] if saved else "").split(",")
        if part.strip().lstrip("-").isdigit()
    ]
    order += [code for code in DEFAULT_PRIORITY if code not in order]
    rank = {code: index for index, code in enumerate(order)}
    matches: dict[int, list[tuple[int, int, int]]] = {}
    for manual_id, entry_id, other_id, other_source in conn.execute(
        "SELECT m.id, m.entry_id, o.id, o.source FROM translation m "
        "JOIN translation o ON o.entry_id=m.entry_id AND o.source<>? "
        "AND o.zh_tw=m.zh_tw "
        "WHERE m.source=? AND m.review_status='reviewed' "
        # 只有「由審核建立」的人工列才能確定是同一份文字：從沒手動儲存過，
        # 且有一筆審核紀錄當時還沒有人工列
        # 這個條目的歷史只能有審核（任何其他操作都可能改寫過人工列），而且
        # 審核寫入時的版本就是人工列現在的版本（之後沒有被動過）
        "AND NOT EXISTS (SELECT 1 FROM history h "
        "WHERE h.entry_id=m.entry_id AND h.action<>'review') "
        "AND EXISTS (SELECT 1 FROM history h WHERE h.entry_id=m.entry_id "
        "AND h.action='review' AND h.new_zh_tw=m.zh_tw AND h.prev_manual IS NULL "
        "AND h.new_revision=m.revision)",
        (SRC_MANUAL, SRC_MANUAL),
    ):
        matches.setdefault(manual_id, []).append(
            (rank.get(other_source, len(rank)), other_source, other_id)
        )
    batch = f"migrate-v6-{time.time_ns()}"
    for manual_id, candidates in matches.items():
        _rank, target_source, target_id = min(candidates)
        manual = conn.execute(
            "SELECT entry_id, zh_tw, checker FROM translation WHERE id=?",
            (manual_id,),
        ).fetchone()
        conn.execute(
            "UPDATE translation SET review_status='reviewed' WHERE id=?",
            (target_id,),
        )
        conn.execute("DELETE FROM translation WHERE id=?", (manual_id,))
        conn.execute(
            "INSERT INTO history (entry_id, batch, actor, action, old_zh_tw, "
            "new_zh_tw, prev_manual, note, source_id) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                manual[0],
                batch,
                manual[2] or "",
                "review_migrate",
                manual[1],
                manual[1],
                manual[1],
                "資料庫遷移：審核狀態移回原來源，原人工列已移除",
                target_source,
            ),
        )
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('effective_priority_version', 'stale') "
        "ON CONFLICT(key) DO UPDATE SET value='stale'"
    )


def _backup_before_smart_review_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在智慧校對資料庫遷移前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v7-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_smart_review_v7(conn: sqlite3.Connection) -> None:
    """安裝智慧校對持久化結構並保留既有資料。"""
    _install_smart_review_objects(conn)


_SMART_REVIEW_DDL = (
    """
    CREATE TABLE IF NOT EXISTS smart_review_run (
        id TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        scope_version TEXT,
        requested_limit INTEGER NOT NULL,
        batch_size INTEGER NOT NULL,
        scope_json TEXT NOT NULL DEFAULT '{}',
        started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at TEXT,
        status TEXT NOT NULL DEFAULT 'running',
        selected_count INTEGER NOT NULL DEFAULT 0,
        processed_count INTEGER NOT NULL DEFAULT 0,
        valid_count INTEGER NOT NULL DEFAULT 0,
        invalid_count INTEGER NOT NULL DEFAULT 0,
        request_error_count INTEGER NOT NULL DEFAULT 0,
        metrics TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_smart_review_run_status
        ON smart_review_run (status, started_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_smart_review_run_order
        ON smart_review_run (started_at DESC, id DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS smart_review_candidate (
        run_id TEXT NOT NULL REFERENCES smart_review_run (id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL,
        entry_id INTEGER NOT NULL REFERENCES entry (id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        mc_version TEXT NOT NULL,
        mod_id TEXT NOT NULL,
        entry_key TEXT NOT NULL,
        en_us TEXT NOT NULL,
        current_zh_tw TEXT NOT NULL,
        effective_source INTEGER,
        review_status TEXT,
        effective_revision INTEGER,
        manual_zh_tw TEXT,
        manual_checker TEXT,
        manual_review_status TEXT,
        manual_revision INTEGER,
        context_json TEXT NOT NULL DEFAULT '[]',
        decision TEXT,
        suggested_zh_tw TEXT,
        issue_types_json TEXT NOT NULL DEFAULT '[]',
        evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        confidence REAL,
        response_json TEXT,
        draft_zh_tw TEXT,
        validation_error TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        applied_batch TEXT,
        applied_at TEXT,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (run_id, ordinal),
        UNIQUE (run_id, entry_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_smart_review_candidate_status
        ON smart_review_candidate (run_id, status, ordinal)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_smart_review_candidate_entry
        ON smart_review_candidate (entry_id, run_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_smart_review_context_key
        ON entry (kind, mod_id, key, mc_version, id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_smart_review_named_order
        ON entry (
            (CASE WHEN kind='lang' AND (
                key LIKE 'item.%' OR key LIKE 'block.%' OR
                key LIKE 'entity.%' OR key LIKE 'biome.%' OR
                key LIKE 'effect.%' OR key LIKE 'fluid.%' OR
                key LIKE 'enchantment.%' OR key LIKE 'dimension.%' OR
                key LIKE 'painting.%' OR key LIKE 'trim_pattern.%' OR
                key LIKE 'instrument.%' OR key LIKE 'banner.%'
            ) THEN 0 ELSE 1 END),
            mc_version, mod_id, kind, key, id
        )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_smart_review_named_order_v2
        ON entry (
            (CASE WHEN kind IN ('lang', 'kubejs_lang') AND (
                key LIKE 'item.%' OR key LIKE 'block.%' OR
                key LIKE 'entity.%' OR key LIKE 'biome.%' OR
                key LIKE 'effect.%' OR key LIKE 'fluid.%' OR
                key LIKE 'enchantment.%' OR key LIKE 'dimension.%' OR
                key LIKE 'painting.%' OR key LIKE 'trim_pattern.%' OR
                key LIKE 'instrument.%' OR key LIKE 'banner.%'
            ) THEN 0 ELSE 1 END),
            mc_version, mod_id, kind, key, id
        )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_smart_review_glossary_order
        ON entry (kind, mod_id, mc_version, id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_smart_review_same_text_order
        ON entry (en_us, mod_id, kind, key, id)
    """,
)


def _install_smart_review_objects(conn: sqlite3.Connection) -> None:
    """在新舊資料庫中安裝智慧校對執行與候選資料表。"""
    # 每條 DDL 都交給目前交易執行，避免 executescript 隱式提交外層 migration。
    for statement in _SMART_REVIEW_DDL:
        conn.execute(statement)


def _backup_before_smart_review_draft_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在加入智慧校對草稿欄位前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v8-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_smart_review_v8(conn: sqlite3.Connection) -> None:
    """在 v7 候選上加入範圍與可編輯草稿保存。"""
    run_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(smart_review_run)")
    }
    if "scope_json" not in run_columns:
        conn.execute(
            "ALTER TABLE smart_review_run ADD COLUMN scope_json TEXT NOT NULL DEFAULT '{}'"
        )
    candidate_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(smart_review_candidate)")
    }
    if "draft_zh_tw" not in candidate_columns:
        conn.execute("ALTER TABLE smart_review_candidate ADD COLUMN draft_zh_tw TEXT")


def _backup_before_history_retention_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在刪除超出保留期限的 history 前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v9-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _backup_before_history_projection_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在加入 history 投影狀態欄位前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v10-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _ensure_history_projection_state_column(conn: sqlite3.Connection) -> None:
    """讓舊資料庫具備 JSON 投影 recovery marker 的狀態欄位。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(history)")}
    if "projection_state" not in columns:
        conn.execute(
            "ALTER TABLE history ADD COLUMN projection_state TEXT NOT NULL DEFAULT 'projected'"
        )


def _migrate_history_retention_v9(conn: sqlite3.Connection) -> None:
    """加入 marker 狀態後，再刪除既有資料庫中超出保留範圍的 history。

    v8 的資料庫沒有 ``projection_state``，因此無法知道既有
    ``smart_review_apply`` 是否已完成 JSON 對帳。對這類未知狀態採保守
    判定，先標成 ``pending``；下次讀取完成對帳後才會轉為 ``projected``，
    避免 migration 先把故障復原所需的證據刪掉。
    """
    from translation_tool.translation_db.history_retention import prune_all_history

    # v8→v9 會先清理 history；欄位必須在清理前加入，才能保護尚未對帳的 marker。
    _ensure_history_projection_state_column(conn)
    conn.execute(
        "UPDATE history SET projection_state='pending' "
        "WHERE action='smart_review_apply' AND projection_state='projected'"
    )
    prune_all_history(conn)


def _migrate_history_projection_state_v10(conn: sqlite3.Connection) -> None:
    """為已經完成 v9 的資料庫補上 JSON 投影狀態欄位。"""
    _ensure_history_projection_state_column(conn)


def _backup_before_content_issue_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在加入來源內容處置紀錄前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v11-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_content_issue_v11(conn: sqlite3.Connection) -> None:
    """確認 v11 的內容處置表已安裝；DDL 在 migration 前已冪等執行。"""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_issue'"
    ).fetchone()
    if exists is None:
        raise sqlite3.DatabaseError("schema v11 缺少 content_issue 表")


def _backup_before_duplicate_merge_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在加入可復原的重複合併批次前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v12-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_duplicate_merge_v12(conn: sqlite3.Connection) -> None:
    """確認 v12 的路徑別名合併批次表已安裝。"""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type='table' AND name='duplicate_merge_batch'"
    ).fetchone()
    if exists is None:
        raise sqlite3.DatabaseError("schema v12 缺少 duplicate_merge_batch 表")


def _backup_before_entry_origin_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在加入來源追蹤表前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v13-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_entry_origin_v13(conn: sqlite3.Connection) -> None:
    """確認 v13 的可回寫來源追蹤表已安裝。"""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entry_origin'"
    ).fetchone()
    if exists is None:
        raise sqlite3.DatabaseError("schema v13 缺少 entry_origin 表")


def _backup_before_source_reference_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在加入跨格式引用索引前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v14-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_source_reference_v14(conn: sqlite3.Connection) -> None:
    """確認 v14 的跨格式來源引用表已安裝。"""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_reference'"
    ).fetchone()
    if exists is None:
        raise sqlite3.DatabaseError("schema v14 缺少 source_reference 表")


def _backup_before_entry_origin_scope_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在修正來源範圍唯一鍵前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v15-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_entry_origin_scope_v15(conn: sqlite3.Connection) -> None:
    """把 ``pack_scope`` 納入 entry_origin 唯一鍵，避免不同模組包互相覆蓋。"""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entry_origin'"
    ).fetchone()
    if exists is None:
        raise sqlite3.DatabaseError("schema v15 缺少 entry_origin 表")

    conn.execute("DROP INDEX IF EXISTS idx_entry_origin_entry")
    conn.execute("DROP INDEX IF EXISTS idx_entry_origin_scope")
    conn.execute("ALTER TABLE entry_origin RENAME TO entry_origin_v14")
    conn.execute(
        """
        CREATE TABLE entry_origin (
            id             INTEGER PRIMARY KEY,
            entry_id       INTEGER NOT NULL REFERENCES entry (id) ON DELETE CASCADE,
            pack_scope     TEXT NOT NULL DEFAULT '',
            source_kind    TEXT NOT NULL,
            source_path    TEXT NOT NULL,
            selector       TEXT NOT NULL,
            source_hash    TEXT NOT NULL DEFAULT '',
            format_profile TEXT NOT NULL DEFAULT '',
            created_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (entry_id, pack_scope, source_kind, source_path, selector)
        )
        """
    )
    conn.execute(
        """
        INSERT INTO entry_origin (
            id, entry_id, pack_scope, source_kind, source_path, selector,
            source_hash, format_profile, created_at
        )
        SELECT id, entry_id, pack_scope, source_kind, source_path, selector,
               source_hash, format_profile, created_at
        FROM entry_origin_v14
        """
    )
    conn.execute("DROP TABLE entry_origin_v14")
    conn.execute("CREATE INDEX idx_entry_origin_entry ON entry_origin (entry_id)")
    conn.execute(
        "CREATE INDEX idx_entry_origin_scope "
        "ON entry_origin (pack_scope, source_kind, source_path)"
    )


def _backup_before_entry_origin_locale_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在保存來源語系身分前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v16-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _backup_before_entry_origin_locale_repair_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在修復來源語系 schema invariant 前建立一致的旁側備份。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.pre-schema-v17-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _migrate_entry_origin_locale_v16(conn: sqlite3.Connection) -> None:
    """保存可驗證的來源語系，並回填舊版來源的 locale。

    舊版 origin 沒有記錄該檔案是選定原文還是伴隨譯文，因此先以整個
    entry 的非中文來源判斷；只有唯一且沒有未知來源時，才把同一 entry
    的所有 origin 回填成該 locale。只有中文來源的舊資料角色無法重建，
    保留 NULL，避免把伴隨譯文假裝成可信原文。
    """
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(entry_origin)").fetchall()
    }
    if "source_locale" not in columns:
        conn.execute("ALTER TABLE entry_origin ADD COLUMN source_locale TEXT")

    from translation_tool.core.source_locale import (
        locale_from_source_path,
        locale_from_source_selector,
    )

    rows = conn.execute(
        "SELECT id, entry_id, selector, source_path "
        "FROM entry_origin WHERE source_locale IS NULL"
    ).fetchall()
    by_entry: dict[int, list[tuple[int, str | None]]] = {}
    for origin_id, entry_id, selector, source_path in rows:
        locale = locale_from_source_selector(str(selector))
        if locale is None:
            locale = locale_from_source_path(str(source_path))
        if locale in {"zh_tw", "zh_cn"}:
            locale = None
        by_entry.setdefault(int(entry_id), []).append((int(origin_id), locale))

    updates: list[tuple[str, int]] = []
    for origins in by_entry.values():
        locales = {locale for _origin_id, locale in origins if locale is not None}
        has_unknown = any(locale is None for _origin_id, locale in origins)
        if has_unknown or len(locales) != 1:
            continue
        locale = next(iter(locales))
        updates.extend((locale, origin_id) for origin_id, _ in origins)
    if updates:
        conn.executemany("UPDATE entry_origin SET source_locale=? WHERE id=?", updates)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_entry_origin_locale "
        "ON entry_origin (entry_id, source_locale)"
    )


def _migrate_entry_origin_locale_repair_v17(conn: sqlite3.Connection) -> None:
    """修復版本標記已更新但來源語系欄位未完成的資料庫。

    這個 migration 必須保持冪等，因為舊版程式可能已先寫入 schema version，
    但在建立來源語系索引前中斷。v16 migration 本身會檢查欄位、回填可判定
    的 locale 並建立索引，因此可安全重用其修復行為。
    """
    _migrate_entry_origin_locale_v16(conn)


def _schema_backup(conn: sqlite3.Connection, version: int) -> Path | None:
    """在升到 ``version`` 前建立一致的旁側備份（記憶體資料庫沒有檔案，不備份）。"""
    return side_backup(conn, f"pre-schema-v{version}")


def side_backup(conn: sqlite3.Connection, label: str) -> Path | None:
    """在 ``conn`` 的寫鎖下，於資料庫旁建立 ``<檔名>.<label>-<時間戳>.bak``。"""
    main = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        "",
    )
    if not main:
        return None
    source_path = Path(main)
    backup_path = source_path.with_name(
        f"{source_path.name}.{label}-{time.time_ns()}.bak"
    )
    return _create_migration_backup(conn, source_path, backup_path)


def _backup_before_entry_variant_migration(conn: sqlite3.Connection) -> Path | None:
    """在加入其他原文（變體）表前建立一致的旁側備份。"""
    return _schema_backup(conn, 18)


def _migrate_entry_variant_v18(conn: sqlite3.Connection) -> None:
    """確認 v18 的其他原文（變體）表已安裝；DDL 在 migration 前已冪等執行。"""
    for table in ("entry_variant", "variant_translation"):
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if exists is None:
            raise sqlite3.DatabaseError(f"schema v18 缺少 {table} 表")


def _backup_before_variant_backfill_migration(
    conn: sqlite3.Connection,
) -> Path | None:
    """在把原文變動紀錄回填成其他原文前建立一致的旁側備份。"""
    return _schema_backup(conn, 19)


def _migrate_variant_backfill_v19(conn: sqlite3.Connection) -> None:
    """把既有 ``src_change`` 登記成條目的其他原文（沒有譯文；冪等）。"""
    from translation_tool.translation_db import variants

    created, skipped = variants.backfill_from_src_change(conn)
    _LOG.info(
        "[資料庫升級] 原文變動紀錄回填為其他原文：新增 %d 筆、略過 %d 筆"
        "（找不到對應條目、與主原文相同或已登記）",
        created,
        skipped,
    )


def _migrate_variant_history_v20(conn: sqlite3.Connection) -> None:
    """確認 v20 的其他原文操作記錄表已安裝；DDL 在 migration 前已冪等執行。"""
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='variant_history'"
        ).fetchone()
        is None
    ):
        raise sqlite3.DatabaseError("schema v20 缺少 variant_history 表")


def _install_schema_v3_objects(conn: sqlite3.Connection) -> None:
    """為新建與遷移資料庫安裝時間戳及修訂版本觸發器。"""
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS translation_insert_timestamp_revision
        AFTER INSERT ON translation
        BEGIN
            INSERT INTO meta (key, value) VALUES ('translation_revision_seq', '1')
            ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1;
            UPDATE translation
            SET created_at=COALESCE(NEW.created_at, CURRENT_TIMESTAMP),
                revision=(SELECT CAST(value AS INTEGER) FROM meta
                          WHERE key='translation_revision_seq')
            WHERE id=NEW.id;
        END;
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS translation_update_revision
        AFTER UPDATE ON translation
        WHEN NEW.revision IS OLD.revision
        BEGIN
            INSERT INTO meta (key, value) VALUES ('translation_revision_seq', '1')
            ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1;
            UPDATE translation
            SET revision=(SELECT CAST(value AS INTEGER) FROM meta
                          WHERE key='translation_revision_seq')
            WHERE id=NEW.id;
        END;
        """
    )
    # 非人工來源的譯文文字被改掉、審核狀態卻沒有一起改時，舊的「已審核」不再成立
    # 審核、修復與還原流程（_tx(keep_review=True)）自己決定審核狀態並寫進歷史快照，不受此觸發器影響
    review_trigger = f"""
        CREATE TRIGGER translation_text_change_clears_review
        AFTER UPDATE OF zh_tw ON translation
        WHEN NEW.source <> 6 AND NEW.zh_tw IS NOT OLD.zh_tw
             AND OLD.review_status = 'reviewed'
             AND NEW.review_status IS OLD.review_status
             AND NOT EXISTS (SELECT 1 FROM meta WHERE key='{KEEP_REVIEW_FLAG}')
        BEGIN
            UPDATE translation SET review_status=NULL WHERE id=NEW.id;
        END;
        """
    existing = conn.execute(
        "SELECT sql FROM sqlite_schema WHERE type='trigger' "
        "AND name='translation_text_change_clears_review'"
    ).fetchone()

    def normalize(sql: str) -> str:
        """正規化 trigger SQL 以比較既有結構是否相同。"""
        return " ".join(sql.rstrip().rstrip(";").split())

    if existing is not None and normalize(existing[0]) == normalize(review_trigger):
        return
    conn.execute("DROP TRIGGER IF EXISTS translation_text_change_clears_review")
    conn.execute(review_trigger)


DB_EMPTY = "empty"  # 沒有任何資料表（新檔案或 0 位元組的檔案）
DB_VALID = "valid"  # 本功能的資料庫
DB_FOREIGN = "foreign"  # 其他用途的 SQLite（或根本不是 SQLite）
DB_BUSY = "busy"  # 被其他程式占用，暫時讀不到內容
DB_DAMAGED = "damaged"  # SQLite 回報檔案內容損壞
DB_UNREADABLE = "unreadable"  # 權限、磁碟等原因讀不到
DB_NEWER = "newer"  # 本功能的資料庫，但 schema 版本比本程式新（不認識，不能碰）
DB_INCOMPLETE = "incomplete"  # 本功能的資料庫，但缺少必要的資料表、欄位或版本

_ENTRY_COLUMNS = {"id", "kind", "mc_version", "mod_id", "key", "en_us"}


# SQLite 主要錯誤碼（擴充碼取低 8 位元）；不在表內的錯誤代表檔案不是本功能的資料庫
_SQLITE_ERROR_KINDS = {
    3: DB_UNREADABLE,  # SQLITE_PERM
    5: DB_BUSY,  # SQLITE_BUSY
    6: DB_BUSY,  # SQLITE_LOCKED
    8: DB_UNREADABLE,  # SQLITE_READONLY
    10: DB_UNREADABLE,  # SQLITE_IOERR
    11: DB_DAMAGED,  # SQLITE_CORRUPT
    13: DB_UNREADABLE,  # SQLITE_FULL
    14: DB_UNREADABLE,  # SQLITE_CANTOPEN
    23: DB_UNREADABLE,  # SQLITE_AUTH
}

_UNUSABLE_REASONS = {
    DB_FOREIGN: (
        "不是 Mod 翻譯資料庫（可能是其他用途的 SQLite，或不是 SQLite 檔案；"
        "為避免污染其他資料庫，不會初始化）"
    ),
    DB_NEWER: "資料庫版本較新（schema 比本程式新），請更新程式後再使用",
    DB_BUSY: "資料庫正被其他程式或工作占用，請等它完成後再試",
    DB_DAMAGED: "資料庫檔案已損壞，請改用備份",
    DB_UNREADABLE: "讀不到資料庫檔案，請檢查檔案權限與磁碟空間",
    DB_INCOMPLETE: (
        "Mod 翻譯資料庫的結構不完整{detail}；為避免把既有譯文當成沒有資料，"
        "不會使用或修改它，請用備份還原，或到設定頁改選正確的資料庫"
    ),
}


class DatabaseUnavailableError(ValueError):
    """資料庫不能使用；``kind`` 是 ``DB_*`` 分類，訊息可直接顯示給使用者。"""

    def __init__(self, message: str, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


def sqlite_error_kind(exc: BaseException) -> str | None:
    """SQLite 錯誤代表資料庫忙碌、損壞或讀不到時回傳分類，其他錯誤回傳 ``None``。"""
    code = getattr(exc, "sqlite_errorcode", None)
    return None if code is None else _SQLITE_ERROR_KINDS.get(code & 0xFF)


@dataclass(frozen=True)
class DatabaseCheck:
    """既有檔案的檢查結果；``kind`` 是 ``DB_*`` 分類，``detail`` 列出結構缺少什麼。"""

    kind: str
    detail: str = ""

    @property
    def reason(self) -> str:
        """不能使用的原因；可以使用時是空字串。"""
        text = _UNUSABLE_REASONS.get(self.kind, "")
        return text.replace("{detail}", f"（{self.detail}）" if self.detail else "")


def unusable_database_reason(kind: str) -> str:
    """這種分類的資料庫不能使用的原因；可以使用時回傳空字串。"""
    return DatabaseCheck(kind).reason


def classify_database(path: str | Path) -> str:
    """:func:`inspect_database` 的分類。"""
    return inspect_database(path).kind


def inspect_database(path: str | Path) -> DatabaseCheck:
    """判斷既有檔案是不是本功能的資料庫，以及結構是否完整。

    以**唯讀**連線檢查：不會建立資料表、不會改 journal mode，所以指到其他 SQLite 時不會污染它。
    """
    uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        return DatabaseCheck(sqlite_error_kind(exc) or DB_FOREIGN)
    try:
        return inspect_structure(conn)
    except sqlite3.Error as exc:
        # 不是 SQLite 檔案、meta 結構不同…… 視為其他用途；被占用或損壞要分開說明
        return DatabaseCheck(sqlite_error_kind(exc) or DB_FOREIGN)
    finally:
        conn.close()


def inspect_structure(conn: sqlite3.Connection) -> DatabaseCheck:
    """檢查已開啟的連線（不可在交易中）；只讀取，不修改。SQLite 錯誤原樣丟出。

    有 ``schema_version`` 與欄位符合的 ``entry``，或只缺一張核心資料表，就算本功能的資料庫；
    接著依它記錄的版本檢查必要的資料表與欄位，舊版資料庫不會因為缺少新版才有的結構被擋下。
    """
    # 同一個讀取交易：其他程序正在升級時，版本與欄位也來自同一個時間點
    conn.execute("BEGIN")
    try:
        names = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not names:
            return DatabaseCheck(DB_EMPTY)
        mostly_ours = len(CORE_TABLES & names) >= len(CORE_TABLES) - 1
        if not mostly_ours and not {"meta", "entry"} <= names:
            return DatabaseCheck(DB_FOREIGN)
        if "meta" not in names:
            return DatabaseCheck(DB_INCOMPLETE, "缺少資料表 meta")
        meta_columns = {r[1] for r in conn.execute("PRAGMA table_info(meta)")}
        lost = [f"meta.{c}" for c in ("key", "value") if c not in meta_columns]
        if lost:  # 讀不到版本，後面的檢查都無從做起
            return (
                DatabaseCheck(DB_INCOMPLETE, _missing_text(lost))
                if mostly_ours
                else DatabaseCheck(DB_FOREIGN)
            )
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        columns = {r[1] for r in conn.execute("PRAGMA table_info(entry)")}
        if not mostly_ours and not (row and _ENTRY_COLUMNS <= columns):
            return DatabaseCheck(DB_FOREIGN)
        version = stored_schema_version(conn)
        # 太新的資料庫在第一次可寫連線（會改 journal mode）之前就拒絕
        if version > SCHEMA_VERSION:
            return DatabaseCheck(DB_NEWER)
        if version < 1:
            # 不能當成舊版升級：升級會重設人工審核狀態
            return DatabaseCheck(DB_INCOMPLETE, "meta 的 schema_version 遺失或無效")
        missing = missing_structure(conn, version)
        if missing:
            return DatabaseCheck(DB_INCOMPLETE, _missing_text(missing))
        return DatabaseCheck(DB_VALID)
    finally:
        conn.rollback()


def _missing_text(missing: list[str]) -> str:
    tables = [name for name in missing if "." not in name]
    columns = [name for name in missing if "." in name]
    parts = []
    if tables:
        parts.append(f"缺少資料表 {'、'.join(tables)}")
    if columns:
        parts.append(f"缺少欄位 {'、'.join(columns)}")
    return "，".join(parts)


def stored_schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    try:
        return int(row[0]) if row else 0
    except (TypeError, ValueError):
        return 0


def rank_sql(priority: tuple[int, ...], col: str = "source") -> str:
    """把來源優先序轉成 SQL ``CASE`` 排序運算式（只含整數，不接受外部字串）。

    沒列出的來源排在最後、依代碼排序，同一筆資料每次都選出同一個來源。``entry_protection`` 的觸發器有
    同一套規則的純 SQL 版本，兩邊要一起修改。
    """
    ordered = list(priority)
    if SRC_AI_REPAIR not in ordered:
        # AI 修復是暫存的修復來源：沒有人工譯文時要蓋過原 AI，
        # 但不能蓋過使用者剛儲存的人工修改，否則畫面會看起來像儲存失敗。
        try:
            manual_index = ordered.index(SRC_MANUAL)
        except ValueError:
            manual_index = -1
        ordered.insert(manual_index + 1 if manual_index >= 0 else 0, SRC_AI_REPAIR)
    parts = " ".join(f"WHEN {int(s)} THEN {i}" for i, s in enumerate(ordered))
    return f"CASE {col} {parts} ELSE {len(ordered)} + {col} END"
