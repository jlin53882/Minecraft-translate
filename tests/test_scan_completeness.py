"""掃描完整性：讀不到的語系檔要被指出，模組自行載入的內嵌 jar 要被讀取。"""

from __future__ import annotations

import json
import re
import zipfile
import zlib

import pytest

from tests.test_nested_jar_pipeline import _outer_jar, _zip_bytes
from translation_tool.translation_db.scanner import (
    ScanOptions,
    scan_folder_generator,
    scan_jar,
)

_LANG = json.dumps({"item.demo.gem": "Shiny Gem"})
_SERVICE = "META-INF/services/net.neoforged.neoforgespi.locating.IModFileReader"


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


def _constant(text: str) -> bytes:
    """類別檔常數池的字串：標記、兩位元組長度、內容。"""
    return b"\x01" + len(text).to_bytes(2, "big") + text.encode()


def _addon(*, mentions: str = "/META-INF/addon/overlay.jar", service=_SERVICE):
    """宣告載入服務的外層 jar 內容；``mentions`` 是載入類別常數池裡的文字。"""
    return {
        service: "demo.boot.OverlayReader # comment",
        "demo/boot/OverlayReader.class": b"\xca\xfe\xba\xbe" + _constant(mentions),
        "META-INF/addon/overlay.jar": _nested(),
    }


def _write(path, members):
    path.write_bytes(_zip_bytes(members))
    return path


def _keys(jar, **options):
    return [item.key for item in scan_jar(jar, ScanOptions("1.21.1", **options)).items]


def test_jar_loaded_by_a_declared_loader_service_is_scanned(tmp_path):
    jar = _write(tmp_path / "addon.jar", _addon())
    assert _keys(jar) == ["item.demo.gem"]
    assert not _keys(jar, scan_nested=False)


@pytest.mark.parametrize(
    "members",
    [
        _addon(mentions="another.jar"),
        _addon(mentions="my-overlay.jar"),
        _addon(mentions="/overlay.jar.sha256"),
        _addon(mentions="META-INF/other/overlay.jar"),
        _addon(mentions="jar:META-INF/overlay.jar!/assets"),
        _addon(service="META-INF/services/java.sql.Driver"),
        {**_addon(), "META-INF/addon/overlay.jar": b"not a zip"},
    ],
    ids=[
        "not-mentioned",
        "suffix",
        "prefix",
        "other-directory",
        "other-directory-in-url",
        "other-service",
        "damaged",
    ],
)
def test_other_bundled_jars_are_not_scanned(tmp_path, members):
    assert not _keys(_write(tmp_path / "addon.jar", members))


@pytest.mark.parametrize(
    "mentions",
    [
        "overlay.jar",
        "/overlay.jar",
        "addon/overlay.jar",
        "META-INF/addon/overlay.jar!/" + "x" * 40,
        "\x01/overlay.jar",
    ],
)
def test_ways_a_loader_may_name_its_jar(tmp_path, mentions):
    jar = _write(tmp_path / "addon.jar", _addon(mentions=mentions))
    assert _keys(jar) == ["item.demo.gem"]


def test_uppercase_extension_is_recognised(tmp_path):
    members = _addon(mentions="META-INF/addon/overlay.JAR")
    members["META-INF/addon/overlay.JAR"] = members.pop("META-INF/addon/overlay.jar")
    assert _keys(_write(tmp_path / "addon.jar", members)) == ["item.demo.gem"]


def test_declared_loader_class_missing_from_the_jar_is_reported(tmp_path):
    members = _addon()
    del members["demo/boot/OverlayReader.class"]
    result = scan_jar(_write(tmp_path / "addon.jar", members), ScanOptions("1.21.1"))
    assert result.loader_unchecked == ["addon.jar!demo/boot/OverlayReader.class"]


def test_library_next_to_a_self_loaded_jar_is_not_scanned(tmp_path):
    members = _addon() | {"META-INF/libs/library.jar": _nested("library")}
    result = scan_jar(_write(tmp_path / "addon.jar", members), ScanOptions("1.21.1"))
    assert result.nested_jars == 1
    assert {item.mod_id for item in result.items} == {"demo"}


def test_loader_service_of_a_nested_mod_is_honoured(tmp_path):
    members = {"META-INF/jarjar/addon.jar": _zip_bytes(_addon())}
    assert _keys(_write(tmp_path / "outer.jar", members)) == ["item.demo.gem"]


def test_extraction_browser_finds_the_same_jar(tmp_path):
    from translation_tool.utils.jar_browser import _scan_single_jar_detailed

    jar = _write(tmp_path / "addon.jar", _addon())
    details = _scan_single_jar_detailed(jar, [r"assets/.+/lang/en_us\.json"])
    assert "assets/demo/lang/en_us.json" in repr(details)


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


def test_declared_provider_is_read_before_the_class_limit(tmp_path):
    fillers = {f"demo/boot/A{index:03}.class": b"x" for index in range(80)}
    assert _keys(_write(tmp_path / "addon.jar", fillers | _addon())) == [
        "item.demo.gem"
    ]


def test_unreadable_loader_class_keeps_other_findings_and_is_reported(
    tmp_path, monkeypatch
):
    from translation_tool.utils import nested_archive

    monkeypatch.setattr(nested_archive, "_MAX_CLASS_BYTES", 200)
    members = _addon() | {
        "demo/boot/Big.class": b"x" * 500,
        "META-INF/libs/library.jar": _nested("library"),
    }
    result = scan_jar(_write(tmp_path / "addon.jar", members), ScanOptions("1.21.1"))
    assert [item.key for item in result.items] == ["item.demo.gem"]
    assert any("Big.class" in issue["source_member"] for issue in result.issues)


