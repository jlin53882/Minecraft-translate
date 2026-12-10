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
