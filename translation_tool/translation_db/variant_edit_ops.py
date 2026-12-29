"""``TranslationDB`` 的其他原文操作介面：交易、共用優先序與 ``variant_edits`` 的接合。"""

from __future__ import annotations

from dataclasses import dataclass

from translation_tool.translation_db.schema import rank_sql
from translation_tool.translation_db.variant_edits import (
    ExpectedState,
    SaveOutcome,
    VariantHistoryRow,
    VariantSuggestion,
    VariantTarget,
    delete,
    history,
    revert,
    revertible_ids,
    save,
    set_review,
    state_digest,
    suggestions,
)


@dataclass(frozen=True)
class VariantDetail:
    """編輯區選取一份其他原文時需要的附加資料。"""

    history: list[VariantHistoryRow]
    revertible: set[int]
    suggestions: list[VariantSuggestion]
    stamp: tuple[str, str]  # 讀取時的資料庫與這份原文的狀態摘要，還原記錄時核對


class VariantEditsMixin:
    """需要主類別提供 ``_tx``、``_read_transaction``、``_conn``、``_stored_priority``、``_priority_parts``、
    ``_database_identity``。"""

    def variant_detail(self, variant_id: int) -> VariantDetail:
        """一份其他原文的操作記錄與參考譯文（只讀）。"""
        with self._read_transaction():  # 狀態摘要要和顯示的記錄來自同一份資料
            group, rank = self._priority_parts(self._stored_priority(self._conn))
            records = history(self._conn, variant_id)
            return VariantDetail(
                records,
                revertible_ids(self._conn, variant_id, records),
                suggestions(self._conn, variant_id, group, rank),
                (
                    self._database_identity(),
                    state_digest(self._conn, variant_id) if records else "",
                ),
            )

    def save_variant_translation(
        self,
        target: VariantTarget,
        text: str,
        expected: ExpectedState,
        *,
        actor: str = "",
    ) -> SaveOutcome:
        """儲存一份其他原文的人工譯文（原樣保存，不修剪空白與換行）。"""
        with self._tx(bump_generation_on_noop=False) as conn:
            priority = self._stored_priority(conn)
            group, rank = self._priority_parts(priority)

            def rank_of(source: int) -> int:
                return conn.execute(
                    f"SELECT {rank_sql(priority, '?1')}", (source,)
                ).fetchone()[0]

            return save(conn, target, text, expected, group, rank, rank_of, actor=actor)

    def review_variant_translation(
        self,
        target: VariantTarget,
        expected: ExpectedState,
        *,
        reviewed: bool = True,
        actor: str = "",
    ) -> None:
        """審核或解除審核一份其他原文的生效譯文。"""
        with self._tx(bump_generation_on_noop=False) as conn:
            group, rank = self._priority_parts(self._stored_priority(conn))
            set_review(conn, target, reviewed, expected, group, rank, actor=actor)

    def revert_variant_history(
        self,
        target: VariantTarget,
        record: VariantHistoryRow,
        stamp: tuple[str, str],
        *,
        actor: str = "",
    ) -> int:
        """還原其他原文的一次操作，回傳還原的列數；``record`` 與 ``stamp`` 取自 ``VariantDetail``。"""
        database, state = stamp
        with self._tx(bump_generation_on_noop=False) as conn:
            if self._database_identity() != database:
                raise ValueError("資料庫已經切換或更換，沒有還原。請重新整理後再操作")
            return revert(conn, target, record, state, actor=actor)

    def delete_variant(self, target: VariantTarget) -> None:
        """刪除一份其他原文（含譯文與記錄；之後掃描到同一段原文會重新登記）。"""
        with self._tx(bump_generation_on_noop=False) as conn:
            delete(conn, target)
