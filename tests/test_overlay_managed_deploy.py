"""重複部署：舊譯文不回流、手動修改不被覆蓋、部署可中斷與回復，資料庫不受影響。"""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import pytest

from tests.support.overlay_pack import (
    LANG,
    SCRIPT,
    SCRIPT_TEXT,
    VERSION,
    OverlayPack,
    add_foreign_key,
    custom_pack_below,
    lang_pack,
    make_pack,
)
from tools import deploy_overlay
from translation_tool.translation_db import overlay_deploy, pack_output
from translation_tool.translation_db.managed_kubejs import (
    MANAGED_DIR,
    load_managed_files,
)
from translation_tool.translation_db.models import ScanItem
from translation_tool.translation_db.overlay_deploy import (
    OverlayDeployError,
    apply_overlay_deployment,
    plan_overlay_deployment,
    rollback_overlay_deployment,
)
from translation_tool.translation_db.pack_output import (
    PackOutputError,
    export_pack_overlay,
)
from translation_tool.translation_db.pack_pipeline import (
    PackPipelineOptions,
    _sync_database,
)
from translation_tool.translation_db.pack_sources import scan_pack_sources
from translation_tool.translation_db.scanner import _ingest_pack_result
from translation_tool.translation_db.schema import KIND_LANG, SRC_AI


@pytest.fixture
def pack(tmp_path: Path):
    value = make_pack(tmp_path)
    yield value
    value.db.close()


def test_old_value_does_not_return_after_the_translation_is_withdrawn(
    pack: OverlayPack,
):
    pack.deploy()
    assert pack.lang() == {"demo.author": "作者原文", "demo.a": "甲", "demo.b": "乙"}

    # 照抄原文等於沒有譯文：不再輸出 demo.a；demo.b 恢復作者原值
    pack.translate({"Alpha": "Alpha", "Beta": "Beta"})
    pack.deploy()

    assert pack.lang() == {"demo.author": "作者原文", "demo.b": "作者的乙"}
    assert pack.report.managed_removed == 2


def test_file_created_by_the_tool_loses_every_old_value(pack: OverlayPack):
    pack.write("kubejs/assets/fresh/lang/en_us.json", {"fresh.a": "Fresh"})
    pack.scan()
    pack.translate({"Fresh": "新的"})
    pack.deploy()
    target = pack.root / "kubejs/assets/fresh/lang/zh_tw.json"
    assert json.loads(target.read_text(encoding="utf-8")) == {"fresh.a": "新的"}

    pack.translate({"Fresh": "Fresh"})
    pack.deploy()
    assert json.loads(target.read_text(encoding="utf-8")) == {}


AUTHOR_TEXT = {"fresh.a": "加速附近的生物", "fresh.b": "作者的"}


@pytest.mark.parametrize(
    ("author", "expected"),
    [
        (None, {}),
        (AUTHOR_TEXT, AUTHOR_TEXT),
    ],
    ids=["tool-file", "author-file-has-the-same-mistake"],
)
def test_held_back_translation_is_removed_from_the_deployed_file(
    pack: OverlayPack, author, expected
):
    """部署後才被判定數字或方向不符的 AI 譯文，整個檔案都被擋下時也要換回部署前的內容。"""
    source, wrong = "Slows nearby mobs", "加速附近的生物"
    pack.write("kubejs/assets/fresh/lang/en_us.json", {"fresh.a": source})
    pack.scan()
    if author:
        pack.write("kubejs/assets/fresh/lang/zh_tw.json", author)
    pack.translate({source: "減慢附近的生物"})
    pack.deploy()
    target = pack.root / "kubejs/assets/fresh/lang/zh_tw.json"
    assert json.loads(target.read_text(encoding="utf-8")) != {}

    with pack.db._tx() as conn:
        conn.execute(
            "UPDATE translation SET source=?, zh_tw=?, review_status=NULL "
            "WHERE zh_tw='減慢附近的生物'",
            (SRC_AI, wrong),
        )
        entry_id = conn.execute(
            "SELECT id FROM entry WHERE en_us=?", (source,)
        ).fetchone()[0]
        pack.db._refresh(conn, [entry_id])
    pack.deploy()

    assert len(pack.report.held_back) == 1
    assert len(pack.report.held_back_left) == (1 if author else 0)
    assert pack.report.managed_removed == 1
    assert json.loads(target.read_text(encoding="utf-8")) == expected

    pack.deploy()  # 再部署一次結果相同，也不會被當成手動修改
    assert json.loads(target.read_text(encoding="utf-8")) == expected


