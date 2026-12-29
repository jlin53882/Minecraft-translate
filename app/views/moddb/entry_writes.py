"""條目校對的寫入流程：手動儲存、還原，以及寫入後的畫面重整。

資料庫寫入一律在背景執行緒做，結果才排回畫面執行緒套用；畫面執行緒不碰資料庫。
沒有背景排程的頁面（單元測試）則依序同步執行，行為相同。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.services_impl.moddb_format_diff_service import (
    analyze_format_diagnostics,
    compare_source_pair,
)
from app.services_impl.moddb_service import ANY_LOCALE, RevertChanged, RevertTicket
from app.services_impl.moddb_translate_drafts import is_from
from app.tasks.operation_registry import (
    CancellationPolicy,
    CommitPolicy,
    DurabilityPolicy,
    ShutdownPolicy,
    launch_page_operation,
)
from app.ui.design import C
from app.ui.page_post import has_background_scheduler, post_to_ui
from app.ui.snack import show_snack
from app.ui.update_scope import update_regions
from app.views.moddb.editor_save_state import shadowed_versions, shadowing_source
from translation_tool.utils.log_unit import log_exception, log_info, log_warning

ACTOR = "使用者"

DATABASE_CHANGED_MESSAGE = (
    "資料庫已經換成另一個檔案，沒有儲存；輸入內容仍保留在這裡，請重新整理後再確認。"
)
OTHER_ENTRY_DRAFT_MESSAGE = (
    "輸入框裡預填的機翻譯文屬於另一個條目或另一段原文，沒有儲存；"
    "輸入內容仍保留在這裡，請重新選取這個條目後再處理。"
)


def run_write(
    page,
    work: Callable[[], Any],
    apply: Callable[[Any, BaseException | None], None],
    *,
    name: str,
    owner: str,
    label: str,
    on_failure: Callable[[], None] | None = None,
) -> bool:
    """在背景執行寫入 ``work()``，把 ``(結果, 例外)`` 排回畫面執行緒交給 ``apply``。

    回傳是否已受理；應用程式正在關閉（或無法啟動）時回傳 False，``apply`` 不會被呼叫。
    沒有背景排程的頁面直接同步執行。例外不會往外丟：由 ``apply`` 依型別顯示錯誤。
    """

    def call() -> tuple[Any, BaseException | None]:
        try:
            return work(), None
        except Exception as exc:  # noqa: BLE001 - worker 邊界：交給 apply 顯示
            return None, exc

    if not has_background_scheduler(page):
        value, error = call()
        apply(value, error)
        return True

    def in_worker() -> None:
        value, error = call()
        post_to_ui(page, apply, value, error, label=label, on_failure=on_failure)

    try:
        launched = launch_page_operation(
            page,
            in_worker,
            name=name,
            owner=owner,
            cancellation=CancellationPolicy.NON_CANCELLABLE,
            commit=CommitPolicy.ATOMIC,
            durability=DurabilityPolicy.USER_ACTION,
            shutdown=ShutdownPolicy.ALLOW_TO_FINISH,
        )
    except Exception:  # noqa: BLE001 - 無法啟動：讓呼叫端恢復畫面
        log_exception(f"{name}無法啟動")
        return False
    return launched is not False


def after_data_change(panel, message: str | None = None) -> bool:
    """寫入完成後重整畫面：維持頁碼、捲動位置與選取位置，並通知上層使其他快照失效。

    有上層（``on_changed``）時，清單只由上層的快照重載一次：有背景排程時交給背景快照
    （``on_changed`` 會觸發並顯示載入中提示），``message`` 會在新快照套用後顯示在編輯區；
    沒有背景排程時上層同步刷新，目前條目若已不在清單中就改選同位置的下一筆。
    沒有上層的面板自己重載目前頁。
    回傳是否已交給背景快照（True 時編輯區會由快照重畫，呼叫端不必再更新）。
    """
    background = has_background_scheduler(panel._page) and panel._on_changed is not None
    if panel._on_changed is None:
        panel.reload_page_in_place()
        _show_message(panel, message)
    elif background:
        panel.prepare_reload_after_change(message)
        panel._on_changed()
    else:
        selected_index = panel._selected_index()
        entry_id = panel.selected.id if panel.selected is not None else None
        panel._notify_changed(keep_scroll=True)
        _select_next_if_gone(panel, entry_id, selected_index)
        _show_message(panel, message)
    if not background:
        panel._safe_update()
    return background


def _show_message(panel, message: str | None) -> None:
    if message and panel.selected is not None:
        panel.saved_text.value = message


def _select_next_if_gone(panel, entry_id, selected_index) -> None:
    if (
        entry_id is None
        or selected_index is None
        or not panel.rows
        or any(row.id == entry_id for row in panel.rows)
    ):
        return
    panel.select(panel.rows[min(selected_index, len(panel.rows) - 1)].id)


# ---------------------------------------------------------------- 手動儲存
def blocking_format_issues(entry, text: str) -> list[str]:
    """需要二次確認的格式問題。

    外語來源條目另有推定英文原文時，只有兩個依據都指出的問題才算（``compare_source_pair``）；
    只有一邊指出的差異在編輯區列為提示，不要求確認。
    """
    if entry.check_source is not None:
        pair = compare_source_pair(
            entry.en_us, entry.check_source, text, kind=entry.kind
        )
        return list(pair.shared.values()) if pair is not None else []
    result = analyze_format_diagnostics(entry.en_us, text, kind=entry.kind)
    return [*result.legacy_messages, *result.extra_guide_issues]


def needs_format_ack(panel, entry, text: str, action: str = "save") -> str | None:
    """譯文與原文的特殊字元不一致時，要求使用者對「同一段文字」再按一次才放行。

    ``action`` 區分是「儲存」還是「審核」：兩個動作各自確認，不會因為先前對其中一個按過就放行另一個。
    回傳要顯示的提醒文字；沒有問題、或同一段文字已經確認過時回傳 None。
    人工編輯不強制擋下（使用者可能刻意調整），但不能在沒注意到的情況下存入或審核。
    """
    if not entry.en_us or not text.strip():
        panel._format_ack = None
        return None
    issues = blocking_format_issues(entry, text)
    if not issues:
        panel._format_ack = None
        return None
    # 比對依據（外語原文與推定英文）改變時先前的確認不沿用
    ack = (action, entry.id, text, entry.en_us, entry.check_source)
    if panel._format_ack == ack:
        panel._format_ack = None  # 已確認：這一次放行
        return None
    panel._format_ack = ack
    detail = "、".join(issues[:3])
    return (
        "譯文與原文的特殊字元不一致"
        + (f"（{detail}）" if detail else "")
        + "；確定要這樣處理，請再按一次"
    )


def identity_of(entry) -> tuple[str, ...]:
    """寫入前核對用的條目身分：編號在條目刪除後會給別的條目使用。"""
    return entry.kind, entry.mc_version, entry.mod_id, entry.key


def save_entry(panel) -> None:
    entry, db = panel.selected, panel.db()
    text = panel.pending_text()
    if entry is None or db is None or not text or panel._save_running:
        return
    identity, machine = panel._database_identity(db), panel._prefill
    # 內容相同的另一份資料庫有一樣的編號與原文，條目身分看不出差別
    same_database = panel._db_identity in (None, identity) and (
        machine is None or is_from(machine, identity)
    )
    if not same_database:
        warning = DATABASE_CHANGED_MESSAGE
    elif machine is not None and not machine.fits(entry):
        warning = OTHER_ENTRY_DRAFT_MESSAGE
    else:
        warning = panel._editor_drafts.take_source_warning(
            entry, text
        ) or needs_format_ack(panel, entry, text)
    if warning:
        panel.saved_text.value = warning
        update_regions(panel.saved_text)
        return
    flagged_batch = panel._flagged_batch
    propagate = bool(panel.sync_row.value)
    panel._save_running = True
    panel.save_btn.disabled = True
    panel.saved_text.value = "正在儲存並同步其他版本…" if propagate else "正在儲存…"
    update_regions(panel.save_btn, panel.saved_text)

    def work():
        done = db.save_manual(
            entry.id,
            text,
            actor=ACTOR,
            propagate=propagate,
            identity=identity_of(entry),
            en_us=entry.en_us,
            source_locale=ANY_LOCALE if machine is None else machine.source_locale,
        )
        # 來源優先序檢查也要讀資料庫，一併在背景做完
        shadow = shadowing_source(db, entry.id, text)
        held_back = shadowed_versions(db, done, entry.id, text)
        return done, shadow, held_back

    def apply(value, error) -> None:
        done, shadow, held_back = value if value is not None else (None, None, [])
        panel._apply_save_result(
            db,
            entry,
            text,
            done,
            error,
            flagged_batch,
            source_info=(shadow, held_back),
        )

    launched = run_write(
        panel._page,
        work,
        apply,
        name="Mod 資料庫手動儲存",
        owner="moddb-manual-save",
        label="Mod 資料庫儲存結果",
        on_failure=lambda: setattr(panel, "_save_running", False),
    )
    if not launched:
        panel._save_running = False
        panel.saved_text.value = ""
        show_snack(panel._page, "儲存無法啟動，或應用程式正在關閉。", C.GOLD)
        panel._update_impact()
        panel._flush_editor()


# ---------------------------------------------------------------- 還原
def show_revert_problem(page, error: BaseException, action: str) -> None:
    """還原沒有執行的原因：資料和畫面上的不同時照原文說明，其他錯誤請使用者看後台記錄。"""
    if isinstance(error, RevertChanged):
        log_warning(str(error))
        show_snack(page, str(error), C.GOLD)
        return
    show_snack(page, f"{action}失敗：{error}；詳情見後台 log", C.RED)


def try_revert(db, ticket: RevertTicket, name: str) -> tuple[int | None, Any]:
    """在 worker 還原 ``ticket`` 的整個批次，回傳（還原筆數, 錯誤）；``name`` 是後台記錄用的操作名稱。"""
    try:
        return db.revert_update(ticket), None
    except RevertChanged as exc:  # 沒有寫入，原因直接給使用者看
        return None, exc
    except Exception as exc:  # noqa: BLE001 - worker 邊界：交給畫面顯示
        log_exception(f"{name}：還原失敗，batch={ticket}")
        return None, exc


def revert_update(panel, ticket: RevertTicket) -> None:
    """還原記錄卡上的那一次更新（含同一批次的其他條目）；``ticket`` 是顯示記錄時取得的。"""
    db = panel.db()
    if db is None:
        return
    update_regions(panel.history_card)

    def apply(value, launch_error) -> None:
        count, error = value if value is not None else (None, launch_error)
        if error is not None:
            show_revert_problem(panel._page, error, "還原")
            return
        log_info(f"Mod 資料庫還原：batch={ticket}，還原 {count} 筆")
        after_data_change(panel)  # 先交出背景重載請求，再顯示提示
        show_snack(panel._page, f"已還原 {count:,} 筆", C.EM)

    run_write(
        panel._page,
        lambda: try_revert(db, ticket, "Mod 資料庫"),
        apply,
        name="Mod 資料庫還原",
        owner="moddb-revert",
        label="Mod 資料庫還原結果",
    )
