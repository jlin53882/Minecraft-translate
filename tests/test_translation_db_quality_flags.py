"""條目品質旗標（entry.qflags）：與逐列判斷完全相同、待重算時退回，以及安裝與觸發器。

各寫入流程（掃描、手動儲存、審核、批次取代、清理與還原、優先序重建、寫回、修復同步）
後的比對在 ``test_translation_db_stat_summary.py`` 的共用檢查中一併執行。
"""

from __future__ import annotations

import itertools
import sqlite3

import pytest

from translation_tool.translation_db import (
    KIND_LANG,
    EntryFilter,
    ScanItem,
    TranslationDB,
    quality_flags,
    repository,
)
from translation_tool.translation_db.models import QualityFilter
from translation_tool.translation_db.read_cache import ReadCache
from translation_tool.translation_db.schema import (
    KIND_FTB_QUEST_LANG,
    KIND_GUIDE,
    KIND_KUBEJS_LANG,
    KIND_PATCHOULI,
    SRC_AI,
    SRC_JAR_CN,
    SRC_MANUAL,
)

VERSIONS = ("1.20.1", "1.21.1", "1.22", "26.1")
STATUSES = tuple(quality_flags.BITS)
SORTS = (
    "default",
    "entry_newest",
    "effective_updated_newest",
    "manual_activity_newest",
)
SOURCES = ["", "Plain", "Use %s", "§aGreen", "line1\nline2", "$(item)Hammer$()"]
TRANSLATIONS = ["", "純文字", "使用 %s", " 前置空白", "§a綠", "換行\n", "$(item)槌$()"]
SPECIES = [
    ("plant.latin", "Quercus robur"),
    ("plant.name", "Quercus robur"),
    ("plant.name2", "Mentha × piperita"),
    ("plant.var", "Fagus sylvatica var. purpurea"),
    ("tip", "Energy usage"),
    ("tip2", " Spaced  name "),
]
# 參數提示：順序調換、引用次數變動、無法可靠解析、格式改為 %s、新增字面百分號（都不是
# 「不一致」），以及型別錯置（不一致）
PRINTF = [
    ("Rejected %d files", "已拒絕 %s 個檔案"),
    ("Percentiles: P50: %sms", "百分位數：50%%：%s 毫秒"),
    ("Crafted %s in %s", "已在 %2$s 內合成 %1$s"),
    ("%1$s and %1$s", "%1$s 與 %1$s 與 %1$s"),
    ("50% de chance: %s", "50% 機率：%s"),
    ("%s %d", "%d %s"),
    ("%s %d", "%2$d %1$s"),  # 第二筆順序調換：前面的條目可能被種子的人工譯文覆寫
]
# 指南條目：連結目標一致、連結目標被改壞（不含格式符號，只有結構標記）、純文字
GUIDE = [
    ("[Crafting](../items/crafting.md)", "[合成](../items/crafting.md)"),
    ("[Crafting](../items/crafting.md)", "[合成](/../items/crafting.md)"),
    ("Plain text", "純文字"),
]


def _kubejs(key: str, en: str, tw: str, locale: str | None) -> ScanItem:
    """外語來源的 KubeJS 語言條目（``locale=None`` 時沒有來源紀錄）。"""
    origin = (
        {
            "source_path": f"kubejs/assets/ns/lang/{locale}.json",
            "source_selector": f"lang:{locale}:{key}",
            "source_hash": "h",
            "source_format": "lang-json",
            "pack_scope": "pack",
        }
        if locale
        else {}
    )
    return ScanItem(KIND_KUBEJS_LANG, "ns@Pack@abc", key, en, tw, **origin)


# 原文來源：有英文對照的外語條目、沒有對照的外語條目、沒有來源紀錄、英文來源
KUBEJS = [
    ScanItem(KIND_LANG, "ns", "kj.one", "Rejected %d files", ""),
    _kubejs("kj.one", "Rejeitados %s arquivos", "已拒絕 %s 個檔案", "pt_br"),
    _kubejs("kj.two", "Dois %s", "二 %s", "pt_br"),
    _kubejs("kj.four", "Quatro %s", "四 %s", None),
    _kubejs("kj.five", "Five %s", "五 %s", "en_us"),
]


def _seed(db: TranslationDB) -> None:
    """四個版本：原文與譯文各種組合、學名候選，以及人工、審核與不同來源。"""
    for index, version in enumerate(VERSIONS):
        items = []
        for i, (en, tw) in enumerate(itertools.product(SOURCES, TRANSLATIONS)):
            if (i + index) % 5 == 0:
                continue  # 每個版本少幾筆，讓各版本的結果不同
            source = (None, SRC_AI, SRC_JAR_CN)[i % 3]
            items.append(
                ScanItem(KIND_LANG, f"mod{i % 3}", f"k{i:03d}", en, tw, source=source)
            )
        for key, en in SPECIES:
            items.append(ScanItem(KIND_LANG, "flora", key, en, "譯" if index else ""))
        for gi, (en, tw) in enumerate(GUIDE):
            items.append(ScanItem(KIND_GUIDE, "guidemod", f"g{gi}", en, tw))
        for pi, (en, tw) in enumerate(PRINTF):
            items.append(ScanItem(KIND_LANG, "argmod", f"p{pi}", en, tw))
        items.extend(KUBEJS)
        db.ingest(version, items)
    rows = db.list_entries("1.21.1", limit=500)[0]
    for row in rows[::7]:
        db.save_manual(row.id, f"人工 %s {row.id}", actor="editor", propagate=False)
    db.review_manual(rows[0].id, expected_zh_tw=f"人工 %s {rows[0].id}", actor="ck")
    with db._tx() as conn:
        conn.execute(
            "UPDATE entry SET created_at='2030-01-0' || (id % 3 + 1) WHERE id % 4 = 0"
        )
        conn.execute(
            "UPDATE translation SET updated_at='2030-02-0' || (id % 3 + 1) "
            "WHERE id % 5 = 0"
        )


def test_patchouli_structure_only_mismatch_reaches_flags_and_repair_candidates(db):
    db.ingest(
        "1.21.1",
        [
            ScanItem(
                KIND_PATCHOULI,
                "patchmod",
                "entry",
                '<ItemLink id="example:item" />\nText',
                "錯誤格式",
                source=SRC_AI,
            )
        ],
    )

    rows = db.list_entries("1.21.1", limit=100)[0]
    assert rows[0].quality_state == "mismatch"
    assert rows[0].quality_issues
    assert db.mismatched_translation_entries("1.21.1")[0] == 1
    repairable = list(db.iter_repairable_translation_entries("1.21.1"))
    assert len(repairable) == 1


@pytest.fixture
def db(tmp_path):
    d = TranslationDB(tmp_path / "quality.db")
    yield d
    d.close()


