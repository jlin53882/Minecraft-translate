"""既有資料庫缺少必要結構時，要在補建資料表之前停止；新資料庫與合法舊版不受影響。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.services_impl import moddb_service
from app.tasks.task_session import TaskSession
from tests.history_archive_support import drop_history_archive
from tests.test_moddb_unavailable_output import _merge, _settings, _translated
from translation_tool.core.lang_merge_db import open_merge_db_fill
from translation_tool.translation_db import (
    DbSettings,
    ScanItem,
    TranslationDB,
    open_db,
    open_db_for_output,
    repository,
)
from translation_tool.translation_db.required_structure import required_columns
from translation_tool.translation_db.schema import (
    DB_FOREIGN,
    DB_INCOMPLETE,
    DB_VALID,
    KIND_LANG,
    SCHEMA_VERSION,
    SRC_AI,
    DatabaseUnavailableError,
    inspect_database,
)
from translation_tool.translation_db.settings import (
    database_problem,
    describe_db_path,
    ensure_custom_sources,
)

VERSION = "1.21.1"


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "db" / "mod.db"
    db = TranslationDB(path)
    db.ingest(
        VERSION, [ScanItem(KIND_LANG, "demo", "k.a", "Orange", "柳橙", source=SRC_AI)]
    )
    db.close()
    return path


@pytest.fixture
def source(tmp_path: Path) -> Path:
    lang = tmp_path / "in" / "assets" / "demo" / "lang"
    lang.mkdir(parents=True)
    (lang / "en_us.json").write_text('{"k.a": "Orange"}', encoding="utf-8")
    return tmp_path / "in"


def _execute(path: Path, *statements: str) -> None:
    conn = sqlite3.connect(path)
    try:
        # 觸發器可能引用要拿掉的資料表或欄位；它們不是這裡要檢查的內容
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type='trigger'"
        ).fetchall():
            conn.execute(f"DROP TRIGGER {name}")
        drop_history_archive(conn)
        for statement in statements:
            conn.execute(statement)
        conn.commit()
        conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        conn.close()


def _refused(path: Path, missing: str) -> None:
    """所有開啟方式都拒絕、說出缺什麼，而且檔案一個位元組都沒變。"""
    before = path.read_bytes()
    for options in ({}, {"create": False}, {"readonly": True, "create": False}):
        with pytest.raises(DatabaseUnavailableError, match=missing) as error:
            TranslationDB(path, **options)
        assert error.value.kind == DB_INCOMPLETE
    with pytest.raises(DatabaseUnavailableError, match=missing):
        open_db_for_output(_settings(path), create=True)
    assert open_db(_settings(path), create=True) is None
    assert missing in database_problem(_settings(path))
    level, message, _path = describe_db_path(str(path))
    assert level == "warn" and missing in message and "備份" in message
    ensure_custom_sources(path, ["新來源"])
    assert path.read_bytes() == before
    assert not path.with_name(path.name + "-wal").exists()


@pytest.mark.parametrize("table", sorted(required_columns(SCHEMA_VERSION)))
def test_missing_table_is_refused_without_repair(database: Path, table: str):
    _execute(database, f"DROP TABLE {table}")
    _refused(database, table)


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("meta", "key"),
        ("meta", "value"),
        ("entry", "en_us"),
        ("translation", "zh_tw"),
        ("translation", "review_status"),
        ("effective", "source"),
        ("history", "source_id"),
        ("entry_origin", "source_locale"),
        ("variant_translation", "zh_tw"),
    ],
)
def test_missing_column_is_refused(database: Path, table: str, column: str):
    _execute(database, f"ALTER TABLE {table} RENAME COLUMN {column} TO other")
    _refused(database, f"{table}.{column}")


def test_view_with_the_same_name_is_not_a_table(database: Path):
    _execute(
        database,
        "ALTER TABLE translation RENAME TO moved",
        "CREATE VIEW translation AS SELECT * FROM moved",
    )
    _refused(database, "translation")


@pytest.mark.parametrize("value", ["", "abc", "0", "-1", None])
def test_invalid_version_is_not_upgraded_as_an_old_database(database: Path, value):
    """當成舊版升級會把人工審核狀態重設。"""
    _execute(
        database,
        "DELETE FROM meta WHERE key='schema_version'"
        if value is None
        else f"UPDATE meta SET value='{value}' WHERE key='schema_version'",
    )
    _refused(database, "schema_version")


def test_other_sqlite_files_are_still_foreign(tmp_path: Path):
    path = tmp_path / "other.db"
    _execute(
        path,
        "CREATE TABLE meta (key, value)",
        "CREATE TABLE entry (id)",
        "CREATE TABLE history (id)",
    )
    assert inspect_database(path).kind == DB_FOREIGN


def test_file_replaced_between_check_and_open_is_refused(
    database: Path, monkeypatch: pytest.MonkeyPatch
):
    original = repository.inspect_database

    def replaced(path):
        result = original(path)
        assert result.kind == DB_VALID
        _execute(Path(path), "DROP TABLE translation")
        return result

    monkeypatch.setattr(repository, "inspect_database", replaced)
    with pytest.raises(DatabaseUnavailableError, match="translation"):
        TranslationDB(database)
    assert "translation" in inspect_database(database).detail


@pytest.mark.parametrize(
    "table", ["stat_cache", "cleanup_batch", "scan_run", "smart_review_candidate"]
)
def test_record_only_tables_are_recreated(database: Path, table: str):
    """只存紀錄或可重算的資料表遺失時照常使用並補建，譯文不變。"""
    _execute(database, f"DROP TABLE {table}")
    db = TranslationDB(database)
    try:
        assert db._one("SELECT zh_tw FROM effective")[0] == "柳橙"
        assert db._one("SELECT count(*) FROM sqlite_schema WHERE name=?", (table,))[0]
    finally:
        db.close()


@pytest.mark.parametrize("version", [17, 19])
def test_old_version_is_upgraded_with_a_backup(database: Path, version: int):
    drop = ["variant_history"]
    if version < 18:
        drop += ["variant_translation", "entry_variant"]
    _execute(
        database,
        *(f"DROP TABLE {table}" for table in drop),
        f"UPDATE meta SET value='{version}' WHERE key='schema_version'",
    )
    before = database.read_bytes()
    TranslationDB(database, readonly=True).close()
    assert database.read_bytes() == before  # 唯讀不升級

    db = TranslationDB(database)
    try:
        assert db._one("SELECT value FROM meta WHERE key='schema_version'")[0] == str(
            SCHEMA_VERSION
        )
        assert db._one("SELECT zh_tw FROM translation")[0] == "柳橙"
    finally:
        db.close()
    backup = next(database.parent.glob(f"*.pre-schema-v{version + 1}-*.bak"))
    assert inspect_database(backup).kind == DB_VALID


def test_old_version_missing_its_own_table_is_not_upgraded(database: Path):
    _execute(
        database,
        "DROP TABLE translation",
        "UPDATE meta SET value='17' WHERE key='schema_version'",
    )
    _refused(database, "translation")
    assert not list(database.parent.glob("*.bak"))


def test_merge_stops_and_keeps_the_previous_output(
    database: Path, source: Path, tmp_path: Path
):
    out = tmp_path / "out"
    assert not _merge(database, source, out).error
    assert _translated(out) == {"k.a": "柳橙"}
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    _execute(database, "DROP TABLE translation")

    session = _merge(database, source, out)

    assert session.error
    logs = "\n".join(str(line) for line in session.snapshot()["logs"])
    assert "缺少資料表 translation" in logs
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("dry_run", [True, False])
def test_scan_and_preview_report_the_missing_table(
    database: Path, source: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
):
    """預覽也不能把讀不到的資料庫當成沒有資料，否則每一筆都會顯示成新增。"""
    monkeypatch.setattr(moddb_service, "current_settings", lambda: _settings(database))
    _execute(database, "DROP TABLE translation")
    session = TaskSession()
    options = moddb_service.ScanOptions(version=VERSION, dry_run=dry_run)
    moddb_service.run_moddb_scan_service(str(source), options, session)
    logs = "\n".join(str(line) for line in session.snapshot()["logs"])
    assert session.error and "缺少資料表 translation" in logs
    assert "translation" in inspect_database(database).detail


def test_merge_without_a_target_version_still_refuses(database: Path):
    settings = DbSettings(path=str(database))
    assert open_merge_db_fill(True, "", settings_snapshot=settings) is None
    _execute(database, "DROP TABLE translation")
    with pytest.raises(DatabaseUnavailableError, match="translation"):
        open_merge_db_fill(True, "", settings_snapshot=settings)
    assert open_merge_db_fill(False, "", settings_snapshot=settings) is None


def test_new_database_is_still_created(tmp_path: Path):
    path = tmp_path / "new" / "mod.db"
    db = open_db(DbSettings(path=str(path), version=VERSION), create=True)
    assert db is not None
    db.close()
    assert inspect_database(path).kind == DB_VALID
