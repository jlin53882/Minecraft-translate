"""設定頁的「程式與資料庫狀態」：各狀態分開顯示，不隨畫面更新重複掃描。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services_impl import app_status_service as service
from app.ui.design import C
from app.views.config import app_status
from app.views.config.app_status import (
    AppStatusPanel,
    database_lines,
    program_lines,
)
from app.views.config.db_location import DbLocationBanner
from translation_tool.translation_db.db_status import DatabaseStatus
from translation_tool.translation_db.source_priority import StoredPriority
from translation_tool.utils.build_info import BuildInfo


def _status(path="x.db", **values):
    defaults = {
        "schema_version": "20",
        "entries": 1234,
        "translated": 1000,
        "archive": "never",
        "protection": "off",
        "priority": StoredPriority((1, 0)),
    }
    return DatabaseStatus(Path(path), **(defaults | values))


@pytest.mark.parametrize(
    ("values", "expected", "color"),
    [
        ({}, "未啟用", C.MUTED),
        ({"protection": "file", "protected": 3}, "檔案保護：3 筆", C.EM),
        ({"protection": "database", "protected": 3}, "庫內保護：3 筆", C.EM),
        (
            {"protection": "blocked", "protection_problem": "筆數不符"},
            "異常，已停止寫入：筆數不符",
            C.RED,
        ),
        ({"protection": "unknown"}, "無法判定", C.GOLD),
    ],
)
def test_protection_states_are_distinct(values, expected, color):
    assert database_lines(_status(**values))["保護清單"] == (expected, color)


def test_unreadable_database_never_looks_normal():
    lines = database_lines(DatabaseStatus(Path("x.db"), problem="讀取失敗：locked"))
    assert "locked" in lines["資料庫"][0]
    for label in (
        "寫入限制",
        "結構版本",
        "筆數",
        "來源優先序",
        "歷史封存",
        "保護清單",
    ):
        assert lines[label][0] == "無法判定"
    assert lines["最近備份"][0].startswith("未知")
    missing = DatabaseStatus(Path("x.db"), exists=False)
    assert database_lines(missing) == {"資料庫": ("尚未建立", C.GOLD)}


def test_lost_priority_and_broken_archive_are_errors():
    lines = database_lines(
        _status(
            archive="broken",
            archive_problem="觸發器遺失",
            priority=StoredPriority(problem="沒有紀錄"),
        )
    )
    assert lines["歷史封存"] == ("異常，已停止寫入：觸發器遺失", C.RED)
    assert lines["來源優先序"] == ("異常，已停止寫入：沒有紀錄", C.RED)


def test_program_lines_for_each_kind_of_build():
    source = program_lines(BuildInfo("source", "1.0.0"))
    assert source["版本"][0] == "v1.0.0 開發版" and "commit" not in source
    built = BuildInfo("packaged", "1.0.0", "a" * 40, True, "2026-12-27T00:00:00+00:00")
    lines = program_lines(built)
    assert lines["commit"][0] == f"{'a' * 40}（含未提交的變更）"
    assert lines["執行來源"][0] == "打包成品"
    unknown = program_lines(BuildInfo("unknown"))
    assert unknown["版本"][0].startswith("版本未知") and "commit" not in unknown


@pytest.fixture
def panel(monkeypatch):
    """背景工作立即執行；``panel.calls`` 記錄實際查詢資料庫的次數。"""
    calls = []
    state = {"signature": (Path("a.db"), 1), "error": None}

    def query(*, force=False):
        calls.append(force)
        if state["error"]:
            raise state["error"]
        return state["signature"], _status(state["signature"][0])

    monkeypatch.setattr(app_status, "database_status", query)
    monkeypatch.setattr(app_status, "database_signature", lambda: state["signature"])
    monkeypatch.setattr(
        app_status,
        "launch_page_operation",
        lambda _page, work, **_options: work() or True,
    )
    panel = AppStatusPanel()
    waiting = []

    def run_task(task):
        """和事件迴圈一樣依序執行：執行中排入的工作等目前這個結束。"""
        waiting.append(task)
        if len(waiting) > 1:
            return
        while waiting:
            asyncio.run(waiting[0]())
            waiting.pop(0)

    panel._test_page = SimpleNamespace(run_task=run_task, update=lambda *_a: None)
    panel.calls, panel.state = calls, state
    return panel


def _text(panel):
    return "\n".join(row.controls[1].value for row in panel.database.controls)


def test_refreshing_the_page_does_not_scan_again(panel):
    panel.refresh()
    assert panel.calls == []
    panel.did_mount()
    for _ in range(5):
        panel.refresh()
    assert panel.calls == [False] and "1,234" in _text(panel)

    panel.state["signature"] = (Path("a.db"), 2)
    panel.refresh()
    assert panel.calls == [False] and "重新檢查" in panel.note.value
    panel.check_btn.on_click(None)
    assert panel.calls == [False, True] and "檢查時間" in panel.note.value

    panel.state["signature"] = (Path("b.db"), 1)
    panel.refresh()
    assert len(panel.calls) == 3 and "b.db" in _text(panel)


def test_details_are_collapsed_and_the_summary_shows_the_states(panel):
    panel.did_mount()
    assert not panel.details.visible and panel.summary.color == C.MUTED
    for text in ("開發版", "資料庫 可以讀取", "保護清單 未啟用"):
        assert text in panel.summary.value
    panel.detail_btn.on_click(None)
    assert panel.details.visible
    panel.detail_btn.on_click(None)
    assert not panel.details.visible


def test_failed_check_is_unknown_and_can_be_retried(panel):
    panel.state["error"] = OSError("disk")
    panel.did_mount()
    assert "無法判定：disk" in panel.summary.value and panel.summary.color == C.RED
    assert "無法判定：disk" in _text(panel) and not panel.check_btn.disabled
    panel.state["error"] = None
    panel.check_btn.on_click(None)
    assert "無法判定" not in _text(panel)


def test_result_is_cached_until_a_file_changes(tmp_path, monkeypatch):
    path = tmp_path / "x.db"
    monkeypatch.setattr(
        service,
        "load_db_settings",
        lambda: SimpleNamespace(resolved_path=lambda: path),
    )
    calls = []
    monkeypatch.setattr(
        service.db_status, "read_status", lambda p: calls.append(p) or _status(p)
    )
    service.clear_status_cache()
    service.database_status()
    service.database_status()
    assert len(calls) == 1
    path.write_bytes(b"x")
    service.database_status()
    service.database_status(force=True)
    assert len(calls) == 3
    service.clear_status_cache()


def test_result_for_a_replaced_database_is_not_shown(panel, monkeypatch):
    """查詢 A 的期間設定換成 B：A 的結果不顯示，改查 B。"""
    shown = []

    def query(*, force=False):
        panel.calls.append(force)
        checked = panel.state["signature"]
        panel.state["signature"] = (Path("b.db"), 1)
        return checked, _status(checked[0])

    summarize = panel._summarize
    panel._summarize = lambda lines: (shown.append(_path(lines)), summarize(lines))
    monkeypatch.setattr(app_status, "database_status", query)
    panel.did_mount()
    assert shown == ["b.db"] and len(panel.calls) == 2


def _path(lines):
    return lines["資料庫路徑"][0]


def test_forced_check_during_another_check_runs_afterwards(panel):
    panel.did_mount()
    panel._busy = True
    panel.check(force=True)
    assert panel.calls == [False]
    panel._finish((panel.state["signature"], _status("a.db", entries=1)), None)
    assert panel.calls == [False, True] and "1,234" in _text(panel)


def test_applying_the_priority_refreshes_the_status(monkeypatch):
    banner = DbLocationBanner()
    checks = []
    monkeypatch.setattr(
        banner.status_panel, "check", lambda *, force=False: checks.append(force)
    )
    notice = banner.priority_notice
    notice._finish(None, None, notice._show_applied)
    assert checks == [True]
    notice._finish(None, OSError("x"), notice._show_preview)
    assert checks == [True]


def test_removed_backup_disappears_without_a_full_check(tmp_path, monkeypatch):
    path = tmp_path / "x.db"
    monkeypatch.setattr(
        service, "load_db_settings", lambda: SimpleNamespace(resolved_path=lambda: path)
    )
    found = ("old.bak", None)
    monkeypatch.setattr(
        service.db_status, "read_status", lambda p: _status(p, backup=found)
    )
    monkeypatch.setattr(service.db_status, "latest_backup", lambda _p: None)
    service.clear_status_cache()
    assert service.database_status()[1].backup == found
    assert service.database_status()[1].backup is None
    service.clear_status_cache()


def test_change_during_the_check_is_reported(panel, monkeypatch):
    """查詢期間同一個檔案有變動：結果照常顯示，但提醒重新檢查。"""

    def query(*, force=False):
        checked = panel.state["signature"]
        panel.state["signature"] = (checked[0], checked[1] + 1)
        return checked, _status(checked[0])

    monkeypatch.setattr(app_status, "database_status", query)
    panel.did_mount()
    assert "檢查期間資料庫有變動" in panel.note.value
    panel.refresh()
    assert "請重新檢查" in panel.note.value


def test_failed_check_is_repeated_after_the_database_changes(panel):
    panel.state["error"] = OSError("disk")
    panel.did_mount()
    panel.refresh()
    assert len(panel.calls) == 1  # 同一個資料庫不自動重試
    panel.state.update(signature=(Path("b.db"), 1), error=None)
    panel.refresh()
    assert len(panel.calls) == 2 and "b.db" in _text(panel)


def test_failure_for_a_replaced_database_is_not_shown(panel, monkeypatch):
    """查詢 A 失敗的期間設定換成 B：不顯示 A 的錯誤，改查 B。"""

    def query(*, force=False):
        panel.calls.append(force)
        if len(panel.calls) == 1:
            panel.state["signature"] = (Path("b.db"), 1)
            raise OSError("disk")
        return panel.state["signature"], _status("b.db")

    monkeypatch.setattr(app_status, "database_status", query)
    panel.did_mount()
    assert len(panel.calls) == 2
    assert "disk" not in panel.summary.value and "b.db" in _text(panel)


def test_unreadable_settings_do_not_block_later_checks(panel, monkeypatch):
    def broken():
        raise OSError("config")

    panel.state["error"] = OSError("config")
    with monkeypatch.context() as patch:
        patch.setattr(app_status, "database_signature", broken)
        panel.did_mount()
        assert "config" in _text(panel) and not panel.check_btn.disabled
    panel.state["error"] = None
    panel.refresh()
    assert "無法判定" not in _text(panel)