def _page(db, criteria, offset, limit, *, flags=True):
    """一頁的（條目編號、總數）；``flags=False`` 時強制走原本的逐列判斷。

    每次都換掉共用快取，兩條路徑不會讀到對方的結果。
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(repository, "READ_CACHE", ReadCache())
        patch.setattr(TranslationDB, "_quality_page_cache", None)
        if not flags:
            patch.setattr(db, "_quality_flags_ready", lambda conn=None: False)
        rows, total = db.list_entries(criteria=criteria, limit=limit, offset=offset)
    return [row.id for row in rows], total


def test_new_database_installs_ready_flags(db):
    meta = dict(db._q("SELECT key, value FROM meta WHERE key LIKE 'quality%'"))
    assert meta == {
        "quality_schema_version": quality_flags.SCHEMA_VERSION,
        "quality_valid": "1",
    }
    assert quality_flags.is_installed(db._conn)
    _seed(db)
    assert db.verify_quality_flags() == []
    assert db._quality_flags_ready()
    for status, bit in quality_flags.BITS.items():
        assert db._one(f"SELECT COUNT(*) FROM entry WHERE qflags & {bit}")[0], status


@pytest.mark.parametrize(
    ("version", "status"), list(itertools.product(VERSIONS, STATUSES))
)
def test_flag_pages_match_row_by_row_scan(db, version, status):
    _seed(db)
    extras = (
        {},
        {"mod_id": "mod1"},
        {"source": SRC_AI},
        {"review_status": "reviewed"},
        {"review_status": "unreviewed"},
        {"state": "ok"},
        {"query": "s"},
    )
    for extra, sort_by in itertools.product(extras, SORTS):
        criteria = EntryFilter(
            version=version,
            quality=QualityFilter(status=status),
            sort_by=sort_by,
            **extra,
        )
        full = _page(db, criteria, 0, 10_000, flags=False)
        assert _page(db, criteria, 0, 10_000) == full, (extra, sort_by)
        total = full[1]
        for offset in sorted({0, 3, total // 2, max(0, total - 2), total + 1}):
            assert _page(db, criteria, offset, 4) == _page(
                db, criteria, offset, 4, flags=False
            ), (extra, sort_by, offset)


@pytest.mark.parametrize(
    ("direction", "category"),
    [("missing", "all"), ("extra", "all"), ("all", "placeholder"), ("all", "newline")],
)
def test_narrowed_mismatch_scans_only_flagged_rows(db, direction, category):
    _seed(db)
    for status in ("all", "mismatch"):
        criteria = EntryFilter(
            version="1.21.1",
            quality=QualityFilter(
                status=status, direction=direction, token_category=category
            ),
        )
        assert _page(db, criteria, 0, 10_000) == _page(
            db, criteria, 0, 10_000, flags=False
        )

    prefilter = db._quality_prefilter_sql(criteria.quality, flags_ready=True)
    assert prefilter == "e.qflags & 4"


def test_pending_rows_from_external_writer_fall_back(db):
    _seed(db)
    criteria = EntryFilter(version="1.21.1", quality=QualityFilter(status="mismatch"))
    before = _page(db, criteria, 0, 10_000)
    target = db._one(
        "SELECT e.id FROM entry e JOIN effective f ON f.entry_id=e.id "
        "WHERE e.mc_version='1.21.1' AND e.qflags & 4 LIMIT 1"
    )[0]
    # 舊版程式等外部寫入者：觸發器標記待重算，但沒有人重算
    with sqlite3.connect(db.path) as other:
        other.execute(
            "UPDATE effective SET zh_tw=(SELECT en_us FROM entry WHERE id=?) "
            "WHERE entry_id=?",
            (target, target),
        )
    assert not db._quality_flags_ready()
    after = _page(db, criteria, 0, 10_000)
    assert after == _page(db, criteria, 0, 10_000, flags=False)
    assert after[1] == before[1] - 1 and target not in after[0]
    # 下一個寫入交易提交前補算
    with db._tx():
        pass
    assert db._quality_flags_ready() and db.verify_quality_flags() == []
    assert _page(db, criteria, 0, 10_000) == after


def test_reads_inside_write_transaction_see_pending_rows(db):
    _seed(db)
    criteria = EntryFilter(
        version="1.21.1", quality=QualityFilter(status="missing_translation")
    )
    before = _page(db, criteria, 0, 10_000)
    target = before[0][0]
    with db._tx() as conn:
        conn.execute(
            "INSERT INTO translation (entry_id, source, zh_tw) VALUES (?, ?, '補上')",
            (target, SRC_MANUAL),
        )
        db._refresh(conn, [target])
        assert not db._quality_flags_ready()
        rows, total = db.list_entries(criteria=criteria, limit=10_000)
        assert total == before[1] - 1 and target not in [r.id for r in rows]
    assert db.verify_quality_flags() == []


def _exercise_triggers(db) -> list[list[tuple]]:
    """逐步做會觸發每個觸發器的直接寫入，回傳每一步之後的驗證結果。"""
    rows = db._q(
        "SELECT e.id FROM entry e JOIN effective f ON f.entry_id=e.id "
        "WHERE e.mc_version='1.20.1' AND e.en_us='Use %s' ORDER BY e.id LIMIT 3"
    )
    a, b, c = (row[0] for row in rows)
    blank = db._one(
        "SELECT e.id FROM entry e LEFT JOIN effective f ON f.entry_id=e.id "
        "WHERE e.mc_version='1.20.1' AND e.en_us<>'' AND f.entry_id IS NULL"
    )[0]
    latin = db._one("SELECT id FROM entry WHERE key='plant.name' LIMIT 1")[0]

    def kubejs(key: str, version: str = "1.20.1", kind: str = KIND_KUBEJS_LANG):
        return db._one(
            "SELECT id FROM entry WHERE kind=? AND key=? AND mc_version=?",
            (kind, key, version),
        )[0]

    sibling = kubejs("kj.one", kind=KIND_LANG)
    removed = db._q("SELECT * FROM entry WHERE id=?", (c,))[0]
    columns = [row[1] for row in db._q("PRAGMA table_info(entry)")]
    steps = [
        ("UPDATE effective SET zh_tw='使用' WHERE entry_id=?", (a,)),
        ("DELETE FROM effective WHERE entry_id=?", (b,)),
        (
            "INSERT INTO effective (entry_id, zh_tw, source) VALUES (?, '有了', ?)",
            (blank, SRC_AI),
        ),
        ("UPDATE entry SET en_us='Use' WHERE id=?", (a,)),
        ("UPDATE entry SET key='plant.latin.alt' WHERE id=?", (latin,)),
        ("DELETE FROM entry WHERE id=?", (c,)),
        # 還原清理快照：連同舊旗標一起新增，原文已不同
        (
            (
                f"INSERT INTO entry ({','.join(columns)}) "
                f"VALUES ({','.join('?' * len(columns))})"
            ),
            tuple(
                "Changed %s" if name == "en_us" else value
                for name, value in zip(columns, removed, strict=True)
            ),
        ),
        # 英文對照改變、刪除、新增：以它為對照的 KubeJS 外語條目要重算
        # 英文對照改成與外語原文相同的 %s：來源間差異消失
        ("UPDATE entry SET en_us='Rejected %s files' WHERE id=?", (sibling,)),
        ("DELETE FROM entry WHERE id=?", (sibling,)),
        (
            (
                "INSERT INTO entry (kind, mc_version, mod_id, key, en_us) "
                "VALUES (?, '1.20.1', 'ns', 'kj.two', 'Two %d')"
            ),
            (KIND_LANG,),
        ),
        # 來源紀錄新增、改變語系、刪除：來源狀態改變
        (
            (
                "INSERT INTO entry_origin (entry_id, source_kind, source_path, "
                "selector, source_locale) VALUES (?, 'kubejs_lang', 'p', 's', 'en_us')"
            ),
            (kubejs("kj.four"),),
        ),
        (
            "UPDATE entry_origin SET source_locale='en_us' WHERE entry_id=?",
            (kubejs("kj.two", "1.21.1"),),
        ),
        ("DELETE FROM entry_origin WHERE entry_id=?", (kubejs("kj.five"),)),
        # namespace 改變：英文對照換成另一個模組（沒有對照）
        (
            "UPDATE entry SET mod_id='other@Pack@abc' WHERE id=?",
            (kubejs("kj.one", "1.21.1"),),
        ),
    ]
    results = []
    for sql, params in steps:
        with db._tx() as conn:
            conn.execute(sql, params)
        results.append(db.verify_quality_flags())
    return results


def test_every_write_trigger_keeps_flags_exact(db):
    _seed(db)
    assert all(result == [] for result in _exercise_triggers(db))


@pytest.mark.parametrize("trigger", sorted(quality_flags._TRIGGERS))
def test_each_trigger_is_needed(db, trigger):
    _seed(db)
    with db._tx() as conn:
        conn.execute(f"DROP TRIGGER {trigger}")
    assert any(result != [] for result in _exercise_triggers(db)), trigger


def test_flag_queries_read_indexes_without_sorting(db):
    _seed(db)
    for status, extra in itertools.product(
        STATUSES, ({}, {"mod_id": "mod1"}, {"source": SRC_AI}, {"state": "ok"})
    ):
        criteria = EntryFilter(
            version="1.21.1", quality=QualityFilter(status=status), **extra
        )
        cond, params = db._filter_sql(criteria)
        cond += f" AND ({quality_flags.filter_sql(criteria.quality)})"
        order = db._sort_sql(criteria.sort_by)
        source = db._candidate_source(f"{cond} {order}")
        for sql, values in (
            (f"SELECT COUNT(*) {source} WHERE {cond}", params),
            (
                f"SELECT e.id {source} WHERE {cond} ORDER BY {order} LIMIT ? OFFSET ?",
                (*params, 10, 0),
            ),
        ):
            plan = " ".join(r[3] for r in db._q(f"EXPLAIN QUERY PLAN {sql}", values))
            assert "TEMP B-TREE" not in plan, (status, extra, plan)
    plan = " ".join(
        r[3]
        for r in db._q("EXPLAIN QUERY PLAN SELECT 1 FROM entry WHERE qflags IS NULL")
    )
    assert "idx_qflags_pending" in plan


def _drop_flags(path):
    with sqlite3.connect(path) as conn:
        for name in quality_flags._TRIGGERS:
            conn.execute(f"DROP TRIGGER {name}")
        for name in quality_flags._INDEXES:
            conn.execute(f"DROP INDEX {name}")
        conn.execute("ALTER TABLE entry DROP COLUMN qflags")
        conn.execute("DELETE FROM meta WHERE key LIKE 'quality%'")


def _all_pages(db):
    return {
        (version, status): _page(
            db,
            EntryFilter(version=version, quality=QualityFilter(status=status)),
            0,
            10_000,
        )
        for version, status in itertools.product(VERSIONS, STATUSES)
    }


def test_readonly_old_database_falls_back_and_writable_open_installs(
    tmp_path,
):
    path = tmp_path / "old.db"
    writer = TranslationDB(path)
    _seed(writer)
    expected = _all_pages(writer)
    writer.close()
    _drop_flags(path)
    reader = TranslationDB(path, readonly=True)
    try:
        assert not reader._quality_flags_ready()
        assert _all_pages(reader) == expected
    finally:
        reader.close()
    migrated = TranslationDB(path)
    try:
        assert migrated._quality_flags_ready()
        assert migrated.verify_quality_flags() == []
        assert _all_pages(migrated) == expected
    finally:
        migrated.close()


def test_interrupted_backfill_resumes_on_next_open(tmp_path, monkeypatch):
    path = tmp_path / "resume.db"
    first = TranslationDB(path)
    _seed(first)
    first.close()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE entry SET qflags=NULL WHERE id % 2 = 0")
    monkeypatch.setattr(quality_flags, "SETTLE_CHUNK", 7)
    statements: list[str] = []
    reopened = TranslationDB(path)
    try:
        assert reopened._quality_flags_ready()
        assert reopened.verify_quality_flags() == []
    finally:
        reopened.close()
    # 已安裝、有效且沒有待重算時，重新開啟不做任何寫入
    again = TranslationDB(path)
    again._conn.set_trace_callback(statements.append)
    try:
        with again._lock:
            quality_flags.install(again._conn)
    finally:
        again._conn.set_trace_callback(None)
        again.close()
    assert not any(sql.lstrip().upper().startswith("BEGIN") for sql in statements)


def test_invalid_flag_falls_back_until_rebuilt(db):
    _seed(db)
    expected = _all_pages(db)
    with db._tx() as conn:
        conn.execute("UPDATE entry SET qflags = 63 - qflags")
        conn.execute("UPDATE meta SET value='0' WHERE key='quality_valid'")
    assert not db._quality_flags_ready()
    assert _all_pages(db) == expected
    assert db.verify_quality_flags()
    generation = db._data_gen()
    db.rebuild_quality_flags()
    assert db._data_gen() != generation
    assert db._quality_flags_ready() and db.verify_quality_flags() == []
    assert _all_pages(db) == expected


def test_definition_version_change_recomputes_every_entry(tmp_path):
    path = tmp_path / "outdated.db"
    first = TranslationDB(path)
    _seed(first)
    with first._tx() as conn:
        conn.execute("UPDATE entry SET qflags = 63 - qflags")
        conn.execute("UPDATE meta SET value='0' WHERE key='quality_schema_version'")
        conn.execute("DROP TRIGGER qflags_effective_update")
    assert not quality_flags.is_installed(first._conn)
    first.close()
    reopened = TranslationDB(path)
    try:
        assert quality_flags.is_installed(reopened._conn)
        assert reopened.verify_quality_flags() == []
        with reopened._tx() as conn:
            conn.execute("UPDATE effective SET zh_tw='改' WHERE entry_id % 2 = 0")
        assert reopened.verify_quality_flags() == []
    finally:
        reopened.close()


def test_new_source_kind_flags_migrate_before_quality_index_is_used(tmp_path):
    """新格式種類加入後，舊 qflags 不得讓 FTB／KubeJS 消失在品質篩選。"""
    path = tmp_path / "new-source-kind-quality.db"
    first = TranslationDB(path)
    first.ingest(
        "1.21.1",
        [
            ScanItem(
                KIND_KUBEJS_LANG,
                "kubejs",
                "kube.one",
                "Use %s",
                "使用",
                source=SRC_AI,
            ),
            ScanItem(
                KIND_FTB_QUEST_LANG,
                "ftbquests",
                "quest.one",
                "Use %s",
                "使用",
                source=SRC_AI,
            ),
        ],
    )
    with first._tx() as conn:
        # 模擬 #220 前建立的衍生快取：資料列存在，但仍被標為「一致」。
        conn.execute(
            "UPDATE entry SET qflags=?",
            (quality_flags.BITS["consistent"],),
        )
        conn.execute("UPDATE meta SET value='8' WHERE key='quality_schema_version'")
    first.close()

    criteria = EntryFilter(version="1.21.1", quality=QualityFilter(status="mismatch"))
    reader = TranslationDB(path, readonly=True)
    try:
        # 版本尚未由可寫連線遷移時，讀取端必須退回逐列判斷，不能相信舊索引。
        assert not reader._quality_flags_ready()
        rows, total = reader.list_entries(criteria=criteria, limit=None)
        assert total == 2
        assert {row.kind for row in rows} == {
            KIND_KUBEJS_LANG,
            KIND_FTB_QUEST_LANG,
        }
        assert set(reader.kind_option_values(criteria)) == {
            KIND_KUBEJS_LANG,
            KIND_FTB_QUEST_LANG,
        }
    finally:
        reader.close()

    migrated = TranslationDB(path)
    try:
        assert quality_flags.is_installed(migrated._conn)
        assert migrated._quality_flags_ready()
        assert migrated.verify_quality_flags() == []
        rows, total = migrated.list_entries(criteria=criteria, limit=None)
        assert total == 2
        assert {row.kind for row in rows} == {
            KIND_KUBEJS_LANG,
            KIND_FTB_QUEST_LANG,
        }
    finally:
        migrated.close()


def test_guide_format_rule_version_recomputes_old_config_flags(tmp_path):
    """<config> 規則更新後，舊版格式旗標必須在開啟資料庫時重算。"""
    path = tmp_path / "config-rule-version.db"
    source = (
        "<config;b;tools.chemthrower.scroll;"
        "sneaking and using the scrollwheel, or through use of;using>"
    )
    translated = "<config;b;tools.chemthrower.scroll;潛行並滾動滑鼠滾輪，或使用;使用>"
    first = TranslationDB(path)
    first.ingest(
        "1.21.1",
        [
            ScanItem(
                KIND_GUIDE,
                "chem",
                "scroll",
                source,
                translated,
                source=SRC_AI,
            )
        ],
    )
    row = first.list_entries("1.21.1", limit=1)[0][0]
    assert row.quality_state == "consistent"
    with first._tx() as conn:
        conn.execute(
            "UPDATE entry SET qflags=? WHERE id=?",
            (quality_flags.BITS["mismatch"], row.id),
        )
        conn.execute(
            "UPDATE meta SET value=? WHERE key='quality_schema_version'",
            (str(int(quality_flags.SCHEMA_VERSION) - 1),),
        )
    first.close()

    reopened = TranslationDB(path)
    try:
        assert quality_flags.is_installed(reopened._conn)
        assert reopened.verify_quality_flags() == []
        assert (
            reopened.list_entries("1.21.1", limit=1)[0][0].quality_state == "consistent"
        )
    finally:
        reopened.close()


def test_flags_stamped_with_the_previous_version_are_rebuilt_on_open(tmp_path):
    """舊版算出的旗標把「只含 & 色碼」的條目判為一致；升級後開啟必須重算，篩選才找得到。"""
    path = tmp_path / "stale.db"
    source = "Type &o'$plank'&r now &o'#'&r"
    translated = "輸入 &o'$plank'&r 現在 '#'"
    first = TranslationDB(path)
    first.ingest(
        "1.21.1",
        [ScanItem(KIND_LANG, "foo", "k", source, translated, "", SRC_AI)],
    )
    entry_id = first.list_entries("1.21.1", limit=1)[0][0].id
    with first._tx() as conn:
        # 還原成上一版的狀態：旗標是「一致」，定義版本是 9
        conn.execute(
            "UPDATE entry SET qflags=? WHERE id=?",
            (quality_flags.BITS["consistent"], entry_id),
        )
        conn.execute(
            "UPDATE meta SET value='9' WHERE key='quality_schema_version'",
        )
    first.close()

    reopened = TranslationDB(path)
    try:
        criteria = EntryFilter(
            version="1.21.1", quality=QualityFilter(status="mismatch")
        )
        rows, total = reopened.list_entries(criteria=criteria, limit=10)

        assert total == 1
        assert [row.id for row in rows] == [entry_id]
        assert rows[0].quality_state == "mismatch"  # 與詳情面板的判斷一致
        assert reopened.verify_quality_flags() == []
    finally:
        reopened.close()


@pytest.mark.parametrize("stale_version", ["14", "15", "16"])
def test_full_java_syntax_flags_are_rebuilt_from_older_versions(
    tmp_path, stale_version
):
    """17 版依完整 Java 語法判定：舊版存的旗標（兩個方向）開啟時都要重算。

    14 是正式版、15／16 只在開發分支產生過；``%S`` 被刪掉在舊版只是「無法判定」，
    ``%s %S`` → ``%2$S %1$s`` 在舊版是不一致，17 版分別是不一致與一致。
    """
    path = tmp_path / f"stale-{stale_version}.db"
    first = TranslationDB(path)
    first.ingest(
        "1.21.1",
        [
            ScanItem(KIND_LANG, "foo", "deleted", "Value %S", "數值", "", SRC_AI),
            ScanItem(KIND_LANG, "foo", "reordered", "%s %S", "%2$S %1$s", "", SRC_AI),
        ],
    )
    rows = {row.key: row for row in first.list_entries("1.21.1", limit=10)[0]}
    with first._tx() as conn:
        conn.execute(
            "UPDATE entry SET qflags=? WHERE id=?",
            (quality_flags.BITS["consistent"], rows["deleted"].id),
        )
        conn.execute(
            "UPDATE entry SET qflags=? WHERE id=?",
            (quality_flags.BITS["mismatch"], rows["reordered"].id),
        )
        conn.execute(
            "UPDATE meta SET value=? WHERE key='quality_schema_version'",
            (stale_version,),
        )
    first.close()

    reopened = TranslationDB(path)
    try:
        assert reopened.verify_quality_flags() == []
        mismatch = EntryFilter(
            version="1.21.1", quality=QualityFilter(status="mismatch")
        )
        found, total = reopened.list_entries(criteria=mismatch, limit=10)
        assert total == 1 and [row.key for row in found] == ["deleted"]
        consistent = EntryFilter(
            version="1.21.1", quality=QualityFilter(status="consistent")
        )
        found, _total = reopened.list_entries(criteria=consistent, limit=10)
        assert "reordered" in {row.key for row in found}
    finally:
        reopened.close()


def test_whole_contract_flags_are_rebuilt_from_version_17(tmp_path):
    """18 版整體檢查模糊寫法的解讀：17 版存的旗標開啟時重算，再開一次不再變動。"""
    path = tmp_path / "stale-17.db"
    first = TranslationDB(path)
    first.ingest(
        "1.21.1",
        [
            ScanItem(
                KIND_LANG,
                "foo",
                "inconsistent",
                "50% de chance: %s %d",
                "50% 機率：%2$s %2$d",
                "",
                SRC_AI,
            ),
            ScanItem(KIND_LANG, "foo", "relative", "%<s", "50% de %<s", "", SRC_AI),
        ],
    )
    rows = {row.key: row for row in first.list_entries("1.21.1", limit=10)[0]}
    with first._tx() as conn:
        conn.execute(
            "UPDATE entry SET qflags=? WHERE id=?",
            (quality_flags.BITS["consistent"], rows["inconsistent"].id),
        )
        conn.execute(
            "UPDATE entry SET qflags=? WHERE id=?",
            (quality_flags.BITS["mismatch"], rows["relative"].id),
        )
        conn.execute("UPDATE meta SET value='17' WHERE key='quality_schema_version'")
    first.close()

    def mismatched(db) -> set[str]:
        criteria = EntryFilter(
            version="1.21.1", quality=QualityFilter(status="mismatch")
        )
        return {row.key for row in db.list_entries(criteria=criteria, limit=10)[0]}

    reopened = TranslationDB(path)
    try:
        assert reopened.verify_quality_flags() == []
        assert mismatched(reopened) == {"inconsistent"}
    finally:
        reopened.close()
    before = _content_snapshot(path)
    again = TranslationDB(path)
    try:
        assert again.verify_quality_flags() == []
        assert mismatched(again) == {"inconsistent"}
    finally:
        again.close()
    assert _content_snapshot(path) == before


def test_conversion_and_literal_percent_flags_are_rebuilt_from_version_18(tmp_path):
    """19 版把 %d → %s 與新增字面 %% 改成提示：18 版存的旗標開啟時重算，只改衍生欄位。"""
    path = tmp_path / "stale-18.db"
    first = TranslationDB(path)
    first.ingest(
        "1.21.1",
        [
            ScanItem(
                KIND_LANG,
                "foo",
                "conv",
                "Rejected %d files",
                "已拒絕 %s 個檔案",
                "",
                SRC_AI,
            ),
            ScanItem(KIND_LANG, "foo", "pct", "P50: %sms", "50%%：%s 毫秒", "", SRC_AI),
        ],
    )
    with first._tx() as conn:
        conn.execute("UPDATE entry SET qflags=?", (quality_flags.BITS["mismatch"],))
        conn.execute("UPDATE meta SET value='18' WHERE key='quality_schema_version'")
    first.close()
    before = _content_snapshot(path)

    def keys(db, status) -> set[str]:
        criteria = EntryFilter(version="1.21.1", quality=QualityFilter(status=status))
        return {row.key for row in db.list_entries(criteria=criteria, limit=10)[0]}

    reopened = TranslationDB(path)
    try:
        assert reopened.verify_quality_flags() == []
        assert keys(reopened, "mismatch") == set()
        assert keys(reopened, "argument_conversion") == {"conv"}
        assert keys(reopened, "literal_percent") == {"pct"}
    finally:
        reopened.close()
    assert _content_snapshot(path) == before


@pytest.mark.parametrize("stored", ["19", "20", "21"])
def test_foreign_source_flags_are_rebuilt_from_older_versions(tmp_path, stored):
    """另以英文對照檢查外語來源條目：19 版與開發版 20、21 存的旗標開啟時重算，只改衍生欄位。"""
    path = tmp_path / f"stale-{stored}.db"
    first = TranslationDB(path)
    first.ingest("1.21.1", KUBEJS)
    with first._tx() as conn:
        conn.execute("UPDATE entry SET qflags=?", (quality_flags.BITS["mismatch"],))
        conn.execute(
            "UPDATE meta SET value=? WHERE key='quality_schema_version'", (stored,)
        )
    first.close()
    before = _content_snapshot(path)

    def keys(db, status) -> set[str]:
        criteria = EntryFilter(version="1.21.1", quality=QualityFilter(status=status))
        return {
            (row.kind, row.key)
            for row in db.list_entries(criteria=criteria, limit=10)[0]
        }

    reopened = TranslationDB(path)
    try:
        assert reopened.verify_quality_flags() == []
        assert keys(reopened, "mismatch") == set()
        # 外語原文是 %s、英文對照是 %d：只有英文指出 %d → %s，列為來源間差異而不是提示
        assert keys(reopened, "argument_conversion") == set()
        assert keys(reopened, "source_divergence") == {(KIND_KUBEJS_LANG, "kj.one")}
        assert keys(reopened, "foreign_source") == {
            (KIND_KUBEJS_LANG, "kj.two"),
            (KIND_KUBEJS_LANG, "kj.four"),
        }
    finally:
        reopened.close()
    assert _content_snapshot(path) == before


def _content_snapshot(path) -> dict[str, list[tuple]]:
    """品質旗標以外的所有資料（衍生的旗標、品質索引、統計快取與 meta 不算）。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = [
            name
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
            if name not in ("meta", "stat_cache")
            and "quality" not in name
            and "qflag" not in name
        ]
        snapshot: dict[str, list[tuple]] = {}
        for table in tables:
            columns = [
                row[1]
                for row in conn.execute(f'PRAGMA table_info("{table}")')
                if row[1] != "qflags"
            ]
            listed = ", ".join(f'"{column}"' for column in columns)
            snapshot[table] = sorted(
                conn.execute(f'SELECT {listed} FROM "{table}"').fetchall(), key=repr
            )
        return snapshot
    finally:
        conn.close()


