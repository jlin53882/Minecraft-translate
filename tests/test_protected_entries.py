"""禁止改寫的清單：任何寫入入口都不能改到清單內的條目（清單檔與資料庫內清單都一樣）。"""

from __future__ import annotations

import pytest

from tests.entry_protection_support import protect as protect_in_database
from translation_tool.translation_db import (
    KIND_LANG,
    ScanItem,
    TranslationDB,
    WriteBackItem,
)
from translation_tool.translation_db.protected_entries import (
    PROTECTED_LIST_NAME,
    ProtectedEntryError,
)
from translation_tool.translation_db.same_text_review import SameTextApplyItem
from translation_tool.translation_db.schema import (
    SRC_AI,
    SRC_AI_REPAIR,
    SRC_JAR_TW,
    SRC_MANUAL,
)

VERSION = "1.21.1"


def _scan(db, texts, en="Iron Gear"):
    db.ingest(
        VERSION, [ScanItem(KIND_LANG, "foo", k, en, t, "", None) for k, t in texts]
    )


def _rows(db):
    return {r.key: r for r in db.list_entries(VERSION, limit=None)[0]}


def _state(db):
    """清單條目相關資料表的完整內容。"""
    return [
        db._q(f"SELECT * FROM {table} ORDER BY id")
        for table in (
            "entry",
            "translation",
            "history",
            "entry_variant",
            "variant_translation",
        )
    ]


def _list_entries(path, mode, *ids):
    """依 ``mode`` 把條目放進清單檔或資料庫內清單。"""
    if mode == "database":
        assert protect_in_database(path, ids) == 0
    else:
        path.with_name(PROTECTED_LIST_NAME).write_text(
            "# 清單\n" + "".join(f"{i}  # 條目\n\n" for i in ids), encoding="utf-8"
        )


@pytest.fixture(params=["file", "database"])
def mode(request):
    return request.param


@pytest.fixture
def db(tmp_path, mode):
    """兩筆同文條目：``a`` 受保護，``b`` 沒有。"""
    path = tmp_path / "guard.db"
    first = TranslationDB(path)
    _scan(first, [("a", "鐵齒輪"), ("b", "鐵輪")])
    protected = _rows(first)["a"].id
    first.review_manual(_rows(first)["b"].id, expected_zh_tw="鐵輪", propagate=False)
    first.close()
    _list_entries(path, mode, protected)
    database = TranslationDB(path)
    yield database
    database.close()


def _same_text(db):
    (group,) = db.list_same_text_groups(VERSION)
    candidate = group.candidate("鐵輪")
    items = [SameTextApplyItem.from_member(m, candidate) for m in group.targets("鐵輪")]
    return db.apply_same_text_canonical(items, actor="測試")


@pytest.mark.parametrize(
    "write",
    [
        lambda db, i: db.save_manual(i, "錯", propagate=False),
        lambda db, i: db.review_manual(i, expected_zh_tw="鐵齒輪", propagate=False),
        lambda db, i: _scan(db, [("b", "新的"), ("a", "新的")], en="Gear"),
        lambda db, i: db.write_back(
            VERSION,
            [WriteBackItem(KIND_LANG, "foo", k, "Iron Gear", "機翻") for k in "ba"],
        ),
        lambda db, i: _same_text(db),
    ],
    ids=["save", "review", "scan", "write_back", "same_text"],
)
def test_no_entry_point_changes_a_protected_entry(db, write):
    before = _state(db)

    with pytest.raises(ProtectedEntryError, match=str(_rows(db)["a"].id)):
        write(db, _rows(db)["a"].id)

    assert _state(db) == before
    assert not db._conn.in_transaction


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE entry SET mc_version='26.1' WHERE id=?",
        "DELETE FROM entry WHERE id=?",
        "DELETE FROM translation WHERE entry_id=?",
        "UPDATE OR IGNORE translation SET review_status='reviewed' WHERE entry_id=?",
    ],
)
def test_moving_or_deleting_is_blocked_inside_the_write_transaction(db, sql):
    before = _state(db)
    with pytest.raises(ProtectedEntryError), db._tx() as conn:
        conn.execute(sql, (_rows(db)["a"].id,))
    assert _state(db) == before


@pytest.fixture
def unlisted(tmp_path, mode):
    """先準備資料、還沒有清單；呼叫回傳的函式後把 ``a`` 放進清單並重新開啟。"""
    path = tmp_path / "guard.db"
    opened = [TranslationDB(path)]
    _scan(opened[0], [("a", "鐵齒輪"), ("b", "鐵輪")])
    protected = _rows(opened[0])["a"].id

    def protect(**kwargs):
        opened[-1].close()
        _list_entries(path, mode, protected)
        opened.append(TranslationDB(path, **kwargs))
        return opened[-1]

    yield opened[0], protect
    opened[-1].close()


