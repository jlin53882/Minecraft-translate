"""Markdown 流水線（ModDB）：掃描、同步、輸出 overlay、來源探索。"""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path

import pytest

from app.services_impl.md_pipeline_service import _run_sources
from app.services_impl.pipelines.bundle_service import build_bundle_staging
from translation_tool.core.md_output_guard import MANIFEST_NAME, OutputGuard
from translation_tool.core.output_bundler import bundle_outputs_generator
from translation_tool.translation_db import md_pipeline
from translation_tool.translation_db.md_pipeline import (
    MdPipelineError,
    MdPipelineOptions,
    discover_md_source_folders,
    run_md_pipeline,
    scan_md_sources,
    settle_stale_outputs,
)
from translation_tool.translation_db.repository import TranslationDB
from translation_tool.translation_db.schema import KIND_GUIDE

EN = (
    "# Title\n\n"
    "This is the first paragraph of the guide and you can read it.\n\n"
    "This is the second paragraph which explains how the machine works.\n"
)
CN = "# 标题\n\n第一段。\n\n第二段。\n"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def db(tmp_path):
    handle = TranslationDB(tmp_path / "t.db")
    yield handle
    handle.close()


def _fake_runner(db, scan, options, session):
    """把每個缺譯條目寫成「譯:原文」，模擬 LM 翻譯 phase。"""
    from translation_tool.translation_db.models import ScanItem  # noqa: F401

    for item in scan.items:
        db.write_back(
            options.version,
            [_wb(item, "譯:" + item.en_us)],
            fill_other_versions=False,
        )
    return {"status": "DONE", "written": len(scan.items)}


def _wb(item, text):
    from translation_tool.translation_db.resolver import WriteBackItem

    return WriteBackItem(item.kind, item.mod_id, item.key, item.en_us, text)


def test_scan_uses_resource_pack_identity(tmp_path):
    _write(tmp_path / "assets" / "demo" / "guide" / "intro.md", EN)

    result = scan_md_sources(tmp_path)

    assert result.items and {i.kind for i in result.items} == {KIND_GUIDE}
    assert {i.mod_id for i in result.items} == {"demo"}
    assert result.files[0].out_rel == "assets/demo/guide/_zh_tw/intro.md"
    assert all("#" in i.key for i in result.items)


def test_scan_folder_without_assets_uses_scope_id(tmp_path):
    src = tmp_path / "My Pack"
    _write(src / "pack" / "en_us" / "guide.md", EN)

    result = scan_md_sources(src)

    assert {i.mod_id for i in result.items} == {"md-my-pack"}
    assert result.files[0].out_rel == "pack/zh_tw/guide.md"


def test_zh_cn_is_read_only_when_enabled_and_aligned(tmp_path):
    _write(tmp_path / "pack" / "en_us" / "guide.md", EN)
    _write(tmp_path / "pack" / "zh_cn" / "guide.md", CN)

    on = scan_md_sources(tmp_path, read_zh_cn=True)
    off = scan_md_sources(tmp_path, read_zh_cn=False)

    assert any(i.zh_cn for i in on.items) and on.zh_cn_used_files == 1
    assert not any(i.zh_cn for i in off.items) and off.zh_cn_used_files == 0


def test_misaligned_zh_cn_is_reported_not_used(tmp_path):
    _write(tmp_path / "pack" / "en_us" / "guide.md", EN)
    _write(tmp_path / "pack" / "zh_cn" / "guide.md", "# 标题\n\n只有一段。\n")

    result = scan_md_sources(tmp_path)

    assert result.zh_cn_used_files == 0
    assert any(i["reason"] == "misaligned" for i in result.issues)


def test_dry_run_does_not_write_db_or_output(tmp_path, db):
    src = tmp_path / "in"
    _write(src / "assets" / "demo" / "guide" / "intro.md", EN)
    out = tmp_path / "out"

    report = run_md_pipeline(
        db, src, MdPipelineOptions(version="1.21.1", output_root=str(out))
    )

    assert report.ingest is not None and report.ingest.new_entries > 0
    assert db.load_mod("demo") == []
    assert not out.exists()


def test_full_run_translates_and_publishes_resource_pack(tmp_path, db):
    src = tmp_path / "in"
    _write(src / "assets" / "demo" / "guide" / "intro.md", EN)
    out = tmp_path / "out"
    options = MdPipelineOptions(
        version="1.21.1",
        dry_run=False,
        publish=True,
        output_root=str(out),
        translate_missing=True,
    )

    report = run_md_pipeline(db, src, options, translation_runner=_fake_runner)

    final = (out / "assets" / "demo" / "guide" / "_zh_tw" / "intro.md").read_text(
        encoding="utf-8"
    )
    assert (
        "譯:This is the first paragraph of the guide and you can read it." in final
        and "# Title" in final
    )
    assert (out / "pack.mcmeta").is_file()
    assert report.output.files_written == 1
    assert (src / "assets" / "demo" / "guide" / "intro.md").read_text(
        encoding="utf-8"
    ) == EN


