"""歷史查詢與回復測試共用的準備工作。"""

from __future__ import annotations

from translation_tool.translation_db import KIND_LANG, ScanItem
from translation_tool.translation_db.history_evidence import ABSENT, SourceState
from translation_tool.translation_db.schema import SRC_MANUAL

VERSION = "1.21.1"


def scan(db, key="a", en="Iron Gear", tw="鐵齒輪"):
    db.ingest(VERSION, [ScanItem(KIND_LANG, "foo", key, en, tw, "")])
    return db._one("SELECT id FROM entry WHERE key=?", (key,))[0]


def save(db, entry_id, *texts):
    for text in texts:
        db.save_manual(entry_id, text, actor="甲", propagate=False)


def state(db, entry_id, source=SRC_MANUAL):
    row = db._one(
        "SELECT zh_tw, checker, review_status FROM translation "
        "WHERE entry_id=? AND source=?",
        (entry_id, source),
    )
    return SourceState(True, row[0], row[1], row[2] or None) if row else ABSENT


def events(db, entry_id, **options):
    return db.history_page(entry_id, limit=1000, **options).events


def event_of(db, entry_id, text, action="manual"):
    """寫入 ``text`` 的那一筆。"""
    (found,) = [
        event
        for event in events(db, entry_id)
        if event.raw["new_zh_tw"] == text and event.raw["action"] == action
    ]
    return found


def restore(db, entry_id, event, side):
    preview = db.preview_history_restore(entry_id, event.table, event.row_id, side)
    db.apply_history_restore(preview, actor="乙")
    return preview
