"""歷史查詢與回復測試共用的準備工作。"""

from __future__ import annotations

import json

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
    preview = db.preview_history_restore(event, side)
    db.apply_history_restore(preview, actor="乙")
    return preview


def clean(db, report):
    batch = clean_listed(db, report)
    assert db._q("SELECT id FROM entry") == []
    return batch


def clean_all_but(db, report, entry_id):
    batch = clean_listed(db, report)
    assert db._q("SELECT id FROM entry") == [(entry_id,)]
    return batch


def clean_listed(db, report):
    """在檢查檔把所有項目標成刪除，再預覽與確認。"""
    db.export_protected_report(VERSION, report)
    data = json.loads(report.read_text(encoding="utf-8"))
    for item in data["items"]:
        item["delete"] = True
    report.write_text(json.dumps(data), encoding="utf-8")
    return db.apply_cleanup(report, db.preview_cleanup(report).token).batch_id


def guide(db, key, english):
    """直接建立條目：掃描會把新舊路徑整理成同一個鍵。"""
    db._conn.execute(
        "INSERT INTO entry (kind, mc_version, mod_id, key, en_us) "
        "VALUES ('guide', ?, 'foo', ?, ?)",
        (VERSION, key, english),
    )
    db._conn.commit()
    return db._one("SELECT id FROM entry WHERE key=?", (key,))[0]
