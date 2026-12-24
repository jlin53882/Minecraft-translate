"""掃描寫入前核對模組包描述檔的遊戲版本。"""

from __future__ import annotations

import json

import pytest

from app.services_impl import moddb_service
from app.tasks.task_session import TaskSession
from app.views.moddb import scan_panel
from tests.conftest import mock_filepicker, mock_page
from tests.test_moddb_view import db_path, make_jar  # noqa: F401 - 共用 fixture
from translation_tool.core.pack_version_detect import (
    read_pack_identity,
    same_minecraft_release,
)
from translation_tool.translation_db import TranslationDB


def _pack(root, version="1.21.1", **extra):
    make_jar(
        root / "mods" / "foo.jar",
        {"assets/foo/lang/en_us.json": {"a.b": "Some Text Here"}},
    )
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "name": "Demo Pack",
                "minecraft": {
                    "version": version,
                    "modLoaders": [{"id": "neoforge-21.1.1"}],
                },
                **extra,
            }
        ),
        encoding="utf-8",
    )
    return root


def _scan(folder, version, **kwargs):
    session = TaskSession()
    options = moddb_service.ScanOptions(version, dry_run=kwargs.pop("dry_run", False))
    moddb_service.run_moddb_scan_service(str(folder), options, session, **kwargs)
    snap = session.snapshot()
    return snap, "\n".join(entry.text for entry in snap["logs"])


@pytest.mark.parametrize("sub", ["", "mods"])
def test_conflicting_version_is_not_written(db_path, tmp_path, sub):  # noqa: F811
    root = _pack(tmp_path / "pack")
    snap, logs = _scan(root / sub, "26.1")
    assert snap["status"].upper() == "ERROR"  # 任務紀錄不可顯示為已完成
    assert snap["summary"]["version_conflict"] == {
        "selected": "26.1",
        "detected": "1.21.1",
        "pack": "Demo Pack",
    }
    assert "選擇 26.1，模組包是 1.21.1；未寫入資料庫" in logs
    assert "neoforge-21.1.1" in logs
    assert not db_path.exists()


def test_confirmed_mismatch_is_written_with_a_warning(db_path, tmp_path):  # noqa: F811
    root = _pack(tmp_path / "pack")
    snap, logs = _scan(root, "26.1", confirmed_pack_version="1.21.1")
    assert snap["summary"]["new_entries"] == 1 and "遊戲版本不符" in logs
    db = TranslationDB(db_path)
    assert db.versions() == ["26.1"]
    db.close()


def test_preview_only_warns(db_path, tmp_path):  # noqa: F811
    snap, logs = _scan(_pack(tmp_path / "pack"), "26.1", dry_run=True)
    assert "遊戲版本不符" in logs and snap["summary"]["dry_run"]


@pytest.mark.parametrize("selected", ["1.21.1", "1.21"])
def test_same_release_is_written(db_path, tmp_path, selected):  # noqa: F811
    snap, logs = _scan(_pack(tmp_path / "pack"), selected)
    assert snap["summary"]["new_entries"] == 1 and "不符" not in logs


def test_source_without_descriptor_is_not_blocked(db_path, tmp_path):  # noqa: F811
    root = _pack(tmp_path / "pack")
    (root / "manifest.json").unlink()
    snap, logs = _scan(root, "26.1")
    assert snap["summary"]["new_entries"] == 1 and "請自行確認" in logs


def test_identity_does_not_search_below_the_selected_folder(tmp_path):
    _pack(tmp_path / "versions" / "a")
    assert read_pack_identity(str(tmp_path / "versions")) is None


def test_contradicting_or_damaged_descriptors_are_unknown(tmp_path):
    root = _pack(tmp_path / "pack")
    other = root / "minecraftinstance.json"
    other.write_text('{"gameVersion": "1.20.1"}', encoding="utf-8")
    assert read_pack_identity(str(root)) is None
    other.write_text("{ broken", encoding="utf-8")
    assert read_pack_identity(str(root)).version == "1.21.1"


def test_release_comparison():
    assert same_minecraft_release("26.1", "26.1.2")
    assert not same_minecraft_release("1.20.1", "1.21.1")
    assert not same_minecraft_release("26.1", "26.2")


