"""部署時保護使用者的檔案：腳本手動修改、資源包取代與停用舊包的影響。"""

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
    OverlayPack,
    add_foreign_key,
    custom_pack_below,
    lang_pack,
    make_pack,
)
from tools import deploy_overlay
from translation_tool.translation_db import overlay_deploy
from translation_tool.translation_db.managed_kubejs import (
    DEPLOYING_MARKER,
    MANAGED_DIR,
    load_managed_files,
)
from translation_tool.translation_db.overlay_deploy import (
    OverlayDeployError,
    apply_overlay_deployment,
    apply_script_reapply,
    plan_overlay_deployment,
    plan_script_reapply,
    rollback_overlay_deployment,
)
from translation_tool.translation_db.pack_output import PackOutputError
from translation_tool.translation_db.pack_sources import scan_pack_sources

_NEW_LANG = "assets/jm/lang/zh_tw.json"
_MANIFEST = f"kubejs/{MANAGED_DIR}/manifest.json"


@pytest.fixture
def pack(tmp_path: Path):
    value = make_pack(tmp_path)
    yield value
    value.db.close()


def _zip(path: Path, files: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as target:
        for name, content in files.items():
            text = content if isinstance(content, str) else json.dumps(content)
            target.writestr(name, text)
    return path


def _enable(pack: OverlayPack, *names: str) -> None:
    listed = json.dumps([f"file/{name}" for name in names], ensure_ascii=False)
    pack.write("options.txt", f"resourcePacks:{listed}\n")


# --- 腳本手動修改 ---------------------------------------------------------


@pytest.mark.parametrize("candidate", [True, False])
def test_script_restored_to_the_original_is_a_manual_edit(
    pack: OverlayPack, candidate: bool
):
    """使用者把已部署的腳本完整換回原文後，不可再注入譯文。"""
    pack.deploy()
    assert pack.script() != SCRIPT_TEXT
    pack.write(SCRIPT, SCRIPT_TEXT)
    before = pack.database()
    pack.scan()
    assert pack.database() == before
    if not candidate:
        pack.translate({"Good tip": "Good tip"})

    for _round in range(2):
        pack.deploy()
        assert pack.script() == SCRIPT_TEXT
        assert pack.report.manual_kept == [SCRIPT]


def test_edited_script_without_candidates_is_listed(pack: OverlayPack):
    """本批沒有該腳本的譯文時，手改仍要列出。"""
    pack.deploy()
    edited = pack.script() + "\n// 手改\n"
    pack.write(SCRIPT, edited)
    pack.translate({"Good tip": "Good tip"})
    pack.deploy()

    assert pack.script() == edited
    assert pack.report.manual_kept == [SCRIPT]


_SECOND = "kubejs/client_scripts/second.js"
_SECOND_TEXT = SCRIPT_TEXT.replace("Good tip", "Other tip")


def _two_scripts(pack: OverlayPack) -> None:
    pack.write(_SECOND, _SECOND_TEXT)
    pack.scan()
    pack.translate({"Other tip": "另一個提示"})
    pack.deploy()
    assert "另一個提示" in (pack.root / _SECOND).read_text(encoding="utf-8")


def test_only_the_named_script_is_reapplied(pack: OverlayPack):
    """兩個腳本都換回原文，只授權一個：另一個逐位元組不變，也不成為新來源。"""
    _two_scripts(pack)
    pack.write(SCRIPT, SCRIPT_TEXT)
    pack.write(_SECOND, _SECOND_TEXT)
    second = (pack.root / _SECOND).read_bytes()
    before, database = pack.snapshot(), pack.database()

    backup = apply_script_reapply(
        plan_script_reapply(pack.root, ["client_scripts/tip.js"]), pack.tmp / "backups"
    )
    assert pack.script() == SCRIPT_TEXT
    rollback_overlay_deployment(backup, pack.root)
    assert pack.snapshot() == before

    apply_script_reapply(plan_script_reapply(pack.root, [SCRIPT]), pack.tmp / "backups")
    for _round in range(2):
        pack.deploy()
        pack.scan()
        assert "好提示" in pack.script()
        assert (pack.root / _SECOND).read_bytes() == second
        assert pack.report.manual_kept == [_SECOND]
        assert pack.database() == database


@pytest.mark.parametrize(
    ("script", "content", "reason"),
    [
        (SCRIPT, "// 新版或手改\n", "無法確認"),
        (SCRIPT, None, "已被刪除"),
        (_SECOND, _SECOND_TEXT, "不是本工具部署過的腳本"),
        ("../options.txt", None, "不是本工具部署過的腳本"),
        (LANG, "{}", "不是本工具部署過的腳本"),
    ],
)
def test_reapply_refuses_what_it_cannot_confirm(
    pack: OverlayPack, script: str, content: str | None, reason: str
):
    pack.deploy()
    if content is not None:
        pack.write(script, content)
    elif script == SCRIPT:
        (pack.root / script).unlink()
    before = pack.snapshot()
    with pytest.raises(OverlayDeployError, match=reason):
        plan_script_reapply(pack.root, [script])
    assert pack.snapshot() == before


def test_reapply_refuses_unmodified_and_later_changed_scripts(pack: OverlayPack):
    pack.deploy()
    with pytest.raises(OverlayDeployError, match="沒有手動修改"):
        plan_script_reapply(pack.root, [SCRIPT])
    pack.write(SCRIPT, SCRIPT_TEXT)
    plan = plan_script_reapply(pack.root, [SCRIPT])
    pack.write(SCRIPT, SCRIPT_TEXT + "// 預覽後的修改\n")
    before = pack.snapshot()
    with pytest.raises(OverlayDeployError):
        apply_script_reapply(plan, pack.tmp / "backups")
    assert pack.snapshot() == before


def _reapply(pack: OverlayPack) -> Path:
    """把部署過的腳本換回原文，並同意重新套用。"""
    pack.write(SCRIPT, SCRIPT_TEXT)
    plan = plan_script_reapply(pack.root, [SCRIPT])
    return apply_script_reapply(plan, pack.tmp / "backups")


def test_consent_does_not_cover_an_edit_made_afterwards(pack: OverlayPack):
    """同意之後又改檔並重新掃描：新內容要保留，之後換回原文也不再沿用舊同意。"""
    pack.deploy()
    _reapply(pack)
    edited = SCRIPT_TEXT + "// 同意之後的修改\n"
    pack.write(SCRIPT, edited)
    for _round in range(2):
        pack.scan()
        pack.deploy()
        assert pack.report.manual_kept == [SCRIPT]
        assert pack.script() == edited

    pack.write(SCRIPT, SCRIPT_TEXT)
    pack.scan()
    pack.deploy()
    assert pack.report.manual_kept == [SCRIPT]
    assert pack.script() == SCRIPT_TEXT


def test_consent_is_used_once(pack: OverlayPack):
    """成功套用後恢復保護：再換回原文又算手動修改。"""
    pack.deploy()
    _reapply(pack)
    pack.scan()
    pack.deploy()
    assert "好提示" in pack.script()
    pack.write(SCRIPT, SCRIPT_TEXT)
    pack.deploy()
    assert pack.report.manual_kept == [SCRIPT]
    assert pack.script() == SCRIPT_TEXT


def test_consent_waits_for_a_translation(pack: OverlayPack):
    """同意後本次沒有譯文：同意留到有譯文時；期間改過檔案就恢復保護。"""
    pack.deploy()
    _reapply(pack)
    pack.translate({"Good tip": "Good tip"})
    pack.deploy()
    assert pack.script() == SCRIPT_TEXT
    kept = pack.snapshot()

    pack.translate({"Good tip": "新提示"})
    backup = pack.deploy()
    assert "新提示" in pack.script()
    rollback_overlay_deployment(backup, pack.root)
    assert pack.snapshot() == kept

    edited = SCRIPT_TEXT + "// 修改\n"
    pack.write(SCRIPT, edited)
    pack.scan()
    pack.deploy()
    assert pack.report.manual_kept == [SCRIPT]
    assert pack.script() == edited


def test_consent_ends_when_the_script_disappears(pack: OverlayPack):
    pack.deploy()
    _reapply(pack)
    (pack.root / SCRIPT).unlink()
    pack.translate({"Good tip": "Good tip"})
    pack.deploy()
    assert pack.report.managed_deleted == [SCRIPT]
    assert not (pack.root / SCRIPT).exists()
    pack.write(SCRIPT, SCRIPT_TEXT)
    pack.translate({"Good tip": "新提示"})
    pack.deploy()
    assert pack.report.manual_kept == [SCRIPT]
    assert pack.script() == SCRIPT_TEXT


def test_consent_survives_a_failed_deployment(pack: OverlayPack):
    """部署失敗並回復後，內容仍是同意過的那一版，可以直接重試。"""
    pack.deploy()
    _reapply(pack)
    pack.translate({"Good tip": "新提示"})
    before = pack.snapshot()

    def fail(target: str) -> None:
        if target == SCRIPT:
            raise OSError("disk")

    plan = plan_overlay_deployment(pack.export(), pack.root)
    with pytest.raises(OverlayDeployError, match="已回復到部署前"):
        apply_overlay_deployment(plan, pack.tmp / "backups", on_file=fail)
    assert pack.snapshot() == before
    pack.deploy()
    assert "新提示" in pack.script()


def test_edit_between_export_and_deployment_after_consent(pack: OverlayPack):
    pack.deploy()
    _reapply(pack)
    overlay = pack.export()
    plan = plan_overlay_deployment(overlay, pack.root)
    pack.write(SCRIPT, SCRIPT_TEXT + "// 輸出後的修改\n")
    before = pack.snapshot()
    with pytest.raises(OverlayDeployError):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    assert plan_overlay_deployment(overlay, pack.root).conflicts == (SCRIPT,)
    assert pack.snapshot() == before


def test_consent_is_not_carried_to_another_instance(pack: OverlayPack):
    """同意記在該實例；整個資料夾複製到別處時要重新確認。"""
    pack.deploy()
    _reapply(pack)
    pack.root = Path(shutil.copytree(pack.root, pack.tmp / "copied"))
    pack.deploy()
    assert pack.report.manual_kept == [SCRIPT]
    assert pack.script() == SCRIPT_TEXT


def _preview_with_an_edited_script(pack: OverlayPack):
    """手改過、本次又沒有候選譯文的腳本；其他檔案仍有內容要部署。"""
    pack.deploy()
    pack.write(SCRIPT, pack.script() + "// 修改 A\n")
    pack.translate({"Good tip": "Good tip", "Alpha": "新甲"})
    overlay = pack.export()
    assert pack.report.manual_kept == [SCRIPT]
    plan = plan_overlay_deployment(overlay, pack.root)
    assert plan.pending
    assert SCRIPT not in [change.target for change in plan.changes]
    assert plan_overlay_deployment(overlay, pack.root).plan_id == plan.plan_id
    return overlay, plan


@pytest.mark.parametrize("deleted", [False, True])
def test_script_without_candidates_changed_after_the_preview(
    pack: OverlayPack, *, deleted: bool
):
    """預覽時是修改 A，套用前變成 B 或消失：舊預覽要拒絕，重新預覽才可套用。"""
    overlay, plan = _preview_with_an_edited_script(pack)
    if deleted:
        (pack.root / SCRIPT).unlink()
    else:
        pack.write(SCRIPT, pack.script() + "// 修改 B\n")
    before = pack.snapshot()
    with pytest.raises(OverlayDeployError, match="又被改過"):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    assert pack.snapshot() == before

    again = plan_overlay_deployment(overlay, pack.root)
    assert again.plan_id != plan.plan_id
    apply_overlay_deployment(again, pack.tmp / "backups")
    assert pack.snapshot().get(SCRIPT) == before.get(SCRIPT)
    assert pack.lang()["demo.a"] == "新甲"


def test_script_without_candidates_changed_while_deploying(pack: OverlayPack):
    """寫入途中才又改變：部署回復並拒絕，新內容保留。"""
    _overlay, plan = _preview_with_an_edited_script(pack)
    before = pack.snapshot()
    edited = pack.script() + "// 寫入途中的修改\n"

    with pytest.raises(OverlayDeployError, match="部署途中檔案又被改過"):
        apply_overlay_deployment(
            plan,
            pack.tmp / "backups",
            on_file=lambda _target: pack.write(SCRIPT, edited),
        )
    assert pack.snapshot() == {**before, SCRIPT: edited.encode("utf-8")}


def test_consent_is_bound_to_the_previewed_content(
    pack: OverlayPack, monkeypatch: pytest.MonkeyPatch
):
    """預覽期間腳本改變又改回：同意只能記到預覽顯示的那一版。"""
    pack.deploy()
    pack.write(SCRIPT, SCRIPT_TEXT)
    edited = SCRIPT_TEXT + "// B\n"
    build, hits = overlay_deploy.manifest_with_reapply, []

    def changed_meanwhile(*args: object) -> bytes:
        hits.append(args)
        pack.write(SCRIPT, edited)
        try:
            return build(*args)
        finally:
            pack.write(SCRIPT, SCRIPT_TEXT)

    with monkeypatch.context() as patch:
        patch.setattr(overlay_deploy, "manifest_with_reapply", changed_meanwhile)
        _reapply(pack)
    assert hits
    pack.write(SCRIPT, edited)
    pack.deploy()
    assert pack.report.manual_kept == [SCRIPT]
    assert pack.script() == edited


@pytest.mark.parametrize("target", [SCRIPT, _MANIFEST])
def test_reapply_checks_again_right_before_writing(
    pack: OverlayPack, monkeypatch: pytest.MonkeyPatch, target: str
):
    pack.deploy()
    pack.write(SCRIPT, SCRIPT_TEXT)
    plan = plan_script_reapply(pack.root, [SCRIPT])
    save = overlay_deploy._write_backup
    changed = (pack.root / target).read_text(encoding="utf-8") + "\n"

    def save_then_change(*args: object) -> str:
        tag = save(*args)
        pack.write(target, changed)
        return tag

    monkeypatch.setattr(overlay_deploy, "_write_backup", save_then_change)
    with pytest.raises(OverlayDeployError, match="寫入前檔案又被改過"):
        apply_script_reapply(plan, pack.tmp / "backups")
    assert (pack.root / target).read_text(encoding="utf-8") == changed


def test_unreadable_script_stops_export_and_deployment(
    pack: OverlayPack, monkeypatch: pytest.MonkeyPatch
):
    overlay, plan = _preview_with_an_edited_script(pack)
    before = pack.snapshot()
    read = Path.read_bytes
    denied = []

    def deny(self: Path) -> bytes:
        if self == pack.root / SCRIPT:
            denied.append(self)
            raise PermissionError("locked")
        return read(self)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", deny)
        with pytest.raises(OverlayDeployError, match="讀不到"):
            apply_overlay_deployment(plan, pack.tmp / "backups")
        with pytest.raises(OverlayDeployError, match="讀不到"):
            plan_overlay_deployment(overlay, pack.root)
        with pytest.raises(OverlayDeployError, match="讀不到"):
            plan_script_reapply(pack.root, [SCRIPT])
    assert denied
    assert pack.snapshot() == before


def test_reapply_and_status_from_the_command_line(pack: OverlayPack, capsys):
    pack.deploy()
    pack.write(SCRIPT, SCRIPT_TEXT)
    root = str(pack.root)
    assert deploy_overlay.main(["status", root]) == 0
    assert json.loads(capsys.readouterr().out) == {"manual": [SCRIPT], "deleted": []}

    before = pack.snapshot()
    command = ["reapply", root, "--script", "client_scripts/tip.js"]
    assert deploy_overlay.main(command) == 0
    plan_id = json.loads(capsys.readouterr().out)["plan_id"]
    assert pack.snapshot() == before
    confirm = [*command, "--backup", str(pack.tmp / "backups"), "--plan-id"]
    assert deploy_overlay.main([*confirm, "outdated"]) == 2
    assert pack.snapshot() == before
    assert deploy_overlay.main([*confirm, plan_id]) == 0
    capsys.readouterr()
    deploy_overlay.main(["status", root])
    assert json.loads(capsys.readouterr().out)["manual"] == []


def test_translations_continue_after_a_normal_rollback(pack: OverlayPack):
    """工具自己回復的原文不是手動修改：第一次與後續部署回復後都能再更新。"""
    first = pack.deploy()
    rollback_overlay_deployment(first, pack.root)
    assert pack.script() == SCRIPT_TEXT
    pack.deploy()
    pack.translate({"Good tip": "更好的提示"})
    second = pack.deploy()
    rollback_overlay_deployment(second, pack.root)
    assert "好提示" in pack.script()

    pack.translate({"Good tip": "最好的提示"})
    pack.deploy()
    assert "最好的提示" in pack.script()
    assert pack.report.manual_kept == []


def test_language_key_restored_to_the_author_value_is_kept(pack: OverlayPack):
    """語系鍵換回作者原值也算手動修改；譯文撤回再提供後仍記得。"""
    pack.deploy()
    pack.write(LANG, {**pack.lang(), "demo.b": "作者的乙"})
    edited = f"{LANG}:demo.b"
    for values in (
        {"Alpha": "新甲"},
        {"Alpha": "Alpha", "Beta": "Beta"},
        {"Alpha": "甲", "Beta": "新乙"},
    ):
        pack.translate(values)
        pack.deploy()
        assert pack.lang()["demo.b"] == "作者的乙"
        assert pack.report.manual_kept == [edited]
    assert pack.lang()["demo.a"] == "甲"


def test_deleted_files_are_listed_and_scripts_are_not_recreated(pack: OverlayPack):
    pack.deploy()
    deployed = pack.script()
    (pack.root / SCRIPT).unlink()
    pack.translate({"Good tip": "Good tip"})
    pack.deploy()
    assert not (pack.root / SCRIPT).exists()
    assert pack.report.managed_deleted == [SCRIPT]
    assert pack.report.manual_kept == []

    # 之後把部署過的版本放回來，仍認得出譯文是本工具寫的
    pack.write(SCRIPT, deployed)
    before = pack.database()
    pack.scan()
    assert pack.database() == before


def test_unreadable_language_file_is_listed(pack: OverlayPack):
    pack.deploy()
    pack.write(LANG, "{ 壞掉")
    with pytest.raises(PackOutputError):
        pack.export()
    assert deploy_overlay.main(["status", str(pack.root)]) == 0
    pack.db._conn.execute("DELETE FROM entry_origin WHERE source_path LIKE 'assets/%'")
    pack.db._conn.commit()
    pack.deploy()
    assert pack.report.manual_kept == [LANG]
    assert pack.report.managed_untouched == []


def test_files_kept_by_a_rollback_keep_their_record(pack: OverlayPack):
    """略過衝突的回復保留手改檔案；其中的譯文之後不可變成原文。"""
    translated = {row[0] for row in pack.db._q("SELECT zh_tw FROM translation")}
    originals = {row[0] for row in pack.db._q("SELECT en_us FROM entry")}
    backup = pack.deploy()
    pack.write(LANG, {**pack.lang(), "demo.mine": "我加的"})
    edited = pack.script() + "// 我加的一行\n"
    pack.write(SCRIPT, edited)
    report = rollback_overlay_deployment(backup, pack.root, skip_conflicts=True)
    assert set(report.conflicts) == {LANG, SCRIPT}
    kept = pack.snapshot()
    rollback_overlay_deployment(backup, pack.root, skip_conflicts=True)
    assert pack.snapshot() == kept

    pack.scan()
    # 只有使用者自己加的鍵是新內容；本工具寫的譯文沒有變成原文或自帶繁中
    texts = {row[0] for row in pack.db._q("SELECT zh_tw FROM translation")}
    assert texts - translated == {"我加的"}
    sources = {row[0] for row in pack.db._q("SELECT en_us FROM entry")}
    assert sources - originals == set()
    pack.deploy()
    assert pack.script() == edited
    assert pack.report.manual_kept == [f"{LANG}:demo.mine", SCRIPT]


def test_interrupted_deployment_blocks_scan_and_export(
    pack: OverlayPack, monkeypatch: pytest.MonkeyPatch
):
    """強制結束後，還沒寫入的腳本看起來像換回原文；要先回復或重新套用。"""
    overlay = pack.export()
    before = pack.snapshot()

    def kill(target: str) -> None:
        if target == SCRIPT:
            raise OSError("killed")

    with monkeypatch.context() as patch:
        patch.setattr(overlay_deploy, "_recover_failed_deployment", lambda *_a: "")
        for _attempt in range(2):
            with pytest.raises(OverlayDeployError):
                plan = plan_overlay_deployment(overlay, pack.root)
                apply_overlay_deployment(plan, pack.tmp / "backups", on_file=kill)
            middle = pack.snapshot()
    marker = pack.root / "kubejs" / DEPLOYING_MARKER
    second = Path(json.loads(marker.read_text(encoding="utf-8"))["backup"])
    (first,) = set((pack.tmp / "backups").iterdir()) - {second}

    issues = scan_pack_sources(pack.root, "1.21.1").issues
    assert [issue["reason"] for issue in issues] == ["managed_record_invalid"]
    with pytest.raises(PackOutputError, match="上次部署沒有完成"):
        pack.export()
    with pytest.raises(OverlayDeployError, match="另一次部署沒有完成"):
        rollback_overlay_deployment(first, pack.root)
    assert pack.snapshot() == middle

    rollback_overlay_deployment(second, pack.root)
    rollback_overlay_deployment(first, pack.root)
    assert pack.snapshot() == before

    plan = plan_overlay_deployment(overlay, pack.root)
    apply_overlay_deployment(plan, pack.tmp / "backups")
    assert not marker.exists()
    pack.deploy()
    assert pack.report.manual_kept == []


@pytest.mark.parametrize("edited", [False, True])
def test_interrupted_rollback_can_be_finished(
    pack: OverlayPack, monkeypatch: pytest.MonkeyPatch, *, edited: bool
):
    """回復到一半被中止：掃描先停止，再執行一次就完成，手改檔案的紀錄也還在。"""
    before = pack.snapshot()
    backup = pack.deploy()
    if edited:
        pack.write(SCRIPT, pack.script() + "// 我加的一行\n")
    write = overlay_deploy.atomic_write_bytes

    def stop(path: Path, content: bytes, **kwargs: str) -> None:
        if path.name == "zh_tw.json":
            raise KeyboardInterrupt
        write(path, content, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(overlay_deploy, "atomic_write_bytes", stop)
        with pytest.raises(KeyboardInterrupt):
            rollback_overlay_deployment(backup, pack.root, skip_conflicts=True)
    with pytest.raises(PackOutputError, match="上次部署沒有完成"):
        pack.export()

    (pack.tmp / "moved").mkdir()
    moved = shutil.move(backup, pack.tmp / "moved" / backup.name)
    rollback_overlay_deployment(moved, pack.root, skip_conflicts=True)
    after = pack.snapshot()
    if not edited:
        assert after == before
        return
    assert after[LANG] == before[LANG]
    assert set(load_managed_files(pack.root / "kubejs")) == {
        SCRIPT.removeprefix("kubejs/")
    }


# --- 資源包 ---------------------------------------------------------------


def test_inactive_pack_with_different_texts_is_never_deployed(pack: OverlayPack):
    """沒有略過任何鍵時，也要檢查新資源包是否已啟用；同意取代不等於已啟用。"""
    lang_pack(pack.root / "resourcepacks/old.zip", "舊文字")
    new = lang_pack(pack.tmp / "new.zip", "新文字")
    _enable(pack, "old.zip")
    overlay = pack.export(resource_pack=new)
    assert pack.report.provided_namespaces == []
    before = pack.snapshot()

    for consent in ([], ["old.zip"], ["old.zip", "new.zip"]):
        with pytest.raises(OverlayDeployError, match="還沒啟用"):
            apply_overlay_deployment(
                plan_overlay_deployment(
                    overlay, pack.root, resource_pack=new, replace_packs=consent
                ),
                pack.tmp / "backups",
            )
    assert pack.snapshot() == before


def test_same_name_with_other_content_needs_consent(pack: OverlayPack):
    """同名的自訂資源包內容不同時，逐鍵列出並要求同意才換掉。"""
    lang_pack(pack.root / "resourcepacks/custom.zip", "玩家自訂")
    new = lang_pack(pack.tmp / "build/custom.zip", "工具譯文")
    _enable(pack, "custom.zip")
    overlay = pack.export(resource_pack=new)
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new)
    before = pack.snapshot()

    assert plan.unconfirmed_packs == ("custom.zip",)
    assert plan.as_dict()["replaced_pack_texts"] == {
        "custom.zip": [{"key": "jm:jm.west", "before": "玩家自訂", "after": "工具譯文"}]
    }
    with pytest.raises(OverlayDeployError, match="custom.zip"):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    assert pack.snapshot() == before


def test_texts_only_in_the_old_pack_are_listed_as_a_retirement_risk(pack: OverlayPack):
    """只有舊包提供的繁中不在資料庫裡，也要列在停用影響；同意取代不等於可以停用。"""
    new = custom_pack_below(pack, "old.zip")
    _zip(
        pack.root / "resourcepacks/old.zip",
        {_NEW_LANG: {"jm.west": "舊西", "jm.only_old": "舊包獨有中文"}},
    )
    overlay = pack.export(resource_pack=new)
    plan = plan_overlay_deployment(
        overlay, pack.root, resource_pack=new, replace_packs=["old.zip"]
    )
    preview = plan.as_dict()

    replaced = [text["key"] for text in preview["replaced_pack_texts"]["old.zip"]]
    assert replaced == ["jm:jm.west"]
    retired = preview.get("retirement", {}).get("old.zip", {}).get("texts", [])
    assert [text["key"] for text in retired] == ["jm:jm.only_old"]
    apply_overlay_deployment(plan, pack.tmp / "backups")
    assert pack.adopted("jm", "jm.only_old") == "舊包獨有中文"


@pytest.mark.parametrize("consent", [False, True])
@pytest.mark.parametrize("skipped", [False, True])
def test_conflict_outside_the_skipped_namespaces_is_checked(
    pack: OverlayPack, *, skipped: bool, consent: bool
):
    """略過集合非空時，集合外的命名空間也要檢查。"""
    files = {"assets/other/lang/zh_tw.json": {"other.a": "舊"}}
    new_files = {"assets/other/lang/zh_tw.json": {"other.a": "新"}}
    if skipped:
        add_foreign_key(pack)
        new_files[_NEW_LANG] = {"jm.west": "西"}
    _zip(pack.root / "resourcepacks/old.zip", files)
    new = _zip(pack.tmp / "new.zip", new_files)
    _enable(pack, "old.zip")
    overlay = pack.export(resource_pack=new)
    assert pack.report.provided_namespaces == (["jm"] if skipped else [])
    before = pack.snapshot()
    plan = plan_overlay_deployment(
        overlay,
        pack.root,
        resource_pack=new,
        replace_packs=["old.zip"] if consent else [],
    )

    assert plan.as_dict()["inactive_conflicts"] == ["other:other.a"]
    assert plan.as_dict()["can_apply"] is False
    with pytest.raises(OverlayDeployError, match="還沒啟用"):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    assert pack.snapshot() == before


def test_inactive_pack_without_conflicts_is_deployed_with_a_reminder(
    pack: OverlayPack,
):
    lang_pack(pack.root / "resourcepacks/old.zip", "相同")
    new = lang_pack(pack.tmp / "new.zip", "相同")
    _enable(pack, "old.zip")
    overlay = pack.export(resource_pack=new)
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new)
    assert (plan.refusals, plan.inactive_resource_pack) == ((), "new.zip")
    options = (pack.root / "options.txt").read_bytes()
    apply_overlay_deployment(plan, pack.tmp / "backups")
    assert (pack.root / "options.txt").read_bytes() == options