def _add_original(conn, vid, entry_id, translations=()):
    conn.execute(
        "INSERT INTO entry_variant (id, entry_id, en_us) VALUES (?,?,'Cog')",
        (vid, entry_id),
    )
    for source, text in translations:
        conn.execute(
            "INSERT INTO variant_translation (variant_id, source, zh_tw) "
            "VALUES (?,?,?)",
            (vid, source, text),
        )


@pytest.mark.parametrize("translations", [(), [(SRC_AI, "齒輪")]])
def test_other_originals_of_a_protected_entry_cannot_be_deleted(unlisted, translations):
    plain, protect = unlisted
    protected, other = (_rows(plain)[key].id for key in "ab")
    with plain._tx() as conn:
        _add_original(conn, 1, protected, translations)
        _add_original(conn, 2, other, translations)
    guarded = protect()

    with pytest.raises(ProtectedEntryError), guarded._tx() as conn:
        conn.execute("DELETE FROM entry_variant WHERE id=1")
    with guarded._tx() as conn:
        conn.execute("DELETE FROM entry_variant WHERE id=2")
    assert guarded._q("SELECT id FROM entry_variant") == [(1,)]


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE translation SET zh_cn='铁齿轮' WHERE entry_id={a}",
        "UPDATE translation SET entry_id={a}, source=5 WHERE entry_id={b}",
        "UPDATE OR REPLACE translation SET entry_id={a}, "
        + "source=(SELECT source FROM translation WHERE entry_id={a}) "
        + "WHERE entry_id={b}",
        "UPDATE entry_variant SET entry_id={a} WHERE entry_id={b}",
        "UPDATE variant_translation SET variant_id=1 WHERE variant_id=2",
    ],
)
def test_replacing_or_moving_rows_cannot_reach_a_protected_entry(unlisted, sql):
    plain, protect = unlisted
    a, b = (_rows(plain)[key].id for key in "ab")
    with plain._tx() as conn:
        _add_original(conn, 1, a)
        _add_original(conn, 2, b, [(SRC_AI, "齒輪")])
        conn.execute("UPDATE entry_variant SET en_us='Wheel' WHERE id=2")
    guarded = protect()
    before = _state(guarded)

    with (
        pytest.raises(ProtectedEntryError, match=f"條目 {a} "),
        guarded._tx() as conn,
    ):
        conn.execute("UPDATE translation SET zh_tw='輪' WHERE entry_id=?", (b,))
        conn.execute(sql.format(a=a, b=b))
    assert _state(guarded) == before


def test_replacing_an_untranslated_protected_entry_is_refused(unlisted):
    plain, protect = unlisted
    a = _rows(plain)["a"].id
    with plain._tx() as conn:
        conn.execute("DELETE FROM translation WHERE entry_id=?", (a,))
        plain._refresh(conn, [a])
    guarded = protect()
    before = _state(guarded)

    with pytest.raises(ProtectedEntryError), guarded._tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO entry (id, kind, mc_version, mod_id, key, en_us) "
            "SELECT id, kind, '26.1', mod_id, key, 'Cog' FROM entry WHERE id=?",
            (a,),
        )
    assert _state(guarded) == before


def test_scan_cannot_register_another_original_for_a_protected_entry(db):
    before = _state(db)
    with pytest.raises(ProtectedEntryError):
        _scan(db, [("b", ""), ("a", "")], en="Draw Layer")
    assert _state(db) == before
    assert not db._q("SELECT 1 FROM entry_variant")


@pytest.mark.parametrize("on_other_original", [False, True])
def test_priority_change_cannot_swap_the_protected_translation(
    unlisted, on_other_original
):
    plain, protect = unlisted
    first, second = (SRC_JAR_TW, SRC_AI), (SRC_AI, SRC_JAR_TW)
    plain.set_priority(first)
    protected = _rows(plain)["a"].id
    texts = [(SRC_JAR_TW, "甲"), (SRC_AI, "乙")]
    with plain._tx() as conn:
        if on_other_original:
            _add_original(conn, 1, protected, texts)
        else:
            conn.execute("DELETE FROM translation WHERE entry_id=?", (protected,))
            conn.executemany(
                "INSERT INTO translation (entry_id, source, zh_tw) VALUES (?,?,?)",
                [(protected, *text) for text in texts],
            )
            plain._refresh(conn, [protected])
    guarded = protect(priority=first)
    before = guarded._q("SELECT * FROM effective ORDER BY entry_id")

    with pytest.raises(ProtectedEntryError, match=f"條目 {protected} "):
        guarded.set_priority(second)
    assert guarded.priority == first
    assert guarded._q("SELECT * FROM effective ORDER BY entry_id") == before
    guarded.set_priority((*first, SRC_MANUAL))  # 不影響清單條目的改變照常套用

    with pytest.raises(ProtectedEntryError, match=f"條目 {protected} "):
        guarded.set_priority(second)
    TranslationDB(guarded.path, priority=second).close()  # 開啟不會改變優先序
    assert guarded._q("SELECT value FROM meta WHERE key='priority'") == [
        (",".join(map(str, (*first, SRC_MANUAL))),)
    ]


