"""歷史的先後與合併歸屬：清理還原、合併重複條目後仍依原順序，重建的條目不混入舊條目。"""

from __future__ import annotations

import json
import random
from contextlib import closing

import pytest

from tests.history_restore_support import (
    VERSION,
    clean,
    clean_all_but,
    clean_listed,
    events,
    guide,
    restore,
    save,
    state,
)
from translation_tool.translation_db import TranslationDB
from translation_tool.translation_db import history_archive as archive
from translation_tool.translation_db.history_evidence import ABSENT
from translation_tool.translation_db.variants import ensure_variant

LICENSE = "Permission is hereby granted, free of charge, to any person."
SECOND = "2026-01-01 00:00:00"
LATER = "2099-01-01 00:00:00"  # 晚於條目建立：不會被當成舊條目的紀錄
OLD, NEW = "lang/foo/_en_us/a.txt#0", "lang/foo/a.txt#0"


@pytest.fixture(params=[True, False], ids=["archive", "no-archive"])
def db(request, tmp_path):
    with closing(TranslationDB(tmp_path / "a.db")) as database:
        if not request.param:
            _switch_archive(database, archive.disable)
        yield database


@pytest.fixture
def archived(tmp_path):
    with closing(TranslationDB(tmp_path / "a.db")) as database:
        yield database


def _switch_archive(db, action):
    with db._tx() as conn:
        action(conn)


def _sql(db, sql, *params):
    db._conn.execute(sql, params)
    db._conn.commit()


def _live(db, entry_id, columns="new_zh_tw"):
    rows = db._q(
        f"SELECT {columns} FROM history WHERE entry_id=? ORDER BY id", (entry_id,)
    )
    return [row[0] if len(row) == 1 else row for row in rows]


def _id_of(db, key):
    return db._one("SELECT id FROM entry WHERE key=?", (key,))[0]


def _shown(db, entry_id):
    return [e.raw["new_zh_tw"] for e in events(db, entry_id, merge_copies=False)]


# ------------------------------------------------------------------ 清理還原


def _clash(db, tmp_path, *texts):
    """清理條目後讓別的條目用掉一個編號，再還原；所有紀錄都在同一秒。"""
    entry_id = guide(db, "g/b.md#0", LICENSE)
    save(db, entry_id, *texts)
    _sql(db, "UPDATE history SET at=?", SECOND)
    batch = clean(db, tmp_path / "r.json")
    save(db, guide(db, "other.md#0", "Else"), "占用")
    return entry_id, batch


def test_restored_history_keeps_its_order_when_numbers_are_taken(db, tmp_path):
    columns = "at, action, old_zh_tw, new_zh_tw, prev_revision, new_revision, source_id"
    entry_id = guide(db, "g/b.md#0", LICENSE)
    save(db, entry_id, "甲", "乙", "丙", "丁", "戊")
    _sql(db, "UPDATE history SET at=?", SECOND)
    before = _live(db, entry_id, columns)
    batch = clean(db, tmp_path / "r.json")
    other = guide(db, "other.md#0", "Else")
    save(db, other, "占用")
    db.revert_cleanup(batch)
    restored = _id_of(db, "g/b.md#0")
    assert _live(db, restored, columns) == before
    assert [e.raw["new_zh_tw"] for e in events(db, restored)][:5] == list("戊丁丙乙甲")
    save(db, restored, "己")
    assert _live(db, restored) == list("乙丙丁戊己")  # 移出的是真正最舊的
    assert _live(db, other) == ["占用"]


def test_untaken_numbers_are_kept(db, tmp_path):
    entry_id = guide(db, "g/b.md#0", LICENSE)
    save(db, entry_id, "甲", "乙")
    numbers = _live(db, entry_id, "id")
    db.revert_cleanup(clean(db, tmp_path / "r.json"))
    assert _live(db, _id_of(db, "g/b.md#0"), "id") == numbers


def test_step_by_step_revert_still_works_after_renumbering(db, tmp_path):
    """還原紀錄的備註指向被還原的那一筆；換編號後要一起改，否則無法再往回退。"""
    entry_id = guide(db, "g/b.md#0", LICENSE)
    save(db, entry_id, "甲", "乙", "丙")
    db.revert(_live(db, entry_id, "id")[-1])
    assert state(db, entry_id).zh_tw == "乙"
    batch = clean(db, tmp_path / "r.json")
    save(db, guide(db, "other.md#0", "Else"), "占用")
    db.revert_cleanup(batch)
    restored = _id_of(db, "g/b.md#0")
    rows = _live(db, restored, "id, new_zh_tw, note")
    undone = next(number for number, text, _note in rows if text == "丙")
    assert rows[-1][2] == f"還原 #{undone}"
    folded = [e for e in events(db, restored) if e.raw["action"] == "revert"]
    assert len(folded) == 1  # 備註的編號不同，仍認得是同一筆
    second = next(number for number, text, _note in rows if text == "乙")
    assert db.revert(second) == 1
    assert state(db, restored).zh_tw == "甲"


# ------------------------------------------------------------------ 合併


def _merge(db):
    plan = db.apply_duplicate_cleanup(
        VERSION, db.preview_duplicate_cleanup(VERSION).token
    )
    assert plan.batch_id
    return plan.batch_id