def test_same_named_archives_need_a_distinguishing_path(tmp_path):
    members = _addon() | {"META-INF/libs/overlay.jar": _nested("library")}
    assert _keys(_write(tmp_path / "addon.jar", members)) == ["item.demo.gem"]
    bare = _addon(mentions="overlay.jar") | {
        "META-INF/libs/overlay.jar": _nested("library")
    }
    assert _keys(_write(tmp_path / "bare.jar", bare)) == []


def test_unreadable_service_file_does_not_hide_other_services(tmp_path, monkeypatch):
    from translation_tool.utils import nested_archive

    monkeypatch.setattr(nested_archive, "_MAX_SERVICE_BYTES", 200)
    services = "META-INF/services/net.neoforged.neoforgespi.locating."
    members = _addon() | {services + "IModLocator": b"#" * 500}
    result = scan_jar(_write(tmp_path / "addon.jar", members), ScanOptions("1.21.1"))
    assert [item.key for item in result.items] == ["item.demo.gem"]
    assert any("IModLocator" in item["source_member"] for item in result.issues)


def test_class_limit_is_reported_when_an_archive_stays_unresolved(tmp_path):
    fillers = {f"demo/boot/A{index:03}.class": b"x" for index in range(80)}
    members = fillers | _addon(mentions="other.jar")
    result = scan_jar(_write(tmp_path / "addon.jar", members), ScanOptions("1.21.1"))
    assert any("未檢查" in item["detail"] for item in result.issues)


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


def test_unreadable_loader_is_not_counted_as_a_skipped_jar(tmp_path, monkeypatch):
    from translation_tool.utils import nested_archive
    from translation_tool.utils.jar_browser import scan_jars

    monkeypatch.setattr(nested_archive, "_MAX_SERVICE_BYTES", 200)
    services = "META-INF/services/net.neoforged.neoforgespi.locating."
    members = _addon() | {services + "IModLocator": b"#" * 500}
    jar = _write(tmp_path / "addon.jar", members)
    result = scan_jar(jar, ScanOptions("1.21.1"))
    assert (result.skipped_nested, len(result.loader_unchecked)) == (0, 1)
    assert [i["reason"] for i in result.issues] == ["nested_loader_unreadable"]
    scanned = scan_jars(tmp_path, [re.compile("en_us")])
    assert scanned.skipped_nested[jar] == 0
    assert scanned.loader_unchecked[jar] == 1
    assert jar in scanned.partial_jars


def test_corrupt_compressed_data_only_skips_the_nested_jar(tmp_path, monkeypatch):
    from translation_tool.translation_db import scanner

    original = scanner._read_json_member

    def read(zf, budget, member):
        if member and "demo" in member:
            raise zlib.error("invalid block type")
        return original(zf, budget, member)

    monkeypatch.setattr(scanner, "_read_json_member", read)
    members = _addon() | {"assets/good/lang/en_us.json": _LANG}
    jar = _write(tmp_path / "addon.jar", members)
    result = scan_jar(jar, ScanOptions("1.21.1"))
    assert not result.error
    assert [item.mod_id for item in result.items] == ["good"]
    assert result.skipped_nested == 1


def test_items_of_a_nested_jar_that_fails_midway_are_discarded(tmp_path, monkeypatch):
    from translation_tool.translation_db import scanner

    original = scanner._read_json_member

    def read(zf, budget, member):
        if member and "/zz/" in member:
            raise zlib.error("invalid block type")
        return original(zf, budget, member)

    monkeypatch.setattr(scanner, "_read_json_member", read)
    nested = _zip_bytes(
        {"assets/aa/lang/en_us.json": _LANG, "assets/zz/lang/en_us.json": _LANG}
    )
    members = {
        "META-INF/jarjar/inner.jar": nested,
        "assets/good/lang/en_us.json": _LANG,
    }
    result = scan_jar(_write(tmp_path / "a.jar", members), ScanOptions("1.21.1"))
    assert [item.mod_id for item in result.items] == ["good"]
    assert result.skipped_nested == 1


def test_loader_classes_are_not_read_after_all_archives_are_found(
    tmp_path, monkeypatch
):
    from translation_tool.utils import nested_archive

    read = []
    original = nested_archive.read_limited

    def record(archive, member, **kwargs):
        read.append(str(getattr(member, "filename", member)))
        return original(archive, member, **kwargs)

    monkeypatch.setattr(nested_archive, "read_limited", record)
    fillers = {f"demo/boot/A{index:03}.class": b"x" for index in range(80)}
    jar = _write(tmp_path / "addon.jar", fillers | _addon())
    assert _keys(jar) == ["item.demo.gem"]
    assert not any("/A0" in name for name in read)


def test_preview_reports_unreadable_loader(tmp_path, monkeypatch):
    from translation_tool.core.jar_processor import preview_extraction_generator
    from translation_tool.utils import nested_archive

    monkeypatch.setattr(nested_archive, "_MAX_SERVICE_BYTES", 200)
    services = "META-INF/services/net.neoforged.neoforgespi.locating."
    _write(tmp_path / "a.jar", _addon() | {services + "IModLocator": b"#" * 500})
    *_, last = preview_extraction_generator(str(tmp_path), "lang")
    assert last["result"]["partial_jars"][0]["loader_unchecked"] == 1
