"""單詞與縮寫依用途分開：同一個字在不同用途是不同的詞，不互相沿用譯文。"""

from __future__ import annotations

import itertools

import pytest

from app.services_impl.moddb_translate_merge import select_merged_rows
from translation_tool.core.lm_format_policy import (
    build_payload_item,
    usage_key,
    with_fragment_edges,
)
from translation_tool.core.lm_moddb_context import attach_reviewed_glossary
from translation_tool.core.official_locale import (
    reviewed_translation_for_item,
    terminology_terms_for_item,
)
from translation_tool.translation_db import (
    KIND_FTB_QUESTS,
    KIND_KUBEJS_LANG,
    KIND_LANG,
    KIND_PATCHOULI,
    ScanItem,
    TranslationDB,
)
from translation_tool.translation_db.same_text_review import SameTextApplyItem
from translation_tool.translation_db.sql_helpers import usage_key_sql

VERSION = "1.21.1"
PACK = "foo@Pack@aaaaaaaaaaaa"
# 合成的同形異義詞：(原文, 用途 A 的鍵, 譯文 A, 用途 B 的鍵, 譯文 B)
HOMOGRAPHS = [
    ("min", "gui.foo.duration.min", "分鐘", "gui.foo.limit.min", "最小值"),
    ("Lead", "item.foo.lead", "鉛", "gui.foo.race.lead", "領先"),
    ("Charge", "gui.foo.battery.charge", "電量", "gui.foo.skill.charge", "衝鋒"),
    ("Power", "tooltip.foo.engine.power", "功率", "enchantment.foo.power", "強力"),
]


@pytest.fixture
def db(tmp_path):
    database = TranslationDB(tmp_path / "usage.db")
    yield database
    database.close()


def _lang(key, en, tw="", mod="foo", kind=KIND_LANG):
    if kind == KIND_LANG:
        return ScanItem(kind, mod, key, en, tw, "", None)
    return ScanItem(
        kind,
        mod,
        key,
        en,
        tw,
        "",
        None,
        "kubejs/assets/foo/lang/en_us.json",
        f"lang:en_us:{key}",
        "h",
        "lang-json",
        "Pack@aaaaaaaaaaaa",
        "en_us",
    )


def _row(db, key, mod="foo"):
    return next(
        r
        for r in db.list_entries(VERSION, limit=None)[0]
        if r.key == key and r.mod_id == mod
    )


def _review(db, key, text, mod="foo"):
    entry_id = _row(db, key, mod).id
    db.save_manual(entry_id, text, propagate=False)
    db.review_manual(entry_id, expected_zh_tw=text, propagate=False)
    return entry_id


def _reused(db, key, en, *, kind=KIND_LANG, mod="foo"):
    item = {
        "path": key,
        "source_text": en,
        "text": en,
        "_kind": kind,
        "_mod_id": mod,
        "_expected_version": VERSION,
        "cache_type": "lang",
        "source_locale": "en_us",
    }
    attach_reviewed_glossary(
        [item],
        mc_version=VERSION,
        reviewed_glossary_loader=db.reviewed_lang_glossary,
        reviewed_exact_loader=db.reviewed_exact_glossary,
    )
    return reviewed_translation_for_item(item), terminology_terms_for_item(item)


@pytest.mark.parametrize(
    ("kind", "text", "key", "expected"),
    [
        (KIND_LANG, "Iron Ingot", "item.foo.iron", ""),
        (KIND_LANG, "Lead", "item.foo.lead", "<object>"),
        (KIND_LANG, "Lead", "block.foo.lead", "<object>"),
        (KIND_LANG, "Lead", "gui.foo.lead", "gui.foo.lead"),
        (KIND_LANG, "Lead", "item", "item"),
        (KIND_LANG, "Tin", "item.foo.tin", "<object>"),
        (KIND_LANG, "Tin", "gui.foo.tin", "gui.foo.tin"),
        (KIND_KUBEJS_LANG, "Power", "enchantment.foo.power", "<enchantment>"),
        (KIND_LANG, "Lead", "object", "object"),
        (KIND_LANG, "Lead", "", None),
        (KIND_PATCHOULI, "Lead", "", ""),
        (KIND_LANG, " \t", "gui.foo.blank", ""),
    ],
)
def test_usage_key(kind, text, key, expected):
    assert usage_key(kind, text, key) == expected


def test_sql_and_python_agree(db):
    kinds = (KIND_LANG, KIND_KUBEJS_LANG, KIND_PATCHOULI, KIND_FTB_QUESTS)
    texts = (
        "o",
        "O",
        " to",
        "min\t",
        "Ice",
        "Lead",
        "\u00a0N\u00a0",
        "a b",
        " \n",
        "Lead\nOre",
        "電量計數器",
    )
    keys = (
        "item.foo.x",
        "block.x",
        "fluid.a",
        "biome.a.b",
        "gui.foo",
        "item",
        ".x",
        "Item.a",
        "items.a",
        "a.snbt|root.title@json:text|id:1",
    )
    sql = f"SELECT {usage_key_sql('?1', '?2', '?3')}"
    for row in itertools.product(kinds, texts, keys):
        assert db._conn.execute(sql, row).fetchone()[0] == usage_key(*row), row