def _pair(db):
    """兩個別名各有一筆相同的譯文；回傳（保留的鍵, 被併的鍵, 合併批次）。"""
    for key in (OLD, NEW):
        save(db, guide(db, key, "Iron Gear"), "鐵齒輪")
    batch = _merge(db)
    ((survivor,),) = db._q("SELECT key FROM entry")
    (absorbed,) = {OLD, NEW} - {survivor}
    return survivor, absorbed, batch


def _survivor_key(tmp_path):
    with closing(TranslationDB(tmp_path / "probe.db")) as probe:
        return _pair(probe)[0]


@pytest.mark.parametrize("survivor_is_newer", [True, False])
def test_merged_history_is_ordered_by_time(db, tmp_path, survivor_is_newer):
    keep = _survivor_key(tmp_path)
    drop = OLD if keep == NEW else NEW
    texts = {"新": ["新1", "新2", "鐵"], "舊": ["舊1", "舊2", "鐵"]}
    ids = {key: guide(db, key, "Iron Gear") for key in (keep, drop)}
    # 較新的那個先寫入，編號比較小，時間比較大
    newer = keep if survivor_is_newer else drop
    older = drop if survivor_is_newer else keep
    save(db, ids[newer], *texts["新"])
    save(db, ids[older], *texts["舊"])
    for key, day in ((newer, "2026-02-01"), (older, "2026-01-01")):
        _sql(db, "UPDATE history SET at=? WHERE entry_id=?", day, ids[key])
    batch = _merge(db)
    survivor = _id_of(db, keep)
    everything = ["舊1", "舊2", "鐵", "新1", "新2", "鐵"]
    assert _live(db, survivor) == everything[-5:]
    save(db, survivor, "再新")
    assert _live(db, survivor) == [*everything[-4:], "再新"]
    assert db.revert(_live(db, survivor, "id")[-1]) == 1
    result = db.revert_duplicate_cleanup(batch)
    assert result.conflicts  # 合併後改過，不還原


def test_merging_an_already_disordered_entry_sorts_it(db):
    """保留的條目歷史已經是亂的（最舊的編號最大）：再合併時仍移出真正最舊的。"""
    keep, drop = (guide(db, key, "Iron Gear") for key in (OLD, NEW))
    save(db, keep, "二", "三", "四", "鐵", "一")
    _sql(db, "UPDATE translation SET zh_tw='鐵' WHERE entry_id=?", keep)
    save(db, drop, "鐵")
    for day, text in enumerate("一二三四", 1):
        _sql(db, "UPDATE history SET at=? WHERE new_zh_tw=?", f"2026-01-0{day}", text)
    _sql(db, "UPDATE history SET at='2026-01-05' WHERE new_zh_tw='鐵'")
    _sql(db, "UPDATE history SET at='2026-01-06' WHERE entry_id=?", drop)
    _merge(db)
    ((survivor,),) = db._q("SELECT id FROM entry")
    assert survivor == keep
    assert _live(db, survivor) == ["二", "三", "四", "鐵", "鐵"]


def test_merge_and_revert_give_back_every_record(db):
    columns = (
        "at, batch, action, old_zh_tw, new_zh_tw, prev_revision, new_revision, note"
    )
    for key in (OLD, NEW):
        save(db, guide(db, key, "Iron Gear"), "甲", "鐵齒輪")
    before = {key: _live(db, _id_of(db, key), columns) for key in (OLD, NEW)}
    assert db.revert_duplicate_cleanup(_merge(db)).complete
    assert {key: _live(db, _id_of(db, key), columns) for key in (OLD, NEW)} == before


def _rebuild(db, key):
    """用被併掉的鍵重建另一個條目，歷史多到會封存。"""
    entry_id = guide(db, key, "Spare Motor")
    save(db, entry_id, *(f"馬達{n}" for n in range(7)))
    return entry_id


def _same_second(db):
    for table in ("history_archive", "variant_history_archive"):
        if db._one("SELECT 1 FROM sqlite_master WHERE name=?", (table,)):
            db._conn.execute(f"UPDATE {table} SET archived_at=?", (SECOND,))
    db._conn.execute(
        "UPDATE duplicate_merge_batch SET created_at='2026-01-01T00:00:00+00:00'"
    )
    db._conn.commit()


def _forget_bounds(db):
    """舊版本寫的合併紀錄沒有封存編號。"""
    for batch, text in db._q("SELECT id, payload FROM duplicate_merge_batch"):
        payload = json.loads(text)
        for group in payload["groups"]:
            group.pop("archive_bounds", None)
        db._conn.execute(
            "UPDATE duplicate_merge_batch SET payload=? WHERE id=?",
            (json.dumps(payload, ensure_ascii=False), batch),
        )
    db._conn.commit()


def test_entry_rebuilt_in_the_same_second_is_not_mixed_in(db):
    survivor, absorbed, _batch = _pair(db)
    entry_id = _id_of(db, survivor)
    merged = _shown(db, entry_id)
    other = _rebuild(db, absorbed)
    _same_second(db)
    assert _shown(db, entry_id) == merged
    assert not any(e.restore_problem("after") for e in events(db, other)[:5])