def test_existing_db_translation_is_reused_without_runner(tmp_path, db):
    src = tmp_path / "in"
    _write(src / "assets" / "demo" / "guide" / "intro.md", EN)
    scan = scan_md_sources(src)
    for item in scan.items:
        db.write_back(
            "1.21.1", [_wb(item, "庫:" + item.en_us)], fill_other_versions=False
        )
    out = tmp_path / "out"

    run_md_pipeline(
        db,
        src,
        MdPipelineOptions(
            version="1.21.1", dry_run=False, publish=True, output_root=str(out)
        ),
    )

    final = (out / "assets" / "demo" / "guide" / "_zh_tw" / "intro.md").read_text(
        encoding="utf-8"
    )
    assert "庫:This is the first paragraph of the guide and you can read it." in final


def test_output_keeps_english_when_a_translation_drops_format_tokens(tmp_path, db):
    """譯文少了色碼／格式符號時，輸出保留原文，不放行；並計入報告與問題清單。"""
    text = (
        "# Title\n\n"
        "Press §6Gold %s now to craft the ingot in the machine.\n\n"
        "This is the second paragraph which explains how the machine works.\n"
    )
    src = tmp_path / "in"
    _write(src / "assets" / "demo" / "guide" / "intro.md", text)
    out = tmp_path / "out"
    options = MdPipelineOptions(
        version="1.21.1",
        dry_run=False,
        publish=True,
        output_root=str(out),
        translate_missing=True,
    )

    def runner(db_, scan, opts, session):
        for item in scan.items:
            if item.en_us.startswith("Press"):
                translated = "按下黃金來合成。"  # 少了 §6 與 %s
            elif item.en_us.startswith("#"):
                translated = "# 標題"  # 保留標題前綴
            else:
                translated = "譯:" + item.en_us
            db_.write_back(
                opts.version, [_wb(item, translated)], fill_other_versions=False
            )
        return {"status": "DONE", "written": len(scan.items)}

    report = run_md_pipeline(db, src, options, translation_runner=runner)

    final = (out / "assets" / "demo" / "guide" / "_zh_tw" / "intro.md").read_text(
        encoding="utf-8"
    )
    assert "Press §6Gold %s now" in final  # 保留原文
    assert "按下黃金來合成" not in final
    assert "譯:This is the second paragraph" in final
    assert report.output.blocks_rejected == 1
    assert any(i["reason"] == "format_mismatch" for i in report.output.issues)
    assert report.as_dict()["blocks_rejected"] == 1


def test_output_keeps_english_when_an_unreviewed_translation_changes_a_number(
    tmp_path, db
):
    """未審核的 AI 譯文改了數量時，輸出保留原文並列入問題清單。"""
    text = "The machine stores exactly 4000 units of energy before it stops working.\n"
    src = tmp_path / "in"
    _write(src / "assets" / "demo" / "guide" / "intro.md", text)
    options = MdPipelineOptions(
        version="1.21.1",
        dry_run=False,
        publish=True,
        output_root=str(tmp_path / "out"),
        translate_missing=True,
    )

    def runner(db_, scan, opts, session):
        for item in scan.items:
            wrong = _wb(item, "機器最多儲存 400 單位能量。")
            db_.write_back(opts.version, [wrong], fill_other_versions=False)
        return {"status": "DONE", "written": len(scan.items)}

    report = run_md_pipeline(db, src, options, translation_runner=runner)

    assert report.output.blocks_rejected == 1
    assert "數字不同" in report.output.issues[0]["detail"]


def test_manually_edited_output_is_not_overwritten(tmp_path, db):
    src = tmp_path / "in"
    guide = _write(src / "pack" / "en_us" / "guide.md", EN)
    out = tmp_path / "out"
    options = MdPipelineOptions(
        version="1.21.1",
        dry_run=False,
        publish=True,
        output_root=str(out),
        translate_missing=True,
    )
    run_md_pipeline(db, src, options, translation_runner=_fake_runner)
    target = out / "pack" / "zh_tw" / "guide.md"
    target.write_text("我手動修好的\n", encoding="utf-8")
    guide.write_text(EN + "\nThird paragraph here.\n", encoding="utf-8")

    report = run_md_pipeline(db, src, options, translation_runner=_fake_runner)

    assert target.read_text(encoding="utf-8") == "我手動修好的\n"
    assert report.output.skipped_manual_edit == 1


def _stale_setup(tmp_path, db):
    """發布 a、b 兩份指南後撤掉譯文；回傳來源、輸出與再次發布的函式。"""
    src, out = tmp_path / "in", tmp_path / "out"
    for name in ("a", "b"):
        _write(
            src / f"assets/demo/guide/{name}.md",
            f"# Title\n\nThe {name} box holds 8 gears and you can read more about how it works here.\n",
        )
    options = MdPipelineOptions(
        version="1.21.1", dry_run=False, publish=True, output_root=str(out)
    )
    scan = scan_md_sources(src)
    db.ingest("1.21.1", scan.items)
    for item in scan.items:
        if "holds" in item.en_us:
            db.write_back("1.21.1", [_wb(item, f"{item.en_us[4]} 容納 8 個齒輪。")])
    guides = out / "assets/demo/guide/_zh_tw"
    return guides, options, lambda opt=options: run_md_pipeline(db, src, opt)