@pytest.mark.parametrize(("en", "key_a", "tw_a", "key_b", "tw_b"), HOMOGRAPHS)
def test_homographs_never_share_a_translation(db, en, key_a, tw_a, key_b, tw_b):
    db.ingest(VERSION, [_lang(key_a, en, tw_a), _lang(key_b, en, "")])
    _review(db, key_a, tw_a)

    reused, terms = _reused(db, key_b, en)
    assert reused is None  # 不直接沿用
    assert tw_a not in dict(terms).values()  # 也不當成必用術語
    assert _reused(db, key_a, en)[0] == tw_a  # 同一個鍵照常沿用
    assert db.list_same_text_groups(VERSION) == []  # 不列入同文統一
    rows = [(i, KIND_LANG, "foo", k, en) for i, k in enumerate((key_a, key_b), 1)]
    assert select_merged_rows(rows, {}).ai_count == 2
    # 兩種譯法各自成立：另一個用途審核後也不互相干擾
    _review(db, key_b, tw_b)
    assert _reused(db, key_a, en)[0] == tw_a
    assert _reused(db, key_b, en)[0] == tw_b


def test_article_and_abbreviation_are_different_words(db):
    """葡萄牙文冠詞 ``o`` 與方位縮寫 ``O`` 只差大小寫，不列為同文，也不能套用。"""
    db.ingest(
        VERSION, [_lang("gui.foo.article", "o", ""), _lang("gui.foo.west", "O", "西")]
    )
    canonical = _review(db, "gui.foo.west", "西")
    assert db.list_same_text_groups(VERSION) == []

    target = _row(db, "gui.foo.article")
    revision = db._one(
        "SELECT revision FROM translation WHERE entry_id=?", (canonical,)
    )
    item = SameTextApplyItem(
        target.id, "西", canonical, revision[0], "o", "", None, False, None
    )
    result = db.apply_same_text_canonical([item])
    assert (result.applied, result.stale) == (0, 1)
    assert _row(db, "gui.foo.article").zh_tw == ""


def test_kubejs_words_follow_the_same_rule(db):
    db.ingest(
        VERSION,
        [
            _lang("gui.foo.duration.min", "min", "分鐘"),
            _lang("gui.foo.limit.min", "min", "", PACK, KIND_KUBEJS_LANG),
            _lang("gui.foo.duration.min", "min", "", PACK, KIND_KUBEJS_LANG),
        ],
    )
    _review(db, "gui.foo.duration.min", "分鐘")
    kubejs = {"kind": KIND_KUBEJS_LANG, "mod": PACK}
    assert _reused(db, "gui.foo.limit.min", "min", **kubejs)[0] is None
    assert _reused(db, "gui.foo.duration.min", "min", **kubejs)[0] == "分鐘"
    (group,) = db.list_same_text_groups(VERSION)  # 同模組、同鍵的覆寫仍可統一
    assert {m.key for m in group.members} == {"gui.foo.duration.min"}
    payload = build_payload_item(
        {"_kind": KIND_KUBEJS_LANG, "path": "gui.foo.limit.min", "text": "min"}, "1"
    )
    assert payload["key"] == "gui.foo.limit.min"


def test_names_and_sentences_are_still_reused(db):
    """同模組的方塊與物品同名、跨鍵的片語與句子，仍然直接沿用。"""
    db.ingest(
        VERSION,
        [
            _lang("block.foo.crusher", "Crusher", "粉碎機"),
            _lang("item.foo.crusher", "Crusher", ""),
            _lang("block.bar.crusher", "Crusher", "碎石機", "bar"),
            _lang("block.foo.tin", "Tin", "錫"),
            _lang("item.foo.tin", "Tin", ""),
            _lang("gui.foo.a", "Needs more power", "需要更多能量"),
            _lang("tooltip.bar.b", "Needs more power", "", "bar"),
        ],
    )
    _review(db, "block.foo.crusher", "粉碎機")
    _review(db, "gui.foo.a", "需要更多能量")
    _review(db, "block.foo.tin", "錫")
    assert _reused(db, "item.foo.tin", "Tin")[0] == "錫"
    assert _reused(db, "item.foo.crusher", "Crusher")[0] == "粉碎機"
    assert _reused(db, "tooltip.foo.c", "Needs more power")[0] == "需要更多能量"
    groups = {g.en_us: g for g in db.list_same_text_groups(VERSION)}
    assert len(groups["Tin"].members) == 2
    assert {m.mod_id for m in groups["Crusher"].members} == {"foo"}  # 不跨模組
    assert {m.mod_id for m in groups["Needs more power"].members} == {"foo", "bar"}