def test_old_merge_records_say_when_ownership_is_unknown(archived):
    db = archived
    survivor, absorbed, _batch = _pair(db)
    entry_id = _id_of(db, survivor)
    merged = _shown(db, entry_id)
    _rebuild(db, absorbed)
    _forget_bounds(db)
    # 時間不同：可以分辨
    _sql(
        db,
        "UPDATE history_archive SET archived_at='2026-01-02' WHERE new_zh_tw LIKE '馬達%'",
    )
    _sql(db, "UPDATE duplicate_merge_batch SET created_at='2026-01-01T00:00:00+00:00'")
    _sql(
        db, "UPDATE history_archive SET archived_at=? WHERE new_zh_tw='鐵齒輪'", SECOND
    )
    assert _shown(db, entry_id) == merged
    # 同一秒：合併快照裡有的照舊，其他的標示無法判定而且不能回復
    _same_second(db)
    shown = events(db, entry_id, merge_copies=False)
    unknown = [e for e in shown if "無法判定" in e.view_only]
    assert {e.raw["new_zh_tw"] for e in unknown} == {"馬達0", "馬達1"}
    assert sorted(e.raw["new_zh_tw"] for e in shown if e not in unknown) == merged
    assert all(e.restore_problem("before") for e in unknown)


def test_archive_enabled_after_the_merge(archived):
    """合併時沒有封存：上界是零，之後封存的都屬於重建的條目。"""
    db = archived
    _switch_archive(db, archive.disable)
    for table in ("history_archive", "variant_history_archive"):
        _sql(db, f"DROP TABLE {table}")
    _sql(db, "DELETE FROM meta WHERE key=?", archive.META_KEY)
    survivor, absorbed, _batch = _pair(db)
    (payload,) = db._one("SELECT payload FROM duplicate_merge_batch")
    assert json.loads(payload)["groups"][0]["archive_bounds"] == {
        "history_archive": 0,
        "variant_history_archive": 0,
    }
    entry_id = _id_of(db, survivor)
    merged = _shown(db, entry_id)
    _switch_archive(db, archive.enable)
    _rebuild(db, absorbed)
    _same_second(db)
    assert _shown(db, entry_id) == merged


def _record_merge(db, survivor, absorbed, marker):
    """直接寫入合併紀錄，組出連續合併；``marker`` 是被併條目封存的內容。"""
    kind, mod = "guide", "foo"
    db._conn.execute(
        "INSERT INTO history_archive (archived_at, reason, history_id, kind, mc_version, "
        "mod_id, key, entry_id, batch, at, action, old_zh_tw, new_zh_tw) "
        "VALUES (?, 'entry_deleted', 1, ?, ?, ?, ?, 99, ?, ?, 'manual', '', ?)",
        (SECOND, kind, VERSION, mod, absorbed, marker, SECOND, marker),
    )
    bound = db._conn.execute("SELECT MAX(archive_id) FROM history_archive").fetchone()[
        0
    ]
    group = {
        "id": marker,
        "survivor_id": 1,
        "entry_ids": [1, 2],
        "identities": [[kind, VERSION, mod, key] for key in (survivor, absorbed)],
        "archive_bounds": {"history_archive": bound, "variant_history_archive": 0},
    }
    empty = {"columns": [], "rows": []}
    payload = {
        "groups": [group],
        "snapshots": {marker: {"entry": empty, "history": empty}},
        "restored_groups": [],
    }
    db._conn.execute(
        "INSERT INTO duplicate_merge_batch VALUES (?,?,?,1,1,?,NULL)",
        (
            marker,
            VERSION,
            "2026-01-01T00:00:00+00:00",
            json.dumps(payload, ensure_ascii=False),
        ),
    )
    db._conn.commit()


def test_chained_merges_follow_only_earlier_ones(archived):
    """丙併入乙、乙併入甲；乙重建後又併入丁：丁和甲無關。重建的丙再併入甲時兩代都算。"""
    db = archived
    entry_id = guide(db, "甲", "Iron Gear")
    _record_merge(db, "乙", "丙", "丙1")
    _record_merge(db, "甲", "乙", "乙1")
    _record_merge(db, "乙", "丁", "丁1")
    assert sorted(_shown(db, entry_id)) == ["丙1", "乙1"]
    _record_merge(db, "甲", "丙", "丙2")
    assert sorted(_shown(db, entry_id)) == ["丙1", "丙2", "乙1"]
    assert all(e.restore_problem("after") for e in events(db, entry_id))


def test_partly_reverted_merge_keeps_the_remaining_group(archived):
    """同一批合併兩組、只有一組還原：還原的那組不再算併入，另一組照舊。"""
    db = archived
    second = ("lang/foo/_en_us/b.txt#0", "lang/foo/b.txt#0")
    for key in (OLD, NEW):
        save(db, guide(db, key, "Iron Gear"), "鐵齒輪")
    for key in second:
        save(db, guide(db, key, "Iron Rod"), "鐵棒")
    batch = _merge(db)
    keys = [key for (key,) in db._q("SELECT key FROM entry")]
    gear = next(key for key in keys if key in (OLD, NEW))
    rod = next(key for key in keys if key in second)
    save(db, _id_of(db, rod), "鐵桿")
    result = db.revert_duplicate_cleanup(batch)
    assert (result.restored_groups, len(result.conflicts)) == (1, 1)

    def absorbed_keys(key):
        found = events(db, _id_of(db, key), merge_copies=False)
        return {e.raw["key"] for e in found if e.archived_at} - {key}

    assert absorbed_keys(gear) == set()
    assert absorbed_keys(rod) == set(second) - {rod}


