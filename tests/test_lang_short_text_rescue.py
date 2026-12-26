"""語言檔短字串回補：規則、中文證據、掃描整合與資料庫端到端。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from translation_tool.core import lm_config_rules
from translation_tool.translation_db import TranslationDB
from translation_tool.translation_db.lang_short_text_rescue import (
    Evidence,
    is_short_text_only,
    rescued_lang_values,
    semantic_rule,
    translation_evidence,
)
from translation_tool.translation_db.scanner import ScanOptions, scan_jar

VERSION = "1.21.1"


@pytest.fixture
def translator_cfg(monkeypatch):
    """改寫翻譯規則設定（skip_terms、short_text_skip_len），並清掉規則快取。"""

    def apply(**translator):
        config = {"lm_translator": {"translator": translator}}
        monkeypatch.setattr(lm_config_rules, "load_config_shared", lambda: config)
        lm_config_rules._RULES_CACHE.update(config=None, rules=None)

    yield apply
    lm_config_rules._RULES_CACHE.update(config=None, rules=None)


@pytest.fixture(autouse=True)
def _default_rules(translator_cfg):
    translator_cfg(skip_terms=[], short_text_skip_len=3)


# ---------- value_skip_reasons ----------


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (None, "not_str"),
        ("   ", "blank"),
        ("鐵劍 sword", "cjk"),
        ("item.mod.thing", "lang_key_ref"),
        ("minecraft:stone", "tech"),
        ("#title", "hash_prefix"),
        ("ab", "short_text"),
        ("XIV", "roman"),
        ("1234", "digit"),
    ],
)
def test_value_skip_reasons_reports_each_reason(value, reason):
    assert reason in lm_config_rules.value_skip_reasons(value, is_lang=True)


def test_value_skip_reasons_lists_overlapping_reasons(translator_cfg):
    translator_cfg(skip_terms=["and"], short_text_skip_len=3)
    assert lm_config_rules.value_skip_reasons(" and ", is_lang=True) == {
        "short_text",
        "skip_terms",
    }
    assert {"short_text", "roman"} <= lm_config_rules.value_skip_reasons(
        "IV", is_lang=True
    )
    assert {"short_text", "digit"} <= lm_config_rules.value_skip_reasons(
        "12", is_lang=True
    )


def test_value_skip_reasons_short_rule_only_for_lang():
    assert lm_config_rules.value_skip_reasons("ab", is_lang=False) == frozenset()
    assert lm_config_rules.is_value_translatable("ab", is_lang=False)
    assert not lm_config_rules.is_value_translatable("ab", is_lang=True)
    assert lm_config_rules.is_value_translatable("All", is_lang=True)


# ---------- is_short_text_only ----------


def test_short_text_only_rejects_other_reasons(translator_cfg):
    assert is_short_text_only("gui.m.and", " and ")
    assert not is_short_text_only("gui.m.num", "IV")
    assert not is_short_text_only("gui.m.num", "12")
    assert not is_short_text_only("gui.m.fmt", "%s")  # raw fallback 不允許純格式碼
    assert not is_short_text_only("gui.m.fmt", "%1$s")
    assert is_short_text_only("gui.m.time.seconds", "%ss")
    assert not is_short_text_only("gui.m.cjk", "漢")
    assert not is_short_text_only("gui.m.long", "Hello")  # 本來就收
    translator_cfg(skip_terms=["and"], short_text_skip_len=3)
    assert not is_short_text_only("gui.m.and", " and ")


def test_short_text_threshold_changes_candidates(translator_cfg):
    translator_cfg(skip_terms=[], short_text_skip_len=0)
    assert not is_short_text_only("gui.m.north", "N")  # 0 = 短字串規則關閉，本來就收
    translator_cfg(skip_terms=[], short_text_skip_len=5)
    assert is_short_text_only("gui.m.word", "abcd")
    translator_cfg(skip_terms=[], short_text_skip_len=3)
    assert not is_short_text_only("gui.m.word", "abcd")


# ---------- translation_evidence ----------


@pytest.mark.parametrize(
    ("tw", "cn", "expected"),
    [
        ({"k": "北"}, None, Evidence.POSITIVE),
        (None, {"k": "北"}, Evidence.POSITIVE),
        ({"k": "N"}, {"k": "北"}, Evidence.POSITIVE),  # 一邊保留原文、一邊有中文
        ({"k": "N"}, None, Evidence.NEGATIVE),  # 另一邊沒讀：以讀到的為準
        ({"k": " N "}, {"other": "x"}, Evidence.NEGATIVE),
        ({"k": "N"}, {"k": "N"}, Evidence.NEGATIVE),
        (None, None, Evidence.NONE),
        ({}, {}, Evidence.NONE),  # 缺鍵
        ({"k": ""}, {"k": "  "}, Evidence.NONE),  # 空值
        ({"k": 1}, {"k": ["北"]}, Evidence.NONE),  # 非字串
        ({"k": "Nord"}, None, Evidence.NONE),  # 非中文的不同值
        ({"k": "Nord"}, {"k": "N"}, Evidence.NONE),  # 不是全部等於原文
    ],
)
def test_translation_evidence_states(tw, cn, expected):
    assert translation_evidence("k", "N", (tw, cn)) is expected


def test_translation_evidence_uses_exact_top_level_key():
    nested = {"gui": {"m": {"north": "北"}}}
    assert translation_evidence("gui.m.north", "N", (nested, None)) is Evidence.NONE
    literal = {"gui.north[0]": "北"}
    assert (
        translation_evidence("gui.north[0]", "N", (literal, None)) is Evidence.POSITIVE
    )


# ---------- semantic_rule ----------


@pytest.mark.parametrize(
    ("key", "value", "rule"),
    [
        ("gui.m.and", " and ", "conjunction_fragment"),
        ("gui.m.joiner", " to ", "conjunction_fragment"),
        ("gui.m.dir.north", "N", "direction"),
        ("gui.m.side_east", "E", "direction"),
        ("gui.m.up", "up", "direction"),
        ("gui.m.logic.xor", "XOR", "operator"),
        ("gui.m.time.seconds", "%ss", "duration"),
        ("gui.m.alarm_seconds", "%s s", "duration"),
        ("gui.m.seconds_extra", "%1$sm", "duration"),
        ("gui.m.filter.all", "all", "ui_word"),
        ("gui.m.max", "max", "ui_word"),
    ],
)
def test_semantic_rule_matches(key, value, rule):
    assert semantic_rule(key, value) == rule


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("gui.m.direction.mode", "ID"),
        ("gui.m.sides", "IO"),
        ("gui.m.north", "S"),  # 方向和值不對應
        ("gui.m.runtime", "%ss"),  # runtime 不是時間 token
        ("gui.m.window", "5m"),
        ("gui.m.label", " of "),  # 不在連接詞集合
        ("gui.m.power", " FE"),
        ("gui.m.time.seconds", "%ssec"),
        ("gui.m.time.seconds", "%s  s"),
        ("gui.m.and", "and"),  # 沒有前後空白不是拼句片段，鍵末 token 是 and 才算運算子
        ("gui.m.label", "all"),  # UI 字要和鍵末 token 相同
        ("", "N"),
    ],
)
def test_semantic_rule_rejects(key, value):
    if key == "gui.m.and":
        assert semantic_rule(key, value) == "operator"
    else:
        assert semantic_rule(key, value) is None


# ---------- rescued_lang_values ----------


def test_rescued_lang_values_combines_layers():
    english = {
        "gui.m.ok": "Okay",  # 已收錄
        "gui.m.dir.north": "N",  # 無證據、語意命中
        "gui.m.code": "XZ",  # 中文證據
        "gui.m.kept": "LV",  # 譯者保留原文 → 不補
        "gui.m.dir.south": "S",  # 譯者保留原文，語意不再看
        "gui.m.plain": "ab",  # 無證據、無語意
        "gui.m.fmt": "%s",
    }
    tw = {
        "gui.m.code": "代碼",
        "gui.m.kept": "LV",
        "gui.m.dir.south": "S",
        "gui.m.fmt": "%s 個",
    }
    got = rescued_lang_values(
        mod_id="m",
        english=english,
        extracted={"gui.m.ok": "Okay"},
        translations=(tw, None),
    )
    assert got == {"gui.m.dir.north": "N", "gui.m.code": "XZ"}


def test_rescued_lang_values_skips_minecraft_namespace():
    got = rescued_lang_values(
        mod_id="minecraft",
        english={"gui.dir.north": "N"},
        extracted={},
        translations=({"gui.dir.north": "北"}, None),
    )
    assert got == {}


# ---------- 掃描整合 ----------

EN = {
    "item.m.sword": "Iron Sword",
    "gui.m.and": " and ",
    "gui.m.dir.north": "N",
    "gui.m.code": "XZ",
    "gui.m.plain": "ab",
    "gui.m.fmt": "%s",
    "gui.m.num": "IV",
}
TW = {
    "item.m.sword": "鐵劍",
    "gui.m.code": "代碼",
    "gui.m.fmt": "%s 個",
    "gui": {"m": {"plain": "巢狀"}},  # 巢狀物件不算 gui.m.plain 的證據
}


def _jar(path: Path, en=EN, tw=TW, namespace="m") -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"assets/{namespace}/lang/en_us.json", json.dumps(en))
        if tw is not None:
            zf.writestr(
                f"assets/{namespace}/lang/zh_tw.json",
                json.dumps(tw, ensure_ascii=False),
            )
    return path


def _scan(jar: Path, **kw):
    result = scan_jar(jar, ScanOptions(version=VERSION, **kw))
    assert not result.error
    return {item.key: item for item in result.items}


def test_scan_rescues_short_text_with_evidence_or_semantics(tmp_path):
    rows = _scan(_jar(tmp_path / "m.jar"))
    assert set(rows) == {"item.m.sword", "gui.m.and", "gui.m.dir.north", "gui.m.code"}
    assert rows["gui.m.and"].en_us == " and "  # 保留前後空白
    assert rows["gui.m.code"].zh_tw == "代碼"
    assert rows["gui.m.dir.north"].zh_tw == ""


def test_scan_without_jar_translations_uses_semantics_only(tmp_path):
    rows = _scan(_jar(tmp_path / "m.jar"), read_jar_translations=False)
    assert set(rows) == {"item.m.sword", "gui.m.and", "gui.m.dir.north"}


def test_scan_clean_english_off_does_not_duplicate(tmp_path):
    jar = _jar(tmp_path / "m.jar")
    off = _scan(jar, clean_english=False)
    assert {"gui.m.and", "gui.m.dir.north", "gui.m.code"} <= set(off)
    assert len(off) == len(set(off))


def test_scan_skips_minecraft_namespace(tmp_path):
    jar = _jar(tmp_path / "mc.jar", namespace="minecraft")
    assert not {"gui.m.and", "gui.m.dir.north", "gui.m.code"} & set(_scan(jar))


def test_translated_zip_is_unchanged(tmp_path):
    rows = _scan(_jar(tmp_path / "m.jar"), translated=True)
    assert "gui.m.dir.north" not in rows
    assert "gui.m.and" not in rows


def test_rescued_rows_survive_rescan_and_cleanup(tmp_path):
    jar = _jar(tmp_path / "m.jar")
    db = TranslationDB(tmp_path / "t.db")
    db.ingest(VERSION, list(_scan(jar).values()))

    def snapshot():
        return sorted(
            db._q(
                "SELECT e.key, e.en_us, COUNT(t.id) FROM entry e "
                "LEFT JOIN translation t ON t.entry_id=e.id GROUP BY e.id"
            )
        )

    first = snapshot()
    assert ("gui.m.and", " and ", 0) in first
    db.ingest(VERSION, list(_scan(jar).values()))
    assert snapshot() == first

    for protected, name in ((False, "r.json"), (True, "p.json")):
        path = tmp_path / name
        (db.export_protected_report if protected else db.export_cleanup_report)(
            VERSION, path
        )
        items = json.loads(path.read_text(encoding="utf-8"))["items"]
        assert not {"gui.m.and", "gui.m.dir.north", "gui.m.code"} & {
            item["key"] for item in items
        }


# ---------- 拼句片段的空白形狀 ----------


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        (" and ", "conjunction_fragment"),  # 兩側一般空白
        (" to", "conjunction_fragment"),  # 只有左側（ATM10 實際語料：AstralSorcery）
        ("and ", "conjunction_fragment"),  # 只有右側
        ("  or  ", "conjunction_fragment"),
        ("\tand", None),
        ("\nand", None),
        ("and\r\n", None),
        (" and\n", None),
        ("\u3000and\u3000", None),  # 全形空白
        ("   ", None),  # 純空白
    ],
)
def test_conjunction_fragment_whitespace_shapes(value, rule):
    assert semantic_rule("gui.m.joiner", value) == rule


def test_conjunction_fragment_ignores_technical_key_shape_but_keeps_other_guards(
    translator_cfg,
):
    # 技術鍵名本身不影響拼句片段判定，但其他排除原因（skip_terms）仍不會被推翻
    assert semantic_rule("config.m.internal_id", " and ") == "conjunction_fragment"
    translator_cfg(skip_terms=["and"], short_text_skip_len=3)
    assert not is_short_text_only("gui.m.and", " and ")
    got = rescued_lang_values(
        mod_id="m",
        english={"gui.m.and": " and "},
        extracted={},
        translations=(None, None),
    )
    assert got == {}


# ---------- 舊版 .lang 與同原文合併 ----------


def test_legacy_lang_rescue_keeps_value_padding(tmp_path):
    path = tmp_path / "legacy.jar"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "assets/m/lang/en_US.lang",
            "item.m.sword=Iron Sword\ngui.m.joiner= to\ngui.m.logic.and= and \n",
        )
    rows = _scan(path, read_jar_translations=False)
    assert rows["gui.m.joiner"].en_us == " to"
    assert rows["gui.m.logic.and"].en_us == " and "
    # 一般條目維持既有的修剪規則
    assert rows["item.m.sword"].en_us == "Iron Sword"


def test_short_labels_with_different_keys_are_not_merged():
    from app.services_impl.moddb_translate_merge import select_merged_rows

    rows = [
        (1, "lang", "m", "gui.m.duration.min", "min"),
        (2, "lang", "m", "gui.m.limit.min", "min"),
        (3, "lang", "m", "item.m.a", "Iron Sword"),
        (4, "lang", "m", "item.m.b", "Iron Sword"),
    ]
    selection = select_merged_rows(rows, {})
    assert [row[0] for row in selection.rows] == [1, 2, 3]
    assert selection.twins_of(3) == (rows[3],)
    assert not selection.twins_of(1)


def test_legacy_lang_rescue_keeps_jar_translation_padding(tmp_path):
    """補回的鍵採用保留前後空白的 jar 譯文；其他鍵維持修剪後的譯文。"""
    path = tmp_path / "legacy.jar"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "assets/m/lang/en_US.lang", "item.m.sword=Iron Sword\ngui.m.joiner= and \n"
        )
        zf.writestr(
            "assets/m/lang/zh_TW.lang", "item.m.sword= 鐵劍 \ngui.m.joiner= 與 \n"
        )
    rows = _scan(path)
    assert rows["gui.m.joiner"].en_us == " and "
    assert rows["gui.m.joiner"].zh_tw == " 與 "
    assert rows["item.m.sword"].zh_tw == "鐵劍"


def test_stage2_english_lang_keeps_rescued_padding(tmp_path):
    from translation_tool.core.lang_merge_extracted_assets import (
        _load_stage2_lang_source,
    )

    path = tmp_path / "en_us.lang"
    path.write_text("item.m.sword= Iron Sword \ngui.m.joiner= and \n", encoding="utf-8")
    english = _load_stage2_lang_source(path, "en_us")
    assert english == {"item.m.sword": "Iron Sword", "gui.m.joiner": " and "}
    # 簡中照常修剪；繁中是第一階段寫出的譯文，前後空白原樣保留
    assert _load_stage2_lang_source(path, "zh_cn")["gui.m.joiner"] == "and"
    assert _load_stage2_lang_source(path, "zh_tw")["gui.m.joiner"] == " and "


def test_key_context_is_counted_in_character_token_estimate():
    from translation_tool.core.lm_batch_budget import (
        TokenEstimatorConfig,
        estimate_input_item_tokens,
    )

    estimator = TokenEstimatorConfig(algorithm="character")
    base = {"text": "min", "source_text": "min", "cache_type": "lang"}
    short_key = estimate_input_item_tokens(
        {**base, "path": "a.min"}, estimator=estimator
    )
    long_key = estimate_input_item_tokens(
        {**base, "path": "gui.some.very.long.namespace.duration.min"},
        estimator=estimator,
    )
    no_key = estimate_input_item_tokens(
        {**base, "text": "Iron Sword", "source_text": "Iron Sword", "path": "x"},
        estimator=estimator,
    )
    assert long_key > short_key > 0
    assert no_key == estimate_input_item_tokens(
        {**base, "text": "Iron Sword", "source_text": "Iron Sword", "path": "y.long"},
        estimator=estimator,
    )


def test_key_context_whitespace_matches_sql_definition():
    from translation_tool.core.lm_format_policy import needs_key_context

    assert needs_key_context("lang", " to")
    assert needs_key_context("lang", "min\t")
    # 只認 ASCII 空白（SQL 估算同一個定義）：NBSP 不算空白，整段仍是一個單詞
    assert needs_key_context("lang", "\u00a0min\u00a0")
    assert needs_key_context("kubejs_lang", "min")
    assert not needs_key_context("lang", "a b")
    assert not needs_key_context("lang", " \t")
    assert not needs_key_context("patchouli", "min")
