"""quality_flags.py

每個條目的翻譯品質旗標（``entry.qflags``），讓條目清單的品質篩選沿部分索引直接分頁，
不必對整個版本逐列執行 ``quality.matches_quality``。

- 每個位元對應一個品質狀態（:data:`BITS`），值與 ``matches_quality(en_us, 生效譯文,
  QualityFilter(status=狀態), key)`` 完全相同；「token 不一致」是方向與類別都為「全部」
  時的結果。``unknown_source``（原文為空）直接以 ``en_us=''`` 篩選，不佔位元。
- ``qflags IS NULL`` 表示「待重算」：新條目預設為 NULL；觸發器在生效譯文的新增、刪除、
  文字改變，以及條目的原文或 key 改變時把該條目設回 NULL。觸發器只做標記，品質判斷由
  Python 在寫入交易提交前執行（:func:`settle`），所以旗標與 ``quality.py`` 的定義永遠一致。
- 讀取端先確認沒有待重算的條目（:func:`is_ready`）；有的話（舊版程式等外部寫入者、
  交易中途）改用原本的逐列判斷，結果仍然正確，只是較慢。

``meta`` 的 ``quality_schema_version`` 記錄旗標定義版本（``quality.py`` 的判斷規則改變時
遞增，開啟資料庫時全部重算），``quality_valid='1'`` 表示內容可用。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from translation_tool.translation_db.check_source import (
    UNCERTAIN_SOURCE_STATUSES,
    check_text_sql,
    source_status_sql,
)
from translation_tool.translation_db.models import QualityFilter
from translation_tool.translation_db.quality import (
    compare_source_pair,
    format_flag_statuses,
    matches_quality,
)
from translation_tool.translation_db.schema import KIND_KUBEJS_LANG, KIND_LANG

# 旗標定義版本；``quality.py``／``guide_format.py`` 的判斷結果改變時遞增
# （``tests/test_translation_db_quality_flags.py`` 的規則快照會在規則改變時失敗提醒）。
# 23：FTB 任務文字裡的文字元件（Component JSON）會比對結構，譯文弄壞 JSON 或改到跳頁目標時算不一致；
#     22 版旗標把它們判為一致，必須重算。
# 22：雙原文比對時，兩份原文色碼不同、譯文連色碼都少了算共同問題；兩邊結果不同時
#     不再同時標成「一致」，只標「來源間有差異」（批次審核與「特殊字元相符」不納入）。
# 21：雙原文比對依數量與解析後的參數編號對照同一個問題，只有 Unicode 空白的英文對照不算；
#     只存在於開發版的 20 以舊規則計算，一併重算。
# 20：外語來源的 KubeJS 語言條目同時與同 namespace 模組語言檔的英文比對：兩個依據都指出的問題
#     才算不一致，只有一邊指出的列為「來源間有差異」位元；外語且沒有英文對照或語系不明的條目
#     加上「原文語系不確定」位元。英文對照或來源紀錄改變時由觸發器標記重算。
# 19：純 ``%d`` 改為純 ``%s``、原文有參數時新增字面 ``%%`` 改為提示位元，不算不一致。
# 18：有「50% de」這類模糊寫法時，兩側在任何解讀下都對不上的參數編號（``50% de %s %d`` →
#     ``%2$s %2$d``）算不一致；前一個參數只來自模糊寫法的 ``%<s`` 不再當成確定的引用。
#     17 版旗標把前者判為一致、可能把後者判為不一致，必須重算。
# 17：printf 格式依 Java Formatter 完整語法解析：``%S``、``%n``、``%tY``、``%<s``、``%o`` 等是受保護的
#     參數，刪掉算不一致；``%s %<s`` → ``%1$s %1$s`` 等價。「50% de」這類可能是參數的寫法只讓後面的
#     一般編號成為候選，所有解讀下都成立的編號或型別錯誤算不一致。尖括號欄位挪到別的指令、
#     成對標記的開闔順序錯誤算不一致。16 版旗標（只在未發布的開發分支上產生過）判定不同，必須重算。
# 16：printf 參數改依共用的參數契約判定：保留旗標、寬度、精度與 conversion（``%5.2f``→``%f``
#     仍算不一致）、字面百分號（``%%``、``%1$%``、``%5%``）不算參數、無法可靠解析（``%S``、
#     ``%n``、``%tY``、``%<s``、空白旗標、編號 0）時不放寬；token 數量相同但參數編號或型別
#     對不上（``%s %d`` → ``%d %s``）算不一致。新增非阻擋提示位元：參數引用次數變動、
#     參數順序調換、格式無法可靠解析。指令用法行與單一狀態標籤的尖括號欄位可以翻譯。
#     15 版旗標（只在未發布的開發分支上產生過）沒有這些位元且判定不同，必須重算。
# 15：printf 格式符號改比對引用的參數編號與型別，``%s %s`` 與 ``%2$s %1$s`` 這類只差編號寫法的
#     譯文不算格式不一致；token 掃描也辨識帶旗標、寬度與精度的寫法（``%5.2f``、``%1$5.2f``）。
#     14 版旗標會把它們標成不一致或漏掉，必須重算。
# 14：reset（``§r``／``&r``）的數量差異改依顯示效果判定，不改變樣式結果的增減不算
#     格式不一致；13 版旗標可能把語序調整過的譯文標成不一致，必須重算。
# 13：token 掃描不再把 ``{name}``、``${var}``、``{{var}}`` 當成佔位符（``{0}`` 仍算）；
#     12 版旗標依具名佔位符計算，必須重算。
# 12：token 掃描新增具名佔位符 ``{name}``、``${var}``、``{{var}}``；舊旗標會把弄丟這類
#     佔位符的條目判為一致，必須重算。
# 11：移除「標記順序不同」診斷（合理的語序調整不是格式錯誤）；舊版旗標可能把這類條目
#     標成不一致，必須重算。
# 10：一般語系（lang 等）只含 ``&`` 色碼或 ``<tag>`` 自訂標記時，``matches_quality`` 也會做
#    完整格式分析（``has_format_structure_marks``）。舊旗標把這類條目判為「一致」，
#    造成詳情顯示不一致、品質篩選卻找不到；版本停在 9 的資料庫必須重算。
# 9：KubeJS／FTB Quests 登錄為獨立格式種類；舊資料庫的旗標可能依舊的
#    kind 相容策略計算，必須重新建立後才能使用品質索引。
# 8：新增「譯文與原文相同」位元（:data:`SAME_AS_SOURCE`）
# 7：<config> 標記的顯示文字與預設值可翻譯，但結構欄位仍須一致
# 6：空白分隔的多元件行與多層巢狀巨集行視為獨立元件行
# 5：獨立成行的 <link> 與含分號的顯示文字也可翻譯
# 4：<link;分類;顯示文字> 的顯示文字可翻譯
# 3：獨立成行元件不含文字、段落空行不計文字首尾的空行
# 2：指南條目的結構標記計入「格式不一致／一致」
SCHEMA_VERSION = "23"
BITS = {
    "missing_translation": 1,
    "whitespace": 2,
    "mismatch": 4,
    "consistent": 8,
    "species_name": 16,
    "species_format": 32,
    # 非阻擋的參數提示（與 mismatch／consistent 獨立，可同時成立）
    "argument_count": 128,
    "argument_order": 256,
    "format_uncertain": 512,
    "argument_conversion": 1024,
    "literal_percent": 2048,
    # 原文是外語且沒有英文對照，或語系不明：格式檢查的比對依據不確定（見 ``check_source``）
    "foreign_source": 4096,
    # 外語原文與推定英文原文對譯文的檢查結果不同（只有一邊指出的問題或提示）
    "source_divergence": 8192,
}
# 生效譯文與非空原文逐字相同（「同原文」狀態與 AI 同原文重翻）；不是品質狀態，不在 BITS
SAME_AS_SOURCE = 64
# 每批重算的條目數：初次安裝 70 萬條目時分批提交，中斷後下次開啟從剩下的待重算條目接續
SETTLE_CHUNK = 20_000
# 以條目編號查旗標時每批的編號數（SQLite 變數上限的安全範圍內）
_COUNT_CHUNK = 500

_FILTERS = {status: QualityFilter(status=status) for status in BITS}
# 與條目清單預設排序（模組、類型、key、編號）相同的欄位順序，分頁不必另外排序
_INDEXES = {
    **{
        f"idx_qflags_{status}": (
            f"CREATE INDEX idx_qflags_{status} ON entry "
            f"(mc_version, mod_id, kind, key, id) WHERE qflags & {bit}"
        )
        for status, bit in BITS.items()
    },
    "idx_qflags_same_as_source": (
        "CREATE INDEX idx_qflags_same_as_source ON entry "
        f"(mc_version, mod_id, kind, key, id) WHERE qflags & {SAME_AS_SOURCE}"
    ),
    "idx_qflags_pending": (
        "CREATE INDEX idx_qflags_pending ON entry (id) WHERE qflags IS NULL"
    ),
    # 模組語言檔條目改變時找出以它為英文對照的 KubeJS 條目：版本與 key 等值、namespace 範圍
    "idx_qflags_kubejs_sibling": (
        "CREATE INDEX idx_qflags_kubejs_sibling ON entry (mc_version, key, mod_id) "
        f"WHERE kind='{KIND_KUBEJS_LANG}'"
    ),
}
_INDEX_NAMES = ",".join(f"'{name}'" for name in _INDEXES)
_PENDING = "UPDATE entry SET qflags=NULL WHERE id={} AND qflags IS NOT NULL;"
# 以這筆模組語言檔條目（``{0}`` 是 NEW／OLD）為英文對照的 KubeJS 條目改為待重算。
# KubeJS 條目的 mod_id 是 ``namespace@…``：``'@'`` 的下一個字元是 ``'A'``，所以
# ``[namespace@, namespaceA)`` 正好是這個 namespace（BINARY 排序），相鄰的 namespace 不在範圍內。
_SIBLING_PENDING = (
    "UPDATE entry SET qflags=NULL "
    f"WHERE kind='{KIND_KUBEJS_LANG}' AND mc_version={{0}}.mc_version "
    "AND key={0}.key AND mod_id >= {0}.mod_id || '@' "
    "AND mod_id < {0}.mod_id || 'A' AND qflags IS NOT NULL;"
)
_TRIGGERS = {
    "qflags_effective_insert": f"""
        CREATE TRIGGER qflags_effective_insert AFTER INSERT ON effective BEGIN
            {_PENDING.format("NEW.entry_id")}
        END""",
    "qflags_effective_delete": f"""
        CREATE TRIGGER qflags_effective_delete AFTER DELETE ON effective BEGIN
            {_PENDING.format("OLD.entry_id")}
        END""",
    "qflags_effective_update": f"""
        CREATE TRIGGER qflags_effective_update AFTER UPDATE OF entry_id, zh_tw
        ON effective WHEN (OLD.entry_id, OLD.zh_tw) IS NOT (NEW.entry_id, NEW.zh_tw)
        BEGIN
            {_PENDING.format("OLD.entry_id")}
            {_PENDING.format("NEW.entry_id")}
        END""",
    # mod_id／版本也會改變來源狀態與英文對照（見 ``check_source``）
    "qflags_entry_update": f"""
        CREATE TRIGGER qflags_entry_update
        AFTER UPDATE OF key, en_us, kind, mod_id, mc_version ON entry
        WHEN (OLD.key, OLD.en_us, OLD.kind, OLD.mod_id, OLD.mc_version)
            IS NOT (NEW.key, NEW.en_us, NEW.kind, NEW.mod_id, NEW.mc_version) BEGIN
            {_PENDING.format("NEW.id")}
        END""",
    # 模組語言檔條目是 KubeJS 外語條目的英文對照：新增、刪除或改變時對照的條目要重算
    "qflags_sibling_insert": f"""
        CREATE TRIGGER qflags_sibling_insert AFTER INSERT ON entry
        WHEN NEW.kind='{KIND_LANG}' BEGIN
            {_SIBLING_PENDING.format("NEW")}
        END""",
    "qflags_sibling_delete": f"""
        CREATE TRIGGER qflags_sibling_delete AFTER DELETE ON entry
        WHEN OLD.kind='{KIND_LANG}' BEGIN
            {_SIBLING_PENDING.format("OLD")}
        END""",
    "qflags_sibling_update": f"""
        CREATE TRIGGER qflags_sibling_update
        AFTER UPDATE OF key, en_us, kind, mod_id, mc_version ON entry
        WHEN (OLD.kind='{KIND_LANG}' OR NEW.kind='{KIND_LANG}')
            AND (OLD.key, OLD.en_us, OLD.kind, OLD.mod_id, OLD.mc_version)
            IS NOT (NEW.key, NEW.en_us, NEW.kind, NEW.mod_id, NEW.mc_version) BEGIN
            {_SIBLING_PENDING.format("OLD")}
            {_SIBLING_PENDING.format("NEW")}
        END""",
    # 來源紀錄決定來源狀態：新增、刪除或改變語系時條目要重算
    "qflags_origin_insert": f"""
        CREATE TRIGGER qflags_origin_insert AFTER INSERT ON entry_origin BEGIN
            {_PENDING.format("NEW.entry_id")}
        END""",
    "qflags_origin_delete": f"""
        CREATE TRIGGER qflags_origin_delete AFTER DELETE ON entry_origin BEGIN
            {_PENDING.format("OLD.entry_id")}
        END""",
    "qflags_origin_update": f"""
        CREATE TRIGGER qflags_origin_update
        AFTER UPDATE OF entry_id, source_locale ON entry_origin
        WHEN (OLD.entry_id, OLD.source_locale) IS NOT (NEW.entry_id, NEW.source_locale)
        BEGIN
            {_PENDING.format("OLD.entry_id")}
            {_PENDING.format("NEW.entry_id")}
        END""",
    # 一般新增時欄位預設為 NULL；還原清理快照等帶入舊值的新增也要重算
    "qflags_entry_insert": f"""
        CREATE TRIGGER qflags_entry_insert AFTER INSERT ON entry
        WHEN NEW.qflags IS NOT NULL BEGIN
            {_PENDING.format("NEW.id")}
        END""",
}
_ROWS = (
    "SELECT e.id, e.key, e.en_us, f.zh_tw, e.kind, "
    f"{check_text_sql('e')}, {source_status_sql('e')} FROM entry e "
    "LEFT JOIN effective f ON f.entry_id = e.id"
)


def compute(
    key: str,
    en_us: str | None,
    zh_tw: str | None,
    kind: str | None = None,
    check_source: str | None = None,
    source_status: str | None = None,
) -> int:
    """一個條目的品質旗標（原文、生效譯文、key 與種類決定）。

    ``check_source`` 是外語來源條目的推定英文；與儲存的原文不同時，格式狀態以兩個依據一起判斷
    （``compare_source_pair``）。``SAME_AS_SOURCE``、未翻譯與學名狀態仍以儲存的原文判斷。
    """
    source, translated = en_us or "", zh_tw or ""
    flags = SAME_AS_SOURCE if source and translated == source else 0
    if source_status in UNCERTAIN_SOURCE_STATUSES:
        flags |= BITS["foreign_source"]
    for status in ("missing_translation", "whitespace"):
        if matches_quality(source, translated, _FILTERS[status], key, kind=kind):
            flags |= BITS[status]
    # 「不一致／一致」互斥，與參數提示共用一次格式分析
    # （結果與逐狀態呼叫 ``matches_quality`` 相同，見 ``_reference`` 與 ``verify``）
    if check_source is not None and check_source != source:
        # 推定英文條目：兩個依據都指出的問題才算不一致（見 ``compare_source_pair``）
        pair = compare_source_pair(source, check_source, translated, kind=kind)
        statuses = pair.statuses() if pair is not None else frozenset()
    else:
        statuses = format_flag_statuses(source, translated, kind=kind)
    for status in statuses:
        flags |= BITS[status]
    if source:
        for status in ("species_name", "species_format"):
            if matches_quality(source, translated, _FILTERS[status], key, kind=kind):
                flags |= BITS[status]
    return flags


def _reference(
    key: str,
    en_us: str | None,
    zh_tw: str | None,
    kind: str | None = None,
    check_source: str | None = None,
    source_status: str | None = None,
) -> int:
    """驗證用：逐一呼叫每個狀態的判斷，不依賴 :func:`compute` 的互斥與略過。"""
    flags = SAME_AS_SOURCE if en_us and zh_tw == en_us else 0
    return flags + sum(
        bit
        for status, bit in BITS.items()
        if matches_quality(
            en_us or "",
            zh_tw or "",
            _FILTERS[status],
            key,
            kind=kind,
            check_source=check_source,
            source_status=source_status,
        )
    )


def filter_sql(quality: QualityFilter) -> str | None:
    """品質篩選對應的旗標條件；沒有對應位元的狀態（原文為空）回傳 None。"""
    status = "mismatch" if quality.status == "all" else quality.status
    bit = BITS.get(status)
    return None if bit is None else f"e.qflags & {bit}"


def is_exact(quality: QualityFilter) -> bool:
    """旗標條件就是完整結果（不必再逐列判斷）：方向與類別都是「全部」的狀態。"""
    return (
        filter_sql(quality) is not None
        and quality.direction == "all"
        and quality.token_category == "all"
    )


def _normalized(sql: str) -> str:
    return " ".join(sql.rstrip().rstrip(";").split())


def has_column(conn: sqlite3.Connection) -> bool:
    return "qflags" in {row[1] for row in conn.execute("PRAGMA table_info(entry)")}


def is_installed(conn: sqlite3.Connection) -> bool:
    """欄位、索引與觸發器是否已安裝為目前定義（不論內容是否有效）。"""
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='quality_schema_version'"
        ).fetchone()
    except sqlite3.Error:
        return False
    if row is None or row[0] != SCHEMA_VERSION or not has_column(conn):
        return False
    stored = dict(
        conn.execute(
            "SELECT name, sql FROM sqlite_schema WHERE (type='trigger' "
            "AND name LIKE 'qflags%') OR (type='index' AND name LIKE 'idx_qflags%')"
        ).fetchall()
    )
    expected = {**_TRIGGERS, **_INDEXES}
    return all(
        _normalized(stored.get(name) or "") == _normalized(sql)
        for name, sql in expected.items()
    )


def _valid(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT (SELECT value FROM meta WHERE key='quality_schema_version'), "
        "(SELECT value FROM meta WHERE key='quality_valid')"
    ).fetchone()
    return row == (SCHEMA_VERSION, "1")


def is_ready(conn: sqlite3.Connection) -> bool:
    """旗標可直接篩選：定義版本相符、標記有效，且沒有待重算的條目。

    在寫入交易中呼叫時，同一交易內改動、尚未重算的條目也算待重算。
    """
    try:
        row = conn.execute(
            "SELECT "
            "(SELECT value FROM meta WHERE key='quality_schema_version'), "
            "(SELECT value FROM meta WHERE key='quality_valid'), "
            "EXISTS (SELECT 1 FROM entry WHERE qflags IS NULL), "
            "(SELECT COUNT(*) FROM sqlite_schema WHERE type='index' "
            f"AND name IN ({_INDEX_NAMES}))"
        ).fetchone()
    except sqlite3.Error:
        return False
    return row == (SCHEMA_VERSION, "1", 0, len(_INDEXES))


def install(conn: sqlite3.Connection) -> None:
    """加入欄位、索引與觸發器並重算（已是目前版本且有效時只補算待重算的條目）。

    呼叫時不可有進行中的交易。結構在一個交易內安裝；重算分批提交，中斷後下次開啟
    從剩下的待重算條目接續，讀取端在重算完成前改用逐列判斷。
    """
    if not (is_installed(conn) and _valid(conn)):
        conn.execute("BEGIN IMMEDIATE")
        try:
            _install_objects(conn)
            conn.execute("UPDATE entry SET qflags=NULL WHERE qflags IS NOT NULL")
        except BaseException:
            conn.rollback()
            raise
        else:
            conn.commit()
    while conn.execute("SELECT 1 FROM entry WHERE qflags IS NULL LIMIT 1").fetchone():
        conn.execute("BEGIN IMMEDIATE")
        try:
            settle(conn, limit=SETTLE_CHUNK)
        except BaseException:
            conn.rollback()
            raise
        else:
            conn.commit()


def _install_objects(conn: sqlite3.Connection) -> None:
    if not has_column(conn):
        conn.execute("ALTER TABLE entry ADD COLUMN qflags INTEGER")
    for name, sql in {**_INDEXES, **_TRIGGERS}.items():
        kind = "INDEX" if name in _INDEXES else "TRIGGER"
        conn.execute(f"DROP {kind} IF EXISTS {name}")
        conn.execute(sql)
    for key, value in (
        ("quality_schema_version", SCHEMA_VERSION),
        ("quality_valid", "1"),
    ):
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def rebuild(conn: sqlite3.Connection) -> None:
    """（重新）建立欄位、索引與觸發器並全部重算（在呼叫端的交易內執行）。"""
    _install_objects(conn)
    conn.execute("UPDATE entry SET qflags=NULL WHERE qflags IS NOT NULL")
    settle(conn)


def settle(conn: sqlite3.Connection, *, limit: int | None = None) -> int:
    """重算待重算條目的旗標，回傳處理筆數（在呼叫端的寫入交易內執行）。

    ``limit`` 是本次最多處理的筆數；None 表示處理到沒有待重算的條目為止。
    """
    done = 0
    while limit is None or done < limit:
        size = SETTLE_CHUNK if limit is None else min(SETTLE_CHUNK, limit - done)
        rows = conn.execute(
            f"{_ROWS} WHERE e.qflags IS NULL LIMIT {int(size)}"
        ).fetchall()
        if not rows:
            break
        conn.executemany(
            "UPDATE entry SET qflags=? WHERE id=?",
            [
                (compute(key, en_us, zh_tw, kind, check, status), entry_id)
                for entry_id, key, en_us, zh_tw, kind, check, status in rows
            ],
        )
        done += len(rows)
    return done


def count_mismatch(conn: sqlite3.Connection, entry_ids: Iterable[int]) -> int:
    """指定條目中，生效譯文與原文特殊字元不一致（``mismatch`` 位元）的筆數。

    旗標還沒重算（NULL）的條目不計入，所以結果是下限；匯入交易提交前已重算，正常不會有待重算。
    """
    ids = sorted({int(i) for i in entry_ids})
    total = 0
    for start in range(0, len(ids), _COUNT_CHUNK):
        part = ids[start : start + _COUNT_CHUNK]
        marks = ",".join("?" * len(part))
        total += conn.execute(
            f"SELECT COUNT(*) FROM entry WHERE id IN ({marks}) "
            f"AND qflags IS NOT NULL AND (qflags & {BITS['mismatch']}) != 0",
            part,
        ).fetchone()[0]
    return total


def verify(conn: sqlite3.Connection) -> list[tuple]:
    """比對旗標與逐一判斷的重算，回傳 ``(條目, 儲存值, 期望值)``；空清單表示一致。

    待重算（NULL）的條目也列為不一致。只供測試與維護（70 萬條目約數秒）。
    """
    cursor = conn.execute(_ROWS.replace("e.id,", "e.id, e.qflags,", 1))
    return [
        (entry_id, stored, expected)
        for entry_id, stored, key, en_us, zh_tw, kind, check, status in cursor
        if stored != (expected := _reference(key, en_us, zh_tw, kind, check, status))
    ]