def test_texts_hidden_by_a_higher_pack_are_listed(pack: OverlayPack):
    """使用者自己放在上層的資源包維持優先，預覽列出新資源包被蓋住的鍵。"""
    new = lang_pack(pack.root / "resourcepacks/new.zip", "新的")
    lang_pack(pack.root / "resourcepacks/top.zip", "上層")
    _enable(pack, "new.zip", "top.zip")
    overlay = pack.export(resource_pack=new)
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new)
    assert plan.as_dict()["hidden_by_higher_packs"] == {"top.zip": ["jm:jm.west"]}
    apply_overlay_deployment(plan, pack.tmp / "backups")
    assert pack.adopted("jm", "jm.west") == "上層"


@pytest.mark.parametrize("line", ["resourcePacks:[", "resourcePacks:{}"])
def test_unreadable_enabled_list_stops_the_deployment(pack: OverlayPack, line: str):
    overlay = pack.export()
    pack.write("options.txt", line + "\n")
    with pytest.raises(OverlayDeployError, match="啟用清單"):
        plan_overlay_deployment(overlay, pack.root)


def test_unreadable_enabled_pack_stops_the_deployment(pack: OverlayPack):
    pack.write("resourcepacks/broken.zip", "不是壓縮檔")
    _enable(pack, "broken.zip")
    plan = plan_overlay_deployment(pack.export(), pack.root)
    before = pack.snapshot()
    with pytest.raises(OverlayDeployError, match="broken.zip"):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    assert pack.snapshot() == before


