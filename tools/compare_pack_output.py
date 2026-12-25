"""比對兩份翻譯成品（資料夾或 ZIP），列出失去中文與格式標記改變的內容。只讀。

    python tools/compare_pack_output.py <舊成品> <新成品> [--csv 明細.csv] [--json 摘要.json]

結束碼：0 沒有失去中文或格式標記改變；1 有，需要確認；2 無法比對（檔案損壞、讀不到，或沒有可比對的檔案）。
只比較檔案內容，不代表遊戲實際載入的結果。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import zipfile
import zlib
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.cli_encoding import configure_utf8_stdio
from translation_tool.core.format_tokens import format_tokens
from translation_tool.core.lang_merge_dict import contains_cjk

LOST = "失去中文"
FORMAT = "格式標記改變"
REMOVED = "移除"
CHANGED = "改變"
ADDED = "新增"
BLOCKING = (LOST, FORMAT)


class CompareError(ValueError):
    """成品損壞、讀不到或沒有內容，無法比對。"""


def _members(source: Path) -> Iterator[tuple[str, bytes]]:
    if source.is_dir():
        for path in sorted(source.rglob("*")):
            if path.is_file():
                yield path.relative_to(source).as_posix(), path.read_bytes()
        return
    with zipfile.ZipFile(source) as archive:
        for info in archive.infolist():
            if not info.is_dir():
                # 讀完整個成員時會核對 CRC，損壞的 ZIP 會在這裡失敗
                yield info.filename, archive.read(info)


def _load(source: Path) -> tuple[dict[tuple[str, str], str], dict[str, bytes]]:
    """回傳（語系檔的 (路徑, 鍵) → 文字, 其他檔案內容）。"""
    entries: dict[tuple[str, str], str] = {}
    others: dict[str, bytes] = {}
    try:
        for name, data in _members(source):
            if not name.lower().endswith("/zh_tw.json") or "/lang/" not in name.lower():
                others[name] = data
                continue
            try:
                content = json.loads(data.decode("utf-8-sig"))
            except ValueError as exc:
                raise CompareError(
                    f"語系檔無法解析：{source}：{name}（{exc}）"
                ) from exc
            if not isinstance(content, dict):
                raise CompareError(f"語系檔不是物件：{source}：{name}")
            for key, value in content.items():
                entries[name, key] = (
                    value
                    if isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False, sort_keys=True)
                )
    except (OSError, zipfile.BadZipFile, zlib.error, NotImplementedError) as exc:
        raise CompareError(f"成品無法讀取：{source}（{exc}）") from exc
    if not entries and not others:
        raise CompareError(f"成品沒有任何檔案：{source}")
    return entries, others


def _text(data: bytes) -> str:
    """其他檔案的文字內容；圖片等二進位檔案回傳空字串。"""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ""


def compare(old: Path, new: Path) -> list[tuple[str, str, str, str, str]]:
    """逐鍵、逐檔列出差異：（分類, 檔案, 鍵, 舊內容, 新內容）。"""
    old_entries, old_files = _load(old)
    new_entries, new_files = _load(new)
    rows = []
    for name, key in sorted(old_entries.keys() | new_entries.keys()):
        before, after = old_entries.get((name, key)), new_entries.get((name, key))
        if before == after:
            continue
        if before is None:
            kind = ADDED
        elif contains_cjk(before) and not contains_cjk(after or ""):
            kind = LOST
        elif after is None:
            kind = REMOVED
        elif format_tokens(before) != format_tokens(after):
            kind = FORMAT
        else:
            kind = CHANGED
        rows.append((kind, name, key, before or "", after or ""))
    for name in sorted(old_files.keys() | new_files.keys()):
        old_data, new_data = old_files.get(name), new_files.get(name)
        if old_data == new_data:
            continue
        if old_data is None:
            kind = ADDED
        elif contains_cjk(_text(old_data)) and not contains_cjk(_text(new_data or b"")):
            kind = LOST
        else:
            kind = REMOVED if new_data is None else CHANGED
        rows.append((kind, name, "", "", ""))
    return rows


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="比對兩份翻譯成品")
    parser.add_argument("old", type=Path)
    parser.add_argument("new", type=Path)
    parser.add_argument("--csv", type=Path, help="逐項明細（UTF-8）")
    parser.add_argument("--json", type=Path, help="各分類筆數（UTF-8）")
    args = parser.parse_args(argv)
    try:
        rows = compare(args.old, args.new)
    except CompareError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2
    counts = Counter(row[0] for row in rows)
    summary = {kind: counts[kind] for kind in (LOST, FORMAT, REMOVED, CHANGED, ADDED)}
    if args.csv:
        with args.csv.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(("分類", "檔案", "鍵", "舊內容", "新內容"))
            writer.writerows(rows)
    if args.json:
        args.json.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print("、".join(f"{kind} {count:,}" for kind, count in summary.items()))
    for kind, name, key, before, after in [r for r in rows if r[0] in BLOCKING][:20]:
        print(f"  {kind}｜{name}｜{key}｜{before[:40]}｜{after[:40]}")
    return 1 if any(counts[kind] for kind in BLOCKING) else 0


if __name__ == "__main__":
    raise SystemExit(main())