def _reject(db, name="", text="容納 4 個齒輪。"):
    db._conn.execute(
        "UPDATE effective SET zh_tw=? WHERE entry_id IN "
        "(SELECT id FROM entry WHERE en_us LIKE ?)",
        (text, f"The {name}%holds%"),
    )
    db._conn.commit()


def _staging_warnings(tmp_path, *sources):
    stats = build_bundle_staging([str(s) for s in sources], str(tmp_path / "staging"))
    return [text for text in stats["warnings"] if "舊檔" in text]


def _bundle_logs(out, tmp_path):
    steps = bundle_outputs_generator(str(out), str(tmp_path / "p.zip"), pack_format=34)
    return [step["log"] for step in steps if "舊檔" in str(step.get("log"))]


def test_old_output_is_reported_when_every_translation_is_rejected(tmp_path, db):
    guides, options, run = _stale_setup(tmp_path, db)
    out = Path(options.output_root)
    assert run().as_dict()["stale_files"] == 0
    assert _bundle_logs(out, tmp_path) == []
    before = (guides / "a.md").read_bytes()
    _reject(db)

    preview = run(MdPipelineOptions(version="1.21.1", output_root=str(out))).as_dict()
    assert preview["stale_files"] == 2 and _bundle_logs(out, tmp_path) == []

    summary = run().as_dict()

    assert summary["status"] == "DONE_WITH_WARNINGS"
    assert (summary["output_files"], summary["stale_files"]) == (0, 2)
    stale = [i for i in summary["issues"] if i["reason"] == "stale_output"]
    assert [Path(i["path"]).name for i in stale] == ["a.md", "b.md"]
    assert "全部沒有採用" in stale[0]["detail"]
    assert (guides / "a.md").read_bytes() == before
    for _again in range(2):  # 沿用上次的 ZIP 時也要提醒
        (message,) = _bundle_logs(out, tmp_path)
        assert "2 個指南檔" in message and "a.md" in message
    *_steps, last = bundle_outputs_generator(
        str(out), str(tmp_path / "p.zip"), pack_format=34
    )
    assert last["bundle_result"]["reused"] is True
    with zipfile.ZipFile(tmp_path / "p.zip") as packed:
        names = packed.namelist()
    assert "assets/demo/guide/_zh_tw/a.md" in names


@pytest.mark.parametrize("backwards", [False, True])
def test_old_file_list_does_not_depend_on_the_order_files_are_listed(
    tmp_path, db, monkeypatch, backwards
):
    """Linux 列出檔案的順序不固定；舊檔清單每次的順序都要一樣。"""
    _guides, _options, run = _stale_setup(tmp_path, db)
    run()
    _reject(db)
    listed = sorted(md_pipeline._guide_files(tmp_path / "in"), reverse=backwards)
    monkeypatch.setattr(md_pipeline, "_guide_files", lambda _root: iter(listed))

    summary = run().as_dict()

    stale = [i["path"] for i in summary["issues"] if i["reason"] == "stale_output"]
    assert stale == summary["stale_paths"]
    assert [Path(path).name for path in stale] == ["a.md", "b.md"]


def test_conflict_blocks_translation_even_when_the_issue_list_is_full(
    tmp_path, db, monkeypatch
):
    """問題清單最多 200 筆；排在後面的輸出衝突沒被列出來，仍然不能送 LM。"""
    src = tmp_path / "in"
    for number in range(200):
        _write(src / f"assets/demo/guide/en_us/p{number:03}.md", EN)
        _write(src / f"assets/demo/guide/zh_tw/p{number:03}.md", "只有一段。\n")
    _write(src / "assets/demo/guide/z.md", EN)
    _write(src / "assets/demo/guide/_en_us/z.md", EN)
    listed = sorted(md_pipeline._guide_files(src), key=lambda path: path.stem)
    monkeypatch.setattr(md_pipeline, "_guide_files", lambda _root: iter(listed))
    calls = []

    report = run_md_pipeline(
        db,
        src,
        MdPipelineOptions(version="1.21.1", dry_run=False, translate_missing=True),
        translation_runner=lambda *args: calls.append(args) or {"status": "DONE"},
    )

    assert {issue["reason"] for issue in report.scan.issues} == {"misaligned"}
    assert calls == []
    assert report.as_dict()["translation"]["status"] == "SKIPPED"