@pytest.mark.parametrize("state", ["enabled", "disabled", "covered"])
@pytest.mark.parametrize("consent", ["none", "other", "own"])
def test_replacing_a_file_of_the_same_name(pack: OverlayPack, state: str, consent: str):
    """啟用、未啟用或被 KubeJS 蓋住都要同意；別的資源包的同意不算；換掉後可還原。"""
    installed = _zip(
        pack.root / "resourcepacks/custom.zip",
        {_NEW_LANG: {"jm.west": "玩家自訂", "jm.gone": "會消失"}, "icon.png": "a"},
    )
    new = _zip(
        pack.tmp / "build/custom.zip",
        {_NEW_LANG: {"jm.west": "工具譯文", "jm.new": "新增"}, "extra.txt": "b"},
    )
    _enable(pack, *(["custom.zip"] if state != "disabled" else []))
    if state == "covered":
        pack.write("kubejs/" + _NEW_LANG, {"jm.west": "蓋住", "jm.gone": "蓋住"})
    overlay = pack.export(resource_pack=new)
    names = {"none": [], "other": ["other.zip"], "own": ["custom.zip"]}[consent]
    plan = plan_overlay_deployment(
        overlay, pack.root, resource_pack=new, replace_packs=names
    )
    before = pack.snapshot()

    replaced = plan.as_dict()["replaced_pack_file"]
    assert {t["key"]: (t["before"], t["after"]) for t in replaced["texts"]} == {
        "jm:jm.west": ("玩家自訂", "工具譯文"),
        "jm:jm.gone": ("會消失", ""),
        "jm:jm.new": ("", "新增"),
    }
    assert replaced["files_added"] == ("extra.txt",)
    assert replaced["files_removed"] == ("icon.png",)
    if consent != "own":
        with pytest.raises(OverlayDeployError, match="會整個換掉"):
            apply_overlay_deployment(plan, pack.tmp / "backups")
        assert pack.snapshot() == before
        return
    backup = apply_overlay_deployment(plan, pack.tmp / "backups")
    assert installed.read_bytes() == new.read_bytes()
    installed.write_bytes(b"later edit")
    report = rollback_overlay_deployment(backup, pack.root)
    assert report.conflicts == ["resourcepacks/custom.zip"]
    installed.write_bytes(new.read_bytes())
    rollback_overlay_deployment(backup, pack.root)
    assert pack.snapshot() == before


