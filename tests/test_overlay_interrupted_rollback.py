"""保留衝突檔案的回復在任何一步被中止後，都能以同一份備份完成。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.support.overlay_pack import LANG, SCRIPT, OverlayPack, make_pack
from tools import deploy_overlay
from translation_tool.translation_db import overlay_deploy
from translation_tool.translation_db.managed_kubejs import (
    DEPLOYING_MARKER,
    MANAGED_DIR,
    content_hash,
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

_REPO = Path(__file__).resolve().parents[1]
_RECORDS = f"kubejs/{MANAGED_DIR}"
_MANIFEST = f"{_RECORDS}/manifest.json"
_MARKER = f"kubejs/{DEPLOYING_MARKER}"


class _Case:
    """部署後手改腳本、準備以 ``--skip-conflicts`` 回復的模組包。"""

    def __init__(self, pack: OverlayPack, *, earlier: bool) -> None:
        self.pack = pack
        self.earlier = earlier
        if earlier:
            pack.deploy()
            pack.translate({"Alpha": "新甲", "Good tip": "新提示"})
        self.lang_before = (pack.root / LANG).read_bytes()
        self.backup = pack.deploy()
        self.edited = pack.script() + "// 我加的一行\n"
        pack.write(SCRIPT, self.edited)
        self.expected = self._without_interruption()

    def _without_interruption(self) -> dict[str, bytes]:
        saved = self.pack.tmp / "saved"
        shutil.copytree(self.pack.root, saved / "pack")
        shutil.copytree(self.backup, saved / "backup")
        rollback_overlay_deployment(self.backup, self.pack.root, skip_conflicts=True)
        expected = self.pack.snapshot()
        for source, target in (("pack", self.pack.root), ("backup", self.backup)):
            shutil.rmtree(target)
            shutil.copytree(saved / source, target)
        return expected

    def finish(self) -> None:
        """掃描先停止；一般重試遇到真衝突不動檔案；略過衝突重試完成。"""
        root = self.pack.root
        assert (root / _MARKER).is_file()
        with pytest.raises(PackOutputError, match="上次部署沒有完成"):
            self.pack.export()
        middle = self.pack.snapshot()
        report = rollback_overlay_deployment(self.backup, root)
        assert report.conflicts == [SCRIPT]
        assert self.pack.snapshot() == middle
        report = rollback_overlay_deployment(self.backup, root, skip_conflicts=True)
        assert report.conflicts == [SCRIPT]
        self.check()

    def check(self) -> None:
        """和沒有中斷的回復逐位元組相同，而且紀錄可用、掃描與部署照常。"""
        pack, root = self.pack, self.pack.root
        assert pack.snapshot() == self.expected
        assert pack.script() == self.edited
        assert (root / LANG).read_bytes() == self.lang_before
        assert not (root / _MARKER).exists()
        assert not list(root.rglob("*.tmp"))
        entries = json.loads((root / _MANIFEST).read_text(encoding="utf-8"))["files"]
        assert SCRIPT.removeprefix("kubejs/") in entries
        for entry in entries.values():
            digest = entry["original_sha256"]
            if digest is not None:
                original = (root / _RECORDS / "originals" / digest).read_bytes()
                assert content_hash(original) == digest
        assert set(load_managed_files(root / "kubejs")) == set(entries)

        rollback_overlay_deployment(self.backup, root, skip_conflicts=True)
        assert pack.snapshot() == self.expected
        assert scan_pack_sources(root, "1.21.1").issues == []
        sources = {row[0] for row in pack.db._q("SELECT en_us FROM entry")}
        pack.scan()
        assert {row[0] for row in pack.db._q("SELECT en_us FROM entry")} == sources
        pack.deploy()
        assert pack.report.manual_kept == [SCRIPT]
        assert pack.script() == self.edited


@pytest.fixture(params=[False, True], ids=["first", "later"])
def case(tmp_path: Path, request: pytest.FixtureRequest):
    value = _Case(make_pack(tmp_path), earlier=request.param)
    yield value
    value.pack.db.close()


@pytest.mark.parametrize("skip_first", [False, True])
def test_interrupted_while_the_record_is_written(
    case: _Case, monkeypatch: pytest.MonkeyPatch, *, skip_first: bool
):
    """真正的寫入點只寫了一半就中止：正式紀錄不可被截斷，兩種重試都能接續。"""
    root = case.pack.root
    hits = []
    write_text, write = Path.write_text, os.fdopen

    def half_text(self: Path, data: str, *args: object, **kwargs: object) -> int:
        if self == root / _MANIFEST:
            hits.append(self)
            write_text(self, data[: len(data) // 2], *args, **kwargs)
            raise KeyboardInterrupt
        return write_text(self, data, *args, **kwargs)

    class _Half:
        def __init__(self, handle) -> None:
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None:
            self.handle.close()

        def write(self, data: bytes) -> None:
            if b"managed_kubejs" in data:
                hits.append(data)
                self.handle.write(data[: len(data) // 2])
                raise KeyboardInterrupt
            self.handle.write(data)

        def __getattr__(self, name: str) -> object:
            return getattr(self.handle, name)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", half_text)
        patch.setattr(
            "translation_tool.core.kubejs_translator_state.os.fdopen",
            lambda *args, **kwargs: _Half(write(*args, **kwargs)),
        )
        with pytest.raises(KeyboardInterrupt):
            rollback_overlay_deployment(case.backup, root, skip_conflicts=True)
    assert len(hits) == 1
    if skip_first:
        rollback_overlay_deployment(case.backup, root, skip_conflicts=True)
        case.check()
    else:
        case.finish()


@pytest.mark.parametrize(
    "stage",
    ["language", "originals", "before_record", "after_record", "marker", "cleared"],
)
def test_interrupted_between_steps(
    case: _Case, monkeypatch: pytest.MonkeyPatch, stage: str
):
    root = case.pack.root
    originals = root / _RECORDS / "originals"
    if stage == "originals":
        # 保留的腳本仍需要它的原始檔；遺失時要從備份補回
        entry = load_managed_files(root / "kubejs")[SCRIPT.removeprefix("kubejs/")]
        (originals / content_hash(entry.original)).unlink()
        if case.earlier:
            # 部署前就有的原始檔不在這次的備份裡：動手前就要停止
            before = case.pack.snapshot()
            with pytest.raises(OverlayDeployError, match="沒有回復任何檔案"):
                rollback_overlay_deployment(case.backup, root, skip_conflicts=True)
            assert case.pack.snapshot() == before
            return
    write, remove = overlay_deploy.atomic_write_bytes, overlay_deploy._remove_file
    hits = []

    def stop(when: bool) -> None:
        if when:
            hits.append(stage)
            raise KeyboardInterrupt

    def writing(path: Path, content: bytes, **kwargs: str) -> None:
        stop(stage == "language" and path == root / LANG)
        stop(stage == "originals" and path.parent == originals)
        stop(stage == "before_record" and path == root / _MANIFEST)
        write(path, content, **kwargs)
        stop(stage == "after_record" and path == root / _MANIFEST)

    def removing(pack_root: Path, target: str) -> None:
        stop(stage == "marker" and target == _MARKER)
        remove(pack_root, target)
        stop(stage == "cleared" and target == _MARKER)

    with monkeypatch.context() as patch:
        patch.setattr(overlay_deploy, "atomic_write_bytes", writing)
        patch.setattr(overlay_deploy, "_remove_file", removing)
        with pytest.raises(KeyboardInterrupt):
            rollback_overlay_deployment(case.backup, root, skip_conflicts=True)
    assert hits == [stage]
    if stage == "cleared":
        case.check()  # 標記移除後才被中止：回復已經完成，再執行一次也不變
    else:
        case.finish()


_CHILD = """
import sys, time
from pathlib import Path
from translation_tool.core import kubejs_translator_state as state
from translation_tool.translation_db.overlay_deploy import rollback_overlay_deployment