def test_old_output_list_follows_each_publish(tmp_path, db):
    guides, options, run = _stale_setup(tmp_path, db)
    out = Path(options.output_root)
    run()
    _reject(db)
    run()

    _reject(db, "a", "a 容納 8 個齒輪。")  # a 恢復可用，b 仍被拒
    (guides / "b.md").write_text("我改過的\n", encoding="utf-8")
    summary = run().as_dict()
    assert (summary["output_files"], summary["stale_files"]) == (1, 1)
    assert "手動修改" in summary["issues"][-1]["detail"]
    assert (guides / "b.md").read_text(encoding="utf-8") == "我改過的\n"
    (message,) = _bundle_logs(out, tmp_path)
    assert "1 個指南檔" in message and "b.md" in message

    _reject(db, "b", "b 容納 8 個齒輪。")  # 譯文恢復，但使用者改過，不覆蓋也不提醒刪除
    assert run().as_dict()["skipped_manual_edit"] == 1
    assert _bundle_logs(out, tmp_path) == []

    _reject(db, "b")
    assert run().as_dict()["stale_files"] == 1
    (guides / "b.md").unlink()  # 使用者刪掉舊檔後就不再提醒
    assert run().as_dict()["stale_files"] == 0
    assert _bundle_logs(out, tmp_path) == []


def test_old_output_without_a_record_is_listed_but_untouched(tmp_path, db):
    guides, _options, run = _stale_setup(tmp_path, db)
    _reject(db)
    _write(guides / "a.md", "別人放的\n")

    assert run().as_dict()["stale_files"] == 1
    assert (guides / "a.md").read_text(encoding="utf-8") == "別人放的\n"


def test_file_written_by_another_source_is_not_an_old_file(tmp_path, db):
    """兩個來源檔對到同一個輸出檔時，另一個來源這次產生了它就不是舊檔。"""
    _guides, options, _run = _stale_setup(tmp_path, db)
    first, second = tmp_path / "in", tmp_path / "in2"
    text = (first / "assets/demo/guide/a.md").read_text(encoding="utf-8")
    _write(second / "assets/demo/guide/a.md", text.replace("holds 8", "has nine"))
    for order in ([first, second], [second, first]):
        refreshed: set[str] = set()
        reports = [
            run_md_pipeline(db, folder, options, refreshed=refreshed)
            for folder in order
        ]
        settle_stale_outputs(reports, refreshed)
        assert [r.as_dict()["stale_paths"] for r in reports] == [[], []]
        assert _bundle_logs(Path(options.output_root), tmp_path) == []


def test_staging_mentions_only_old_files_that_are_used(tmp_path, db):
    """一鍵流水線先建暫存再打包；舊檔被後面的來源蓋掉時不用提醒。"""
    _guides, options, run = _stale_setup(tmp_path, db)
    out, other = Path(options.output_root), tmp_path / "other"
    run()
    _reject(db)
    run()

    for _again in range(2):
        (message,) = _staging_warnings(tmp_path, out)
        assert "2 個指南檔" in message

    _write(other / "assets/demo/guide/_zh_tw/a.md", "新的\n")
    (message,) = _staging_warnings(tmp_path, out, other)
    assert "1 個指南檔" in message and "b.md" in message
    (message,) = _staging_warnings(tmp_path, other, out)
    assert "2 個指南檔" in message


def test_old_alias_replaced_by_the_canonical_path_is_not_mentioned(tmp_path):
    out = tmp_path / "out"
    alias = "assets/demo/guides/_zh_tw/demo/guide/machines/page.md"
    _write(out / alias, "OLD\n")
    guard = OutputGuard(out)
    guard.mark_stale(alias, out / alias, "目前沒有譯文")
    guard.save()
    assert len(_bundle_logs(out, tmp_path)) == 1

    _write(out / "assets/demo/guides/demo/guide/_zh_tw/machines/page.md", "FRESH\n")

    for _again in range(2):
        assert _bundle_logs(out, tmp_path) == []
    assert _staging_warnings(tmp_path, out) == []


def test_preview_without_a_database_lists_old_files(tmp_path, db):
    _guides, options, run = _stale_setup(tmp_path, db)
    run()
    preview = MdPipelineOptions(version="1.21.1", output_root=options.output_root)

    summary = run_md_pipeline(None, tmp_path / "in", preview).as_dict()

    assert (summary["stale_files"], summary["output_planned"]) == (2, 0)
    assert summary["status"] == "DONE_WITH_WARNINGS"


_TOO_DEEP = '{"files": {}, "stale": ' + "[" * 200_000 + "]" * 200_000 + "}"


