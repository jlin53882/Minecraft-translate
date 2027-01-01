"""未審核的舊 AI 譯文與原文的數字或方向衝突時不沿用；可信譯文不受影響。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from translation_tool.core import lm_translator, lm_translator_db
from translation_tool.core.lang_merge_db import MergeDbFill
from translation_tool.core.lm_format_retry import build_quality_retry_batch
from translation_tool.core.lm_translator_shared_cache import cache_quality_issues
from translation_tool.translation_db import (
    KIND_FTB_QUEST_LANG,
    KIND_KUBEJS_LANG,
    KIND_LANG,
    DbSettings,
    ScanItem,
    TranslationDB,
    WriteBackItem,
)
from translation_tool.translation_db.resolver import TranslationResolver
from translation_tool.translation_db.schema import (
    SAME_TEXT_CHECKER,
    SRC_AI,
    SRC_AI_REPAIR,
    SRC_JAR_TW,
)

VERSION = "1.21.1"
SLOW, SLOW_WRONG, SLOW_RIGHT = "Slows nearby mobs", "加速附近的生物", "減慢附近的生物"


class Flow:
    """一次目錄翻譯：假的 AI、記憶體快取、真的資料庫。"""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.tmp, self.db_path = tmp_path, tmp_path / "mod.db"
        self.cache: dict[str, dict] = {}
        self.sent: list[str] = []
        self.answers: dict[str, str] = {}
        noop = lambda *a, **k: None
        monkeypatch.setattr(lm_translator, "validate_api_keys", noop)
        monkeypatch.setattr(lm_translator, "reload_translation_cache", noop)
        monkeypatch.setattr(lm_translator, "save_translation_cache", lambda *a, **k: 1)
        monkeypatch.setattr(lm_translator, "CHECKPOINT_FILE", str(tmp_path / "c.json"))
        monkeypatch.setattr(
            lm_translator, "get_cache_dict_ref", lambda t: self.cache.setdefault(t, {})
        )
        monkeypatch.setattr(lm_translator, "add_to_cache", self._cache_add)
        monkeypatch.setattr(lm_translator, "translate_batch_smart", self._ai)
        monkeypatch.setattr(
            lm_translator_db,
            "load_db_settings",
            lambda: DbSettings(path=str(self.db_path), version=VERSION),
        )

    def _cache_add(self, cache_type, key, src, dst, **_kw) -> bool:
        self.cache.setdefault(cache_type, {})[key] = {"src": src, "dst": dst}
        return True

    def _ai(self, batch, total=None):
        self.sent += [i["source_text"] for i in batch]
        return [
            {**i, "text": self.answers.get(i["source_text"], "一般譯文")} for i in batch
        ], "DONE"

    def seed(self, *rows, version: str = VERSION) -> None:
        """``(模組, 鍵值, 原文, 譯文, 來源)``。"""
        with_source = [
            ScanItem(KIND_LANG, mod, key, en, zh, source=source)
            for mod, key, en, zh, source in rows
        ]
        db = TranslationDB(self.db_path)
        db.ingest(version, with_source)
        db.close()

    def run(self, texts: dict[str, str]) -> dict[str, str]:
        lang = self.tmp / "in" / "assets" / "foo" / "lang" / "en_us.json"
        lang.parent.mkdir(parents=True, exist_ok=True)
        lang.write_text(json.dumps(texts), encoding="utf-8")
        self.sent.clear()
        out = self.tmp / "out"
        list(
            lm_translator.translate_directory_generator(str(self.tmp / "in"), str(out))
        )
        path = out / "assets" / "foo" / "lang" / "zh_tw.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def stored(self, key: str) -> str | None:
        db = TranslationDB(self.db_path)
        try:
            rows = {r[1]: r[4] for r in db.load_mod("foo") if r[3] == VERSION}
        finally:
            db.close()
        return rows.get(key)


@pytest.fixture
def flow(tmp_path, monkeypatch) -> Flow:
    built = Flow(tmp_path, monkeypatch)
    built.answers = {SLOW: SLOW_RIGHT, "Restores 8 hunger": "恢復 8 點飢餓值"}
    return built


def _review(flow: Flow, key: str) -> None:
    db = TranslationDB(flow.db_path)
    entry_id, zh = db._conn.execute(
        "SELECT e.id, f.zh_tw FROM entry e JOIN effective f ON f.entry_id=e.id "
        "WHERE e.key=?",
        (key,),
    ).fetchone()
    db.review_manual(entry_id, expected_zh_tw=zh, actor="測試", propagate=False)
    db.close()


@pytest.mark.parametrize("source", [SRC_AI, SRC_AI_REPAIR])
@pytest.mark.parametrize("version", [VERSION, "1.20.1"])
def test_conflicting_unreviewed_ai_translation_is_translated_again(
    flow, version, source
):
    flow.seed(("foo", "k.slow", SLOW, SLOW_WRONG, source), version=version)

    assert flow.run({"k.slow": SLOW})["k.slow"] == SLOW_RIGHT
    assert flow.sent == [SLOW]
    # 相同輸入重跑：用快取，不再送出
    assert flow.run({"k.slow": SLOW})["k.slow"] == SLOW_RIGHT
    assert flow.sent == []


@pytest.mark.parametrize("source", [SRC_AI, SRC_AI_REPAIR])
def test_retranslation_replaces_the_conflicting_one_and_keeps_its_history(flow, source):
    flow.seed(("foo", "k.slow", SLOW, SLOW_WRONG, source))

    flow.run({"k.slow": SLOW})

    assert flow.stored("k.slow") == SLOW_RIGHT
    flow.cache.clear()
    assert flow.run({"k.slow": SLOW})["k.slow"] == SLOW_RIGHT
    assert flow.sent == []  # 不必每次重送
    db = TranslationDB(flow.db_path)
    assert db._conn.execute(
        "SELECT action, old_zh_tw, new_zh_tw, source_id FROM history"
    ).fetchall() == [("ai_retranslate", SLOW_WRONG, SLOW_RIGHT, SRC_AI_REPAIR)]
    db.close()


def test_write_back_never_replaces_a_trusted_or_consistent_translation(tmp_path):
    db = TranslationDB(tmp_path / "t.db")
    kept = {
        "jar": (SLOW_WRONG, SRC_JAR_TW),
        "ai": ("讓附近的怪物變慢", SRC_AI),
        "still_wrong": (SLOW_WRONG, SRC_AI),
    }
    db.ingest(
        VERSION,
        [
            ScanItem(KIND_LANG, "foo", key, SLOW, zh, source=source)
            for key, (zh, source) in kept.items()
        ],
    )

    db.write_back(
        VERSION,
        [
            WriteBackItem(
                KIND_LANG,
                "foo",
                key,
                SLOW,
                "加快生物" if key == "still_wrong" else SLOW_RIGHT,
            )
            for key in kept
        ],
    )

    assert {row[1]: row[4] for row in db.load_mod("foo")} == {
        key: zh for key, (zh, _source) in kept.items()
    }
    assert db._conn.execute("SELECT COUNT(*) FROM history").fetchone() == (0,)
    db.close()


def _slow_db(path, source: int, version: str = VERSION) -> TranslationDB:
    db = TranslationDB(path)
    db.ingest(
        version, [ScanItem(KIND_LANG, "foo", "k", SLOW, SLOW_WRONG, source=source)]
    )
    return db


def _write(db: TranslationDB, *texts: str):
    return db.write_back(
        VERSION, [WriteBackItem(KIND_LANG, "foo", "k", SLOW, text) for text in texts]
    )


def _rows(db: TranslationDB) -> list[tuple]:
    return db._conn.execute(
        "SELECT source, zh_tw FROM translation ORDER BY entry_id, source"
    ).fetchall()


def test_repairing_an_ai_repair_does_not_add_another_source(tmp_path):
    db = _slow_db(tmp_path / "t.db", SRC_AI_REPAIR)

    assert _write(db, SLOW_RIGHT).written == 1

    assert _rows(db) == [(SRC_AI_REPAIR, SLOW_RIGHT)]
    db.close()


def test_the_same_entry_is_repaired_once_per_batch(tmp_path):
    db = _slow_db(tmp_path / "t.db", SRC_AI)

    stats = _write(db, SLOW_RIGHT, "讓附近的生物變慢", SLOW_RIGHT)

    assert (stats.written, stats.skipped) == (1, 2)
    assert _rows(db) == [(SRC_AI, SLOW_WRONG), (SRC_AI_REPAIR, SLOW_RIGHT)]
    assert db._conn.execute("SELECT COUNT(*) FROM history").fetchone() == (1,)
    db.close()


@pytest.mark.parametrize("second", [SLOW_RIGHT, "讓附近的生物變慢"])
def test_repairing_an_ai_repair_twice_in_one_batch_writes_once(tmp_path, second):
    db = _slow_db(tmp_path / "t.db", SRC_AI_REPAIR)

    stats = _write(db, SLOW_RIGHT, second)

    assert (stats.written, stats.skipped) == (1, 1)
    assert _rows(db) == [(SRC_AI_REPAIR, SLOW_RIGHT)]
    db.close()


def test_one_repair_per_batch_even_when_the_old_text_still_wins(tmp_path):
    db = _slow_db(tmp_path / "t.db", SRC_AI)
    db.set_priority((SRC_AI, SRC_AI_REPAIR, SRC_JAR_TW))

    assert _write(db, SLOW_RIGHT, "讓附近的生物變慢").written == 1
    assert _rows(db) == [(SRC_AI, SLOW_WRONG), (SRC_AI_REPAIR, SLOW_RIGHT)]
    db.close()


def test_a_skipped_duplicate_is_not_copied_to_other_versions(tmp_path):
    """原文只差大小寫算同一個條目；略過的第二筆也不能填進別的版本。"""
    db = TranslationDB(tmp_path / "t.db")
    db.ingest(VERSION, [ScanItem(KIND_LANG, "foo", "k", "Restores 8 hunger")])
    db.ingest("1.20.1", [ScanItem(KIND_LANG, "foo", "k", "Restores 8 Hunger")])

    def write(en, zh):
        return WriteBackItem(KIND_LANG, "foo", "k", en, zh)

    db.write_back(VERSION, [write("Restores 8 hunger", "恢復 4 點飢餓值")])
    stats = db.write_back(
        VERSION,
        [
            write("Restores 8 hunger", "恢復 8 點飢餓值"),
            write("Restores 8 Hunger", "恢復 8 點生命值"),
        ],
    )

    assert (stats.written, stats.skipped, stats.filled_other) == (1, 1, 0)
    db.close()


@pytest.mark.parametrize("change", ["rewritten", "removed"])
def test_a_cached_old_text_is_not_trusted_after_its_row_changed(tmp_path, change):
    """查詢器還留著舊錯譯時，別人改好並審核、或還原移除了那一列，舊的仍不可信。"""
    db = _slow_db(tmp_path / "t.db", SRC_AI_REPAIR)
    resolver = TranslationResolver(db, VERSION)

    def conflicts():
        hit = resolver.lookup(KIND_LANG, "foo", "k", SLOW)
        assert hit is not None and hit.zh_tw == SLOW_WRONG
        return resolver.untrusted_conflicts(KIND_LANG, "foo", "k", SLOW, hit)

    assert conflicts()
    other = TranslationDB(tmp_path / "t.db")
    _write(other, SLOW_RIGHT)
    with other._tx() as conn:
        conn.execute(
            "UPDATE translation SET review_status='reviewed'"
            if change == "rewritten"
            else "DELETE FROM translation"
        )
    other.close()

    assert conflicts()
    db.close()


@pytest.mark.parametrize("written_as", [SRC_AI, SRC_AI_REPAIR])
def test_conflicting_text_is_not_copied_whatever_ai_source_writes_it(
    tmp_path, written_as
):
    db = TranslationDB(tmp_path / "t.db")
    db.ingest("1.20.1", [ScanItem(KIND_LANG, "foo", "k", SLOW)])

    for text, filled in (("加快生物", 0), (SLOW_RIGHT, 1)):
        item = WriteBackItem(KIND_LANG, "foo", "k", SLOW, text)
        assert db.write_back(VERSION, [item], source=written_as).filled_other == filled
    db.close()


def test_a_repair_hidden_by_the_source_order_is_not_written_again(tmp_path):
    db = _slow_db(tmp_path / "t.db", SRC_AI)
    db.set_priority((SRC_AI, SRC_AI_REPAIR, SRC_JAR_TW))

    assert [_write(db, SLOW_RIGHT).written for _ in range(4)] == [1, 0, 0, 0]
    assert db._conn.execute("SELECT COUNT(*) FROM history").fetchone() == (1,)
    db.close()


@pytest.mark.parametrize("source", [None, SRC_AI, SRC_AI_REPAIR])
def test_conflicting_result_is_not_copied_to_other_versions(tmp_path, source):
    path = tmp_path / "t.db"
    db = TranslationDB(path) if source is None else _slow_db(path, source)
    db.ingest("1.20.1", [ScanItem(KIND_LANG, "foo", "k", SLOW)])

    assert _write(db, "加快生物").filled_other == 0
    assert _write(db, SLOW_RIGHT).filled_other == 1
    db.close()


def test_consistent_unreviewed_ai_translation_is_still_reused(flow):
    flow.seed(("foo", "k.slow", SLOW, SLOW_RIGHT, SRC_AI))

    assert flow.run({"k.slow": SLOW})["k.slow"] == SLOW_RIGHT
    assert flow.sent == []


@pytest.mark.parametrize("trusted", ["jar", "manual", "reviewed_ai"])
def test_trusted_translation_is_kept_even_when_the_check_disagrees(flow, trusted):
    source = SRC_JAR_TW if trusted == "jar" else SRC_AI
    flow.seed(("foo", "k.slow", SLOW, SLOW_WRONG, source))
    if trusted == "manual":
        db = TranslationDB(flow.db_path)
        entry_id = db._conn.execute("SELECT id FROM entry").fetchone()[0]
        db.save_manual(entry_id, SLOW_WRONG, actor="測試", propagate=False)
        db.close()
    elif trusted == "reviewed_ai":
        _review(flow, "k.slow")

    assert flow.run({"k.slow": SLOW})["k.slow"] == SLOW_WRONG
    assert flow.sent == []


def test_other_uses_and_modules_do_not_share_an_old_ai_translation(flow):
    flow.answers |= {"Lead": "領先"}
    flow.seed(
        ("foo", "item.foo.lead", "Lead", "鉛", SRC_AI),
        ("bar", "gui.score.lead", "Lead", "拴繩", SRC_AI),
    )

    out = flow.run({"item.foo.lead": "Lead", "gui.score.lead": "Lead"})

    assert out == {"item.foo.lead": "鉛", "gui.score.lead": "領先"}
    assert flow.sent == ["Lead"]


@pytest.mark.parametrize("version", [VERSION, "1.20.1"])
def test_changed_quantity_does_not_bring_back_the_old_number(flow, version):
    old = ("Restores 4 hunger", "恢復 4 點飢餓值")
    flow.seed(("foo", "k.food", *old, SRC_AI), version=version)
    flow.cache["lang"] = {"k.food": {"src": old[0], "dst": old[1]}}

    assert flow.run({"k.food": "Restores 8 hunger"})["k.food"] == "恢復 8 點飢餓值"
    assert flow.sent == ["Restores 8 hunger"]
    assert flow.run({"k.food": "Restores 8 hunger"})["k.food"] == "恢復 8 點飢餓值"
    assert flow.sent == []


def test_translation_without_a_stored_original_is_not_reused(flow):
    flow.seed(("foo", "k.slow", "", SLOW_WRONG, SRC_AI))

    assert flow.run({"k.slow": SLOW})["k.slow"] == SLOW_RIGHT


def test_conflicting_cache_entry_is_translated_again_once(flow):
    flow.seed(("foo", "k.other", "Other text", "其他文字", SRC_AI))
    flow.cache["lang"] = {"k.slow": {"src": SLOW, "dst": SLOW_WRONG}}

    assert flow.run({"k.slow": SLOW})["k.slow"] == SLOW_RIGHT
    assert flow.cache["lang"]["k.slow"]["dst"] == SLOW_RIGHT


def test_persistently_wrong_reply_is_not_cached_or_stored(flow):
    flow.answers = {SLOW: SLOW_WRONG, "Good text": "正常文字"}
    flow.seed(("foo", "k.other", "Other text", "其他文字", SRC_AI))

    out = flow.run({"k.slow": SLOW, "k.good": "Good text"})

    assert out["k.slow"] == SLOW  # 保留原文
    assert out["k.good"] == "正常文字"  # 同一批的其他項目不受影響
    assert "k.slow" not in flow.cache["lang"]
    assert flow.stored("k.slow") is None
    assert flow.stored("k.good") == "正常文字"


def test_only_the_conflicting_item_is_resent_with_its_reason():
    sources = [
        {"path": "a", "cache_type": "lang", "text": t, "source_text": t}
        for t in ("Restores 8 hunger", "Good text")
    ]
    replies = [{**sources[0], "text": "恢復 4 點"}, {**sources[1], "text": "正常文字"}]

    retry = build_quality_retry_batch(
        sources, replies, ["1", "2"], retry_same_as_source=True
    )

    assert retry.item_ids == ("1",)
    assert "數字不同" in json.dumps(retry.payload, ensure_ascii=False)


def test_language_merge_leaves_the_conflicting_translation_untranslated(flow):
    flow.seed(
        ("foo", "k.slow", SLOW, SLOW_WRONG, SRC_AI),
        ("foo", "k.jar", "Slows you down", "加速你", SRC_JAR_TW),
    )
    fill = MergeDbFill(TranslationDB(flow.db_path), VERSION, True)
    try:
        lookup = fill.merge_lookup("foo")
        assert lookup("k.slow", SLOW) is None
        assert lookup("k.jar", "Slows you down") == "加速你"
        assert fill.rejected_quality == 1
        assert "方向相反" in fill.rejected_quality_samples[0]
    finally:
        fill.close()


def test_variant_translation_follows_the_same_rule(flow):
    flow.seed(("foo", "k.slow", "Slows nearby animals", "減慢附近的動物", SRC_AI))
    flow.answers = {SLOW: SLOW_RIGHT}
    flow.run({"k.slow": SLOW})  # 原文已變動：另存為其他原文的譯文
    db = TranslationDB(flow.db_path)
    db._conn.execute("UPDATE variant_translation SET zh_tw=?", (SLOW_WRONG,))
    db._conn.commit()
    db.close()
    flow.cache.clear()

    assert flow.run({"k.slow": SLOW})["k.slow"] == SLOW_RIGHT
    assert flow.sent == [SLOW]

    db = TranslationDB(flow.db_path)
    db._conn.execute("UPDATE variant_translation SET review_status='reviewed'")
    db._conn.commit()
    db.close()
    flow.cache.clear()
    assert flow.run({"k.slow": SLOW})["k.slow"] == SLOW_WRONG


@pytest.mark.parametrize("reviewed", ["main", "variant"])
def test_review_state_is_not_shared_between_originals_with_the_same_text(
    flow, reviewed
):
    """主原文與其他原文的中文相同時，各看自己的審核狀態。"""
    old, new = "Restores 4 hunger", "Restores 8 hunger"
    wrong_source = new if reviewed == "main" else old
    text = "恢復 4 點飢餓值" if reviewed == "main" else "恢復 8 點飢餓值"
    flow.answers = {old: "恢復 4 點飢餓值", new: "恢復 8 點飢餓值"}
    flow.seed(("foo", "k.food", old, "恢復 4 點飢餓值", SRC_AI))
    flow.run({"k.food": new})  # 另存為其他原文的譯文
    db = TranslationDB(flow.db_path)
    main_state = "reviewed" if reviewed == "main" else "unreviewed"
    variant_state = "reviewed" if reviewed == "variant" else "unreviewed"
    for table, state in (
        ("translation", main_state),
        ("effective", main_state),
        ("variant_translation", variant_state),
    ):
        db._conn.execute(f"UPDATE {table} SET zh_tw=?, review_status=?", (text, state))
    db._conn.commit()
    resolver = TranslationResolver(db, VERSION, cross_version=True)
    for original in (old, new):
        ident = (KIND_LANG, "foo", "k.food", original)
        hit = resolver.lookup(*ident)
        assert hit.zh_tw == text
        conflicts = resolver.untrusted_conflicts(*ident, hit)
        assert bool(conflicts) == (original == wrong_source)
    db.close()


@pytest.mark.parametrize("flag", ["_reviewed_exact", "_official_exact"])
def test_whole_sentence_from_a_trusted_source_is_not_rejected(flag):
    item = {"path": "k", "cache_type": "lang", "source_text": SLOW, "text": SLOW_WRONG}

    assert cache_quality_issues(item, SLOW_WRONG)
    assert cache_quality_issues({**item, flag: True}, SLOW_WRONG) == []


@pytest.mark.parametrize("trusted", ["", "ai_repair", "reviewed_ai", "jar"])
def test_cross_version_copy_follows_the_same_rule(flow, trusted):
    """未審核且衝突的譯文不複製到新版本，預覽、候選與實際一致；已審核的照常複製且之後仍可信。"""
    source = {"jar": SRC_JAR_TW, "ai_repair": SRC_AI_REPAIR}.get(trusted, SRC_AI)
    trusted = "" if trusted == "ai_repair" else trusted
    flow.seed(("foo", "k.slow", SLOW, SLOW_WRONG, source), version="1.20.1")
    flow.seed(("foo", "k.good", "Good", "良好", SRC_AI), version="1.20.1")
    if trusted == "reviewed_ai":
        _review(flow, "k.slow")
    flow.seed(
        ("foo", "k.slow", SLOW, "", SRC_AI), ("foo", "k.good", "Good", "", SRC_AI)
    )
    db = TranslationDB(flow.db_path)
    try:
        expected = 2 if trusted else 1
        assert db.count_reusable(VERSION) == expected
        picked = db.untranslated_entries(VERSION, exclude_reusable=True)
        assert [row[3] for row in picked] == ([] if trusted else ["k.slow"])
        assert db.reuse_from_other_versions(VERSION) == expected
        assert db.untranslated_entries(VERSION) == picked
        assert db.count_untranslated(VERSION) == 2 - expected
        rows = db._q(
            "SELECT e.key, f.zh_tw, f.review_status FROM entry e "
            "JOIN effective f ON f.entry_id=e.id WHERE e.mc_version=?",
            (VERSION,),
        )
        stored = {key: (text, state) for key, text, state in rows}
        assert stored["k.good"] == ("良好", None)
        if trusted:
            assert stored["k.slow"] == (SLOW_WRONG, None)
            ident = (KIND_LANG, "foo", "k.slow", SLOW)
            resolver = TranslationResolver(db, VERSION, cross_version=True)
            assert not resolver.untrusted_conflicts(*ident, resolver.lookup(*ident))
    finally:
        db.close()


def test_reused_reviewed_sentence_stays_trusted_after_it_is_stored(flow):
    """沿用同模組已審核整句的條目沒有審核標記；依據還在時，合併仍採用它。"""
    flow.seed(
        ("foo", "k.checked", SLOW, SLOW_WRONG, SRC_AI),
        ("foo", "k.copy", SLOW, SLOW_WRONG, SRC_AI),
        ("bar", "k.other", SLOW, SLOW_WRONG, SRC_AI),
    )
    _review(flow, "k.checked")
    fill = MergeDbFill(TranslationDB(flow.db_path), VERSION, True)
    try:
        assert fill.merge_lookup("foo")("k.copy", SLOW) == SLOW_WRONG
        assert fill.merge_lookup("bar")("k.other", SLOW) is None  # 別的模組不算依據
    finally:
        fill.close()


@pytest.mark.parametrize("kind", [KIND_KUBEJS_LANG, KIND_FTB_QUEST_LANG])
@pytest.mark.parametrize("reviewed_kind", ["same", KIND_LANG])
def test_reviewed_basis_ignores_the_pack_part_of_the_module_id(
    flow, kind, reviewed_kind
):
    """KubeJS／FTB 的依據可以在別的整合包，或在 ``@`` 前面那個模組的 lang。"""
    basis = (kind, "foo@PackA@abc", "1.20.1")
    if reviewed_kind == KIND_LANG:
        basis = (KIND_LANG, "foo", VERSION)
    target = (kind, "foo@PackB@xyz", VERSION)
    db = TranslationDB(flow.db_path)
    try:
        for (item_kind, mod_id, version), text in ((basis, SLOW_WRONG), (target, "")):
            item = ScanItem(item_kind, mod_id, "k.slow", SLOW, text, source=SRC_AI)
            db.ingest(version, [item])
        assert not db.has_reviewed_twin(target[1], SLOW, SLOW_WRONG)
        entry_id = db._one("SELECT id FROM entry WHERE mod_id=?", (basis[1],))[0]
        db.review_manual(
            entry_id, expected_zh_tw=SLOW_WRONG, actor="測試", propagate=False
        )
        assert db.has_reviewed_twin(target[1], SLOW, SLOW_WRONG)
        assert not db.has_reviewed_twin("bar@PackB@xyz", SLOW, SLOW_WRONG)
        if reviewed_kind == "same":
            assert db.count_reusable(VERSION) == 1
            assert db.untranslated_entries(VERSION, exclude_reusable=True) == []
            assert db.reuse_from_other_versions(VERSION) == 1
            ident = (kind, target[1], "k.slow", SLOW)
            resolver = TranslationResolver(db, VERSION, cross_version=True)
            assert not resolver.untrusted_conflicts(*ident, resolver.lookup(*ident))
    finally:
        db.close()


def test_reviewed_unified_translation_is_still_copied_between_versions(flow):
    """「同文統一」寫入、保留審核的 AI 譯文是使用者的決定，跨版本照常沿用並保留標記。"""
    flow.seed(("foo", "k", SLOW, SLOW_WRONG, SRC_AI), version="1.20.1")
    db = TranslationDB(flow.db_path)
    try:
        with db._tx() as conn:
            for table in ("translation", "effective"):
                conn.execute(
                    f"UPDATE {table} SET checker=?, review_status='reviewed'",
                    (SAME_TEXT_CHECKER,),
                )
        db.ingest(VERSION, [ScanItem(KIND_LANG, "foo", "k", SLOW, "", source=SRC_AI)])
        assert db.count_reusable(VERSION) == 1
        assert db.reuse_from_other_versions(VERSION) == 1
        assert db._q(
            "SELECT f.zh_tw, f.checker, f.review_status FROM effective f "
            "JOIN entry e ON e.id=f.entry_id WHERE e.mc_version=?",
            (VERSION,),
        ) == [(SLOW_WRONG, SAME_TEXT_CHECKER, "reviewed")]
    finally:
        db.close()