def test_manual_edit_equal_to_a_held_back_translation_is_kept(pack: OverlayPack):
    source, wrong = "Slows nearby mobs", "加速附近的生物"
    pack.write("kubejs/assets/fresh/lang/en_us.json", {"fresh.a": source})
    pack.scan()
    pack.translate({source: "減慢附近的生物"})
    pack.deploy()
    pack.write("kubejs/assets/fresh/lang/zh_tw.json", {"fresh.a": wrong})
    with pack.db._tx() as conn:
        conn.execute(
            "UPDATE translation SET source=?, zh_tw=?, review_status=NULL "
            "WHERE zh_tw='減慢附近的生物'",
            (SRC_AI, wrong),
        )
        ids = [row[0] for row in conn.execute("SELECT id FROM entry")]
        pack.db._refresh(conn, ids)

    pack.deploy()

    target = pack.root / "kubejs/assets/fresh/lang/zh_tw.json"
    assert json.loads(target.read_text(encoding="utf-8")) == {"fresh.a": wrong}
    assert len(pack.report.held_back_left) == 1


def test_keys_now_provided_by_the_mod_are_removed(pack: OverlayPack):
    """曾寫入外語轉譯的鍵，資源包開始提供後要移除，不能留著覆蓋模組繁中。"""
    pack.write("kubejs/assets/jm/lang/pt_br.json", {"jm.west": "O"})
    pack.scan()
    pack.translate({"O": "的"})
    pack.deploy()
    target = pack.root / "kubejs/assets/jm/lang/zh_tw.json"
    assert json.loads(target.read_text(encoding="utf-8")) == {"jm.west": "的"}

    pack.db.ingest(VERSION, [ScanItem(KIND_LANG, "jm", "jm.west", "W", zh_tw="西")])
    (pack.root / "mods").mkdir()
    with zipfile.ZipFile(pack.root / "mods" / "jm.jar", "w") as jar:
        jar.writestr("assets/jm/lang/zh_tw.json", json.dumps({"jm.west": "西"}))
    pack.deploy()

    assert json.loads(target.read_text(encoding="utf-8")) == {}


def test_script_is_rebuilt_from_the_original_on_every_deployment(pack: OverlayPack):
    pack.deploy()
    assert "好提示" in pack.script()

    pack.translate({"Good tip": "更好的提示"})
    pack.deploy()
    assert "更好的提示" in pack.script()
    assert "作者註解" in pack.script()

    pack.translate({"Good tip": "Good tip"})
    pack.deploy()
    assert pack.script() == SCRIPT_TEXT


def test_repeated_deployment_is_stable_and_never_touches_the_database(
    pack: OverlayPack,
):
    before = pack.database()
    pack.deploy()
    first = pack.snapshot()
    # 重新掃描已部署的模組包：自己的譯文不可變成原文、自帶繁中或新的來源
    pack.scan()
    assert pack.database() == before

    plan = plan_overlay_deployment(pack.export(), pack.root)
    assert plan.pending == ()
    assert pack.snapshot() == first
    assert pack.database() == before


def test_manual_edits_survive_and_are_listed(pack: OverlayPack):
    pack.deploy()
    pack.write(LANG, {**pack.lang(), "demo.a": "我改的甲", "demo.c": "我加的丙"})
    pack.scan()
    pack.translate({"Alpha": "新甲", "Gamma": "丙", "Beta": "新乙"})

    for _round in range(2):
        pack.deploy()
        assert pack.lang() == {
            "demo.author": "作者原文",
            "demo.a": "我改的甲",
            "demo.b": "新乙",
            "demo.c": "我加的丙",
        }
        assert pack.report.manual_kept == [f"{LANG}:demo.a", f"{LANG}:demo.c"]


def test_manually_edited_script_is_kept_and_never_becomes_a_source(pack: OverlayPack):
    pack.deploy()
    edited = pack.script() + "// 我加的一行\n"
    pack.write(SCRIPT, edited)
    before = pack.database()
    pack.scan()
    assert pack.database() == before

    pack.translate({"Good tip": "更好的提示", "Alpha": "新甲"})
    for _round in range(2):
        pack.deploy()
        assert pack.script() == edited
        assert pack.lang()["demo.a"] == "新甲"
        assert pack.report.manual_kept == [SCRIPT]


def test_new_script_version_is_used_after_removing_its_record(pack: OverlayPack):
    """模組包更新的新版腳本先保留並列出；移除該檔的紀錄後才以新內容為來源。"""
    pack.deploy()
    pack.write(SCRIPT, SCRIPT_TEXT + "// 新版\n")
    pack.scan()
    pack.deploy()
    assert pack.script() == SCRIPT_TEXT + "// 新版\n"
    assert pack.report.manual_kept == [SCRIPT]

    manifest = pack.root / "kubejs" / MANAGED_DIR / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    del data["files"][SCRIPT.removeprefix("kubejs/")]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    pack.scan()
    pack.deploy()
    assert "// 新版" in pack.script() and "好提示" in pack.script()
    assert pack.report.manual_kept == []