@pytest.mark.parametrize(
    "damaged",
    [
        "{",
        "[]",
        "{}",
        '{"files": []}',
        '{"files": {}, "stale": [' + "9" * 5000 + "]}",
        _TOO_DEEP,
    ],
    ids=["truncated", "list", "no-files", "files-list", "long-number", "too-deep"],
)
def test_damaged_record_never_overwrites_an_edited_file(tmp_path, db, damaged):
    """紀錄讀不懂時無法分辨是不是使用者改過的，內容不同就不覆蓋。"""
    guides, options, run = _stale_setup(tmp_path, db)
    out = Path(options.output_root)
    run()
    (guides / "a.md").write_text("我改過的\n", encoding="utf-8")
    (out / MANIFEST_NAME).write_text(damaged, encoding="utf-8")

    for _again in range(2):  # 新的紀錄也要記得這件事
        report = run().output
        assert (report.files_written, report.skipped_manual_edit) == (1, 1)
        assert (guides / "a.md").read_text(encoding="utf-8") == "我改過的\n"

    (guides / "a.md").unlink()
    assert run().output.files_written == 2


def test_damaged_hashes_are_handled_one_by_one(tmp_path, db):
    guides, options, run = _stale_setup(tmp_path, db)
    out = Path(options.output_root)
    run()
    record = json.loads((out / MANIFEST_NAME).read_text(encoding="utf-8"))
    for key in record["files"]:
        if key.endswith("a.md"):
            record["files"][key] = "\ud800"
    record["files"]["\ud800"] = "x"
    (out / MANIFEST_NAME).write_text(json.dumps(record), encoding="utf-8")
    for name in ("a", "b"):
        (guides / f"{name}.md").write_text("我改過的\n", encoding="utf-8")

    assert run().output.skipped_manual_edit == 2
    _reject(db)
    assert run().as_dict()["stale_files"] == 2


def test_old_file_path_spelled_differently_is_cleared(tmp_path, db):
    guides, options, run = _stale_setup(tmp_path, db)
    out = Path(options.output_root)
    run()
    (guides / "a.md").write_text("我改過的\n", encoding="utf-8")
    record = json.loads((out / MANIFEST_NAME).read_text(encoding="utf-8"))
    mtime = (guides / "a.md").stat().st_mtime_ns
    record["stale"] = [
        {"path": "./assets/demo//guide/_zh_tw/a.md", "reason": "", "mtime_ns": mtime}
    ]
    (out / MANIFEST_NAME).write_text(json.dumps(record), encoding="utf-8")
    assert len(_bundle_logs(out, tmp_path)) == 1

    assert run().output.skipped_manual_edit == 1
    assert _bundle_logs(out, tmp_path) == []


def test_old_file_list_forgets_deleted_files(tmp_path, db):
    guides, _options, run = _stale_setup(tmp_path, db)
    run()
    _reject(db)
    run()
    (guides / "a.md").unlink()
    run()
    _write(guides / "a.md", "使用者自己放的\n")

    assert OutputGuard(Path(_options.output_root))._stale.keys() == {
        "assets/demo/guide/_zh_tw/b.md"
    }


def test_source_files_are_never_listed_as_old_output(tmp_path, db):
    """輸出資料夾在來源上層時，算出的路徑可能剛好是來源裡的檔案。"""
    parent = tmp_path / "P"
    _write(parent / "a" / "a" / "en_us" / "x.md", EN)
    _write(parent / "a" / "zh_tw" / "x.md", "來源自己的檔案\n")
    options = MdPipelineOptions(
        version="1.21.1", dry_run=False, publish=True, output_root=str(parent)
    )

    report = run_md_pipeline(db, parent / "a", options)

    assert report.as_dict()["stale_files"] == 0
    assert not (parent / MANIFEST_NAME).exists()


def test_files_of_another_source_are_never_touched(tmp_path, db, monkeypatch):
    """輸出資料夾在多個來源的上層時，算出的路徑可能是另一個來源裡的檔案。"""
    parent = tmp_path / "P"
    first, second = parent / "a", parent / "b"
    _write(first / "b" / "en_us" / "x.md", EN)
    _write(second / "zh_tw" / "x.md", "來源自己的檔案\n")
    options = MdPipelineOptions(
        version="1.21.1", dry_run=False, publish=True, output_root=str(parent)
    )
    sources = [str(first), str(second)]

    for translated in (False, True):
        if translated:
            _seed_translation(db, first)
        reports = _run_sources(db, sources, options, None, None)
        assert all(r.as_dict()["stale_files"] == 0 for r in reports)
        text = (second / "zh_tw" / "x.md").read_text(encoding="utf-8")
        assert text == "來源自己的檔案\n"
    assert any(i["reason"] == "unsafe_path" for i in reports[0].output.issues)


def test_saving_the_record_never_writes_through_an_existing_file(tmp_path, db):
    guides, options, run = _stale_setup(tmp_path, db)
    out = Path(options.output_root)
    run()
    (guides / "a.md").write_text("我改過的\n", encoding="utf-8")
    os.link(guides / "a.md", out / ".md_output_hashes.tmp")
    _reject(db)

    assert run().as_dict()["stale_files"] == 2
    assert (guides / "a.md").read_text(encoding="utf-8") == "我改過的\n"


def _mark_stale(out, rel, text):
    _write(out / rel, text)
    guard = OutputGuard(out)
    guard.mark_stale(rel, out / rel, "目前沒有譯文")
    guard.save()


