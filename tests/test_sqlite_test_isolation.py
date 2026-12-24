"""測試期間的 SQLite 隔離：只能開 pytest 暫存根目錄與本程序新建的暫存位置（見 ``tests/sqlite_guard``）。"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import mt_sqlite_guard
import pytest

from translation_tool.translation_db import TranslationDB, schema
from translation_tool.translation_db import settings as db_settings

REPO_ROOT = Path(__file__).resolve().parents[1]
OUTSIDE = REPO_ROOT / "must-not-be-created.db"


@pytest.fixture
def fake_production_db(tmp_path):
    """系統暫存資料夾內、不是 pytest 或 tempfile 建立的模擬正式資料庫（不碰使用者資料）。"""
    seed = tmp_path / "seed.db"
    TranslationDB(seed).close()
    folder = Path(tempfile.gettempdir()) / f"mt-fake-production-{uuid.uuid4().hex}"
    os.mkdir(folder)  # 不經 tempfile：不在允許清單
    target = folder / "mod_translation.db"
    shutil.copyfile(seed, target)
    try:
        yield target
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sidecars(path: Path) -> list[Path]:
    return [
        Path(f"{path}{suffix}")
        for suffix in ("-wal", "-shm", "-journal")
        if Path(f"{path}{suffix}").exists()
    ]


@pytest.mark.parametrize(
    "open_database",
    [
        lambda path: sqlite3.connect(path),
        lambda path: sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True),
        lambda path: sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True),
        lambda path: sqlite3.connect(os.path.relpath(path)),
        lambda path: schema.connect(path),
        lambda path: TranslationDB(path),
        lambda path: TranslationDB(path, readonly=True),
    ],
)
def test_production_like_database_in_system_temp_is_untouched(
    fake_production_db, open_database
):
    before = _digest(fake_production_db)
    with pytest.raises(PermissionError):
        open_database(fake_production_db)
    assert _digest(fake_production_db) == before
    assert not _sidecars(fake_production_db)


@pytest.mark.parametrize(
    "uri",
    [
        # mode=memory 只看真正的 mode 參數，路徑或其他參數裡出現的字串不算
        "file:///{root}/mode=memory.db",
        "file:///{root}/x.db?mode=ro&other=mode=memory",
        "file:///{root}/x.db?vfs=win32&mode=rwc",
    ],
)
def test_memory_lookalike_uris_are_refused(uri):
    path = uri.format(root=REPO_ROOT.as_posix())
    with pytest.raises(PermissionError):
        sqlite3.connect(path, uri=True)
    assert not (REPO_ROOT / "mode=memory.db").exists()
    assert not (REPO_ROOT / "x.db").exists()


def test_outside_repository_file_is_refused():
    with pytest.raises(PermissionError):
        sqlite3.connect(OUTSIDE)
    assert not OUTSIDE.exists()


def test_pytest_and_process_created_temp_locations_are_allowed(tmp_path):
    sqlite3.connect(":memory:").close()
    sqlite3.connect("file::memory:?cache=shared", uri=True).close()
    sqlite3.connect("file:shared-mem?mode=memory&cache=shared", uri=True).close()
    sqlite3.connect(tmp_path / "ok.db").close()
    sqlite3.connect(f"{(tmp_path / 'ok.db').as_uri()}?mode=ro", uri=True).close()
    with tempfile.TemporaryDirectory() as folder:
        sqlite3.connect(Path(folder) / "own.db").close()


def test_config_pointing_at_a_production_database_is_redirected(
    fake_production_db, tmp_path
):
    settings = db_settings.DbSettings(path=str(fake_production_db))
    assert settings.resolved_path() == tmp_path / db_settings.DEFAULT_DB_FILE
    TranslationDB(settings.resolved_path()).close()
    assert not _sidecars(fake_production_db)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junction")
def test_junction_into_an_outside_folder_is_refused(fake_production_db, tmp_path):
    link = tmp_path / "link"
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(fake_production_db.parent)],
        capture_output=True,
        check=False,
    )
    if made.returncode:
        pytest.skip("無法建立 junction")
    before = _digest(fake_production_db)
    with pytest.raises(PermissionError):
        sqlite3.connect(link / fake_production_db.name)
    assert _digest(fake_production_db) == before
    os.rmdir(link)


def test_symlink_into_an_outside_folder_is_refused(fake_production_db, tmp_path):
    link = tmp_path / "symlink.db"
    try:
        link.symlink_to(fake_production_db)
    except OSError:
        pytest.skip("沒有建立符號連結的權限")
    with pytest.raises(PermissionError):
        sqlite3.connect(link)


def test_python_subprocess_inherits_the_guard(fake_production_db, tmp_path):
    code = (
        "import sqlite3, sys\n"
        "sqlite3.connect(sys.argv[2]).close()\n"
        "try:\n"
        "    sqlite3.connect(sys.argv[1])\n"
        "except PermissionError:\n"
        "    print('refused')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(fake_production_db), str(tmp_path / "c.db")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "refused"
    assert (tmp_path / "c.db").exists()


def test_system_temp_root_itself_is_not_allowed():
    assert not mt_sqlite_guard.allowed(Path(tempfile.gettempdir()) / "anything.db")


def test_attach_of_an_outside_file_is_refused(fake_production_db):
    before = _digest(fake_production_db)
    conn = sqlite3.connect(":memory:")
    try:
        literal = str(fake_production_db).replace("'", "''")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(f"ATTACH DATABASE '{literal}' AS prod")
        with pytest.raises(sqlite3.DatabaseError):  # 參數給定的檔名無法確認，一律拒絕
            conn.execute("ATTACH DATABASE ? AS prod", (str(fake_production_db),))
        conn.execute("ATTACH DATABASE ':memory:' AS scratch")  # 記憶體資料庫照常
    finally:
        conn.close()
    assert _digest(fake_production_db) == before
    assert not _sidecars(fake_production_db)


@pytest.mark.parametrize("kind", ["mkdtemp", "mkstemp"])
def test_failed_temp_creation_does_not_widen_the_allow_list(monkeypatch, kind):
    """稽核事件在建立之前發出：撞到既有名稱的那次嘗試不能讓既有位置變成允許。"""
    existing = REPO_ROOT / ("tests" if kind == "mkdtemp" else "README.md")
    assert existing.exists()
    names = iter([existing.name, f"mt-guard-{uuid.uuid4().hex}"])
    attempts = []
    monkeypatch.setattr(tempfile, "_get_candidate_names", lambda: names)
    monkeypatch.setattr(
        mt_sqlite_guard, "_resolve", _recording(mt_sqlite_guard._resolve, attempts)
    )
    if kind == "mkdtemp":
        created = tempfile.mkdtemp(prefix="", dir=REPO_ROOT)
    else:
        fd, created = tempfile.mkstemp(prefix="", dir=REPO_ROOT)
        os.close(fd)
    try:
        assert existing in attempts  # 確實先嘗試了既有名稱
        assert not mt_sqlite_guard.allowed(existing)
        assert not mt_sqlite_guard.allowed(existing / "example.db")
        assert mt_sqlite_guard.allowed(created)
    finally:
        (os.rmdir if kind == "mkdtemp" else os.remove)(created)


def _recording(resolve, attempts):
    def wrapper(path):
        result = resolve(path)
        attempts.append(result)
        return result

    return wrapper


@pytest.mark.parametrize("root", ["drive", "system_temp", "missing"])
def test_subprocess_ignores_overbroad_inherited_roots(root, fake_production_db):
    value = {
        "drive": Path(fake_production_db.anchor),
        "system_temp": Path(tempfile.gettempdir()),
        "missing": REPO_ROOT / f"missing-{uuid.uuid4().hex}",
    }[root]
    code = (
        "import sqlite3, sys\n"
        "try:\n"
        "    sqlite3.connect(sys.argv[1])\n"
        "except PermissionError:\n"
        "    print('refused')\n"
    )
    env = dict(os.environ, MT_TEST_SQLITE_ROOTS=str(value))
    result = subprocess.run(
        [sys.executable, "-c", code, str(fake_production_db)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "refused"