def test_files_without_candidates_keep_their_translations(pack: OverlayPack):
    """這次沒有讀到任何候選（例如只輸出 FTB）不代表譯文被撤回。"""
    pack.deploy()
    deployed = pack.lang()
    pack.write("kubejs/assets/other/lang/en_us.json", {"other.a": "Other"})
    pack.db._conn.execute(
        "DELETE FROM entry_origin WHERE source_path LIKE 'assets/demo/%'"
    )
    pack.db._conn.commit()
    scan = scan_pack_sources(pack.root, VERSION)
    pack.db.ingest(VERSION, [i for i in scan.items if i.mod_id.startswith("other")])
    pack.translate({"Other": "其他"})
    pack.deploy()

    assert pack.lang() == deployed
    assert pack.report.managed_untouched == [LANG]


def test_one_invalid_key_does_not_hold_back_the_whole_file(pack: OverlayPack):
    """單一鍵格式不符時只略過該鍵；同檔的舊譯文仍要更新。"""
    pack.write(
        "kubejs/assets/fmt/lang/en_us.json", {"fmt.a": "First", "fmt.b": "Use %s"}
    )
    pack.scan()
    pack.translate({"First": "第一"})
    pack.deploy()
    pack.translate({"First": "首先", "Use %s": "使用"})
    with pytest.raises(PackOutputError, match="格式驗證失敗"):
        pack.export()
    pack.deploy(allow_partial=True)

    target = pack.root / "kubejs/assets/fmt/lang/zh_tw.json"
    assert json.loads(target.read_text(encoding="utf-8")) == {"fmt.a": "首先"}
    assert "fmt.b" in pack.report.untranslated_fields[0]


def test_pack_without_record_is_never_cleaned(pack: OverlayPack):
    pack.write(LANG, {"demo.old": "不明來源", "demo.b": "作者的乙"})
    pack.scan()
    pack.deploy()

    assert pack.lang()["demo.old"] == "不明來源"
    assert pack.report.managed_removed == 0


@pytest.mark.parametrize("damage", ["manifest", "original"])
def test_damaged_record_stops_scan_and_export(pack: OverlayPack, damage: str):
    pack.deploy()
    folder = pack.root / "kubejs" / MANAGED_DIR
    if damage == "manifest":
        (folder / "manifest.json").write_text("{", encoding="utf-8")
    else:
        shutil.rmtree(folder / "originals")

    scan = scan_pack_sources(pack.root, VERSION)
    assert [issue["reason"] for issue in scan.issues] == ["managed_record_invalid"]
    assert scan.items == []
    with pytest.raises(PackOutputError, match="部署紀錄無法使用"):
        pack.export()


def test_preview_lists_changes_and_writes_nothing(pack: OverlayPack):
    overlay = pack.export()
    before = pack.snapshot()
    preview = plan_overlay_deployment(overlay, pack.root).as_dict()

    assert LANG in preview["change"]
    assert f"kubejs/{MANAGED_DIR}/manifest.json" in preview["add"]
    assert preview["keys"][LANG] == {
        "added": ["demo.a"],
        "changed": ["demo.b"],
        "removed": [],
    }
    assert pack.snapshot() == before


def test_rollback_restores_every_byte(pack: OverlayPack):
    before = pack.snapshot()
    backup = pack.deploy()
    assert pack.snapshot() != before

    rollback_overlay_deployment(backup, pack.root)
    assert pack.snapshot() == before
    assert not (pack.root / "kubejs" / MANAGED_DIR).exists()
    again = rollback_overlay_deployment(backup, pack.root)
    assert not again.restored and not again.removed


def test_rollback_stops_at_later_manual_edits(pack: OverlayPack):
    original_script = pack.script()
    backup = pack.deploy()
    pack.write(LANG, {"demo.mine": "後來改的"})
    edited = pack.snapshot()

    report = rollback_overlay_deployment(backup, pack.root)
    assert report.conflicts == [LANG]
    assert pack.snapshot() == edited

    report = rollback_overlay_deployment(backup, pack.root, skip_conflicts=True)
    assert pack.lang() == {"demo.mine": "後來改的"}
    assert pack.script() == original_script


