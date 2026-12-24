"""掃描完整性：讀不到的語系檔要被指出，模組自行載入的內嵌 jar 要被讀取。"""

from __future__ import annotations

import json
import re
import zipfile

import pytest

from tests.test_nested_jar_pipeline import _outer_jar, _zip_bytes
from translation_tool.translation_db.scanner import (
    ScanOptions,
    scan_folder_generator,
    scan_jar,
)
from translation_tool.utils.jar_browser import scan_jars

_LANG = json.dumps({"item.demo.gem": "Shiny Gem"})


def _nested(namespace: str = "demo") -> bytes:
    return _zip_bytes({f"assets/{namespace}/lang/en_us.json": _LANG})


@pytest.mark.parametrize("body", ["{ broken", '["not", "an", "object"]'])
def test_unparsable_lang_is_reported_and_the_rest_is_kept(tmp_path, body):
    jar = _outer_jar(
        tmp_path / "a.jar",
        direct={
            "assets/bad/lang/en_us.json": body,
            "assets/good/lang/en_us.json": _LANG,
        },
    )
    result = scan_jar(jar, ScanOptions("1.21.1"))
    assert [item.mod_id for item in result.items] == ["good"]
    assert result.unparsed_lang == ["assets/bad/lang/en_us.json"]
    assert [issue["reason"] for issue in result.issues] == ["invalid_lang_json"]


def test_unparsable_translation_is_reported_but_english_is_kept(tmp_path):
    jar = _outer_jar(
        tmp_path / "a.jar",
        direct={
            "assets/demo/lang/en_us.json": _LANG,
            "assets/demo/lang/zh_tw.json": "{",
        },
    )
    result = scan_jar(jar, ScanOptions("1.21.1"))
    assert len(result.items) == 1
    assert result.unparsed_lang == ["assets/demo/lang/zh_tw.json"]


def test_folder_report_counts_unparsable_lang(tmp_path):
    _outer_jar(tmp_path / "a.jar", direct={"assets/bad/lang/en_us.json": "{"})
    report = None
    logs = []
    for update in scan_folder_generator(
        None, tmp_path, ScanOptions("1.21.1", dry_run=True)
    ):
        logs.append(update.get("log") or "")
        report = update.get("report") or report
    assert report.as_dict()["unparsed_lang"] == 1
    assert report.partial_jars == 1 and not report.jars_failed
    assert any("1 個語系檔無法解析" in log for log in logs)


def test_valid_lang_has_no_issue(tmp_path):
    jar = _outer_jar(tmp_path / "a.jar", direct={"assets/demo/lang/en_us.json": _LANG})
    result = scan_jar(jar, ScanOptions("1.21.1"))
    assert not result.unparsed_lang and not result.issues


def _write(path, members):
    path.write_bytes(_zip_bytes(members))
    return path


def test_every_unreadable_language_file_of_a_group_is_reported(tmp_path):
    names = [f"assets/demo/lang/{name}.json" for name in ("en_us", "zh_tw", "zh_cn")]
    jar = _outer_jar(tmp_path / "a.jar", direct=dict.fromkeys(names, "{ broken"))
    assert sorted(scan_jar(jar, ScanOptions("1.21.1")).unparsed_lang) == sorted(names)


def test_groups_without_english_still_report_unreadable_translations(tmp_path):
    jar = _outer_jar(tmp_path / "a.jar", direct={"assets/demo/lang/zh_tw.json": "{"})
    result = scan_jar(jar, ScanOptions("1.21.1"))
    assert result.unparsed_lang == ["assets/demo/lang/zh_tw.json"]