@pytest.mark.parametrize("stale_version", ["14", "15", "16", "17"])
def test_rebuild_from_older_versions_keeps_human_data_and_history(
    tmp_path, stale_version
):
    """重建旗標只改衍生資料：原文、人工譯文、審核狀態、審核者與歷史完全不變。"""
    path = tmp_path / f"keep-{stale_version}.db"
    first = TranslationDB(path)
    first.ingest(
        "1.21.1",
        [
            ScanItem(KIND_LANG, "foo", "human", "Value %S", "數值", "", SRC_AI),
            ScanItem(KIND_LANG, "foo", "ai", "%s %S", "%2$S %1$s", "", SRC_AI),
        ],
    )
    rows = {row.key: row for row in first.list_entries("1.21.1", limit=10)[0]}
    first.save_manual(rows["human"].id, "數值 %S", actor="tester")
    first.review_manual(rows["human"].id, expected_zh_tw="數值 %S", actor="tester")
    first.save_manual(rows["ai"].id, "%2$S %1$s 人工", actor="tester")
    with first._tx() as conn:
        conn.execute("UPDATE entry SET qflags=0")
        conn.execute(
            "UPDATE meta SET value=? WHERE key='quality_schema_version'",
            (stale_version,),
        )
    first.close()
    before = _content_snapshot(path)
    assert any("history" in name for name in before) or len(before) > 1

    reopened = TranslationDB(path)
    try:
        assert reopened.verify_quality_flags() == []
        reviewed = {
            row.key: row for row in reopened.list_entries("1.21.1", limit=10)[0]
        }
        assert reviewed["human"].zh_tw == "數值 %S"
        assert reviewed["human"].review_status == "reviewed"
    finally:
        reopened.close()
    assert _content_snapshot(path) == before


