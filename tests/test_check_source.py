"""格式檢查的比對原文（``check_source``）：來源狀態、英文對照與自動修復的排除。"""

from __future__ import annotations

import pytest

from app.services_impl import moddb_retranslate_service
from app.services_impl.moddb_translate_service import TranslateOptions
from translation_tool.translation_db import ScanItem, TranslationDB
from translation_tool.translation_db.check_source import (
    check_text_sql,
    source_status_sql,
)
from translation_tool.translation_db.schema import (
    KIND_FTB_QUEST_LANG,
    KIND_KUBEJS_LANG,
    KIND_LANG,
    SRC_AI,
)

VERSION = "1.21.1"


def _kubejs(
    key, en, tw="", *, ns="ns", locale="pt_br", locales=None, mod_id=None, src=SRC_AI
):
    """一筆 KubeJS 語言條目；``locales`` 給多個來源紀錄，``locale=None`` 時沒有來源紀錄。"""
    items = []
    for index, value in enumerate(locales or ([locale] if locale else [None])):
        origin = (
            {
                "source_path": f"kubejs/assets/{ns}/lang/{value}.json",
                "source_selector": f"lang:{value}:{key}",
                "source_hash": f"h{index}",
                "source_format": "lang-json",
                "pack_scope": f"scope{index}",
            }
            if value
            else {}
        )
        items.append(
            ScanItem(
                KIND_KUBEJS_LANG,
                mod_id or f"{ns}@Pack 1.0@abc",
                key,
                en,
                tw,
                "",
                src,
                **origin,
            )
        )
    return items


def _lang(key, en, *, ns="ns", tw=""):
    return ScanItem(KIND_LANG, ns, key, en, tw, "", SRC_AI)


@pytest.fixture
def db(tmp_path):
    database = TranslationDB(tmp_path / "check.db")
    yield database
    database.close()


def _states(db) -> dict[str, tuple[str, str]]:
    rows = db._q(
        f"SELECT e.kind, e.key, {source_status_sql('e')}, {check_text_sql('e')} "
        "FROM entry e WHERE e.mc_version=? AND e.kind<>?",
        (VERSION, KIND_LANG),
    )
    return {key: (status, text) for _kind, key, status, text in rows}


def test_source_status_and_check_text(db):
    db.ingest(
        VERSION,
        [
            _lang("k.inferred", "Rejected %d files"),
            _lang("k.blank", "  \n"),
            _lang("k.english", "English source"),
            *_kubejs("k.inferred", "Rejeitados %s arquivos"),
            *_kubejs("k.foreign", "Sem irmão %s"),
            *_kubejs("k.blank", "Irmão vazio"),
            *_kubejs("k.english", "English source", locale="en_us"),
            *_kubejs("k.en_gb", "Colour", locale="en_gb"),
            *_kubejs("k.unknown", "Sem origem", locale=None),
            *_kubejs("k.conflict", "Dois", locales=["pt_br", "ru_ru"]),
            *_kubejs("k.same", "Mesmo", locales=["pt_br", "pt_br"]),
            ScanItem(
                KIND_FTB_QUEST_LANG,
                "quests@scope",
                "k.quest",
                "Missão",
                "",
                "",
                SRC_AI,
                source_path="config/ftbquests/quests/lang/pt_br.snbt",
                source_selector="lang:k.quest",
                source_hash="q",
                source_format="snbt",
                pack_scope="scope",
            ),
        ],
    )

    states = _states(db)

    assert states["k.inferred"] == ("inferred", "Rejected %d files")
    assert states["k.foreign"] == ("foreign", "Sem irmão %s")
    # 英文對照只有空白：視為沒有
    assert states["k.blank"] == ("foreign", "Irmão vazio")
    assert states["k.english"] == ("english", "English source")
    assert states["k.en_gb"] == ("english", "Colour")
    # 依語系選擇來源的種類沒有來源紀錄或語系衝突：不明
    assert states["k.unknown"] == ("unknown", "Sem origem")
    assert states["k.conflict"] == ("unknown", "Dois")
    assert states["k.same"][0] == "foreign"
    # 任務語言檔沒有模組語言檔對照
    assert states["k.quest"][0] == "foreign"