@pytest.mark.parametrize("error", [OSError("磁碟已滿"), KeyboardInterrupt()])
def test_failure_midway_restores_the_pack(pack: OverlayPack, error: BaseException):
    plan = plan_overlay_deployment(pack.export(), pack.root)
    before = pack.snapshot()
    written: list[str] = []

    def fail(target: str) -> None:
        if len(written) == 2:
            raise error
        written.append(target)

    expected = OverlayDeployError if isinstance(error, OSError) else type(error)
    with pytest.raises(expected):
        apply_overlay_deployment(plan, pack.tmp / "backups", on_file=fail)
    assert len(written) == 2
    assert pack.snapshot() == before


def test_killed_deployment_can_be_rolled_back_or_continued(
    pack: OverlayPack, monkeypatch: pytest.MonkeyPatch
):
    """強制結束時沒有機會自動回復：日誌仍可回復，重新部署也能接續。"""
    overlay = pack.export()
    before = pack.snapshot()
    monkeypatch.setattr(
        overlay_deploy, "_recover_failed_deployment", lambda *_args: "killed"
    )

    def die(target: str) -> None:
        if target == LANG:
            raise OSError("killed")

    def kill() -> None:
        with pytest.raises(OverlayDeployError):
            apply_overlay_deployment(
                plan_overlay_deployment(overlay, pack.root),
                pack.tmp / "backups",
                on_file=die,
            )

    kill()
    assert pack.snapshot() != before
    (backup,) = (pack.tmp / "backups").iterdir()
    rollback_overlay_deployment(backup, pack.root)
    assert pack.snapshot() == before

    kill()
    plan = plan_overlay_deployment(overlay, pack.root)
    apply_overlay_deployment(plan, pack.tmp / "backups")
    assert plan_overlay_deployment(overlay, pack.root).pending == ()


def test_pack_changed_after_export_is_a_conflict(pack: OverlayPack):
    overlay = pack.export()
    pack.write(LANG, {"demo.new": "輸出後才改"})
    before = pack.snapshot()

    plan = plan_overlay_deployment(overlay, pack.root)
    assert plan.conflicts == (LANG,)
    with pytest.raises(OverlayDeployError, match="重新輸出"):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    assert pack.snapshot() == before


@pytest.mark.parametrize("damage", ["missing", "extra", "changed", "no_marker"])
def test_incomplete_overlay_is_rejected(pack: OverlayPack, damage: str):
    overlay = pack.export()
    target = overlay / LANG
    if damage == "missing":
        target.unlink()
    elif damage == "extra":
        (overlay / "kubejs" / "extra.js").write_text("", encoding="utf-8")
    elif damage == "changed":
        target.write_text("{}", encoding="utf-8")
    else:
        (overlay / ".minecraft-translate-overlay.json").unlink()

    with pytest.raises(OverlayDeployError):
        plan_overlay_deployment(overlay, pack.root)


def test_missing_resource_pack_never_falls_back(pack: OverlayPack):
    overlay = pack.export()
    with pytest.raises(OverlayDeployError, match="找不到指定的資源包"):
        plan_overlay_deployment(overlay, pack.root, resource_pack=pack.tmp / "pack.zip")


def test_locked_database_keeps_the_previous_output(pack: OverlayPack, tmp_path: Path):
    """資料庫讀不到時整個輸出失敗，不會用殘缺內容取代上一份。"""
    import sqlite3

    output = tmp_path / "overlay"
    export_pack_overlay(pack.db, pack.root, VERSION, output)
    before = {p: p.read_bytes() for p in output.rglob("*") if p.is_file()}
    pack.db._conn.execute("PRAGMA busy_timeout = 50")
    pack.db._conn.execute("PRAGMA journal_mode = DELETE")
    locker = sqlite3.connect(tmp_path / "translation.db")
    try:
        locker.execute("BEGIN EXCLUSIVE")
        with pytest.raises((sqlite3.OperationalError, PackOutputError)):
            export_pack_overlay(pack.db, pack.root, VERSION, output)
    finally:
        locker.close()

    assert {p: p.read_bytes() for p in output.rglob("*") if p.is_file()} == before


