"""overlay 部分輸出：有問題的目標檔整組略過，其餘照常驗證並另存到 ``-partial``。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import ftb_snbt_lib as snbt
import pytest

from app.views.kubejs_ftb_pipeline_view import _partial_output_lines
from translation_tool.translation_db.pack_output import (
    OUTPUT_OWNERSHIP_MARKER,
    PackOutputError,
    export_pack_overlay,
)
from translation_tool.translation_db.pack_pipeline import (
    PackPipelineOptions,
    run_pack_pipeline,
)
from translation_tool.translation_db.pack_sources import scan_pack_sources
from translation_tool.translation_db.repository import TranslationDB, WriteBackItem
from translation_tool.utils.cancellation import TaskCancelled, cancel_scope

VERSION = "1.21.1"
_COMPONENT = (
    # 重複的鍵無法確定遊戲採用哪一個，所以這個元件維持原文
    '{\\"text\\": \\"Hidden\\", \\"text\\": \\"Click here\\", \\"clickEvent\\": '
    '{\\"action\\": \\"change_page\\", \\"value\\": \\"1A\\"}}'
)


@pytest.fixture
def pack(tmp_path: Path) -> Path:
    root = tmp_path / "pack"
    for name, text in (("good", "Good tip"), ("bad", "Bad tip")):
        script = root / f"kubejs/client_scripts/{name}.js"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(
            "ItemEvents.tooltip(event => {\n"
            f"  event.add('demo:{name}', Text.of('{text}'));\n"
            "});\n",
            encoding="utf-8",
        )
    chapters = root / "config/ftbquests/quests/chapters"
    chapters.mkdir(parents=True)
    (chapters / "one.snbt").write_text('{id:"one",title:"Quest one"}', encoding="utf-8")
    return root


@pytest.fixture
def db(tmp_path: Path):
    database = TranslationDB(tmp_path / "translation.db")
    yield database
    database.close()


def _translate_all(db: TranslationDB, pack: Path) -> None:
    db.ingest(VERSION, scan_pack_sources(pack, VERSION).items)
    for (entry_id,) in db._conn.execute("SELECT id FROM entry").fetchall():
        db.save_manual(entry_id, f"譯文{entry_id}", propagate=False)


def _files(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    }


def _only_group(report) -> dict:
    assert len(report.skipped_groups) == 1
    return report.skipped_groups[0].as_dict()


def test_default_mode_still_rejects_everything(pack, db, tmp_path):
    _translate_all(db, pack)
    (pack / "kubejs/client_scripts/bad.js").unlink()
    with pytest.raises(PackOutputError):
        export_pack_overlay(db, pack, VERSION, tmp_path / "out")
    assert not (tmp_path / "out").exists()
    assert not (tmp_path / "out-partial").exists()


@pytest.mark.parametrize(
    ("damage", "category"),
    [
        (lambda path: path.unlink(), "source_missing"),
        (
            lambda path: path.write_text("// changed", encoding="utf-8"),
            "source_changed",
        ),
    ],
)
def test_partial_skips_only_the_broken_target(pack, db, tmp_path, damage, category):
    _translate_all(db, pack)
    complete = export_pack_overlay(
        db, pack, VERSION, tmp_path / "out", allow_partial=True
    )
    assert complete.status == "complete"
    before = _files(tmp_path / "out")

    damage(pack / "kubejs/client_scripts/bad.js")
    report = export_pack_overlay(
        db, pack, VERSION, tmp_path / "out", allow_partial=True
    )

    partial = tmp_path / "out-partial"
    assert report.status == "partial"
    assert report.output_root == str(partial)
    group = _only_group(report)
    assert group["category"] == category
    assert group["target"] == "kubejs/client_scripts/bad.js"
    assert group["entries"] == 1
    assert group["next_step"]
    files = _files(partial)
    assert "kubejs/client_scripts/good.js" in files
    assert "config/ftbquests/quests/chapters/one.snbt" in files
    assert "kubejs/client_scripts/bad.js" not in files
    # 上一份完整輸出不受影響，部分輸出的標記檔寫明狀態與原因
    assert _files(tmp_path / "out") == before
    marker = json.loads(
        (partial / ".minecraft-translate-overlay.json").read_text(encoding="utf-8")
    )
    assert marker["status"] == "partial"
    assert marker["skipped_groups"][0]["category"] == category


def test_sources_sharing_one_target_are_skipped_together(pack, db, tmp_path):
    lang = pack / "config/ftbquests/quests/lang/en_us"
    lang.mkdir(parents=True)
    (lang / "a.snbt").write_text('{quest.A1.title:"Alpha title"}', encoding="utf-8")
    (lang / "b.snbt").write_text('{quest.B1.title:"Beta title"}', encoding="utf-8")
    _translate_all(db, pack)
    from translation_tool.translation_db.pack_output import overlay_target_path

    targets = {
        overlay_target_path("ftb_quest_lang", f"lang/en_us/{name}.snbt")
        for name in ("a", "b")
    }
    (lang / "b.snbt").unlink()
    report = export_pack_overlay(
        db, pack, VERSION, tmp_path / "out", allow_partial=True
    )
    skipped = {group.target for group in report.skipped_groups}
    assert skipped <= targets
    assert skipped
    published = _files(tmp_path / "out-partial")
    assert not skipped & published
    assert (targets - skipped) <= published


def test_text_already_written_by_another_file_is_counted_as_superseded(
    pack, db, tmp_path
):
    quests = pack / "config/ftbquests/quests/lang"
    (quests / "en_us/chapters").mkdir(parents=True)
    split = quests / "en_us/chapters/a.snbt"
    split.write_text('{quest.A1.title:"Alpha title"}', encoding="utf-8")
    db.ingest(VERSION, scan_pack_sources(pack, VERSION).items)
    split.unlink()
    (quests / "en_us.snbt").write_text(
        '{quest.A1.title:"Alpha title"}', encoding="utf-8"
    )
    _translate_all(db, pack)

    report = export_pack_overlay(
        db, pack, VERSION, tmp_path / "out", allow_partial=True
    )
    group = _only_group(report)
    assert group["category"] == "source_missing"
    assert (group["entries"], group["superseded"]) == (1, 1)


@pytest.mark.parametrize("trusted", [False, True])
def test_conflicting_ai_translation_is_held_back(pack, db, tmp_path, trusted):
    chapter = pack / "config/ftbquests/quests/chapters/one.snbt"
    chapter.write_text(
        '{id:"one",title:"Restores 8 hunger",subtitle:"Eat it"}', encoding="utf-8"
    )
    items = scan_pack_sources(pack, VERSION).items
    db.ingest(VERSION, items)
    texts = {"Restores 8 hunger": "恢復 4 點飢餓值", "Eat it": "吃掉它"}
    db.write_back(
        VERSION,
        [
            WriteBackItem(i.kind, i.mod_id, i.key, i.en_us, texts[i.en_us])
            for i in items
            if i.en_us in texts
        ],
    )
    if trusted:
        ((entry_id, zh_tw),) = db._conn.execute(
            "SELECT entry_id, zh_tw FROM effective WHERE zh_tw LIKE '%4%'"
        ).fetchall()
        db.review_manual(entry_id, expected_zh_tw=zh_tw, actor="測試")

    report = export_pack_overlay(db, pack, VERSION, tmp_path / "out")

    text = (tmp_path / "out/config/ftbquests/quests/chapters/one.snbt").read_text(
        encoding="utf-8"
    )
    assert report.status == "complete" and "吃掉它" in text
    assert ("恢復 4 點飢餓值" in text) is trusted
    assert ("Restores 8 hunger" in text) is not trusted
    assert len(report.held_back) == (0 if trusted else 1)
    assert report.as_dict()["held_back"] == report.held_back


@pytest.mark.parametrize("other_text", ["其他", None])
@pytest.mark.parametrize(
    ("folder", "source", "target"),
    [
        ("kubejs/assets/fresh/lang", "en_us.json", "zh_tw.json"),
        ("config/ftbquests/quests/lang", "en_us.snbt", "zh_tw.snbt"),
    ],
)
def test_held_back_text_already_in_the_pack(
    db, tmp_path, folder, source, target, other_text
):
    """模組包既有檔案裡相同的舊值不刪改（可能是使用者自己寫的），但要列出來。"""
    root = tmp_path / "pack"
    lang = root / folder
    lang.mkdir(parents=True)
    texts = {"quest.1.title": "Slows nearby mobs", "quest.2.title": "Other"}
    (lang / source).write_text(json.dumps(texts), encoding="utf-8")
    items = scan_pack_sources(root, VERSION).items
    db.ingest(VERSION, items)
    zh = {"Slows nearby mobs": "加速附近的生物", "Other": other_text}
    db.write_back(
        VERSION,
        [
            WriteBackItem(i.kind, i.mod_id, i.key, i.en_us, zh[i.en_us])
            for i in items
            if zh.get(i.en_us)
        ],
    )
    old = json.dumps(
        {"quest.1.title": "加速附近的生物", "quest.2.title": "舊的"}, ensure_ascii=False
    )
    (lang / target).write_text(old, encoding="utf-8")

    report = export_pack_overlay(db, root, VERSION, tmp_path / "out")

    assert len(report.held_back) == 1
    output = tmp_path / "out" / folder / target
    assert report.held_back_left == [f"{folder}/{target}:quest.1.title"]
    if other_text is None:
        assert not output.exists()
        return
    text = output.read_text(encoding="utf-8")
    assert "加速附近的生物" in text and "其他" in text
    assert (lang / target).read_text(encoding="utf-8") == old


def _write_ai(db, items, texts):
    db.ingest(VERSION, items)
    db.write_back(
        VERSION,
        [
            WriteBackItem(i.kind, i.mod_id, i.key, i.en_us, texts[i.en_us])
            for i in items
            if i.en_us in texts
        ],
    )


@pytest.mark.parametrize("allow_partial", [True, False])
def test_held_back_source_must_still_match_the_scan(db, tmp_path, allow_partial):
    """擋下的條目原文已改時，不能拿資料庫裡過期的英文蓋掉既有的繁中。"""
    root = tmp_path / "pack"
    lang = root / "config/ftbquests/quests/lang"
    for locale, key, text in (
        ("en_us", "quest.1.title", "Slows nearby mobs"),
        ("nb_no", "quest.2.title", "Annet"),
    ):
        (lang / locale).mkdir(parents=True)
        (lang / locale / "one.snbt").write_text(
            json.dumps({key: text}), encoding="utf-8"
        )
    texts = {"Slows nearby mobs": "加速附近的生物", "Annet": "其他"}
    _write_ai(db, scan_pack_sources(root, VERSION).items, texts)
    (lang / "en_us/one.snbt").write_text(
        '{"quest.1.title": "Speeds up nearby mobs"}', encoding="utf-8"
    )
    (lang / "zh_tw").mkdir()
    (lang / "zh_tw/one.snbt").write_text(
        '{"quest.1.title": "加速附近的生物"}', encoding="utf-8"
    )

    with pytest.raises(PackOutputError) as caught:
        export_pack_overlay(
            db, root, VERSION, tmp_path / "out", allow_partial=allow_partial
        )
    if allow_partial:
        (group,) = caught.value.report.skipped_groups
        assert group.category == "source_changed"


@pytest.mark.parametrize("removed", ["key", "file"])
def test_old_value_is_listed_when_its_quest_source_is_gone(db, tmp_path, removed):
    root = tmp_path / "pack"
    lang = root / "config/ftbquests/quests/lang"
    lang.mkdir(parents=True)
    (lang / "en_us.snbt").write_text(
        '{"quest.1.title": "Slows nearby mobs"}', encoding="utf-8"
    )
    (root / "kubejs/assets/b/lang").mkdir(parents=True)
    (root / "kubejs/assets/b/lang/en_us.json").write_text('{"k": "Other"}')
    texts = {"Slows nearby mobs": "加速附近的生物", "Other": "其他"}
    _write_ai(db, scan_pack_sources(root, VERSION).items, texts)
    (lang / "zh_tw.snbt").write_text(
        '{"quest.1.title": "加速附近的生物"}', encoding="utf-8"
    )
    if removed == "file":
        (lang / "en_us.snbt").unlink()
    else:
        (lang / "en_us.snbt").write_text("{}", encoding="utf-8")

    report = export_pack_overlay(
        db, root, VERSION, tmp_path / "out", allow_partial=True
    )

    assert len(report.skipped_groups) == 1
    assert report.held_back_left == [
        "config/ftbquests/quests/lang/zh_tw.snbt:quest.1.title"
    ]


def test_quest_list_with_other_lines_is_not_reported_as_the_old_value(db, tmp_path):
    root = tmp_path / "pack"
    lang = root / "config/ftbquests/quests/lang"
    lang.mkdir(parents=True)
    texts = {"quest.1.quest_desc": ["Slows nearby mobs"], "quest.2.title": "Other"}
    (lang / "en_us.snbt").write_text(json.dumps(texts), encoding="utf-8")
    zh = {"Slows nearby mobs": "加速附近的生物", "Other": "其他"}
    _write_ai(db, scan_pack_sources(root, VERSION).items, zh)
    old = {"quest.1.quest_desc": ["減慢附近的生物", "另外一行"]}
    (lang / "zh_tw.snbt").write_text(json.dumps(old), encoding="utf-8")

    report = export_pack_overlay(db, root, VERSION, tmp_path / "out")

    assert len(report.held_back) == 1
    assert report.held_back_left == []


@pytest.mark.parametrize(
    "damaged", ["{", '{"k":' + "[" * 100_000], ids=["broken", "too-deep"]
)
@pytest.mark.parametrize("allow_partial", [True, False])
def test_unreadable_file_that_is_not_written_does_not_stop_the_rest(
    db, tmp_path, allow_partial, damaged
):
    root = tmp_path / "pack"
    for name, text in (("a", "Slows nearby mobs"), ("b", "Other")):
        folder = root / f"kubejs/assets/{name}/lang"
        folder.mkdir(parents=True)
        (folder / "en_us.json").write_text(json.dumps({"k": text}), encoding="utf-8")
    texts = {"Slows nearby mobs": "加速附近的生物", "Other": "其他"}
    _write_ai(db, scan_pack_sources(root, VERSION).items, texts)
    (root / "kubejs/assets/a/lang/zh_tw.json").write_text(damaged, encoding="utf-8")

    report = export_pack_overlay(
        db, root, VERSION, tmp_path / "out", allow_partial=allow_partial
    )

    written = Path(report.output_root) / "kubejs/assets/b/lang/zh_tw.json"
    assert "其他" in written.read_text(encoding="utf-8")
    assert "無法讀取" in report.held_back_left[0]


def test_component_json_field_stays_untranslated_and_is_listed(pack, db, tmp_path):
    chapter = pack / "config/ftbquests/quests/chapters/one.snbt"
    chapter.write_text(
        f'{{id:"one",title:"Quest one",description:["{_COMPONENT}"]}}',
        encoding="utf-8",
    )
    _translate_all(db, pack)
    with pytest.raises(PackOutputError, match="ftb_component_json_unsupported"):
        export_pack_overlay(db, pack, VERSION, tmp_path / "out")

    report = export_pack_overlay(
        db, pack, VERSION, tmp_path / "out", allow_partial=True
    )
    assert report.status == "partial"
    assert not report.skipped_groups
    assert len(report.untranslated_fields) == 1
    # 管線先掃描過來源時，試寫與重掃描的暫存副本不可再記成另一筆
    scanned = export_pack_overlay(
        db,
        pack,
        VERSION,
        tmp_path / "out",
        allow_partial=True,
        dry_run=True,
        source_issues=scan_pack_sources(pack, VERSION).issues,
    )
    assert scanned.untranslated_fields == report.untranslated_fields
    assert str(tmp_path) not in scanned.untranslated_fields[0]
    text = (
        tmp_path / "out-partial/config/ftbquests/quests/chapters/one.snbt"
    ).read_text(encoding="utf-8")
    assert "Click here" in text
    assert "譯文" in text


def test_all_targets_skipped_is_a_failure_with_reasons(pack, db, tmp_path):
    _translate_all(db, pack)
    for path in [*pack.rglob("*.js"), *pack.rglob("*.snbt")]:
        path.unlink()
    with pytest.raises(PackOutputError, match="沒有可發布的內容") as caught:
        export_pack_overlay(db, pack, VERSION, tmp_path / "out", allow_partial=True)
    assert caught.value.report.status == "empty"
    assert len(caught.value.report.skipped_groups) == 3
    assert not (tmp_path / "out-partial").exists()


def test_group_failing_verification_is_isolated(pack, db, tmp_path, monkeypatch):
    from translation_tool.translation_db import pack_output

    _translate_all(db, pack)
    original = pack_output._verify_stage_with_rescan

    def verify(root, stage, version, plans, report, **kwargs):
        original(root, stage, version, plans, report, **kwargs)
        if (stage / "kubejs/client_scripts/bad.js").exists():
            report.unapplied.append("bad.js 重掃描不一致")

    monkeypatch.setattr(pack_output, "_verify_stage_with_rescan", verify)
    report = export_pack_overlay(
        db, pack, VERSION, tmp_path / "out", allow_partial=True
    )
    group = _only_group(report)
    assert group["category"] == "verify_failed"
    assert group["reasons"] == ["bad.js 重掃描不一致"]
    assert "kubejs/client_scripts/good.js" in _files(tmp_path / "out-partial")


def test_cancel_and_publish_failure_leave_no_partial_output(
    pack, db, tmp_path, monkeypatch
):
    from translation_tool.translation_db import pack_output

    _translate_all(db, pack)
    (pack / "kubejs/client_scripts/bad.js").unlink()
    with cancel_scope(lambda: True), pytest.raises(TaskCancelled):
        export_pack_overlay(db, pack, VERSION, tmp_path / "out", allow_partial=True)

    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(pack_output, "_publish_stage", fail)
    with pytest.raises(PackOutputError, match="disk full"):
        export_pack_overlay(db, pack, VERSION, tmp_path / "out", allow_partial=True)
    assert {path.name for path in tmp_path.iterdir()} == {"pack"} | {
        p.name for p in tmp_path.glob("translation.db*")
    }


def test_unowned_partial_directory_is_not_overwritten(pack, db, tmp_path):
    _translate_all(db, pack)
    (pack / "kubejs/client_scripts/bad.js").unlink()
    foreign = tmp_path / "out-partial"
    foreign.mkdir()
    (foreign / "mine.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(PackOutputError):
        export_pack_overlay(db, pack, VERSION, tmp_path / "out", allow_partial=True)
    assert _files(foreign) == {"mine.txt"}


def _options(tmp_path: Path, **overrides) -> PackPipelineOptions:
    values = {
        "version": VERSION,
        "dry_run": False,
        "publish": True,
        "output_root": str(tmp_path / "out"),
        "run_workspace": str(tmp_path / "runs"),
        "allow_partial": True,
        **overrides,
    }
    return PackPipelineOptions(**values)


def test_pipeline_reports_partial_and_lists_unreadable_source(pack, db, tmp_path):
    _translate_all(db, pack)
    broken = pack / "kubejs/assets/demo/lang/en_us.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("{ not json", encoding="utf-8")

    report = run_pack_pipeline(db, pack, _options(tmp_path), pack_root=pack)

    assert report.state == "partial"
    assert report.output_published
    # 資料庫沒有這個檔案的條目，仍要列成「來源檔讀不到」，而不是一個未翻欄位
    group = _only_group(report.output)
    assert group["category"] == "source_unreadable"
    assert group["target"] == "kubejs/assets/demo/lang/en_us.json"
    assert "json_parse_failed" in group["reasons"][0]
    assert report.output.untranslated_fields == []
    assert (tmp_path / "out-partial").is_dir()
    assert not (tmp_path / "out").exists()
    manifest = json.loads(Path(report.manifest_path).read_text(encoding="utf-8"))
    assert manifest["steps"]["output"]["state"] == "partial"


def test_pipeline_records_reasons_when_nothing_can_be_published(pack, db, tmp_path):
    _translate_all(db, pack)
    for path in [*pack.rglob("*.js"), *pack.rglob("*.snbt")]:
        path.unlink()
    with pytest.raises(PackOutputError):
        run_pack_pipeline(db, pack, _options(tmp_path), pack_root=pack)
    issues = next((tmp_path / "runs").rglob("format_issues.json"))
    output = json.loads(issues.read_text(encoding="utf-8"))["output"]
    assert {group["category"] for group in output["skipped_groups"]} == {
        "source_missing"
    }
    diff = json.loads((issues.parent / "writeback_diff.json").read_text("utf-8"))
    assert diff["published"] is False


def test_partial_preview_writes_nothing(pack, db, tmp_path):
    _translate_all(db, pack)
    (pack / "kubejs/client_scripts/bad.js").unlink()
    report = run_pack_pipeline(
        db, pack, _options(tmp_path, dry_run=True, publish=False), pack_root=pack
    )
    assert report.output.status == "partial"
    assert not (tmp_path / "out-partial").exists()


def test_summary_text_distinguishes_partial_from_nothing_published():
    group = {"category": "source_missing", "entries": 5, "superseded": 2}
    partial = _partial_output_lines({"status": "partial", "skipped_groups": [group]})
    assert "部分輸出，不是完整翻譯" in partial
    assert "來源檔不存在 1 檔；3 筆譯文沒有輸出" in partial
    empty = _partial_output_lines({"status": "empty", "skipped_groups": [group]})
    assert "未產生輸出" in empty
    assert _partial_output_lines({"status": "complete"}) == ""


def _lang(pack: Path, name: str, text: str) -> Path:
    path = pack / f"kubejs/assets/demo/lang/{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_unreadable_english_source_does_not_publish_another_locale(pack, db, tmp_path):
    """en_us 壞掉時掃描會改用其他語系；拿它當原文輸出不可靠，整個目標都不發布。"""
    _lang(pack, "en_us", "{ not json")
    _lang(pack, "es_es", '{"demo.tip": "Un consejo"}')
    _translate_all(db, pack)
    report = run_pack_pipeline(db, pack, _options(tmp_path), pack_root=pack)
    group = _only_group(report.output)
    assert group["category"] == "source_unreadable"
    assert group["target"] == "kubejs/assets/demo/lang/zh_tw.json"
    assert any("json_parse_failed" in reason for reason in group["reasons"])


def test_unreadable_other_locale_keeps_the_english_based_target(pack, db, tmp_path):
    """任務語系會讀取所有語系檔；英文正常時，其他語系的壞檔不影響輸出。"""
    lang = pack / "config/ftbquests/quests/lang"
    lang.mkdir(parents=True)
    (lang / "en_us.snbt").write_text('{quest.A1.title:"Alpha"}', encoding="utf-8")
    (lang / "de_de.snbt").write_text("{ broken", encoding="utf-8")
    _translate_all(db, pack)
    report = run_pack_pipeline(db, pack, _options(tmp_path), pack_root=pack)
    assert not report.output.skipped_groups
    assert "config/ftbquests/quests/lang/zh_tw.snbt" in _files(tmp_path / "out-partial")


def test_unsafe_source_path_skips_only_its_own_target(pack, db, tmp_path, monkeypatch):
    """已匯入的來源檔後來變成連結：仍拒絕讀取，但不連累其他目標。"""
    from translation_tool.translation_db import pack_output

    _translate_all(db, pack)
    original = pack_output._is_reparse_point
    monkeypatch.setattr(
        pack_output,
        "_is_reparse_point",
        lambda path: Path(path).name == "bad.js" or original(path),
    )
    report = export_pack_overlay(
        db, pack, VERSION, tmp_path / "out", allow_partial=True
    )
    group = _only_group(report)
    assert group["target"] == "kubejs/client_scripts/bad.js"
    assert group["category"] == "source_changed"
    assert "kubejs/client_scripts/good.js" in _files(tmp_path / "out-partial")


def test_unowned_complete_directory_does_not_block_a_partial_export(pack, db, tmp_path):
    _translate_all(db, pack)
    foreign = tmp_path / "out"
    foreign.mkdir()
    (foreign / "mine.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(PackOutputError, match="未受管內容"):  # 沒有問題時要寫進這裡
        export_pack_overlay(db, pack, VERSION, foreign, allow_partial=True)
    (pack / "kubejs/client_scripts/bad.js").unlink()
    report = export_pack_overlay(db, pack, VERSION, foreign, allow_partial=True)
    assert report.status == "partial"
    assert _files(foreign) == {"mine.txt"}


def test_source_read_error_skips_only_its_own_target(pack, db, tmp_path, monkeypatch):
    from translation_tool.translation_db import pack_output

    _translate_all(db, pack)
    original = pack_output._validate_sources

    def validate(root, plans, report):
        if any(plan.item.origin.source_path.endswith("bad.js") for plan in plans):
            raise PermissionError("拒絕存取")
        original(root, plans, report)

    monkeypatch.setattr(pack_output, "_validate_sources", validate)
    report = export_pack_overlay(
        db, pack, VERSION, tmp_path / "out", allow_partial=True
    )
    group = _only_group(report)
    assert group["category"] == "source_unreadable"
    assert "拒絕存取" in group["reasons"][0]
    assert "kubejs/client_scripts/good.js" in _files(tmp_path / "out-partial")


def test_superseded_count_excludes_replacements_that_fail_verification(
    pack, db, tmp_path, monkeypatch
):
    from translation_tool.translation_db import pack_output

    quests = pack / "config/ftbquests/quests/lang"
    (quests / "en_us/chapters").mkdir(parents=True)
    split = quests / "en_us/chapters/a.snbt"
    split.write_text('{quest.A1.title:"Alpha title"}', encoding="utf-8")
    db.ingest(VERSION, scan_pack_sources(pack, VERSION).items)
    split.unlink()
    (quests / "en_us.snbt").write_text(
        '{quest.A1.title:"Alpha title"}', encoding="utf-8"
    )
    _translate_all(db, pack)
    original = pack_output._verify_stage_with_rescan

    def verify(root, stage, version, plans, report, **kwargs):
        original(root, stage, version, plans, report, **kwargs)
        if any(plan.item.key.endswith("quest.A1.title") for plan in plans):
            report.unapplied.append("任務語系檔重掃描不一致")

    monkeypatch.setattr(pack_output, "_verify_stage_with_rescan", verify)
    report = export_pack_overlay(
        db, pack, VERSION, tmp_path / "out", allow_partial=True
    )
    groups = [group.as_dict() for group in report.skipped_groups]
    assert sorted(group["category"] for group in groups) == [
        "source_missing",
        "verify_failed",
    ]
    assert [group["superseded"] for group in groups] == [0, 0]


def test_recovered_source_warning_is_not_an_untranslated_field(pack, db, tmp_path):
    chapter = pack / "config/ftbquests/quests/chapters/one.snbt"
    chapter.write_text('{id:"one",title:"Quest one"}}', encoding="utf-8")
    _translate_all(db, pack)
    result = scan_pack_sources(pack, VERSION)
    assert [issue["reason"] for issue in result.issues] == [
        "snbt_trailing_braces_ignored"
    ]
    report = export_pack_overlay(
        db,
        pack,
        VERSION,
        tmp_path / "out",
        allow_partial=True,
        source_issues=result.issues,
    )
    assert report.untranslated_fields == []
    assert report.output_root == str(tmp_path / "out")


def test_partial_mode_skips_lm_translation_when_a_source_is_unreadable(
    pack, db, tmp_path
):
    from dataclasses import replace

    _translate_all(db, pack)
    chapter = pack / "config/ftbquests/quests/chapters/one.snbt"
    chapter.write_text("{id:", encoding="utf-8")
    calls = []

    def runner(*args):
        calls.append(args)
        return {"status": "DONE"}

    options = replace(_options(tmp_path), translate_missing=True)
    report = run_pack_pipeline(
        db, pack, options, pack_root=pack, translation_runner=runner
    )
    assert calls == []
    assert report.output is not None and report.output.skipped_groups


def test_superseded_count_excludes_replacements_dropped_as_mod_provided(
    pack, db, tmp_path, monkeypatch
):
    from translation_tool.translation_db import pack_output

    quests = pack / "config/ftbquests/quests/lang"
    (quests / "en_us/chapters").mkdir(parents=True)
    split = quests / "en_us/chapters/a.snbt"
    split.write_text('{quest.A1.title:"Alpha title"}', encoding="utf-8")
    db.ingest(VERSION, scan_pack_sources(pack, VERSION).items)
    split.unlink()
    (quests / "en_us.snbt").write_text(
        '{quest.A1.title:"Alpha title"}', encoding="utf-8"
    )
    _translate_all(db, pack)
    monkeypatch.setattr(
        pack_output,
        "_drop_mod_provided",
        lambda _db, _root, _version, plans, _report, _progress, **_kwargs: [
            plan for plan in plans if not plan.item.key.endswith("quest.A1.title")
        ],
    )
    report = export_pack_overlay(
        db, pack, VERSION, tmp_path / "out", allow_partial=True
    )
    assert _only_group(report)["superseded"] == 0


@pytest.mark.parametrize("broken", ["en_us", "pt_br"])
def test_unreadable_locale_blocks_fallback_locales_in_the_same_namespace(
    pack, db, tmp_path, broken
):
    """來源語系以命名空間為單位選擇：a 的英文檔或可能成為來源的語系檔壞掉時，b 不可輸出。"""
    lang = pack / "kubejs/assets/demo"
    for folder, name, text in (
        ("a", broken, "{ broken"),
        ("b", "es_es", json.dumps({"demo.b": "Hola amigo"})),
    ):
        path = lang / folder / "lang" / f"{name}.json"
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
    result = scan_pack_sources(pack, VERSION)
    _translate_all(db, pack)
    report = export_pack_overlay(
        db,
        pack,
        VERSION,
        tmp_path / "out",
        allow_partial=True,
        source_issues=result.issues,
    )
    assert _only_group(report)["target"] == "kubejs/assets/demo/b/lang/zh_tw.json"
    assert not (tmp_path / "out-partial/kubejs/assets").exists()


def _lang_script(pack: Path, name: str, locale: str, text: str) -> Path:
    path = pack / f"kubejs/client_scripts/{name}.js"
    path.write_text(
        f"ClientEvents.lang('{locale}', event => {{\n"
        f"  event.add('demo', 'demo.key', '{text}');\n"
        "});\n",
        encoding="utf-8",
    )
    return path


def test_unreadable_quest_locale_blocks_the_fallback_locale(pack, db, tmp_path):
    lang = pack / "config/ftbquests/quests/lang"
    lang.mkdir(parents=True)
    (lang / "es_es.snbt").write_text('{quest.A1.title:"Hola"}', encoding="utf-8")
    (lang / "pt_br.snbt").write_text("{ broken", encoding="utf-8")
    _translate_all(db, pack)
    report = run_pack_pipeline(db, pack, _options(tmp_path), pack_root=pack)
    group = _only_group(report.output)
    assert group["target"] == "config/ftbquests/quests/lang/zh_tw.snbt"


@pytest.mark.parametrize("source", ["lang_en.js", "linked"])
def test_unreadable_script_blocks_fallback_script_texts(pack, db, tmp_path, source):
    """讀不到的腳本或資料夾可能有英文那一份：其他腳本的外語文字不可當成原文輸出。"""
    _lang_script(pack, "lang_cn", "zh_cn", "你好朋友")
    _translate_all(db, pack)
    broken = pack / "kubejs/client_scripts" / source
    if source == "linked":
        broken.mkdir()
    issue = {
        "source_archive": str(broken),
        "status": "parse_failed",
        "reason": "read_failed",
        "detail": "x",
    }
    report = export_pack_overlay(
        db,
        pack,
        VERSION,
        tmp_path / "out",
        allow_partial=True,
        source_issues=[issue],
    )
    targets = [group.target for group in report.skipped_groups]
    assert "kubejs/client_scripts/lang_cn.js" in targets
    assert "kubejs/client_scripts/good.js" not in targets


def test_same_key_in_another_namespace_is_not_a_replacement(pack, db, tmp_path):
    for name in ("one", "two"):
        path = pack / f"kubejs/assets/{name}/lang/en_us.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"same.key": "Same text"}', encoding="utf-8")
    _translate_all(db, pack)
    (pack / "kubejs/assets/one/lang/en_us.json").unlink()
    report = export_pack_overlay(
        db, pack, VERSION, tmp_path / "out", allow_partial=True
    )
    assert _only_group(report)["superseded"] == 0


_KILLED_WHILE_PUBLISHING = """
import os, sys
from pathlib import Path
from translation_tool.translation_db.pack_output import export_pack_overlay
from translation_tool.translation_db.repository import TranslationDB