def test_three_aliases_in_one_second_are_ordered_together(db):
    """三個別名在同一秒交錯寫入：整組一次排序，移出的是真正最舊的。"""
    keys = (OLD, NEW, "lang/foo/en_us/a.txt#0")
    ids = [guide(db, key, "Iron Gear") for key in keys]
    texts = [(ids[1], "乙1"), (ids[2], "丙1"), (ids[1], "鐵"), (ids[2], "鐵")]
    for entry_id, text in (*texts, (ids[0], "甲1"), (ids[0], "鐵")):
        save(db, entry_id, text)
    _sql(db, "UPDATE history SET at=?", SECOND)
    _merge(db)
    ((survivor,),) = db._q("SELECT id FROM entry")
    assert _live(db, survivor) == ["丙1", "鐵", "鐵", "甲1", "鐵"]


def test_kept_review_stays_before_archived_later_records(archived):
    """保留的審核換了編號、之後的紀錄卻已封存：完整歷史仍依原本的先後。"""
    db = archived
    first, second = (guide(db, key, "Iron Gear") for key in (OLD, NEW))
    save(db, second, "鐵齒輪")
    save(db, first, "一")
    db.review_manual(first, expected_zh_tw="一", actor="甲", propagate=False)
    save(db, first, "二", "三", "四", "五", "六", "鐵齒輪")
    _sql(db, "UPDATE history SET at=?", LATER)
    _sql(db, "UPDATE history_archive SET at=?", LATER)

    def actions(entry_id):
        found = reversed(events(db, entry_id))
        return [(e.raw["action"], e.raw["new_zh_tw"]) for e in found]

    before = actions(first)
    _merge(db)
    ((survivor,),) = db._q("SELECT id FROM entry")
    assert survivor == first
    assert actions(first) == [("manual", "鐵齒輪"), *before]


def test_archived_clear_stays_after_the_kept_review(archived):
    """保留的審核換了編號，同一秒清掉它的記錄已封存：完整歷史仍是先審核再清掉。"""
    db = archived
    first, second = (guide(db, key, "Iron Gear") for key in (OLD, NEW))
    save(db, second, "鐵")
    save(db, first, "甲1")
    db.review_manual(first, expected_zh_tw="甲1", actor="甲", propagate=False)
    written = next(e for e in events(db, first) if e.raw["action"] == "manual")
    restore(db, first, written, "before")
    assert state(db, first) == ABSENT
    save(db, first, "二", "三", "四", "五", "鐵")
    for table in ("history", "history_archive"):
        _sql(db, f"UPDATE {table} SET at='2099-01-02' WHERE new_revision > 3")
        _sql(db, f"UPDATE {table} SET at=? WHERE at<'2099'", LATER)
        _sql(db, f"UPDATE {table} SET at='2026-01-01' WHERE new_revision < 3")
    before = [e.raw["action"] for e in events(db, first)]
    _merge(db)
    assert db._q("SELECT id FROM entry") == [(first,)]
    shown = [e.raw["action"] for e in events(db, first) if not e.origin]
    assert shown == before


def test_revert_note_does_not_point_at_another_record(db, tmp_path):
    """被還原的那一筆已移出：換編號後，它的舊編號不能變成指向別筆。"""
    entry_id = guide(db, "g/b.md#0", LICENSE)
    save(db, entry_id, "甲")
    db.review_manual(entry_id, expected_zh_tw="甲", actor="甲", propagate=False)
    save(db, entry_id, "乙")
    undone = _live(db, entry_id, "id")[-1]
    db.revert(undone)
    save(db, entry_id, "丙", "丁", "戊", "己")
    assert undone not in _live(db, entry_id, "id")
    batch = clean(db, tmp_path / "r.json")
    save(db, guide(db, "other.md#0", "Else"), "占用", "占用二")
    db.revert_cleanup(batch)
    restored = _id_of(db, "g/b.md#0")
    rows = _live(db, restored, "id, note")
    assert undone in [number for number, _note in rows]  # 編號真的被別筆用掉
    (note,) = [note for _number, note in rows if note]
    assert note == f"還原 #（原編號 {undone}，記錄已移出）"
    reverts = [e for e in events(db, restored) if e.raw["action"] == "revert"]
    assert len(reverts) == 1  # 封存的副本備註不同，仍認得是同一筆


def test_unrelated_later_merge_does_not_settle_an_old_one(archived):
    """重建的條目後來併入別的條目：那次合併的快照不能當成舊合併的歸屬依據。"""
    db = archived
    survivor, absorbed, _batch = _pair(db)
    entry_id = _id_of(db, survivor)
    rebuilt = _rebuild(db, absorbed)
    unrelated = "lang/foo/en_us/a.txt#0"
    snapshot = {
        table: {"columns": columns, "rows": rows}
        for table, (columns, rows) in {
            "entry": _table(db, "entry", "id", rebuilt),
            "history": _table(db, "history", "entry_id", rebuilt),
        }.items()
    }
    archived_rows = _table(db, "history_archive", "key", absorbed)
    names = snapshot["history"]["columns"]
    for row in archived_rows[1]:
        values = dict(zip(archived_rows[0], row, strict=True))
        if values["new_zh_tw"].startswith("馬達"):
            values |= {"id": values["history_id"], "entry_id": rebuilt}
            snapshot["history"]["rows"].append([values.get(n) for n in names])
    group = {
        "id": "後來",
        "survivor_id": 1,
        "entry_ids": [1, rebuilt],
        "identities": [["guide", VERSION, "foo", k] for k in (unrelated, absorbed)],
    }
    payload = {"groups": [group], "snapshots": {"後來": snapshot}}
    db._conn.execute(
        "INSERT INTO duplicate_merge_batch VALUES ('後來',?,?,1,1,?,NULL)",
        (VERSION, SECOND, json.dumps(payload, ensure_ascii=False)),
    )
    _forget_bounds(db)
    _same_second(db)
    shown = events(db, entry_id, merge_copies=False)
    unknown = {e.raw["new_zh_tw"] for e in shown if "無法判定" in e.view_only}
    assert unknown == {"馬達0", "馬達1"}