def test_guide_link_breakage_is_mismatch_in_flags_pages_and_rows(db):
    """指南連結目標被改壞時，條目清單的「格式不一致」要列出它，不能顯示為「一致」。"""
    _seed(db)
    rows = {
        row.key: row
        for row in db.list_entries("1.21.1", limit=10_000)[0]
        if row.kind == KIND_GUIDE
    }
    assert rows["g1"].quality_state == "mismatch"
    assert any("連結目標" in issue for issue in rows["g1"].quality_issues)
    assert rows["g0"].quality_state == "consistent"
    assert rows["g2"].quality_state == "consistent"

    criteria = EntryFilter(
        version="1.21.1", quality=QualityFilter(status="mismatch"), sort_by="default"
    )
    mismatch_ids, _ = _page(db, criteria, 0, 10_000)
    assert rows["g1"].id in mismatch_ids
    assert rows["g0"].id not in mismatch_ids
    assert db.verify_quality_flags() == []


def test_guide_structure_only_mismatch_is_discovered_and_repaired(db):
    """純 Markdown 結構差異也要能進入候選、混合換行差異不能被跳過。"""
    db.ingest(
        "1.21.1",
        [
            ScanItem(
                KIND_GUIDE,
                "guidemod",
                "broken_link",
                "[Crafting](../items/crafting.md)",
                "[合成](/../items/crafting.md)",
                source=SRC_AI,
            ),
            ScanItem(
                KIND_GUIDE,
                "guidemod",
                "broken_link_with_newline",
                "[Crafting](../items/crafting.md)\nNext",
                "[合成](/../items/crafting.md)",
                source=SRC_AI,
            ),
        ],
    )

    count, candidates = db.mismatched_translation_entries("1.21.1")
    assert count == 2
    assert {candidate.key for candidate in candidates} == {
        "broken_link",
        "broken_link_with_newline",
    }

    repairable = {
        entry.key: (entry, newline_mismatch, mixed)
        for entry, newline_mismatch, mixed in db.iter_repairable_translation_entries(
            "1.21.1"
        )
    }
    assert repairable["broken_link"][1:] == (False, False)
    assert repairable["broken_link_with_newline"][1:] == (True, True)

    entry = repairable["broken_link"][0]
    result = db.replace_translation_quality_mismatch(
        entry.entry_id,
        int(entry.source_id),
        entry.current_ai_translation,
        "[合成](../items/crafting.md)",
        expected_version=entry.mc_version,
        expected_kind=entry.kind,
        expected_mod_id=entry.mod_id,
        expected_key=entry.key,
        expected_en_us=entry.en_us,
        expected_revision=entry.revision,
    )
    assert result.status == "updated"