def test_command_line_previews_applies_and_rolls_back(pack: OverlayPack, capsys):
    overlay, root = str(pack.export()), str(pack.root)
    before = pack.snapshot()
    assert deploy_overlay.main(["preview", overlay, root]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert (LANG in preview["change"], preview["can_apply"]) == (True, True)
    backups = str(pack.tmp / "backups")
    apply = ["apply", overlay, root, "--backup", backups, "--plan-id"]
    assert deploy_overlay.main([*apply, "outdated"]) == 2
    assert pack.snapshot() == before
    capsys.readouterr()
    assert deploy_overlay.main([*apply, preview["plan_id"]]) == 0
    backup = json.loads(capsys.readouterr().out)["backup"]
    assert pack.lang()["demo.a"] == "甲"
    assert deploy_overlay.main(["rollback", backup, root]) == 0
    assert pack.snapshot() == before
    assert deploy_overlay.main(["preview", str(pack.tmp / "none"), root]) == 2


def test_last_managed_entry_leaves_an_empty_record(tmp_path: Path):
    """最後一個受管鍵撤回後，舊紀錄不可留在模組包繼續判斷之後的手動修改。"""
    value = OverlayPack(tmp_path)
    value.write("kubejs/assets/demo/lang/en_us.json", {"demo.a": "Alpha"})
    value.scan()
    value.translate({"Alpha": "甲"})
    value.deploy()
    value.translate({"Alpha": "Alpha"})
    value.deploy()
    assert load_managed_files(value.root / "kubejs") == {}

    value.write(LANG, {"demo.a": "甲"})
    assert not scan_pack_sources(value.root, VERSION).restored_sources
    value.db.close()


def test_record_without_manifest_is_rejected(pack: OverlayPack):
    pack.deploy()
    (pack.root / "kubejs" / MANAGED_DIR / "manifest.json").unlink()

    issues = scan_pack_sources(pack.root, VERSION).issues
    assert "managed_record_invalid" in {issue["reason"] for issue in issues}
    with pytest.raises(PackOutputError, match="部署紀錄無法使用"):
        pack.export()


def test_edit_during_export_is_a_conflict(
    pack: OverlayPack, monkeypatch: pytest.MonkeyPatch
):
    """讀完來源之後才發生的修改沒有寫進 overlay，部署時不可當成已處理。"""
    original = pack_output._write_output_ownership_marker

    def edit_first(*args: object) -> None:
        pack.write(LANG, {"demo.author": "輸出途中的手改"})
        original(*args)

    monkeypatch.setattr(pack_output, "_write_output_ownership_marker", edit_first)
    plan = plan_overlay_deployment(pack.export(), pack.root)

    assert plan.conflicts == (LANG,)


def test_edit_during_deployment_is_kept_and_the_rest_restored(pack: OverlayPack):
    plan = plan_overlay_deployment(pack.export(), pack.root)
    before = pack.snapshot()
    last = plan.pending[-1].target

    def edit(target: str) -> None:
        if target == last:
            (pack.root / last).write_text("// 部署途中的手改\n", encoding="utf-8")

    with pytest.raises(OverlayDeployError, match="保留現狀"):
        apply_overlay_deployment(plan, pack.tmp / "backups", on_file=edit)

    after = pack.snapshot()
    assert after.pop(last) != before.pop(last)
    assert after == before


def test_overlay_requires_the_resource_pack_it_relied_on(pack: OverlayPack):
    pack.write("kubejs/assets/jm/lang/pt_br.json", {"jm.west": "O"})
    pack.scan()
    item = ScanItem(KIND_LANG, "jm", "jm.west", "W", zh_tw="西")
    pack.db.ingest(VERSION, [item])
    pack.translate({"O": "的"})
    archive = pack.tmp / "pack.zip"
    with zipfile.ZipFile(archive, "w") as target:
        target.writestr("assets/jm/lang/zh_tw.json", json.dumps({"jm.west": "西"}))
    overlay = pack.export(resource_pack=archive)
    other = pack.tmp / "other.zip"
    with zipfile.ZipFile(other, "w") as target:
        target.writestr("pack.mcmeta", "{}")

    with pytest.raises(OverlayDeployError, match="和輸出時不同"):
        plan_overlay_deployment(overlay, pack.root)
    with pytest.raises(OverlayDeployError, match="和輸出時不同"):
        plan_overlay_deployment(overlay, pack.root, resource_pack=other)
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=archive)
    assert plan.inactive_resource_pack == "pack.zip"
    apply_overlay_deployment(plan, pack.tmp / "backups")

    pack.write("options.txt", 'resourcePacks:["vanilla","file/pack.zip"]\n')
    assert not plan_overlay_deployment(overlay, pack.root).inactive_resource_pack


def test_enabled_pack_relied_on_must_stay_the_same(pack: OverlayPack):
    add_foreign_key(pack)
    enabled = lang_pack(pack.root / "resourcepacks/used.zip", "西")
    pack.write("options.txt", 'resourcePacks:["file/used.zip"]\n')
    overlay = pack.export()
    plan = plan_overlay_deployment(overlay, pack.root)
    assert (pack.report.mod_provided_skipped, plan.inactive_resource_pack) == (1, "")

    enabled.unlink()
    with pytest.raises(OverlayDeployError, match="和輸出時不同"):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    with pytest.raises(OverlayDeployError, match="和輸出時不同"):
        plan_overlay_deployment(overlay, pack.root)