def _table(db, table, column, value):
    cursor = db._conn.execute(f"SELECT * FROM {table} WHERE {column}=?", (value,))
    return [c[0] for c in cursor.description], [list(row) for row in cursor]


def test_note_stays_within_its_own_entry_when_merging(db):
    """已移出的還原目標，編號後來被另一個別名重用：合併時不能改指那一筆。"""
    keep, drop = (guide(db, key, "Iron Gear") for key in (OLD, NEW))
    save(db, drop, "乙1", "鐵齒輪")
    db.review_manual(drop, expected_zh_tw="鐵齒輪", actor="甲", propagate=False)
    numbers = _live(db, drop, "id")
    snapshot = _table(db, "history", "entry_id", drop)
    _sql(db, "DELETE FROM history WHERE entry_id=?", drop)
    save(db, keep, "甲1", "甲2", "甲3")
    assert _live(db, keep, "id") == numbers  # 重用同一組編號
    db.revert(numbers[-1])
    save(db, keep, "甲4", "甲5", "甲6", "鐵齒輪")
    assert not set(numbers) & set(_live(db, keep, "id"))
    db._conn.executemany(
        f"INSERT INTO history ({','.join(snapshot[0])}) "
        f"VALUES ({','.join('?' * len(snapshot[0]))})",
        snapshot[1],
    )
    db._conn.commit()
    _sql(db, "UPDATE history SET at='2026-01-01' WHERE entry_id=?", drop)
    _merge(db)
    notes = [n for (n,) in db._q("SELECT note FROM history") if n]
    assert notes == [f"還原 #（原編號 {numbers[-1]}，記錄已移出）"]


def test_merge_after_a_renumbering_restore_uses_the_real_order(db, tmp_path):
    """兩個別名同一秒交錯寫入，清理還原後換了編號：合併仍移出真正最舊的。"""
    first, second = (guide(db, key, LICENSE) for key in (OLD, NEW))
    for entry_id, text in (
        *((first, "甲1"), (second, "乙1"), (first, "甲2"), (second, "乙2")),
        *((first, "鐵"), (second, "鐵")),
    ):
        save(db, entry_id, text)
    _sql(db, "UPDATE history SET at=?", LATER)
    batch = clean(db, tmp_path / "r.json")
    save(db, guide(db, "other.md#0", "Else"), "占用")
    db.revert_cleanup(batch)
    _merge(db)
    survivor = db._one("SELECT id FROM entry WHERE key<>'other.md#0'")[0]
    assert _live(db, survivor) == ["乙1", "甲2", "乙2", "鐵", "鐵"]


def test_unrelated_entries_keep_numbers_and_their_merge_can_be_undone(db, tmp_path):
    """同一批清理的其他條目編號衝突：沒衝突的條目不換編號，先前的合併仍能復原。"""
    clashing = guide(db, "g/b.md#0", LICENSE)
    save(db, clashing, "占用前")
    for key in (OLD, NEW):
        save(db, guide(db, key, LICENSE), "鐵")
    merged = _merge(db)
    (survivor,) = {key for (key,) in db._q("SELECT key FROM entry")} & {OLD, NEW}
    empty = guide(db, "other.md#0", "Else")
    before = _live(db, _id_of(db, survivor), "id")
    batch = clean_all_but(db, tmp_path / "r.json", empty)
    save(db, empty, "占用")
    assert _live(db, empty, "id") == [1]
    db.revert_cleanup(batch)
    assert _live(db, _id_of(db, "g/b.md#0"), "id") != [1]
    assert _live(db, _id_of(db, survivor), "id") == before
    result = db.revert_duplicate_cleanup(merged)
    assert result.complete and not result.conflicts


def test_cleared_text_keeps_its_place_after_a_renumbering_restore(db, tmp_path):
    """清掉譯文的記錄沒有新序號：靠整批一起換編號保留和另一個別名之間的先後。"""
    first, second = (guide(db, key, LICENSE) for key in (OLD, NEW))
    save(db, first, "甲1")
    db.revert(_live(db, first, "id")[-1])
    save(db, second, "乙1", "鐵")
    for number, second_of in enumerate((0, 1, 1, 2), 1):
        at = f"2026-01-01 10:00:0{second_of}"
        _sql(db, "UPDATE history SET at=? WHERE id=?", at, number)
    batch = clean(db, tmp_path / "r.json")
    save(db, guide(db, "other.md#0", "Else"), "占用", "占用二")
    db.revert_cleanup(batch)
    save(db, _id_of(db, OLD), "甲2", "甲3", "鐵")
    _merge(db)
    survivor = db._one("SELECT id FROM entry WHERE key<>'other.md#0'")[0]
    assert _live(db, survivor) == ["乙1", "鐵", "甲2", "甲3", "鐵"]