def test_reviewed_lang_glossary_excludes_quality_mismatches(db):
    """已審核但格式錯誤的 lang 譯文不能成為 LLM 術語提示。"""
    db.ingest(
        "1.21.1",
        [
            ScanItem(KIND_LANG, "foo", "good", "Cobblestone", "鵝卵石", source=SRC_AI),
            ScanItem(KIND_LANG, "foo", "bad", "Use %s", "使用", source=SRC_AI),
        ],
    )
    rows = {row.key: row for row in db.list_entries("1.21.1", limit=10)[0]}
    for row in rows.values():
        db.review_manual(row.id, expected_zh_tw=row.zh_tw, actor="tester")

    assert db.reviewed_lang_glossary("foo", source_texts=("Cobblestone",)) == [
        {"key": "good", "en_us": "Cobblestone", "zh_tw": "鵝卵石"}
    ]


def test_reviewed_lang_glossary_matches_terms_inside_source_sentences(db):
    db.ingest(
        "1.21.1",
        [
            ScanItem(KIND_LANG, "foo", "pressure", "Pressure Chamber", "壓力室"),
            ScanItem(KIND_LANG, "foo", "pressured", "Pressured", "受壓"),
        ],
    )
    for row in db.list_entries("1.21.1", limit=10)[0]:
        db.review_manual(row.id, expected_zh_tw=row.zh_tw, actor="tester")

    assert db.reviewed_lang_glossary(
        "foo", "1.21.1", ("The Pressure Chamber processes air.",)
    ) == [{"key": "pressure", "en_us": "Pressure Chamber", "zh_tw": "壓力室"}]