original = Path.replace
def replace(self, target):
    if ".stage-" in self.name:
        os._exit(9)  # 舊輸出已改名、新輸出還沒就位
    return original(self, target)

Path.replace = replace
database, pack, version, output = sys.argv[1:]
export_pack_overlay(TranslationDB(database), Path(pack), version, Path(output))
"""


def _kill_while_publishing(db, pack, output: Path) -> Path:
    """真的在另一個程序裡發布到一半就結束，回傳留下的舊輸出。"""
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            _KILLED_WHILE_PUBLISHING,
            str(db.path),
            str(pack),
            VERSION,
            str(output),
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 9, done.stderr.decode("utf-8", "replace")
    assert not output.exists()
    (backup,) = output.parent.glob(f".{output.name}.backup-*")
    return backup


def test_output_killed_while_publishing_is_recovered(pack, db, tmp_path, monkeypatch):
    from translation_tool.translation_db import pack_output

    _translate_all(db, pack)
    out = tmp_path / "out"
    export_pack_overlay(db, pack, VERSION, out)
    before = _files(out)
    _kill_while_publishing(db, pack, out)

    # 預覽不動檔案
    export_pack_overlay(db, pack, VERSION, out, dry_run=True)
    assert not out.exists()

    # 下一次輸出就算失敗，上一份完整輸出也已經接回
    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(pack_output, "_write_plan", fail)
        with pytest.raises(PackOutputError, match="disk full"):
            export_pack_overlay(db, pack, VERSION, out)
    assert _files(out) == before
    assert not list(tmp_path.glob(".out.backup-*"))

    _kill_while_publishing(db, pack, out)
    export_pack_overlay(db, pack, VERSION, out)
    assert _files(out) == before
    assert not list(tmp_path.glob(".out.backup-*"))


def test_ambiguous_or_foreign_backups_are_not_guessed(pack, db, tmp_path):
    _translate_all(db, pack)
    out = tmp_path / "out"
    export_pack_overlay(db, pack, VERSION, out)
    backup = _kill_while_publishing(db, pack, out)
    other = backup.with_name(".out.backup-" + "0" * 32)
    shutil.copytree(backup, other)
    with pytest.raises(PackOutputError, match="多份舊輸出"):
        export_pack_overlay(db, pack, VERSION, out)
    assert backup.is_dir() and other.is_dir() and not out.exists()

    # 其他模組包留下的備份不接回，也不刪除
    marker = other / OUTPUT_OWNERSHIP_MARKER
    data = json.loads(marker.read_text(encoding="utf-8"))
    data["pack_scope"] = "someone-else"
    marker.write_text(json.dumps(data), encoding="utf-8")
    export_pack_overlay(db, pack, VERSION, out)
    assert out.is_dir() and other.is_dir() and not backup.exists()


@pytest.mark.parametrize(
    ("allow_partial", "state"), [(True, "partial"), (False, "done_with_warnings")]
)
def test_unsupported_json5_quests_are_reported_and_do_not_block(
    pack, db, tmp_path, allow_partial, state
):
    _translate_all(db, pack)
    quests = pack / "config/ftbquests/quests"
    (quests / "lang/en_us").mkdir(parents=True)
    for name in ("data.json5", "lang/en_us/chapter.json5"):
        (quests / name).write_text('{title: "Quest"}', encoding="utf-8")

    options = _options(tmp_path, allow_partial=allow_partial)
    report = run_pack_pipeline(db, pack, options, pack_root=pack)

    assert report.output_published
    assert report.state == state
    (issue,) = report.issues
    assert issue["reason"] == "ftb_json5_unsupported"
    assert "1 個 JSON5 任務檔不支援" in issue["detail"]  # lang 資料夾的檔案有支援


@pytest.mark.parametrize("dry_run", [True, False])
def test_output_without_any_translation_is_not_a_success(pack, db, tmp_path, dry_run):
    with pytest.raises(PackOutputError, match="沒有可發布的內容.*沒有這個模組包"):
        export_pack_overlay(db, pack, VERSION, tmp_path / "out", dry_run=dry_run)
    assert not (tmp_path / "out").exists()


def test_component_json_texts_are_translated_in_place(pack, db, tmp_path):
    # 兩行的可見文字相同、跳頁目標不同；陣列行有一般文字、樣式與提示文字
    chapter = pack / "config/ftbquests/quests/chapters/one.snbt"
    array = (
        '["",{"text":"Use a ","color":"red"},{"text":"Bender","hoverEvent":'
        '{"action":"show_text","contents":{"text":"Open it"}}},{"translate":"a.b"}]'
    )
    lines = [
        '{"clickEvent":{"action":"change_page","value":"1A"},"text":"Click here"}',
        '{"clickEvent":{"action":"change_page","value":"2B"}, "text": "Click here"}',
        array,
        "Plain words",
    ]
    description = ",".join(json.dumps(line) for line in lines)
    chapter.write_text(
        f'{{id:"one",title:"Quest one",description:[{description}]}}', encoding="utf-8"
    )
    db.ingest(VERSION, scan_pack_sources(pack, VERSION).items)
    values = {}
    for entry_id, key, text in db._conn.execute(
        "SELECT id, key, en_us FROM entry"
    ).fetchall():
        quote = '"\\' if "@json:" in key else ""
        values[key] = f"譯{entry_id}{quote}"
        db.save_manual(entry_id, values[key], propagate=False)

    def value_of(place: str) -> str:
        (key,) = [key for key in values if f"|root.{place}|" in key]
        return json.dumps(values[key], ensure_ascii=False)

    report = export_pack_overlay(db, pack, VERSION, tmp_path / "out")

    assert report.status == "complete" and not report.untranslated_fields
    assert report.entries_verified == len(values)
    output = tmp_path / "out/config/ftbquests/quests/chapters/one.snbt"
    slots = [
        str(slot) for slot in snbt.load(output.open(encoding="utf-8"))["description"]
    ]
    hover = "description[2]@json:[2].hoverEvent.contents.text"
    assert slots[:3] == [
        lines[0].replace('"Click here"', value_of("description[0]@json:text")),
        lines[1].replace('"Click here"', value_of("description[1]@json:text")),
        array.replace('"Use a "', value_of("description[2]@json:[1].text"))
        .replace('"Bender"', value_of("description[2]@json:[2].text"))
        .replace('"Open it"', value_of(hover)),
    ]
    assert value_of("description[0]@json:text") != value_of("description[1]@json:text")


@pytest.mark.parametrize("scan_mode", ["full", "incremental"])
@pytest.mark.parametrize(
    ("before", "after", "applied"),
    [
        ('{"text":"Open"}', '{"text":"Open","extra":[{"translate":"Next"}]}', 1),
        ("Open", '{"text":"Open","extra":[{"translate":"Next"}]}', 1),
        ('{"text":"Open","extra":[{"text":" it"}]}', '{"text":"Open"}', 2),
    ],
    ids=["component-unsupported", "text-unsupported", "fragment-removed"],
)
def test_old_fragments_do_not_block_the_updated_file(
    db, tmp_path, scan_mode, before, after, applied
):
    """更新後讀不懂的元件維持原文；舊片段的來源不能讓同檔的其他譯文無法輸出。"""
    root = tmp_path / "pack"
    chapter = root / "config/ftbquests/quests/chapters/one.snbt"
    chapter.parent.mkdir(parents=True)

    def write(description: str) -> None:
        text = json.dumps(description)
        chapter.write_text(
            f'{{id:"one",title:"Quest one",description:[{text}]}}', encoding="utf-8"
        )

    write(before)
    _translate_all(db, root)
    write(after)

    options = _options(tmp_path, scan_mode=scan_mode)
    output = run_pack_pipeline(db, root, options, pack_root=root).output

    assert output.entries_applied == applied and not output.skipped_groups
    (path,) = Path(output.output_root).rglob("one.snbt")
    data = snbt.load(path.open(encoding="utf-8"))
    assert str(data["title"]).startswith("譯文")
    assert (str(data["description"][0]) == after) is (applied == 1)


def test_only_one_translated_fragment_is_written(db, tmp_path):
    root = tmp_path / "pack"
    chapter = root / "config/ftbquests/quests/chapters/one.snbt"
    chapter.parent.mkdir(parents=True)
    raw = '{"text":"Open ","extra":[{"text":"here"}]}'
    chapter.write_text(f'{{id:"one",title:{json.dumps(raw)}}}', encoding="utf-8")
    db.ingest(VERSION, scan_pack_sources(root, VERSION).items)
    ((entry_id,),) = db._conn.execute("SELECT id FROM entry WHERE en_us='here'")
    db.save_manual(entry_id, "這裡", propagate=False)

    export_pack_overlay(db, root, VERSION, tmp_path / "out")

    (output,) = (tmp_path / "out").rglob("one.snbt")
    title = str(snbt.load(output.open(encoding="utf-8"))["title"])
    assert title == raw.replace("here", "這裡")