def test_full_history_order_survives_reused_numbers(archived, tmp_path):
    """兩個別名先後清理、重用同一組編號，還原再合併：完整歷史仍依真正的先後。"""
    db = archived
    batches = []
    for key, texts in ((OLD, ("甲1", "鐵")), (NEW, ("乙1", "鐵"))):
        save(db, guide(db, key, LICENSE), *texts)
        _sql(db, "UPDATE history SET at=?", LATER)
        batches.append(clean(db, tmp_path / f"{len(batches)}.json"))
    assert db._q("SELECT history_id FROM history_archive ORDER BY archive_id") == [
        *((1,), (2,), (1,), (2,))
    ]
    for batch in batches:
        db.revert_cleanup(batch)
    _merge(db)
    ((survivor,),) = db._q("SELECT id FROM entry")
    assert _live(db, survivor) == ["甲1", "鐵", "乙1", "鐵"]
    shown = [e for e in events(db, survivor) if "舊條目" not in e.view_only]
    assert [e.raw["new_zh_tw"] for e in shown] == ["鐵", "乙1", "鐵", "甲1"]
    for merge_copies in (True, False):
        found = events(db, survivor, merge_copies=merge_copies)
        revisions = [e.raw["new_revision"] for e in found if e.table == "history"]
        assert revisions == sorted(revisions, reverse=True)


def test_two_cleaned_entries_do_not_share_note_numbers(db, tmp_path):
    """同一批清理的兩個條目：一個的還原目標已移出，編號不能對到另一個條目的紀錄。"""
    first = guide(db, "g/a.md#0", LICENSE)
    save(db, first, "一", "二", "三")
    lost = _live(db, first, "id")[-1]
    db.revert(lost)
    save(db, first, "四", "五", "六", "七")
    second = guide(db, "g/b.md#0", LICENSE)
    save(db, second, "八")
    _sql(db, "UPDATE history SET id=? WHERE entry_id=?", lost, second)
    batch = clean(db, tmp_path / "r.json")
    other = guide(db, "other.md#0", "Else")
    save(db, other, *"占用編號到全部都有")
    db.revert_cleanup(batch)
    notes = _live(db, _id_of(db, "g/a.md#0"), "note")
    assert f"還原 #（原編號 {lost}，記錄已移出）" in notes


def test_merging_with_an_empty_alias_also_sorts_the_kept_entry(db):
    """被併的別名沒有歷史：保留的條目原本就亂的紀錄仍要排好，否則下次寫入移錯。"""
    keep = guide(db, OLD, "Iron Gear")
    guide(db, NEW, "Iron Gear")
    save(db, keep, "二", "三", "四", "鐵", "一")
    _sql(db, "UPDATE translation SET zh_tw='鐵' WHERE entry_id=?", keep)
    for day, text in enumerate("一二三四鐵", 1):
        _sql(db, "UPDATE history SET at=? WHERE new_zh_tw=?", f"2026-01-0{day}", text)
    _merge(db)
    assert db._q("SELECT id FROM entry") == [(keep,)]
    assert _live(db, keep) == list("一二三四鐵")
    save(db, keep, "五")
    assert _live(db, keep) == list("二三四鐵五")


def _in_one_second(db):
    for table in ("history", "history_archive"):
        _sql(db, f"UPDATE {table} SET at=?", LATER)


def _positions(db, entry_id, batches, merge_copies):
    found = events(db, entry_id, merge_copies=merge_copies)
    return [batches.index(e.raw["batch"]) for e in found]


def test_every_copy_of_one_update_is_shown_together(archived):
    """合併換過編號的副本：逐份列出時，同一次操作的每一份排在一起，先後和折疊時相同。"""
    db = archived
    first, second = (guide(db, key, "Iron Gear") for key in (OLD, NEW))
    save(db, first, "甲")
    save(db, second, "乙")
    db.revert(_live(db, first, "id")[-1])
    save(db, second, "鐵")
    save(db, first, "鐵")
    _in_one_second(db)
    batches = [batch for (batch,) in db._q("SELECT batch FROM history ORDER BY id")]
    _merge(db)
    assert db._q("SELECT id FROM entry") == [(first,)]
    assert _positions(db, first, batches, True) == [4, 3, 2, 1, 0]
    assert _positions(db, first, batches, False) == [4, 3, 3, 2, 1, 1, 0]


def test_updates_that_reused_one_number_stay_in_order(archived):
    """合併復原後編號被下一次寫入重用：兩筆都封存且在同一秒時，仍依修訂序號排列。"""
    db = archived
    first, second = (guide(db, key, "Iron Gear") for key in (OLD, NEW))
    save(db, first, "一")
    save(db, second, "鐵")
    save(db, first, "鐵")
    assert db.revert_duplicate_cleanup(_merge(db)).complete
    save(db, second, "乙")  # 讓下一筆剛好用到合併期間「鐵」的編號
    save(db, first, *"二三四五六七八")
    _in_one_second(db)
    numbers = "SELECT history_id FROM history_archive WHERE new_zh_tw=? AND key=?"
    assert db._one(numbers, ("二", OLD))[0] in {
        n for (n,) in db._q(numbers, ("鐵", OLD))
    }
    found = [(e.raw["new_zh_tw"], e.view_only) for e in events(db, first)]
    # 另一個別名的「鐵」在合併期間也封存過：歸屬無法確定，排在最舊
    assert [text for text, _reason in found] == list("八七六五四三二鐵一鐵")
    assert [text for text, reason in found if reason] == ["鐵"]


