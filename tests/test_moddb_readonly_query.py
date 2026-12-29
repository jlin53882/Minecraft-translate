"""頁面的唯讀查詢失敗時只回報原因：不改用可寫連線、不升級，也不誤認成沒有資料庫。"""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing

import pytest

from app.services_impl import moddb_service
from app.views.merge import merge_db_options
from app.views.moddb import lm_db_options, version_picker
from tests.test_moddb_view import seed
from translation_tool.translation_db import DbSettings, TranslationDB
from translation_tool.translation_db.required_structure import required_columns
from translation_tool.translation_db.schema import (
    DB_BUSY,
    DB_DAMAGED,
    DB_INCOMPLETE,
    DB_NEWER,
    DB_UNREADABLE,
    SCHEMA_VERSION,
    DatabaseUnavailableError,
)

VERSIONS = ["1.21.1", "1.20.1"]


@pytest.fixture(scope="module")
def current_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("base") / "current.db"
    seed(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    return path


@pytest.fixture
def settings(current_db, tmp_path):
    path = tmp_path / "query.db"
    shutil.copyfile(current_db, path)
    return DbSettings(path=str(path), version="1.21.1")


@pytest.fixture(autouse=True)
def writable_opens(monkeypatch):
    opened = []
    monkeypatch.setattr(
        TranslationDB, "_prepare_for_writing", lambda db: opened.append(db.path)
    )
    return opened


def _downgrade(path, version: int) -> None:
    """只留下該版本一定有的資料表與欄位。"""
    need = required_columns(version)
    with closing(sqlite3.connect(path)) as conn:
        for kind, name in conn.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE type='trigger' OR (type='index' AND sql IS NOT NULL)"
        ).fetchall():
            conn.execute(f'DROP {kind} "{name}"')
        tables = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        for (table,) in tables:
            if table not in need:
                conn.execute(f'DROP TABLE "{table}"')
                continue
            for column in conn.execute(f'PRAGMA table_info("{table}")').fetchall():
                if column[1] not in need[table]:
                    conn.execute(f'ALTER TABLE "{table}" DROP COLUMN "{column[1]}"')
        conn.execute("DELETE FROM meta")
        conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(version),))
        conn.commit()


@pytest.mark.parametrize("version", range(1, SCHEMA_VERSION + 1))
def test_every_supported_schema_is_read_without_upgrading(
    settings, writable_opens, version
):
    path = settings.resolved_path()
    if version < SCHEMA_VERSION:
        _downgrade(path, version)
    before = path.read_bytes()

    assert moddb_service.database_version_choices(settings) == VERSIONS
    summary = moddb_service.summarize_database(settings)

    assert (summary["entries"], summary["translated"]) == (4, 3)
    assert writable_opens == [] and path.read_bytes() == before
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def _sqlite_error(code: int, text: str) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError(text)
    error.sqlite_errorcode = code
    return error


@pytest.mark.parametrize("version", [1, SCHEMA_VERSION])
@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (_sqlite_error(sqlite3.SQLITE_BUSY, "database is locked"), DB_BUSY),
        (_sqlite_error(sqlite3.SQLITE_LOCKED, "table is locked"), DB_BUSY),
        (_sqlite_error(sqlite3.SQLITE_CORRUPT, "malformed"), DB_DAMAGED),
        (_sqlite_error(sqlite3.SQLITE_IOERR_READ, "disk I/O error"), DB_UNREADABLE),
        (_sqlite_error(sqlite3.SQLITE_ERROR, "no such column: x"), DB_UNREADABLE),
        (sqlite3.OperationalError("no such table: x"), DB_UNREADABLE),
    ],
)
def test_failed_query_is_reported_and_never_retried(
    settings, writable_opens, monkeypatch, version, error, kind
):
    path = settings.resolved_path()
    if version < SCHEMA_VERSION:
        _downgrade(path, version)
    before = path.read_bytes()
    reads = []

    def fail(db):
        reads.append(db.readonly)
        raise error

    monkeypatch.setattr(TranslationDB, "versions", fail)
    monkeypatch.setattr(TranslationDB, "version_stats", fail)
    with pytest.raises(DatabaseUnavailableError) as raised:
        moddb_service.database_version_choices(settings)
    assert raised.value.kind == kind
    assert str(path) in moddb_service.summarize_database(settings)["problem"]
    assert reads == [True, True] and writable_opens == []
    assert path.read_bytes() == before


