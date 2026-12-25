"""新舊成品比對：失去中文要列出，損壞或沒有內容不能當成通過。"""

from __future__ import annotations

import csv
import json
import zipfile
from pathlib import Path

import pytest

from tools.compare_pack_output import main

LANG = "assets/demo/lang/zh_tw.json"


def _folder(root: Path, lang: dict, **files: str) -> Path:
    path = root / LANG
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(lang, ensure_ascii=False), encoding="utf-8")
    for name, text in files.items():
        (root / f"{name}.js").write_text(text, encoding="utf-8")
    return root


def _zip(folder: Path) -> Path:
    target = folder.with_suffix(".zip")
    with zipfile.ZipFile(target, "w") as archive:
        for path in folder.rglob("*"):
            if path.is_file():
                archive.write(path, path.relative_to(folder).as_posix())
    return target


def test_every_kind_of_difference_is_reported(tmp_path: Path):
    old = _folder(
        tmp_path / "old",
        {
            "same": "一樣",
            "gone": "消失",
            "english": "柳橙",
            "token": "%s 個",
            "edit": "橙子",
            "id": "x",
        },
        script="'中文'",
        drop="1",
    )
    new = _folder(
        tmp_path / "new",
        {
            "same": "一樣",
            "english": "Orange",
            "token": "個",
            "edit": "柳橙",
            "more": "新的",
        },
        script="'English'",
    )
    details, summary = tmp_path / "d.csv", tmp_path / "s.json"
    assert (
        main([str(old), str(_zip(new)), "--csv", str(details), "--json", str(summary)])
        == 1
    )
    with details.open(encoding="utf-8-sig", newline="") as handle:
        kinds = {
            (row["檔案"].rsplit("/")[-1], row["鍵"]): row["分類"]
            for row in csv.DictReader(handle)
        }
    assert kinds == {
        ("zh_tw.json", "gone"): "失去中文",
        ("zh_tw.json", "english"): "失去中文",
        ("zh_tw.json", "token"): "格式標記改變",
        ("zh_tw.json", "edit"): "改變",
        ("zh_tw.json", "id"): "移除",
        ("zh_tw.json", "more"): "新增",
        ("script.js", "第 1 段"): "失去中文",
        ("drop.js", ""): "移除",
    }
    assert json.loads(summary.read_text(encoding="utf-8"))["失去中文"] == 3


def test_only_improvements_pass(tmp_path: Path):
    old = _folder(tmp_path / "old", {"a": "橙子"})
    new = _folder(tmp_path / "new", {"a": "柳橙", "b": "新的"})
    assert main([str(old), str(new)]) == 0


@pytest.mark.parametrize(
    "problem", ["missing", "empty", "metadata", "json", "crc", "truncated"]
)
def test_unreadable_output_is_a_failure(tmp_path: Path, problem: str):
    old = _folder(tmp_path / "old", {"a": "橙子"})
    folder = _folder(tmp_path / "new", {"a": "柳橙"})
    target = _zip(folder)
    if problem == "missing":
        target.unlink()
    elif problem == "empty":
        zipfile.ZipFile(target, "w").close()
    elif problem == "metadata":
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("pack.mcmeta", '{"pack": {"description": "繁中包"}}')
    elif problem == "json":
        (folder / LANG).write_text('{"a": "柳', encoding="utf-8")
        target = folder
    elif problem == "crc":
        target.write_bytes(
            target.read_bytes().replace("柳橙".encode(), "橙柳".encode())
        )
    else:
        target.write_bytes(target.read_bytes()[:60])
    assert main([str(old), str(target)]) == 2


@pytest.mark.parametrize(
    ("name", "before", "after", "code"),
    [
        ("a.js", "f('蘋果', '香蕉')", "f('Apple', '香蕉')", 1),
        ("a.snbt", '{title:"蘋果" text:"香蕉"}', '{title:"蘋果" text:"Banana"}', 1),
        ("a.md", "蘋果\n香蕉", "蘋果\nBanana", 1),
        ("a.js", "f('蘋果', '香蕉')", "f('蘋果', '香蕉', 'x')", 1),
        ("a.js", "f('蘋果', '香蕉')", "f('大蘋果', '香蕉')", 0),
        ("a.js", "f('蘋果')\n// a", "f('蘋果')\n// b", 1),
        ("a.js", '// "\nf("蘋果")\nf("香蕉")', '// "\nf("Apple")\nf("香蕉")', 1),
        ("a.snbt", '{title: "蘋果"}', '{title: "蘋果"', 1),
        ("a.js", "f('蘋果')\n", "f('蘋果')\r\n", 0),
        ("kubejs/.minecraft-translate/originals/0", "蘋果", "Apple", 0),
    ],
)
def test_other_text_files_are_compared_piece_by_piece(
    tmp_path: Path, name: str, before: str, after: str, code: int
):
    """同一個檔案還有其他中文時，個別譯文變回英文也要列出來。"""
    old, new = (_folder(tmp_path / side, {"a": "一樣"}) for side in ("old", "new"))
    for folder, text in ((old, before), (new, after)):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
    assert main([str(old), str(new)]) == code