@pytest.mark.parametrize("stored", [SRC_AI, SRC_AI_REPAIR])
def test_write_back_skips_a_conflicting_protected_translation(tmp_path, mode, stored):
    """重翻結果不換掉清單條目，也不讓同一批的其他條目寫不進去。"""
    path = tmp_path / "conflict.db"
    wrong, source = "加速附近的生物", "Slows nearby mobs"
    db = TranslationDB(path)
    db.ingest(VERSION, [ScanItem(KIND_LANG, "m", "k", source, wrong, source=stored)])
    entry_id = db._conn.execute("SELECT id FROM entry").fetchone()[0]
    db.close()
    _list_entries(path, mode, entry_id)
    db = TranslationDB(path)

    db.write_back(
        VERSION,
        [
            WriteBackItem(KIND_LANG, "m", "k", source, "減慢附近的生物"),
            WriteBackItem(KIND_LANG, "m", "other", "Iron Gear", "鐵齒輪"),
        ],
    )

    assert {row[1]: row[4] for row in db.load_mod("m")} == {
        "k": wrong,
        "other": "鐵齒輪",
    }
    db.close()


def test_other_entries_and_identical_rescans_still_work(db):
    _scan(db, [("a", "鐵齒輪"), ("b", "鐵輪"), ("c", "鐵齒輪")])
    db.save_manual(_rows(db)["b"].id, "鐵製齒輪", propagate=False)

    assert _rows(db)["b"].zh_tw == "鐵製齒輪"
    assert "c" in _rows(db)


@pytest.mark.parametrize("mode", ["file"], indirect=True)
def test_database_file_keeps_no_trace_of_the_list(db, tmp_path):
    db.close()
    (tmp_path / PROTECTED_LIST_NAME).unlink()
    reopened = TranslationDB(tmp_path / "guard.db")
    try:
        assert not reopened._q(
            "SELECT 1 FROM sqlite_schema WHERE name GLOB 'protected_*'"
        )
        reopened.save_manual(_rows(reopened)["a"].id, "改寫", propagate=False)
        assert _rows(reopened)["a"].zh_tw == "改寫"
    finally:
        reopened.close()


@pytest.mark.parametrize("mode", ["file"], indirect=True)
def test_unreadable_line_refuses_to_open_for_writing(db, tmp_path):
    db.close()
    (tmp_path / PROTECTED_LIST_NAME).write_text("12\nabc\n", encoding="utf-8")
    with pytest.raises(ValueError, match="第 2 行"):
        TranslationDB(tmp_path / "guard.db")
    TranslationDB(tmp_path / "guard.db", readonly=True).close()


def test_duplicate_merge_cannot_fill_in_a_protected_simplified_translation(
    tmp_path, mode
):
    path = tmp_path / "merge.db"
    keys = ("lang/bestiary/a.txt#0", "lang/bestiary/_en_us/a.txt#0")
    plain = TranslationDB(path)
    with plain._tx() as conn:
        for entry_id, key in enumerate(keys, 1):
            conn.execute(
                "INSERT INTO entry (id, kind, mc_version, mod_id, key, en_us) "
                "VALUES (?,'guide',?,'bestiary',?,'Dragon blood')",
                (entry_id, VERSION, key),
            )
        conn.executemany(
            "INSERT INTO translation (entry_id, source, zh_tw, zh_cn) VALUES (?,?,?,?)",
            [(1, SRC_MANUAL, "龍血", ""), (1, SRC_AI, "", ""), (2, SRC_AI, "", "龙血")],
        )
        plain._refresh(conn, [1, 2])
    plain.close()
    _list_entries(path, mode, 1)

    guarded = TranslationDB(path)
    try:
        before = _state(guarded)
        preview = guarded.preview_duplicate_cleanup(VERSION)
        assert preview.group_count == 1
        with pytest.raises(ProtectedEntryError, match="條目 1 "):
            guarded.apply_duplicate_cleanup(VERSION, preview.token)
        assert _state(guarded) == before
    finally:
        guarded.close()
