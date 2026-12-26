"""已審核完整句重用：短字串依鍵比對、譯文保留原樣的前後空白。"""

from __future__ import annotations

import pytest

from translation_tool.core import lm_translator_main as main
from translation_tool.core.lm_moddb_context import attach_reviewed_glossary
from translation_tool.core.official_locale import (
    reviewed_translation_for_item,
    terminology_issues,
    terminology_terms_for_item,
)
from translation_tool.translation_db import KIND_LANG, TranslationDB, WriteBackItem

VERSION = "1.21.1"
MOD = "foo"


@pytest.fixture
def db(tmp_path):
    database = TranslationDB(tmp_path / "short.db")
    yield database
    database.close()


def _add(db, key, en, zh, *, reviewed=True, mod=MOD, version=VERSION):
    db.write_back(
        version,
        [WriteBackItem(KIND_LANG, mod, key, en, zh)],
        fill_other_versions=False,
    )
    if reviewed:
        row = next(
            entry
            for entry in db.list_entries(version, limit=500)[0]
            if entry.key == key and entry.mod_id == mod
        )
        db.review_manual(row.id, expected_zh_tw=row.zh_tw, actor="tester")


def _item(key, source):
    return {
        "path": key,
        "source_text": source,
        "text": source,
        "_kind": KIND_LANG,
        "_mod_id": MOD,
        "_expected_version": VERSION,
        "cache_type": "lang",
    }


def _attach(db, items):
    attach_reviewed_glossary(
        items,
        mc_version=VERSION,
        reviewed_glossary_loader=db.reviewed_lang_glossary,
        reviewed_exact_loader=db.reviewed_exact_glossary,
    )


def _glossary(key, en, zh):
    return {"key": key, "en_us": en, "zh_tw": zh}


# --- P2-3：短字串不跨鍵沿用 -------------------------------------------------


def test_short_source_is_not_reused_from_another_key(db):
    _add(db, "gui.duration.min", "min", "分鐘")
    items = [_item("gui.limit.min", "min")]
    _attach(db, items)

    assert reviewed_translation_for_item(items[0]) is None


def test_short_source_is_reused_for_the_same_key(db):
    _add(db, "gui.duration.min", "min", "分鐘")
    items = [_item("gui.duration.min", "min")]
    _attach(db, items)

    assert reviewed_translation_for_item(items[0]) == "分鐘"


def test_two_keys_with_different_reviewed_targets_each_keep_their_own(db):
    """不同鍵各自的譯法不是同一原文的衝突，各自命中自己的鍵。"""
    _add(db, "gui.duration.min", "min", "分鐘")
    _add(db, "gui.limit.min", "min", "最小值")
    items = [_item("gui.duration.min", "min"), _item("gui.limit.min", "min")]
    _attach(db, items)

    assert [reviewed_translation_for_item(item) for item in items] == [
        "分鐘",
        "最小值",
    ]


def test_reverse_direction_is_not_reused_either(db):
    _add(db, "gui.limit.min", "min", "最小值")
    items = [_item("gui.duration.min", "min")]
    _attach(db, items)

    assert reviewed_translation_for_item(items[0]) is None


def test_short_source_without_item_key_is_not_reused():
    item = {"_kind": KIND_LANG, "source_text": "min", "text": "min"}
    item["_reviewed_exact_glossary"] = [_glossary("gui.duration.min", "min", "分鐘")]

    assert reviewed_translation_for_item(item) is None


def test_short_candidate_without_key_is_not_reused():
    item = _item("gui.duration.min", "min")
    item["_reviewed_exact_glossary"] = [{"en_us": "min", "zh_tw": "分鐘"}]

    assert reviewed_translation_for_item(item) is None


def test_same_key_conflicting_targets_are_not_reused_in_any_order():
    entries = [
        _glossary("gui.duration.min", "min", "分鐘"),
        _glossary("gui.duration.min", "min", "分"),
    ]
    for ordered in (entries, entries[::-1]):
        item = _item("gui.duration.min", "min")
        item["_reviewed_exact_glossary"] = list(ordered)
        assert reviewed_translation_for_item(item) is None