@pytest.mark.parametrize("override", ["West", ""])
def test_higher_pack_without_translation_keeps_the_key_in_the_overlay(
    pack: OverlayPack, override: str
):
    """上層資源包把鍵蓋成英文或空字串時，下層與 jar 的繁中不會顯示。"""
    add_foreign_key(pack)
    archive = lang_pack(pack.root / "resourcepacks/pack.zip", "西")
    lang_pack(pack.root / "resourcepacks/top.zip", override)
    pack.write("options.txt", 'resourcePacks:["file/pack.zip","file/top.zip"]\n')

    for options in ({}, {"resource_pack": archive}):
        overlay = pack.export(**options)
        values = json.loads(
            (overlay / "kubejs/assets/jm/lang/zh_tw.json").read_text(encoding="utf-8")
        )
        assert values == {"jm.west": "西"}


def test_file_unchanged_at_preview_is_checked_again(pack: OverlayPack):
    pack.deploy()
    plan = plan_overlay_deployment(pack.export(), pack.root)
    assert LANG in plan.as_dict()["same"]
    pack.write(LANG, {"demo.author": "預覽後的手改"})

    with pytest.raises(OverlayDeployError, match="預覽之後檔案又被改過"):
        apply_overlay_deployment(plan, pack.tmp / "backups")


def test_translation_provided_by_a_mod_must_still_be_there(pack: OverlayPack):
    add_foreign_key(pack)
    jar = lang_pack(pack.root / "mods/jm.jar", "西")
    overlay = pack.export()
    plan_overlay_deployment(overlay, pack.root)

    jar.unlink()
    with pytest.raises(OverlayDeployError, match="和輸出時不同"):
        plan_overlay_deployment(overlay, pack.root)


def test_pack_enabled_above_after_export_is_rejected(pack: OverlayPack):
    add_foreign_key(pack)
    lang_pack(pack.root / "resourcepacks/used.zip", "西")
    lang_pack(pack.root / "resourcepacks/top.zip", "West")
    pack.write("options.txt", 'resourcePacks:["file/used.zip"]\n')
    overlay = pack.export()

    pack.write("options.txt", 'resourcePacks:["file/used.zip","file/top.zip"]\n')
    with pytest.raises(OverlayDeployError, match="和輸出時不同"):
        plan_overlay_deployment(overlay, pack.root)


def test_source_changed_after_export_is_a_conflict(pack: OverlayPack):
    source = "kubejs/assets/demo/lang/en_us.json"
    overlay = pack.export()
    plan = plan_overlay_deployment(overlay, pack.root)
    values = json.loads((pack.root / source).read_text(encoding="utf-8"))
    pack.write(source, {**values, "demo.a": "Completely new text"})

    with pytest.raises(OverlayDeployError, match="來源檔又被改過"):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    assert plan_overlay_deployment(overlay, pack.root).conflicts == (source,)


def test_missing_record_of_new_files_is_not_treated_as_a_clean_pack(pack: OverlayPack):
    """全部檔案都由工具新建時沒有原始檔；清單遺失後只剩空資料夾，仍不可當成沒有部署過。"""
    pack.deploy()
    folder = pack.root / "kubejs" / MANAGED_DIR
    shutil.rmtree(folder)
    folder.mkdir()

    assert scan_pack_sources(pack.root, VERSION).items == []
    with pytest.raises(PackOutputError, match="部署紀錄無法使用"):
        pack.export()


@pytest.mark.parametrize("entrance", ["scanner", "pipeline"])
def test_damaged_record_keeps_the_stored_references(pack: OverlayPack, entrance: str):
    pack.deploy()
    pack.db._conn.execute(
        "INSERT INTO source_reference (mc_version, pack_scope, source_kind,"
        " source_path, selector, target_kind, target_key, status)"
        " VALUES (?, ?, 'kubejs_script', 'a.js', 's', 'lang', 'demo.a', 'missing')",
        (VERSION, scan_pack_sources(pack.root, VERSION).pack_scope),
    )
    pack.db._conn.commit()
    (pack.root / "kubejs" / MANAGED_DIR / "manifest.json").write_text("{", "utf-8")
    result = scan_pack_sources(pack.root, VERSION)
    if entrance == "scanner":
        _ingest_pack_result(pack.db, None, result, VERSION, None)
    else:
        _sync_database(
            pack.db, result, [], PackPipelineOptions(version=VERSION), "run", None
        )

    count = "SELECT COUNT(*) FROM source_reference WHERE source_path = 'a.js'"
    assert pack.db._conn.execute(count).fetchone()[0] == 1


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("好提示", "我改的提示"),
        ("好提示", "My own tip"),
        ("  event.add(", "event.add( "),
    ],
)
def test_edited_injected_line_is_a_manual_edit(pack: OverlayPack, old: str, new: str):
    """譯文行被改寫或重新排版後，仍不可當成新的原文。"""
    pack.deploy()
    edited = pack.script().replace(old, new)
    pack.write(SCRIPT, edited)
    before = pack.database()
    pack.scan()
    assert pack.database() == before

    pack.deploy()
    assert (pack.script(), pack.report.manual_kept) == (edited, [SCRIPT])