def test_clearing_stays_after_everything_its_entry_did_before(db, tmp_path):
    """同一秒內：人工寫入時退回了另一個來源的審核，之後清掉人工譯文；換編號再合併仍是清掉在後。"""
    first, second = (guide(db, key, LICENSE) for key in (OLD, NEW))
    _sql(
        db,
        "INSERT INTO translation (entry_id, source, zh_tw, review_status) "
        "VALUES (?, 1, '鐵', 'reviewed')",
        first,
    )
    save(db, second, "乙1")
    save(db, first, "甲1")
    written = next(e for e in events(db, first) if e.raw["action"] == "manual")
    restore(db, first, written, "before")
    assert _live(db, first, "action") == ["manual", "review_clear", "revert"]
    _sql(db, "UPDATE history SET at='2026-01-01'")
    save(db, second, "乙2", "乙3", "乙4", "鐵")
    _sql(db, "UPDATE history SET at='2026-01-02' WHERE at>'2026-01-01'")
    # 只有第二個別名換過編號：排到第一個之後
    _sql(db, "UPDATE history SET id=id+100 WHERE entry_id=?", second)
    _merge(db)
    ((survivor,),) = db._q("SELECT id FROM entry")
    assert _live(db, survivor, "action") == ["revert", *["manual"] * 4]


def test_restoring_a_batch_again_does_not_count_one_update_twice(db, tmp_path):
    """清理批次只還原了一部分，別名合併後再還原一次：同一次操作不重複占用保留名額。"""
    first, second = (guide(db, key, LICENSE) for key in (OLD, NEW))
    save(db, first, "甲1", "甲2", "甲3", "甲4", "鐵")
    save(db, second, "乙1", "乙2")
    db.revert(_live(db, second, "id")[-1])
    save(db, second, "鐵")
    other = guide(db, "g/c.md#0", LICENSE)
    save(db, other, "丙")
    batch = _clean_only(db, tmp_path / "r.json", {NEW, "g/c.md#0"})
    guide(db, "g/c.md#0", LICENSE)  # 其中一筆衝突，這一批還沒還原完
    assert not db.revert_cleanup(batch).complete
    _merge(db)
    assert _alias_id(db) == first
    merged = _live(db, first, "batch, new_zh_tw")
    assert len({batch for batch, _text in merged}) == 5
    db.revert_cleanup(batch)  # 被併掉的別名又放回來
    assert len(db._q("SELECT id FROM entry WHERE key IN (?, ?)", (OLD, NEW))) == 2
    _merge(db)
    survivor = _alias_id(db)
    assert _live(db, survivor, "batch, new_zh_tw") == merged
    for number, note in _live(db, survivor, "id, note"):
        if note:  # 還原的備註仍指向同一個條目裡更早的那一筆
            assert int(note.rpartition("#")[2]) in range(1, number)


@pytest.mark.parametrize("others", [["zoo"], ["aaa"], ["zoo", "zzz"], ["aaa", "zoo"]])
def test_dropping_a_copy_does_not_skip_retention_of_other_groups(db, tmp_path, others):
    """一組併入的全是副本、又占著最大編號：不論其他組排在前後，超出保留筆數的都要移出。"""
    first, second = (guide(db, key, LICENSE) for key in (OLD, NEW))
    save(db, first, "甲1", "甲2", "甲3", "甲4", "鐵")
    save(db, guide(db, "g/c.md#0", LICENSE), "丙")
    save(db, second, "鐵")
    batch = _clean_only(db, tmp_path / "r.json", {NEW, "g/c.md#0"})
    # 其中一筆衝突，整批還沒還原完
    save(db, guide(db, "g/c.md#0", LICENSE), "占用", "占用二")
    assert not db.revert_cleanup(batch).complete
    _merge(db)
    groups = {
        name: [guide(db, key.replace("foo", name), LICENSE) for key in (OLD, NEW)]
        for name in others
    }
    for kept, alias in groups.values():
        save(db, kept, "丁1", "丁2", "丁3", "丁4", "金")
        save(db, alias, "金")
        variant = ensure_variant(db._conn, alias, "Spare Motor")
        _sql(
            db,
            "INSERT INTO variant_history (variant_id, batch, action, source, new_zh_tw) "
            "VALUES (?, 'b', 'manual', 1, '備用')",
            variant,
        )
    db.revert_cleanup(batch)  # 被併掉的別名又放回來，原編號已被占用，拿到最大的編號
    owner = db._one("SELECT entry_id FROM history ORDER BY id DESC LIMIT 1")[0]
    assert owner == _id_of(db, NEW)
    before = _all_history(db)
    merged = _merge(db)
    assert _live(db, first) == ["甲2", "甲3", "甲4", "鐵", "鐵"]
    for kept, _alias in groups.values():
        assert _live(db, kept) == ["丁2", "丁3", "丁4", "金", "金"]
    assert db.revert_duplicate_cleanup(merged).complete
    assert _all_history(db) == before


def _all_history(db):
    # 其他原文的編號在復原時會重新配置，只比對所屬條目與內容
    return db._q("SELECT * FROM history ORDER BY id"), db._q(
        "SELECT v.entry_id, v.en_us, h.batch, h.action, h.new_zh_tw FROM entry_variant v "
        "JOIN variant_history h ON h.variant_id=v.id ORDER BY v.entry_id, h.id"
    )