@pytest.mark.parametrize("during_read", [False, True])
def test_real_lock_held_by_another_connection(settings, writable_opens, during_read):
    path = settings.resolved_path()
    before = path.read_bytes()
    with closing(sqlite3.connect(path, isolation_level=None)) as locker:
        if not during_read:
            locker.execute("BEGIN EXCLUSIVE")
            problem = moddb_service.summarize_database(settings)["problem"]
            assert "占用" in problem
        else:

            def read(db):
                db._conn.execute("PRAGMA busy_timeout = 0")
                locker.execute("BEGIN EXCLUSIVE")
                return db.versions()

            with pytest.raises(DatabaseUnavailableError) as raised:
                moddb_service.query_db(settings, read)
            assert raised.value.kind == DB_BUSY
        locker.execute("ROLLBACK")
    assert moddb_service.database_version_choices(settings) == VERSIONS
    assert writable_opens == [] and path.read_bytes() == before


@pytest.mark.parametrize(
    ("sql", "kind"),
    [
        ("UPDATE meta SET value='x' WHERE key='schema_version'", DB_INCOMPLETE),
        ("UPDATE meta SET value='999' WHERE key='schema_version'", DB_NEWER),
        ("DROP TABLE history", DB_INCOMPLETE),
        ("DROP TABLE stat_src", DB_UNREADABLE),
    ],
)
def test_invalid_version_or_missing_structure_is_not_repaired(
    settings, writable_opens, sql, kind
):
    path = settings.resolved_path()
    with closing(sqlite3.connect(path)) as conn:
        if "stat_src" in sql:
            # 沒有觸發器的統計表：標記有效卻讀不到，屬於損壞而不是舊版
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            ).fetchall():
                conn.execute(f'DROP TRIGGER "{name}"')
        conn.execute(sql)
        conn.commit()
    before = path.read_bytes()
    with pytest.raises(DatabaseUnavailableError) as raised:
        moddb_service.database_version_choices(settings)
    assert raised.value.kind == kind
    assert moddb_service.summarize_database(settings)["problem"]
    assert writable_opens == [] and path.read_bytes() == before


def test_missing_database_is_not_a_failure(tmp_path):
    settings = DbSettings(path=str(tmp_path / "none.db"))
    assert moddb_service.database_version_choices(settings) == []
    assert moddb_service.summarize_database(settings) is None
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("page_version", [None, "1.20.1"])
def test_merge_stops_when_only_the_version_list_failed(
    settings, monkeypatch, page_version
):
    """版本沒讀到時不可當成「資料庫沒有這個版本」而略過補譯、照常產出。"""
    monkeypatch.setattr(merge_db_options, "load_db_settings", lambda: settings)
    options = merge_db_options.MergeDbOptions(lambda: None)
    options._version_override = page_version

    def fail(_settings):
        raise DatabaseUnavailableError("資料庫正被占用", DB_BUSY)

    monkeypatch.setattr(version_picker, "database_version_choices", fail)
    snapshot = options.snapshot_for_run()

    assert snapshot.version == (page_version or "1.21.1")
    assert "資料庫不能用" in snapshot.warning and "占用" in snapshot.warning
    assert "占用" in options.info.value


def test_lm_page_explains_a_failed_version_list(settings, monkeypatch):
    def fail(_settings):
        raise DatabaseUnavailableError("資料庫正被占用", DB_BUSY)

    monkeypatch.setattr(lm_db_options, "database_version_choices", fail)
    options = lm_db_options.LmDbOptions(lambda: None, settings=settings)
    assert "資料庫無法使用：資料庫正被占用" in options.info.value