def test_reviewed_exact_glossary_is_kind_and_conflict_scoped(db):
    db.ingest(
        "1.21.1",
        [
            ScanItem(
                KIND_PATCHOULI,
                "foo",
                "guide.pressure",
                "The Pressure Chamber processes air.",
                "壓力室會處理空氣。",
            ),
            ScanItem(
                KIND_PATCHOULI,
                "foo",
                "guide.conflict.a",
                "Same sentence",
                "甲句",
            ),
            ScanItem(
                KIND_PATCHOULI,
                "foo",
                "guide.conflict.b",
                "Same sentence",
                "乙句",
            ),
        ],
    )
    for row in db.list_entries("1.21.1", limit=20)[0]:
        db.review_manual(row.id, expected_zh_tw=row.zh_tw, actor="tester")

    assert db.reviewed_exact_glossary(
        "foo",
        "1.21.1",
        KIND_PATCHOULI,
        ("The Pressure Chamber processes air.", "Same sentence"),
    ) == [
        {
            "key": "guide.pressure",
            "en_us": "The Pressure Chamber processes air.",
            "zh_tw": "壓力室會處理空氣。",
        }
    ]


def test_reviewed_exact_glossary_does_not_cross_kubejs_namespace(db):
    db.ingest(
        "1.21.1",
        [
            ScanItem(
                KIND_KUBEJS_LANG,
                "kubejs@pack-a",
                "same.key",
                "Same sentence",
                "甲句",
                source_path="kubejs/client_scripts/a.js",
                source_selector="lang:en_us:same.key",
                source_hash="hash-a",
                pack_scope="pack-a",
            ),
            ScanItem(
                KIND_KUBEJS_LANG,
                "namespace_b@pack-a",
                "same.key",
                "Same sentence",
                "乙句",
                source_path="kubejs/client_scripts/b.js",
                source_selector="lang:en_us:same.key",
                source_hash="hash-b",
                pack_scope="pack-a",
            ),
        ],
    )
    for row in db.list_entries("1.21.1", limit=20)[0]:
        db.review_manual(row.id, expected_zh_tw=row.zh_tw, actor="tester")

    assert db.reviewed_exact_glossary(
        "kubejs@pack-a",
        "1.21.1",
        KIND_KUBEJS_LANG,
        ("Same sentence",),
        source_locale="en_us",
    ) == [{"key": "same.key", "en_us": "Same sentence", "zh_tw": "甲句"}]
    assert (
        db.reviewed_exact_glossary(
            "kubejs@pack-a",
            None,
            KIND_KUBEJS_LANG,
            ("Same sentence",),
        )
        == []
    )