def test_staging_ignores_old_files_that_leave_nothing_in_the_pack(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    locale_file = "assets/demo/guide/zh_tw/page_en_us.md"
    meta = "assets/oracle_index/books/demo/translated/zh_tw/_meta.json"
    _mark_stale(old, locale_file, "OLD\n")
    _mark_stale(old, meta, '{"test": "Old"}')
    _write(new / meta, '{"test": "New"}')

    for _again in range(2):
        assert _staging_warnings(tmp_path, old, new) == []

    _write(new / meta, '{"other": "New"}')  # 舊檔仍有內容留在合併結果裡
    (message,) = _staging_warnings(tmp_path, old, new)
    assert "1 個指南檔" in message


def test_empty_merged_json_mentions_no_old_file(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    meta = "assets/oracle_index/books/demo/translated/zh_tw/_meta.json"
    _mark_stale(old, meta, "{}")
    _write(new / meta, "{}")

    assert _staging_warnings(tmp_path, old, new) == []
    assert len(_staging_warnings(tmp_path, old)) == 1


def _make_older(path):
    """讓檔案看起來是一分鐘前寫的，避免測試在同一個時間刻度內改寫。"""
    then = path.stat().st_mtime_ns - 60 * 10**9
    os.utime(path, ns=(then, then))


@pytest.mark.parametrize("edited", [False, True])
def test_old_file_rewritten_through_a_nested_output_is_not_mentioned(
    tmp_path, db, edited
):
    """上層與下層資料夾各有一份紀錄；檔案後來由另一層發布或被使用者改過就不是舊檔。"""
    src, out = tmp_path / "src", tmp_path / "out"
    _write(src / "root/assets/demo/guide/en_us/a.md", EN)
    target = out / "root/assets/demo/guide/zh_tw/a.md"

    def publish(source, output):
        options = MdPipelineOptions(
            version="1.21.1", dry_run=False, publish=True, output_root=str(output)
        )
        return run_md_pipeline(db, source, options).output

    _write(target, "之前的內容\n")
    _make_older(target)
    assert len(publish(src, out).stale) == 1
    assert len(_bundle_logs(out, tmp_path)) == 1

    if edited:
        target.write_text("我改過的\n", encoding="utf-8")
    else:
        _seed_translation(db, src / "root")
        assert publish(src / "root", out / "root").files_written == 1
    for _again in range(2):
        assert _bundle_logs(out, tmp_path) == []
    assert _staging_warnings(tmp_path, out / "root") == []


def test_output_inside_a_later_source_changes_nothing(tmp_path, db):
    first, second = tmp_path / "A", tmp_path / "B"
    _write(first / "assets/demo/guide/a.md", EN)
    _write(second / "assets/demo/guide/b.md", EN)
    record = _write(second / "out" / MANIFEST_NAME, "壞掉的紀錄")
    options = MdPipelineOptions(
        version="1.21.1", dry_run=False, publish=True, output_root=str(second / "out")
    )

    with pytest.raises(MdPipelineError):
        _run_sources(db, [str(first), str(second)], options, None, None)

    assert record.read_text(encoding="utf-8") == "壞掉的紀錄"


def test_reused_zip_follows_a_page_moved_to_the_old_alias(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    page = "assets/demo/guides/demo/guide/_zh_tw/machines/page.md"
    alias = "assets/demo/guides/_zh_tw/demo/guide/machines/page.md"
    _mark_stale(first, page, "OLD\n")
    _write(second / page, "FRESH\n")
    target = tmp_path / "p.zip"

    def pack():
        steps = bundle_outputs_generator(
            str(first), str(target), pack_format=34, extra_folders=[str(second)]
        )
        logs = [step["log"] for step in steps if "舊檔" in str(step.get("log"))]
        with zipfile.ZipFile(target) as packed:
            pages = [packed.read(n) for n in packed.namelist() if n.endswith(".md")]
        return len(logs), [text.strip() for text in pages]

    assert pack() == (1, [b"OLD", b"FRESH"])
    (first / page).unlink()
    (first / MANIFEST_NAME).unlink()
    _mark_stale(first, alias, "OLD\n")
    assert pack() == (0, [b"FRESH"])


def test_old_files_stay_listed_when_there_are_many_other_issues(tmp_path, db):
    _guides, _options, run = _stale_setup(tmp_path, db)
    run()
    _reject(db)
    report = run()
    report.scan.issues += [{"path": "x", "reason": "misaligned", "detail": ""}] * 300

    summary = report.as_dict()

    assert len(summary["issues"]) == 200
    assert [Path(path).name for path in summary["stale_paths"]] == ["a.md", "b.md"]


def test_old_files_in_a_wrapped_output_are_mentioned_when_packing(tmp_path):
    out = tmp_path / "out"
    rel = "root/assets/demo/guide/_zh_tw/a.md"
    guard = OutputGuard(out)
    _write(out / rel, "之前的內容\n")
    guard.mark_stale(rel, out / rel, "目前沒有譯文")
    guard.save()

    for _again in range(2):
        (message,) = _bundle_logs(out, tmp_path)
        assert "1 個指南檔" in message


@pytest.mark.parametrize(
    "item",
    [
        {"path": "assets/\ud800.md"},
        {"path": "assets/a.md", "reason": "\ud800"},
        {"path": "assets/\0.md"},
        {"path": "../a.md"},
        {"path": "C:/a.md"},
        {"path": ["a.md"]},
        "a.md",
    ],
)
def test_damaged_old_file_list_never_stops_a_publish(tmp_path, db, item):
    _guides, options, run = _stale_setup(tmp_path, db)
    out = Path(options.output_root)
    _write(out / MANIFEST_NAME, json.dumps({"files": {}, "stale": [item]}))

    assert run().as_dict()["output_files"] == 2
    assert _bundle_logs(out, tmp_path) == []


def test_interrupted_publish_keeps_the_old_file_list(tmp_path, db, monkeypatch):
    _guides, options, run = _stale_setup(tmp_path, db)
    out = Path(options.output_root)
    run()
    _reject(db)
    run()
    _reject(db, "b", "b 容納 8 個齒輪。")

    def fail(*_args, **_kwargs):
        raise OSError("中斷")

    with monkeypatch.context() as patch:
        patch.setattr(md_pipeline, "_write_output", fail)
        with pytest.raises(OSError, match="中斷"):
            run()
    assert "2 個指南檔" in _bundle_logs(out, tmp_path)[0]

    assert run().as_dict()["stale_files"] == 1
    assert "1 個指南檔" in _bundle_logs(out, tmp_path)[0]


def test_output_inside_source_is_rejected(tmp_path, db):
    src = tmp_path / "in"
    _write(src / "pack" / "en_us" / "guide.md", EN)

    with pytest.raises(MdPipelineError):
        run_md_pipeline(
            db,
            src,
            MdPipelineOptions(version="1.21.1", output_root=str(src / "out")),
        )


def test_publish_requires_output_and_non_dry_run():
    with pytest.raises(MdPipelineError):
        MdPipelineOptions(version="1.21.1", publish=True)
    with pytest.raises(MdPipelineError):
        MdPipelineOptions(version="1.21.1", publish=True, output_root="x")


def test_discover_lists_pack_resource_folders(tmp_path):
    (tmp_path / "kubejs" / "assets").mkdir(parents=True)
    (tmp_path / "resourcepacks" / "a" / "assets").mkdir(parents=True)
    (tmp_path / "resourcepacks" / "no_assets").mkdir(parents=True)
    (tmp_path / "saves").mkdir()

    found = discover_md_source_folders(tmp_path)

    assert [Path(p).relative_to(tmp_path.resolve()).as_posix() for p in found] == [
        "kubejs",
        "resourcepacks/a",
    ]
    plain = tmp_path / "plain"
    plain.mkdir()
    assert discover_md_source_folders(plain) == [str(plain.resolve())]


def _count(db) -> int:
    return db._conn.execute("SELECT COUNT(*) FROM translation").fetchone()[0]


def _seed_translation(db, src):
    for item in scan_md_sources(src).items:
        db.write_back(
            "1.21.1", [_wb(item, "庫:" + item.en_us)], fill_other_versions=False
        )


def test_sync_without_publish_does_not_write_output_files(tmp_path, db):
    src = tmp_path / "in"
    _write(src / "assets" / "demo" / "guide" / "intro.md", EN)
    _seed_translation(db, src)
    out = tmp_path / "out"

    report = run_md_pipeline(
        db,
        src,
        MdPipelineOptions(
            version="1.21.1", dry_run=False, publish=False, output_root=str(out)
        ),
    )

    assert report.output.files_planned == 1 and report.output.files_written == 0
    assert not out.exists()


def test_dry_run_with_existing_translations_writes_neither_db_nor_output(tmp_path, db):
    src = tmp_path / "in"
    _write(src / "assets" / "demo" / "guide" / "intro.md", EN)
    _seed_translation(db, src)
    before = _count(db)
    _write(src / "assets" / "demo" / "guide" / "extra.md", EN)
    out = tmp_path / "out"

    report = run_md_pipeline(
        db, src, MdPipelineOptions(version="1.21.1", output_root=str(out))
    )

    assert report.ingest.new_entries > 0
    assert _count(db) == before
    assert not out.exists()


def test_misaligned_zh_cn_does_not_block_lm_translation(tmp_path, db):
    src = tmp_path / "in"
    _write(src / "pack" / "en_us" / "a.md", EN)
    _write(src / "pack" / "en_us" / "b.md", EN)
    _write(src / "pack" / "zh_cn" / "b.md", "# 标题\n\n只有一段。\n")
    called: list[bool] = []

    def runner(*_a):
        called.append(True)
        return {"status": "DONE"}

    report = run_md_pipeline(
        db,
        src,
        MdPipelineOptions(version="1.21.1", dry_run=False, translate_missing=True),
        translation_runner=runner,
    )

    assert called and report.translation["status"] == "DONE"
    assert report.as_dict()["status"] == "DONE_WITH_WARNINGS"  # 仍回報 misaligned


def test_blocking_scan_issue_skips_lm_and_says_so(tmp_path, db, monkeypatch):
    src = tmp_path / "in"
    _write(src / "pack" / "en_us" / "a.md", EN)
    real_scan = md_pipeline.scan_md_sources

    def scan_with_issue(*args, **kwargs):
        result = real_scan(*args, **kwargs)
        result.issue("pack/en_us/b.md", "read_failed", "無法以 UTF-8 讀取")
        return result

    monkeypatch.setattr(md_pipeline, "scan_md_sources", scan_with_issue)
    called: list[bool] = []

    report = run_md_pipeline(
        db,
        src,
        MdPipelineOptions(version="1.21.1", dry_run=False, translate_missing=True),
        translation_runner=lambda *_a: called.append(True) or {"status": "DONE"},
    )

    assert not called
    assert report.translation["status"] == "SKIPPED"
    assert report.as_dict()["status"] == "DONE_WITH_WARNINGS"


def test_failed_lm_translation_makes_the_summary_a_warning(tmp_path, db):
    src = tmp_path / "in"
    _write(src / "pack" / "en_us" / "a.md", EN)

    report = run_md_pipeline(
        db,
        src,
        MdPipelineOptions(version="1.21.1", dry_run=False, translate_missing=True),
        translation_runner=lambda *_a: {"status": "FAILED"},
    )

    assert report.as_dict()["status"] == "DONE_WITH_WARNINGS"


def test_pack_mcmeta_follows_the_game_version(tmp_path, db):
    import json

    from translation_tool.core.pack_format_lookup import resolve_version_input
    from translation_tool.core.pack_mcmeta import build_pack_mcmeta

    src = tmp_path / "in"
    _write(src / "assets" / "demo" / "guide" / "intro.md", EN)
    _seed_translation(db, src)
    out = tmp_path / "out"

    run_md_pipeline(
        db,
        src,
        MdPipelineOptions(
            version="1.21.1", dry_run=False, publish=True, output_root=str(out)
        ),
    )

    meta = json.loads((out / "pack.mcmeta").read_text(encoding="utf-8"))
    expected = build_pack_mcmeta(
        "Minecraft-translate 指南繁中翻譯", resolve_version_input("1.21.1").pack_format
    )
    assert meta == expected and meta["pack"].get("pack_format") != 15


def test_zh_cn_is_not_a_fallback_for_an_unusable_zh_tw(tmp_path):
    _write(tmp_path / "pack" / "en_us" / "guide.md", EN)
    _write(tmp_path / "pack" / "zh_tw" / "guide.md", "# 標題\n\n只有一段。\n")
    _write(tmp_path / "pack" / "zh_cn" / "guide.md", CN)

    result = scan_md_sources(tmp_path, read_zh_cn=True)

    assert result.zh_cn_used_files == 0 and not any(i.zh_cn for i in result.items)


def test_discovery_skips_previous_output_packs(tmp_path, db):
    src = tmp_path / "in"
    _write(src / "assets" / "demo" / "guide" / "intro.md", EN)
    _seed_translation(db, src)
    root = tmp_path / "pack"
    (root / "kubejs" / "assets").mkdir(parents=True)
    out = root / "resourcepacks" / "ZhOut"
    run_md_pipeline(
        db,
        src,
        MdPipelineOptions(
            version="1.21.1", dry_run=False, publish=True, output_root=str(out)
        ),
    )

    found = discover_md_source_folders(root)

    assert [Path(p).name for p in found] == ["kubejs"]


def test_any_unfinished_lm_status_is_a_warning(tmp_path, db):
    src = tmp_path / "in"
    _write(src / "pack" / "en_us" / "a.md", EN)
    for status in ("ERROR", "ABORTED", "ALL_KEYS_EXHAUSTED"):
        report = run_md_pipeline(
            db,
            src,
            MdPipelineOptions(version="1.21.1", dry_run=False, translate_missing=True),
            translation_runner=lambda *_a, s=status: {"status": s},
        )
        assert report.as_dict()["status"] == "DONE_WITH_WARNINGS"


def test_output_above_the_source_never_writes_into_the_source(tmp_path, db):
    parent = tmp_path / "P"
    src = parent / "a"
    _write(src / "a" / "en_us" / "x.md", EN)
    _seed_translation(db, src)

    report = run_md_pipeline(
        db,
        src,
        MdPipelineOptions(
            version="1.21.1", dry_run=False, publish=True, output_root=str(parent)
        ),
    )

    assert report.output.files_written == 0
    assert not (src / "zh_tw").exists()
    assert any(i["reason"] == "unsafe_path" for i in report.output.issues)