@pytest.mark.parametrize("lang", [{}, {"jm.west": "西"}])
def test_same_texts_with_other_files_still_need_consent(pack: OverlayPack, lang: dict):
    _zip(pack.root / "resourcepacks/p.zip", {_NEW_LANG: lang, "icon.png": "玩家"})
    new = _zip(pack.tmp / "build/p.zip", {_NEW_LANG: lang, "icon.png": "工具"})
    _enable(pack, "p.zip")
    overlay = pack.export(resource_pack=new)
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new)
    replaced = plan.as_dict()["replaced_pack_file"]
    assert (replaced["texts"], replaced["files_changed"]) == ([], ("icon.png",))
    assert plan.unconfirmed_packs == ("p.zip",)


def test_rebuilt_pack_with_identical_files_needs_no_consent(pack: OverlayPack):
    installed = lang_pack(pack.root / "resourcepacks/p.zip", "西")
    new = pack.tmp / "build/p.zip"
    new.parent.mkdir()
    with zipfile.ZipFile(new, "w") as target:
        info = zipfile.ZipInfo(_NEW_LANG, (2001, 1, 1, 0, 0, 0))
        target.writestr(info, json.dumps({"jm.west": "西"}))
    assert new.read_bytes() != installed.read_bytes()
    _enable(pack, "p.zip")
    overlay = pack.export(resource_pack=new)
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new)
    assert plan.unconfirmed_packs == ()


