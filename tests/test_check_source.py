"""格式檢查的比對原文（``check_source``）：來源狀態、英文對照與自動修復的排除。"""

from __future__ import annotations

from pathlib import Path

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
    # 外語原文沒有參數、推定英文有 %d：沒有共同問題但兩邊結果不同，不宣稱一致
    assert inferred.quality_state == "source_divergence"
    assert inferred.quality_issues == ()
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

    # 譯文用了推定英文的第二個色碼：外語原文指出 §b→§c 的差異，只是來源間差異
    pair = compare_source_pair("§a綠 §b藍", "§a Green §c Red", "§a綠 §c藍", kind="lang")
    assert not pair.shared
    assert pair.stored_only and not pair.checked_only
    assert pair.statuses() == {"source_divergence"}

    # 同是 § 格式碼但一邊是粗體、一邊是顏色：不是同一種結構，不能算共同缺漏
    pair = compare_source_pair("§lEnergia", "§aEnergy", "能量", kind="lang")
    assert not pair.shared
    assert pair.stored_only and pair.checked_only
    assert pair.statuses() == {"source_divergence"}

    # 兩邊都少了同一個色碼：共同錯誤
    pair = compare_source_pair("§a綠", "§a Green", "綠", kind="lang")
    assert list(pair.shared.values()) == ["少了 1 個「§a」"]
    assert not pair.diverges
    assert pair.statuses() == {"mismatch"}


def _database_without_source_locales(tmp_path, seed=None):
    """還沒有 ``entry_origin.source_locale`` 欄位的舊資料庫（旗標也是舊版）。"""
    import sqlite3

    path = tmp_path / "old-origin.db"
    db = TranslationDB(path)
    (seed or _inferred_seed)(db)
    db.close()
    with sqlite3.connect(path) as conn:
        for (trigger,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND sql LIKE '%source_locale%'"
        ).fetchall():
            conn.execute(f"DROP TRIGGER {trigger}")
        conn.execute("DROP INDEX IF EXISTS idx_entry_origin_locale")
        conn.execute("ALTER TABLE entry_origin DROP COLUMN source_locale")
        conn.execute("UPDATE meta SET value='15' WHERE key='schema_version'")
        # 舊版旗標：唯讀開啟不重算，改逐列判斷
        conn.execute("UPDATE meta SET value='19' WHERE key='quality_schema_version'")
    return path


def test_readonly_database_without_source_locales_uses_stored_sources(tmp_path):
    """唯讀開啟、還沒有來源語系欄位的舊資料庫：不查推定英文，查詢不因缺欄位失敗。"""
    from translation_tool.translation_db.models import EntryFilter, QualityFilter

    path = _database_without_source_locales(tmp_path)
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
    assert pair.statuses() == {"source_divergence"}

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
    assert len(notes) == 2
    assert notes[0].startswith("未發現兩份原文共同指出的問題")  # 不宣稱一致
    assert notes[1].startswith("僅推定英文原文")
    assert "參數引用順序" in notes[1]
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
    assert pair.statuses() == {"argument_conversion", "source_divergence"}


def test_source_pair_keeps_format_differences_of_a_used_argument_per_source():
    from translation_tool.translation_db.quality import compare_source_pair

    # 譯文以 %s 引用參數 2：外語原文相同、英文是 %,d，只有英文指出格式不同
    pair = compare_source_pair("%1$s %2$s", "%1$s %2$,d", "%1$s %2$s")
    assert not pair.shared
    assert pair.checked_only and not pair.stored_only


@pytest.mark.parametrize(
    ("action", "synced", "other_text"),
    [
        # 自動修復：外語來源的其他版本不寫入
        ("quality_repair", 0, "reset"),
        # 人工確認後套用：使用者確認的是這段原文的譯文，同內容的其他版本照常同步
        ("quality_repair_review", 1, "reset %s"),
    ],
)
def test_repair_sync_skips_other_versions_whose_source_is_not_trusted(
    db, action, synced, other_text
):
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
        action=action,
    )
    assert (result.status, result.synced_other_versions) == ("updated", synced)
    other = db.list_entries("1.20.1", limit=10)[0]
    assert [row.zh_tw for row in other if row.key == "k.sync"] == [other_text]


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


