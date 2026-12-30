"""資料庫掃描迭代留下的路徑別名清理。

舊版掃描器可能把 ``_en_us``／``en_us_0`` 語系目錄留在指南鍵值，
新版掃描器則把它們正規化成同一個檔案鍵。本模組只處理高信心的別名：
同版本、同類型、同模組、同原文，而且翻譯來源沒有衝突；其餘候選只列為
需要人工判斷，不會被自動合併。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from translation_tool.translation_db.history_chain import (
    content,
    has_revision,
    renumber_note,
    write_ranks,
)
from translation_tool.translation_db.history_retention import prune_history_for_entries
from translation_tool.translation_db.identity import canonical_entry_key
from translation_tool.translation_db.operation_progress import (
    OperationProgress,
    ProgressCallback,
)
from translation_tool.translation_db.schema import KIND_GUIDE, KIND_PATCHOULI
from translation_tool.translation_db.variants import VARIANT_TABLES, content_fingerprint
from translation_tool.translation_db.variants import merge_into as merge_variants

_CHUNK = 500
_MERGE_KINDS = frozenset({KIND_GUIDE, KIND_PATCHOULI})
_BATCH_FORMAT = "mod-db-duplicate-merge-v1"
# 各操作的階段名稱（階段數固定，畫面才能誠實顯示「第 n／N 階段」）
_SCAN_PHASES = ("查詢候選條目",)
_PREVIEW_PHASES = ("查詢候選條目", "計算條目狀態")
_APPLY_PHASES = (
    "重新查詢候選條目",
    "計算條目狀態",
    "查詢要備份的候選條目",
    "備份快照",
    "合併重複條目",
    "計算合併後狀態",
)
_REVERT_PHASES = ("復原重複鍵合併",)


class DuplicatePlanChanged(ValueError):
    """重複候選在預覽後變動，必須重新掃描／預覽。"""


@dataclass(frozen=True)
class DuplicateEntry:
    entry_id: int
    key: str
    en_us: str
    effective_zh_tw: str
    effective_source: int | None
    translation_count: int
    history_count: int


@dataclass(frozen=True)
class DuplicateGroup:
    kind: str
    mc_version: str
    mod_id: str
    canonical_key: str
    entries: tuple[DuplicateEntry, ...]
    safe: bool
    reason: str

    @property
    def group_id(self) -> str:
        value = (
            f"{self.kind}\x1f{self.mc_version}\x1f{self.mod_id}\x1f{self.canonical_key}"
        )
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]

    @property
    def duplicate_count(self) -> int:
        return max(0, len(self.entries) - 1)


@dataclass
class DuplicateMergePlan:
    version: str
    candidates: list[DuplicateGroup] = field(default_factory=list)
    valid_groups: list[DuplicateGroup] = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)
    token: str = ""
    batch_id: str = ""
    mod_id: str | None = None
    kind: str | None = None

    @property
    def group_count(self) -> int:
        return len(self.valid_groups)

    @property
    def duplicate_count(self) -> int:
        return sum(group.duplicate_count for group in self.valid_groups)


@dataclass(frozen=True)
class DuplicateMergeBatchInfo:
    batch_id: str
    version: str
    created_at: str
    group_count: int
    entry_count: int
    reverted_at: str | None

    @property
    def complete(self) -> bool:
        return bool(self.reverted_at)


@dataclass
class DuplicateRevertResult:
    restored_groups: int = 0
    pending_groups: int = 0
    conflicts: list[str] = field(default_factory=list)
    complete: bool = True


def _chunks(values: list[int]):
    for start in range(0, len(values), _CHUNK):
        yield values[start : start + _CHUNK]


def _marks(count: int) -> str:
    return ",".join("?" for _ in range(count))


def _normal_text(value: str) -> str:
    return str(value).replace("\r\n", "\n").replace("\r", "\n")


def _entry_payload(group: DuplicateGroup) -> list[Any]:
    return [
        [entry.entry_id, entry.key, _normal_text(entry.en_us)]
        for entry in group.entries
    ]


def _group_payload(group: DuplicateGroup) -> dict[str, Any]:
    return {
        "id": group.group_id,
        "kind": group.kind,
        "version": group.mc_version,
        "mod": group.mod_id,
        "canonical_key": group.canonical_key,
        "safe": group.safe,
        "reason": group.reason,
        "entries": _entry_payload(group),
    }


def _token(
    candidates: list[DuplicateGroup],
    states: dict[int, str],
    *,
    version: str,
    mod_id: str | None,
    kind: str | None,
) -> str:
    payload = {
        "scope": {"version": version, "mod": mod_id, "kind": kind},
        "candidates": [
            {
                **_group_payload(group),
                "state": [states.get(entry.entry_id, "") for entry in group.entries],
            }
            for group in candidates
        ],
    }
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class DuplicateCleanupMixin:
    """TranslationDB 的路徑別名掃描、合併與復原方法。"""

    def duplicate_candidates(
        self,
        version: str,
        *,
        mod_id: str | None = None,
        kind: str | None = None,
        progress: ProgressCallback | None = None,
    ) -> list[DuplicateGroup]:
        """列出指定範圍中可能是同一來源檔的重複條目。只讀、不合併。

        ``progress(PhaseProgress)`` 回報單一階段：以範圍內的條目數計（譯文數、歷史數、譯文內容三輪查詢）。
        """
        tracker = OperationProgress(progress, _SCAN_PHASES)
        groups = self._scan_duplicate_candidates(version, mod_id, kind, tracker)
        tracker.finish()
        return groups

    def _scan_duplicate_candidates(
        self,
        version: str,
        mod_id: str | None,
        kind: str | None,
        tracker: OperationProgress,
        phase: int = 1,
    ) -> list[DuplicateGroup]:
        if kind is not None and kind not in _MERGE_KINDS:
            return []
        clauses = ["e.mc_version=?", "e.kind IN (?,?)"]
        params: list[str] = [version, KIND_GUIDE, KIND_PATCHOULI]
        if mod_id:
            clauses.append("e.mod_id=?")
            params.append(mod_id)
        if kind:
            clauses.append("e.kind=?")
            params.append(kind)
        rows = self._q(
            "SELECT e.id, e.kind, e.mc_version, e.mod_id, e.key, e.en_us, "
            "COALESCE(f.zh_tw, ''), f.source "
            "FROM entry e LEFT JOIN effective f ON f.entry_id=e.id "
            "WHERE " + " AND ".join(clauses),
            params,
        )
        if not rows:
            return []
        ids = [int(row[0]) for row in rows]
        with tracker.phase(phase, 3 * len(ids)):
            translation_counts = self._duplicate_counts("translation", ids, tracker)
            history_counts = self._duplicate_counts("history", ids, tracker)
            translations = self._duplicate_translations(ids, tracker)
        grouped: dict[tuple[str, str, str], list[DuplicateEntry]] = defaultdict(list)
        for row in rows:
            entry = DuplicateEntry(
                int(row[0]),
                row[4],
                row[5],
                row[6],
                int(row[7]) if row[7] is not None else None,
                translation_counts.get(int(row[0]), 0),
                history_counts.get(int(row[0]), 0),
            )
            grouped[(row[1], row[3], canonical_entry_key(row[1], row[4]))].append(entry)
        candidates = []
        for (group_kind, group_mod_id, canonical), entries in grouped.items():
            if len(entries) < 2:
                continue
            entries.sort(key=lambda item: item.entry_id)
            same_text = (
                bool(entries[0].en_us.strip())
                and len({_normal_text(item.en_us) for item in entries}) == 1
            )
            conflict = _has_translation_conflict(
                [translations.get(item.entry_id, ()) for item in entries]
            )
            safe = same_text and not conflict
            reason = (
                "same_original"
                if safe
                else "translation_conflict"
                if same_text
                else "different_original"
            )
            candidates.append(
                DuplicateGroup(
                    group_kind,
                    version,
                    group_mod_id,
                    canonical,
                    tuple(entries),
                    safe,
                    reason,
                )
            )
        return sorted(
            candidates,
            key=lambda group: (group.kind, group.mod_id, group.canonical_key),
        )

    def preview_duplicate_cleanup(
        self,
        version: str,
        *,
        mod_id: str | None = None,
        kind: str | None = None,
        progress: ProgressCallback | None = None,
    ) -> DuplicateMergePlan:
        """掃描高信心別名並產生 token；不寫入資料庫。"""
        tracker = OperationProgress(progress, _PREVIEW_PHASES)
        with self._read_snapshot():
            plan = self._duplicate_plan(version, tracker, mod_id=mod_id, kind=kind)
        tracker.finish()
        return plan

    def apply_duplicate_cleanup(
        self,
        version: str,
        expected_token: str,
        *,
        mod_id: str | None = None,
        kind: str | None = None,
        progress: ProgressCallback | None = None,
    ) -> DuplicateMergePlan:
        """在單一交易內合併高信心別名，並保存完整快照供復原。

        ``progress`` 在交易內由同一個執行緒呼叫（不拆交易），callback 必須只排程、不可動畫面；
        分六個階段（重新查詢、算指紋、查詢要備份的候選、備份快照、合併、合併後指紋），
        各階段各自從 0 計到該階段的筆數。
        """
        tracker = OperationProgress(progress, _APPLY_PHASES)
        with self._tx(keep_review=True):
            plan = self._duplicate_plan(version, tracker, mod_id=mod_id, kind=kind)
            if not expected_token or plan.token != expected_token:
                raise DuplicatePlanChanged("重複候選已變動，請重新掃描與預覽")
            if not plan.valid_groups:
                tracker.finish()
                return plan
            ids = [
                entry.entry_id for group in plan.valid_groups for entry in group.entries
            ]
            snapshots = self._duplicate_snapshots(ids, tracker)
            history_floor = self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM history"
            ).fetchone()[0]
            tracker.begin(5, plan.duplicate_count)
            batch_groups = []
            for group in plan.valid_groups:
                survivor = _choose_survivor(group)
                duplicate_ids = [
                    entry.entry_id
                    for entry in group.entries
                    if entry.entry_id != survivor.entry_id
                ]
                self._merge_history_rows(
                    survivor.entry_id, duplicate_ids, history_floor
                )
                for duplicate_id in duplicate_ids:
                    self._merge_duplicate_entry(survivor.entry_id, duplicate_id)
                    tracker.tick()
                batch_groups.append(
                    {
                        "id": group.group_id,
                        "survivor_id": survivor.entry_id,
                        "entry_ids": [entry.entry_id for entry in group.entries],
                        "identities": [
                            [group.kind, version, group.mod_id, entry.key]
                            for entry in group.entries
                        ],
                        "archive_bounds": self._archive_bounds(),
                    }
                )
            tracker.complete()
            self._refresh(
                self._conn,
                [item["survivor_id"] for item in batch_groups],
            )
            # 併入的歷史可能超出保留筆數：先整理再算指紋，否則提交時才整理會讓還原誤判成已被改動
            prune_history_for_entries(self._conn, history_floor)
            with tracker.phase(6, len(batch_groups)):
                after = self._duplicate_states(
                    [item["survivor_id"] for item in batch_groups], tracker
                )
            for item in batch_groups:
                item["after_state"] = after[item["survivor_id"]]
            plan.batch_id = uuid.uuid4().hex
            payload = {
                "format": _BATCH_FORMAT,
                "version": version,
                "groups": batch_groups,
                "snapshots": snapshots,
                "restored_groups": [],
            }
            self._conn.execute(
                "INSERT INTO duplicate_merge_batch "
                "(id, mc_version, created_at, group_count, entry_count, payload) "
                "VALUES (?,?,?,?,?,?)",
                (
                    plan.batch_id,
                    version,
                    datetime.now(UTC).isoformat(timespec="seconds"),
                    len(batch_groups),
                    plan.duplicate_count,
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
        tracker.finish()
        return plan

    def duplicate_merge_batches(self) -> list[DuplicateMergeBatchInfo]:
        rows = self._q(
            "SELECT id, mc_version, created_at, group_count, entry_count, reverted_at "
            "FROM duplicate_merge_batch ORDER BY created_at DESC"
        )
        return [DuplicateMergeBatchInfo(*row) for row in rows]

    def revert_duplicate_cleanup(
        self, batch_id: str, *, progress: ProgressCallback | None = None
    ) -> DuplicateRevertResult:
        """只在合併後 survivor 未被改動時復原；有新修改就保留並報告衝突。

        ``progress`` 以批次內的組數為單位，在交易內呼叫（不拆交易），callback 必須只排程。
        """
        tracker = OperationProgress(progress, _REVERT_PHASES)
        with self._tx(keep_review=True):
            row = self._conn.execute(
                "SELECT payload, reverted_at FROM duplicate_merge_batch WHERE id=?",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise ValueError("找不到重複合併紀錄")
            if row[1]:
                raise ValueError("這次重複合併已經還原過了")
            payload = json.loads(row[0])
            restored = set(payload.get("restored_groups", []))
            result = DuplicateRevertResult()
            tracker.begin(1, len(payload["groups"]))
            for group in payload["groups"]:
                tracker.tick()
                if group["id"] in restored:
                    continue
                survivor_id = int(group["survivor_id"])
                if (
                    self._duplicate_states([survivor_id]).get(survivor_id)
                    != group["after_state"]
                ):
                    result.conflicts.append(group["id"])
                    continue
                if self._duplicate_identities_reappeared(
                    group["identities"], survivor_id
                ):
                    result.conflicts.append(group["id"])
                    continue
                snapshot = payload["snapshots"][group["id"]]
                self._delete_entry_with_source_changes(survivor_id)
                records = [
                    dict(zip(snapshot["entry"]["columns"], values, strict=True))
                    for values in snapshot["entry"]["rows"]
                ]
                entry_map = self._insert_rows(
                    "entry",
                    snapshot["entry"]["columns"],
                    [
                        [record[column] for column in snapshot["entry"]["columns"]]
                        for record in records
                    ],
                )
                self._restore_children(snapshot, entry_map, records)
                restored.add(group["id"])
                result.restored_groups += 1
            payload["restored_groups"] = sorted(restored)
            result.pending_groups = len(payload["groups"]) - len(restored)
            result.complete = result.pending_groups == 0
            self._conn.execute(
                "UPDATE duplicate_merge_batch SET payload=?, reverted_at=? WHERE id=?",
                (
                    json.dumps(payload, ensure_ascii=False),
                    datetime.now(UTC).isoformat(timespec="seconds")
                    if result.complete
                    else None,
                    batch_id,
                ),
            )
        tracker.finish()
        return result

    def _duplicate_plan(
        self,
        version: str,
        tracker: OperationProgress,
        *,
        mod_id: str | None = None,
        kind: str | None = None,
    ) -> DuplicateMergePlan:
        candidates = self._scan_duplicate_candidates(version, mod_id, kind, tracker)
        valid = [group for group in candidates if group.safe]
        skipped = Counter(group.reason for group in candidates if not group.safe)
        ids = [entry.entry_id for group in candidates for entry in group.entries]
        with tracker.phase(2, len(ids)):
            states = self._duplicate_states(ids, tracker)
        return DuplicateMergePlan(
            version,
            candidates,
            valid,
            skipped,
            _token(
                candidates,
                states,
                version=version,
                mod_id=mod_id,
                kind=kind,
            ),
            mod_id=mod_id,
            kind=kind,
        )

    def _duplicate_counts(
        self, table: str, ids: list[int], progress: OperationProgress | None = None
    ) -> dict[int, int]:
        counts: dict[int, int] = {}
        for chunk in _chunks(ids):
            marks = _marks(len(chunk))
            rows = self._q(
                f"SELECT entry_id, COUNT(*) FROM {table} "
                f"WHERE entry_id IN ({marks}) GROUP BY entry_id",
                chunk,
            )
            counts.update({int(entry_id): int(count) for entry_id, count in rows})
            if progress is not None:
                progress.tick(len(chunk))
        return counts

    def _duplicate_translations(
        self, ids: list[int], progress: OperationProgress | None = None
    ) -> dict[int, list[tuple]]:
        found: dict[int, list[tuple]] = defaultdict(list)
        for chunk in _chunks(ids):
            marks = _marks(len(chunk))
            for row in self._q(
                f"SELECT entry_id, source, zh_tw, zh_cn FROM translation "
                f"WHERE entry_id IN ({marks})",
                chunk,
            ):
                found[int(row[0])].append(row[1:])
            if progress is not None:
                progress.tick(len(chunk))
        return found

    def _duplicate_snapshots(
        self, ids: list[int], tracker: OperationProgress | None = None
    ) -> dict[str, Any]:
        snapshots: dict[str, Any] = {}
        tracker = tracker or OperationProgress(None)
        groups = self.duplicate_candidates_for_ids(ids, tracker=tracker, phase=3)
        with tracker.phase(4, sum(len(group.entries) for group in groups)):
            for group in groups:
                group_ids = [entry.entry_id for entry in group.entries]
                snapshots[group.group_id] = self._snapshot_entries(group_ids)
                tracker.tick(len(group_ids))
        return snapshots

    def _duplicate_states(
        self, ids: list[int], progress: OperationProgress | None = None
    ) -> dict[int, str]:
        """只納入合併安全性相關欄位，排除可由 trigger 重算的衍生欄位。"""
        states: dict[int, str] = {}
        for entry_id in ids:
            if progress is not None:
                progress.tick()
            snapshot = self._snapshot_entries([entry_id])
            parts: dict[str, list[list[Any]]] = {}
            for table, data in snapshot.items():
                if table in VARIANT_TABLES:
                    continue  # 其他原文另用「內容」判斷（見下方），不含編號與 last_seen
                columns = list(data["columns"])
                drop = {
                    "qflags",
                    "diff",
                    "upd",
                    "mc_version" if table == "effective" else "__never__",
                }
                keep = [
                    index for index, column in enumerate(columns) if column not in drop
                ]
                rows = [[row[index] for index in keep] for row in data["rows"]]
                parts[table] = sorted(rows, key=lambda row: repr(row))
            other_originals = content_fingerprint(snapshot)
            if other_originals:
                # 只有真的有其他原文時才納入：沒有時指紋與還沒有這兩張表時完全相同，
                # 舊批次照常可還原；合併後才新增的其他原文譯文會被視為保留條目已被改動
                parts["variants"] = other_originals
            encoded = json.dumps(parts, ensure_ascii=False, sort_keys=True)
            states[int(entry_id)] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        return states

    def duplicate_candidates_for_ids(
        self,
        ids: list[int],
        *,
        tracker: OperationProgress | None = None,
        phase: int = 1,
    ) -> list[DuplicateGroup]:
        wanted = set(ids)
        groups = self.duplicate_candidates_for_version_ids(
            ids, tracker=tracker, phase=phase
        )
        return [
            group
            for group in groups
            if wanted.issuperset(entry.entry_id for entry in group.entries)
        ]

    def duplicate_candidates_for_version_ids(
        self,
        ids: list[int],
        *,
        tracker: OperationProgress | None = None,
        phase: int = 1,
    ) -> list[DuplicateGroup]:
        if not ids:
            return []
        versions = self._q(
            f"SELECT DISTINCT mc_version FROM entry WHERE id IN ({_marks(len(ids))})",
            ids,
        )
        return [
            group
            for (version,) in versions
            for group in self._scan_duplicate_candidates(
                version, None, None, tracker or OperationProgress(None), phase
            )
        ]

    def _merge_duplicate_entry(self, survivor_id: int, duplicate_id: int) -> None:
        self._merge_translation_rows(survivor_id, duplicate_id)
        self._copy_source_changes(survivor_id, duplicate_id)
        merge_variants(self._conn, survivor_id, duplicate_id)
        self._delete_entry_with_source_changes(duplicate_id)

    def _merge_translation_rows(self, survivor_id: int, duplicate_id: int) -> None:
        survivor = self._rows_by_source("translation", survivor_id)
        duplicate = self._rows_by_source("translation", duplicate_id)
        for source, row in duplicate.items():
            current = survivor.get(source)
            if current is None:
                self._insert_child_row("translation", row, survivor_id)
                continue
            self._merge_translation_row(current, row)

    def _merge_translation_row(
        self, current: dict[str, Any], incoming: dict[str, Any]
    ) -> None:
        current_tw = _normal_text(current.get("zh_tw", ""))
        incoming_tw = _normal_text(incoming.get("zh_tw", ""))
        if current_tw and incoming_tw and current_tw != incoming_tw:
            raise DuplicatePlanChanged("翻譯來源衝突，請人工處理後再合併")
        updates: dict[str, Any] = {}
        if not current_tw and incoming_tw:
            updates["zh_tw"] = incoming["zh_tw"]
        if not current.get("zh_cn", "") and incoming.get("zh_cn", ""):
            updates["zh_cn"] = incoming["zh_cn"]
        if (
            incoming.get("review_status") == "reviewed"
            and current.get("review_status") != "reviewed"
        ):
            updates["review_status"] = "reviewed"
            updates["checker"] = incoming.get("checker", "")
        if updates:
            assignments = ", ".join(f"{column}=?" for column in updates)
            self._conn.execute(
                f"UPDATE translation SET {assignments}, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (*updates.values(), current["id"]),
            )

    def _rows_by_source(self, table: str, entry_id: int) -> dict[int, dict[str, Any]]:
        cursor = self._conn.execute(
            f"SELECT * FROM {table} WHERE entry_id=?", (entry_id,)
        )
        columns = [description[0] for description in cursor.description]
        return {
            int(row[columns.index("source")]): dict(zip(columns, row, strict=True))
            for row in cursor.fetchall()
        }

    def _insert_child_row(self, table: str, row: dict[str, Any], entry_id: int) -> None:
        values = dict(row)
        values["entry_id"] = entry_id
        values.pop("id", None)
        columns = list(values)
        cursor = self._conn.execute(
            f"INSERT INTO {table} ({','.join(columns)}) VALUES ({_marks(len(columns))})",
            tuple(values[column] for column in columns),
        )
        if table == "translation" and "revision" in row:
            self._conn.execute(
                "UPDATE translation SET revision=? WHERE id=?",
                (row["revision"], cursor.lastrowid),
            )

    def _merge_history_rows(
        self, survivor_id: int, duplicate_ids: list[int], floor: int
    ) -> None:
        """把一組被合併條目的歷史依時間併入保留的條目。

        歷史的先後與保留筆數都依編號判斷：保留的條目在併入的紀錄之後還有紀錄時，那些紀錄要一起
        換成更大的編號，否則較新的紀錄會被當成最舊的移出。整組一次排好，才能都用原編號比較。
        新編號一律大於 ``floor``（交易開始時的最大編號），保留筆數的整理才找得到這個條目。
        """
        rows: list[dict[str, Any]] = []
        known: dict[tuple, int] = {}
        copies: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for entry_id in (survivor_id, *duplicate_ids):
            for row in self._history_rows(entry_id):
                key = content(row) if has_revision(row) else None
                if key in known and entry_id != survivor_id:
                    copies[known[key]].append(row)  # 先前合併過的同一次操作不重複占位
                    continue
                if key is not None:
                    known.setdefault(key, row["id"])
                rows.append(row)
        ids = [row["id"] for row in rows]
        owners = [row["entry_id"] for row in rows]
        ranks = dict(zip(ids, write_ranks(rows, ids, owners), strict=True))
        ordered = sorted(rows, key=lambda r: (r["at"], ranks[r["id"]]))
        # 開頭編號已經遞增的保留條目紀錄不用換；保留的條目本身也可能是亂的
        first = next(
            (
                i
                for i, r in enumerate(ordered)
                if r["entry_id"] != survivor_id
                or (i and r["id"] < ordered[i - 1]["id"])
            ),
            None,
        )
        if first is None:
            return
        # 前一組刪掉的副本可能正好占著最大編號，不能只看目前的最大值
        last = max(
            floor, self._conn.execute("SELECT MAX(id) FROM history").fetchone()[0]
        )
        # 依原條目分開：備註只會指向同一個條目的記錄
        numbers: dict[int, dict[int, int]] = defaultdict(dict)
        for row in ordered[:first]:
            for same in (row, *copies[row["id"]]):
                numbers[same["entry_id"]][same["id"]] = row["id"]
        for number, row in enumerate(ordered[first:], last + 1):
            old = row["id"]
            note = renumber_note(row["note"], numbers[row["entry_id"]])
            for same in (row, *copies[old]):
                numbers[same["entry_id"]][same["id"]] = number
            if row["entry_id"] == survivor_id:
                self._conn.execute(
                    "UPDATE history SET id=?, note=? WHERE id=?", (number, note, old)
                )
                continue
            values = row | {"id": number, "entry_id": survivor_id, "note": note}
            self._conn.execute(
                f"INSERT INTO history ({','.join(values)}) VALUES ({_marks(len(values))})",
                tuple(values.values()),
            )

    def _history_rows(self, entry_id: int) -> list[dict[str, Any]]:
        cursor = self._conn.execute(
            "SELECT * FROM history WHERE entry_id=? ORDER BY id", (entry_id,)
        )
        columns = [item[0] for item in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor]

    def _archive_bounds(self) -> dict[str, int]:
        """兩個封存表目前最大的編號；沒有封存表或沒有內容時是 0。

        被合併的鍵之後可能重建成別的條目，之後封存的紀錄編號一定更大。
        """
        return {
            table: self._conn.execute(
                f"SELECT COALESCE(MAX(archive_id), 0) FROM {table}"
            ).fetchone()[0]
            if self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            else 0
            for table in ("history_archive", "variant_history_archive")
        }

    def _copy_source_changes(self, survivor_id: int, duplicate_id: int) -> None:
        duplicate = self._conn.execute(
            "SELECT kind, mc_version, mod_id, key FROM entry WHERE id=?",
            (duplicate_id,),
        ).fetchone()
        survivor = self._conn.execute(
            "SELECT kind, mc_version, mod_id, key FROM entry WHERE id=?", (survivor_id,)
        ).fetchone()
        if duplicate is None or survivor is None:
            return
        rows = self._conn.execute(
            "SELECT old_en, new_en, detected_at FROM src_change "
            "WHERE kind=? AND mc_version=? AND mod_id=? AND key=?",
            duplicate,
        ).fetchall()
        self._conn.executemany(
            "INSERT OR IGNORE INTO src_change "
            "(kind, mc_version, mod_id, key, old_en, new_en, detected_at) "
            "VALUES (?,?,?,?,?,?,?)",
            [(*survivor, old, new, detected) for old, new, detected in rows],
        )

    def _delete_entry_with_source_changes(self, entry_id: int) -> None:
        identity = self._conn.execute(
            "SELECT kind, mc_version, mod_id, key FROM entry WHERE id=?", (entry_id,)
        ).fetchone()
        if identity is not None:
            self._conn.execute(
                "DELETE FROM src_change WHERE kind=? AND mc_version=? AND mod_id=? AND key=?",
                identity,
            )
        self._conn.execute("DELETE FROM entry WHERE id=?", (entry_id,))

    def _duplicate_identities_reappeared(
        self, identities: list[list[str]], survivor_id: int
    ) -> bool:
        survivor = self._conn.execute(
            "SELECT kind, mc_version, mod_id, key FROM entry WHERE id=?", (survivor_id,)
        ).fetchone()
        return any(
            tuple(identity) != survivor and self._entry_exists(tuple(identity))
            for identity in identities
        )


def _has_translation_conflict(rows: list[tuple[tuple, ...]]) -> bool:
    by_source: dict[int, set[tuple[str, str]]] = defaultdict(set)
    for entry_rows in rows:
        for source, zh_tw, zh_cn in entry_rows:
            if zh_tw or zh_cn:
                by_source[int(source)].add((_normal_text(zh_tw), _normal_text(zh_cn)))
    return any(len(values) > 1 for values in by_source.values())


def _choose_survivor(group: DuplicateGroup) -> DuplicateEntry:
    return max(
        group.entries,
        key=lambda entry: (
            bool(entry.effective_zh_tw.strip()),
            entry.effective_source == 6,
            entry.history_count,
            -entry.entry_id,
        ),
    )
