"""機器翻譯與 Mod 資料庫的完整流程：真實 SQLite、快取、批次、回應解析、寫回與輸出，只替換 HTTP 傳輸。"""

from __future__ import annotations

import json
import socket
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from translation_tool.core import lm_api_client, lm_translator, lm_translator_db
from translation_tool.translation_db import (
    DbSettings,
    ScanItem,
    TranslationDB,
    repository,
)
from translation_tool.translation_db import settings as db_settings
from translation_tool.translation_db.schema import (
    KIND_LANG,
    SRC_AI,
    SRC_MANUAL,
    DatabaseUnavailableError,
)
from translation_tool.utils import cache_manager, cache_store
from translation_tool.utils import config_manager as _config_manager
from translation_tool.utils.cancellation import TaskCancelled

VERSION, OTHER = "1.21.1", "1.20.1"
A, B, C, D = (f"item.demo.{name}" for name in ("a", "b", "c", "d"))
SOURCE = {
    A: "Orange Basket",
    B: "Silver Lantern",
    C: "Quiet Harbor",
    D: "Size: %s x %s",
}
REPLY = {C: "寧靜港灣", D: "尺寸：%s x %s"}
EXPECTED = {A: "柳橙籃", B: "銀色提燈", **REPLY}


class _Reply:
    def __init__(self, body: dict, status: int = 200) -> None:
        self.status_code, self.ok, self._body = status, status == 200, body
        self.text, self.headers = json.dumps(body), {}

    def json(self) -> dict:
        return self._body

    def close(self) -> None:
        pass