def test_retirement_lists_the_real_fallback_of_every_key(pack: OverlayPack):
    """鍵集合取自舊包本身；分開回到中文、保留的縮寫、英文、沒有來源與未檢查。"""
    texts = {
        "jm.same": "相同",
        "jm.other": "舊中文",
        "jm.short": "能量",
        "jm.english": "英文鍵",
        "jm.none": "無來源",
        "jm.new": "新包也有",
        "shared.key": "共用",
    }
    _zip(
        pack.root / "resourcepacks/old.zip",
        {
            _NEW_LANG: texts,
            "assets/minecraft/lang/zh_tw.json": {"gui.done": "完成"},
            "assets/nested/lang/zh_tw.json": {"nested.a": "內嵌"},
        },
    )
    new = _zip(pack.root / "resourcepacks/new.zip", {_NEW_LANG: {"jm.new": "新包也有"}})
    fallback = {"jm.same": "相同", "jm.other": "新中文", "jm.short": "FE"}
    _zip(
        pack.root / "mods/jm.jar",
        {
            _NEW_LANG: fallback,
            "assets/jm/lang/en_us.json": {"jm.english": "English", "shared.key": "S"},
            "assets/lib/lang/zh_tw.json": {"shared.key": "另一個模組"},
        },
    )
    _enable(pack, "old.zip", "new.zip")
    overlay = pack.export(resource_pack=new)
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new)
    retired = plan.as_dict()["retirement"]["old.zip"]

    assert {
        t["key"]: (t["risk"], t["after"], t["source"]) for t in retired["texts"]
    } == {
        "jm:jm.other": ("different_chinese", "新中文", "jm.jar"),
        "jm:jm.short": ("zh_file_without_chinese", "FE", "jm.jar"),
        "jm:jm.english": ("english", "English", ""),
        "jm:jm.none": ("missing", "", ""),
        "jm:shared.key": ("english", "S", ""),
        "minecraft:gui.done": ("unknown", "", ""),
        "nested:nested.a": ("unknown", "", ""),
    }
    ambiguous = {t["key"] for t in retired["texts"] if t["other_namespaces"]}
    assert ambiguous == {"jm:shared.key"}
    assert plan.refusals == ()