def test_quest_files_are_never_deployed(pack: OverlayPack):
    quest = "config/ftbquests/quests/chapters/a.snbt"
    pack.write(quest, '{ quests: [{ id: "0000000000000001", title: "Start here" }] }')
    pack.scan()
    pack.translate({"Start here": "從這裡開始"})
    overlay = pack.export()
    assert (overlay / quest).is_file()

    with pytest.raises(OverlayDeployError, match="只選 KubeJS"):
        plan_overlay_deployment(overlay, pack.root)


def test_changed_source_of_skipped_keys_is_a_conflict(pack: OverlayPack):
    add_foreign_key(pack)
    lang_pack(pack.root / "mods/jm.jar", "西")
    overlay = pack.export()
    assert pack.report.mod_provided_skipped == 1

    source = "kubejs/assets/jm/lang/pt_br.json"
    pack.write(source, {"jm.west": "Oeste"})
    assert plan_overlay_deployment(overlay, pack.root).conflicts == (source,)


def test_inactive_pack_must_not_depend_on_its_later_position(pack: OverlayPack):
    """還沒啟用的資源包之後可能放在舊資源包下面；兩者文字不同時不可先部署。"""
    add_foreign_key(pack)
    new = lang_pack(pack.tmp / "new.zip", "西")
    old = lang_pack(pack.root / "resourcepacks/old.zip", "西方")
    pack.write("options.txt", 'resourcePacks:["file/old.zip"]\n')
    overlay = pack.export(resource_pack=new)
    blocked = plan_overlay_deployment(overlay, pack.root, resource_pack=new)
    assert blocked.as_dict()["inactive_conflicts"] == ["jm:jm.west"]
    with pytest.raises(OverlayDeployError, match="移到最上層"):
        apply_overlay_deployment(blocked, pack.tmp / "backups")

    shutil.copy2(new, old.with_name("new.zip"))
    pack.write("options.txt", 'resourcePacks:["file/old.zip","file/new.zip"]\n')
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new)
    assert plan.inactive_resource_pack == ""


def test_key_only_in_a_lower_pack_is_written_to_the_overlay(pack: OverlayPack):
    """只有舊資源包提供的鍵照常寫入，停用舊資源包後仍有譯文。"""
    add_foreign_key(pack)
    lang_pack(pack.root / "resourcepacks/old.zip", "舊的西")
    empty = pack.tmp / "new.zip"
    with zipfile.ZipFile(empty, "w") as target:
        target.writestr("assets/other/lang/zh_tw.json", "{}")
    pack.write("options.txt", 'resourcePacks:["file/old.zip"]\n')

    overlay = pack.export(resource_pack=empty)
    assert pack.report.mod_provided_skipped == 0
    assert (overlay / "kubejs/assets/jm/lang/zh_tw.json").is_file()


def test_text_of_a_lower_pack_is_not_replaced_without_consent(pack: OverlayPack):
    new = custom_pack_below(pack)
    overlay = pack.export(resource_pack=new)
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new)
    before = pack.snapshot()

    assert plan.as_dict()["replaced_pack_texts"] == {
        "custom.zip": [{"key": "jm:jm.west", "before": "自訂的西", "after": "西"}]
    }
    with pytest.raises(OverlayDeployError, match="custom.zip"):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    assert pack.snapshot() == before

    accepted = plan_overlay_deployment(
        overlay, pack.root, resource_pack=new, replace_packs=["custom.zip"]
    )
    apply_overlay_deployment(accepted, pack.tmp / "backups")
    assert pack.adopted("jm", "jm.west") == "西"


def test_retired_translation_pack_can_be_disabled_after_deployment(pack: OverlayPack):
    """同意取代舊翻譯包後，把它從啟用清單移除，仍顯示中文。"""
    new = custom_pack_below(pack, "old.zip")
    pack.deploy(resource_pack=new, replace_packs=["old.zip"])

    pack.write("options.txt", 'resourcePacks:["file/new.zip"]\n')
    assert pack.adopted("jm", "jm.west") == "西"