def test_other_version_or_module_short_source_is_not_reused(db):
    _add(db, "gui.limit.min", "min", "最小值", version="1.20.1")
    _add(db, "gui.limit.min", "min", "最小", mod="bar")
    items = [_item("gui.limit.min", "min")]
    _attach(db, items)

    assert reviewed_translation_for_item(items[0]) is None


def test_long_sentence_still_reused_across_keys(db):
    text = "The pressure chamber processes air."
    _add(db, "block.pressure", text, "壓力室會處理空氣。")
    items = [_item("tooltip.pressure", text)]
    _attach(db, items)

    assert reviewed_translation_for_item(items[0]) == "壓力室會處理空氣。"


def test_other_key_short_term_is_not_a_required_term(db):
    """另一個鍵的「min → 分鐘」不能變成這個鍵必須使用的術語。"""
    _add(db, "gui.duration.min", "min", "分鐘")
    items = [_item("gui.limit.min", "min")]
    _attach(db, items)

    assert ("min", "分鐘") not in terminology_terms_for_item(
        items[0], include_official=False
    )
    assert terminology_issues(items[0], "最小值", include_official=False) == []


def test_same_key_short_term_is_still_a_term(db):
    _add(db, "gui.duration.min", "min", "分鐘")
    items = [_item("gui.duration.min", "min")]
    _attach(db, items)

    assert ("min", "分鐘") in terminology_terms_for_item(
        items[0], include_official=False
    )


def test_translation_entry_sends_other_key_short_source_to_ai(db, monkeypatch):
    """資料庫 → context 注入 → 翻譯入口：另一鍵的譯文不跳過模型，模型收到這個鍵。"""
    _add(db, "gui.duration.min", "min", "分鐘")
    items = [_item("gui.duration.min", "min"), _item("gui.limit.min", "min")]
    _attach(db, items)
    sent: list[dict] = []

    def fake_execute(batch, _total, _dry_run, **_kwargs):
        sent.extend(batch)
        return [{**item, "text": "最小值"} for item in batch], "OK"

    monkeypatch.setattr(main, "_execute_translation", fake_execute)
    monkeypatch.setattr(main, "get_translation_provider", lambda: "gemini")
    monkeypatch.setattr(main, "get_api_key_count", lambda: 1)

    result, _status = main.translate_batch_smart(items, 2)

    assert [item["path"] for item in sent] == ["gui.limit.min"]
    assert result[0]["text"] == "分鐘" and result[0]["_reviewed_exact"] is True
    assert result[1]["text"] == "最小值"
    assert not result[1].get("_reviewed_exact")


# --- P2-4：已審核譯文原樣回傳 -----------------------------------------------


def test_reviewed_padded_fragment_is_returned_verbatim(db):
    _add(db, "gui.m.joiner", " and ", " 與 ")
    items = [_item("gui.m.joiner", " and ")]
    _attach(db, items)

    assert reviewed_translation_for_item(items[0]) == " 與 "


def test_reviewed_unpadded_decision_is_respected():
    item = _item("gui.m.joiner", " and ")
    item["_reviewed_exact_glossary"] = [_glossary("gui.m.joiner", " and ", "與")]

    assert reviewed_translation_for_item(item) == "與"


@pytest.mark.parametrize("target", [" 到", "由 ", " 與 ", "　與 "])
def test_one_side_and_unicode_padding_is_kept(target):
    item = _item("gui.m.x", " and ")
    item["_reviewed_exact_glossary"] = [_glossary("gui.m.x", " and ", target)]

    assert reviewed_translation_for_item(item) == target


def test_whitespace_only_target_is_rejected():
    item = _item("gui.m.x", " and ")
    item["_reviewed_exact_glossary"] = [_glossary("gui.m.x", " and ", "  ")]

    assert reviewed_translation_for_item(item) is None