# ------------------------------------------------------------------ 共同結構缺漏


@pytest.mark.parametrize(
    ("stored", "checked", "text", "shared", "statuses"),
    [
        # 兩份原文色碼不同、譯文完全沒有色碼：共同缺漏（不推定哪一個色碼正確）
        (
            "§bEnergia: %s",
            "§aEnergy: %s",
            "能量：%s",
            ["少了 1 個「§」色碼（兩份原文的色碼不同：外語原文 §b，推定英文 §a）"],
            {"mismatch"},
        ),
        # & 方言同樣適用
        (
            "&bEnergia: %s",
            "&aEnergy: %s",
            "能量：%s",
            ["少了 1 個「&」色碼（兩份原文的色碼不同：外語原文 &b，推定英文 &a）"],
            {"mismatch"},
        ),
        # 保留其中一份原文的色碼：只是來源間差異
        ("§bEnergia: %s", "§aEnergy: %s", "§a能量：%s", [], {"source_divergence"}),
        ("&bEnergia: %s", "&aEnergy: %s", "&b能量：%s", [], {"source_divergence"}),
        # 第三種色碼：沿用既有規則（兩邊都指出多了 §c），不另外算缺漏
        (
            "§bEnergia: %s",
            "§aEnergy: %s",
            "§c能量：%s",
            ["多了 1 個「§c」"],
            {"mismatch", "source_divergence"},
        ),
        # 多個色碼、部分缺漏：兩邊都要求 2 個色碼、譯文只有 1 個
        (
            "§bA §eB",
            "§aA §eB",
            "§eC",
            ["少了 1 個「§」色碼（兩份原文的色碼不同：外語原文 §b，推定英文 §a）"],
            {"mismatch"},
        ),
        (
            "§a%s §b%s",
            "§c%s §d%s",
            "%s %s",
            [
                "少了 2 個「§」色碼（兩份原文的色碼不同：外語原文 §a、§b，推定英文 §c、§d）"
            ],
            {"mismatch"},
        ),
        # 粗體、重設等格式碼保留，只缺色碼
        (
            "§b§lEnergia§r %s",
            "§a§lEnergy§r %s",
            "§l能量§r %s",
            ["少了 1 個「§」色碼（兩份原文的色碼不同：外語原文 §b，推定英文 §a）"],
            {"mismatch"},
        ),
        # 同一個色碼兩邊都缺：維持具體問題，不重複列出結構缺漏
        ("§aGrün", "§aGreen", "綠", ["少了 1 個「§a」"], {"mismatch"}),
        # 一邊是粗體、一邊是色碼：不是同一種結構
        ("§lEnergia", "§aEnergy", "能量", [], {"source_divergence"}),
        # 色碼位置不同：只比數量，譯文色碼數量足夠就不算缺漏
        ("§aGrün und Blau", "Green and §bBlue", "§a綠和藍", [], {"source_divergence"}),
        # 譯文兩個色碼都有（只是兩份原文各一個）：沒有缺漏
        ("§aX", "§bY", "§b§aZ", [], {"source_divergence"}),
    ],
)
def test_source_pair_reports_a_color_code_both_sources_require(
    stored, checked, text, shared, statuses
):
    from translation_tool.translation_db.quality import compare_source_pair

    pair = compare_source_pair(stored, checked, text, kind=KIND_KUBEJS_LANG)
    assert sorted(pair.shared.values()) == sorted(shared)
    assert pair.statuses() == statuses
    # 計入結構缺漏的「少了」項目不再重複列為單邊差異
    if any("色碼" in message for message in pair.shared.values()):
        assert not [
            key
            for key in (*pair.stored_only, *pair.checked_only)
            if key[1] == "missing"
        ]