def test_custom_pack_stays_above_a_different_text_in_the_mod(pack: OverlayPack):
    """新包沒有該鍵，自訂包與 jar 都有：overlay 不寫入，採用值不變。"""
    new = custom_pack_below(pack)
    lang_pack(pack.root / "mods/jm.jar", "模組的西")
    overlay = pack.export(resource_pack=new)
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new)

    assert plan.replaced_texts == {}
    apply_overlay_deployment(plan, pack.tmp / "backups")
    assert pack.adopted("jm", "jm.west") == "自訂的西"
    pack.write("options.txt", 'resourcePacks:["file/new.zip"]\n')
    assert pack.adopted("jm", "jm.west") == "模組的西"


def test_new_content_under_the_same_name_does_not_hide_a_custom_pack(pack: OverlayPack):
    """同名資源包換成新內容後多出下層自訂包的鍵，也要先同意。"""
    installed = custom_pack_below(pack)
    installed_bytes = installed.read_bytes()
    new = lang_pack(pack.tmp / "build/new.zip", "新的西")
    overlay = pack.export(resource_pack=new)
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new)

    assert "resourcepacks/new.zip" in plan.as_dict()["change"]
    assert plan.unconfirmed_packs == ("custom.zip", "new.zip")
    with pytest.raises(OverlayDeployError, match="custom.zip"):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    assert installed.read_bytes() == installed_bytes


@pytest.mark.parametrize("change", ["order", "content", "disabled"])
def test_packs_changed_between_preview_and_apply_are_rejected(
    pack: OverlayPack, change: str
):
    new = custom_pack_below(pack)
    third = lang_pack(pack.root / "resourcepacks/third.zip", "第三個西")
    names = '"file/third.zip","file/custom.zip","file/new.zip"'
    pack.write("options.txt", f"resourcePacks:[{names}]\n")
    overlay = pack.export(resource_pack=new)
    consent = {"replace_packs": ["custom.zip", "third.zip"]}
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new, **consent)
    if change == "order":
        names = '"file/custom.zip","file/third.zip","file/new.zip"'
    elif change == "content":
        lang_pack(pack.root / "resourcepacks/custom.zip", "又改過的西")
    else:
        names = '"file/third.zip","file/new.zip"'
    pack.write("options.txt", f"resourcePacks:[{names}]\n")
    before = pack.snapshot()

    with pytest.raises(OverlayDeployError, match="又被改過"):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    assert pack.snapshot() == before
    assert third.is_file()


def test_pack_exported_under_another_name_keeps_its_enabled_state(pack: OverlayPack):
    """輸出時叫 pack.zip、部署時叫 翻譯包.zip：以部署檔名判斷啟用與順序。"""
    add_foreign_key(pack)
    exported = lang_pack(pack.tmp / "pack.zip", "西")
    deployed = pack.tmp / "翻譯包.zip"
    shutil.copy2(exported, deployed)
    lang_pack(pack.root / "resourcepacks/old.zip", "舊的西")
    shutil.copy2(exported, pack.root / "resourcepacks/翻譯包.zip")
    overlay = pack.export(resource_pack=exported)

    pack.write("options.txt", 'resourcePacks:["file/old.zip","file/翻譯包.zip"]\n')
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=deployed)
    assert (plan.inactive_resource_pack, plan.replaced_texts) == ("", {})
    pack.write("options.txt", 'resourcePacks:["file/翻譯包.zip","file/old.zip"]\n')
    with pytest.raises(OverlayDeployError, match="順序和輸出時不同"):
        plan_overlay_deployment(overlay, pack.root, resource_pack=deployed)
    pack.write("options.txt", 'resourcePacks:["file/old.zip"]\n')
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=deployed)
    with pytest.raises(OverlayDeployError, match="還沒啟用"):
        apply_overlay_deployment(plan, pack.tmp / "backups")


@pytest.mark.parametrize("edit", ["reformat", "reorder", "partial", "source", "empty"])
def test_any_edit_of_a_deployed_script_is_kept_and_not_scanned(
    pack: OverlayPack, edit: str
):
    """重新排版、重排注入內容、刪改部分內容或改動原文，都不覆寫，也不當成新原文。"""
    pack.deploy()
    text = pack.script()
    lines = text.splitlines()
    edited = {
        "reformat": "\n\n".join(line.strip() for line in lines),
        "reorder": "\n".join(reversed(lines)),
        "partial": "\n".join(line for line in lines if "好提示" not in line),
        "source": text + "\n// 模組更新\nevent.add('demo:new', 'Brand new tip')\n",
        "empty": "",
    }[edit]
    assert edited != text
    pack.write(SCRIPT, edited)
    before = pack.database()
    pack.scan()
    assert pack.database() == before

    pack.deploy()
    assert (pack.script(), pack.report.manual_kept) == (edited, [SCRIPT])
    pack.scan()
    assert pack.database() == before