def test_sibling_is_matched_by_exact_namespace_only(db):
    db.ingest(
        VERSION,
        [
            _lang("k", "English %d", ns="ns"),
            # 相鄰的 namespace（``ns_extra``、``ns``）與沒有 ``@`` 的 mod_id 都不能互相配對
            *_kubejs("k", "Outro %s", ns="ns_extra"),
            *_kubejs("k", "Sem arroba %s", mod_id="ns"),
            *_kubejs("k", "Vazio %s", mod_id="@Pack@abc"),
        ],
    )
    rows = db._q(
        f"SELECT e.mod_id, {source_status_sql('e')}, {check_text_sql('e')} "
        "FROM entry e WHERE e.kind=?",
        (KIND_KUBEJS_LANG,),
    )
    by_mod = {mod_id: (status, text) for mod_id, status, text in rows}
    assert by_mod["ns_extra@Pack 1.0@abc"] == ("foreign", "Outro %s")
    assert by_mod["ns"] == ("foreign", "Sem arroba %s")
    assert by_mod["@Pack@abc"] == ("foreign", "Vazio %s")


def test_non_locale_selected_kinds_and_legacy_quest_rows_keep_the_english_assumption(
    db,
):
    db.ingest(
        VERSION,
        [
            _lang("plain", "Plain %s", tw="純 %d"),
            # 記錄來源前的舊任務語言條目：沒有來源紀錄
            ScanItem(KIND_FTB_QUEST_LANG, "quests", "legacy", "Quest", "", "", SRC_AI),
        ],
    )
    rows = db._q(f"SELECT e.key, {source_status_sql('e')} FROM entry e")
    assert dict(rows) == {"plain": "assumed", "legacy": "assumed"}


def _options(**overrides):
    values = {"version": VERSION, "mod_ids": (), "limit": 2000, "write_cache": False}
    values.update(overrides)
    return TranslateOptions(**values)


def _repair_seed(db):
    db.ingest(
        VERSION,
        [
            _lang("k.inferred", "Rejected %d files"),
            # 每一筆譯文都少了參數，以儲存的原文判斷也符合修復條件
            *_kubejs("k.inferred", "Rejeitados %s arquivos", "已拒絕檔案"),
            *_kubejs("k.foreign", "Sem irmão %s", "沒有對照"),
            *_kubejs("k.unknown", "Sem origem %s", "沒有來源", locale=None),
            *_kubejs("k.english", "Use %s", "使用", locale="en_us"),
            ScanItem(KIND_LANG, "jar", "k.jar", "Craft %s", "合成", "", SRC_AI),
        ],
    )


def test_repair_skips_untrusted_sources_and_counts_them_before_the_limit(db):
    _repair_seed(db)
    skipped = []
    keys = {
        entry.key
        for entry, _nl, _mixed in db.iter_repairable_translation_entries(
            VERSION, on_untrusted_source=skipped.append
        )
    }
    assert keys == {"k.english", "k.jar"}
    assert {entry.key for entry in skipped} == {"k.inferred", "k.foreign", "k.unknown"}

    preview = moddb_retranslate_service.preview_same_source_ai_retranslation(
        db, _options(limit=1), mode="quality_mismatch"
    )
    assert preview.total_candidates == 2
    assert preview.selected_count == 1
    # 上限只套用在可修復的列；排除的筆數不受上限影響
    assert preview.skipped_untrusted_source_candidates == 3


def test_repair_write_is_refused_when_the_source_became_untrusted(db):
    _repair_seed(db)
    entry = next(
        entry
        for entry, _nl, _mixed in db.iter_repairable_translation_entries(VERSION)
        if entry.key == "k.english"
    )
    # 預覽之後重新掃描：同一條目多了外語來源紀錄，語系變成不一致
    db.ingest(VERSION, _kubejs("k.english", "Use %s", "使用", locale="ru_ru"))

    result = db.replace_translation_quality_mismatch(
        entry.entry_id,
        entry.source_id,
        entry.current_ai_translation,
        "使用 %s",
        expected_version=entry.mc_version,
        expected_kind=entry.kind,
        expected_mod_id=entry.mod_id,
        expected_key=entry.key,
        expected_en_us=entry.en_us,
        expected_revision=entry.revision,
    )
    assert result.status == "skipped_changed"
    detail = db.entry_detail(entry.entry_id)
    assert detail.translations[0].zh_tw == "使用"


