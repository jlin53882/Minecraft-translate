"""短字串回補端到端：jar 掃描 → 匯入資料庫 → 批次機翻（假引擎）→ 品質檢查與寫回
→ 人工譯文 → 語系合併 → 最終 ``assets/<mod>/lang/zh_tw.json``。

不呼叫真正的翻譯 API；翻譯引擎、翻譯快取與設定都換成測試替身。
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services_impl import moddb_service, moddb_translate_service
from app.services_impl.moddb_translate_service import (
    TranslateOptions,
    run_moddb_translate_service,
)
from app.tasks.task_session import TaskSession
from translation_tool.core import lang_merge_db, lm_config_rules
from translation_tool.core.lang_merger import merge_zhcn_to_zhtw_from_folder
from translation_tool.translation_db import DbSettings, TranslationDB
from translation_tool.translation_db.scanner import ScanOptions, scan_jar
from translation_tool.translation_db.schema import SRC_AI, SRC_MANUAL

VERSION = "1.21.1"
EN = {
    "item.m.sword": "Iron Sword",  # 一般長字串
    "gui.m.dir.north": "N",  # 語意回補：方向
    "gui.m.dir.south": "S",  # 語意回補：方向（之後改人工譯文）
    "gui.m.and": " and ",  # 語意回補：拼句片段，保留前後空白
    "gui.m.time.seconds": "%ss",  # 語意回補：時間格式，佔位符不得遺失
    "gui.m.code": "XZ",  # 中文證據回補
    "gui.m.keep": "ID",  # 沒有證據也不符合語意 → 不回補
    "tooltip.m.list[0]": "First line of the list",  # 含方括號的頂層鍵
    "tooltip.m.a.b": "Dotted key text",  # 含點號的頂層鍵（不得被建成巢狀）
}
TW = {"item.m.sword": "鐵劍", "gui.m.code": "代碼"}
AI = {
    "N": "北",
    "S": "南",
    " and ": " 與 ",
    "%ss": "%s 秒",
    "First line of the list": "清單第一行",
    "Dotted key text": "點號鍵文字",
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "mod.db"
    config = {
        "lm_translator": {"translator": {"skip_terms": [], "short_text_skip_len": 3}}
    }
    monkeypatch.setattr(lm_config_rules, "load_config_shared", lambda: config)
    lm_config_rules._RULES_CACHE.update(config=None, rules=None)
    settings = DbSettings(path=str(db_path), version=VERSION)
    monkeypatch.setattr(moddb_service, "load_db_settings", lambda: settings)
    monkeypatch.setattr(lang_merge_db, "load_db_settings", lambda: settings)
    # 不碰真正的翻譯快取
    monkeypatch.setattr(
        moddb_translate_service,
        "add_to_cache_with_receipt",
        lambda *a, **k: SimpleNamespace(accepted=True, changed=True),
    )
    monkeypatch.setattr(
        moddb_translate_service, "save_translation_cache", lambda *a, **k: True
    )
    monkeypatch.setattr(
        "translation_tool.core.lm_translator_shared_loop.reload_translation_cache",
        lambda *a, **k: None,
    )
    seen: list[str] = []

    def fake_batch(batch, total=None, dry_run=False):
        seen.extend(item["source_text"] for item in batch)
        return [{**it, "text": AI[it["source_text"]]} for it in batch], "DONE"

    monkeypatch.setattr(moddb_translate_service, "translate_batch_smart", fake_batch)
    yield SimpleNamespace(db_path=db_path, tmp=tmp_path, seen=seen)
    lm_config_rules._RULES_CACHE.update(config=None, rules=None)


def _jar(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("assets/m/lang/en_us.json", json.dumps(EN))
        zf.writestr("assets/m/lang/zh_tw.json", json.dumps(TW, ensure_ascii=False))
    return path


def _merge(tmp: Path) -> dict:
    inp = tmp / "in" / "assets" / "m" / "lang"
    inp.mkdir(parents=True)
    (inp / "en_us.json").write_text(json.dumps(EN), encoding="utf-8")
    out = tmp / "out"
    list(
        merge_zhcn_to_zhtw_from_folder(
            str(tmp / "in"), str(out), only_process_lang=True
        )
    )
    target = next((out / "lang_output").rglob("zh_tw.json"))
    assert target.as_posix().endswith("assets/m/lang/zh_tw.json")
    return json.loads(target.read_text(encoding="utf-8"))


def test_rescued_short_text_flows_from_scan_to_resource_pack(env):
    result = scan_jar(_jar(env.tmp / "m.jar"), ScanOptions(version=VERSION))
    assert not result.error
    keys = {item.key for item in result.items}
    assert {"gui.m.dir.north", "gui.m.and", "gui.m.time.seconds", "gui.m.code"} <= keys
    assert "gui.m.keep" not in keys

    db = TranslationDB(env.db_path)
    db.ingest(VERSION, result.items)
    db.close()

    session = TaskSession()
    run_moddb_translate_service(TranslateOptions(version=VERSION), session)
    snap = session.snapshot()
    assert snap["status"].upper() == "DONE"
    assert snap["summary"]["flagged"] == 0
    # 回補的短字串真的送進翻譯，原文（含前後空白）原樣送出
    assert {"N", " and ", "%ss"} <= set(env.seen)

    db = TranslationDB(env.db_path)
    rows = {r.key: r for r in db.list_entries(VERSION)[0]}
    assert rows["gui.m.and"].zh_tw == " 與 " and rows["gui.m.and"].source == SRC_AI
    assert rows["gui.m.time.seconds"].zh_tw == "%s 秒"
    # 人工譯文走同一條輸出管線
    south = rows["gui.m.dir.south"]
    db.save_manual(south.id, "南方", propagate=False)
    db.close()

    tw = _merge(env.tmp)
    assert tw["gui.m.dir.north"] == "北"
    assert tw["gui.m.dir.south"] == "南方"
    assert tw["gui.m.and"] == " 與 "  # 保留前後空白
    assert tw["gui.m.time.seconds"] == "%s 秒"  # 佔位符沒有遺失
    assert tw["gui.m.code"] == "代碼"
    assert tw["tooltip.m.list[0]"] == "清單第一行"
    assert tw["tooltip.m.a.b"] == "點號鍵文字"
    # 頂層精確鍵輸出：沒有被拆成巢狀物件，也沒有覆寫其他鍵
    assert all(isinstance(value, str) for value in tw.values())
    assert "tooltip" not in tw and "gui" not in tw
    assert set(tw) <= set(EN)


def test_rescan_keeps_manual_translation_and_review_state(env):
    jar = _jar(env.tmp / "m.jar")
    db = TranslationDB(env.db_path)
    db.ingest(VERSION, scan_jar(jar, ScanOptions(version=VERSION)).items)
    rows = {r.key: r for r in db.list_entries(VERSION)[0]}
    db.save_manual(rows["gui.m.and"].id, " 和 ", propagate=False)
    before = {
        r.key: (r.zh_tw, r.source, r.review_status) for r in db.list_entries(VERSION)[0]
    }
    db.ingest(VERSION, scan_jar(jar, ScanOptions(version=VERSION)).items)
    after_rows = db.list_entries(VERSION)[0]
    after = {r.key: (r.zh_tw, r.source, r.review_status) for r in after_rows}
    db.close()
    assert after == before
    assert len(after_rows) == len(after)  # 沒有重複條目
    assert after["gui.m.and"][:2] == (" 和 ", SRC_MANUAL)


LEGACY_EN = "item.m.sword=Iron Sword\ngui.m.joiner= to\n"


def test_legacy_lang_padding_survives_scan_and_resource_pack(env):
    """舊版 .lang 的拼句片段從掃描、人工譯文到輸出都保留前後空白。"""
    jar = env.tmp / "legacy.jar"
    with zipfile.ZipFile(jar, "w") as zf:
        zf.writestr("assets/m/lang/en_US.lang", LEGACY_EN)
    db = TranslationDB(env.db_path)
    db.ingest(VERSION, scan_jar(jar, ScanOptions(version=VERSION)).items)
    rows = {r.key: r for r in db.list_entries(VERSION)[0]}
    assert rows["gui.m.joiner"].en_us == " to"
    db.save_manual(rows["gui.m.joiner"].id, " 到", propagate=False)
    db.save_manual(rows["item.m.sword"].id, "鐵劍", propagate=False)
    db.close()

    inp = env.tmp / "in" / "assets" / "m" / "lang"
    inp.mkdir(parents=True)
    (inp / "en_us.lang").write_text(LEGACY_EN, encoding="utf-8")
    out = env.tmp / "out"
    list(
        merge_zhcn_to_zhtw_from_folder(
            str(env.tmp / "in"), str(out), only_process_lang=True
        )
    )
    target = next((out / "lang_output").rglob("zh_tw.*"))
    text = target.read_text(encoding="utf-8")
    if target.suffix == ".json":
        tw = json.loads(text)
    else:
        tw = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    assert tw["gui.m.joiner"] == " 到"
    assert tw["item.m.sword"] == "鐵劍"


def _scan_legacy_with_manual(env) -> None:
    jar = env.tmp / "legacy.jar"
    with zipfile.ZipFile(jar, "w") as zf:
        zf.writestr("assets/m/lang/en_US.lang", LEGACY_EN)
    db = TranslationDB(env.db_path)
    db.ingest(VERSION, scan_jar(jar, ScanOptions(version=VERSION)).items)
    rows = {r.key: r for r in db.list_entries(VERSION)[0]}
    db.save_manual(rows["gui.m.joiner"].id, " 到", propagate=False)
    db.close()


def test_saved_padding_survives_export_after_scan_settings_change(env, monkeypatch):
    """匯入後改了短字串設定：資料庫逐字存有保留空白的原文，輸出仍保留譯文的空白。"""
    _scan_legacy_with_manual(env)
    config = {
        "lm_translator": {"translator": {"skip_terms": [], "short_text_skip_len": 0}}
    }
    monkeypatch.setattr(lm_config_rules, "load_config_shared", lambda: config)
    lm_config_rules._RULES_CACHE.update(config=None, rules=None)

    inp = env.tmp / "in" / "assets" / "m" / "lang"
    inp.mkdir(parents=True)
    (inp / "en_us.lang").write_text(LEGACY_EN, encoding="utf-8")
    out = env.tmp / "out"
    list(
        merge_zhcn_to_zhtw_from_folder(
            str(env.tmp / "in"), str(out), only_process_lang=True
        )
    )
    target = next((out / "lang_output").rglob("zh_tw.*"))
    text = target.read_text(encoding="utf-8")
    tw = (
        json.loads(text)
        if target.suffix == ".json"
        else dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    )
    assert tw["gui.m.joiner"] == " 到"


def test_stage2_keeps_padding_of_stage1_translation(env):
    """第一階段寫出的 zh_tw.lang（`` 到``）經第二階段輸出到 assets 後仍保留空白。"""
    from translation_tool.core.lang_merge_extracted_assets import (
        merge_extracted_to_assets,
    )

    lang_dir = env.tmp / "lang_output" / "m_extracted" / "m" / "lang"
    lang_dir.mkdir(parents=True)
    (lang_dir / "en_us.lang").write_text(LEGACY_EN, encoding="utf-8")
    (lang_dir / "zh_tw.lang").write_text(
        "item.m.sword=鐵劍\ngui.m.joiner= 到\n", encoding="utf-8"
    )
    list(merge_extracted_to_assets(env.tmp / "lang_output", use_translation_db=False))
    target = env.tmp / "lang_output" / "assets" / "m" / "lang" / "zh_tw.json"
    tw = json.loads(target.read_text(encoding="utf-8"))
    assert tw["gui.m.joiner"] == " 到"
    assert tw["item.m.sword"] == "鐵劍"


def test_other_version_padding_does_not_change_exact_target_match(env):
    """目標版本已逐字命中修剪後的原文時，其他版本帶空白的寫法不能取代它。"""
    from translation_tool.translation_db.models import ScanItem
    from translation_tool.translation_db.resolver import TranslationResolver
    from translation_tool.translation_db.schema import KIND_LANG

    db = TranslationDB(env.db_path)
    db.ingest(VERSION, [ScanItem(KIND_LANG, "m", "gui.m.hi", "Hello Player")])
    db.ingest("1.20.1", [ScanItem(KIND_LANG, "m", "gui.m.hi", "Hello Player ")])
    db.ingest("1.20.1", [ScanItem(KIND_LANG, "m", "gui.m.to", " to")])
    for version in (VERSION, "1.20.1"):
        for row in db.list_entries(version)[0]:
            db.save_manual(row.id, f"譯文 {row.key}", propagate=False)
    spellings = ("Hello Player", "Hello Player ")
    for cross in (True, False):
        resolver = TranslationResolver(db, VERSION, cross_version=cross)
        assert resolver.exact_spelling(KIND_LANG, "m", "gui.m.hi", spellings) == (
            "Hello Player"
        )
    # 目標版本沒有逐字命中：跨版本沿用時才採用其他版本的寫法
    to = ("to", " to")
    assert (
        TranslationResolver(db, VERSION).exact_spelling(KIND_LANG, "m", "gui.m.to", to)
        == " to"
    )
    assert (
        TranslationResolver(db, VERSION, cross_version=False).exact_spelling(
            KIND_LANG, "m", "gui.m.to", to
        )
        is None
    )
    db.close()


def test_rescan_upgrades_trimmed_legacy_source_and_keeps_translation(env):
    """先前以修剪後原文匯入的條目，重新掃描時改存原樣寫法；譯文與審核狀態不動，輸出保留空白。"""
    from translation_tool.translation_db.models import ScanItem
    from translation_tool.translation_db.schema import KIND_LANG

    db = TranslationDB(env.db_path)
    db.ingest(VERSION, [ScanItem(KIND_LANG, "m", "gui.m.joiner", "to")])
    row = db.list_entries(VERSION)[0][0]
    db.save_manual(row.id, " 到", propagate=False)
    before = db.list_entries(VERSION)[0][0]
    db.close()

    _scan_legacy_with_manual_rescan = env.tmp / "legacy.jar"
    with zipfile.ZipFile(_scan_legacy_with_manual_rescan, "w") as zf:
        zf.writestr("assets/m/lang/en_US.lang", LEGACY_EN)
    db = TranslationDB(env.db_path)
    db.ingest(
        VERSION,
        scan_jar(_scan_legacy_with_manual_rescan, ScanOptions(version=VERSION)).items,
    )
    after = {r.key: r for r in db.list_entries(VERSION)[0]}["gui.m.joiner"]
    db.close()
    assert after.id == before.id
    assert after.en_us == " to"
    assert (after.zh_tw, after.source, after.review_status) == (
        before.zh_tw,
        before.source,
        before.review_status,
    )

    inp = env.tmp / "in" / "assets" / "m" / "lang"
    inp.mkdir(parents=True)
    (inp / "en_us.lang").write_text(LEGACY_EN, encoding="utf-8")
    out = env.tmp / "out"
    list(
        merge_zhcn_to_zhtw_from_folder(
            str(env.tmp / "in"), str(out), only_process_lang=True
        )
    )
    target = next((out / "lang_output").rglob("zh_tw.*"))
    text = target.read_text(encoding="utf-8")
    tw = (
        json.loads(text)
        if target.suffix == ".json"
        else dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    )
    assert tw["gui.m.joiner"] == " 到"


def test_stage2_padded_read_failure_stays_inside_the_mod(env, monkeypatch):
    """第二次讀英文原樣值失敗時只影響該模組，其他模組照常輸出。"""
    from translation_tool.core import lang_merge_extracted_assets as stage2

    root = env.tmp / "lang_output"
    for modid in ("a", "b"):
        lang_dir = root / f"{modid}_extracted" / modid / "lang"
        lang_dir.mkdir(parents=True)
        (lang_dir / "en_us.lang").write_text(LEGACY_EN, encoding="utf-8")
        (lang_dir / "zh_tw.lang").write_text("item.m.sword=鐵劍\n", encoding="utf-8")
    original = stage2._merge_stage2_sources

    def flaky(modid, lang_code, paths, *, keep_value_padding=False):
        if keep_value_padding and modid == "a":
            raise OSError("檔案已被移走")
        return original(modid, lang_code, paths, keep_value_padding=keep_value_padding)

    monkeypatch.setattr(stage2, "_merge_stage2_sources", flaky)
    list(stage2.merge_extracted_to_assets(root, use_translation_db=False))
    assert (root / "assets" / "b" / "lang" / "zh_tw.json").exists()
    assert not (root / "assets" / "a" / "lang" / "zh_tw.json").exists()


def test_rescan_keeps_trimmed_source_when_translation_edges_differ(env):
    """既有譯文的前後空白與新寫法不同時不改存原樣寫法，輸出照舊由寬鬆比對補上空白。"""
    from translation_tool.translation_db.models import ScanItem
    from translation_tool.translation_db.resolver import TranslationResolver
    from translation_tool.translation_db.schema import KIND_LANG

    db = TranslationDB(env.db_path)
    db.ingest(VERSION, [ScanItem(KIND_LANG, "m", "gui.m.distance", "Distance:")])
    row = db.list_entries(VERSION)[0][0]
    db.save_manual(row.id, "距離：", propagate=False)
    before = TranslationResolver(db, VERSION).lookup(
        KIND_LANG, "m", "gui.m.distance", "Distance: "
    )
    db.ingest(VERSION, [ScanItem(KIND_LANG, "m", "gui.m.distance", "Distance: ")])
    after_row = db.list_entries(VERSION)[0][0]
    after = TranslationResolver(db, VERSION).lookup(
        KIND_LANG, "m", "gui.m.distance", "Distance: "
    )
    db.close()
    assert after_row.en_us == "Distance:"
    assert before.zh_tw == after.zh_tw == "距離： "


def test_rescan_checks_incoming_translation_edges_before_adopting(env):
    """這次掃描接著要寫入的譯文前後空白與新寫法不同時，也不改存原樣寫法。"""
    from translation_tool.translation_db.models import ScanItem
    from translation_tool.translation_db.resolver import TranslationResolver
    from translation_tool.translation_db.schema import KIND_LANG

    db = TranslationDB(env.db_path)
    db.ingest(VERSION, [ScanItem(KIND_LANG, "m", "gui.m.distance", "Distance:")])
    db.ingest(
        VERSION,
        [ScanItem(KIND_LANG, "m", "gui.m.distance", "Distance: ", zh_tw="距離：")],
    )
    row = db.list_entries(VERSION)[0][0]
    hit = TranslationResolver(db, VERSION).lookup(
        KIND_LANG, "m", "gui.m.distance", "Distance: "
    )
    db.close()
    assert row.en_us == "Distance:"
    assert hit.zh_tw == "距離： "


def _merge_legacy_joiner(env) -> str:
    inp = env.tmp / "in" / "assets" / "m" / "lang"
    inp.mkdir(parents=True)
    (inp / "en_us.lang").write_text(LEGACY_EN, encoding="utf-8")
    out = env.tmp / "out"
    list(
        merge_zhcn_to_zhtw_from_folder(
            str(env.tmp / "in"), str(out), only_process_lang=True
        )
    )
    target = next((out / "lang_output").rglob("zh_tw.*"))
    text = target.read_text(encoding="utf-8")
    tw = (
        json.loads(text)
        if target.suffix == ".json"
        else dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    )
    return tw["gui.m.joiner"]


def test_trimmed_target_match_keeps_its_translation_verbatim(env):
    """目標版本存的是修剪後的原文時逐字命中，譯文原樣輸出（不被寬鬆比對改寫前後空白）。"""
    from translation_tool.translation_db.models import ScanItem
    from translation_tool.translation_db.schema import KIND_LANG

    db = TranslationDB(env.db_path)
    db.ingest(VERSION, [ScanItem(KIND_LANG, "m", "gui.m.joiner", "to")])
    row = db.list_entries(VERSION)[0][0]
    db.save_manual(row.id, "到 ", propagate=False)
    db.close()
    assert _merge_legacy_joiner(env) == "到 "


def test_longer_rescued_fragment_keeps_edges_with_raised_threshold(env, monkeypatch):
    """短字串門檻調高後補回的較長片段（`` nand ``），AI 譯文寫回時也補回前後空白。"""
    from translation_tool.core.lm_format_policy import with_fragment_edges

    config = {
        "lm_translator": {"translator": {"skip_terms": [], "short_text_skip_len": 4}}
    }
    monkeypatch.setattr(lm_config_rules, "load_config_shared", lambda: config)
    lm_config_rules._RULES_CACHE.update(config=None, rules=None)
    item = {"path": "logic.nand", "text": " nand ", "_kind": "lang"}
    assert with_fragment_edges(item, "反及") == " 反及 "
    # 一般長度的文字不動
    plain = {"path": "gui.m.speed", "text": "Speed: ", "_kind": "lang"}
    assert with_fragment_edges(plain, "速度：") == "速度："


def test_fragment_edges_do_not_depend_on_current_threshold():
    """補回的片段不論目前的短字串門檻都補回前後空白；Unicode 空白也照原文。"""
    from translation_tool.core.lm_format_policy import with_fragment_edges

    nand = {"path": "logic.nand", "text": " nand ", "_kind": "lang"}
    assert with_fragment_edges(nand, "反及") == " 反及 "
    north = {"path": "gui.m.north", "text": "\u00a0N\u00a0", "_kind": "lang"}
    assert with_fragment_edges(north, "北") == "\u00a0北\u00a0"
    # 多個字的文字、帶標點的較長文字、非語言檔都不動
    for text in (" Iron Sword ", "Speed: "):
        item = {"path": "gui.m.x", "text": text, "_kind": "lang"}
        assert with_fragment_edges(item, "譯文") == "譯文"
    guide = {"path": "p", "text": " and ", "_kind": "patchouli"}
    assert with_fragment_edges(guide, "與") == "與"


def test_rescan_converts_each_simplified_translation_once(env):
    """重新掃描時每個只有簡中的項目只轉繁一次（原文寫法判斷與寫入共用結果）。"""
    from translation_tool.translation_db.models import ScanItem
    from translation_tool.translation_db.scan_ingest import (
        PreviewIngestTarget,
        group_scan_items,
        ingest_groups,
    )
    from translation_tool.translation_db.schema import KIND_LANG

    calls = []

    def convert(text):
        calls.append(text)
        return text

    items = [ScanItem(KIND_LANG, "m", "gui.m.a", "Apple", zh_cn="苹果")]
    target = PreviewIngestTarget(None, VERSION)
    ingest_groups(target, group_scan_items(items), convert)
    calls.clear()
    ingest_groups(target, group_scan_items(items), convert)
    assert calls == ["苹果"]


def test_stage2_raw_spellings_only_for_lang_sources(tmp_path):
    """同一個命名空間有 JSON 與 .lang 英文來源時，只有 .lang 勝出的鍵另外查原樣寫法。"""
    from translation_tool.core.lang_merge_extracted_assets import _merge_stage2_sources

    lang_dir = tmp_path / "m" / "lang"
    lang_dir.mkdir(parents=True)
    json_path = lang_dir / "en_us.json"
    json_path.write_text(json.dumps({"gui.m.json": " to "}), encoding="utf-8")
    lang_path = lang_dir / "en_us.lang"
    lang_path.write_text("gui.m.lang= to\n", encoding="utf-8")
    raw = _merge_stage2_sources(
        "m", "en_us", [json_path, lang_path], keep_value_padding=True
    )
    assert raw == {"gui.m.lang": " to"}


def test_rescued_duration_format_keeps_edges():
    """掃描補回的時間格式（短字串門檻調高時的 `` %1$ss ``）AI 譯文也補回前後空白。"""
    from translation_tool.core.lm_format_policy import with_fragment_edges

    item = {"path": "gui.m.duration.seconds", "text": " %1$ss ", "_kind": "lang"}
    assert with_fragment_edges(item, "%1$s秒") == " %1$s秒 "
    spaced = {"path": "gui.m.duration.seconds", "text": " %s s", "_kind": "lang"}
    assert with_fragment_edges(spaced, "%s 秒") == " %s 秒"


# --- 模組自帶中文 .lang 的拼句片段前後空白 -----------------------------------

FRAGMENT_EN = (
    "item.m.sword=Iron Sword\n"
    "gui.m.joiner= and \n"
    "gui.m.to= to\n"
    "gui.m.by=by \n"
    "gui.m.or= or \n"
    "gui.m.long=Hello there \n"
)
FRAGMENT_TW = (
    "item.m.sword=鐵劍\n"
    "gui.m.joiner= 與 \n"
    "gui.m.to= 到\n"
    "gui.m.by=由 \n"
    "gui.m.or=或\n"  # 作者刻意不加空白
    "gui.m.long= 你好 \n"  # 一般長句：維持修剪後的值
)
FRAGMENT_CN = FRAGMENT_TW.replace("與", "与").replace("鐵劍", "铁剑")
FRAGMENT_EXPECTED = {
    "item.m.sword": "鐵劍",
    "gui.m.joiner": " 與 ",
    "gui.m.to": " 到",
    "gui.m.by": "由 ",
    "gui.m.or": "或",
    "gui.m.long": "你好",
}


def _read_output(target: Path) -> dict:
    from translation_tool.core.lang_codec import parse_lang_text

    text = target.read_text(encoding="utf-8")
    if target.suffix == ".json":
        return json.loads(text)
    return parse_lang_text(text, keep_value_padding=True)


def _stage1(env, files: dict[str, str], *, use_db: bool | None = None) -> dict:
    inp = env.tmp / "in" / "assets" / "m" / "lang"
    inp.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (inp / name).write_text(text, encoding="utf-8")
    out = env.tmp / "out"
    list(
        merge_zhcn_to_zhtw_from_folder(
            str(env.tmp / "in"),
            str(out),
            only_process_lang=True,
            process_zh_cn=True,
            use_translation_db=use_db,
            translation_db_version=VERSION,
        )
    )
    target = next((out / "lang_output").rglob("zh_tw.*"), None)
    return _read_output(target) if target is not None else {}


def _stage2(env, files: dict[str, str]) -> dict:
    from translation_tool.core.lang_merge_extracted_assets import (
        merge_extracted_to_assets,
    )

    lang_dir = env.tmp / "lang_output" / "m_extracted" / "m" / "lang"
    lang_dir.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (lang_dir / name).write_text(text, encoding="utf-8")
    list(merge_extracted_to_assets(env.tmp / "lang_output", use_translation_db=False))
    target = env.tmp / "lang_output" / "assets" / "m" / "lang" / "zh_tw.json"
    return json.loads(target.read_text(encoding="utf-8"))


def _subset(tw: dict) -> dict:
    return {key: tw.get(key) for key in FRAGMENT_EXPECTED}


def test_jar_zh_tw_lang_fragment_padding_without_db(env):
    tw = _stage1(
        env, {"en_us.lang": FRAGMENT_EN, "zh_tw.lang": FRAGMENT_TW}, use_db=False
    )
    assert _subset(tw) == FRAGMENT_EXPECTED


def test_jar_zh_cn_lang_fragment_padding_after_conversion(env):
    tw = _stage1(
        env, {"en_us.lang": FRAGMENT_EN, "zh_cn.lang": FRAGMENT_CN}, use_db=False
    )
    assert _subset(tw) == FRAGMENT_EXPECTED


def test_jar_padding_kept_when_db_has_no_usable_translation(env):
    """資料庫開啟但沒有命中、或候選格式不合格時，仍採用模組自帶中文的前後空白。"""
    from translation_tool.translation_db.models import ScanItem
    from translation_tool.translation_db.schema import KIND_LANG

    db = TranslationDB(env.db_path)
    db.ingest(VERSION, [ScanItem(KIND_LANG, "m", "gui.m.to", " to")])
    row = db.list_entries(VERSION)[0][0]
    db.save_manual(row.id, " 到 %s", propagate=False)  # 多了 %s：品質把關拒絕
    db.close()
    tw = _stage1(
        env, {"en_us.lang": FRAGMENT_EN, "zh_tw.lang": FRAGMENT_TW}, use_db=True
    )
    assert _subset(tw) == FRAGMENT_EXPECTED


def test_jar_padding_does_not_override_existing_output(env):
    out_lang = env.tmp / "out" / "lang_output" / "assets" / "m" / "lang"
    out_lang.mkdir(parents=True)
    (out_lang / "zh_tw.json").write_text(
        json.dumps({"gui.m.joiner": "和"}, ensure_ascii=False), encoding="utf-8"
    )
    tw = _stage1(
        env, {"en_us.lang": FRAGMENT_EN, "zh_tw.lang": FRAGMENT_TW}, use_db=False
    )
    assert tw["gui.m.joiner"] == "和"


def test_stage2_zh_cn_lang_fragment_padding(env):
    tw = _stage2(env, {"en_us.lang": FRAGMENT_EN, "zh_cn.lang": FRAGMENT_CN})
    assert _subset(tw) == FRAGMENT_EXPECTED


def test_stage2_zh_tw_lang_padding_unchanged(env):
    tw = _stage2(env, {"en_us.lang": FRAGMENT_EN, "zh_tw.lang": FRAGMENT_TW})
    assert tw["gui.m.joiner"] == " 與 " and tw["gui.m.or"] == "或"


def test_stage2_json_winner_does_not_take_lang_padding(env):
    """同一個語系有 JSON 與 .lang：JSON 勝出的鍵不採 .lang 的前後空白。"""
    lang_dir = env.tmp / "lang_output" / "m_extracted" / "m" / "lang"
    lang_dir.mkdir(parents=True)
    # 檔名排序：en_us.json／zh_cn.json 先於 .lang，同鍵衝突時 JSON 勝出
    (lang_dir / "zh_cn.json").write_text(
        json.dumps({"gui.m.joiner": "与"}, ensure_ascii=False), encoding="utf-8"
    )
    tw = _stage2(env, {"en_us.lang": FRAGMENT_EN, "zh_cn.lang": FRAGMENT_CN})
    assert tw["gui.m.joiner"] == "與"
    assert tw["gui.m.to"] == " 到"


def test_keep_fragment_padding_ignores_read_order():
    from translation_tool.core.lang_merge_dict import keep_fragment_padding

    trimmed = {"a": "與", "b": "你好"}
    raw = {"a": " 與 ", "b": " 你好 "}
    english = {"a": " and ", "b": "Hello there "}
    assert keep_fragment_padding(trimmed, raw, english) == {"a": " 與 ", "b": "你好"}
    assert keep_fragment_padding(trimmed, raw, {}) == trimmed


# --- 跨版本沿用：依目前實際原文調整片段前後空白 -------------------------------


def _version_rows(env, rows):
    from translation_tool.translation_db.models import ScanItem
    from translation_tool.translation_db.schema import KIND_LANG

    db = TranslationDB(env.db_path)
    # 目標版本要在資料庫版本清單中，語系合併才會使用資料庫
    db.ingest(VERSION, [ScanItem(KIND_LANG, "other", "item.other", "Other Item")])
    for version, en, zh in rows:
        db.ingest(version, [ScanItem(KIND_LANG, "m", "gui.m.joiner", en)])
        row = next(r for r in db.list_entries(version)[0] if r.key == "gui.m.joiner")
        db.save_manual(row.id, zh, propagate=False)
    stored = {
        version: [
            (r.en_us, r.zh_tw, r.review_status) for r in db.list_entries(version)[0]
        ]
        for version, _en, _zh in rows
    }
    db.close()
    return stored


def _joiner_output(env, en_value: str) -> str:
    tw = _stage1(env, {"en_us.lang": f"gui.m.joiner={en_value}\n"}, use_db=True)
    return tw["gui.m.joiner"]


def test_cross_version_trimmed_source_follows_actual_padding(env):
    before = _version_rows(env, [("1.20.1", "and", "與")])
    assert _joiner_output(env, " and ") == " 與 "
    after = _version_rows(env, [])
    db = TranslationDB(env.db_path)
    stored = [(r.en_us, r.zh_tw, r.review_status) for r in db.list_entries("1.20.1")[0]]
    db.close()
    assert stored == before["1.20.1"] and after == {}


def test_cross_version_padded_source_follows_unpadded_actual(env):
    _version_rows(env, [("1.20.1", " and ", " 與 ")])
    assert _joiner_output(env, "and") == "與"


def test_cross_version_same_edges_keep_deliberate_translation(env):
    _version_rows(env, [("1.20.1", " and ", "與")])
    assert _joiner_output(env, " and ") == "與"


def test_target_loose_hit_still_wins_over_cross_version_exact(env):
    _version_rows(env, [(VERSION, "And", "以及"), ("1.20.1", "and", "與")])
    assert _joiner_output(env, " and ") == " 以及 "


def test_cross_version_disabled_does_not_borrow(env, monkeypatch):
    _version_rows(env, [("1.20.1", "and", "與")])
    settings = DbSettings(path=str(env.db_path), version=VERSION, cross_version=False)
    monkeypatch.setattr(lang_merge_db, "load_db_settings", lambda: settings)
    tw = _stage1(env, {"en_us.lang": "gui.m.joiner= and \n"}, use_db=True)
    assert "gui.m.joiner" not in tw


def test_cross_version_format_mismatch_is_rejected(env):
    _version_rows(env, [("1.20.1", "and", "與 %s")])
    tw = _stage1(env, {"en_us.lang": "gui.m.joiner= and \n"}, use_db=True)
    assert "gui.m.joiner" not in tw
