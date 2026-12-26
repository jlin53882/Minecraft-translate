"""原版單詞的譯法不強制套到模組文字；原版自己的鍵、片語與可靠的單詞照常採用。"""

from __future__ import annotations

import pytest

from translation_tool.core.lm_format_retry import build_quality_retry_batch
from translation_tool.core.official_locale import (
    load_official_locale_index,
    terminology_issues,
    terminology_terms_for_item,
)
from translation_tool.core.terminology_model import CONTEXT_DEPENDENT_WORDS


def _terms(source: str, key: str, **extra) -> dict[str, str]:
    item = {"source_text": source, "text": source, "path": key, "cache_type": "lang"}
    return dict(terminology_terms_for_item({**item, **extra}))


@pytest.mark.parametrize(
    ("source", "key", "translation"),
    [
        ("Lead", "item.foo.lead", "鉛"),
        ("Lead Bees", "quest.foo.leadBees", "鉛蜂"),
        ("Combine 1 Oxygen and 1 Lead.", "quest.foo.desc.leadoxide", "混合氧和鉛。"),
        ("Charge Mode", "gui.foo.charge", "充電模式"),
        ("Pale Oak Bridge", "block.foo.pale_oak_bridge", "蒼白橡木橋"),
        ("Step Assist Card", "item.foo.step_card", "步伐輔助卡"),
    ],
)
def test_vanilla_meaning_is_not_required_in_module_text(source, key, translation):
    item = {"source_text": source, "text": source, "path": key, "cache_type": "lang"}
    assert terminology_issues(item, translation) == []


@pytest.mark.parametrize(
    ("source", "translation", "missing"),
    [
        ("Oak Bridge", "橡木橋", False),
        ("Dark Zombie Trophy", "黑暗殭屍獎盃", False),
        ("Oak Bridge", "櫟木橋", True),
        ("Zombie Trophy", "", True),
    ],
)
def test_term_inside_a_chinese_compound_counts_as_used(source, translation, missing):
    item = {
        "source_text": source,
        "text": source,
        "path": "block.foo.x",
        "cache_type": "lang",
    }
    assert bool(terminology_issues(item, translation)) is missing


def test_ascii_target_still_needs_word_boundaries():
    item = {
        "source_text": "Forge Energy Cell",
        "text": "Forge Energy Cell",
        "path": "item.foo.cell",
        "cache_type": "lang",
        "_reviewed_glossary": [{"key": "a", "en_us": "Forge Energy", "zh_tw": "FE"}],
    }
    assert terminology_issues(item, "FE 電池") == []
    assert terminology_issues(item, "SAFE 電池") == ["術語未命中：Forge Energy → FE"]


def test_correct_translation_is_not_sent_for_a_quality_retry():
    item = {
        "source_text": "Oak Bridge",
        "text": "Oak Bridge",
        "path": "block.foo.oak_bridge",
        "cache_type": "lang",
    }
    retry = build_quality_retry_batch(
        [item], [{**item, "text": "橡木橋"}], ["0"], retry_same_as_source=True
    )
    assert retry.positions == ()


def test_vanilla_key_keeps_its_official_term():
    assert _terms("Lead", "item.minecraft.lead") == {"Lead": "拴繩"}


@pytest.mark.parametrize(
    ("source", "term", "target"),
    [
        ("Zombie Trophy", "zombie", "殭屍"),
        ("Netherite Gear", "netherite", "獄髓"),
        ("Stone Bricks Slope", "stone bricks", "石磚"),
    ],
)
def test_reliable_words_and_phrases_stay_required(source, term, target):
    terms = {k.casefold(): v for k, v in _terms(source, "block.foo.x").items()}
    assert terms[term] == target


def test_reviewed_module_term_still_applies_to_a_listed_word():
    reviewed = [{"key": "item.foo.lead", "en_us": "Lead", "zh_tw": "鉛"}]
    assert _terms("Lead Bees", "item.foo.lead_bees", _reviewed_glossary=reviewed) == {
        "Lead": "鉛"
    }


def test_listed_words_are_official_words():
    """官方語系更新後不再推導出的單詞要從名單移除。"""
    index = load_official_locale_index()
    known = set(index.unique_tw_by_normalized_en) | set(index.derived_terms_by_en)
    assert known >= CONTEXT_DEPENDENT_WORDS