def _inferred_seed(db):
    db.ingest(
        VERSION,
        [
            # 外語原文漏了參數、譯文跟著英文：只有一邊指出問題，是來源間差異
            _lang("k.inferred", "Rejected %d files"),
            *_kubejs("k.inferred", "Arquivos rejeitados", "已拒絕 %s 個檔案"),
            # 兩個依據都指出 %d → %s：提示成立
            _lang("k.both", "Rejected %d files"),
            *_kubejs("k.both", "Rejeitados %d arquivos", "已拒絕 %s 個檔案"),
            # 兩個依據都指出少了 %d：譯文的錯誤
            _lang("k.shared", "Rejected %d files"),
            *_kubejs("k.shared", "Rejeitados %d arquivos", "已拒絕檔案"),
            *_kubejs("k.foreign", "Sem irmão %s", "沒有對照"),
        ],
    )


def _kubejs_rows(db, status="all"):
    from translation_tool.translation_db.models import EntryFilter, QualityFilter

    criteria = EntryFilter(version=VERSION, quality=QualityFilter(status=status))
    rows = db.list_entries(
        criteria=criteria if status != "all" else EntryFilter(version=VERSION),
        limit=50,
    )[0]
    return {row.key: row for row in rows if row.kind == KIND_KUBEJS_LANG}


def test_entry_rows_and_filters_use_the_check_source(db):
    _inferred_seed(db)
    rows = _kubejs_rows(db)
    inferred = rows["k.inferred"]
    assert inferred.source_status == "inferred"
    assert inferred.check_source == "Rejected %d files"
    assert inferred.en_us == "Arquivos rejeitados"  # 儲存的原文不變
    assert inferred.quality_state == "consistent"
    assert rows["k.shared"].quality_state == "mismatch"
    assert rows["k.foreign"].check_source is None
    assert rows["k.foreign"].quality_state == "mismatch"

    assert set(_kubejs_rows(db, "mismatch")) == {"k.shared", "k.foreign"}
    assert set(_kubejs_rows(db, "argument_conversion")) == {"k.both"}
    assert set(_kubejs_rows(db, "source_divergence")) == {"k.inferred"}
    assert set(_kubejs_rows(db, "foreign_source")) == {"k.foreign"}


def _page_ids(db, criteria, *, flags):
    """一頁的條目編號；每次換掉共用快取，``flags=False`` 時強制逐列判斷。"""
    from translation_tool.translation_db import repository
    from translation_tool.translation_db.read_cache import ReadCache

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(repository, "READ_CACHE", ReadCache())
        patch.setattr(TranslationDB, "_quality_page_cache", None)
        if not flags:
            patch.setattr(db, "_quality_flags_ready", lambda conn=None: False)
        rows, _total = db.list_entries(criteria=criteria, limit=50)
    return [row.id for row in rows]


def test_row_scan_and_flag_paths_agree_for_check_sources(db):
    from translation_tool.translation_db.models import EntryFilter, QualityFilter

    _inferred_seed(db)
    for status in (
        "mismatch",
        "consistent",
        "argument_conversion",
        "source_divergence",
        "foreign_source",
    ):
        for direction in ("all", "extra"):
            criteria = EntryFilter(
                version=VERSION,
                quality=QualityFilter(status=status, direction=direction),
            )
            flagged = _page_ids(db, criteria, flags=True)
            assert flagged == _page_ids(db, criteria, flags=False), (status, direction)
            if direction == "all":
                assert flagged, status  # 每個狀態都有符合的列，比對才有意義


def test_manual_save_gate_needs_both_sources_and_resets_when_one_changes(db):
    from dataclasses import replace
    from types import SimpleNamespace

    from app.views.moddb.entry_writes import needs_format_ack

    _inferred_seed(db)
    rows = _kubejs_rows(db)
    panel = SimpleNamespace(_format_ack=None)
    # 只有一個依據指出問題（外語原文本身沒有參數）：不要求確認
    assert needs_format_ack(panel, rows["k.inferred"], "已拒絕檔案") is None
    assert needs_format_ack(panel, rows["k.inferred"], "已拒絕 %s 個檔案") is None

    entry = rows["k.shared"]
    text = "已拒絕檔案"  # 兩個依據都指出少了參數
    assert needs_format_ack(panel, entry, text)
    # 兩次點擊之間英文對照改變：先前的確認不沿用
    changed = replace(entry, check_source="Rejected %d of %d files")
    assert needs_format_ack(panel, changed, text)
    assert needs_format_ack(panel, changed, text) is None


