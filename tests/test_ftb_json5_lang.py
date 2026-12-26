"""FTB Quests 的 JSON5 語系檔：掃描、輸出與重掃描；任務本體只提示、不回寫。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from translation_tool.plugins.ftbquests.ftbquests_json5 import (
    has_inline_text,
    parse_json5,
)
from translation_tool.translation_db import TranslationDB
from translation_tool.translation_db.pack_archive import (
    extract_pack_members,
    zip_pack_scope,
)
from translation_tool.translation_db.pack_output import export_pack_overlay
from translation_tool.translation_db.pack_sources import scan_pack_sources

VERSION = "26.1"
ENGLISH = """{
  // written by FTB Quests
  "quest.1A.title": "First, steps: {go}",
  "quest.1A.quest_desc": [
    "Make a &6Hammer&r, then",
    "",
    "say \\"hi\\" // not a comment",
  ],
  "quest.1A.quest_subtitle": "Untranslated line",
  "quest.1B.quest_desc": ["One\\n\\nTwo", "{image:x}", "Three"],
}
"""
CHINESE = {
    "First, steps: {go}": "第一步：{go}",
    'Make a &6Hammer&r, then\nsay "hi" // not a comment': (
        '製作&6錘子&r，然後\n說 "嗨" // 不是註解'
    ),
    "One\n\nTwo\nThree": "一\n\n二\n三",
}
LANG = "config/ftbquests/quests/lang"


@pytest.fixture
def pack(tmp_path):
    root = tmp_path / "pack"
    quests = root / "config/ftbquests/quests"
    (quests / "lang/en_us/chapters").mkdir(parents=True)
    (quests / "lang/en_us/chapters/one.json5").write_text(ENGLISH, encoding="utf-8")
    (quests / "chapters").mkdir()
    (quests / "chapters/one.json5").write_text(
        '{ id: "1A", x: 0.5, tasks: [ { type: "item", count: 2, }, ], }',
        encoding="utf-8",
    )
    return root


@pytest.fixture
def db(tmp_path):
    database = TranslationDB(tmp_path / "json5.db")
    yield database
    database.close()


def _translate(db, root):
    scan = scan_pack_sources(root, VERSION)
    db.ingest(VERSION, scan.items)
    for row in db.list_entries(VERSION, limit=None)[0]:
        if row.en_us in CHINESE:
            db.save_manual(row.id, CHINESE[row.en_us], propagate=False)
    return scan


def _output(root: Path, name="zh_tw/chapters/one.json5"):
    return json.loads((root / LANG / name).read_text(encoding="utf-8"))


def test_scan_reads_the_language_file_without_a_warning(pack):
    scan = scan_pack_sources(pack, VERSION)
    assert not scan.issues
    assert {item.key.split("|", 1)[1]: item.en_us for item in scan.items} == {
        "lang:quest.1A.title": "First, steps: {go}",
        "lang:quest.1A.quest_desc": (
            'Make a &6Hammer&r, then\nsay "hi" // not a comment'
        ),
        "lang:quest.1A.quest_subtitle": "Untranslated line",
        "lang:quest.1B.quest_desc": "One\n\nTwo\nThree",
    }


def test_output_is_a_new_language_file_with_the_same_structure(pack, db, tmp_path):
    _translate(db, pack)
    out = tmp_path / "out"
    export_pack_overlay(db, pack, VERSION, out)

    assert _output(out) == {
        "quest.1A.title": "第一步：{go}",
        "quest.1A.quest_desc": [
            "製作&6錘子&r，然後",
            "",
            '說 "嗨" // 不是註解',
        ],
        "quest.1A.quest_subtitle": "Untranslated line",
        "quest.1B.quest_desc": ["一\n\n二", "{image:x}", "三"],
    }
    assert not list(out.rglob("chapters/one.json5"))[1:]  # 任務本體不輸出
    assert (pack / LANG / "en_us/chapters/one.json5").read_text("utf-8") == ENGLISH


def test_untranslated_keys_missing_from_the_existing_file_are_filled(
    pack, db, tmp_path
):
    target = pack / LANG / "zh_tw/chapters/one.json5"
    target.parent.mkdir(parents=True)
    target.write_text('{ "quest.9.title": "其他" }', encoding="utf-8")
    _translate(db, pack)
    out = tmp_path / "out"
    export_pack_overlay(db, pack, VERSION, out)

    assert _output(out)["quest.1A.quest_subtitle"] == "Untranslated line"


def test_existing_chinese_lines_are_kept_and_rescanned(pack, db, tmp_path):
    target = pack / LANG / "zh_tw/chapters/one.json5"
    target.parent.mkdir(parents=True)
    target.write_text(
        '{ "quest.1A.quest_subtitle": "手寫的副標", "quest.9.title": "其他", }',
        encoding="utf-8",
    )
    _translate(db, pack)
    out = tmp_path / "out"
    export_pack_overlay(db, pack, VERSION, out)
    written = _output(out)
    assert written["quest.1A.quest_subtitle"] == "手寫的副標"
    assert written["quest.9.title"] == "其他"
    assert written["quest.1A.title"] == "第一步：{go}"
    # 沒有翻譯的鍵以英文補齊，並照英文檔的順序
    assert list(written) == [
        "quest.1A.title",
        "quest.1A.quest_desc",
        "quest.1A.quest_subtitle",
        "quest.1B.quest_desc",
        "quest.9.title",
    ]

    target.write_bytes((out / LANG / "zh_tw/chapters/one.json5").read_bytes())
    before = db.count_entries()
    db.ingest(VERSION, scan_pack_sources(pack, VERSION).items)
    assert db.count_entries() == before


def test_damaged_language_files_are_reported_and_never_overwritten(pack, db, tmp_path):
    english = pack / LANG / "en_us/chapters/one.json5"
    for content in (
        '{"quest.1A.title": "Cut',
        '{"quest.1A.title": 5}',
        "[]",
        '{"quest.1A.title": "One", "other": "a", "other": "b"}',
    ):
        english.write_text(content, encoding="utf-8")
        scan = scan_pack_sources(pack, VERSION)
        assert [issue["reason"] for issue in scan.issues] == ["json5_parse_failed"]
        assert not scan.items


@pytest.mark.parametrize(
    "content",
    [
        '{ id: "1A", title: "Inline", }',
        "{ quests: [ { description: ['x'] } ] }",
        '{ description: [ { text: "Quest text" } ] }',
        '{ title: { text: "", extra: [ "more" ] } }',
    ],
)
def test_text_inside_quest_files_is_reported_as_unsupported(pack, content):
    (pack / "config/ftbquests/quests/chapters/one.json5").write_text(
        content, encoding="utf-8"
    )
    (issue,) = scan_pack_sources(pack, VERSION).issues
    assert issue["reason"] == "ftb_json5_unsupported"
    assert "1 個 JSON5 任務檔不支援" in issue["detail"]


def test_every_unsupported_quest_file_is_named_with_its_reason(pack):
    chapters = pack / "config/ftbquests/quests/chapters"
    (chapters / "two.json5").write_text('{ title: "Inline" }', encoding="utf-8")
    (chapters / "three.json5").write_text("{ title: ", encoding="utf-8")

    (issue,) = scan_pack_sources(pack, VERSION).issues
    assert "有 2 個 JSON5 任務檔不支援" in issue["detail"]
    assert issue["detail"].endswith(
        "：chapters/three.json5（無法解析）、chapters/two.json5（有任務文字）"
    )


def test_packs_inside_a_zip_are_read_too(pack, tmp_path):
    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        for path in pack.rglob("*.json5"):
            stream.write(path, path.relative_to(pack).as_posix())
    root = tmp_path / "extracted"
    root.mkdir()
    extract_pack_members(archive, root)
    scan = scan_pack_sources(root, VERSION, scope=zip_pack_scope(archive))
    assert len(scan.items) == 4


def test_json5_syntax_inside_strings_is_untouched():
    text = '{a: "x, } /* y */ b: 1", /* c, */ list: ["//",], $k_1: true,}'
    assert parse_json5(text) == {
        "a": "x, } /* y */ b: 1",
        "list": ["//"],
        "$k_1": True,
    }
    assert not has_inline_text({"title": " ", "tasks": [{"id": "x"}]})