def test_reviewed_lang_glossary_does_not_cross_kubejs_namespace(db):
    db.ingest(
        "1.21.1",
        [
            ScanItem(
                KIND_KUBEJS_LANG,
                "demo@pack-a",
                "demo.key",
                "Pressure Chamber",
                "演示室",
                source_path="kubejs/client_scripts/demo.js",
                source_selector="lang:en_us:demo.key",
                source_hash="hash-demo",
                pack_scope="pack-a",
            ),
            ScanItem(
                KIND_KUBEJS_LANG,
                "kubejs@pack-a",
                "other.key",
                "Other term",
                "其他詞",
                source_path="kubejs/client_scripts/kube.js",
                source_selector="lang:en_us:other.key",
                source_hash="hash-kube",
                pack_scope="pack-a",
            ),
        ],
    )
    for row in db.list_entries("1.21.1", limit=20)[0]:
        db.review_manual(row.id, expected_zh_tw=row.zh_tw, actor="tester")

    assert (
        db.reviewed_lang_glossary(
            "kubejs@pack-a",
            "1.21.1",
            ("The Pressure Chamber processes air.",),
        )
        == []
    )


def test_reviewed_lang_glossary_loads_each_language_kind_once(db, monkeypatch):
    db.ingest(
        "1.21.1",
        [ScanItem(KIND_LANG, "foo", "pressure", "Pressure Chamber", "壓力室")],
    )
    row = db.list_entries("1.21.1", limit=10)[0][0]
    db.review_manual(row.id, expected_zh_tw=row.zh_tw, actor="tester")
    calls = []
    real_query = db._q

    def query(sql, params=()):
        if "FROM entry e" in sql and "f.review_status = 'reviewed'" in sql:
            calls.append(sql)
        return real_query(sql, params)

    monkeypatch.setattr(db, "_q", query)

    assert db.reviewed_lang_glossary(
        "foo", "1.21.1", ("The Pressure Chamber processes air.",)
    ) == [{"key": "pressure", "en_us": "Pressure Chamber", "zh_tw": "壓力室"}]
    # lang 與 kubejs_lang 各自保留可用索引的 ORDER BY stream，再於 Python 合併。
    # 不要把這裡改回單一 IN 查詢，否則 SQLite 會建立暫存排序樹。
    assert len(calls) == 2
    assert all("e.kind = ?" in sql for sql in calls)
    assert all("LIMIT ? OFFSET ?" not in sql for sql in calls)
    assert all("instr(" not in sql for sql in calls)
    assert all("lower(" not in sql for sql in calls)


def test_reviewed_lang_glossary_matches_unicode_casefold_terms(db):
    """SQLite lower() 不可排除 Python casefold() 能辨識的 Unicode 術語。"""
    db.ingest(
        "1.21.1",
        [
            ScanItem(KIND_LANG, "foo", "cafe", "café", "咖啡館"),
            ScanItem(KIND_LANG, "foo", "street", "Straße", "街道"),
        ],
    )
    for row in db.list_entries("1.21.1", limit=10)[0]:
        db.review_manual(row.id, expected_zh_tw=row.zh_tw, actor="tester")

    assert db.reviewed_lang_glossary("foo", "1.21.1", ("CAFÉ STRASSE",)) == [
        {"key": "cafe", "en_us": "café", "zh_tw": "咖啡館"},
        {"key": "street", "en_us": "Straße", "zh_tw": "街道"},
    ]


def test_reviewed_lang_glossary_without_source_scope_does_not_scan_module(db):
    assert db.reviewed_lang_glossary("foo") == []


def test_reviewed_lang_glossary_is_version_scoped_and_omits_conflicts(db):
    db.ingest(
        "1.20.1",
        [
            ScanItem(KIND_LANG, "foo", "pressure.old", "Pressure Chamber", "壓力室"),
        ],
    )
    db.ingest(
        "1.21.1",
        [
            ScanItem(KIND_LANG, "foo", "pressure.a", "Pressure Chamber", "壓力室"),
            ScanItem(KIND_LANG, "foo", "pressure.b", "Pressure Chamber", "氣壓室"),
            ScanItem(KIND_LANG, "foo", "cobble", "Cobblestone", "鵝卵石"),
        ],
    )
    for row in (
        db.list_entries("1.20.1", limit=10)[0] + db.list_entries("1.21.1", limit=10)[0]
    ):
        db.review_manual(row.id, expected_zh_tw=row.zh_tw, actor="tester")

    assert db.reviewed_lang_glossary(
        "foo", "1.21.1", ("Pressure Chamber", "Cobblestone"), limit=None
    ) == [{"key": "cobble", "en_us": "Cobblestone", "zh_tw": "鵝卵石"}]
    assert db.reviewed_lang_glossary(
        "foo", "1.20.1", source_texts=("Pressure Chamber",)
    ) == [{"key": "pressure.old", "en_us": "Pressure Chamber", "zh_tw": "壓力室"}]


def test_reviewed_lang_glossary_matches_case_and_outer_space_variants(db):
    db.ingest(
        "1.21.1",
        [
            ScanItem(
                KIND_LANG,
                "foo",
                "pressure",
                " Pressure Chamber ",
                "壓力室",
            )
        ],
    )
    row = db.list_entries("1.21.1", limit=10)[0][0]
    db.review_manual(row.id, expected_zh_tw=row.zh_tw, actor="tester")

    assert db.reviewed_lang_glossary(
        "foo", "1.21.1", ("The pressure chamber processes air.",)
    ) == [{"key": "pressure", "en_us": " Pressure Chamber ", "zh_tw": "壓力室"}]