@pytest.mark.parametrize(
    ("stored", "checked", "text", "kind", "statuses"),
    [
        # 既有提示政策在雙原文比對下不變：%d→%s、新增字面 %%、合法換序、引用次數
        ("Wert %d", "Value %d", "數值 %s", None, {"consistent", "argument_conversion"}),
        (
            "Wert %s",
            "Value %s",
            "數值 %s 100%%",
            None,
            {"consistent", "literal_percent"},
        ),
        (
            "%1$s von %2$s",
            "%1$s of %2$s",
            "%2$s 的 %1$s",
            None,
            {"consistent", "argument_order"},
        ),
        ("%1$s %1$s", "%1$s %1$s", "%1$s", None, {"consistent", "argument_count"}),
        # 參數編號與格式描述不同：仍以解析後的參數對照
        ("%1$s %2$s", "%1$s %2$d", "%1$s", None, {"mismatch"}),
        # 段落換行可重排（指南類）
        ("Hallo\nWelt", "Hello\nworld", "你好世界", "patchouli", {"consistent"}),
    ],
)
def test_source_pair_keeps_the_existing_relaxed_policies(
    stored, checked, text, kind, statuses
):
    from translation_tool.translation_db.quality import compare_source_pair

    pair = compare_source_pair(stored, checked, text, kind=kind or KIND_KUBEJS_LANG)
    assert pair.statuses() == statuses


def test_source_pair_keeps_relaxed_resets_of_ftb_quests():
    from tests.test_minecraft_format import CASES, FTB
    from translation_tool.translation_db.quality import compare_source_pair

    source, translated = CASES["B"]
    pair = compare_source_pair(source, source, translated, kind=FTB)
    assert pair.statuses() == {"consistent"}


def test_source_pair_keeps_the_count_difference_of_a_structural_note():
    from translation_tool.translation_db.quality import compare_source_pair

    # 兩邊都指出 /give 少了欄位，但數量不同（1 與 2）；/time 也是：差額是來源間差異
    pair = compare_source_pair(
        "/give <recipient>\n/time <duration>",
        "/give <recipient> <duration>\n/time",
        "/give\n/time <recipient> <duration>",
        kind=KIND_KUBEJS_LANG,
    )
    assert len(pair.shared) == 2
    assert pair.diverges
    assert pair.statuses() == {"mismatch", "source_divergence"}
    assert all(
        "原文 2" in note or "原文 0" in note for note in pair.checked_only.values()
    )


@pytest.mark.parametrize("flags", [True, False])
def test_consistent_filter_and_bulk_review_skip_source_divergence(db, flags):
    """「特殊字元相符」與批次審核只收兩份原文都沒有指出問題的外語條目。"""
    from translation_tool.translation_db.models import EntryFilter, QualityFilter

    _inferred_seed(db)
    db.ingest(
        VERSION,
        [
            _lang("k.clean", "Rejected %d files"),
            *_kubejs("k.clean", "Rejeitados %d arquivos", "已拒絕 %d 個檔案"),
        ],
    )
    rows = {row.key: row.id for row in _kubejs_rows(db).values()}
    consistent = _page_ids(
        db,
        EntryFilter(version=VERSION, quality=QualityFilter(status="consistent")),
        flags=flags,
    )
    assert rows["k.clean"] in consistent
    assert rows["k.inferred"] not in consistent  # 只有來源間差異：不宣稱一致

    if not flags:
        return
    plan = db.preview_bulk_review(VERSION, None, quality_pass_only=True)
    planned = {candidate.entry_id for candidate in plan.candidates}
    assert rows["k.clean"] in planned
    assert rows["k.inferred"] not in planned


def _file_state(path):
    """資料庫檔案內容與日誌內容。唯讀讀取 WAL 資料庫時 SQLite 會建立空的 -wal 與共用記憶體
    索引 -shm，那不是寫入；-wal 有內容或出現 -journal 才代表有交易寫入。"""
    import hashlib

    wal = Path(f"{path}-wal")
    return (
        hashlib.sha256(path.read_bytes()).hexdigest(),
        wal.stat().st_size if wal.exists() else 0,
        Path(f"{path}-journal").exists(),
    )