def test_retiring_two_packs_together_can_lose_more(pack: OverlayPack):
    """逐一停用時互為後備；一起停用才失去中文。"""
    for name in ("a.zip", "b.zip"):
        _zip(pack.root / f"resourcepacks/{name}", {_NEW_LANG: {"jm.pair": "一對"}})
    new = _zip(pack.root / "resourcepacks/new.zip", {_NEW_LANG: {"jm.x": "無關"}})
    _enable(pack, "a.zip", "b.zip", "new.zip")
    overlay = pack.export(resource_pack=new)
    preview = plan_overlay_deployment(overlay, pack.root, resource_pack=new).as_dict()
    assert preview["retirement"] == {}
    (text,) = preview["retirement_combined"]["texts"]
    assert (text["key"], text["pack"], text["risk"]) == (
        "jm:jm.pair",
        "b.zip",
        "missing",
    )


@pytest.mark.parametrize(
    "change", ["pack_file", "enable", "reorder", "mod", "record", "lang"]
)
def test_any_change_after_the_preview_invalidates_the_plan(
    pack: OverlayPack, change: str
):
    """不影響文字差異的改變也要重新預覽。"""
    pack.deploy()
    pack.translate({"Alpha": "新甲"})
    for name in ("a.zip", "b.zip"):
        _zip(pack.root / f"resourcepacks/{name}", {"pack.mcmeta": "{}"})
    _enable(pack, "a.zip")
    plan = plan_overlay_deployment(pack.export(), pack.root)
    if change == "pack_file":
        _zip(pack.root / "resourcepacks/a.zip", {"pack.mcmeta": "{ }"})
    elif change == "enable":
        _enable(pack, "a.zip", "b.zip")
    elif change == "reorder":
        _enable(pack, "b.zip", "a.zip")
    elif change == "mod":
        _zip(pack.root / "mods/new.jar", {"x.txt": "x"})
    elif change == "record":
        manifest = pack.root / "kubejs" / MANAGED_DIR / "manifest.json"
        manifest.write_text(manifest.read_text(encoding="utf-8") + " ", "utf-8")
    else:
        pack.write(LANG, {**pack.lang(), "demo.a": "預覽後手改"})
    before = pack.snapshot()
    with pytest.raises(OverlayDeployError, match="又被改過"):
        apply_overlay_deployment(plan, pack.tmp / "backups")
    assert pack.snapshot() == before


