"""重複部署測試共用的小型模組包：每次掃描、輸出與部署都走正式流程。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from translation_tool.translation_db.models import ScanItem
from translation_tool.translation_db.overlay_deploy import (
    apply_overlay_deployment,
    plan_overlay_deployment,
)
from translation_tool.translation_db.pack_output import export_pack_overlay
from translation_tool.translation_db.pack_sources import scan_pack_sources
from translation_tool.translation_db.repository import TranslationDB
from translation_tool.translation_db.schema import KIND_LANG

VERSION = "1.21.1"
LANG = "kubejs/assets/demo/lang/zh_tw.json"
SCRIPT = "kubejs/client_scripts/tip.js"
SCRIPT_TEXT = (
    "// 作者註解\nItemEvents.tooltip(event => {\n"
    "  event.add('demo:x', Text.of('Good tip'));\n});\n"
)


class OverlayPack:
    """小型模組包與資料庫；每次輸出、部署都走正式流程。"""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.root = tmp_path / "pack"
        self.db = TranslationDB(tmp_path / "translation.db")
        self.runs = 0
        self.report = None

    def write(self, relative: str, content: object) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        text = content if isinstance(content, str) else json.dumps(content)
        path.write_text(text, encoding="utf-8", newline="\n")

    def lang(self) -> dict[str, str]:
        return json.loads((self.root / LANG).read_text(encoding="utf-8"))

    def script(self) -> str:
        return (self.root / SCRIPT).read_text(encoding="utf-8")

    def scan(self) -> None:
        self.db.ingest(VERSION, scan_pack_sources(self.root, VERSION).items)

    def translate(self, values: dict[str, str]) -> None:
        for entry_id, en_us in self.db._q("SELECT id, en_us FROM entry"):
            if en_us in values:
                self.db.save_manual(entry_id, values[en_us], propagate=False)

    def export(self, **options: object) -> Path:
        self.runs += 1
        output = self.tmp / f"overlay-{self.runs}"
        self.report = export_pack_overlay(
            self.db, self.root, VERSION, output, **options
        )
        return Path(self.report.output_root)

    def deploy(
        self,
        *,
        resource_pack: Path | None = None,
        replace_packs: tuple[str, ...] | list[str] = (),
        **options: object,
    ) -> Path:
        plan = plan_overlay_deployment(
            self.export(resource_pack=resource_pack, **options),
            self.root,
            resource_pack=resource_pack,
            replace_packs=replace_packs,
        )
        return apply_overlay_deployment(plan, self.tmp / "backups")

    def snapshot(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file()
        }

    def adopted(self, namespace: str, key: str) -> str | None:
        """遊戲會採用的文字：jar、啟用的資源包（由低到高）、KubeJS。

        不使用產品的讀取程式，避免用同一套判斷驗證自己。
        """
        text = (self.root / "options.txt").read_text(encoding="utf-8")
        names = json.loads(text.partition(":")[2])
        archives = [
            *sorted((self.root / "mods").glob("*.jar")),
            *(self.root / "resourcepacks" / name[5:] for name in names),
        ]
        member = f"assets/{namespace}/lang/zh_tw.json"
        value = None
        for path in archives:
            with zipfile.ZipFile(path) as archive:
                if member in archive.namelist():
                    value = json.loads(archive.read(member)).get(key, value)
        script = self.root / "kubejs" / member
        if script.is_file():
            value = json.loads(script.read_text(encoding="utf-8")).get(key, value)
        return value

    def database(self) -> list[tuple]:
        """條目、譯文、審核狀態、來源與歷史的完整內容。"""
        tables = ("entry", "translation", "entry_origin", "effective", "history")
        return [tuple(row) for t in tables for row in self.db._q(f"SELECT * FROM {t}")]


def make_pack(tmp_path: Path) -> OverlayPack:
    """有一個語系檔、一個作者繁中檔與一個腳本，且都已翻譯的模組包。"""
    value = OverlayPack(tmp_path)
    value.write(
        "kubejs/assets/demo/lang/en_us.json",
        {"demo.a": "Alpha", "demo.b": "Beta", "demo.c": "Gamma"},
    )
    value.write(LANG, {"demo.author": "作者原文", "demo.b": "作者的乙"})
    value.write(SCRIPT, SCRIPT_TEXT)
    value.scan()
    value.translate({"Alpha": "甲", "Beta": "乙", "Good tip": "好提示"})
    return value


def lang_pack(path: Path, value: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as target:
        target.writestr("assets/jm/lang/zh_tw.json", json.dumps({"jm.west": value}))
    return path


def add_foreign_key(pack: OverlayPack) -> None:
    pack.write("kubejs/assets/jm/lang/pt_br.json", {"jm.west": "O"})
    pack.scan()
    pack.db.ingest(VERSION, [ScanItem(KIND_LANG, "jm", "jm.west", "W", zh_tw="西")])
    pack.translate({"O": "的"})


def custom_pack_below(pack: OverlayPack, name: str = "custom.zip") -> Path:
    """新資源包 E 已在最上層；下層另一個資源包是唯一提供該鍵的，文字和資料庫不同。"""
    add_foreign_key(pack)
    lang_pack(pack.root / f"resourcepacks/{name}", "自訂的西")
    new = pack.root / "resourcepacks/new.zip"
    with zipfile.ZipFile(new, "w") as target:
        target.writestr("assets/other/lang/zh_tw.json", '{"other.a": "其他"}')
    pack.write("options.txt", f'resourcePacks:["file/{name}","file/new.zip"]\n')
    return new