def test_padded_conflict_is_not_resolved_by_candidate_order():
    entries = [
        _glossary("gui.m.x", " and ", " 與 "),
        _glossary("gui.m.x", " and ", "與"),
    ]
    for ordered in (entries, entries[::-1]):
        item = _item("gui.m.x", " and ")
        item["_reviewed_exact_glossary"] = list(ordered)
        assert reviewed_translation_for_item(item) is None


def test_long_padded_fragment_keeps_reviewed_padding(db):
    _add(db, "gui.m.nand", " nand ", " 反及 ")
    items = [_item("gui.m.nand", " nand ")]
    _attach(db, items)

    assert reviewed_translation_for_item(items[0]) == " 反及 "


def test_unpadded_long_sentence_keeps_trimmed_output_for_whitespace_variants():
    """原文沒有前後空白時，只差前後空白的已審核譯法仍視為同一個（既有行為）。"""
    text = "The pressure chamber processes air."
    item = _item("a", text)
    item["_reviewed_exact_glossary"] = [
        _glossary("a", text, "壓力室會處理空氣。 "),
        _glossary("b", text, "壓力室會處理空氣。"),
    ]

    assert reviewed_translation_for_item(item) == "壓力室會處理空氣。"


def test_repository_keeps_distinct_raw_targets(db):
    """資料庫層不先以修剪後的譯文折疊，讓入口看得到空白不同的候選。"""
    _add(db, "gui.a.joiner", " and ", " 與 ")
    _add(db, "gui.b.joiner", " and ", "與")

    rows = db.reviewed_exact_glossary(MOD, VERSION, KIND_LANG, (" and ",))

    assert sorted(row["zh_tw"] for row in rows) == [" 與 ", "與"]


def test_reviewed_exact_hit_does_not_change_stored_review(db, monkeypatch):
    _add(db, "gui.m.joiner", " and ", " 與 ")
    before = [
        (row.zh_tw, row.review_status) for row in db.list_entries(VERSION, limit=50)[0]
    ]
    items = [_item("gui.m.joiner", " and ")]
    _attach(db, items)
    monkeypatch.setattr(
        main,
        "_execute_translation",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不應呼叫模型")),
    )

    result, _status = main.translate_batch_smart(items, 1)

    assert result[0]["text"] == " 與 "
    after = [
        (row.zh_tw, row.review_status) for row in db.list_entries(VERSION, limit=50)[0]
    ]
    assert after == before


def test_mixed_source_spellings_do_not_hide_a_padding_conflict(db):
    """同批查詢 `nand` 與 ` nand `：不同原文寫法的相同譯文不能把衝突去重掉。"""
    _add(db, "item.a.nand", "nand", "與")
    _add(db, "item.b.nand", " nand ", "與")
    _add(db, "item.c.nand", " nand ", " 與 ")
    items = [_item("item.x.nand", " nand "), _item("item.y.nand", "nand")]
    _attach(db, items)

    assert reviewed_translation_for_item(items[0]) is None
    assert reviewed_translation_for_item(items[1]) == "與"


def test_padded_long_sentence_and_other_kinds_keep_strict_quality(db):
    """只有語言檔拼句片段放寬前後空白提示；一般長句與其他種類維持只採格式一致的譯文。"""
    from translation_tool.translation_db import KIND_GUIDE

    text = " A long padded sentence "
    _add(db, "tooltip.long", text, " 一段很長的句子 ")
    items = [_item("tooltip.other", text)]
    _attach(db, items)
    assert reviewed_translation_for_item(items[0]) is None

    db.write_back(
        VERSION,
        [WriteBackItem(KIND_GUIDE, MOD, "guide#1", text, " 指南句子 ")],
        fill_other_versions=False,
    )
    row = next(r for r in db.list_entries(VERSION, limit=500)[0] if r.key == "guide#1")
    db.review_manual(row.id, expected_zh_tw=row.zh_tw, actor="tester")
    assert db.reviewed_exact_glossary(MOD, VERSION, KIND_GUIDE, (text,)) == []