def test_source_pair_only_shares_the_same_concrete_issue():
    from translation_tool.translation_db.quality import compare_source_pair

    # 兩邊各少了不同的色碼：類別相同但不是同一個問題，不能算譯文的共同錯誤
    pair = compare_source_pair("§a綠 §b藍", "§a Green §c Red", "§a綠 藍", kind="lang")
    assert not pair.shared
    assert pair.stored_only and pair.checked_only
    assert pair.statuses() == {"consistent", "source_divergence"}

    # 兩邊都少了同一個色碼：共同錯誤
    pair = compare_source_pair("§a綠", "§a Green", "綠", kind="lang")
    assert list(pair.shared.values()) == ["少了 1 個「§a」"]
    assert not pair.diverges
    assert pair.statuses() == {"mismatch"}


def test_readonly_database_without_source_locales_uses_stored_sources(tmp_path):
    """唯讀開啟、還沒有來源語系欄位的舊資料庫：不查推定英文，查詢不因缺欄位失敗。"""
    import sqlite3

    from translation_tool.translation_db.models import EntryFilter, QualityFilter

    path = tmp_path / "old-origin.db"
    db = TranslationDB(path)
    _inferred_seed(db)
    db.close()
    with sqlite3.connect(path) as conn:
        for (trigger,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND sql LIKE '%source_locale%'"
        ).fetchall():
            conn.execute(f"DROP TRIGGER {trigger}")
        conn.execute("DROP INDEX IF EXISTS idx_entry_origin_locale")
        conn.execute("ALTER TABLE entry_origin DROP COLUMN source_locale")
        # 舊版旗標：唯讀開啟不重算，改逐列判斷
        conn.execute("UPDATE meta SET value='19' WHERE key='quality_schema_version'")

    old = TranslationDB(path, readonly=True)
    try:
        assert old.has_source_locale is False
        rows = {
            row.key: row
            for row in old.list_entries(VERSION, limit=50)[0]
            if row.kind == KIND_KUBEJS_LANG
        }
        assert rows["k.inferred"].check_source is None
        assert rows["k.inferred"].source_status == "assumed"
        assert old.get_entry(rows["k.shared"].id) is not None
        for status in (
            "mismatch",
            "consistent",
            "argument_conversion",
            "source_divergence",
            "foreign_source",
        ):
            criteria = EntryFilter(
                version=VERSION, quality=QualityFilter(status=status)
            )
            old.list_entries(criteria=criteria, limit=50)
        assert not [
            row
            for row in old.list_entries(
                criteria=EntryFilter(
                    version=VERSION, quality=QualityFilter(status="foreign_source")
                ),
                limit=50,
            )[0]
        ]
        # 無法確認語系：自動修復不處理依語系選擇原文的條目
        assert all(
            entry.kind != KIND_KUBEJS_LANG
            for entry in old.iter_repairable_translation_entries(VERSION)
        )
    finally:
        old.close()


def test_source_pair_advisories_are_matched_by_their_concrete_note():
    from translation_tool.translation_db.quality import compare_source_pair

    # 兩邊都是「引用次數變動」，但一邊是參數 1、一邊是參數 2：不是共同提示
    pair = compare_source_pair("%1$s %1$s %2$s", "%1$s %2$s %2$s", "%1$s %2$s")
    assert not pair.shared_advisories
    assert pair.stored_only_advisories and pair.checked_only_advisories
    assert pair.statuses() == {"consistent", "source_divergence"}

    # 同一個參數的同一項變動：共同提示
    pair = compare_source_pair("%1$s %1$s", "%1$s %1$s", "%1$s")
    assert pair.shared_advisories == {"argument_count"}
    assert not pair.diverges


def test_editor_notes_label_which_source_reported_a_one_sided_item():
    from types import SimpleNamespace

    from app.views.moddb.format_issue_rendering import (
        editor_hint_notes,
        entry_source_pair,
    )
    from translation_tool.core.format_diagnostics import analyze_format_diagnostics

    entry = SimpleNamespace(
        en_us="Rejeitados %1$s em %2$s",
        check_source="Rejected %2$s in %1$s",
        kind=KIND_KUBEJS_LANG,
    )
    text = "%1$s %2$s"
    result = analyze_format_diagnostics(entry.en_us, text, kind=entry.kind)
    notes = editor_hint_notes(result, entry_source_pair(entry, text))
    assert len(notes) == 1
    assert notes[0].startswith("僅推定英文原文")
    assert "參數引用順序" in notes[0]
    assert not any("特殊字元" in note for note in notes)

    entry.check_source = None  # 沒有推定英文：與既有提示相同
    assert entry_source_pair(entry, text) is None


