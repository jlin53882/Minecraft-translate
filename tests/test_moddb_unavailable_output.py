"""資料庫不能用時，會產生成品的流程要停止並說明原因，不能產出缺少譯文的結果。"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pytest

from app.services_impl.pipelines import merge_service
from app.tasks.task_session import TaskSession
from translation_tool.core import lm_translator
from translation_tool.core.lang_merge_db import open_merge_db_fill
from translation_tool.core.lm_translator_db import flush_write_back, open_directory_db
from translation_tool.translation_db import (
    DbSettings,
    ScanItem,
    TranslationDB,
    open_db,
    open_db_for_output,
    repository,
    schema,
)
from translation_tool.translation_db import (
    settings as db_settings,
)
from translation_tool.translation_db.schema import (
    DB_BUSY,
    DB_DAMAGED,
    DB_FOREIGN,
    DB_NEWER,
    KIND_LANG,
    SRC_AI,
    DatabaseUnavailableError,
)
from translation_tool.utils.cancellation import TaskCancelled, cancel_scope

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


@pytest.fixture
def quick_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db_settings, "BUSY_WAIT_SEC", 0.0)
    monkeypatch.setattr(db_settings, "BUSY_RETRY_SEC", 0.05)


def _shorten_sqlite_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """只縮短本案例的 SQLite 鎖定等待，保留實際讀寫、應用層重試及取消流程。"""
    inspect = schema.inspect_structure

    def inspect_with_short_wait(conn: sqlite3.Connection) -> schema.DatabaseCheck:
        conn.execute("PRAGMA busy_timeout = 50")
        return inspect(conn)

    # 開啟前的唯讀檢查與開啟後的結構複查使用不同連線，後者也用於寫回。
    monkeypatch.setattr(schema, "inspect_structure", inspect_with_short_wait)
    monkeypatch.setattr(repository, "inspect_structure", inspect_with_short_wait)


def _settings(path: Path) -> DbSettings:
    return DbSettings(path=str(path), version=VERSION)


def _merge(path: Path, source: Path, out: Path) -> TaskSession:
    session = TaskSession()
    for _ in merge_service.run_merge_folder_batch_service(
        input_dir=str(source),
        output_dir=str(out),
        session=session,
        only_process_lang=True,
        use_translation_db=True,
        translation_db_version=VERSION,
        translation_db_settings_snapshot=_settings(path),
    ):
        pass
    return session


def _translated(out: Path) -> dict[str, str]:
    path = out / "lang_output" / "assets" / "demo" / "lang" / "zh_tw.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _lock(path: Path) -> sqlite3.Connection:
    """另一個連線獨佔資料庫，讀取也會被擋住。"""
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("BEGIN EXCLUSIVE")
    probe = sqlite3.connect(path, timeout=0)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        probe.execute("SELECT * FROM meta").fetchall()
    probe.close()
    return conn


def _single_file(path: Path) -> None:
    """把 WAL 併回主檔，後面才能直接改檔案內容。"""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()


def _break(path: Path, kind: str) -> sqlite3.Connection | None:
    if kind == "missing":
        path.unlink()
    elif kind == DB_BUSY:
        return _lock(path)
    elif kind == DB_DAMAGED:
        _single_file(path)
        data = path.read_bytes()
        path.write_bytes(data[: len(data) // 2])
    elif kind == DB_FOREIGN:
        path.write_bytes(b"not a database" * 400)
    elif kind == DB_NEWER:
        conn = sqlite3.connect(path)
        conn.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
        conn.commit()
        conn.close()
    return None


@pytest.mark.parametrize("kind", ["missing", DB_BUSY, DB_DAMAGED, DB_FOREIGN, DB_NEWER])
def test_merge_stops_and_keeps_the_previous_output(
    database: Path,
    source: Path,
    tmp_path: Path,
    quick_wait,
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
):
    out = tmp_path / "out"
    assert not _merge(database, source, out).error
    assert _translated(out) == {"k.a": "柳橙"}
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    backup = database.with_suffix(".bak")
    _single_file(database)
    backup.write_bytes(database.read_bytes())

    if kind == DB_BUSY:
        _shorten_sqlite_wait(monkeypatch)
    lock = _break(database, kind)
    try:
        session = _merge(database, source, out)
        with pytest.raises(DatabaseUnavailableError) as error:
            open_db_for_output(_settings(database), readonly=True)
    finally:
        if lock is not None:
            lock.close()

    assert session.error
    assert error.value.kind == kind
    assert str(database) in str(error.value)
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == before
    # 排除原因後，同一個設定可以重新成功
    database.unlink(missing_ok=True)
    backup.replace(database)
    assert not _merge(database, source, out).error
    assert _translated(out) == {"k.a": "柳橙"}


def test_machine_translation_does_not_start_without_the_database(
    database: Path, source: Path, quick_wait, monkeypatch: pytest.MonkeyPatch
):
    _shorten_sqlite_wait(monkeypatch)
    lock = _lock(database)
    try:
        with pytest.raises(DatabaseUnavailableError, match="占用"):
            open_directory_db(source, settings_snapshot=_settings(database))
    finally:
        lock.close()


def test_never_created_database_is_still_optional(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    default = tmp_path / "data" / "mod_translation.db"
    monkeypatch.setattr(
        "translation_tool.utils.config_manager.resolve_project_path",
        lambda value: default if str(value) == "mod_translation.db" else Path(value),
    )
    configured = DbSettings()
    monkeypatch.setattr(db_settings, "load_db_settings", lambda: configured)
    # 空白路徑，以及工作快照換成的預設位置，都代表還沒建立過
    assert open_db_for_output(DbSettings(version=VERSION)) is None
    assert open_db_for_output(_settings(default)) is None
    # 設定檔記錄了路徑代表曾經建立過：檔案不見要停止
    configured = _settings(default)
    with pytest.raises(DatabaseUnavailableError, match="找不到設定的資料庫檔案"):
        open_db_for_output(_settings(default))


def test_page_queries_still_get_none(database: Path, quick_wait):
    _break(database, DB_NEWER)
    assert open_db(_settings(database)) is None


def test_waits_until_the_other_program_releases_the_database(database: Path):
    lock = _lock(database)
    timer = threading.Timer(0.5, lock.close)
    timer.start()
    try:
        db = open_db_for_output(_settings(database), readonly=True)
    finally:
        timer.join()
    assert db is not None
    assert db.versions() == [VERSION]
    db.close()


def test_waiting_can_be_cancelled(database: Path, monkeypatch: pytest.MonkeyPatch):
    _shorten_sqlite_wait(monkeypatch)
    lock = _lock(database)
    checks = []

    def cancelled() -> bool:
        checks.append(1)
        return len(checks) > 1

    try:
        with cancel_scope(cancelled), pytest.raises(TaskCancelled):
            open_db_for_output(_settings(database), readonly=True)
    finally:
        lock.close()


def test_merge_reads_one_version_of_the_data(database: Path):
    """合併途中有其他寫入時，整次合併仍讀開始時的內容。"""
    fill = open_merge_db_fill(True, VERSION, settings_snapshot=_settings(database))
    assert fill is not None
    writer = TranslationDB(database)
    entry = writer._one("SELECT id FROM entry WHERE key='k.a'")[0]
    writer.save_manual(entry, "新譯文")
    assert fill.merge_lookup("demo")("k.a", "Orange") == "柳橙"
    fill.close()
    again = open_merge_db_fill(True, VERSION, settings_snapshot=_settings(database))
    assert again.merge_lookup("demo")("k.a", "Orange") == "新譯文"
    again.close()
    writer.close()


def test_batch_of_zips_stops_at_the_first_database_failure(
    database: Path, tmp_path: Path, quick_wait
):
    _break(database, DB_NEWER)
    session = TaskSession()
    zips = [str(tmp_path / f"{name}.zip") for name in "ab"]
    updates = list(
        merge_service.run_merge_zip_batch_service(
            zips,
            str(tmp_path / "out"),
            session,
            True,
            use_translation_db=True,
            translation_db_version=VERSION,
            translation_db_settings_snapshot=_settings(database),
        )
    )
    assert session.error
    assert updates[-1]["summary"]["success_zips"] == 0
    logs = "\n".join(str(log) for log in session.snapshot()["logs"])
    assert "[ZIP 1/2]" in logs and "[ZIP 2/2]" not in logs


def test_unwritten_translations_are_kept_until_the_database_is_free(
    database: Path, source: Path, quick_wait
):
    context = open_directory_db(source, settings_snapshot=_settings(database))
    assert context is not None and context.buffer is not None
    context.db._conn.execute("PRAGMA busy_timeout = 50")
    item = {
        "file": str(source / "assets" / "demo" / "lang" / "en_us.json"),
        "path": "k.b",
        "source_text": "Lemon",
        "text": "檸檬",
        "cache_type": "lang",
    }
    context.buffer.add(item)
    assert context.buffer.pending_count == 1
    lock = sqlite3.connect(database, isolation_level=None)
    lock.execute("BEGIN IMMEDIATE")
    flush_write_back(context)
    assert context.buffer.pending_count == 1
    with pytest.raises(DatabaseUnavailableError, match="1 筆譯文沒有寫回"):
        flush_write_back(context, final=True)
    lock.close()
    flush_write_back(context, final=True)
    assert context.buffer.pending_count == 0
    assert context.db._one("SELECT count(*) FROM entry WHERE key='k.b'")[0] == 1
    context.close()


def test_all_cached_run_does_not_finish_while_write_back_is_blocked(
    database: Path,
    source: Path,
    tmp_path: Path,
    quick_wait,
    monkeypatch: pytest.MonkeyPatch,
):
    """全部命中快取、不需要 AI 時，寫不回資料庫也不能回報完成並清除檢查點。"""
    lang = source / "assets" / "demo" / "lang" / "en_us.json"
    lang.write_text('{"k.b": "Lemon"}', encoding="utf-8")
    cached = {"lang": {"k.b": {"src": "Lemon", "dst": "檸檬"}}}
    monkeypatch.setattr(lm_translator, "validate_api_keys", lambda: None)
    monkeypatch.setattr(lm_translator, "reload_translation_cache", lambda: None)
    monkeypatch.setattr(
        lm_translator, "get_cache_dict_ref", lambda kind: cached.get(kind, {})
    )
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(lm_translator, "CHECKPOINT_FILE", str(checkpoint))

    def run() -> list:
        return list(
            lm_translator.translate_directory_generator(
                str(source),
                str(tmp_path / "out"),
                use_translation_db=True,
                translation_db_version=VERSION,
                translation_db_settings_snapshot=_settings(database),
            )
        )

    _shorten_sqlite_wait(monkeypatch)
    lock = sqlite3.connect(database, isolation_level=None)
    lock.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(DatabaseUnavailableError, match="1 筆譯文沒有寫回"):
            run()
    finally:
        lock.close()
    assert checkpoint.exists()

    run()
    db = TranslationDB(database, create=False, readonly=True)
    assert db._one("SELECT count(*) FROM entry WHERE key='k.b'")[0] == 1
    db.close()
