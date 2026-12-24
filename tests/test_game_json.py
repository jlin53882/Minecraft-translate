"""語言檔依遊戲的寬鬆程度解析：帶註解與結尾逗號的 JSON 在掃描與合併都要讀得到。"""

import json
import time
import zipfile

import pytest

from translation_tool.core.lang_merge_io import ZipReader
from translation_tool.translation_db.scanner import ScanOptions, scan_jar
from translation_tool.utils.safe_json_loader import loads_game_json

COMMENTED = """{
  // Tetra 附魔
  "a.url": "see https://example.com // not a comment",
  /* 區塊
     註解 */
  "a.quote": "say \\"/* hi */\\" now", // 行尾
  "a.list": "x ,} y",
  "a.name": "Return Weapon",
}"""


def test_comments_are_ignored_but_strings_are_untouched():
    assert loads_game_json(COMMENTED) == {
        "a.url": "see https://example.com // not a comment",
        "a.quote": 'say "/* hi */" now',
        "a.list": "x ,} y",
        "a.name": "Return Weapon",
    }


def test_valid_json_with_urls_and_raw_control_characters_still_parses():
    assert loads_game_json('{"a": "http://x\ty"}') == {"a": "http://x\ty"}


@pytest.mark.parametrize(
    "text",
    [
        "{",
        '{"a": 1 // x',
        '{"a": "http://x"',
        "// 只有註解",
        '{"a": "OK"} /* 沒有結尾',
        '{"a": "OK", /* 沒有結尾 "b": "x"}',
        '{"a": "OK", "n": 1/*x*/2}',
        '{"a": tr/*x*/ue}',
    ],
)
def test_broken_json_still_raises(text):
    with pytest.raises(json.JSONDecodeError):
        loads_game_json(text)


def test_comment_acts_as_a_separator_between_tokens():
    assert loads_game_json('{"a":/*x*/"OK"/**/,/*y*/"n":1/*z*/}') == {"a": "OK", "n": 1}


def test_scanner_skips_a_lang_file_with_an_unclosed_comment(tmp_path):
    jar = tmp_path / "demo.jar"
    with zipfile.ZipFile(jar, "w") as zf:
        zf.writestr("assets/demo/lang/en_us.json", '{"a.name": "OK"} /* 沒有結尾')
    assert not scan_jar(jar, ScanOptions(version="1.20.1")).items


def test_scanner_and_merge_read_the_same_commented_lang_file(tmp_path):
    jar = tmp_path / "demo.jar"
    member = "assets/demo/lang/en_us.json"
    with zipfile.ZipFile(jar, "w") as zf:
        zf.writestr(member, COMMENTED)
    items = {i.key: i.en_us for i in scan_jar(jar, ScanOptions(version="1.20.1")).items}
    assert items["a.name"] == "Return Weapon"
    with zipfile.ZipFile(jar) as zf:
        assert ZipReader(zf).read_json(member)["a.name"] == "Return Weapon"


@pytest.mark.parametrize(
    "text",
    [
        '{"x":1,' + "/*a" * 200_000,
        '{"x":1,}' + '"' + '\\"' * 200_000,
        '{"x":1} /*/',
    ],
    ids=["comment", "string", "slash-star-slash"],
)
def test_unterminated_comment_or_string_is_rejected_in_one_pass(text):
    """損壞的檔案要立刻判定，不可隨起點數量重複掃描剩餘內容。"""
    started = time.perf_counter()
    with pytest.raises(json.JSONDecodeError):
        loads_game_json(text)
    assert time.perf_counter() - started < 5