class Lab:
    """隔離的輸入、資料庫、快取、輸出、檢查點，以及記錄請求的假模型。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.input, self.out = root / "in", root / "out"
        self.database = root / "db" / "mod.db"
        self.checkpoint = root / "logs" / "checkpoint.json"
        self.requests: list[set[str]] = []  # 每次請求的待翻譯鍵
        self.replies = dict(REPLY)
        self.on_reply: Callable[[int], None] | None = None  # 模型回傳前執行
        self.config: dict = {}
        self.version = VERSION

    def write_source(self, entries: dict[str, str]) -> None:
        path = self.input / "assets" / "demo" / "lang" / "en_us.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entries), encoding="utf-8")

    def write_cache(self, entries: dict[str, str]) -> None:
        path = self.root / "cache" / "lang" / "lang_00001.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = {key: {"src": SOURCE[key], "dst": dst} for key, dst in entries.items()}
        path.write_text(json.dumps(rows), encoding="utf-8")

    def clear_cache(self) -> None:
        for path in (self.root / "cache").rglob("*.json"):
            path.unlink()
        self.restart()

    @staticmethod
    def restart() -> None:
        """等同重開程式：丟掉記憶體內的快取，磁碟上的保留。"""
        cache_store.reset_runtime_state(cache_manager.CACHE_TYPES)

    def settings(self, **options) -> DbSettings:
        options.setdefault("cross_version", False)
        return DbSettings(path=str(self.database), version=VERSION, **options)

    def run(self, out: str = "out", **options) -> dict[str, str]:
        """跑完整個產品入口，回傳成品內容。"""
        use_db = options.pop("use_db", True)
        self.requests.clear()
        self.updates = list(
            lm_translator.translate_directory_generator(
                str(self.input),
                str(self.root / out),
                write_new_cache=True,
                use_translation_db=use_db,
                translation_db_version=self.version,
                translation_db_settings_snapshot=self.settings(**options),
            )
        )
        return self.output(out)

    def output(self, out: str = "out") -> dict[str, str]:
        path = self.root / out / "assets" / "demo" / "lang" / "zh_tw.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

    def post(self, url: str, **kwargs) -> _Reply:
        payload = json.loads(kwargs["json"]["contents"][-1]["parts"][0]["text"])
        keys = {text: key for key, text in SOURCE.items()}
        wanted = {item["id"]: keys[item["value"]] for item in payload["items"]}
        self.requests.append(set(wanted.values()))
        if self.on_reply is not None:
            self.on_reply(len(self.requests))
        items = [{"id": i, "value": self.replies[key]} for i, key in wanted.items()]
        text = json.dumps({"items": items}, ensure_ascii=False)
        return _Reply(
            {
                "candidates": [
                    {"finishReason": "STOP", "content": {"parts": [{"text": text}]}}
                ]
            }
        )

    @property
    def sent(self) -> set[str]:
        return set().union(*self.requests)


def _rows(path: Path, sql: str) -> list[tuple]:
    """以獨立的唯讀連線查詢，不經過產品的開啟流程（可寫開啟會補建資料表）。"""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _schema(path: Path) -> list[tuple]:
    return _rows(path, "SELECT type, name, sql FROM sqlite_schema ORDER BY 1, 2")


def _translations(path: Path) -> list[tuple]:
    return _rows(
        path,
        "SELECT e.mc_version, e.key, t.source, t.zh_tw, t.review_status "
        "FROM translation t JOIN entry e ON e.id=t.entry_id ORDER BY 1, 2, 3",
    )


def _execute(path: Path, *statements: str) -> None:
    """只用在測試自己建立的資料庫：注入故障。"""
    conn = sqlite3.connect(path)
    try:
        for statement in statements:
            conn.execute(statement)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    lab = Lab(tmp_path)
    lab.config = _config_manager.build_default_config()
    lab.config["translator"]["cache_directory"] = str(tmp_path / "cache")
    model = lab.config["lm_translator"]
    model["keys"] = ["AIza" + "x" * 35]
    model["rate_limit"]["sleep_seconds_between_batches"] = 0.0
    model["official_glossary"] = False
    original = _config_manager.load_config
    for module in list(sys.modules.values()):
        if getattr(module, "load_config", None) is original:
            monkeypatch.setattr(module, "load_config", lambda *_a: lab.config)
    monkeypatch.setattr(lm_translator, "CHECKPOINT_FILE", str(lab.checkpoint))
    monkeypatch.setattr(lm_api_client.requests, "post", lab.post)

    def no_network(*_args, **_kwargs):
        raise AssertionError("測試不可連線到外部")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(db_settings, "BUSY_WAIT_SEC", 0.0)
    monkeypatch.setattr(db_settings, "BUSY_RETRY_SEC", 0.05)

    lab.write_source(SOURCE)
    lab.write_cache({B: EXPECTED[B]})
    db = TranslationDB(lab.database)
    db.ingest(
        VERSION, [ScanItem(KIND_LANG, "demo", A, SOURCE[A], "舊譯文", source=SRC_AI)]
    )
    entry = db._one("SELECT id FROM entry WHERE key=?", (A,))[0]
    db.save_manual(entry, EXPECTED[A], actor="測試員")
    db.review_manual(entry, expected_zh_tw=EXPECTED[A], actor="測試員")
    # 另一個版本：C 完全空白（寫回可以補上），D 已有譯文（不可覆蓋）
    db.ingest(
        OTHER,
        [
            ScanItem(KIND_LANG, "demo", C, SOURCE[C], "", source=SRC_AI),
            ScanItem(KIND_LANG, "demo", D, SOURCE[D], "大小 %s x %s", source=SRC_AI),
        ],
    )
    db.close()
    lab.restart()
    yield lab
    lab.restart()


def test_missing_translation_table_stops_before_the_model(lab: Lab):
    """缺少譯文資料表：不補表、不送模型、不改舊成品。"""
    assert lab.run() == EXPECTED
    lab.clear_cache()
    before_output = {p: p.read_bytes() for p in lab.out.rglob("*") if p.is_file()}
    _execute(lab.database, "DROP TABLE translation")
    schema, database = _schema(lab.database), lab.database.read_bytes()

    with pytest.raises(DatabaseUnavailableError, match="translation") as error:
        lab.run()

    assert error.value.kind == "incomplete"
    assert lab.requests == []
    assert _schema(lab.database) == schema
    assert lab.database.read_bytes() == database
    after = {p: p.read_bytes() for p in lab.out.rglob("*") if p.is_file()}
    assert after == before_output


@pytest.mark.parametrize(
    "damage",
    ["DROP TABLE translation", "ALTER TABLE meta RENAME COLUMN value TO other"],
)
def test_incomplete_database_stops_even_without_a_target_version(lab: Lab, damage: str):
    """啟用資料庫但沒選版本：正常的資料庫只是用不到，結構不完整時仍要停止。"""
    lab.version = ""
    lab.replies[A] = "模型籃"
    lab.run()
    assert lab.requests == [{A, C, D}]
    lab.clear_cache()
    triggers = _rows(
        lab.database, "SELECT name FROM sqlite_schema WHERE type='trigger'"
    )
    _execute(lab.database, *(f"DROP TRIGGER {name}" for (name,) in triggers), damage)
    with pytest.raises(DatabaseUnavailableError, match="結構不完整"):
        lab.run()
    assert lab.requests == []


def _hold_write_lock(path: Path) -> sqlite3.Connection:
    """另一個程式占住寫入；讀取不受影響。"""
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.execute("BEGIN IMMEDIATE")
    return conn


@pytest.fixture
def no_busy_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """占用時立刻回報，不等 SQLite 預設的 5 秒。"""
    original = repository.connect

    def connect(path, **options):
        conn = original(path, **options)
        conn.execute("PRAGMA busy_timeout = 0")
        return conn

    monkeypatch.setattr(repository, "connect", connect)


WRITTEN = [
    (OTHER, C, SRC_AI, REPLY[C], None),  # 其他版本的空白一併補上
    (OTHER, D, SRC_AI, "大小 %s x %s", None),  # 其他版本已有的譯文不動
    (VERSION, A, SRC_AI, "舊譯文", None),
    (VERSION, A, SRC_MANUAL, EXPECTED[A], "reviewed"),
    (VERSION, B, SRC_AI, EXPECTED[B], None),
    (VERSION, C, SRC_AI, REPLY[C], None),
    (VERSION, D, SRC_AI, REPLY[D], None),
]


def test_mixed_hits_send_only_misses_and_reuse_everything_afterwards(lab: Lab):
    """資料庫、快取、模型各自負責的鍵；寫回後重新開啟，第二次完全不用模型。"""
    history = _rows(lab.database, "SELECT * FROM history")
    assert lab.run() == EXPECTED
    assert lab.requests == [{C, D}]  # 一批，只有資料庫與快取都沒有的鍵
    assert _translations(lab.database) == WRITTEN
    assert not lab.checkpoint.exists()

    db = TranslationDB(lab.database, readonly=True)
    try:
        rows = {row.key: row for row in db.list_entries(VERSION, limit=10)[0]}
        assert {key: row.zh_tw for key, row in rows.items()} == EXPECTED
        assert rows[A].source == SRC_MANUAL
    finally:
        db.close()

    lab.clear_cache()
    assert lab.run("again") == EXPECTED
    assert lab.requests == []
    assert _translations(lab.database) == WRITTEN
    assert _rows(lab.database, "SELECT * FROM history") == history
    versions = _rows(lab.database, "SELECT DISTINCT mc_version FROM entry ORDER BY 1")
    assert versions == [(OTHER,), (VERSION,)]


def test_other_versions_are_reused_by_default(lab: Lab):
    """預設會沿用其他版本原文相同的譯文，所以只剩 C 送模型。"""
    assert lab.run(cross_version=True)[D] == "大小 %s x %s"
    assert lab.requests == [{C}]


def test_write_back_off_and_database_off_leave_the_database_alone(lab: Lab):
    before = _translations(lab.database)
    assert lab.run(write_back=False) == EXPECTED
    assert lab.requests == [{C, D}]
    assert _translations(lab.database) == before

    lab.clear_cache()
    lab.write_cache({B: EXPECTED[B]})
    lab.replies[A] = "模型籃"
    _execute(lab.database, "DROP TABLE translation")  # 停用時不檢查也不修改資料庫
    database = lab.database.read_bytes()
    assert lab.run("off", use_db=False) == {**EXPECTED, A: "模型籃"}
    assert lab.requests == [{A, C, D}]
    assert lab.database.read_bytes() == database


def test_everything_cached_needs_no_model(lab: Lab):
    lab.write_cache({B: EXPECTED[B], **REPLY})
    assert lab.run() == EXPECTED
    assert lab.requests == []
    assert _translations(lab.database) == WRITTEN


def test_nothing_known_sends_every_key(lab: Lab):
    lab.clear_cache()
    lab.database.unlink()
    TranslationDB(lab.database).close()
    lab.replies = dict(EXPECTED)
    assert lab.run() == EXPECTED
    assert lab.requests == [{A, B, C, D}]
    assert len(_translations(lab.database)) == 4


def test_write_back_waits_for_a_short_lock(lab: Lab, no_busy_timeout, monkeypatch):
    """模型已回傳、資料庫被占用：空出來後補寫，不重送模型。"""
    monkeypatch.setattr(db_settings, "BUSY_WAIT_SEC", 20.0)
    locks: list[sqlite3.Connection] = []
    lab.on_reply = lambda _n: locks.append(_hold_write_lock(lab.database))
    failures: list[str] = []

    def warned(message: str) -> None:
        if "保留到下一批" in message:
            failures.append(message)
            locks.pop().close()

    monkeypatch.setattr(lm_translator_db, "log_warning", warned)
    assert lab.run() == EXPECTED
    assert lab.requests == [{C, D}] and len(failures) == 1
    assert _translations(lab.database) == WRITTEN


@pytest.mark.parametrize("cache_saving", [True, False])
def test_blocked_write_back_fails_and_recovers(
    lab: Lab, no_busy_timeout, cache_saving: bool
):
    """一直寫不進去：任務失敗、成品保留；再跑一次補寫，有快取就不重送模型。"""
    lab.config["translator"]["enable_cache_saving"] = cache_saving
    before = _translations(lab.database)
    locks: list[sqlite3.Connection] = []
    lab.on_reply = lambda _n: locks.append(_hold_write_lock(lab.database))
    with pytest.raises(DatabaseUnavailableError, match="沒有寫回"):
        lab.run()
    assert lab.requests == [{C, D}]
    assert lab.output() == EXPECTED
    during = [row for row in _translations(lab.database) if row[1] in REPLY]
    assert during == [row for row in before if row[1] in REPLY]

    locks.pop().close()
    lab.on_reply = None
    lab.restart()
    assert lab.run() == EXPECTED
    assert lab.requests == ([] if cache_saving else [{C, D}])
    assert _translations(lab.database) == WRITTEN


def test_interrupted_write_back_leaves_no_half_batch(lab: Lab):
    _execute(
        lab.database,
        "CREATE TRIGGER broken BEFORE INSERT ON translation "
        f"WHEN NEW.zh_tw='{REPLY[D]}' BEGIN SELECT RAISE(ABORT, 'disk gone'); END",
    )
    with pytest.raises(sqlite3.Error, match="disk gone"):
        lab.run()
    keys = {row[1] for row in _translations(lab.database) if row[0] == VERSION}
    assert keys == {A, B}  # C 與 D 同一批，一起回復；B 是之前單獨寫入的快取命中

    _execute(lab.database, "DROP TRIGGER broken")
    lab.restart()
    assert lab.run() == EXPECTED
    assert lab.requests == []
    assert _translations(lab.database) == WRITTEN


@pytest.mark.parametrize("table", ["translation", "variant_translation"])
def test_table_lost_while_reading_is_not_treated_as_no_translations(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, table: str
):
    """開啟後才消失的資料表：查詢失敗要讓任務停止，不能當成查無譯文。"""
    original = TranslationDB.load_mod_for_priority

    def load(self, *args):
        _execute(lab.database, f"DROP TABLE {table}")
        return original(self, *args)

    monkeypatch.setattr(TranslationDB, "load_mod_for_priority", load)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        lab.run()
    assert lab.requests == []
    assert lab.output() == {}


def test_failed_or_cancelled_model_writes_nothing_and_can_rerun(lab: Lab):
    known = {A, B}

    def fail(_n: int) -> None:
        raise RuntimeError("模型中斷")

    def cancel(_n: int) -> None:
        raise TaskCancelled()

    lab.on_reply = fail
    lab.run()
    assert lab.requests and lab.sent == {C, D}
    assert "完成 0/2 筆" in lab.updates[-1]["log"]
    assert {r[1] for r in _translations(lab.database) if r[0] == VERSION} == known

    lab.on_reply = cancel
    lab.run()
    assert "取消" in lab.updates[-1]["log"]
    assert {r[1] for r in _translations(lab.database) if r[0] == VERSION} == known

    lab.on_reply = None
    lab.restart()
    assert lab.run() == EXPECTED
    assert _translations(lab.database) == WRITTEN