def _alias_id(db):
    return db._one("SELECT id FROM entry WHERE key IN (?, ?)", (OLD, NEW))[0]


def _clean_only(db, report, keys):
    db.export_protected_report(VERSION, report)
    data = json.loads(report.read_text(encoding="utf-8"))
    for item in data["items"]:
        item["delete"] = item["key"] in keys
    report.write_text(json.dumps(data), encoding="utf-8")
    return db.apply_cleanup(report, db.preview_cleanup(report).token).batch_id


def test_kept_numbers_also_mark_a_lost_target(db, tmp_path):
    """編號都能沿用，但被還原的那一筆早已移出，它的編號又給了別的條目：備註寫明是原編號。"""
    entry_id = guide(db, "g/b.md#0", LICENSE)
    save(db, entry_id, "甲")
    db.revert(1)
    save(db, entry_id, "乙", "丙", "丁", "戊")
    assert _live(db, entry_id, "id") == [2, 3, 4, 5, 6]
    batch = clean(db, tmp_path / "r.json")
    save(db, guide(db, "other.md#0", "Else"), "占用")
    assert db._q("SELECT id FROM history") == [(1,)]
    db.revert_cleanup(batch)
    restored = _id_of(db, "g/b.md#0")
    assert _live(db, restored, "id") == [2, 3, 4, 5, 6]
    assert _live(db, restored, "note")[0] == "還原 #（原編號 1，記錄已移出）"


def test_old_records_without_revisions_keep_their_order(archived, tmp_path):
    """沒有修訂序號的舊紀錄：封存的主鍵和現行編號相同時，逐份列出也不互相影響。"""
    db = archived
    save(db, guide(db, "other.md#0", "Else"), "占用", "占用二")
    entry_id = guide(db, "g/b.md#0", LICENSE)
    save(db, entry_id, "甲", "乙", "丙")
    _sql(db, "UPDATE history SET at=?, prev_revision=NULL, new_revision=NULL", LATER)
    db.revert_cleanup(_clean_only(db, tmp_path / "r.json", {"g/b.md#0"}))
    restored = _id_of(db, "g/b.md#0")
    assert _live(db, restored, "id") == [3, 4, 5]
    assert db._q("SELECT archive_id FROM history_archive") == [(1,), (2,), (3,)]
    found = events(db, restored, merge_copies=False)
    assert [e.row_id for e in found if not e.archived_at] == [5, 4, 3]


@pytest.mark.parametrize("seed", range(12))
def test_random_operations_keep_the_newest_records(db, tmp_path, seed):
    """隨機交錯寫入、還原、清理、還原清理與合併：現行歷史一直依寫入先後，移出的是最舊的。"""
    rng, order, pending = random.Random(seed), {}, []

    def rows(entry_id):
        return _live(db, entry_id, "batch, id")

    def newest(batches):
        return sorted(batches, key=order.get)[-5:]

    def write(key, action):
        entry_id = _id_of(db, key)
        before = [batch for batch, _id in rows(entry_id)]
        action(entry_id)
        added = [batch for batch, _id in rows(entry_id) if batch not in order]
        for batch in added:
            order[batch] = len(order)
            at = f"2026-01-01 00:00:{len(order) // 4:02}"  # 每四筆同一秒
            _sql(db, "UPDATE history SET at=? WHERE batch=?", at, batch)
        assert [batch for batch, _id in rows(entry_id)] == newest(before + added)

    def undo(entry_id):
        if found := rows(entry_id):
            db.revert(found[-1][1])

    guide(db, "other.md#0", "Else")
    for number in range(40):
        keys = [key for (key,) in db._q("SELECT key FROM entry ORDER BY key")]
        aliases = [key for key in keys if key in (OLD, NEW)]
        step = rng.choice(("save", "save", "undo", "clean", "restore", "merge"))
        if step == "restore" and pending:
            batch, before = pending.pop()
            db.revert_cleanup(batch)
            for key, wanted in before.items():
                assert [b for b, _id in rows(_id_of(db, key))] == wanted
        elif step == "clean" and aliases and not pending:
            before = {key: [b for b, _id in rows(_id_of(db, key))] for key in aliases}
            batch = clean_listed(db, tmp_path / f"{number}.json")
            left = {key for (key,) in db._q("SELECT key FROM entry")}
            if gone := {k: v for k, v in before.items() if k not in left}:
                pending.append((batch, gone))
            text = f"占用{number}"  # 用掉剛釋出的編號
            write("other.md#0", lambda i, t=text: save(db, i, t))
        elif step == "merge" and len(aliases) == 2:
            for key in rng.sample(aliases, 2):
                write(key, lambda i: save(db, i, "鐵"))
            both = [b for key in aliases for b, _id in rows(_id_of(db, key))]
            _merge(db)
            (left,) = {k for (k,) in db._q("SELECT key FROM entry")} & {OLD, NEW}
            assert [b for b, _id in rows(_id_of(db, left))] == newest(both)
        elif step in ("save", "undo") and not pending:
            key = rng.choice((OLD, NEW))
            if key not in keys:
                guide(db, key, LICENSE)
            text = f"{number}"
            write(key, undo if step == "undo" else lambda i, t=text: save(db, i, t))