@pytest.mark.parametrize(
    ("stored", "checked", "text", "shared"),
    [
        # 等價寫法：%s 與 %1$s 是同一個參數，兩邊都漏掉就是共同問題
        ("%s", "%1$s", "No argument", ["少了參數 1"]),
        ("%s %s", "%1$s %2$s", "%1$s", ["少了參數 2"]),
        # 譯文完全沒有參數 2：兩個原文的格式描述不同仍是同一個缺漏
        ("%1$s %2$s", "%1$s %2$d", "%1$s", ["少了參數 2"]),
        ("%1$s %2$s %2$s", "%1$s %2$d", "%1$s", ["少了參數 2"]),
        # 譯文仍以 %s 引用參數 2：只有英文的 %d 這個描述缺少，是單邊差異（見下一個測試）
        # 字面 %% 照常以 token 比對
        ("%s 100%%", "%1$s 100%%", "100", ["少了 1 個「%%」", "少了參數 1"]),
    ],
)
def test_source_pair_matches_printf_arguments_by_parsed_index(
    stored, checked, text, shared
):
    from translation_tool.translation_db.quality import compare_source_pair

    pair = compare_source_pair(stored, checked, text, kind=KIND_KUBEJS_LANG)
    assert sorted(pair.shared.values()) == sorted(shared)
    assert not pair.diverges


def test_source_pair_shares_the_common_part_of_a_conversion_advisory():
    from translation_tool.translation_db.quality import compare_source_pair

    # 兩邊都指出參數 1 的 %d → %s；參數 2 只有外語原文是 %d
    pair = compare_source_pair("%1$d %2$d", "%1$d %2$s", "%1$s %2$s")
    assert pair.shared_advisories == {"argument_conversion"}
    assert list(pair.stored_only_advisories.values()) == ["參數 2 的格式由 %d 改為 %s"]
    assert pair.statuses() == {"consistent", "argument_conversion", "source_divergence"}


def test_source_pair_keeps_format_differences_of_a_used_argument_per_source():
    from translation_tool.translation_db.quality import compare_source_pair

    # 譯文以 %s 引用參數 2：外語原文相同、英文是 %,d，只有英文指出格式不同
    pair = compare_source_pair("%1$s %2$s", "%1$s %2$,d", "%1$s %2$s")
    assert not pair.shared
    assert pair.checked_only and not pair.stored_only


def test_repair_sync_skips_other_versions_whose_source_is_not_trusted(db):
    db.ingest(VERSION, _kubejs("k.sync", "Reset %s", "reset", locale="en_us"))
    db.ingest("1.20.1", _kubejs("k.sync", "Reset %s", "reset", locale="pt_br"))
    entry = next(
        entry
        for entry, _nl, _mixed in db.iter_repairable_translation_entries(VERSION)
        if entry.key == "k.sync"
    )
    result = db.replace_translation_quality_mismatch(
        entry.entry_id,
        entry.source_id,
        entry.current_ai_translation,
        "reset %s",
        expected_version=entry.mc_version,
        expected_kind=entry.kind,
        expected_mod_id=entry.mod_id,
        expected_key=entry.key,
        expected_en_us=entry.en_us,
        expected_revision=entry.revision,
        sync_other_versions=True,
    )
    assert (result.status, result.synced_other_versions) == ("updated", 0)
    other = db.list_entries("1.20.1", limit=10)[0]
    assert [row.zh_tw for row in other if row.key == "k.sync"] == ["reset"]


@pytest.mark.parametrize("blank", [" ", "　", " \t", " "])
def test_english_sibling_made_of_whitespace_is_not_a_check_source(db, blank):
    db.ingest(
        VERSION,
        [_lang("k.blank", blank), *_kubejs("k.blank", "Sem %s", "沒有")],
    )
    assert db._q(
        "SELECT en_us FROM entry WHERE kind=? AND key=?", (KIND_LANG, "k.blank")
    ) == [(blank,)]
    assert _states(db)["k.blank"][0] == "foreign"


def test_source_pair_splits_a_shared_issue_by_count():
    from translation_tool.translation_db.quality import compare_source_pair

    # 外語原文少了 2 個 §a、推定英文少了 1 個：共同 1 個，外語原文單邊 1 個
    pair = compare_source_pair("§a§a", "§a", "text", kind=KIND_KUBEJS_LANG)
    assert list(pair.shared.values()) == ["少了 1 個「§a」"]
    assert list(pair.stored_only.values()) == ["少了 1 個「§a」"]
    assert not pair.checked_only
    assert pair.statuses() == {"mismatch", "source_divergence"}
