"""機翻快取命中：語言檔拼句片段補回原文的前後空白，不放寬快取身分與品質檢查。"""

from __future__ import annotations

from pathlib import Path

import pytest

from translation_tool.core import lm_translator
from translation_tool.core.lm_translator_shared_cache import (
    _is_valid_hit,
    cache_hit_output_text,
    fast_split_items_by_cache,
)
from translation_tool.utils import json_bytes


def _item(path, source, **extra):
    return {
        "path": path,
        "source_text": source,
        "text": source,
        "cache_type": "lang",
        **extra,
    }


def _split(items, cache):
    return fast_split_items_by_cache(
        items,
        is_valid_hit=_is_valid_hit,
        cache_provider=lambda ctype: cache if ctype == "lang" else {},
    )


@pytest.mark.parametrize(
    ("source", "dst", "expected"),
    [
        (" and ", "與", " 與 "),
        (" to", "到", " 到"),
        ("by ", "由", "由 "),
        (" nand ", "反及", " 反及 "),
        (" %1$ss ", "%1$s 秒", " %1$s 秒 "),
    ],
)
def test_legacy_machine_cache_hit_gets_fragment_edges(source, dst, expected):
    cache = {"gui.m.x": {"src": source, "dst": dst}}

    hits, misses = _split([_item("gui.m.x", source)], cache)

    assert misses == []
    assert hits[0]["text"] == expected


@pytest.mark.parametrize("dst", [" 與 ", " 與", "與 "])
def test_cache_hit_with_its_own_edges_is_unchanged(dst):
    """已有任一側空白的快取譯文原樣交付（冪等，不多加空白）。"""
    cache = {"gui.m.x": {"src": " and ", "dst": dst}}

    hits, _ = _split([_item("gui.m.x", " and ")], cache)

    assert hits[0]["text"] == dst
    assert cache_hit_output_text(_item("gui.m.x", " and "), hits[0]["text"]) == dst


def test_non_fragment_and_other_kinds_are_unchanged():
    long_source = "Hello there "
    cache = {"a": {"src": long_source, "dst": "你好"}}
    assert _split([_item("a", long_source)], cache)[0][0]["text"] == "你好"
    md = {"path": "p", "source_text": " and ", "text": " and ", "cache_type": "md"}
    assert cache_hit_output_text(md, "與") == "與"


@pytest.mark.parametrize(
    ("item_src", "entry_src", "dst"),
    [
        (" and ", "and", "與"),  # 快取原文不同：不靠修剪強行命中
        (" and ", " and  ", "與"),
        (" %1$ss ", " %1$ss ", "秒"),  # 遺失 %s
        (" %1$ss ", " %1$ss ", "%1$d 秒"),  # 型別改變
    ],
)
def test_untrusted_cache_entries_are_still_rejected(item_src, entry_src, dst):
    cache = {"gui.m.x": {"src": entry_src, "dst": dst}}

    hits, misses = _split([_item("gui.m.x", item_src)], cache)

    assert hits == []
    assert len(misses) == 1


def test_unknown_source_locale_is_still_rejected():
    cache = {"gui.m.x@unknown": {"src": " and ", "dst": "與"}}
    item = _item("gui.m.x", " and ", source_locale="xx_bad")

    hits, misses = _split([item], cache)

    assert hits == [] and len(misses) == 1


def test_directory_translation_writes_padded_cache_hit_without_model(
    tmp_path: Path, monkeypatch
) -> None:
    """實際目錄翻譯流程：快取命中補回片段空白寫進輸出，不呼叫模型。"""
    input_root = tmp_path / "input"
    out_root = tmp_path / "out"
    lang_file = input_root / "assets" / "demo" / "lang" / "en_us.json"
    lang_file.parent.mkdir(parents=True, exist_ok=True)
    source = {"gui.m.joiner": " and ", "gui.m.sword": "Iron Sword"}
    lang_file.write_bytes(json_bytes.dumps(source))

    monkeypatch.setattr(lm_translator, "validate_api_keys", lambda: None)
    monkeypatch.setattr(lm_translator, "reload_translation_cache", lambda: None)
    cache = {
        "gui.m.joiner": {"src": " and ", "dst": "與"},
        "gui.m.sword": {"src": "Iron Sword", "dst": "鐵劍"},
    }
    monkeypatch.setattr(
        lm_translator,
        "get_cache_dict_ref",
        lambda ctype: cache if ctype == "lang" else {},
    )
    sent: list[dict] = []

    def fake_work(**kwargs):
        sent.extend(kwargs["items_to_translate"])
        return iter(())

    monkeypatch.setattr(lm_translator, "_translate_directory_work", fake_work)
    monkeypatch.setattr(
        lm_translator,
        "scan_translatable_files",
        lambda root: ([], [lang_file], [lang_file]),
    )
    monkeypatch.setattr(
        lm_translator,
        "extract_items_parallel",
        lambda **kw: [
            (
                {str(lang_file): dict(source)},
                [
                    {
                        "file": str(lang_file),
                        "path": key,
                        "text": value,
                        "source_text": value,
                        "cache_type": "lang",
                    }
                    for key, value in source.items()
                ],
            )
        ],
    )

    list(
        lm_translator.translate_directory_generator(
            str(input_root), str(out_root), dry_run=False
        )
    )

    payload = json_bytes.loads(next(out_root.rglob("*.json")).read_bytes())
    assert payload == {"gui.m.joiner": " 與 ", "gui.m.sword": "鐵劍"}
    assert sent == []  # 全部命中快取，沒有項目送模型
    assert cache["gui.m.joiner"]["dst"] == "與"  # 不批次改寫磁碟上的快取
