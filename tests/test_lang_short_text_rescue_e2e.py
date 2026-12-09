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