def test_book_title_reuses_names_but_not_interface_words(db):
    """手冊的單詞看不出用途：可用方塊／物品的名稱，不用介面文字的單詞。"""
    db.ingest(
        VERSION,
        [
            _lang("block.foo.crusher", "Crusher", "粉碎機"),
            _lang("gui.foo.skill.charge", "Charge", "衝鋒"),
        ],
    )
    _review(db, "block.foo.crusher", "粉碎機")
    _review(db, "gui.foo.skill.charge", "衝鋒")
    book = {"kind": KIND_PATCHOULI}
    assert _reused(db, "entries/crusher.json|name", "Crusher", **book)[0] == "粉碎機"
    assert _reused(db, "entries/charge.json|name", "Charge", **book)[0] is None


def test_smart_review_twins_need_the_same_usage(db):
    db.ingest(
        VERSION,
        [
            _lang("gui.foo.battery.charge", "Charge", "充能"),
            _lang("gui.foo.skill.charge", "Charge", "充能"),
            _lang("block.foo.crusher", "Crusher", "粉碎"),
            _lang("item.foo.crusher", "Crusher", "粉碎"),
        ],
    )
    for entry in db.list_entries(VERSION, limit=None)[0]:
        db._conn.execute(
            "INSERT INTO entry_origin (entry_id, source_kind, source_path, selector, "
            "source_locale) VALUES (?, 'lang', 'assets/foo/lang/en_us.json', ?, 'en_us')",
            (entry.id, entry.key),
        )
    db._conn.commit()
    for limit in (0, 10):
        found = {
            s.key: s for s in db.smart_review_candidates(version=VERSION, limit=limit)
        }
        assert set(found) == {
            "block.foo.crusher",
            "gui.foo.battery.charge",
            "gui.foo.skill.charge",
        }
        assert len(found["block.foo.crusher"].twin_entry_ids) == 1
        assert not found["gui.foo.battery.charge"].twin_entry_ids
    assert db.count_smart_review_candidates(version=VERSION) == 3
    assert db.count_untranslated_merged(VERSION) == 0


def _apply_all(db, group):
    canonical = group.default_candidate
    return db.apply_same_text_canonical(
        [
            SameTextApplyItem(
                m.entry_id,
                canonical.zh_tw,
                canonical.entry_id,
                canonical.revision,
                m.en_us,
                m.zh_tw,
                m.source,
                m.reviewed,
                m.revision,
            )
            for m in group.members
            if m.entry_id != canonical.entry_id
        ]
    )


@pytest.mark.parametrize(
    ("fragment", "plain"), [(" to", "to"), (" nand ", "nand"), (" %s s", "%s s")]
)
def test_spacing_around_a_fragment_is_part_of_the_text(db, fragment, plain):
    """拼句片段的前後空白是分隔字元：空白不同的不列為同文，空白相同的仍可統一。"""
    db.ingest(
        VERSION,
        [
            _lang("gui.foo.to", plain, ""),
            _lang("gui.foo.to", fragment, "", PACK, KIND_KUBEJS_LANG),
        ],
    )
    _review(db, "gui.foo.to", "至")
    assert db.list_same_text_groups(VERSION) == []

    other = "foo@Other@bbbbbbbbbbbb"
    db.ingest(VERSION, [_lang("gui.foo.to", fragment, "", other, KIND_KUBEJS_LANG)])
    _review(db, "gui.foo.to", " 至", other)
    (group,) = db.list_same_text_groups(VERSION)
    assert {m.mod_id for m in group.members} == {PACK, other}


@pytest.mark.parametrize("kind", [KIND_LANG, KIND_KUBEJS_LANG])
def test_model_output_gets_the_fragment_spacing_back(kind):
    item = {"_kind": kind, "source_text": " to", "text": " to"}
    assert with_fragment_edges(item, "至") == " 至"


def test_source_locale_is_checked_again_when_applying(db):
    """預覽之後重新掃描改了來源語系：不再是同一種語言的原文，略過不寫。"""
    keys = ("block.foo.crusher", "item.foo.crusher")
    items = [_lang(k, "Crusher", "", PACK, KIND_KUBEJS_LANG) for k in keys]
    db.ingest(VERSION, items)
    _review(db, keys[0], "粉碎機", PACK)
    (group,) = db.list_same_text_groups(VERSION)

    db._conn.execute(
        "UPDATE entry_origin SET source_locale='pt_br' WHERE entry_id=?",
        (_row(db, keys[1], PACK).id,),
    )
    db._conn.commit()
    result = _apply_all(db, group)
    assert (result.applied, result.stale) == (0, 1)

    db._conn.execute("UPDATE entry_origin SET source_locale='en_us'")
    db._conn.commit()
    assert _apply_all(db, group).applied == 1


def test_same_word_under_many_keys_is_looked_up_once(db, monkeypatch):
    """同一個單詞、同一種狀態分散在很多介面鍵：補查同文時不為每個用途重讀整批。"""
    count = 60
    db.ingest(
        VERSION, [_lang(f"gui.foo.s{i}.power", "Power", "功率") for i in range(count)]
    )
    read = []
    query = db._q

    def counting(sql, params=()):
        rows = query(sql, params)
        if "selected_groups" in sql:
            read.append(len(rows))
        return rows

    monkeypatch.setattr(db, "_q", counting)
    found = db.smart_review_candidates(version=VERSION, limit=count)
    assert len(found) == count
    assert sum(read) == count