def test_oversized_unused_translation_does_not_drop_other_content(
    tmp_path, monkeypatch
):
    from translation_tool.translation_db import scanner

    original = scanner._read_json_member

    def read(zf, budget, member):
        if member and member.endswith("bad/lang/zh_tw.json"):
            raise scanner.ZipSizeError("too large")
        return original(zf, budget, member)

    monkeypatch.setattr(scanner, "_read_json_member", read)
    jar = _outer_jar(
        tmp_path / "a.jar",
        direct={
            "assets/bad/lang/en_us.json": "{",
            "assets/bad/lang/zh_tw.json": "{}",
            "assets/good/lang/en_us.json": _LANG,
        },
    )
    result = scan_jar(jar, ScanOptions("1.21.1"))
    assert [item.mod_id for item in result.items] == ["good"]
    assert result.unparsed_lang == ["assets/bad/lang/en_us.json"]
    assert [i["source_member"] for i in _unchecked(result)] == [
        "assets/bad/lang/zh_tw.json"
    ]


def _unused_jar(path, count=1):
    direct = {
        f"assets/a{index}/lang/zh_tw.json": '{"k": "' + "字" * 100 + '"}'
        for index in range(count)
    }
    return _outer_jar(path, direct=direct | {"assets/good/lang/en_us.json": _LANG})


def _unchecked(result):
    return [i for i in result.issues if i["reason"] == "unused_lang_not_checked"]


def test_unused_translation_checks_share_one_separate_budget(tmp_path, monkeypatch):
    """檢查額度由整個 jar 共用；用完時只記錄「未檢查」，不算 JSON 錯誤，也不影響匯入。"""
    from translation_tool.translation_db import scanner

    monkeypatch.setattr(scanner, "_UNUSED_CHECK_BYTES", 700)
    result = scan_jar(_unused_jar(tmp_path / "a.jar", 5), ScanOptions("1.21.1"))
    assert [item.mod_id for item in result.items] == ["good"]
    assert len(_unchecked(result)) == len(result.unchecked_lang) == 3
    assert result.unparsed_lang == []


def test_unchecked_translations_make_the_jar_partial(tmp_path, monkeypatch):
    from translation_tool.translation_db import scanner

    monkeypatch.setattr(scanner, "_UNUSED_CHECK_BYTES", 700)
    _unused_jar(tmp_path / "a.jar", 5)
    updates = list(
        scan_folder_generator(None, tmp_path, ScanOptions("1.21.1", dry_run=True))
    )
    reports = [update["report"] for update in updates if update.get("report")]
    assert reports[-1].partial_jars == 1 and not reports[-1].jars_failed
    logs = "".join(update.get("log") or "" for update in updates)
    assert "3 個沒有對應英文的語系檔未能檢查內容" in logs


def test_damaged_unused_translation_does_not_fail_the_jar(tmp_path):
    jar = _unused_jar(tmp_path / "a.jar")
    with zipfile.ZipFile(jar) as archive:
        info = archive.getinfo("assets/a0/lang/zh_tw.json")
        offset = info.header_offset + 30 + len(info.filename)
    data = bytearray(jar.read_bytes())
    data[offset + info.compress_size // 2] ^= 0xFF
    jar.write_bytes(data)
    result = scan_jar(jar, ScanOptions("1.21.1"))
    assert not result.error
    assert [item.mod_id for item in result.items] == ["good"]
    assert len(_unchecked(result)) == 1


_OVERLAY = "META-INF/fluxnetworks-ultimate-addon/fluxnetworks-overlay.jar"


@pytest.mark.parametrize(
    ("member", "found"),
    [(_OVERLAY, True), ("META-INF/libs/library.jar", False)],
)
def test_listed_self_loaded_jar_is_read_by_scan_and_extraction(tmp_path, member, found):
    jar = _write(tmp_path / "addon.jar", {member: _nested()})
    result = scan_jar(jar, ScanOptions("1.21.1"))
    assert [item.key for item in result.items] == ["item.demo.gem"] * found
    scanned = scan_jars(tmp_path, [re.compile("en_us")])
    assert list(scanned.get(jar, {})) == ["assets/demo/lang/en_us.json"] * found


def test_self_loaded_jar_is_ignored_when_nested_scanning_is_off(tmp_path):
    jar = _write(tmp_path / "addon.jar", {_OVERLAY: _nested()})
    assert not scan_jar(jar, ScanOptions("1.21.1", scan_nested=False)).items
