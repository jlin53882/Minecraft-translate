"""外語來源的 KubeJS 語系鍵，模組本身已有繁中時不寫進 overlay。"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from translation_tool.translation_db.models import ScanItem
from translation_tool.translation_db.pack_output import (
    PackOutputError,
    export_pack_overlay,
)
from translation_tool.translation_db.pack_sources import scan_pack_sources
from translation_tool.translation_db.repository import TranslationDB
from translation_tool.translation_db.schema import KIND_LANG

_VERSION = "1.21.1"


def _write_lang(root: Path, locale: str, values: dict[str, str]) -> Path:
    path = root / "kubejs" / "assets" / "demo" / "lang" / f"{locale}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values, ensure_ascii=False), encoding="utf-8")
    return path


def _export(
    tmp_path: Path,
    locale: str,
    source_values: dict[str, str],
    mod_items: list[ScanItem],
    *,
    existing_zh_tw: dict[str, str] | None = None,
    changed_source: dict[str, str] | None = None,
    on_progress: Callable[[str], None] | None = None,
):
    """匯入來源語系與模組條目、把每個 KubeJS 條目翻成「譯 <key>」後輸出。"""
    root = tmp_path / "pack"
    _write_lang(root, locale, source_values)
    db = TranslationDB(tmp_path / "translation.db")
    messages: list[str] = []
    try:
        scan = scan_pack_sources(root, _VERSION)
        db.ingest(_VERSION, scan.items)
        if mod_items:
            db.ingest(_VERSION, mod_items)
        for entry_id, key in db._q(
            "SELECT id, key FROM entry WHERE kind='kubejs_lang'"
        ):
            db.save_manual(entry_id, f"譯 {key}", propagate=False)
        if existing_zh_tw is not None:
            # 匯入之後才放的檔案：只當輸出基底，不參與本次條目。
            _write_lang(root, "zh_tw", existing_zh_tw)
        if changed_source is not None:
            _write_lang(root, locale, changed_source)
        output = tmp_path / "overlay"

        def record(message: str) -> None:
            messages.append(message)
            if on_progress is not None:
                on_progress(message)

        report = export_pack_overlay(
            db,
            root,
            _VERSION,
            output,
            pack_scope=scan.pack_scope,
            progress=record,
        )
    finally:
        db.close()
    target = output / "kubejs" / "assets" / "demo" / "lang" / "zh_tw.json"
    written = (
        json.loads(target.read_text(encoding="utf-8")) if target.exists() else None
    )
    return report, written, messages


def _mod(key: str, zh_tw: str, en_us: str = "West") -> ScanItem:
    return ScanItem(KIND_LANG, "demo", key, en_us, zh_tw=zh_tw)


def test_foreign_source_skips_only_keys_the_mod_already_translates(tmp_path: Path):
    report, written, messages = _export(
        tmp_path,
        "pt_br",
        {"demo.west": "O", "demo.untranslated": "Sul", "demo.pack_only": "Meu"},
        [_mod("demo.west", "西"), _mod("demo.untranslated", "", "South")],
    )

    assert report.ok
    assert written == {
        "demo.untranslated": "譯 demo.untranslated",
        "demo.pack_only": "譯 demo.pack_only",
    }
    assert report.mod_provided_skipped == 1
    assert report.mod_provided_retained == 0
    assert report.entries_applied == 2
    assert any("不覆蓋：1 個鍵" in message for message in messages)


def test_empty_english_mod_entry_still_counts_as_provided(tmp_path: Path):
    report, written, _messages = _export(
        tmp_path, "pt_br", {"demo.west": "O"}, [_mod("demo.west", "西", en_us="")]
    )

    assert report.ok
    assert written is None
    assert report.mod_provided_skipped == 1


def test_untranslated_copy_of_english_does_not_count_as_provided(tmp_path: Path):
    report, written, _messages = _export(
        tmp_path, "pt_br", {"demo.west": "O"}, [_mod("demo.west", "West")]
    )

    assert written == {"demo.west": "譯 demo.west"}
    assert report.mod_provided_skipped == 0


def test_english_source_is_written_even_when_mod_translates_key(tmp_path: Path):
    report, written, _messages = _export(
        tmp_path, "en_us", {"demo.west": "Pack West"}, [_mod("demo.west", "西")]
    )

    assert written == {"demo.west": "譯 demo.west"}
    assert report.mod_provided_skipped == 0


def test_existing_pack_zh_tw_is_kept_and_reported(tmp_path: Path):
    report, written, messages = _export(
        tmp_path,
        "pt_br",
        {"demo.west": "O", "demo.pack_only": "Meu"},
        [_mod("demo.west", "西")],
        existing_zh_tw={"demo.west": "的"},
    )

    assert written == {"demo.west": "的", "demo.pack_only": "譯 demo.pack_only"}
    assert report.mod_provided_skipped == 1
    assert report.mod_provided_retained == 1
    assert any("先從模組包刪除" in message for message in messages)


def test_stale_source_blocks_publish_even_when_every_key_is_skipped(tmp_path: Path):
    with pytest.raises(PackOutputError, match="stale="):
        _export(
            tmp_path,
            "pt_br",
            {"demo.west": "O"},
            [_mod("demo.west", "西")],
            changed_source={"demo.west": "O", "demo.new": "Novo"},
        )

    assert not (tmp_path / "overlay").exists()


def test_retained_keys_are_reported_when_the_whole_file_is_skipped(tmp_path: Path):
    report, written, messages = _export(
        tmp_path,
        "pt_br",
        {"demo.west": "O"},
        [_mod("demo.west", "西")],
        existing_zh_tw={"demo.west": "的", "demo.custom": "自訂"},
    )

    assert report.ok
    assert written is None
    assert report.mod_provided_retained == 1
    assert any("先從模組包刪除" in message for message in messages)


def test_unreadable_zh_tw_of_a_skipped_file_does_not_block_publish(tmp_path: Path):
    broken = tmp_path / "pack" / "kubejs" / "assets" / "demo" / "lang" / "zh_tw.json"

    def break_zh_tw(message: str) -> None:
        # 來源驗證之後、計算保留鍵之前才放入壞檔。
        if "來源檔驗證通過" in message:
            broken.write_text("{", encoding="utf-8")

    report, written, messages = _export(
        tmp_path,
        "pt_br",
        {"demo.west": "O"},
        [_mod("demo.west", "西")],
        on_progress=break_zh_tw,
    )

    assert report.ok
    assert written is None
    assert report.mod_provided_retained == 0
    assert report.mod_provided_unchecked == ["kubejs/assets/demo/lang/zh_tw.json"]
    assert any("無法讀取" in message for message in messages)


def test_partial_output_skips_only_the_file_whose_zh_tw_is_unreadable(tmp_path: Path):
    root = tmp_path / "pack"
    _write_lang(root, "pt_br", {"demo.west": "O", "demo.pack_only": "Meu"})
    script = root / "kubejs/client_scripts/tip.js"
    script.parent.mkdir(parents=True)
    script.write_text(
        "ItemEvents.tooltip(event => {\n"
        "  event.add('demo:x', Text.of('Good tip'));\n"
        "});\n",
        encoding="utf-8",
    )
    with closing(TranslationDB(tmp_path / "translation.db")) as db:
        db.ingest("1.21.1", scan_pack_sources(root, "1.21.1").items)
        for (entry_id,) in db._conn.execute("SELECT id FROM entry").fetchall():
            db.save_manual(entry_id, f"譯 {entry_id}", propagate=False)
        db.ingest("1.21.1", [_mod("demo.west", "西")])
        broken = root / "kubejs/assets/demo/lang/zh_tw.json"

        def break_zh_tw(message: str) -> None:
            if "來源檔驗證通過" in message:
                broken.write_text("{", encoding="utf-8")

        report = export_pack_overlay(
            db,
            root,
            "1.21.1",
            tmp_path / "out",
            allow_partial=True,
            progress=break_zh_tw,
        )
    assert report.mod_provided_skipped == 1
    assert [group.target for group in report.skipped_groups] == [
        "kubejs/assets/demo/lang/zh_tw.json"
    ]
    assert (tmp_path / "out-partial/kubejs/client_scripts/tip.js").is_file()