def test_readonly_old_database_reads_entry_details_as_unknown_locale(tmp_path):
    """舊資料庫唯讀開啟：條目詳情可讀、來源語系顯示為不明，資料庫檔案不變。"""
    path = _database_without_source_locales(tmp_path, _repair_seed)
    before = _file_state(path)
    old = TranslationDB(path, readonly=True)
    try:
        assert old.has_source_locale is False
        rows = {row.key: row for row in old.list_entries(VERSION, limit=50)[0]}
        detail = old.entry_detail(rows["k.foreign"].id)
        assert detail is not None
        assert detail.entry.key == "k.foreign"
        assert detail.source_locale is None  # 不從 selector 推測，也不當成英文
        assert [origin.source_locale for origin in detail.origins] == [None]
        assert detail.origins[0].selector == "lang:pt_br:k.foreign"
        assert old.entry_detail(rows["k.english"].id).source_locale is None
        assert old.source_locales_for_entries([rows["k.jar"].id]) == {
            rows["k.jar"].id: None
        }
        # 不可信來源的自動修復限制不放寬：唯讀舊資料庫的 KubeJS 條目一律不進修復
        preview = moddb_retranslate_service.preview_same_source_ai_retranslation(
            old, _options(), mode="quality_mismatch"
        )
        assert preview.total_candidates == 1  # 只有 jar 的 lang 條目
    finally:
        old.close()
    assert _file_state(path) == before


def test_new_database_entry_details_keep_the_source_locale(tmp_path):
    path = tmp_path / "new.db"
    db = TranslationDB(path)
    _repair_seed(db)
    rows = {row.key: row for row in db.list_entries(VERSION, limit=50)[0]}
    assert db.entry_detail(rows["k.foreign"].id).source_locale == "pt_br"
    db.close()
    before = _file_state(path)
    readonly = TranslationDB(path, readonly=True)
    try:
        assert readonly.has_source_locale is True
        detail = readonly.entry_detail(rows["k.foreign"].id)
        assert detail.source_locale == "pt_br"
        assert detail.origins[0].source_locale == "pt_br"
    finally:
        readonly.close()
    assert _file_state(path) == before


def test_writable_open_still_migrates_the_source_locale_column(tmp_path):
    import sqlite3

    path = _database_without_source_locales(tmp_path, _repair_seed)
    with sqlite3.connect(path) as conn:
        # 欄位由 v16 遷移加入：模擬尚未執行該遷移的版本
        conn.execute("UPDATE meta SET value='15' WHERE key='schema_version'")
    db = TranslationDB(path)
    try:
        assert db.has_source_locale is True
        rows = {row.key: row for row in db.list_entries(VERSION, limit=50)[0]}
        assert db.entry_detail(rows["k.foreign"].id) is not None
    finally:
        db.close()
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(entry_origin)")}
        temp = conn.execute("SELECT name FROM sqlite_temp_master").fetchall()
    assert "source_locale" in columns  # 實際欄位，不是暫存檢視
    assert temp == []


def test_source_pair_treats_upper_and_lower_case_color_codes_as_one_structure():
    from translation_tool.translation_db.quality import compare_source_pair

    # 大小寫寫法不同的同一個色碼：兩份原文都要求一個色碼、譯文沒有，仍是共同缺漏
    pair = compare_source_pair("§AGrün", "§aGreen", "綠", kind=KIND_KUBEJS_LANG)
    assert pair.statuses() == {"mismatch"}
    assert [key[2] for key in pair.shared] == ["§色碼"]
    # 譯文保留其中一種寫法：不算缺漏
    pair = compare_source_pair("§AGrün", "§aGreen", "§a綠", kind=KIND_KUBEJS_LANG)
    assert "mismatch" not in pair.statuses()


def _shown_texts(control) -> list[str]:
    """面板目前畫出的文字（含標示用的 spans）。"""
    found: list[str] = []
    stack = [control]
    while stack:
        item = stack.pop()
        if isinstance(item, (list, tuple)):
            stack.extend(item)
            continue
        value = getattr(item, "value", None)
        if isinstance(value, str):
            found.append(value)
        spans = getattr(item, "spans", None)
        if spans:
            found.append("".join(span.text or "" for span in spans))
        stack.extend(
            child
            for name in ("content", "controls")
            if (child := getattr(item, name, None)) is not None
        )
    return found


