"""原文身分的正反案例：錯版、不同語系、沒有原文與同鍵改義不沿用；原文相同的跨版本譯文照常沿用。"""

from __future__ import annotations

import pytest

from translation_tool.translation_db import (
    ScanItem,
    TranslationDB,
    TranslationResolver,
)
from translation_tool.translation_db.resolver import split_items_by_db
from translation_tool.translation_db.schema import KIND_LANG

KEY = "item.foo.upgrade.ingredients"
TARGET = "26.2"


@pytest.fixture
def db(tmp_path):
    database = TranslationDB(tmp_path / "t.db")
    database.ingest("1.20.1", [_lang("Allthemodium Ingot", "ATM 金屬錠")])
    database.ingest("1.21.1", [_lang("Allthemodium Ingot", "ATM 錠")])
    yield database
    database.close()


def _lang(en, tw=""):
    return ScanItem(KIND_LANG, "foo", KEY, en, tw, "")


def _lookup(db, en):
    return TranslationResolver(db, TARGET).lookup(KIND_LANG, "foo", KEY, en)


def test_same_text_from_the_nearest_version_is_reused(db):
    hit = _lookup(db, "Allthemodium Ingot")
    assert (hit.zh_tw, hit.mc_version, hit.cross) == ("ATM 錠", "1.21.1", True)


def test_key_whose_text_changed_is_not_reused(db):
    """同一個鍵在新版改了意思：舊版譯文不套用，並留下「原文不同」的統計供追查。"""
    resolver = TranslationResolver(db, TARGET)
    assert resolver.lookup(KIND_LANG, "foo", KEY, "Raw Materials") is None
    assert resolver.stats.en_mismatch == 1


def test_missing_source_text_is_not_guessed_from_another_version(db):
    assert _lookup(db, "") is None
    # 目標版本只有譯文、沒有原文時，也不把它當成任何原文的答案
    db.ingest(TARGET, [_lang("", "原材料")])
    assert _lookup(db, "Raw Materials") is None
    assert _lookup(db, "Allthemodium Ingot").mc_version == "1.21.1"


@pytest.mark.parametrize(("locale", "reused"), [("en_us", True), ("pt_br", False)])
def test_only_english_files_use_the_english_identity(db, tmp_path, locale, reused):
    """葡萄牙文檔案剛好有相同字串時，不當成同一個英文原文。"""
    item = {
        "file": str(tmp_path / f"assets/foo/lang/{locale}.json"),
        "path": KEY,
        "source_text": "Allthemodium Ingot",
        "text": "Allthemodium Ingot",
        "cache_type": "lang",
    }
    hits, rest = split_items_by_db(TranslationResolver(db, TARGET), [item], tmp_path)
    assert (len(hits), len(rest)) == ((1, 0) if reused else (0, 1))
