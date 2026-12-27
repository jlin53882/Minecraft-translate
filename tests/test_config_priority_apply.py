"""設定頁：設定的來源優先順序和資料庫不同時，先預覽差異再套用。"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from app.services_impl import moddb_source_service as service
from app.views.config import priority_apply
from app.views.config.priority_apply import PriorityApplyNotice
from tests.entry_protection_support import dump, protect
from translation_tool.translation_db import KIND_LANG, ScanItem, TranslationDB
from translation_tool.translation_db.schema import SRC_AI, SRC_JAR_TW
from translation_tool.translation_db.settings import load_db_settings


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "p.db"
    db = TranslationDB(path)
    db.ingest("1.21.1", [ScanItem(KIND_LANG, "foo", "a", "Gear", "自帶")])
    with db._tx() as conn:
        conn.execute(
            "INSERT INTO translation (entry_id, source, zh_tw) VALUES (1,?,'機翻')",
            (SRC_AI,),
        )
        db._refresh(conn, [1])
    db.close()
    return path


@pytest.fixture
def configure(path, monkeypatch):
    """以指定的來源順序作為已儲存的設定。"""

    def apply(*names):
        config = {"translation_db": {"path": str(path), "priority": list(names)}}
        monkeypatch.setattr(
            service, "load_db_settings", lambda: load_db_settings(config)
        )
        return config

    return apply


@pytest.fixture
def notice(monkeypatch):
    """掛在頁面上的提示；背景工作在另一條執行緒跑完才返回。"""
    launched = []

    def launch(_page, target, **_options):
        thread = threading.Thread(target=target)
        launched.append(thread)
        thread.start()
        thread.join(30)
        return True

    monkeypatch.setattr(priority_apply, "launch_page_operation", launch)
    notice = PriorityApplyNotice()
    notice._test_page = SimpleNamespace(
        run_task=lambda task: asyncio.run(task()), update=lambda *_a: None
    )
    notice.launched = launched
    return notice


def _effective(path):
    db = TranslationDB(path, readonly=True)
    try:
        return db._q("SELECT zh_tw, source FROM effective")[0]
    finally:
        db.close()


def test_notice_only_shows_when_the_order_differs(path, configure, notice):
    configure()  # 沒有設定順序
    notice.refresh()
    assert not notice.visible
    configure("AI 機翻", "模組自帶繁中")
    before = dump(path)
    notice.refresh()
    assert notice.visible and not notice.apply_btn.visible
    assert "還沒有套用到資料庫" in notice.message.value
    assert dump(path) == before


def test_preview_then_apply_changes_the_database(path, configure, notice):
    configure("AI 機翻", "模組自帶繁中")
    notice.refresh()
    before = dump(path)

    notice._on_preview()
    assert dump(path) == before
    assert "1 筆改用其他來源" in notice.detail.value
    assert "自帶 → 機翻" in notice.detail.value
    assert notice.apply_btn.visible

    notice._on_apply()
    assert _effective(path) == ("機翻", SRC_AI)
    assert "已套用" in notice.message.value
    assert len(notice.launched) == 2  # 兩次都在背景執行
    assert not notice.apply_btn.visible
    notice.refresh()
    assert not notice.visible


def test_apply_after_the_data_changed_is_refused(path, configure, notice):
    configure("AI 機翻", "模組自帶繁中")
    notice._on_preview()
    db = TranslationDB(path)
    db.ingest("1.21.1", [ScanItem(KIND_LANG, "foo", "b", "Rod", "桿")])
    db.close()
    before = dump(path)
    notice._on_apply()
    assert "沒有套用任何變更" in notice.detail.value
    assert not notice.apply_btn.visible
    assert dump(path) == before


def test_apply_after_the_settings_changed_is_refused(path, configure):
    configure("AI 機翻", "模組自帶繁中")
    preview = service.preview_configured_priority()
    configure("人工", "AI 機翻")
    with pytest.raises(ValueError, match="設定已經改變"):
        service.apply_configured_priority(preview)
    assert _effective(path) == ("自帶", SRC_JAR_TW)


def test_protected_entry_refuses_the_whole_change(path, configure, notice):
    assert protect(path, [1]) == 0
    configure("AI 機翻", "模組自帶繁中")
    notice._on_preview()
    before = dump(path)
    notice._on_apply()
    assert "條目 1 " in notice.detail.value
    assert dump(path) == before


def test_saving_registers_new_names_without_changing_the_order(path, configure):
    config = configure("新來源", "AI 機翻")
    service.register_configured_sources(config)
    settings = load_db_settings(config)
    assert settings.source_catalog.custom_codes == (100,)
    assert settings.configured_priority[:2] == (100, SRC_AI)
    assert settings.priority[-1] == 100
    assert _effective(path) == ("自帶", SRC_JAR_TW)


def test_missing_database_shows_nothing(tmp_path, monkeypatch):
    config = {"translation_db": {"path": str(tmp_path / "x.db"), "priority": ["人工"]}}
    monkeypatch.setattr(service, "load_db_settings", lambda: load_db_settings(config))
    notice = PriorityApplyNotice()
    notice.refresh()
    assert not notice.visible
    service.register_configured_sources(config)
    assert not (tmp_path / "x.db").exists()


def test_closing_application_leaves_the_notice_usable(path, configure, monkeypatch):
    configure("AI 機翻", "模組自帶繁中")
    monkeypatch.setattr(priority_apply, "launch_page_operation", lambda *a, **k: False)
    notice = PriorityApplyNotice()
    notice._on_preview()
    assert "正在關閉" in notice.detail.value
    assert not notice.preview_btn.disabled