def test_format_review_panel_uses_both_sources():
    """外語原文多一個格式碼、推定英文沒有：面板不可再說譯文少了它，並列出推定英文。"""
    from types import SimpleNamespace

    from app.views.moddb.format_diff_review import FormatDiffReview

    entry = SimpleNamespace(
        en_us="§lEnergia %s", check_source="Energy %s", kind=KIND_KUBEJS_LANG
    )
    review = FormatDiffReview(context_label="測試")
    review.render(entry.en_us, "能量 %s", kind=entry.kind, entry=entry)
    texts = _shown_texts(review.control)
    assert "Energy %s" in texts
    assert "兩份原文的比對結果不同" in texts
    assert not any("請補回" in text for text in texts)

    review.render(entry.en_us, "能量", kind=entry.kind, entry=entry)
    assert "與兩份原文都不一致" in _shown_texts(review.control)

    entry.check_source = None  # 沒有推定英文：維持單一原文的比對表
    review.render(entry.en_us, "能量 %s", kind=entry.kind, entry=entry)
    texts = _shown_texts(review.control)
    assert "Energy %s" not in texts
    assert any("請補回" in text for text in texts)


def _pair_review(stored: str, checked: str, text: str):
    from types import SimpleNamespace

    from app.views.moddb.format_diff_review import FormatDiffReview

    entry = SimpleNamespace(en_us=stored, check_source=checked, kind=KIND_KUBEJS_LANG)
    review = FormatDiffReview(context_label="測試")
    review.render(stored, text, kind=entry.kind, entry=entry)
    return review


def test_shared_argument_is_highlighted_when_sources_write_it_differently():
    """外語原文寫 %s、推定英文寫 %1$s：共同缺少的參數仍要標出外語原文裡的位置。"""
    from app.views.moddb.format_diff_review import (
        analyze_format_diagnostics,
        issues_for_keys,
    )
    from translation_tool.translation_db.quality import compare_source_pair

    stored, text = "§aEnergia %s", "§a能量"
    pair = compare_source_pair(stored, "§aEnergy %1$s", text, kind=KIND_KUBEJS_LANG)
    result = analyze_format_diagnostics(stored, text, kind=KIND_KUBEJS_LANG)
    assert [item.identifier for item in issues_for_keys(result, pair.shared)] == ["%s"]
    assert issues_for_keys(result, {}) == []


def test_printf_panel_does_not_call_a_one_sided_difference_a_hard_error():
    review = _pair_review("§aEnergia %s %s", "§aEnergy %s", "§a能量 %s")
    review.printf.row.value = True
    review.printf._toggle()
    texts = _shown_texts(review.printf.box)
    assert any(text.startswith("只和「") for text in texts)
    assert not any("硬錯誤" in text for text in texts)


def test_entry_rows_wait_for_a_running_write(db):
    """另一個執行緒持有寫入鎖時，條目清單不可用同一條連線讀到尚未提交的來源。"""
    import threading

    rows = db._q("SELECT id, kind FROM entry LIMIT 1") or [(1, KIND_KUBEJS_LANG)]
    done = threading.Event()

    def read():
        db._entry_rows([(*rows[0], "", "", "", "a", "b", 0, "", None, 0)])
        done.set()

    with db._lock:
        worker = threading.Thread(target=read, daemon=True)
        worker.start()
        assert not done.wait(0.2)
    assert done.wait(5)
    worker.join()


@pytest.mark.parametrize("quality_pass_only", [True, False])
def test_bulk_review_does_not_sync_versions_whose_format_check_differs(
    db, quality_pass_only
):
    """兩個版本的外語原文與譯文相同，但舊版的推定英文多一個參數：只審核格式一致的條目時不同步。"""
    other = "1.20.1"
    for version, english in ((VERSION, "Rejected %d files"), (other, "Rejected %d %s")):
        items = [
            _lang("k.sync", english),
            *_kubejs("k.sync", "Rejeitados %d arquivos", "已拒絕 %d 個檔案"),
        ]
        db.ingest(version, items)
    plan = db.preview_bulk_review(
        VERSION,
        None,
        kind=KIND_KUBEJS_LANG,
        quality_pass_only=quality_pass_only,
        propagate=True,
    )
    assert len(plan.candidates) == 1
    result = db.execute_bulk_review(plan, actor="測試")
    synced = 0 if quality_pass_only else 1
    assert (result.reviewed, result.synced) == (1, synced)
    assert sum(info[1] for info in plan.sibling_info) == synced
