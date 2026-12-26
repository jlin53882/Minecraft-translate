"""UTF-8 JSON 讀寫：嚴格讀取，輸出格式固定。"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from translation_tool.utils import json_bytes

ROOT = Path(__file__).resolve().parents[1]


def test_output_bytes_are_fixed():
    value = {
        "item.demo.name": '§a柳橙\t"%1$s"\n\u0001😀\\',
        "空": {},
        "list": [1, 2.5, True, None, [], ["a", 7]],
    }
    expected = (
        "{\n"
        '  "item.demo.name": "§a柳橙\\t\\"%1$s\\"\\n\\u0001😀\\\\",\n'
        '  "空": {},\n'
        '  "list": [\n    1,\n    2.5,\n    true,\n    null,\n    [],\n'
        '    [\n      "a",\n      7\n    ]\n  ]\n'
        "}"
    ).encode()
    assert json_bytes.dumps(value) == expected
    assert json_bytes.dumps(value, newline=True) == expected + b"\n"
    assert json_bytes.loads(expected) == value
    assert json_bytes.dumps({"b": 1, "a": 2}, sort_keys=True).index(b'"a"') < 6


def test_not_a_number_is_written_as_null():
    value = {"a": [float("nan"), float("inf")], "b": "NaN"}
    assert json_bytes.loads(json_bytes.dumps(value)) == {"a": [None, None], "b": "NaN"}


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\xef\xbb\xbf{}",
        b'{"a": "\xff"}',
        '{"a": 1}'.encode("utf-16"),
        b'{"a": NaN}',
        b'{"a": -Infinity}',
        b'{"a": "\\ud83d"}',
        b'{"\\uDE00": 1}',
        b'{"a": "x\ty"}',
        b'{"a": 1,}',
        b"[" * 200_000,
        b'{"a": 1e400}',
        b"[-1e400]",
        b'{"s": "\\ud800", "s": "ok"}',
        b'{"\\ud800": 1, "a": {"s": "\\udc00", "s": "ok"}}',
        b"[" * 251 + b"]" * 251,
        b'{"a":' * 251 + b"1" + b"}" * 251,
    ],
    ids=range(17),
)
def test_invalid_input_is_a_decode_error(data: bytes):
    with pytest.raises(json_bytes.JSONDecodeError):
        json_bytes.loads(data)


def test_escaped_surrogate_pair_is_valid():
    assert json_bytes.loads(b'{"a": "\\ud83d\\ude00"}') == {"a": "😀"}


def test_text_with_a_raw_surrogate_is_a_decode_error():
    with pytest.raises(json_bytes.JSONDecodeError):
        json_bytes.loads('"' + chr(0xD800) + '"')
    assert json_bytes.loads('"😀中"') == "😀中"


def test_large_integers_keep_their_digits():
    data = b"[18446744073709551616, " + b"1" + b"0" * 309 + b"]"
    value = json_bytes.loads(data)
    assert value == [2**64, 10**309]
    assert json_bytes.loads(json_bytes.dumps(value)) == value


def test_duplicate_key_keeps_the_last_value():
    assert json_bytes.loads(b'{"s": "\\ud83d\\ude00", "s": "ok"}') == {"s": "ok"}


def test_wide_and_moderately_nested_input_is_valid():
    """括號很多但不深，或巢狀在上限內，都照常讀取。"""
    wide = {str(i): [{}] for i in range(2_000)}
    assert json_bytes.loads(json_bytes.dumps(wide)) == wide
    for opening, closing in ((b"[", b"]"), (b'{"a":', b"}")):
        deepest = json_bytes.loads(opening * 250 + b"1.5e300" + closing * 250)
        assert json_bytes.loads(json_bytes.dumps(deepest)) == deepest


def test_similar_long_keys_keep_their_own_values():
    """大量長鍵讀回後，每個值仍屬於自己的鍵。"""
    value = {f"block.demo.{i:05d}." + "x" * 60: f"譯文{i}" for i in range(20_000)}
    assert json_bytes.loads(json_bytes.dumps(value)) == value


def test_orjson_is_not_a_dependency():
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert "orjson" not in {package["name"] for package in lock["package"]}