backup, root, ready, name, stage = sys.argv[1:]
replace = state.replace_with_retry

def pause(source, target):
    if Path(target).name != name or not Path(target).is_relative_to(root):
        return replace(source, target)
    if stage == "after":
        replace(source, target)
    Path(ready).write_text(str(source), encoding="utf-8")
    time.sleep(120)

state.replace_with_retry = pause
rollback_overlay_deployment(backup, root, skip_conflicts=True)
"""


def _run_until_killed(case: _Case, name: str, stage: str) -> Path:
    """在子程序回復，停在指定的替換點後由這裡強制終止；回傳當時的暫存檔。"""
    ready = case.pack.tmp / "ready.txt"
    arguments = [str(case.backup), str(case.pack.root), str(ready), name, stage]
    process = subprocess.Popen(
        [sys.executable, "-c", _CHILD, *arguments],
        cwd=_REPO,
        env={**os.environ, "PYTHONPATH": str(_REPO)},
    )
    try:
        deadline = time.monotonic() + 60
        while not (ready.is_file() and ready.read_text(encoding="utf-8")):
            assert process.poll() is None, "子程序沒有停在指定的寫入點"
            assert time.monotonic() < deadline
            time.sleep(0.02)
    finally:
        process.kill()
        process.wait(timeout=30)
    assert process.returncode != 0
    return Path(ready.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("name", "stage"),
    [("zh_tw.json", "before"), ("manifest.json", "before"), ("manifest.json", "after")],
)
def test_killed_process_is_finished_by_a_new_one(case: _Case, name: str, stage: str):
    """真的終止程序：留下的暫存檔與標記，由新的程序以同一份備份收拾乾淨。"""
    temporary = _run_until_killed(case, name, stage)
    assert temporary.exists() == (stage == "before")
    assert (case.pack.root / _MARKER).is_file()
    command = [sys.executable, str(_REPO / "tools/deploy_overlay.py"), "rollback"]
    result = subprocess.run(
        [*command, str(case.backup), str(case.pack.root), "--skip-conflicts"],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout)["conflicts"] == [SCRIPT]
    case.check()


def test_half_written_record_of_an_unfinished_rollback_is_rebuilt(
    case: _Case, monkeypatch: pytest.MonkeyPatch
):
    """標記還在時，壞掉的紀錄是半成品，從備份重建；不當成使用者的修改。"""
    root = case.pack.root
    with monkeypatch.context() as patch:
        patch.setattr(
            overlay_deploy,
            "_finish_rollback",
            lambda *_a: (_ for _ in ()).throw(OSError),
        )
        with pytest.raises(OSError):
            rollback_overlay_deployment(case.backup, root, skip_conflicts=True)
    content = (root / _MANIFEST).read_bytes()
    (root / _MANIFEST).write_bytes(content[: len(content) // 2])
    case.finish()


def test_record_changed_by_another_program_is_set_aside(tmp_path: Path):
    """部署途中紀錄被其他程式改壞：回復到部署前，改壞的內容存進備份並告知位置。"""
    pack = make_pack(tmp_path)
    before = pack.snapshot()
    altered, hits = b"external edit: incomplete JSON", []

    def change(target: str) -> None:
        if target != _MANIFEST and (pack.root / _MANIFEST).is_file() and not hits:
            (pack.root / _MANIFEST).write_bytes(altered)
            hits.append(target)

    plan = plan_overlay_deployment(pack.export(), pack.root)
    with pytest.raises(OverlayDeployError, match="改過的內容存放在") as error:
        apply_overlay_deployment(plan, pack.tmp / "backups", on_file=change)
    assert hits
    assert pack.snapshot() == before
    (saved,) = (pack.tmp / "backups").glob("deploy-*/manifest-*.json")
    assert saved.read_bytes() == altered
    assert str(saved) in str(error.value)
    pack.db.close()


def test_damaged_record_without_a_marker_is_not_skipped(case: _Case):
    """沒有未完成的部署時，壞掉的紀錄原因不明：不猜測，也不動任何檔案。"""
    root = case.pack.root
    (root / _MANIFEST).write_bytes(b"{")
    before = case.pack.snapshot()
    assert _MANIFEST in rollback_overlay_deployment(case.backup, root).conflicts
    with pytest.raises(OverlayDeployError, match="部署紀錄無法使用"):
        rollback_overlay_deployment(case.backup, root, skip_conflicts=True)
    assert case.pack.snapshot() == before
    assert deploy_overlay.main(["rollback", str(case.backup), str(root)]) == 1


def test_lost_original_that_cannot_be_rebuilt_stops_before_writing(case: _Case):
    root = case.pack.root
    shutil.rmtree(root / _RECORDS / "originals")
    shutil.rmtree(case.backup / "files")
    before = case.pack.snapshot()
    with pytest.raises(OverlayDeployError, match="備份不完整"):
        rollback_overlay_deployment(case.backup, root, skip_conflicts=True)
    assert case.pack.snapshot() == before


def test_record_changed_by_a_later_action_keeps_its_originals(tmp_path: Path):
    """之後的動作改過紀錄：保留紀錄時，它引用的原始檔也要留著。"""
    pack = make_pack(tmp_path)
    first = pack.deploy()
    pack.write(SCRIPT, _original(pack))
    apply_script_reapply(plan_script_reapply(pack.root, [SCRIPT]), pack.tmp / "backups")
    report = rollback_overlay_deployment(first, pack.root, skip_conflicts=True)
    assert _MANIFEST in report.conflicts
    assert SCRIPT.removeprefix("kubejs/") in load_managed_files(pack.root / "kubejs")
    pack.db.close()


@pytest.mark.parametrize("earlier", [False, True])
def test_file_edited_after_a_finished_rollback_is_not_recorded(
    tmp_path: Path, *, earlier: bool
):
    """回復完成後才修改的檔案是使用者的內容；再執行一次回復不可把它列為本工具寫入。"""
    pack = make_pack(tmp_path)
    if earlier:
        pack.deploy()
        pack.translate({"Good tip": "新提示"})
    backup = pack.deploy()
    rollback_overlay_deployment(backup, pack.root)
    pack.write(SCRIPT, pack.script() + "// 回復後的修改\n")
    before = pack.snapshot()
    report = rollback_overlay_deployment(backup, pack.root, skip_conflicts=True)
    assert report.conflicts == [SCRIPT]
    assert pack.snapshot() == before
    pack.db.close()


@pytest.mark.parametrize("stage", ["restored", "marked"])
def test_rollback_over_an_unfinished_deployment_never_loses_the_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
):
    """接續未完成的部署後再回復：任何時刻中止都仍有標記，最後指回較早的那一次。"""
    pack = make_pack(tmp_path)
    before = pack.snapshot()
    overlay = pack.export()
    with monkeypatch.context() as patch:
        patch.setattr(overlay_deploy, "_recover_failed_deployment", lambda *_a: "")
        plan = plan_overlay_deployment(overlay, pack.root)
        with pytest.raises(OverlayDeployError):
            apply_overlay_deployment(plan, pack.tmp / "backups", on_file=_fail)
    (first,) = (pack.tmp / "backups").iterdir()
    middle = pack.snapshot()
    plan = plan_overlay_deployment(overlay, pack.root)
    second = apply_overlay_deployment(plan, pack.tmp / "backups")

    mark = overlay_deploy._mark_deploying
    hits = []

    def stop(root: Path, backup: Path, tag: str) -> None:
        if backup.name == first.name:
            hits.append(backup)
            if stage == "marked":
                mark(root, backup, tag)
            raise KeyboardInterrupt
        mark(root, backup, tag)

    with monkeypatch.context() as patch:
        patch.setattr(overlay_deploy, "_mark_deploying", stop)
        with pytest.raises(KeyboardInterrupt):
            rollback_overlay_deployment(second, pack.root)
    assert len(hits) == 1
    assert (pack.root / _MARKER).is_file()
    if stage == "restored":
        rollback_overlay_deployment(second, pack.root)
    assert pack.snapshot() == middle
    rollback_overlay_deployment(first, pack.root)
    assert pack.snapshot() == before
    pack.db.close()


@pytest.mark.parametrize("interrupted", [False, True])
def test_backup_without_deployed_records_can_be_finished(
    case: _Case, monkeypatch: pytest.MonkeyPatch, *, interrupted: bool
):
    """備份沒有部署後的紀錄與暫存檔標籤：仍可保留手改檔案，中斷後也能接續。"""
    path = case.backup / "journal.json"
    journal = json.loads(path.read_text(encoding="utf-8"))
    journal.pop("tag", None)
    for entry in journal["files"]:
        if "deployed" in entry:
            (case.backup / entry.pop("deployed")).unlink()
    path.write_text(json.dumps(journal), encoding="utf-8")
    root = case.pack.root
    if interrupted:
        with monkeypatch.context() as patch:
            patch.setattr(
                overlay_deploy,
                "_finish_rollback",
                lambda *_a: (_ for _ in ()).throw(KeyboardInterrupt),
            )
            with pytest.raises(KeyboardInterrupt):
                rollback_overlay_deployment(case.backup, root, skip_conflicts=True)
        case.finish()
    else:
        rollback_overlay_deployment(case.backup, root, skip_conflicts=True)
        case.check()


def test_files_that_look_like_temporary_ones_are_kept(tmp_path: Path):
    """部署、回復與再次回復都不刪使用者的檔案，即使檔名和暫存檔相似。"""
    pack = make_pack(tmp_path)
    mine = [
        f"{Path(target).parent.as_posix()}/.{Path(target).name}.{middle}.tmp"
        for target in (SCRIPT, LANG)
        for middle in ("notes", "abcd1234", "0123456789ab.abcd1234")
    ]
    for name in mine:
        pack.write(name, "mine")
    backup = pack.deploy()
    pack.write(SCRIPT, pack.script() + "// 手改\n")
    rollback_overlay_deployment(backup, pack.root, skip_conflicts=True)
    rollback_overlay_deployment(backup, pack.root, skip_conflicts=True)
    for name in mine:
        assert (pack.root / name).read_text(encoding="utf-8") == "mine"
    pack.db.close()


def test_resumed_deployment_removes_what_the_killed_one_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """部署被終止時留下的暫存檔，由接續的部署清掉；相似的使用者檔案留著。"""
    pack = make_pack(tmp_path)
    overlay = pack.export()
    write, hits = overlay_deploy.atomic_write_bytes, []

    def killed(path: Path, content: bytes, *, tag: str = "") -> None:
        if path == pack.root / LANG:
            left = path.with_name(f".{path.name}.{tag}.abcd1234.tmp")
            left.parent.mkdir(parents=True, exist_ok=True)
            left.write_bytes(content)
            hits.append(left)
            raise KeyboardInterrupt
        write(path, content, tag=tag)

    with monkeypatch.context() as patch:
        patch.setattr(overlay_deploy, "atomic_write_bytes", killed)
        patch.setattr(overlay_deploy, "_recover_failed_deployment", lambda *_a: "")
        plan = plan_overlay_deployment(overlay, pack.root)
        with pytest.raises(KeyboardInterrupt):
            apply_overlay_deployment(plan, pack.tmp / "backups")
    (left,) = hits
    mine = left.with_name(".zh_tw.json.notes.tmp")
    mine.write_text("mine", encoding="utf-8")
    assert left.exists()
    plan = plan_overlay_deployment(overlay, pack.root)
    apply_overlay_deployment(plan, pack.tmp / "backups")
    assert not left.exists()
    assert mine.exists()
    pack.db.close()


def _fail(target: str) -> None:
    if target == SCRIPT:
        raise OSError("killed")


def _original(pack: OverlayPack) -> str:
    entry = load_managed_files(pack.root / "kubejs")[SCRIPT.removeprefix("kubejs/")]
    return entry.original.decode("utf-8")