def test_first_deployment_keeps_author_content_and_reports_it(pack: OverlayPack):
    """沒有紀錄的模組包：作者的鍵不清除，也不當成手動修改。"""
    assert load_managed_files(pack.root / "kubejs") == {}
    pack.deploy()
    assert pack.lang()["demo.author"] == "作者原文"
    assert (pack.report.manual_kept, pack.report.managed_deleted) == ([], [])


def test_record_of_an_unknown_format_is_refused(pack: OverlayPack, capsys):
    pack.deploy()
    manifest = pack.root / "kubejs" / MANAGED_DIR / "manifest.json"
    text = manifest.read_text(encoding="utf-8")
    manifest.write_text(text.replace("managed_kubejs.v1", "managed_kubejs.v0"), "utf-8")
    before = pack.snapshot()
    with pytest.raises(PackOutputError, match="不支援的格式"):
        pack.export()
    assert deploy_overlay.main(["status", str(pack.root)]) == 2
    assert pack.snapshot() == before


def test_overlay_text_over_the_installed_new_pack_needs_no_consent(pack: OverlayPack):
    """已安裝的新資源包內容相同時，overlay 蓋過它的文字不算取代別人的資源包。"""
    new = _zip(
        pack.root / "resourcepacks/new.zip",
        {"assets/demo/lang/zh_tw.json": {"demo.c": "資源包的丙"}},
    )
    pack.translate({"Gamma": "丙"})
    _enable(pack, "new.zip")
    overlay = pack.export(resource_pack=new)
    plan = plan_overlay_deployment(overlay, pack.root, resource_pack=new)
    assert (plan.replaced_texts, plan.refusals) == ({}, ())


def test_language_file_emptied_by_the_overlay_no_longer_covers_the_pack(
    pack: OverlayPack,
):
    """overlay 把舊譯文清成空檔後，該鍵改由舊包提供，停用舊包就會失去中文。"""
    pack.write("kubejs/assets/fresh/lang/en_us.json", {"fresh.a": "Fresh"})
    pack.scan()
    pack.translate({"Fresh": "新的"})
    pack.deploy()
    pack.translate({"Fresh": "Fresh"})
    _zip(
        pack.root / "resourcepacks/old.zip",
        {"assets/fresh/lang/zh_tw.json": {"fresh.a": "舊包的"}},
    )
    _enable(pack, "old.zip")
    overlay = pack.export()
    emptied = overlay / "kubejs/assets/fresh/lang/zh_tw.json"
    assert json.loads(emptied.read_text(encoding="utf-8")) == {}

    plan = plan_overlay_deployment(overlay, pack.root)
    (text,) = plan.as_dict()["retirement"]["old.zip"]["texts"]
    assert (text["before"], text["after"], text["risk"]) == (
        "舊包的",
        "Fresh",
        "english",
    )
