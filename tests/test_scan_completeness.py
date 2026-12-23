"""掃描完整性：讀不到的語系檔要被指出，模組自行載入的內嵌 jar 要被讀取。"""

from __future__ import annotations

import json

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


def test_jar_loaded_by_a_declared_loader_service_is_scanned(tmp_path):
    jar = _outer_jar(
        tmp_path / "addon.jar",
        direct={_SERVICE: "demo.OverlayReader"},
        nested={"META-INF/addon/overlay.jar": _nested()},
    )
    result = scan_jar(jar, ScanOptions("1.21.1"))
    assert result.nested_jars == 1
    assert [item.key for item in result.items] == ["item.demo.gem"]


def test_bundled_library_without_loader_service_is_not_scanned(tmp_path):
    jar = _outer_jar(
        tmp_path / "addon.jar",
        direct={"META-INF/services/java.sql.Driver": "demo.Driver"},
        nested={"META-INF/libs/library.jar": _nested()},
    )
    result = scan_jar(jar, ScanOptions("1.21.1"))
    assert result.nested_jars == 0 and not result.items


def test_loader_service_does_not_open_jars_outside_meta_inf(tmp_path):
    jar = _outer_jar(
        tmp_path / "addon.jar",
        direct={_SERVICE: "demo.OverlayReader"},
        nested={"data/demo/sample.jar": _nested()},
    )
    assert scan_jar(jar, ScanOptions("1.21.1")).nested_jars == 0


def test_loader_service_nested_scan_can_be_turned_off(tmp_path):
    jar = _outer_jar(
        tmp_path / "addon.jar",
        direct={_SERVICE: "demo.OverlayReader"},
        nested={"META-INF/addon/overlay.jar": _nested()},
    )
    assert not scan_jar(jar, ScanOptions("1.21.1", scan_nested=False)).items