def test_second_click_confirms_only_the_same_source_and_version(
    db_path,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    root = _pack(tmp_path / "pack")
    calls = []
    real = scan_panel.run_moddb_scan_service

    def record(*args, **kwargs):
        calls.append(kwargs["confirmed_pack_version"])
        real(*args, **kwargs)

    def launch(_page, target, **_kwargs):
        target()
        return True

    monkeypatch.setattr(scan_panel, "run_moddb_scan_service", record)
    monkeypatch.setattr(scan_panel, "launch_page_operation", launch)
    finished = []
    panel = scan_panel.ScanPanel(
        mock_page(),
        mock_filepicker(),
        lambda: None,
        on_finished=lambda: finished.append(True),
    )
    monkeypatch.setattr(panel._poller, "start", lambda *_args: None)
    panel.path_field.value = str(root)

    def click(version):
        panel.version_field.value = version
        panel.start_clicked()
        panel.sync_from_session()

    click("26.1")
    assert not finished and not db_path.exists()
    click("26.2")
    click("26.1")
    assert calls == ["", "", ""] and not db_path.exists()
    click("26.1")
    assert calls[-1] == "1.21.1" and finished == [True]


def test_scan_uses_the_version_shown_when_it_was_started(
    db_path,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """背景工作開始前改了版本欄位，不可寫進沒確認過的版本。"""
    seen = []
    monkeypatch.setattr(
        scan_panel,
        "run_moddb_scan_service",
        lambda _folder, options, _session, **_kwargs: seen.append(options.version),
    )
    pending = []
    monkeypatch.setattr(
        scan_panel,
        "launch_page_operation",
        lambda _page, target, **_kwargs: pending.append(target) or True,
    )
    panel = scan_panel.ScanPanel(
        mock_page(), mock_filepicker(), lambda: None, on_finished=lambda: None
    )
    monkeypatch.setattr(panel._poller, "start", lambda *_args: None)
    panel.path_field.value = str(_pack(tmp_path / "pack"))
    panel.version_field.value = "1.21.1"
    panel.start_clicked()
    panel.version_field.value = "26.1"
    pending[0]()
    assert seen == ["1.21.1"]


@pytest.mark.parametrize("game", [".minecraft", "minecraft"])
def test_descriptor_outside_the_game_directory_is_found(tmp_path, game):
    """Prism／MultiMC 的描述檔在遊戲目錄外層；選 mods 或遊戲目錄都要找得到。"""
    instance = _pack(tmp_path / "instance")
    mods = instance / game / "mods"
    mods.mkdir(parents=True)
    assert read_pack_identity(str(mods)).version == "1.21.1"
    assert read_pack_identity(str(instance / game)).version == "1.21.1"
    other = instance / "other" / "mods"
    other.mkdir(parents=True)
    assert read_pack_identity(str(other)) is None


def test_confirmation_does_not_cover_a_replaced_pack(db_path, tmp_path):  # noqa: F811
    root = _pack(tmp_path / "pack", version="1.20.1")
    snap, _logs = _scan(root, "26.1", confirmed_pack_version="1.21.1")
    assert snap["summary"]["version_conflict"]["detected"] == "1.20.1"
    assert not db_path.exists()


def test_game_and_instance_descriptors_must_agree(tmp_path):
    instance = _pack(tmp_path / "instance", version="1.20.1")
    game = _pack(instance / ".minecraft", version="1.21.1")
    assert read_pack_identity(str(game / "mods")) is None


def test_single_jar_source_uses_the_pack_descriptor(db_path, tmp_path):  # noqa: F811
    root = _pack(tmp_path / "pack")
    jar = next(root.rglob("*.jar"))
    snap, _logs = _scan(jar, "26.1")
    assert snap["summary"]["version_conflict"]["detected"] == "1.21.1"
    assert not db_path.exists()


def test_prism_instance_reports_name_and_loader(tmp_path):
    mods = tmp_path / "demo" / ".minecraft" / "mods"
    mods.mkdir(parents=True)
    (tmp_path / "demo/instance.cfg").write_text(
        "[General]\nIntendedVersion=1.21.1\nname=Demo Pack\n", encoding="utf-8"
    )
    (tmp_path / "demo/mmc-pack.json").write_text(
        '{"components": [{"uid": "net.minecraft", "version": "1.21.1"},'
        ' {"uid": "net.neoforged", "version": "21.1.90"}, {"uid": ["x"]}]}',
        encoding="utf-8",
    )
    identity = read_pack_identity(str(mods))
    assert (identity.name, identity.loader) == ("Demo Pack", "neoforge 21.1.90")
