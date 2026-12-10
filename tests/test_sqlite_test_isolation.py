"""測試期間的 SQLite 隔離：暫存資料夾以外的檔案一律不可開啟（見 ``conftest``）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from translation_tool.translation_db import schema

OUTSIDE = Path(__file__).resolve().parents[1] / "must-not-be-created.db"


@pytest.mark.parametrize(
    "open_database",
    [
        lambda: sqlite3.connect(OUTSIDE),
        lambda: sqlite3.connect(f"{OUTSIDE.as_uri()}?mode=ro", uri=True),
        lambda: schema.connect(OUTSIDE),
    ],
)
def test_sqlite_outside_temp_is_refused(open_database):
    with pytest.raises(PermissionError):
        open_database()
    assert not OUTSIDE.exists()


def test_sqlite_in_temp_and_memory_is_allowed(tmp_path):
    sqlite3.connect(":memory:").close()
    sqlite3.connect("file::memory:?cache=shared", uri=True).close()
    sqlite3.connect(tmp_path / "ok.db").close()
    sqlite3.connect(f"{(tmp_path / 'ok.db').as_uri()}?mode=ro", uri=True).close()
