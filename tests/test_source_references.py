"""自訂來源代碼：仍被引用就不移除，也不配給新名稱。"""

from __future__ import annotations

import json

import pytest

from tests.history_archive_support import drop_history_archive
from translation_tool.translation_db import KIND_LANG, ScanItem, TranslationDB
from translation_tool.translation_db.settings import (
    ensure_custom_sources,
    prune_unused_custom_sources,
    read_custom_sources,
)

VERSION = "1.21.1"


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "s.db"
    db = TranslationDB(path)
    db.ingest(VERSION, [ScanItem(KIND_LANG, "foo", "a", "Iron Gear", "鐵齒輪", "")])
    db.ingest(VERSION, [ScanItem(KIND_LANG, "foo", "a", "Iron Cog", "鐵嵌齒", "")])
    db.close()
    ensure_custom_sources(path, ["甲"])
    return path


def _run(path, *statements):
    db = TranslationDB(path, sync_priority=False)
    for sql in statements:
        db._conn.execute(sql)
    db._conn.commit()
    db.close()


_HISTORY = (
    "INSERT INTO history (entry_id, batch, action, source_id) "
    "VALUES (1, 'b', 'manual', 100)"
)
_VARIANT_HISTORY = (
    "INSERT INTO variant_history (variant_id, batch, action, source) "
    "SELECT id, 'b', 'manual', 100 FROM entry_variant"
)
_PAYLOAD = json.dumps(
    {
        "snapshots": {
            "g": {"translation": {"columns": ["id", "source"], "rows": [[1, 100]]}}
        }
    }
)
REFERENCES = {
    "歷史": (_HISTORY,),
    "封存": (_HISTORY, "DELETE FROM history"),
    "其他原文": (
        (
            "INSERT INTO variant_translation (variant_id, source, zh_tw) "
            "SELECT id, 100, '譯' FROM entry_variant"
        ),
    ),
    "其他原文歷史": (_VARIANT_HISTORY,),
    "其他原文封存": (_VARIANT_HISTORY, "DELETE FROM variant_history"),
    "可還原的批次": (
        (
            "INSERT INTO duplicate_merge_batch "
            "(id, mc_version, created_at, group_count, entry_count, payload) "
            f"VALUES ('b', '1.21.1', '', 1, 1, '{_PAYLOAD}')"
        ),
    ),
}


@pytest.mark.parametrize("name", REFERENCES)
def test_referenced_code_is_kept_and_never_reassigned(path, name):
    _run(path, *REFERENCES[name])
    assert prune_unused_custom_sources(path) == ([], ["甲"])
    # 登錄已經遺失：代碼仍不能配給新名稱
    _run(path, "DELETE FROM meta WHERE key='custom_sources'")
    assert ensure_custom_sources(path, ["乙"]) == {"乙": 101}


def test_unreferenced_code_is_removed_without_archive_tables(path):
    db = TranslationDB(path)
    drop_history_archive(db._conn)
    db._conn.commit()
    db.close()
    assert prune_unused_custom_sources(path) == (["甲"], [])


@pytest.mark.parametrize(
    "damage",
    ["DROP TABLE history_archive", "DELETE FROM meta WHERE key='history_archive'"],
)
def test_no_code_is_assigned_while_archive_is_broken(path, damage):
    _run(path, damage)
    assert ensure_custom_sources(path, ["乙"]) == {"甲": 100}
    assert read_custom_sources(path) == {"甲": 100}


def test_prune_refuses_when_archive_is_broken(path):
    _run(path, "DROP TABLE history_archive")
    assert prune_unused_custom_sources(path) == ([], [])
    assert read_custom_sources(path) == {"甲": 100}