# 規則快照：判斷結果改變時這個測試會失敗。失敗代表已存的 entry.qflags 與新規則不一致，
# 請遞增 quality_flags.SCHEMA_VERSION，並同步更新下面的版本與預期結果。
_RULE_SNAPSHOT_VERSION = "23"
_RULE_SNAPSHOT_CASES = (
    ("$(italic)HOT! DO NOT EAT$()", "$(italic)燙！請勿食用$()", "patchouli", False),
    ("A$(br2)B\n\n", "甲\n$(br2)乙", "patchouli", False),
    ("前\n$(br2)\n後", "前$(br2)後", "patchouli", True),
    ("%s items", "%s 個物品", "lang", False),
    ("Crafted %s in %s", "已在 %2$s 內合成 %1$s", "lang", False),
    ("%s connector", "%1$s%2$s連接器", "lang", True),
    ("%5.2f%% of %s", "%2$s 的 %1$5.2f%%", "lang", False),
    ("%5.2f", "%f", "lang", True),
    ("%%s %s", "%%s %2$s", "lang", True),
    # 完整 Java 語法與局部不確定性、結構檢查（旗標版本 17）
    ("%s %S", "%2$S %1$s", "lang", False),
    ("%s %<s", "%1$s %1$s", "lang", False),
    ("Mode: %o", "模式", "lang", True),
    ("a%n b", "a b", "lang", True),
    ("50% de chance: %1$s %2$d", "50% 機率：%1$d %2$s", "lang", True),
    ("/give <x>\n/time set day", "/give\n/time set day <x>", "kubejs_lang", True),
    ("<b><i>Text</i></b>", "<b><i>文字</b></i>", "lang", True),
    (
        "Use <link;chemicals;Nitrate Dust> now",
        "用<link;chemicals;硝酸鹽粉>",
        "patchouli",
        False,
    ),
    (
        "Use <link;chemicals;Nitrate Dust> now",
        "用<link;chem;硝酸鹽粉>",
        "patchouli",
        True,
    ),
    ("<link;chemicals;Nitrate Dust>", "<link;chemicals;硝酸鹽粉>", "patchouli", False),
    (
        'Intro\n<ItemLink id="a" /> <ItemLink id="b" />\nTail',
        'Intro <ItemLink id="a" /> <ItemLink id="b" />\nTail',
        "patchouli",
        True,
    ),
    (
        "Intro\n$(tooltip:text (note (deep)))\nTail",
        "Intro$(tooltip:text (note (deep)))Tail",
        "patchouli",
        True,
    ),
    ("# Title\n\n- a", "# 標題\n- 甲", "guide", True),
    ("# Title\n\n- a", "# 標題\n- 甲", "guide", True),
    (
        "<config;b;tools.chemthrower.scroll;sneaking and using the scrollwheel, or through use of;using>",
        "<config;b;tools.chemthrower.scroll;潛行並滾動滑鼠滾輪，或使用;使用>",
        "guide",
        False,
    ),
    # 大括號包字母單字不是佔位符：譯文可改寫；只有 ``{0}`` 這類數字佔位符要保留
    ("Value {count} items", "個物品", "lang", False),
    ("Value {count} items", "{數量}個物品", "lang", False),
    ("Value {0} items", "個物品", "lang", True),
    ("Hi ${var}", "嗨", "kubejs_script", False),
    ("Intro {@pagebreak} Tail", "前言 {@pagebreak} 結尾", "ftb_quest_lang", False),
    # reset 隨語序增減、顯示結果不變不算不一致；讓樣式蓋到原本沒樣式的文字仍算（旗標版本 14）
    ("Use &aMixer", "使用&a混合機&r即可", "ftb_quest_lang", False),
    ("Use §aMixer", "使用§a混合機§r即可", "lang", False),
    ("Use &aMixer&r now", "&a現在使用混合機", "ftb_quest_lang", True),
    ("Use §aMixer§r now", "現在使用§a混合機", "lang", True),
    # 模糊寫法的解讀整體檢查（旗標版本 18）
    ("50% de chance: %s %d", "50% 機率：%2$s %2$d", "lang", True),
    ("50% de chance: %s %d", "50% 機率：%1$s %2$d", "lang", False),
    ("%<s", "50% de %<s", "lang", False),
    # 純 %d 改為純 %s、原文有參數時新增字面 %%：只是提示（旗標版本 19）
    ("Rejected %d files", "已拒絕 %s 個檔案", "lang", False),
    ("Rejected %,d files", "已拒絕 %s 個檔案", "lang", True),
    ("%s", "%d", "lang", True),
    ("P50: %sms", "50%%：%s 毫秒", "lang", False),
    ("No arguments", "加上 %%", "lang", True),
)


# 旗標快照：以 ``quality_flags.compute`` 的「不一致」位元為準（條目頁品質篩選實際讀的就是它）。
# 一般語系只含 ``&`` 色碼或 ``<tag>`` 標記、沒有 ``§``／``%s`` 這類 token 時，也要判為不一致；
# 改變這類結果卻沒有遞增 SCHEMA_VERSION，會讓已存的旗標與詳情面板互相矛盾。
_FLAG_SNAPSHOT_CASES = (
    ("Type &o'$plank'&r now &o'#'&r", "輸入 &o'$plank'&r 現在 '#'", "lang", True),
    ("Type &o'$plank'&r now", "輸入 &o'$plank'&r 現在", "lang", False),
    ("Use <imp>iron</imp> now", "現在使用鐵", "lang", True),
    ("Use <imp>iron</imp> now", "現在使用<imp>鐵</imp>", "lang", False),
    ("Hello &oworld&r", "你好世界", "kubejs_lang", True),
    ("Hello &oworld&r", "你好世界", "ftb_quest_lang", True),
    ("Plain text", "純文字", "lang", False),
    # 大括號包字母單字不算佔位符（旗標版本 13）
    ("Value {count} items", "個物品", "lang", False),
    ("Value {0} items", "個物品", "lang", True),
    # reset 隨語序增減（旗標版本 14）
    ("Use &aMixer", "使用&a混合機&r即可", "ftb_quest_lang", False),
    ("Use &aMixer&r now", "&a現在使用混合機", "ftb_quest_lang", True),
    # 任務文字裡的文字元件只能翻譯可見文字（旗標版本 23）
    ('{"text":"A","color":"red"}', '{"text":"甲","color":"red"}', "ftb_quests", False),
    ('{"text":"A","color":"red"}', '{"text":"甲","color":"紅"}', "ftb_quests", True),
)


def test_flag_snapshot_covers_color_code_and_markup_only_lang_text():
    actual = tuple(
        bool(
            quality_flags.compute("k", source, translated, kind)
            & quality_flags.BITS["mismatch"]
        )
        for source, translated, kind, _expected in _FLAG_SNAPSHOT_CASES
    )
    expected = tuple(case[3] for case in _FLAG_SNAPSHOT_CASES)

    assert actual == expected, (
        "品質旗標的判斷結果改變：請遞增 quality_flags.SCHEMA_VERSION"
    )


def test_quality_rule_snapshot_matches_schema_version():
    from translation_tool.translation_db import quality_flags
    from translation_tool.translation_db.quality import translation_issues

    actual = tuple(
        bool(translation_issues(source, translated, kind=kind))
        for source, translated, kind, _expected in _RULE_SNAPSHOT_CASES
    )
    expected = tuple(case[3] for case in _RULE_SNAPSHOT_CASES)

    assert actual == expected, "品質判斷規則改變：請遞增 quality_flags.SCHEMA_VERSION"
    assert quality_flags.SCHEMA_VERSION == _RULE_SNAPSHOT_VERSION


def test_advisory_filters_find_rows_with_identical_raw_tokens(db):
    """換序提示要能找出 raw token 計數完全相同、原本不算不一致的條目。"""
    rows = [
        ("same.tokens", "%1$s %2$s", "%2$s %1$s"),  # raw token 相同：只靠參數契約判定
        ("count", "%1$s %1$s", "%1$s"),
        ("unsure", "50% de chance: %s", "50% 機率：%s"),
        ("swap", "%s %d", "%d %s"),  # 硬錯誤，不是提示
        ("plain", "Plain", "純文字"),
    ]
    db.ingest(
        "1.21.1",
        [ScanItem(KIND_LANG, "argmod", key, en, tw) for key, en, tw in rows],
    )
    found = {}
    for status in ("argument_order", "argument_count", "format_uncertain", "mismatch"):
        criteria = EntryFilter(version="1.21.1", quality=QualityFilter(status=status))
        ids, total = _page(db, criteria, 0, 100)
        assert (ids, total) == _page(db, criteria, 0, 100, flags=False), status
        found[status] = {
            row.key for row in db.list_entries(criteria=criteria, limit=100)[0]
        }
    assert found["argument_order"] == {"same.tokens"}
    assert found["argument_count"] == {"count"}
    assert found["format_uncertain"] == {"unsure"}
    assert "swap" in found["mismatch"] and "same.tokens" not in found["mismatch"]
